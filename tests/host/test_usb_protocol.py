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
    REQ_GET_DEVICE_ID,
    REQ_SEND_RUNTIME_CONFIG,
    AdapterProtocolError,
    DeviceId,
    DynamicLagTesterData,
    LagTestRunInfo,
    LagTestRuntimeConfig,
    LibUsbAdapterClient,
    MockAdapterClient,
    StaticLagTesterData,
    format_bcd_version,
    parse_binary_log_ring,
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
        # Strictly verify ONLY the known RAM-only lag-test requests are whitelisted
        self.assertEqual(
            ALLOWED_RAM_ONLY_REQUESTS,
            frozenset({27, 28, 29, 30, 31, 32, 42, 100, 101, 200, 201}),
        )
        client = LibUsbAdapterClient()
        # Any bootloader / flash-write / unknown request must be rejected BEFORE USB dispatch
        for forbidden in (0, 1, 2, 3, 4, 5, 10, 20, 26, 33, 41, 43, 50, 99, 102, 150, 255):
            with self.assertRaises(AdapterProtocolError):
                client._ctrl(BM_REQ_VENDOR_OUT, forbidden, 0, 0, b"\x00")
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
        # Build 3 records: [id, u32 ts, u32 arg, len] (10 bytes) or no-arg (6 bytes)
        r1 = struct.pack("<BI", 1, 1000) + bytes([6])
        r2 = struct.pack("<BII", 2, 2500, 42) + bytes([10])
        r3 = struct.pack("<BI", 3, 4000) + bytes([6])
        stream = r1 + r2 + r3  # 22 bytes total
        # Place into a 32-byte ring wrapping around offset 24
        ring = bytearray(32)
        start = 24
        for i, b in enumerate(stream):
            ring[(start + i) % 32] = b
        head = (start + len(stream)) % 32
        entries = parse_binary_log_ring(bytes(ring), head)
        self.assertEqual(len(entries), 3)
        self.assertEqual([(e.log_id, e.timestamp_ms, e.args) for e in entries], [
            (1, 1000, ()),
            (2, 2500, (42,)),
            (3, 4000, ()),
        ])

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


if __name__ == "__main__":
    unittest.main()
