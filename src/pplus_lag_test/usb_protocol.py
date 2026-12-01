"""RAM-only USB protocol client and offline mock for the Input Integrity Lossless Adapter.

HARDWARE SAFETY GUARANTEE:
This module intentionally implements ONLY volatile RAM-only control transfers
for the stock ``AdapterLagTestAutoMelee`` (Slippi Lag Test) mode on VID 0x057E,
PID 0x0337. It contains NO bootloader commands, NO firmware flashing commands,
and NO non-volatile flash write commands of any kind. Every control transfer is
validated against ``ALLOWED_RAM_ONLY_REQUESTS`` before dispatch.
"""

from __future__ import annotations

import math
import struct
from dataclasses import asdict, dataclass, field
from enum import IntEnum
from typing import Any, Protocol

USB_VID_NINTENDO = 0x057E
USB_PID_GC_ADAPTER = 0x0337
USB_INTERFACE_INDEX = 0

BM_REQ_VENDOR_IN = 0xC0   # Device-to-host, Vendor, Device
BM_REQ_VENDOR_OUT = 0x40  # Host-to-device, Vendor, Device

# RAM-only vendor control request IDs for stock LagTestAutoMelee mode.
# Bootloader / flash write requests are intentionally omitted and forbidden.
REQ_GET_RUN_COUNT = 27
REQ_GET_RUN_INFO = 28
REQ_GET_MONITOR_CHUNK = 29
REQ_GET_STATIC_DATA = 30
REQ_GET_DYNAMIC_DATA = 31
REQ_GET_MEASURES = 32
REQ_GET_DEVICE_ID = 42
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
    REQ_SEND_RUNTIME_CONFIG: BM_REQ_VENDOR_OUT,
    REQ_LAUNCH_LAG_TEST: BM_REQ_VENDOR_IN,
    REQ_GET_LOG_HEADER: BM_REQ_VENDOR_IN,
    REQ_GET_LOG_CHUNK: BM_REQ_VENDOR_IN,
}

ALLOWED_RAM_ONLY_REQUESTS: frozenset[int] = frozenset(ALLOWED_RAM_ONLY_DIRECTIONS)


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


@dataclass(frozen=True)
class BinaryLogEntry:
    """Decoded record from the adapter's RAM binary log ring buffer."""

    log_id: int
    timestamp_ms: int
    args: tuple[int, ...] = ()


def parse_binary_log_ring(buf: bytes, head_index: int) -> list[BinaryLogEntry]:
    """Decode the adapter's backward-linked ring buffer (bRequest=200/201).

    Each record terminates with a trailing ``record_len`` byte at its end;
    walking backward from ``head_index - 1`` yields records newest-first,
    which we reverse to chronological order.
    """
    n = len(buf)
    if n == 0:
        return []
    pos = (head_index - 1) % n
    consumed = 0
    entries: list[BinaryLogEntry] = []

    while consumed < n:
        rec_len = buf[pos]
        if rec_len < 6 or rec_len > 64 or (rec_len - 6) % 4 != 0 or consumed + rec_len > n:
            break
        start = (pos - rec_len + 1) % n
        rec = bytes(buf[(start + i) % n] for i in range(rec_len))
        # Layout: [u8 log_id][u32 timestamp_ms][optional u32 args...][u8 len]
        log_id = rec[0]
        ts_ms = struct.unpack_from("<I", rec, 1)[0]
        arg_bytes = rec[5:-1]
        arg_count = len(arg_bytes) // 4
        args = struct.unpack_from(f"<{arg_count}I", arg_bytes, 0) if arg_count else ()
        entries.append(BinaryLogEntry(log_id=log_id, timestamp_ms=ts_ms, args=args))
        consumed += rec_len
        pos = (start - 1) % n

    entries.reverse()
    return entries


@dataclass
class AdapterCapture:
    """Full dataset collected from the adapter RAM after a lag-test session."""

    static_data: StaticLagTesterData
    dynamic_data: DynamicLagTesterData
    runs: list[LagTestRunInfo]
    measures_by_run: list[list[int]]
    waveforms: list[list[int]] = field(default_factory=list)
    core0_logs: list[BinaryLogEntry] = field(default_factory=list)
    core1_logs: list[BinaryLogEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "static_data": self.static_data.to_dict(),
            "dynamic_data": self.dynamic_data.to_dict(),
            "runs": [r.to_dict() for r in self.runs],
            "measures_by_run": self.measures_by_run,
            "waveforms": self.waveforms,
            "core0_logs": [asdict(e) for e in self.core0_logs],
            "core1_logs": [asdict(e) for e in self.core1_logs],
        }


class AdapterClient(Protocol):
    """Interface for RAM-only Lossless Adapter communication (real USB or mock)."""

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def get_device_id(self) -> DeviceId: ...
    def get_static_data(self) -> StaticLagTesterData: ...
    def send_runtime_config(self, config: LagTestRuntimeConfig) -> None: ...
    def launch_lag_test(self) -> None: ...
    def collect_capture(self) -> AdapterCapture: ...


class LibUsbAdapterClient:
    """RAM-only PyUSB client for stock Lossless Adapter ``LagTestAutoMelee`` mode.

    Requires ``pyusb`` (with libusb-1.0 / WinUSB driver, same driver Dolphin uses).
    Refuses to proceed unless ``DeviceId == LAG_TEST_AUTO_MELEE`` and enforces
    ``ALLOWED_RAM_ONLY_REQUESTS`` on every control transfer.
    """

    def __init__(self, timeout_ms: int = 2000) -> None:
        self.timeout_ms = timeout_ms
        self._dev: Any = None
        self._usb_util: Any = None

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
                f"(only RAM-only lag-test requests are permitted)."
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

        try:
            dev = usb.core.find(
                idVendor=USB_VID_NINTENDO,
                idProduct=USB_PID_GC_ADAPTER,
                backend=backend,
            )
        except Exception as exc:
            raise AdapterProtocolError(
                "No libusb-1.0 backend found. Install libusb-package "
                "(pip install pyusb libusb-package) or install libusb-1.0 on your system: "
                f"{exc}"
            ) from exc

        if dev is None:
            raise AdapterProtocolError(
                "Lossless Adapter (VID 0x057E PID 0x0337) not found. "
                "Verify it is plugged in with the WinUSB driver installed."
            )
        try:
            usb.util.claim_interface(dev, USB_INTERFACE_INDEX)
        except Exception as exc:
            raise AdapterProtocolError(
                f"Could not claim Lossless Adapter USB interface 0 (is Dolphin or "
                f"Lossless Adapter Manager 2 currently open?): {exc}"
            ) from exc
        self._dev = dev
        self._usb_util = usb.util

    def close(self) -> None:
        if self._dev is not None and self._usb_util is not None:
            try:
                self._usb_util.release_interface(self._dev, USB_INTERFACE_INDEX)
            except Exception:
                pass
            try:
                self._usb_util.dispose_resources(self._dev)
            except Exception:
                pass
        self._dev = None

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
                "This tool never writes to adapter flash or changes firmware modes. "
                "Please switch your adapter into Slippi Lag Test mode first (via the adapter "
                "mode button or Input Integrity's Lossless Adapter Manager 2), then re-run."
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
        buf_len, head_idx = struct.unpack("<II", hdr[:8])
        if buf_len == 0 or buf_len > 65536:
            return []
        chunks = bytearray()
        num_chunks = math.ceil(buf_len / 64)
        for chunk_idx in range(num_chunks):
            part = self._ctrl(BM_REQ_VENDOR_IN, REQ_GET_LOG_CHUNK, core_id, chunk_idx, 64)
            chunks.extend(part)
        if len(chunks) < buf_len:
            return []
        return parse_binary_log_ring(bytes(chunks[:buf_len]), head_idx)

    def collect_capture(self) -> AdapterCapture:
        self.require_lag_test_mode()
        static_data = self.get_static_data()

        count_raw = self._ctrl(BM_REQ_VENDOR_IN, REQ_GET_RUN_COUNT, 0, 0, 1)
        run_count = count_raw[0] if count_raw else 0

        runs: list[LagTestRunInfo] = []
        measures_by_run: list[list[int]] = []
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

        waveforms: list[list[int]] = []
        if dynamic_data.max_index > 0:
            chunks_per_chart = math.ceil(dynamic_data.max_index / 32)
            for chart_id in range(4):
                samples: list[int] = []
                for chunk_idx in range(chunks_per_chart):
                    raw = self._ctrl(
                        BM_REQ_VENDOR_IN, REQ_GET_MONITOR_CHUNK, chart_id, chunk_idx, 64
                    )
                    samples.extend(struct.unpack_from(f"<{len(raw) // 2}H", raw, 0))
                waveforms.append(samples[: dynamic_data.max_index])

        core0_logs = self._read_core_logs(0)
        core1_logs = self._read_core_logs(1)

        return AdapterCapture(
            static_data=static_data,
            dynamic_data=dynamic_data,
            runs=runs,
            measures_by_run=measures_by_run,
            waveforms=waveforms,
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
        mean_latency_ms: float = 34.5,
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

        # Generate synthetic 600-sample (60 ms @ 100 us) photodiode rise curves
        waveforms: list[list[int]] = []
        for shift in (-40, -10, 15, 45):
            rise_start = int(round(self.mean_latency_ms * 10.0)) + shift - 25
            curve: list[int] = []
            for t in range(600):
                if t < rise_start:
                    adc = 690
                elif t < rise_start + 35:
                    frac = (t - rise_start) / 35.0
                    adc = int(round(690 + frac * (2850 - 690)))
                else:
                    adc = 2850
                curve.append(adc)
            waveforms.append(curve)

        return AdapterCapture(
            static_data=self.get_static_data(),
            dynamic_data=DynamicLagTesterData(
                milli_per_sof=1.0,
                max_index=600,
                photo_config_id=1,
            ),
            runs=[run],
            measures_by_run=[measures],
            waveforms=waveforms,
            core0_logs=[
                BinaryLogEntry(log_id=1, timestamp_ms=3100, args=()),
                BinaryLogEntry(log_id=2, timestamp_ms=8700, args=()),
            ],
            core1_logs=[
                BinaryLogEntry(log_id=10, timestamp_ms=12000, args=(self.sample_count,)),
            ],
        )
