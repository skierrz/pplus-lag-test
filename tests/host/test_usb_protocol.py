"""Host unit tests for the RAM-only Lossless Adapter USB protocol & safety invariants."""

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.usb_protocol import (  # noqa: E402
    ALLOWED_RAM_ONLY_DIRECTIONS,
    ALLOWED_RAM_ONLY_REQUESTS,
    BM_REQ_VENDOR_IN,
    BM_REQ_VENDOR_OUT,
    BOOTLOADER_CMD_COMMIT_WRITE,
    BOOTLOADER_CMD_INIT_WRITE,
    BOOTLOADER_CMD_QUERY,
    BOOTLOADER_CMD_READ,
    BOOTLOADER_CMD_TRANSMIT_DATA,
    BOOTLOADER_QUERY_REBOOT,
    MODES_PAGE_FLASH_OFFSET,
    MODES_PAGE_SIZE,
    PROGRAM_ID_LAG_TEST_AUTO_MELEE,
    PROGRAM_ID_SWITCH_DOLPHIN,
    REQ_GET_DEVICE_ID,
    REQ_PULL_INTO_CONFIG_MODE,
    REQ_SEND_RUNTIME_CONFIG,
    SELECTED_PROGRAM_PAGE_FLASH_OFFSET,
    USB_PID_CONFIG_MODE,
    USB_PID_GC_ADAPTER,
    USB_VID_CONFIG_MODE,
    USB_VID_NINTENDO,
    AdapterProtocolError,
    BinaryLogEntry,
    DeviceId,
    DynamicLagTesterData,
    LagTestRunInfo,
    LagTestRuntimeConfig,
    LibUsbAdapterClient,
    MockAdapterClient,
    StaticLagTesterData,
    build_bootloader_read_packet,
    build_bootloader_reboot_packet,
    build_select_mode_commit_packet,
    build_select_mode_data_packet,
    build_select_mode_init_packet,
    diagnose_empty_capture,
    format_bcd_version,
    parse_binary_log_ring,
    parse_modes_page,
    parse_selected_mode_index,
)


class UsbProtocolTests(unittest.TestCase):
    def test_struct_sizes_and_roundtrips(self):
        self.assertEqual(struct.calcsize(StaticLagTesterData.STRUCT_FMT), 8)
        self.assertEqual(struct.calcsize(LagTestRuntimeConfig.STRUCT_FMT), 6)
        self.assertEqual(struct.calcsize(LagTestRunInfo.STRUCT_FMT), 48)
        self.assertEqual(struct.calcsize(DynamicLagTesterData.STRUCT_FMT), 11)

        st = StaticLagTesterData(0x0207, 0x0308, 0x05010000)
        self.assertEqual(StaticLagTesterData.unpack(st.pack()), st)
        self.assertEqual(st.board_revision_str, "3.8")
        self.assertEqual(st.program_version_str, "5.1")
        self.assertEqual(format_bcd_version(0x0110, width_bytes=2), "1.10")
        self.assertEqual(format_bcd_version(0x05020100, width_bytes=4), "5.2.1")

        cfg = LagTestRuntimeConfig(0, 0, 1000, 0, 1)
        self.assertEqual(LagTestRuntimeConfig.unpack(cfg.pack()), cfg)

        dyn = DynamicLagTesterData(1.0001, 600, 1)
        unpacked_dyn = DynamicLagTesterData.unpack(dyn.pack())
        self.assertAlmostEqual(unpacked_dyn.milli_per_sof, 1.0001, places=6)
        self.assertEqual(unpacked_dyn.max_index, 600)
        self.assertEqual(unpacked_dyn.photo_config_id, 1)

        run = LagTestRunInfo(
            start_index=0,
            end_index=100,
            delta10=-2500,
            delta60=-800,
            delta90=700,
            delta_count=100,
            polling_rate=1000.0,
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
        self.assertEqual(LagTestRunInfo.unpack(run.pack()), run)
        self.assertTrue(run.is_valid())
        self.assertEqual(run.number_of_measures, 100)

    def test_hardware_safety_only_ram_requests_allowed(self):
        # Strictly verify ONLY the known RAM-only lag-test requests + bRequest=66 (Config mode pull) are whitelisted
        self.assertEqual(
            ALLOWED_RAM_ONLY_REQUESTS,
            frozenset({27, 28, 29, 30, 31, 32, 42, 66, 100, 101, 200, 201}),
        )
        self.assertEqual(ALLOWED_RAM_ONLY_DIRECTIONS[REQ_PULL_INTO_CONFIG_MODE], BM_REQ_VENDOR_IN)
        client = LibUsbAdapterClient()
        # Any BOOTSEL (176) / flash-write / unknown request must be rejected BEFORE USB dispatch
        for forbidden in (0, 1, 2, 3, 4, 5, 10, 20, 26, 33, 41, 43, 50, 65, 67, 99, 102, 150, 176, 255):
            with self.assertRaises(AdapterProtocolError):
                client._ctrl(BM_REQ_VENDOR_OUT, forbidden, 0, 0, b"\x00")
            with self.assertRaises(AdapterProtocolError):
                client._ctrl(BM_REQ_VENDOR_IN, forbidden, 0, 0, 0)
        # Wrong transfer direction (e.g. VENDOR_OUT on a read request) must also be blocked
        for req, allowed_dir in ALLOWED_RAM_ONLY_DIRECTIONS.items():
            wrong_dir = BM_REQ_VENDOR_OUT if allowed_dir == BM_REQ_VENDOR_IN else BM_REQ_VENDOR_IN
            with self.assertRaises(AdapterProtocolError):
                client._ctrl(wrong_dir, req, 0, 0, 0)
        # Only REQ_SEND_RUNTIME_CONFIG (100) is VENDOR_OUT
        out_reqs = {r for r, d in ALLOWED_RAM_ONLY_DIRECTIONS.items() if d == BM_REQ_VENDOR_OUT}
        self.assertEqual(out_reqs, {REQ_SEND_RUNTIME_CONFIG})

    def test_require_lag_test_mode_refuses_non_lag_test_device_ids(self):
        class FakeDev:
            def __init__(self, dev_id: int):
                self.dev_id = dev_id

            def ctrl_transfer(self, bm, req, val, idx, data, timeout=0):
                assert req == REQ_GET_DEVICE_ID
                return bytes([self.dev_id])

        client = LibUsbAdapterClient()
        for bad_id in (0, 1, 3, 4):
            client._dev = FakeDev(bad_id)
            with self.assertRaises(AdapterProtocolError):
                client.require_lag_test_mode()
        client._dev = FakeDev(int(DeviceId.LAG_TEST_AUTO_MELEE))
        self.assertEqual(client.require_lag_test_mode(), DeviceId.LAG_TEST_AUTO_MELEE)

    def test_binary_log_ring_parser_with_wraparound(self):
        # Stock firmware framing: [payload (b bytes)][u8 b], where b excludes the length byte itself.
        # Include:
        #   - 1-byte non-T4 record (id=1: Custom profile present)
        #   - 3-byte non-T4 record with u16 arg (id=21: Board revision = 776)
        #   - 5-byte T4 record (id=18: rumble received @ 16,260,329 us)
        #   - 9-byte T4 chart-overwrite record (id=30 @ 29,097,199 us, measure=16, chart=2)
        p1 = bytes([1])
        p2 = bytes([21]) + struct.pack("<H", 776)
        p3 = struct.pack("<BI", 18, 16_260_329)
        p4 = struct.pack("<BI", 30, 29_097_199) + bytes([16, 0, 0, 2])
        stream = b"".join(p + bytes([len(p)]) for p in (p1, p2, p3, p4))
        # Place into a 32-byte ring wrapping around offset 20
        ring = bytearray(32)
        start = 20
        for i, b in enumerate(stream):
            ring[(start + i) % 32] = b
        head = (start + len(stream)) % 32
        entries = parse_binary_log_ring(bytes(ring), head)
        self.assertEqual(len(entries), 4)
        self.assertEqual(
            [(e.log_id, e.timestamp_us, e.timestamp_ms, e.args) for e in entries],
            [
                (1, None, 0, ()),
                (21, None, 0, (776,)),
                (18, 16_260_329, 16_260, ()),
                (30, 29_097_199, 29_097, (2, 16)),
            ],
        )
        self.assertIn("[Chart 2, measure 16]", entries[3].format_line())
        self.assertEqual(parse_binary_log_ring(b"", 0), [])
        self.assertEqual(parse_binary_log_ring(b"\x00" * 16, 0), [])
        self.assertEqual(parse_binary_log_ring(b"\xFF" * 8, 4), [])

    def test_read_core_logs_header_order_and_short_final_chunk(self):
        # Verify bRequest=200 unpacks (head_idx, buf_len) in that exact order,
        # requests exact remaining bytes on the final chunk (< 64), and parses records.
        p1 = struct.pack("<BI", 15, 11_190_322)  # first poll
        p2 = struct.pack("<BI", 18, 16_260_329)  # rumble received
        p3 = struct.pack("<BI", 19, 21_860_439)  # setup done
        stream = b"".join(p + bytes([len(p)]) for p in (p1, p2, p3))  # 18 bytes
        buf = bytearray(70)  # non-multiple of 64 -> 64-byte chunk + 6-byte final chunk
        buf[0 : len(stream)] = stream
        head_idx = len(stream)
        chunk_sizes: list[int] = []

        class LogDev:
            def ctrl_transfer(self, bm, req, val, idx, data_or_len, timeout=0):
                if req == 200:
                    assert val == 0 and idx == 0 and data_or_len == 8
                    return struct.pack("<II", head_idx, len(buf))
                if req == 201:
                    chunk_sizes.append(int(data_or_len))
                    off = idx * 64
                    return bytes(buf[off : off + int(data_or_len)])
                raise AssertionError(f"unexpected req {req}")

        client = LibUsbAdapterClient()
        client._dev = LogDev()
        logs = client._read_core_logs(0)
        self.assertEqual(chunk_sizes, [64, 6])
        self.assertEqual([e.log_id for e in logs], [15, 18, 19])
        self.assertEqual(logs[1].timestamp_us, 16_260_329)

    def test_diagnose_empty_capture_branches(self):
        e = lambda lid: BinaryLogEntry(log_id=lid, timestamp_ms=0)
        self.assertIn("No adapter diagnostic logs", diagnose_empty_capture([], []))
        self.assertIn("never received USB polls", diagnose_empty_capture([e(2), e(4)], [e(20)]))
        self.assertIn("boot-ready rumble was not received", diagnose_empty_capture([e(15), e(16)], [e(20)]))
        self.assertIn("~6s setup sequence", diagnose_empty_capture([e(15), e(18)], [e(20)]))
        self.assertIn("button on the Lossless Adapter was not pressed", diagnose_empty_capture([e(15), e(18), e(19)], [e(20)]))
        self.assertIn("before pressing the adapter button a second time", diagnose_empty_capture([e(15), e(18), e(19), e(9), e(14)], [e(24)]))
        self.assertIn("enough black/white contrast", diagnose_empty_capture([e(15), e(18), e(19), e(9), e(11)], [e(24), e(25)]))
        self.assertIn("0 valid measures", diagnose_empty_capture([e(15), e(18), e(19), e(9), e(11)], [e(24), e(26), e(25)]))
        # Core 0 Start (9) without Stop (11) when Core 1 logs are empty must still report missing second press
        self.assertIn("before pressing the adapter button a second time", diagnose_empty_capture([e(15), e(18), e(19), e(9)], []))
        # Prior-run ring entries before the latest BEGIN LAG TESTING (41) must not mask latest-run failures
        prior_c0 = [
            BinaryLogEntry(41, 1000, (), 1_000_000),
            BinaryLogEntry(15, 2000, (), 2_000_000),
            BinaryLogEntry(18, 3000, (), 3_000_000),
            BinaryLogEntry(19, 8000, (), 8_000_000),
            BinaryLogEntry(9, 10000, (), 10_000_000),
            BinaryLogEntry(14, 15000, (), 15_000_000),
            BinaryLogEntry(41, 60000, (), 60_000_000),
            BinaryLogEntry(15, 62000, (), 62_000_000),
        ]
        prior_c1 = [
            BinaryLogEntry(24, 10000, (), 10_000_000),
            BinaryLogEntry(25, 15000, (), 15_000_000),
        ]
        self.assertIn("boot-ready rumble was not received", diagnose_empty_capture(prior_c0, prior_c1))

        # Short intermediate USB chunk in _read_core_logs aborts immediately instead of looping
        calls = 0

        class ShortChunkDev:
            def ctrl_transfer(self, bm, req, val, idx, data_or_len, timeout=0):
                nonlocal calls
                calls += 1
                if req == 200:
                    return struct.pack("<II", 64, 512)
                if req == 201:
                    return b"\x00" * 10  # short chunk (< 64)
                raise AssertionError(f"unexpected req {req}")

        c_short = LibUsbAdapterClient()
        c_short._dev = ShortChunkDev()
        self.assertEqual(c_short._read_core_logs(0), [])
        self.assertEqual(calls, 2)  # 1 header + 1 short chunk -> immediate abort

    def test_mock_adapter_client_workflow(self):
        mock = MockAdapterClient(mean_latency_ms=33.0, sample_count=80)
        mock.connect()
        self.assertEqual(mock.get_device_id(), DeviceId.LAG_TEST_AUTO_MELEE)
        mock.send_runtime_config(LagTestRuntimeConfig())
        mock.launch_lag_test()
        mock.close()
        mock.connect()
        cap = mock.collect_capture()
        mock.close()
        self.assertEqual(len(cap.runs), 1)
        self.assertEqual(len(cap.measures_by_run[0]), 80)
        self.assertEqual(len(cap.waveforms), 4)
        self.assertEqual(len(cap.waveforms[0]), 600)

    def test_libusb_collect_capture_fifo_transfer_order(self):
        # Verify exact USB transfer sequence: 27 -> (28(0,0) -> 32 -> 31(0,0)) * N -> 29 -> 200
        run0 = LagTestRunInfo(
            start_index=0,
            end_index=4,
            delta10=-40,
            delta60=-12,
            delta90=8,
            delta_count=4,
            polling_rate=1000.0,
            index_chart1=0,
            index_chart2=1,
            index_chart3=2,
            index_chart4=3,
            microseconds_between_adc_reads=100,
            number_of_initial_iterations=2,
            black_to_white=1,
            total_length_of_an_initial_iteration_in_us=500000,
            total_length_of_a_steady_state_iteration_in_us=150000,
        )
        dyn0 = DynamicLagTesterData(1.0, 4, 1)
        st0 = StaticLagTesterData(0x0207, 0x0308, 0x05020000)
        calls: list[tuple[int, int, int, int]] = []

        class RecordingDev:
            def ctrl_transfer(self, bm, req, val, idx, data_or_len, timeout=0):
                calls.append((bm, req, val, idx))
                if req == 42:
                    return bytes([int(DeviceId.LAG_TEST_AUTO_MELEE)])
                if req == 30:
                    return st0.pack()
                if req == 27:
                    return bytes([1])
                if req == 28:
                    assert val == 0 and idx == 0
                    return run0.pack()
                if req == 32:
                    return struct.pack("<4H", 310, 315, 320, 325)
                if req == 31:
                    assert val == 0 and idx == 0
                    return dyn0.pack()
                if req == 29:
                    return struct.pack("<32H", *([1500] * 32))
                if req == 200:
                    return struct.pack("<II", 0, 0)
                raise AssertionError(f"unexpected request {req}")

        client = LibUsbAdapterClient()
        client._dev = RecordingDev()
        cap = client.collect_capture()
        self.assertEqual(len(cap.runs), 1)
        self.assertEqual(cap.measures_by_run, [[310, 315, 320, 325]])
        self.assertEqual(len(cap.waveforms), 4)
        self.assertEqual(len(cap.waveforms[0]), 4)
        # Ensure 27 precedes 28, 28 precedes 32, and 32 precedes 31
        reqs = [r for _, r, _, _ in calls]
        self.assertLess(reqs.index(27), reqs.index(28))
        self.assertLess(reqs.index(28), reqs.index(32))
        self.assertLess(reqs.index(32), reqs.index(31))
        self.assertLess(reqs.index(31), reqs.index(29))

    def test_configuration_mode_packet_builders_and_safety_guards(self):
        # ModesPage parser handles dense, sparse, uninitialized, and short buffers
        page = bytearray(b"\xff" * MODES_PAGE_SIZE)
        struct.pack_into("<BBBBHH", page, 0 * 8, 0, 0, PROGRAM_ID_SWITCH_DOLPHIN, 1, 0, 0xFFFF)
        struct.pack_into("<BBBBHH", page, 2 * 8, 0, 3, PROGRAM_ID_LAG_TEST_AUTO_MELEE, 2, 1, 0xFFFF)
        slots = parse_modes_page(bytes(page))
        self.assertEqual(len(slots), 2)
        self.assertEqual((slots[0].index, slots[0].program_id), (0, PROGRAM_ID_SWITCH_DOLPHIN))
        self.assertEqual((slots[1].index, slots[1].program_id, slots[1].config_id), (2, PROGRAM_ID_LAG_TEST_AUTO_MELEE, 3))
        self.assertEqual(parse_modes_page(b"\x00\x01"), [])

        # SelectedProgramPage byte decode (byte 0 if != 0xFF else byte 1)
        self.assertEqual(parse_selected_mode_index(bytes([1, 0xFF, 0xFF])), 1)
        self.assertEqual(parse_selected_mode_index(bytes([0xFF, 2, 0xFF])), 2)
        self.assertEqual(parse_selected_mode_index(bytes([2])), 2)
        self.assertIsNone(parse_selected_mode_index(bytes([0xFF, 0xFF])))
        self.assertIsNone(parse_selected_mode_index(b""))

        # Bootloader READ allows ONLY 0x1C000 and 0x1F000
        pkt_sel = build_bootloader_read_packet(7, SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 64)
        self.assertEqual(len(pkt_sel), 64)
        self.assertEqual(
            struct.unpack_from("<BBHII", pkt_sel, 0),
            (BOOTLOADER_CMD_READ, 7, 0, SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 64),
        )
        pkt_modes = build_bootloader_read_packet(9, MODES_PAGE_FLASH_OFFSET, MODES_PAGE_SIZE)
        self.assertEqual(len(pkt_modes), 64)
        for bad_offset in (0, 0x1000, 118784, 122880, 131072, 4026368):
            with self.assertRaises(AdapterProtocolError):
                build_bootloader_read_packet(1, bad_offset, 64)
        for bad_len in (0, -1, MODES_PAGE_SIZE + 1):
            with self.assertRaises(AdapterProtocolError):
                build_bootloader_read_packet(1, SELECTED_PROGRAM_PAGE_FLASH_OFFSET, bad_len)

        # INIT_WRITE is hardcoded strictly to 1 byte at SELECTED_PROGRAM_PAGE_FLASH_OFFSET (0x1C000)
        init_pkt = build_select_mode_init_packet()
        self.assertEqual(len(init_pkt), 64)
        self.assertEqual(
            struct.unpack_from("<BBBBIIB", init_pkt, 0),
            (BOOTLOADER_CMD_INIT_WRITE, 0, 0, 0, SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 1, 0),
        )

        # TRANSMIT_DATA rejects out-of-range indices (0xFF is reserved for erased flash)
        data_pkt = build_select_mode_data_packet(42, 3)
        self.assertEqual(len(data_pkt), 64)
        self.assertEqual(
            struct.unpack_from("<BBHB", data_pkt, 0),
            (BOOTLOADER_CMD_TRANSMIT_DATA, 42, 1, 3),
        )
        for bad_idx in (-1, 255, 256):
            with self.assertRaises(AdapterProtocolError):
                build_select_mode_data_packet(42, bad_idx)

        commit_pkt = build_select_mode_commit_packet(42)
        self.assertEqual(len(commit_pkt), 64)
        self.assertEqual(struct.unpack_from("<BBH", commit_pkt, 0), (BOOTLOADER_CMD_COMMIT_WRITE, 42, 1))

        reboot_pkt = build_bootloader_reboot_packet()
        self.assertEqual(len(reboot_pkt), 64)
        self.assertEqual(struct.unpack_from("<BB", reboot_pkt, 0), (BOOTLOADER_CMD_QUERY, BOOTLOADER_QUERY_REBOOT))

    def test_auto_mode_switch_restore_and_probe_lifecycle(self):
        from unittest.mock import patch

        class FakeAdapterBus:
            """In-memory simulator for Lossless Adapter 057E:0337 + 2E8A:102B mode transitions."""

            def __init__(
                self,
                *,
                mode: str,
                slots: list[tuple[int, int]],
                selected_idx: int,
                device_id_override: int | None = None,
                aplt_program_id: int = 99,
            ):
                self.mode = mode  # "game" | "config"
                self.slots = slots  # list of (slot_index, program_id)
                self.selected_idx = selected_idx
                self.device_id_override = device_id_override
                self.aplt_program_id = aplt_program_id
                self.claimed_handles = 0
                self.claim_events = 0
                self.dispose_events = 0
                self.pull_count = 0
                self.writes_recorded: list[tuple[int, int, bytes]] = []
                self._rx_queue: list[bytes] = []
                self._pending_write: dict[str, int | bytearray] | None = None
                self._static = StaticLagTesterData(0x0207, 0x0308, 0x05020000)

            def _build_modes_page(self) -> bytes:
                page = bytearray(b"\xff" * MODES_PAGE_SIZE)
                for idx, prog_id in self.slots:
                    struct.pack_into("<BBBBHH", page, idx * 8, 0, 0, prog_id, 1, 0, 0xFFFF)
                return bytes(page)

            def _current_device_id(self) -> int:
                if self.device_id_override is not None:
                    return self.device_id_override
                for idx, prog_id in self.slots:
                    if idx == self.selected_idx:
                        if prog_id == PROGRAM_ID_LAG_TEST_AUTO_MELEE:
                            return int(DeviceId.LAG_TEST_AUTO_MELEE)
                        if prog_id == PROGRAM_ID_SWITCH_DOLPHIN:
                            return int(DeviceId.SWITCH_DOLPHIN)
                        if prog_id == self.aplt_program_id:
                            return int(DeviceId.APLT)
                return int(DeviceId.NO_RESPONSE)

            def make_client(self) -> LibUsbAdapterClient:
                bus = self

                class FakeUsbUtil:
                    def claim_interface(self, dev, iface):
                        bus.claimed_handles += 1
                        bus.claim_events += 1

                    def release_interface(self, dev, iface):
                        assert bus.claimed_handles > 0, "double release_interface detected"
                        bus.claimed_handles -= 1

                    def dispose_resources(self, dev):
                        bus.dispose_events += 1

                class FakeGameDev:
                    def get_active_configuration(self):
                        return type("Cfg", (), {"bConfigurationValue": 1})()

                    def ctrl_transfer(self, bm, req, val, idx, data_or_len, timeout=0):
                        if req == REQ_GET_DEVICE_ID:
                            return bytes([bus._current_device_id()])
                        if req == 30:
                            return bus._static.pack()
                        if req == REQ_PULL_INTO_CONFIG_MODE:
                            bus.pull_count += 1
                            bus.mode = "config"
                            raise RuntimeError("USB disconnect on reboot")
                        raise AssertionError(f"Unexpected game-mode request {req}")

                class FakeConfigDev:
                    def get_active_configuration(self):
                        return type("Cfg", (), {"bConfigurationValue": 1})()

                    def write(self, ep, payload, timeout=0):
                        raw = bytes(payload)
                        cmd = raw[0]
                        if cmd == BOOTLOADER_CMD_READ:
                            _, tok, _, offset, length = struct.unpack_from("<BBHII", raw, 0)
                            if offset == SELECTED_PROGRAM_PAGE_FLASH_OFFSET:
                                data = bytes([bus.selected_idx]) + b"\xff" * max(0, length - 1)
                            elif offset == MODES_PAGE_FLASH_OFFSET:
                                data = bus._build_modes_page()[:length]
                            else:
                                raise AssertionError(f"Disallowed read offset 0x{offset:X}")
                            pkt_num = 1
                            for pos in range(0, length, 60):
                                chunk = data[pos : pos + 60]
                                pkt = struct.pack("<BBH", BOOTLOADER_CMD_READ, tok, pkt_num) + chunk
                                bus._rx_queue.append(pkt.ljust(64, b"\x00"))
                                pkt_num += 1
                        elif cmd == BOOTLOADER_CMD_INIT_WRITE:
                            _, _, _, _, offset, length, _ = struct.unpack_from("<BBBBIIB", raw, 0)
                            assert offset == SELECTED_PROGRAM_PAGE_FLASH_OFFSET and length == 1
                            bus._pending_write = {"offset": offset, "length": length, "token": 77, "data": bytearray()}
                            bus._rx_queue.append(bytes([BOOTLOADER_CMD_INIT_WRITE, 0, 77]).ljust(64, b"\x00"))
                        elif cmd == BOOTLOADER_CMD_TRANSMIT_DATA:
                            _, tok, pkt_num, byte_val = struct.unpack_from("<BBHB", raw, 0)
                            assert bus._pending_write is not None
                            assert tok == bus._pending_write["token"] and pkt_num == 1
                            bus._pending_write["data"].append(byte_val)
                        elif cmd == BOOTLOADER_CMD_COMMIT_WRITE:
                            _, tok, total_pkts = struct.unpack_from("<BBH", raw, 0)
                            assert bus._pending_write is not None
                            assert tok == bus._pending_write["token"] and total_pkts == 1
                            written = bytes(bus._pending_write["data"])
                            bus.writes_recorded.append(
                                (int(bus._pending_write["offset"]), int(bus._pending_write["length"]), written)
                            )
                            bus.selected_idx = written[0]
                            bus._pending_write = None
                            bus._rx_queue.append(bytes([BOOTLOADER_CMD_COMMIT_WRITE, 0]).ljust(64, b"\x00"))
                        elif cmd == BOOTLOADER_CMD_QUERY and raw[1] == BOOTLOADER_QUERY_REBOOT:
                            bus.mode = "game"
                            raise RuntimeError("USB disconnect on reboot")
                        else:
                            raise AssertionError(f"Unexpected config command {cmd}")
                        return len(raw)

                    def read(self, ep, size, timeout=0):
                        if not bus._rx_queue:
                            raise TimeoutError("no pending rx")
                        return bus._rx_queue.pop(0)

                class TestClient(LibUsbAdapterClient):
                    def _find_usb_device(self, vid: int, pid: int):
                        if vid == USB_VID_CONFIG_MODE and pid == USB_PID_CONFIG_MODE and bus.mode == "config":
                            return FakeConfigDev(), FakeUsbUtil()
                        if vid == USB_VID_NINTENDO and pid == USB_PID_GC_ADAPTER and bus.mode == "game":
                            return FakeGameDev(), FakeUsbUtil()
                        return None, FakeUsbUtil()

                return TestClient()

        with patch("pplus_lag_test.usb_protocol.time.sleep", return_value=None):
            # Scenario A: SWITCH_DOLPHIN (custom slot #1) -> auto-switch -> LAG_TEST (#2) -> auto-restore -> slot #1
            bus_a = FakeAdapterBus(
                mode="game",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN), (1, PROGRAM_ID_SWITCH_DOLPHIN), (2, PROGRAM_ID_LAG_TEST_AUTO_MELEE)],
                selected_idx=1,
            )
            client_a = bus_a.make_client()
            st_a = client_a.probe_status()
            self.assertEqual(st_a["device_mode"], "SWITCH_DOLPHIN")
            self.assertTrue(st_a["ready_for_lag_test"])
            self.assertTrue(st_a["auto_switch_supported"])
            self.assertFalse(st_a["can_restore_dolphin"])
            self.assertEqual(bus_a.claimed_handles, 0)

            sw_state = client_a.ensure_lag_test_mode()
            self.assertEqual(sw_state.initial_mode, "switch_dolphin")
            self.assertTrue(sw_state.switched_from_game_to_config)
            self.assertTrue(sw_state.switched_from_config_to_lag_test)
            self.assertEqual(sw_state.restore_mode_index, 1)
            self.assertEqual(sw_state.lag_test_mode_index, 2)
            self.assertEqual(bus_a.selected_idx, 2)
            self.assertEqual(bus_a.mode, "game")
            self.assertEqual(bus_a.claimed_handles, 0)

            restored = client_a.restore_mode(sw_state)
            self.assertTrue(restored)
            self.assertEqual(bus_a.selected_idx, 1)
            self.assertEqual(bus_a.mode, "game")
            self.assertEqual(bus_a.claimed_handles, 0)
            # Every single config write was strictly 1 byte at 0x1C000
            self.assertEqual(
                bus_a.writes_recorded,
                [
                    (SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 1, b"\x02"),
                    (SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 1, b"\x01"),
                ],
            )

            # Scenario B: Already in LAG_TEST_AUTO_MELEE -> no pull, handle released, manual switch_to_dolphin_mode works
            bus_b = FakeAdapterBus(
                mode="game",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN), (1, PROGRAM_ID_LAG_TEST_AUTO_MELEE)],
                selected_idx=1,
            )
            client_b = bus_b.make_client()
            st_b = client_b.ensure_lag_test_mode()
            self.assertEqual(st_b.initial_mode, "lag_test")
            self.assertFalse(st_b.switched_from_game_to_config)
            self.assertEqual(bus_b.pull_count, 0)
            self.assertEqual(bus_b.claimed_handles, 0)

            res_sw = client_b.switch_to_dolphin_mode()
            self.assertTrue(res_sw["restored"])
            self.assertEqual(res_sw["device_mode"], "SWITCH_DOLPHIN")
            self.assertEqual(bus_b.selected_idx, 0)
            self.assertEqual(bus_b.claimed_handles, 0)

            # Calling switch_to_dolphin_mode when already in SWITCH_DOLPHIN is a no-op and releases handle
            res_sw2 = client_b.switch_to_dolphin_mode()
            self.assertTrue(res_sw2["restored"])
            self.assertEqual(bus_b.claimed_handles, 0)

            # Scenario C: Starts in CONFIG_MODE -> launches LAG_TEST -> restores back to CONFIG_MODE
            bus_c = FakeAdapterBus(
                mode="config",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN), (1, PROGRAM_ID_LAG_TEST_AUTO_MELEE)],
                selected_idx=0,
            )
            client_c = bus_c.make_client()
            probe_c = client_c.probe_status()
            self.assertEqual(probe_c["device_mode"], "CONFIG_MODE")
            self.assertTrue(probe_c["ready_for_lag_test"])
            self.assertTrue(probe_c["can_restore_dolphin"])
            self.assertEqual(bus_c.claimed_handles, 0)

            sw_c = client_c.ensure_lag_test_mode()
            self.assertEqual(sw_c.initial_mode, "config_mode")
            self.assertFalse(sw_c.switched_from_game_to_config)
            self.assertTrue(sw_c.switched_from_config_to_lag_test)
            self.assertEqual(bus_c.mode, "game")
            self.assertEqual(bus_c.selected_idx, 1)

            self.assertTrue(client_c.restore_mode(sw_c))
            self.assertEqual(bus_c.mode, "config")
            # SelectedProgramPage 0x1C000 must be restored back to original slot #0 (zero net mutation)
            self.assertEqual(bus_c.selected_idx, 0)
            self.assertEqual(bus_c.claimed_handles, 0)
            self.assertEqual(bus_c.claim_events, bus_c.dispose_events)

            # Scenario D: Missing LAG_TEST_AUTO_MELEE slot restores previous slot #1 before raising
            bus_d = FakeAdapterBus(
                mode="game",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN), (1, PROGRAM_ID_SWITCH_DOLPHIN)],
                selected_idx=1,
            )
            client_d = bus_d.make_client()
            with self.assertRaises(AdapterProtocolError) as ctx_d:
                client_d.ensure_lag_test_mode()
            self.assertIn("not installed", str(ctx_d.exception))
            self.assertEqual(bus_d.mode, "game")
            self.assertEqual(bus_d.selected_idx, 1)
            self.assertEqual(bus_d.claimed_handles, 0)
            self.assertEqual(bus_d.claim_events, bus_d.dispose_events)

            # Scenario E: Non-Lossless adapter (DeviceId.NO_RESPONSE) raises without sending bRequest=66
            bus_e = FakeAdapterBus(
                mode="game",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN)],
                selected_idx=0,
                device_id_override=int(DeviceId.NO_RESPONSE),
            )
            client_e = bus_e.make_client()
            with self.assertRaises(AdapterProtocolError):
                client_e.ensure_lag_test_mode()
            self.assertEqual(bus_e.pull_count, 0)
            self.assertEqual(bus_e.claimed_handles, 0)
            self.assertEqual(bus_e.claim_events, bus_e.dispose_events)

            # Scenario F: APLT roundtrip (probe can_restore_dolphin=True, restore returns to APLT slot)
            bus_f = FakeAdapterBus(
                mode="game",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN), (1, 99), (2, PROGRAM_ID_LAG_TEST_AUTO_MELEE)],
                selected_idx=1,
                aplt_program_id=99,
            )
            client_f = bus_f.make_client()
            probe_f = client_f.probe_status()
            self.assertEqual(probe_f["device_mode"], "APLT")
            self.assertTrue(probe_f["can_restore_dolphin"])
            sw_f = client_f.ensure_lag_test_mode()
            self.assertEqual(sw_f.initial_mode, "aplt")
            self.assertEqual(bus_f.selected_idx, 2)
            self.assertTrue(client_f.restore_mode(sw_f))
            self.assertEqual(bus_f.selected_idx, 1)
            self.assertEqual(bus_f.mode, "game")
            self.assertEqual(bus_f.claimed_handles, 0)

            # Scenario G: switch_to_dolphin_mode refuses to reboot when no SWITCH_DOLPHIN slot exists
            bus_g = FakeAdapterBus(
                mode="config",
                slots=[(0, PROGRAM_ID_LAG_TEST_AUTO_MELEE)],
                selected_idx=0,
            )
            client_g = bus_g.make_client()
            with self.assertRaises(AdapterProtocolError) as ctx_g:
                client_g.switch_to_dolphin_mode()
            self.assertIn("No Switch/Dolphin mode slot", str(ctx_g.exception))
            self.assertEqual(bus_g.writes_recorded, [])
            self.assertEqual(bus_g.claimed_handles, 0)

            # Scenario H: _wait_for_game_device timeout after launching Lag Test rolls back to slot #0
            bus_h = FakeAdapterBus(
                mode="game",
                slots=[(0, PROGRAM_ID_SWITCH_DOLPHIN), (1, PROGRAM_ID_LAG_TEST_AUTO_MELEE)],
                selected_idx=0,
            )
            client_h = bus_h.make_client()
            orig_wait = client_h._wait_for_game_device
            first_wait = {"done": False}

            def fail_first_wait(*, expected_ids, timeout_s=8.0):
                if not first_wait["done"] and DeviceId.LAG_TEST_AUTO_MELEE in expected_ids:
                    first_wait["done"] = True
                    raise AdapterProtocolError("simulated lag-test enum timeout")
                return orig_wait(expected_ids=expected_ids, timeout_s=timeout_s)

            client_h._wait_for_game_device = fail_first_wait  # type: ignore[method-assign]
            with self.assertRaises(AdapterProtocolError):
                client_h.ensure_lag_test_mode()
            self.assertEqual(bus_h.mode, "game")
            self.assertEqual(bus_h.selected_idx, 0)
            self.assertEqual(bus_h.claimed_handles, 0)

            # Scenario I: Short bulk write (< 64 bytes) raises AdapterProtocolError & short final READ succeeds
            class ShortWriteDev:
                def write(self, ep, payload, timeout=0):
                    return 32

            with self.assertRaises(AdapterProtocolError) as ctx_sw:
                LibUsbAdapterClient._config_write_exact(
                    ShortWriteDev(), b"\x00" * 64, timeout_ms=100, label="test"
                )
            self.assertIn("short USB bulk write", str(ctx_sw.exception))

            class ShortFinalReadDev:
                def write(self, ep, payload, timeout=0):
                    return len(payload)

                def read(self, ep, size, timeout=0):
                    # Valid 2-byte payload in a 6-byte final USB reply (header 4B + 2B data)
                    return struct.pack("<BBH", BOOTLOADER_CMD_READ, 0, 1) + bytes([3, 0xFF])

            c_read = LibUsbAdapterClient()
            self.assertEqual(
                c_read._config_read_bytes(ShortFinalReadDev(), SELECTED_PROGRAM_PAGE_FLASH_OFFSET, 2),
                bytes([3, 0xFF]),
            )


if __name__ == "__main__":
    unittest.main()
