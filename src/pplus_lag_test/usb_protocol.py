"""USB protocol client and offline mock for the Input Integrity Lossless Adapter.

HARDWARE SAFETY GUARANTEE:
- Never bundles, uploads, or flashes firmware binaries, kernel images, profiles,
  or mode tables, and structurally omits BOOTSEL and arbitrary flash writes.
- Every vendor control transfer on VID 0x057E / PID 0x0337 is validated against
  ``ALLOWED_RAM_ONLY_DIRECTIONS`` (the 11 volatile RAM lag-test requests plus
  ``bRequest=66`` to reboot into Configuration mode for automatic mode switching).
- Automatic mode switching (optional, disabled via ``auto_switch_mode=False``)
  reads the adapter's existing mode list from Configuration mode (VID 0x2E8A /
  PID 0x102B) and writes ONLY the single 1-byte active mode index at the
  hardcoded ``SELECTED_PROGRAM_PAGE_FLASH_OFFSET`` (0x1C000), then restores the
  previous mode index automatically after the test finishes.
"""

from __future__ import annotations

import math
import os
import struct
import time
from dataclasses import asdict, dataclass, field
from enum import IntEnum
from typing import Any, Protocol

USB_VID_NINTENDO = 0x057E
USB_PID_GC_ADAPTER = 0x0337
USB_VID_CONFIG_MODE = 0x2E8A
USB_PID_CONFIG_MODE = 0x102B
USB_INTERFACE_INDEX = 0
CONFIG_EP_IN = 0x81
CONFIG_EP_OUT = 0x02

BM_REQ_VENDOR_IN = 0xC0   # Device-to-host, Vendor, Device
BM_REQ_VENDOR_OUT = 0x40  # Host-to-device, Vendor, Device

# RAM-only vendor control request IDs on VID 0x057E / PID 0x0337.
# Bootloader / BOOTSEL / firmware-upload control requests are forbidden.
REQ_GET_RUN_COUNT = 27
REQ_GET_RUN_INFO = 28
REQ_GET_MONITOR_CHUNK = 29
REQ_GET_STATIC_DATA = 30
REQ_GET_DYNAMIC_DATA = 31
REQ_GET_MEASURES = 32
REQ_GET_DEVICE_ID = 42
REQ_PULL_INTO_CONFIG_MODE = 66
REQ_SEND_RUNTIME_CONFIG = 100
REQ_LAUNCH_LAG_TEST = 101
REQ_GET_LOG_HEADER = 200
REQ_GET_LOG_CHUNK = 201

ALLOWED_RAM_ONLY_DIRECTIONS: dict[int, int] = {
    REQ_GET_RUN_COUNT: BM_REQ_VENDOR_IN,
    REQ_GET_RUN_INFO: BM_REQ_VENDOR_IN,
    REQ_GET_MONITOR_CHUNK: BM_REQ_VENDOR_IN,
    REQ_GET_STATIC_DATA: BM_REQ_VENDOR_IN,
    REQ_GET_DYNAMIC_DATA: BM_REQ_VENDOR_IN,
    REQ_GET_MEASURES: BM_REQ_VENDOR_IN,
    REQ_GET_DEVICE_ID: BM_REQ_VENDOR_IN,
    REQ_PULL_INTO_CONFIG_MODE: BM_REQ_VENDOR_IN,
    REQ_SEND_RUNTIME_CONFIG: BM_REQ_VENDOR_OUT,
    REQ_LAUNCH_LAG_TEST: BM_REQ_VENDOR_IN,
    REQ_GET_LOG_HEADER: BM_REQ_VENDOR_IN,
    REQ_GET_LOG_CHUNK: BM_REQ_VENDOR_IN,
}

ALLOWED_RAM_ONLY_REQUESTS: frozenset[int] = frozenset(ALLOWED_RAM_ONLY_DIRECTIONS)

# Hardcoded Configuration-mode (0x2E8A:0x102B) slot-selector protocol constants.
# Only 1-byte writes to SELECTED_PROGRAM_PAGE_FLASH_OFFSET are ever permitted;
# program, config, kernel, and mode-table writes do not exist in this module.
SELECTED_PROGRAM_PAGE_FLASH_OFFSET = 114688  # 0x1C000 (1-byte active mode index)
MODES_PAGE_FLASH_OFFSET = 126976             # 0x1F000 (4096-byte read-only mode table)
MODES_PAGE_SIZE = 4096
MODE_ENTRY_SIZE = 8
MODE_ENTRY_COUNT = MODES_PAGE_SIZE // MODE_ENTRY_SIZE

BOOTLOADER_CMD_INIT_WRITE = 0
BOOTLOADER_CMD_TRANSMIT_DATA = 1
BOOTLOADER_CMD_COMMIT_WRITE = 2
BOOTLOADER_CMD_READ = 3
BOOTLOADER_CMD_READ_ERROR = 4
BOOTLOADER_CMD_QUERY = 0xFF
BOOTLOADER_QUERY_REBOOT = 2

PROGRAM_ID_LAG_TEST_AUTO_MELEE = 5
PROGRAM_ID_SWITCH_DOLPHIN = 8


@dataclass(frozen=True)
class AdapterModeSlot:
    """One initialized entry from the adapter's read-only mode table."""

    index: int
    program_id: int
    config_id: int
    morse_code_length: int
    morse_code: int


def parse_modes_page(raw: bytes) -> list[AdapterModeSlot]:
    """Parse initialized mode entries from the 4096-byte ``ModesPage``."""
    if len(raw) < MODE_ENTRY_SIZE:
        return []
    count = min(MODE_ENTRY_COUNT, len(raw) // MODE_ENTRY_SIZE)
    slots: list[AdapterModeSlot] = []
    for i in range(count):
        isnt_init, config_id, program_id, morse_len, morse_code, _pad = struct.unpack_from(
            "<BBBBHH", raw, i * MODE_ENTRY_SIZE
        )
        if isnt_init == 0 and i <= 254:
            slots.append(
                AdapterModeSlot(
                    index=i,
                    program_id=program_id,
                    config_id=config_id,
                    morse_code_length=morse_len,
                    morse_code=morse_code,
                )
            )
    return slots


def parse_selected_mode_index(raw: bytes) -> int | None:
    """Decode the active mode index from ``SelectedProgramPage`` (offset 0x1C000)."""
    if not raw:
        return None
    if raw[0] != 0xFF:
        return int(raw[0])
    if len(raw) >= 2 and raw[1] != 0xFF:
        return int(raw[1])
    return None


def build_bootloader_read_packet(token: int, flash_offset: int, length: int) -> bytes:
    """Build a 64-byte Configuration-mode ``READ`` request packet (read-only)."""
    if flash_offset not in (SELECTED_PROGRAM_PAGE_FLASH_OFFSET, MODES_PAGE_FLASH_OFFSET):
        raise AdapterProtocolError(
            f"Blocked disallowed bootloader read offset 0x{flash_offset:X}."
        )
    if not (1 <= length <= MODES_PAGE_SIZE):
        raise AdapterProtocolError(f"Invalid bootloader read length: {length}")
    return struct.pack(
        "<BBHII", BOOTLOADER_CMD_READ, token & 0xFF, 0, flash_offset, length
    ).ljust(64, b"\x00")


def build_select_mode_init_packet() -> bytes:
    """Build the 64-byte ``INIT_WRITE`` packet hardcoded strictly to 1 byte at 0x1C000."""
    return struct.pack(
        "<BBBBIIB",
        BOOTLOADER_CMD_INIT_WRITE,
        0,
        0,
        0,
        SELECTED_PROGRAM_PAGE_FLASH_OFFSET,
        1,
        0,
    ).ljust(64, b"\x00")


def build_select_mode_data_packet(token: int, mode_index: int) -> bytes:
    """Build the 64-byte ``TRANSMIT_DATA`` packet carrying the single 1-byte mode index."""
    if not (0 <= mode_index <= 254):
        raise AdapterProtocolError(f"Mode index out of range (0..254): {mode_index}")
    return struct.pack(
        "<BBHB", BOOTLOADER_CMD_TRANSMIT_DATA, token & 0xFF, 1, mode_index
    ).ljust(64, b"\x00")


def build_select_mode_commit_packet(token: int) -> bytes:
    """Build the 64-byte ``COMMIT_WRITE`` packet for the 1-byte mode slot write."""
    return struct.pack(
        "<BBH", BOOTLOADER_CMD_COMMIT_WRITE, token & 0xFF, 1
    ).ljust(64, b"\x00")


def build_bootloader_reboot_packet() -> bytes:
    """Build the 64-byte ``QUERY(REBOOT)`` packet."""
    return struct.pack("<BB", BOOTLOADER_CMD_QUERY, BOOTLOADER_QUERY_REBOOT).ljust(64, b"\x00")


class DeviceId(IntEnum):
    """Identifier returned by bRequest=42 (DeviceId query)."""

    NO_RESPONSE = 0
    BOOTLOADER = 1
    LAG_TEST_AUTO_MELEE = 2
    SWITCH_DOLPHIN = 3
    APLT = 4


class AdapterProtocolError(RuntimeError):
    """Raised on USB communication errors, unexpected adapter modes, or invalid structs."""


def _bcd_byte(byte_val: int) -> int:
    hi = (byte_val >> 4) & 0xF
    lo = byte_val & 0xF
    if hi <= 9 and lo <= 9:
        return hi * 10 + lo
    return byte_val


def format_bcd_version(raw: int, *, width_bytes: int = 2) -> str:
    """Format a BCD-encoded version integer.

    - 16-bit fields (``width_bytes=2``, e.g. ``0x0308``): ``"<major>.<minor>"`` -> ``"3.8"``.
    - 32-bit fields (``width_bytes=4``, e.g. ``0x05010000``): major/minor/patch/build in
      big-endian byte order, trimming trailing zero components after minor -> ``"5.1"``.
    """
    if width_bytes == 2:
        major = _bcd_byte((raw >> 8) & 0xFF)
        minor = _bcd_byte(raw & 0xFF)
        return f"{major}.{minor}"
    parts = [
        _bcd_byte((raw >> 24) & 0xFF),
        _bcd_byte((raw >> 16) & 0xFF),
        _bcd_byte((raw >> 8) & 0xFF),
        _bcd_byte(raw & 0xFF),
    ]
    while len(parts) > 2 and parts[-1] == 0:
        parts.pop()
    return ".".join(str(p) for p in parts)


@dataclass(frozen=True)
class StaticLagTesterData:
    """8-byte static hardware/firmware version header (bRequest=30)."""

    STRUCT_FMT = "<HHI"
    STRUCT_SIZE = 8

    bootloader_version_bcd: int
    board_revision_bcd: int
    lag_test_program_version_bcd: int

    @classmethod
    def unpack(cls, raw: bytes) -> "StaticLagTesterData":
        if len(raw) < cls.STRUCT_SIZE:
            raise AdapterProtocolError(
                f"StaticLagTesterData expected {cls.STRUCT_SIZE} bytes, got {len(raw)}"
            )
        bl, board, prog = struct.unpack_from(cls.STRUCT_FMT, raw, 0)
        return cls(bl, board, prog)

    def pack(self) -> bytes:
        return struct.pack(
            self.STRUCT_FMT,
            self.bootloader_version_bcd,
            self.board_revision_bcd,
            self.lag_test_program_version_bcd,
        )

    @property
    def board_revision_str(self) -> str:
        return format_bcd_version(self.board_revision_bcd, width_bytes=2)

    @property
    def program_version_str(self) -> str:
        return format_bcd_version(self.lag_test_program_version_bcd, width_bytes=4)

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "board_revision": self.board_revision_str,
            "program_version": self.program_version_str,
        }


@dataclass(frozen=True)
class LagTestRuntimeConfig:
    """6-byte RAM-only runtime configuration (bRequest=100, never written to flash)."""

    STRUCT_FMT = "<BBHBB"
    STRUCT_SIZE = 6

    dont_use_variance_reduction: int = 0
    trigger_init_sequence_with_a_button_press: int = 0
    milliseconds_to_wait_to_trigger_init_sequence: int = 1000
    dont_turn_off_slippi_delay_during_test: int = 0
    await_button_press_after_match_start: int = 0

    def pack(self) -> bytes:
        return struct.pack(
            self.STRUCT_FMT,
            int(bool(self.dont_use_variance_reduction)),
            int(bool(self.trigger_init_sequence_with_a_button_press)),
            int(self.milliseconds_to_wait_to_trigger_init_sequence) & 0xFFFF,
            int(bool(self.dont_turn_off_slippi_delay_during_test)),
            int(bool(self.await_button_press_after_match_start)),
        )

    @classmethod
    def unpack(cls, raw: bytes) -> "LagTestRuntimeConfig":
        if len(raw) < cls.STRUCT_SIZE:
            raise AdapterProtocolError(
                f"LagTestRuntimeConfig expected {cls.STRUCT_SIZE} bytes, got {len(raw)}"
            )
        return cls(*struct.unpack_from(cls.STRUCT_FMT, raw, 0))


@dataclass(frozen=True)
class LagTestRunInfo:
    """48-byte per-run metadata struct (bRequest=28)."""

    STRUCT_FMT = "<iiiiiIfHHHHHBBII"
    STRUCT_SIZE = 48

    start_index: int
    end_index: int
    delta10: int
    delta60: int
    delta90: int
    delta_count: int
    polling_rate: float
    index_chart1: int
    index_chart2: int
    index_chart3: int
    index_chart4: int
    microseconds_between_adc_reads: int
    number_of_initial_iterations: int
    black_to_white: int
    total_length_of_an_initial_iteration_in_us: int
    total_length_of_a_steady_state_iteration_in_us: int

    @property
    def number_of_measures(self) -> int:
        return self.end_index - self.start_index

    def is_valid(self) -> bool:
        return (
            self.start_index >= 0
            and self.end_index > self.start_index
            and self.microseconds_between_adc_reads > 0
            and self.number_of_measures <= 10000
        )

    @classmethod
    def unpack(cls, raw: bytes) -> "LagTestRunInfo":
        if len(raw) < cls.STRUCT_SIZE:
            raise AdapterProtocolError(
                f"LagTestRunInfo expected {cls.STRUCT_SIZE} bytes, got {len(raw)}"
            )
        return cls(*struct.unpack_from(cls.STRUCT_FMT, raw, 0))

    def pack(self) -> bytes:
        return struct.pack(
            self.STRUCT_FMT,
            self.start_index,
            self.end_index,
            self.delta10,
            self.delta60,
            self.delta90,
            self.delta_count,
            self.polling_rate,
            self.index_chart1,
            self.index_chart2,
            self.index_chart3,
            self.index_chart4,
            self.microseconds_between_adc_reads,
            self.number_of_initial_iterations,
            self.black_to_white,
            self.total_length_of_an_initial_iteration_in_us,
            self.total_length_of_a_steady_state_iteration_in_us,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DynamicLagTesterData:
    """11-byte dynamic photodiode/USB timing struct (bRequest=31)."""

    STRUCT_FMT = "<dHB"
    STRUCT_SIZE = 11

    milli_per_sof: float
    max_index: int
    photo_config_id: int

    @classmethod
    def unpack(cls, raw: bytes) -> "DynamicLagTesterData":
        if len(raw) < cls.STRUCT_SIZE:
            raise AdapterProtocolError(
                f"DynamicLagTesterData expected {cls.STRUCT_SIZE} bytes, got {len(raw)}"
            )
        return cls(*struct.unpack_from(cls.STRUCT_FMT, raw, 0))

    def pack(self) -> bytes:
        return struct.pack(
            self.STRUCT_FMT,
            self.milli_per_sof,
            self.max_index,
            self.photo_config_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Stock LAG_TEST_AUTO_MELEE binary log IDs (Core 0 / Core 1 ring buffer).
LAG_TEST_LOG_T4_IDS: frozenset[int] = frozenset({
    2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20, 22, 23, 24, 25,
    26, 29, 30, 36, 37, 38, 39, 40, 41, 42, 48,
})

LAG_TEST_LOG_DESCRIPTIONS: dict[int, str] = {
    1: "Custom profile present",
    2: "Lag test mode entry",
    3: "Photosensor circuit init done",
    4: "USB init done",
    5: "Button press",
    6: "Button release",
    7: "Awaiting button press to trigger init sequence",
    8: "Awaiting button press to trigger zoom in",
    9: "Sending Start lag test command",
    10: "Sent Start lag test command",
    11: "Sending Stop lag test command",
    12: "Sent Stop lag test command",
    13: "Saving polling rate",
    14: "Timeout waiting for poll (emulator closed before stopping lag test)",
    15: "Lag test setup - first poll",
    16: "Lag test setup - poll 100",
    17: "Lag test setup - button pressed (boot ready)",
    18: "Lag test setup - rumble received (boot ready)",
    19: "Lag test setup - done (LED white, ready for button press)",
    20: "Core 1 init",
    21: "Board revision",
    22: "ADC DMA setup",
    23: "Command received - Reset lag test run queue",
    24: "Command received - Start lag test",
    25: "Command received - Stop lag test",
    26: "Calibrating measure length",
    27: "Max ADC average reading index",
    28: "Half time between measures (us)",
    29: "Initial chart save on measure",
    30: "Chart overwrite",
    31: "Profile - variance reduction disabled",
    32: "Profile - trigger init sequence with button press",
    33: "Profile - await button press after match start",
    34: "Profile - ms wait before init sequence",
    35: "Calibrated photo config",
    36: "Vendor control transfer - reboot to config mode",
    37: "Vendor control transfer - number of lag tests query",
    38: "Vendor control transfer - lag test run info query",
    39: "Vendor control transfer - static lag tester data query",
    40: "Vendor control transfer - dynamic lag tester data query",
    41: "Vendor control transfer - BEGIN LAG TESTING",
    42: "STACK CANARIES OVERWRITTEN",
    43: "Second highest initial measure index",
    46: "Set HALT endpoint feature",
    47: "Attempt to HALT non-existent endpoint",
    48: "Vendor control transfer - received runtime lag test config",
}


@dataclass(frozen=True)
class BinaryLogEntry:
    """Decoded record from the adapter's RAM binary log ring buffer."""

    log_id: int
    timestamp_ms: int
    args: tuple[int, ...] = ()
    timestamp_us: int | None = None
    description: str = ""

    def format_line(self) -> str:
        ts = f"[{self.timestamp_us:>11,d} us] " if self.timestamp_us is not None else "                 "
        desc = self.description or LAG_TEST_LOG_DESCRIPTIONS.get(self.log_id, f"Log#{self.log_id}")
        if self.log_id == 30 and len(self.args) == 2:
            return f"{ts}{desc} [Chart {self.args[0]}, measure {self.args[1]}]"
        if self.args:
            return f"{ts}{desc}: {', '.join(str(a) for a in self.args)}"
        return f"{ts}{desc}"


def parse_binary_log_ring(buf: bytes, head_index: int) -> list[BinaryLogEntry]:
    """Decode the adapter's backward-linked ring buffer (bRequest=200/201).

    Each record is stored as ``[payload (b bytes)][u8 b]``, where ``b`` is the
    payload length (excluding the trailing length byte itself). Walking backward
    from ``head_index - 1`` yields records newest-first; we reverse to
    chronological order.
    """
    n = len(buf)
    if n == 0:
        return []
    head = head_index % n
    consumed = 0
    entries: list[BinaryLogEntry] = []

    while consumed < n:
        len_pos = (head - 1) % n
        rec_len = buf[len_pos]
        if rec_len == 0 or rec_len > 64 or consumed + rec_len + 1 > n:
            break
        start = (head - 1 - rec_len) % n
        payload = bytes(buf[(start + i) % n] for i in range(rec_len))
        log_id = payload[0]
        offset = 1
        ts_us: int | None = None
        if log_id in LAG_TEST_LOG_T4_IDS and len(payload) >= 5:
            ts_us = struct.unpack_from("<I", payload, 1)[0]
            offset = 5
        rem = payload[offset:]
        args: tuple[int, ...] = ()
        if log_id == 30 and len(rem) >= 4:
            measure = rem[0] | (rem[1] << 8) | (rem[2] << 16)
            chart = rem[3]
            args = (chart, measure)
        elif 1 <= len(rem) <= 8:
            val = 0
            for i, b in enumerate(rem):
                val |= b << (8 * i)
            args = (val,)
        elif len(rem) > 8:
            cnt = len(rem) // 4
            args = struct.unpack_from(f"<{cnt}I", rem, 0) if cnt else ()
        entries.append(
            BinaryLogEntry(
                log_id=log_id,
                timestamp_ms=(ts_us // 1000) if ts_us is not None else 0,
                args=args,
                timestamp_us=ts_us,
                description=LAG_TEST_LOG_DESCRIPTIONS.get(log_id, f"Log#{log_id}"),
            )
        )
        consumed += rec_len + 1
        head = start

    entries.reverse()
    return entries


def diagnose_empty_capture(
    core0_logs: list[BinaryLogEntry], core1_logs: list[BinaryLogEntry]
) -> str:
    """Return a plain-English diagnosis when a lag test completes with 0 runs."""
    # Isolate the most recent lag-test launch when ring buffers span multiple
    # sessions in the same adapter power cycle.
    c0_slice = core0_logs
    start_ts_us: int | None = None
    for idx in range(len(core0_logs) - 1, -1, -1):
        if core0_logs[idx].log_id == 41:  # BEGIN LAG TESTING
            c0_slice = core0_logs[idx:]
            start_ts_us = core0_logs[idx].timestamp_us
            break

    c1_slice = core1_logs
    saw_reset = False
    for idx in range(len(core1_logs) - 1, -1, -1):
        if core1_logs[idx].log_id == 23:  # Reset lag test run queue
            c1_slice = core1_logs[idx:]
            saw_reset = True
            break
    if not saw_reset and start_ts_us is not None:
        c1_slice = [
            e
            for e in core1_logs
            if e.timestamp_us is None or e.timestamp_us >= start_ts_us
        ]

    c0_ids = {e.log_id for e in c0_slice}
    c1_ids = {e.log_id for e in c1_slice}
    if not c0_ids and not c1_ids:
        return (
            "No adapter diagnostic logs were available. Ensure no other Dolphin or LAM2 window "
            "held the adapter during the run."
        )
    if 15 not in c0_ids:
        return (
            "The adapter never received USB polls from the emulator. Close any other Dolphin or LAM2 "
            "instances and verify WinUSB is installed for 057E:0337."
        )
    if 18 not in c0_ids and 17 not in c0_ids:
        return (
            "The emulator polled the adapter, but boot-ready rumble was not received by the adapter "
            "(adapter stayed in purple/teal setup wait). Make sure your emulator window reached "
            "the match and AdapterRumble is enabled."
        )
    if 19 not in c0_ids:
        return (
            "Boot rumble was received, but the adapter's ~6s setup sequence had not finished "
            "before the emulator closed (wait until the adapter LED turns solid white)."
        )
    if 9 not in c0_ids and 24 not in c1_ids:
        return (
            "Adapter setup completed (LED solid white), but the physical button on the Lossless "
            "Adapter was not pressed to start flashing. Hold the sensor flat against the center "
            "of the flashing white/black screen and press the adapter button ONCE to start, then AGAIN after 20+ seconds to stop."
        )
    if (
        14 in c0_ids
        or (9 in c0_ids and 11 not in c0_ids)
        or (24 in c1_ids and 25 not in c1_ids)
    ):
        return (
            "Flashing started, but the emulator was closed before pressing the adapter button a "
            "second time to stop and save the run. Press the adapter button AGAIN to stop flashing before closing the emulator."
        )
    if 24 in c1_ids and 26 not in c1_ids:
        return (
            "Lag test started, but the photodiode did not detect enough black/white contrast "
            "to calibrate. Make sure the photodiode hole on the back of the adapter is flat "
            "against the flashing white/black screen with minimal ambient light leak."
        )
    return (
        "Lag test stopped with 0 valid measures recorded. Hold the sensor steady against the "
        "flashing white/black area for at least 20 seconds before pressing the button again to stop."
    )


@dataclass
class AdapterCapture:
    """Full dataset collected from the adapter RAM after a lag-test session."""

    static_data: StaticLagTesterData
    dynamic_data: DynamicLagTesterData
    runs: list[LagTestRunInfo]
    measures_by_run: list[list[int]]
    waveforms: list[list[int]] = field(default_factory=list)
    waveform_measure_indices: list[int] = field(default_factory=list)
    dynamic_data_by_run: list[DynamicLagTesterData] = field(default_factory=list)
    core0_logs: list[BinaryLogEntry] = field(default_factory=list)
    core1_logs: list[BinaryLogEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "static_data": self.static_data.to_dict(),
            "dynamic_data": self.dynamic_data.to_dict(),
            "dynamic_data_by_run": [d.to_dict() for d in self.dynamic_data_by_run],
            "runs": [r.to_dict() for r in self.runs],
            "measures_by_run": self.measures_by_run,
            "waveforms": self.waveforms,
            "waveform_measure_indices": self.waveform_measure_indices,
            "core0_logs": [asdict(e) for e in self.core0_logs],
            "core1_logs": [asdict(e) for e in self.core1_logs],
        }


@dataclass
class ModeSwitchState:
    """Tracks whether we automatically switched the adapter mode for a run."""

    initial_mode: str = "lag_test"  # "lag_test" | "switch_dolphin" | "aplt" | "config_mode"
    switched_from_game_to_config: bool = False
    switched_from_config_to_lag_test: bool = False
    restore_mode_index: int | None = None
    lag_test_mode_index: int | None = None


class AdapterClient(Protocol):
    """Interface for Lossless Adapter communication (real USB or offline mock)."""

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def get_device_id(self) -> DeviceId: ...
    def get_static_data(self) -> StaticLagTesterData: ...
    def send_runtime_config(self, config: LagTestRuntimeConfig) -> None: ...
    def launch_lag_test(self) -> None: ...
    def collect_capture(self) -> AdapterCapture: ...
    def probe_status(self) -> dict[str, Any]: ...
    def ensure_lag_test_mode(self, *, log: Any = None) -> ModeSwitchState: ...
    def restore_mode(
        self, state: ModeSwitchState, *, log: Any = None, reclaim_timeout_s: float = 5.0
    ) -> bool: ...
    def switch_to_dolphin_mode(self, *, log: Any = None) -> dict[str, Any]: ...


class LibUsbAdapterClient:
    """PyUSB client for the Input Integrity Lossless Adapter.

    Requires ``pyusb`` (with libusb-1.0 / WinUSB driver, same driver Dolphin and
    Lossless Adapter Manager 2 use). Enforces ``ALLOWED_RAM_ONLY_DIRECTIONS`` on
    every vendor control transfer, and restricts Configuration-mode writes
    strictly to the 1-byte active mode index at ``0x1C000``.
    """

    def __init__(self, timeout_ms: int = 2000) -> None:
        self.timeout_ms = timeout_ms
        self._dev: Any = None
        self._usb_util: Any = None
        self._token_counter: int = 0

    @staticmethod
    def _load_usb_backend() -> tuple[Any, Any, Any]:
        try:
            import usb.core  # type: ignore[import-not-found]
            import usb.util  # type: ignore[import-not-found]
        except ImportError as exc:
            raise AdapterProtocolError(
                "PyUSB is not installed. Install with: pip install pyusb libusb-package"
            ) from exc

        backend = None
        try:
            import libusb_package  # type: ignore[import-not-found]

            backend = libusb_package.get_libusb1_backend()
        except ImportError:
            backend = None
        return usb.core, usb.util, backend

    def _find_usb_device(self, vid: int, pid: int) -> tuple[Any, Any]:
        usb_core, usb_util, backend = self._load_usb_backend()
        try:
            dev = usb_core.find(idVendor=vid, idProduct=pid, backend=backend)
        except Exception as exc:
            raise AdapterProtocolError(
                "No libusb-1.0 backend found. Install libusb-package "
                "(pip install pyusb libusb-package) or install libusb-1.0 on your system: "
                f"{exc}"
            ) from exc
        return dev, usb_util

    @staticmethod
    def _claim_usb_device(dev: Any, usb_util: Any, *, label: str) -> None:
        try:
            try:
                cfg = dev.get_active_configuration()
                cfg_val = getattr(cfg, "bConfigurationValue", 1)
            except Exception:
                cfg_val = 0
            if cfg_val != 1:
                try:
                    dev.set_configuration(1)
                except Exception:
                    pass
            usb_util.claim_interface(dev, USB_INTERFACE_INDEX)
        except Exception as exc:
            try:
                usb_util.dispose_resources(dev)
            except Exception:
                pass
            raise AdapterProtocolError(
                f"Could not claim {label} USB interface 0 (is Dolphin or "
                f"Lossless Adapter Manager 2 currently open, or is the WinUSB driver missing?): {exc}"
            ) from exc

    @staticmethod
    def _release_usb_device(dev: Any, usb_util: Any) -> None:
        if dev is None or usb_util is None:
            return
        try:
            usb_util.release_interface(dev, USB_INTERFACE_INDEX)
        except Exception:
            pass
        try:
            usb_util.dispose_resources(dev)
        except Exception:
            pass

    def _ctrl(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int = 0,
        w_index: int = 0,
        data_or_len: int | bytes = 0,
    ) -> bytes:
        expected_dir = ALLOWED_RAM_ONLY_DIRECTIONS.get(b_request)
        if expected_dir is None:
            raise AdapterProtocolError(
                f"Blocked disallowed USB request bRequest={b_request} "
                f"(only allowlisted Lossless Adapter requests are permitted)."
            )
        if bm_request_type != expected_dir:
            raise AdapterProtocolError(
                f"Blocked USB request bRequest={b_request} with direction "
                f"bmRequestType=0x{bm_request_type:02X} (expected 0x{expected_dir:02X})."
            )
        if self._dev is None:
            raise AdapterProtocolError("Adapter is not connected.")
        try:
            res = self._dev.ctrl_transfer(
                bm_request_type,
                b_request,
                w_value,
                w_index,
                data_or_len,
                timeout=self.timeout_ms,
            )
        except Exception as exc:
            raise AdapterProtocolError(
                f"USB control transfer failed (bRequest={b_request}): {exc}"
            ) from exc
        if isinstance(res, int):
            return b""
        return bytes(res)

    def connect(self) -> None:
        if self._dev is not None:
            self.close()
        dev, usb_util = self._find_usb_device(USB_VID_NINTENDO, USB_PID_GC_ADAPTER)
        if dev is None:
            raise AdapterProtocolError(
                "Lossless Adapter (VID 0x057E PID 0x0337) not found. "
                "Verify it is plugged in with the WinUSB driver installed."
            )
        self._claim_usb_device(dev, usb_util, label="Lossless Adapter")
        self._dev = dev
        self._usb_util = usb_util

    def close(self) -> None:
        self._release_usb_device(self._dev, self._usb_util)
        self._dev = None
        self._usb_util = None

    def _pull_connected_into_config_mode(self) -> None:
        """Send bRequest=66 on an open 057E:0337 handle to reboot into Configuration mode."""
        try:
            self._ctrl(BM_REQ_VENDOR_IN, REQ_PULL_INTO_CONFIG_MODE, 0, 0, 0)
        except AdapterProtocolError:
            # The adapter reboots immediately on bRequest=66; USB disconnect errors are normal.
            pass
        finally:
            self.close()

    def _wait_for_config_device(self, timeout_s: float = 6.0) -> tuple[Any, Any]:
        deadline = time.monotonic() + timeout_s
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                dev, usb_util = self._find_usb_device(USB_VID_CONFIG_MODE, USB_PID_CONFIG_MODE)
                if dev is not None:
                    self._claim_usb_device(
                        dev,
                        usb_util,
                        label="Lossless Adapter Configuration Mode (2E8A:102B)",
                    )
                    return dev, usb_util
            except AdapterProtocolError as exc:
                last_err = exc
            time.sleep(0.2)
        if last_err is not None:
            raise last_err
        raise AdapterProtocolError(
            "Timed out waiting for Lossless Adapter Configuration Mode (VID 0x2E8A PID 0x102B). "
            "Verify WinUSB/libusbK is paired with Configuration Mode (open Lossless Adapter Manager 2 once to install drivers if needed)."
        )

    def _wait_for_game_device(
        self,
        *,
        expected_ids: tuple[DeviceId, ...],
        timeout_s: float = 8.0,
    ) -> DeviceId:
        deadline = time.monotonic() + timeout_s
        last_seen = DeviceId.NO_RESPONSE
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self.connect()
                try:
                    dev_id = self.get_device_id()
                    last_seen = dev_id
                    if dev_id in expected_ids:
                        return dev_id
                finally:
                    self.close()
            except AdapterProtocolError as exc:
                last_err = exc
            time.sleep(0.25)
        exp_str = ", ".join(d.name for d in expected_ids)
        detail = f" ({last_err})" if (last_seen == DeviceId.NO_RESPONSE and last_err is not None) else ""
        raise AdapterProtocolError(
            f"Timed out waiting for Lossless Adapter to re-enumerate in {exp_str} "
            f"(last seen: {last_seen.name}){detail}."
        )

    @staticmethod
    def _config_drain_rx(dev: Any) -> None:
        for _ in range(32):
            try:
                dev.read(CONFIG_EP_IN, 64, timeout=50)
            except Exception:
                break

    @staticmethod
    def _config_write_exact(dev: Any, payload: bytes, *, timeout_ms: int, label: str) -> None:
        try:
            written = dev.write(CONFIG_EP_OUT, payload, timeout=timeout_ms)
        except Exception as exc:
            raise AdapterProtocolError(f"{label} failed: {exc}") from exc
        if isinstance(written, int) and written != len(payload):
            raise AdapterProtocolError(
                f"{label} short USB bulk write ({written}/{len(payload)} bytes)."
            )

    def _config_read_bytes(self, dev: Any, flash_offset: int, length: int) -> bytes:
        token = self._token_counter & 0xFF
        self._token_counter = (self._token_counter + 1) & 0xFF
        req = build_bootloader_read_packet(token, flash_offset, length)
        self._config_write_exact(
            dev,
            req,
            timeout_ms=1000,
            label=f"Configuration-mode READ command at 0x{flash_offset:X}",
        )

        total_packets = math.ceil(length / 60)
        buf = bytearray()
        for pkt_idx in range(1, total_packets + 1):
            try:
                raw = bytes(dev.read(CONFIG_EP_IN, 64, timeout=1000))
            except Exception as exc:
                raise AdapterProtocolError(
                    f"Configuration-mode READ packet {pkt_idx}/{total_packets} failed: {exc}"
                ) from exc
            take = min(60, length - len(buf))
            if len(raw) < 4:
                raise AdapterProtocolError(
                    f"Short Configuration-mode READ header ({len(raw)} bytes) at packet {pkt_idx}."
                )
            cmd, resp_token, pkt_num = struct.unpack_from("<BBH", raw, 0)
            if cmd == BOOTLOADER_CMD_READ_ERROR:
                raise AdapterProtocolError(
                    f"Adapter reported Configuration-mode READ_ERROR at 0x{flash_offset:X} (packet {pkt_idx})."
                )
            if cmd != BOOTLOADER_CMD_READ:
                raise AdapterProtocolError(
                    f"Unexpected Configuration-mode READ reply cmd={cmd} at packet {pkt_idx}."
                )
            if resp_token != token:
                raise AdapterProtocolError(
                    f"Configuration-mode READ token mismatch (got {resp_token}, expected {token})."
                )
            if pkt_num != pkt_idx:
                raise AdapterProtocolError(
                    f"Configuration-mode READ packet order mismatch (got {pkt_num}, expected {pkt_idx})."
                )
            if len(raw) < 4 + take:
                raise AdapterProtocolError(
                    f"Short Configuration-mode READ reply ({len(raw)} bytes, need {4 + take}) at packet {pkt_idx}."
                )
            buf.extend(raw[4 : 4 + take])
        return bytes(buf[:length])

    @classmethod
    def _config_write_selected_mode(
        cls, dev: Any, mode_index: int, slots: list[AdapterModeSlot]
    ) -> None:
        """Write ONLY the 1-byte active mode index at 0x1C000 (without rebooting)."""
        valid_indices = {s.index for s in slots}
        if not valid_indices or mode_index not in valid_indices or not (0 <= mode_index <= 254):
            raise AdapterProtocolError(
                f"Invalid adapter mode slot index {mode_index} (adapter has {len(slots)} initialized modes)."
            )
        cls._config_write_exact(
            dev, build_select_mode_init_packet(), timeout_ms=1000, label="Mode-slot INIT_WRITE"
        )
        try:
            ack1 = bytes(dev.read(CONFIG_EP_IN, 64, timeout=1000))
        except Exception as exc:
            raise AdapterProtocolError(f"Mode-slot INIT_WRITE ACK failed: {exc}") from exc
        if len(ack1) < 3 or ack1[0] != BOOTLOADER_CMD_INIT_WRITE or ack1[1] != 0:
            raise AdapterProtocolError(
                f"Adapter rejected mode-slot INIT_WRITE (cmd={ack1[0] if ack1 else -1}, "
                f"status={ack1[1] if len(ack1) > 1 else -1})."
            )
        provided_token = ack1[2]

        cls._config_write_exact(
            dev,
            build_select_mode_data_packet(provided_token, mode_index),
            timeout_ms=1000,
            label="Mode-slot TRANSMIT_DATA",
        )
        cls._config_write_exact(
            dev,
            build_select_mode_commit_packet(provided_token),
            timeout_ms=1000,
            label="Mode-slot COMMIT_WRITE",
        )
        try:
            ack2 = bytes(dev.read(CONFIG_EP_IN, 64, timeout=5000))
        except Exception as exc:
            raise AdapterProtocolError(f"Mode-slot COMMIT_WRITE ACK failed: {exc}") from exc
        if len(ack2) < 2 or ack2[0] != BOOTLOADER_CMD_COMMIT_WRITE or ack2[1] != 0:
            raise AdapterProtocolError(
                f"Adapter rejected mode-slot COMMIT_WRITE (cmd={ack2[0] if ack2 else -1}, "
                f"status={ack2[1] if len(ack2) > 1 else -1})."
            )

    @staticmethod
    def _config_reboot(dev: Any) -> None:
        """Send QUERY(REBOOT) on Configuration Mode EP OUT (best-effort; device disconnects immediately)."""
        try:
            dev.write(CONFIG_EP_OUT, build_bootloader_reboot_packet(), timeout=200)
        except Exception:
            # Adapter resets immediately upon receiving QUERY(REBOOT).
            pass

    @classmethod
    def _config_select_mode_and_reboot(
        cls, dev: Any, mode_index: int, slots: list[AdapterModeSlot]
    ) -> None:
        """Write ONLY the 1-byte active mode index at 0x1C000 and reboot into that slot."""
        cls._config_write_selected_mode(dev, mode_index, slots)
        cls._config_reboot(dev)

    def probe_status(self) -> dict[str, Any]:
        """Read-only probe across both Configuration Mode (2E8A:102B) and Game Mode (057E:0337)."""
        cfg_dev, cfg_util = self._find_usb_device(USB_VID_CONFIG_MODE, USB_PID_CONFIG_MODE)
        if cfg_dev is not None:
            self._claim_usb_device(
                cfg_dev, cfg_util, label="Lossless Adapter Configuration Mode (2E8A:102B)"
            )
            try:
                time.sleep(0.35)
                self._config_drain_rx(cfg_dev)
                slots = parse_modes_page(
                    self._config_read_bytes(cfg_dev, MODES_PAGE_FLASH_OFFSET, MODES_PAGE_SIZE)
                )
                lag_slot = next(
                    (s.index for s in slots if s.program_id == PROGRAM_ID_LAG_TEST_AUTO_MELEE),
                    None,
                )
            finally:
                self._release_usb_device(cfg_dev, cfg_util)
            has_lag = lag_slot is not None
            return {
                "connected": True,
                "device_id": int(DeviceId.BOOTLOADER),
                "device_mode": "CONFIG_MODE",
                "ready_for_lag_test": has_lag,
                "auto_switch_supported": has_lag,
                "can_restore_dolphin": any(s.program_id == PROGRAM_ID_SWITCH_DOLPHIN for s in slots),
                "lag_test_slot_index": lag_slot,
                "message": (
                    f"Lossless Adapter detected in Configuration Mode (Slippi Lag Test installed at slot #{lag_slot}). "
                    "Click Start Project+ Lag Test to auto-launch Lag Test mode and return when done."
                    if has_lag
                    else "Lossless Adapter detected in Configuration Mode, but Slippi Lag Test mode is not installed on it yet. "
                    "Open Lossless Adapter Manager 2 once to install stock modes, close LAM2, and retry."
                ),
            }

        self.connect()
        try:
            dev_id = self.get_device_id()
            if dev_id == DeviceId.LAG_TEST_AUTO_MELEE:
                static_data = self.get_static_data()
                return {
                    "connected": True,
                    "device_id": int(dev_id),
                    "device_mode": dev_id.name,
                    "ready_for_lag_test": True,
                    "auto_switch_supported": False,
                    "can_restore_dolphin": True,
                    "board_revision": static_data.board_revision_str,
                    "program_version": static_data.program_version_str,
                    "message": (
                        f"Adapter ready in Slippi Lag Test mode "
                        f"(board rev {static_data.board_revision_str}, "
                        f"firmware v{static_data.program_version_str})."
                    ),
                }
            if dev_id in (DeviceId.SWITCH_DOLPHIN, DeviceId.APLT):
                return {
                    "connected": True,
                    "device_id": int(dev_id),
                    "device_mode": dev_id.name,
                    "ready_for_lag_test": True,
                    "auto_switch_supported": True,
                    "can_restore_dolphin": dev_id == DeviceId.APLT,
                    "message": (
                        f"Lossless Adapter ready in {dev_id.name} mode. "
                        "Click Start Project+ Lag Test - this app will automatically switch it into stock "
                        "Slippi Lag Test mode for the run and restore your previous mode right after."
                    ),
                }
            return {
                "connected": True,
                "device_id": int(dev_id),
                "device_mode": dev_id.name,
                "ready_for_lag_test": False,
                "auto_switch_supported": False,
                "can_restore_dolphin": False,
                "message": (
                    f"USB GameCube adapter (057E:0337) detected, but DeviceId={dev_id.name} ({int(dev_id)}). "
                    "Verify this is an Input Integrity Lossless Adapter (not a standard WUP-028/Mayflash adapter)."
                ),
            }
        finally:
            self.close()

    def ensure_lag_test_mode(self, *, log: Any = None) -> ModeSwitchState:
        """Automatically switch the Lossless Adapter into stock Slippi Lag Test mode if needed."""
        emit = log if callable(log) else (lambda _msg: None)
        state = ModeSwitchState()

        # 1. Check if already in Configuration mode (2E8A:102B)
        cfg_dev, cfg_util = self._find_usb_device(USB_VID_CONFIG_MODE, USB_PID_CONFIG_MODE)
        if cfg_dev is not None:
            state.initial_mode = "config_mode"
            self._claim_usb_device(
                cfg_dev, cfg_util, label="Lossless Adapter Configuration Mode (2E8A:102B)"
            )
        else:
            # 2. Check Game / Lag Test mode (057E:0337)
            self.connect()
            try:
                dev_id = self.get_device_id()
                if dev_id == DeviceId.LAG_TEST_AUTO_MELEE:
                    state.initial_mode = "lag_test"
                    return state
                if dev_id not in (DeviceId.SWITCH_DOLPHIN, DeviceId.APLT):
                    raise AdapterProtocolError(
                        f"Adapter at 057E:0337 returned DeviceId={dev_id.name} ({int(dev_id)}). "
                        "Cannot auto-switch unless the adapter is a Lossless Adapter in Switch/Dolphin, "
                        "Configuration, or Slippi Lag Test mode."
                    )
                state.initial_mode = "switch_dolphin" if dev_id == DeviceId.SWITCH_DOLPHIN else "aplt"
                emit(
                    f"  Auto-switch: pulling Lossless Adapter from {dev_id.name} into Configuration mode..."
                )
                self._pull_connected_into_config_mode()
                state.switched_from_game_to_config = True
            finally:
                self.close()
            try:
                cfg_dev, cfg_util = self._wait_for_config_device(timeout_s=6.0)
            except AdapterProtocolError as exc:
                raise AdapterProtocolError(
                    f"{exc} Your adapter was rebooted into Configuration Mode (2E8A:102B), so unplug and "
                    "replug it to return to normal mode. To use Auto-switch, pair WinUSB with 2E8A:102B "
                    "(opening Lossless Adapter Manager 2 once installs it) or uncheck Auto-switch."
                ) from exc

        # 3. Now in Configuration mode (2E8A:102B): read mode table and launch stock LAG_TEST_AUTO_MELEE slot
        restored_inline = False
        try:
            time.sleep(0.5)
            self._config_drain_rx(cfg_dev)
            sel_raw = self._config_read_bytes(cfg_dev, SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 2)
            prev_idx = parse_selected_mode_index(sel_raw)
            modes_raw = self._config_read_bytes(cfg_dev, MODES_PAGE_FLASH_OFFSET, MODES_PAGE_SIZE)
            slots = parse_modes_page(modes_raw)

            lag_slot = next(
                (s.index for s in slots if s.program_id == PROGRAM_ID_LAG_TEST_AUTO_MELEE),
                None,
            )
            prev_slot = next((s for s in slots if s.index == prev_idx), None) if prev_idx is not None else None
            if prev_slot is not None and prev_slot.program_id != PROGRAM_ID_LAG_TEST_AUTO_MELEE:
                restore_idx: int | None = prev_slot.index
            else:
                restore_idx = next(
                    (s.index for s in slots if s.program_id == PROGRAM_ID_SWITCH_DOLPHIN),
                    next(
                        (s.index for s in slots if s.program_id != PROGRAM_ID_LAG_TEST_AUTO_MELEE),
                        None,
                    ),
                )
            state.restore_mode_index = restore_idx

            if lag_slot is None:
                if state.switched_from_game_to_config and restore_idx is not None and slots:
                    try:
                        emit(f"  Restoring previous adapter mode (slot #{restore_idx})...")
                        self._config_select_mode_and_reboot(cfg_dev, restore_idx, slots)
                        restored_inline = True
                    except Exception as rb_exc:
                        emit(
                            f"  Warning: could not auto-restore previous mode ({rb_exc}). "
                            "Unplug and replug the adapter or click 'Restore Switch/Dolphin Mode'."
                        )
                raise AdapterProtocolError(
                    "Stock Slippi Lag Test mode is not installed on this Lossless Adapter yet. "
                    "Open Lossless Adapter Manager 2 once so it adds the stock Slippi Lag Test mode "
                    "(or press the adapter button if configured), close LAM2, and retry."
                )

            emit(f"  Auto-switch: launching stock Slippi Lag Test mode (slot #{lag_slot})...")
            self._config_write_selected_mode(cfg_dev, lag_slot, slots)
            state.lag_test_mode_index = lag_slot
            state.switched_from_config_to_lag_test = True
            self._config_reboot(cfg_dev)
        except BaseException:
            self._release_usb_device(cfg_dev, cfg_util)
            cfg_dev = None
            if (state.switched_from_game_to_config or state.switched_from_config_to_lag_test) and not restored_inline:
                try:
                    if not self.restore_mode(state, log=emit):
                        emit(
                            "  Warning: could not auto-restore adapter mode after auto-switch error. "
                            "Click 'Restore Switch/Dolphin Mode' or unplug and replug the adapter."
                        )
                except Exception as rb_exc:
                    emit(
                        f"  Warning: could not auto-restore adapter mode ({rb_exc}). "
                        "Click 'Restore Switch/Dolphin Mode' or unplug and replug the adapter."
                    )
            raise
        finally:
            self._release_usb_device(cfg_dev, cfg_util)

        wait_s = 8.0 if os.name == "nt" else 20.0
        try:
            self._wait_for_game_device(expected_ids=(DeviceId.LAG_TEST_AUTO_MELEE,), timeout_s=wait_s)
        except BaseException:
            try:
                if not self.restore_mode(state, log=emit):
                    emit(
                        "  Warning: could not auto-restore adapter mode after re-enumeration timeout. "
                        "Click 'Restore Switch/Dolphin Mode' or unplug and replug the adapter."
                    )
            except Exception as rb_exc:
                emit(
                    f"  Warning: could not auto-restore adapter mode ({rb_exc}). "
                    "Click 'Restore Switch/Dolphin Mode' or unplug and replug the adapter."
                )
            raise
        emit("  Auto-switch: adapter ready in Slippi Lag Test mode.")
        return state

    def restore_mode(
        self,
        state: ModeSwitchState,
        *,
        log: Any = None,
        reclaim_timeout_s: float = 5.0,
    ) -> bool:
        """Restore the adapter back to its prior game mode or Configuration mode after auto-switching."""
        if not state.switched_from_config_to_lag_test and not state.switched_from_game_to_config:
            return False
        emit = log if callable(log) else (lambda _msg: None)
        expected_game_ids = (
            (DeviceId.APLT,)
            if state.initial_mode == "aplt"
            else (DeviceId.SWITCH_DOLPHIN,)
        )
        restore_label = "APLT" if state.initial_mode == "aplt" else "Switch/Dolphin"

        cfg_dev: Any = None
        cfg_util: Any = None
        try:
            # First check if already in Configuration mode; if still in Lag Test mode, pull into Config mode.
            cfg_dev, cfg_util = self._find_usb_device(USB_VID_CONFIG_MODE, USB_PID_CONFIG_MODE)
            if cfg_dev is not None:
                self._claim_usb_device(
                    cfg_dev, cfg_util, label="Lossless Adapter Configuration Mode (2E8A:102B)"
                )
            elif state.switched_from_config_to_lag_test:
                emit("  Auto-restore: pulling Lossless Adapter back into Configuration mode...")
                deadline = time.monotonic() + max(float(reclaim_timeout_s), 1.0)
                pulled = False
                while time.monotonic() < deadline:
                    try:
                        self.connect()
                        try:
                            dev_id = self.get_device_id()
                            if dev_id == DeviceId.LAG_TEST_AUTO_MELEE:
                                self._pull_connected_into_config_mode()
                                pulled = True
                                break
                            if state.switched_from_game_to_config and dev_id in expected_game_ids:
                                return True
                        finally:
                            self.close()
                    except AdapterProtocolError:
                        self.close()
                    time.sleep(0.25)
                if not pulled:
                    return False
                cfg_dev, cfg_util = self._wait_for_config_device(timeout_s=6.0)

            if cfg_dev is None:
                return False
            time.sleep(0.5)
            self._config_drain_rx(cfg_dev)
            slots = parse_modes_page(
                self._config_read_bytes(cfg_dev, MODES_PAGE_FLASH_OFFSET, MODES_PAGE_SIZE)
            )

            if not state.switched_from_game_to_config:
                # Started in Configuration Mode: restore 0x1C000 back to previous slot without rebooting
                # so the adapter stays in Configuration Mode with zero net flash mutation.
                valid_indices = {s.index for s in slots}
                if state.restore_mode_index is not None and state.restore_mode_index in valid_indices:
                    self._config_write_selected_mode(cfg_dev, state.restore_mode_index, slots)
                emit("  Auto-restore: adapter returned to Configuration mode.")
                return True

            if not slots:
                return False
            valid_indices = {s.index for s in slots}
            target_idx = state.restore_mode_index
            if target_idx is None or target_idx not in valid_indices:
                target_idx = next(
                    (s.index for s in slots if s.program_id == PROGRAM_ID_SWITCH_DOLPHIN),
                    next(
                        (s.index for s in slots if s.program_id != PROGRAM_ID_LAG_TEST_AUTO_MELEE),
                        None,
                    ),
                )
            if target_idx is None:
                return False
            emit(
                f"  Auto-restore: rebooting Lossless Adapter back to {restore_label} mode (slot #{target_idx})..."
            )
            self._config_select_mode_and_reboot(cfg_dev, target_idx, slots)
        finally:
            self._release_usb_device(cfg_dev, cfg_util)

        wait_s = 6.0 if os.name == "nt" else 15.0
        try:
            self._wait_for_game_device(expected_ids=expected_game_ids, timeout_s=wait_s)
            emit(f"  Auto-restore: Lossless Adapter restored to {restore_label} mode.")
            return True
        except AdapterProtocolError:
            still_cfg, still_util = self._find_usb_device(USB_VID_CONFIG_MODE, USB_PID_CONFIG_MODE)
            if still_cfg is not None:
                try:
                    still_util.dispose_resources(still_cfg)
                except Exception:
                    pass
                return False
            emit("  Auto-restore: reboot command sent (adapter is re-enumerating).")
            return True

    def switch_to_dolphin_mode(self, *, log: Any = None) -> dict[str, Any]:
        """Manually restore a Lossless Adapter from Lag Test or Configuration mode back to Switch/Dolphin mode."""
        emit = log if callable(log) else (lambda _msg: None)
        cfg_dev, cfg_util = self._find_usb_device(USB_VID_CONFIG_MODE, USB_PID_CONFIG_MODE)
        if cfg_dev is not None:
            self._claim_usb_device(
                cfg_dev, cfg_util, label="Lossless Adapter Configuration Mode (2E8A:102B)"
            )
        else:
            self.connect()
            try:
                dev_id = self.get_device_id()
                if dev_id == DeviceId.SWITCH_DOLPHIN:
                    return {
                        "restored": True,
                        "device_mode": dev_id.name,
                        "message": "Adapter is already in Switch/Dolphin mode.",
                    }
                if dev_id not in (DeviceId.LAG_TEST_AUTO_MELEE, DeviceId.APLT):
                    raise AdapterProtocolError(
                        f"Cannot switch adapter in mode {dev_id.name} ({int(dev_id)}) to Switch/Dolphin mode."
                    )
                emit(f"Pulling adapter from {dev_id.name} into Configuration mode...")
                self._pull_connected_into_config_mode()
            finally:
                self.close()
            try:
                cfg_dev, cfg_util = self._wait_for_config_device(timeout_s=6.0)
            except AdapterProtocolError as exc:
                raise AdapterProtocolError(
                    f"{exc} Your adapter was rebooted into Configuration Mode (2E8A:102B), so unplug and "
                    "replug it to return to normal mode (or install WinUSB for 2E8A:102B via Lossless Adapter Manager 2)."
                ) from exc

        try:
            time.sleep(0.5)
            self._config_drain_rx(cfg_dev)
            slots = parse_modes_page(
                self._config_read_bytes(cfg_dev, MODES_PAGE_FLASH_OFFSET, MODES_PAGE_SIZE)
            )
            if not slots:
                raise AdapterProtocolError("No initialized modes found on adapter.")
            sw_slot = next(
                (s.index for s in slots if s.program_id == PROGRAM_ID_SWITCH_DOLPHIN),
                None,
            )
            if sw_slot is None:
                raise AdapterProtocolError(
                    "No Switch/Dolphin mode slot is installed on this Lossless Adapter. "
                    "Open Lossless Adapter Manager 2 to configure your Switch/Dolphin mode."
                )
            emit(f"Launching Switch/Dolphin mode (slot #{sw_slot})...")
            self._config_select_mode_and_reboot(cfg_dev, sw_slot, slots)
        finally:
            self._release_usb_device(cfg_dev, cfg_util)

        wait_s = 6.0 if os.name == "nt" else 15.0
        dev_id = self._wait_for_game_device(expected_ids=(DeviceId.SWITCH_DOLPHIN,), timeout_s=wait_s)
        return {
            "restored": True,
            "device_mode": dev_id.name,
            "message": f"Lossless Adapter restored to {dev_id.name} mode (slot #{sw_slot}).",
        }

    def get_device_id(self) -> DeviceId:
        try:
            raw = self._ctrl(BM_REQ_VENDOR_IN, REQ_GET_DEVICE_ID, 0, 0, 1)
        except AdapterProtocolError:
            return DeviceId.NO_RESPONSE
        if not raw:
            return DeviceId.NO_RESPONSE
        try:
            return DeviceId(raw[0])
        except ValueError:
            return DeviceId.NO_RESPONSE

    def require_lag_test_mode(self) -> DeviceId:
        dev_id = self.get_device_id()
        if dev_id != DeviceId.LAG_TEST_AUTO_MELEE:
            raise AdapterProtocolError(
                f"Adapter is in mode {dev_id.name} ({int(dev_id)}), not LAG_TEST_AUTO_MELEE (2). "
                "Enable auto-switch mode (default) or switch your adapter into Slippi Lag Test mode "
                "manually (via the adapter mode button or Lossless Adapter Manager 2), then re-run."
            )
        return dev_id

    def get_static_data(self) -> StaticLagTesterData:
        self.require_lag_test_mode()
        raw = self._ctrl(
            BM_REQ_VENDOR_IN, REQ_GET_STATIC_DATA, 0, 0, StaticLagTesterData.STRUCT_SIZE
        )
        return StaticLagTesterData.unpack(raw)

    def send_runtime_config(self, config: LagTestRuntimeConfig) -> None:
        self.require_lag_test_mode()
        self._ctrl(BM_REQ_VENDOR_OUT, REQ_SEND_RUNTIME_CONFIG, 0, 0, config.pack())

    def launch_lag_test(self) -> None:
        self.require_lag_test_mode()
        self._ctrl(BM_REQ_VENDOR_IN, REQ_LAUNCH_LAG_TEST, 0, 0, 0)

    def _read_core_logs(self, core_id: int) -> list[BinaryLogEntry]:
        hdr = self._ctrl(BM_REQ_VENDOR_IN, REQ_GET_LOG_HEADER, core_id, 0, 8)
        if len(hdr) < 8:
            return []
        head_idx, buf_len = struct.unpack("<II", hdr[:8])
        if buf_len == 0 or buf_len > 1048576:
            return []
        chunks = bytearray()
        num_chunks = math.ceil(buf_len / 64)
        for chunk_idx in range(num_chunks):
            take = min(64, buf_len - chunk_idx * 64)
            part = self._ctrl(BM_REQ_VENDOR_IN, REQ_GET_LOG_CHUNK, core_id, chunk_idx, take)
            if len(part) < take:
                return []
            chunks.extend(part[:take])
        return parse_binary_log_ring(bytes(chunks[:buf_len]), head_idx)

    def collect_capture(self) -> AdapterCapture:
        self.require_lag_test_mode()
        static_data = self.get_static_data()

        count_raw = self._ctrl(BM_REQ_VENDOR_IN, REQ_GET_RUN_COUNT, 0, 0, 1)
        run_count = count_raw[0] if count_raw else 0

        runs: list[LagTestRunInfo] = []
        measures_by_run: list[list[int]] = []
        dynamic_data_by_run: list[DynamicLagTesterData] = []
        dynamic_data = DynamicLagTesterData(milli_per_sof=1.0, max_index=0, photo_config_id=0)

        for _ in range(run_count):
            # Stock firmware pops runs sequentially with wValue=0, wIndex=0:
            # bRequest=28 (RunInfo) -> bRequest=32 (Measures) -> bRequest=31 (DynamicData).
            info_raw = self._ctrl(
                BM_REQ_VENDOR_IN,
                REQ_GET_RUN_INFO,
                0,
                0,
                LagTestRunInfo.STRUCT_SIZE,
            )
            info = LagTestRunInfo.unpack(info_raw)
            measures: list[int] = []
            n = max(info.number_of_measures, 0)
            if info.is_valid():
                for offset in range(0, n, 32):
                    batch = min(32, n - offset)
                    chunk = self._ctrl(
                        BM_REQ_VENDOR_IN,
                        REQ_GET_MEASURES,
                        0,
                        (info.start_index + offset) & 0xFFFF,
                        batch * 2,
                    )
                    count_u16 = min(batch, len(chunk) // 2)
                    measures.extend(struct.unpack_from(f"<{count_u16}H", chunk, 0))
            dyn_raw = self._ctrl(
                BM_REQ_VENDOR_IN, REQ_GET_DYNAMIC_DATA, 0, 0, DynamicLagTesterData.STRUCT_SIZE
            )
            dynamic_data = DynamicLagTesterData.unpack(dyn_raw)
            if info.is_valid():
                runs.append(info)
                measures_by_run.append(measures)
                dynamic_data_by_run.append(dynamic_data)

        waveforms: list[list[int]] = []
        waveform_measure_indices: list[int] = []
        if dynamic_data.max_index > 0:
            last_run = runs[-1] if runs else None
            chart_indices = (
                [
                    last_run.index_chart1,
                    last_run.index_chart2,
                    last_run.index_chart3,
                    last_run.index_chart4,
                ]
                if last_run is not None
                else [0, 1, 2, 3]
            )
            chunks_per_chart = math.ceil(dynamic_data.max_index / 32)
            paired: list[tuple[int, list[int]]] = []
            for chart_id in range(4):
                m_idx = chart_indices[chart_id]
                if last_run is not None and (m_idx == 0xFFFF or m_idx < 0):
                    continue
                samples: list[int] = []
                for chunk_idx in range(chunks_per_chart):
                    raw = self._ctrl(
                        BM_REQ_VENDOR_IN, REQ_GET_MONITOR_CHUNK, chart_id, chunk_idx, 64
                    )
                    samples.extend(struct.unpack_from(f"<{len(raw) // 2}H", raw, 0))
                paired.append((int(m_idx), samples[: dynamic_data.max_index]))
            paired.sort(key=lambda item: item[0])
            waveform_measure_indices = [item[0] for item in paired]
            waveforms = [item[1] for item in paired]

        core0_logs = self._read_core_logs(0)
        core1_logs = self._read_core_logs(1)

        return AdapterCapture(
            static_data=static_data,
            dynamic_data=dynamic_data,
            dynamic_data_by_run=dynamic_data_by_run,
            runs=runs,
            measures_by_run=measures_by_run,
            waveforms=waveforms,
            waveform_measure_indices=waveform_measure_indices,
            core0_logs=core0_logs,
            core1_logs=core1_logs,
        )


class MockAdapterClient:
    """Offline mock Lossless Adapter for automated tests and dry-run previews.

    Never opens any USB device. Produces deterministic, physically realistic
    photodiode latency samples and rise-time waveforms.
    """

    def __init__(
        self,
        *,
        mean_latency_ms: float = 56.5,
        polling_rate_hz: float = 1000.0,
        sample_count: int = 100,
    ) -> None:
        self.mean_latency_ms = mean_latency_ms
        self.polling_rate_hz = polling_rate_hz
        self.sample_count = sample_count
        self.connected = False
        self.launched = False
        self.last_config: LagTestRuntimeConfig | None = None

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def get_device_id(self) -> DeviceId:
        return DeviceId.LAG_TEST_AUTO_MELEE

    def probe_status(self) -> dict[str, Any]:
        static_data = self.get_static_data()
        return {
            "connected": True,
            "device_id": int(DeviceId.LAG_TEST_AUTO_MELEE),
            "device_mode": DeviceId.LAG_TEST_AUTO_MELEE.name,
            "ready_for_lag_test": True,
            "auto_switch_supported": True,
            "can_restore_dolphin": False,
            "board_revision": static_data.board_revision_str,
            "program_version": static_data.program_version_str,
            "message": (
                f"Mock adapter ready in Slippi Lag Test mode "
                f"(board rev {static_data.board_revision_str}, "
                f"firmware v{static_data.program_version_str})."
            ),
        }

    def ensure_lag_test_mode(self, *, log: Any = None) -> ModeSwitchState:
        return ModeSwitchState(initial_mode="lag_test")

    def restore_mode(
        self, state: ModeSwitchState, *, log: Any = None, reclaim_timeout_s: float = 5.0
    ) -> bool:
        return False

    def switch_to_dolphin_mode(self, *, log: Any = None) -> dict[str, Any]:
        return {
            "restored": True,
            "device_mode": DeviceId.SWITCH_DOLPHIN.name,
            "message": "Mock adapter restored to SWITCH_DOLPHIN mode.",
        }

    def get_static_data(self) -> StaticLagTesterData:
        return StaticLagTesterData(
            bootloader_version_bcd=0x0207,
            board_revision_bcd=0x0308,
            lag_test_program_version_bcd=0x05020000,
        )

    def send_runtime_config(self, config: LagTestRuntimeConfig) -> None:
        self.last_config = config

    def launch_lag_test(self) -> None:
        self.launched = True

    def collect_capture(self) -> AdapterCapture:
        # Deterministic uniform spread across ~16.68 ms (59.94 Hz quantization)
        # centered on mean_latency_ms, in 100 us ADC ticks.
        half_span_ms = 8.34
        measures: list[int] = []
        for i in range(self.sample_count):
            frac = (i / max(self.sample_count - 1, 1)) - 0.5
            ms = self.mean_latency_ms + frac * 2.0 * half_span_ms
            measures.append(max(1, int(round(ms * 10.0))))

        # Typical fast IPS / OLED 10%/60%/80%/90% deltas relative to 80% threshold
        delta_count = self.sample_count
        run = LagTestRunInfo(
            start_index=0,
            end_index=self.sample_count,
            delta10=-25 * delta_count,   # avg10 = avg80 - 2.5 ms
            delta60=-8 * delta_count,    # avg60 = avg80 - 0.8 ms
            delta90=7 * delta_count,     # avg90 = avg80 + 0.7 ms
            delta_count=delta_count,
            polling_rate=self.polling_rate_hz,
            index_chart1=10,
            index_chart2=40,
            index_chart3=70,
            index_chart4=95,
            microseconds_between_adc_reads=100,
            number_of_initial_iterations=2,
            black_to_white=1,
            total_length_of_an_initial_iteration_in_us=500000,
            total_length_of_a_steady_state_iteration_in_us=150000,
        )

        # Generate synthetic photodiode rise curves (at least 600 samples / 60 ms @ 100 us,
        # auto-extended so 50-70 ms P+ mock latencies display the complete rise transition).
        # Matches real firmware's 16x-oversampled 12-bit ADC sums (690*16 .. 2850*16).
        wf_len = max(600, int(round(self.mean_latency_ms * 10.0)) + 160)
        waveforms: list[list[int]] = []
        for shift in (-40, -10, 15, 45):
            rise_start = int(round(self.mean_latency_ms * 10.0)) + shift - 25
            curve: list[int] = []
            for t in range(wf_len):
                if t < rise_start:
                    adc = 690 * 16
                elif t < rise_start + 35:
                    frac = (t - rise_start) / 35.0
                    adc = int(round((690 + frac * (2850 - 690)) * 16))
                else:
                    adc = 2850 * 16
                curve.append(adc)
            waveforms.append(curve)

        dyn = DynamicLagTesterData(
            milli_per_sof=1.0,
            max_index=wf_len,
            photo_config_id=1,
        )
        return AdapterCapture(
            static_data=self.get_static_data(),
            dynamic_data=dyn,
            dynamic_data_by_run=[dyn],
            runs=[run],
            measures_by_run=[measures],
            waveforms=waveforms,
            waveform_measure_indices=[
                run.index_chart1,
                run.index_chart2,
                run.index_chart3,
                run.index_chart4,
            ],
            core0_logs=[
                BinaryLogEntry(log_id=1, timestamp_ms=3100, args=()),
                BinaryLogEntry(log_id=2, timestamp_ms=8700, args=()),
            ],
            core1_logs=[
                BinaryLogEntry(log_id=10, timestamp_ms=12000, args=(self.sample_count,)),
            ],
        )
