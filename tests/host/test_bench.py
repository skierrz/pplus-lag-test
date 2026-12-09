"""Host unit tests for automated software benchmarking, DXGI/PresentMon parsing, and GUI bench API."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.analysis import render_html_report  # noqa: E402
from pplus_lag_test.bench import (  # noqa: E402
    BenchConfig,
    PresentMonRecorder,
    PresentTelemetrySummary,
    SDL_SCANCODE_C,
    SDL_SCANCODE_X,
    _hidden_subprocess_kwargs,
    _normalize_emissary_backend,
    _read_text_auto,
    analyze_software_samples,
    build_emissary_keyboard_bindings_dat,
    compute_frame_pacing_summary,
    parse_presentmon_csv,
    present_telemetry_diagnostics,
    render_bench_html_report,
    run_benchmark_matrix,
)
from pplus_lag_test.cli import main as cli_main  # noqa: E402
from pplus_lag_test.gui import create_server  # noqa: E402
from pplus_lag_test.runner import build_report_from_capture  # noqa: E402
from pplus_lag_test.usb_protocol import MockAdapterClient  # noqa: E402


def _http_req(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status), dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return int(err.code), dict(err.headers.items()), err.read()


class BenchUnitTests(unittest.TestCase):
    def test_emissary_keyboard_bindings_dat_exact_binary_layout(self):
        raw = build_emissary_keyboard_bindings_dat(scancode_a=SDL_SCANCODE_X, scancode_x=SDL_SCANCODE_C)
        # 32-byte aligned header + 4 ports * (1 byte active + 12*8 button structs + 10*8 axis structs)
        expected_port_bytes = 1 + 12 * 8 + 10 * 8
        self.assertEqual(len(raw), 32 + 4 * expected_port_bytes)
        self.assertEqual(raw[:4], b"KBND")
        self.assertEqual(struct.unpack_from("<i", raw, 4)[0], 3)
        self.assertEqual(raw[8:32], b"\x00" * 24)

        # Port 0 active, Button 0 = A (0x0100) -> scancode X (27), Button 2 = X (0x0400) -> scancode C (6)
        self.assertEqual(raw[32], 1)
        sc_a, mask_a = struct.unpack_from("<iH", raw, 33)
        self.assertEqual((sc_a, mask_a), (SDL_SCANCODE_X, 0x0100))
        sc_x, mask_x = struct.unpack_from("<iH", raw, 33 + 2 * 8)
        self.assertEqual((sc_x, mask_x), (SDL_SCANCODE_C, 0x0400))

        # Ports 1..3 inactive
        for port in (1, 2, 3):
            self.assertEqual(raw[32 + port * expected_port_bytes], 0)

    def test_parse_presentmon_csv_v1_and_v2_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as td:
            # PresentMon v2 CSV format (with initial warm-up seconds to skip + Composed: Flip + hitch)
            csv_v2 = Path(td) / "pm_v2.csv"
            rows = [
                "Application,ProcessID,SwapChainAddress,PresentRuntime,SyncInterval,PresentFlags,AllowsTearing,PresentMode,TimeInSeconds,MsBetweenPresents,MsInPresentAPI,MsBetweenDisplayChange,MsUntilRenderComplete,MsUntilDisplayed,Dropped",
                "Dolphin.exe,1234,0x1,Vulkan,0,0,1,Composed: Flip,0.50,80.0,1.0,80.0,2.0,30.0,1",
                "Dolphin.exe,1234,0x1,Vulkan,0,0,1,Composed: Flip,1.50,45.0,1.0,45.0,2.0,30.0,0",
            ]
            t = 3.0
            for i in range(65):
                ft = 28.5 if i == 10 else 16.68
                rows.append(
                    f"Dolphin.exe,1234,0x1,Vulkan,0,0,1,Composed: Flip,{t:.3f},{ft:.3f},0.25,{ft:.3f},1.40,24.5,0"
                )
                t += ft / 1000.0
            csv_v2.write_text("\n".join(rows) + "\n", encoding="utf-8")

            summary = parse_presentmon_csv(csv_v2, skip_initial_seconds=2.0)
            self.assertIsNotNone(summary)
            assert summary is not None
            self.assertEqual(summary.source, "presentmon")
            self.assertEqual(summary.frames_captured, 65)
            self.assertEqual(summary.dropped_frames, 0)
            self.assertEqual(summary.stutters_over_25ms, 1)
            self.assertEqual(summary.primary_present_mode, "Composed: Flip")
            self.assertAlmostEqual(summary.gpu_render_avg_ms or 0.0, 1.40, places=2)
            self.assertAlmostEqual(summary.display_latency_avg_ms or 0.0, 24.5, places=2)

            diags = present_telemetry_diagnostics(summary)
            titles = " | ".join(d["title"] for d in diags)
            self.assertIn("Windows DWM composition active", titles)
            self.assertIn("Frame-pacing hitches detected", titles)
            self.assertIn("High Present-to-Display queue", titles)

            # PresentMon v2 modern header names (GPULatency must NOT be conflated with GPUBusy;
            # DisplayLatency > 22 ms must NOT fire the MsUntilDisplayed Present-queue warning)
            csv_v1 = Path(td) / "pm_v1.csv"
            rows1 = ["Application,ProcessID,PresentMode,TimeInSeconds,FrameTime,GPULatency,GPUBusy,DisplayLatency,Dropped"]
            t = 0.0
            for _ in range(70):
                rows1.append(f"WiiCompiled.exe,999,Hardware: Independent Flip,{t:.3f},16.68,5.50,0.85,25.2,0")
                t += 0.01668
            csv_v1.write_text("\n".join(rows1) + "\n", encoding="utf-8")
            s1 = parse_presentmon_csv(csv_v1, skip_initial_seconds=0.0)
            self.assertIsNotNone(s1)
            assert s1 is not None
            self.assertEqual(s1.primary_present_mode, "Hardware: Independent Flip")
            self.assertAlmostEqual(s1.gpu_render_avg_ms or 0.0, 0.85, places=2)
            self.assertEqual(s1.display_latency_label, "DisplayLatency")
            d1 = present_telemetry_diagnostics(s1)
            self.assertTrue(any(d["severity"] == "pass" and "Direct hardware flip" in d["title"] for d in d1))
            self.assertTrue(any(d["severity"] == "pass" and "Tight frame pacing" in d["title"] for d in d1))
            self.assertFalse(any("High Present-to-Display queue" in d["title"] for d in d1))

            rehydrated = PresentTelemetrySummary.from_dict(s1.to_dict())
            self.assertIsNotNone(rehydrated)
            assert rehydrated is not None
            self.assertEqual(rehydrated.frames_captured, 70)
            self.assertEqual(rehydrated.display_latency_label, "DisplayLatency")
            self.assertEqual(rehydrated.primary_present_mode, "Hardware: Independent Flip")

            # PresentMon 2.6.0 exact CSV headers (TimeInMs in milliseconds + MsGPUTime + MsUntilDisplayed)
            csv_26 = Path(td) / "pm_260.csv"
            rows26 = [
                "Application,ProcessID,SwapChainAddress,PresentRuntime,SyncInterval,PresentFlags,AllowsTearing,PresentMode,TimeInMs,MsBetweenPresents,MsInPresentAPI,MsUntilDisplayed,CPUStartTimeInMs,MsGPULatency,MsGPUTime,MsGPUBusy",
                # Initial 1500 ms warm-up with 90 ms load hitch -> must be skipped by skip_initial_seconds=2.0
                "WiiCompiled.exe,100,0x1,DXGI,0,512,1,Hardware: Independent Flip,1000.0,90.0,1.0,25.0,999.0,5.0,2.0,2.0",
                "WiiCompiled.exe,100,0x1,DXGI,0,512,1,Hardware: Independent Flip,2500.0,85.0,1.0,25.0,2499.0,5.0,2.0,2.0",
            ]
            t_ms = 3500.0
            for _ in range(62):
                rows26.append(
                    f"WiiCompiled.exe,100,0x1,DXGI,0,512,1,Hardware: Independent Flip,{t_ms:.2f},16.68,0.22,4.10,{t_ms - 0.5:.2f},4.0,1.15,1.10"
                )
                t_ms += 16.68
            csv_26.write_text("\n".join(rows26) + "\n", encoding="utf-8")
            s26 = parse_presentmon_csv(csv_26, skip_initial_seconds=2.0)
            self.assertIsNotNone(s26)
            assert s26 is not None
            self.assertEqual(s26.frames_captured, 62)
            self.assertEqual(s26.stutters_over_25ms, 0)
            self.assertAlmostEqual(s26.gpu_render_avg_ms or 0.0, 1.15, places=2)
            self.assertAlmostEqual(s26.display_latency_avg_ms or 0.0, 4.10, places=2)

    def test_analyze_software_samples_and_full_report_present_telemetry_html(self):
        samples = [20.0, 21.0, 22.0, 23.0, 24.0, 120.0]  # 120 ms outlier must be excluded
        stats = analyze_software_samples(samples)
        self.assertEqual(stats.samples, 5)
        self.assertEqual(stats.outliers_excluded, 1)
        self.assertAlmostEqual(stats.avg_ms, 22.0, places=3)
        self.assertAlmostEqual(stats.median_ms, 22.0, places=3)

        # Verify FullLagReport renders PresentMon section in HTML
        cap = MockAdapterClient(mean_latency_ms=34.0).collect_capture()
        pt = compute_frame_pacing_summary(
            [16.68] * 80,
            source="presentmon",
            gpu_render_ms=[1.1] * 80,
            present_api_ms=[0.2] * 80,
            display_latency_ms=[4.5] * 80,
            present_modes={"Hardware: Legacy Flip": 80},
        )
        rep = build_report_from_capture(
            cap,
            None,
            target_emulator="Brawlback Dolphin 1.0.0",
            install_kind="brawlback",
            present_telemetry=pt,
        )
        html_txt = render_html_report(rep)
        self.assertIn("Frame Pacing &amp; Flip Model", html_txt)
        self.assertIn("Hardware: Legacy Flip", html_txt)
        self.assertIn("4.50 ms", html_txt)

    def test_mock_benchmark_matrix_and_cli_bench(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            configs = [
                BenchConfig(install_kind="brawl_online", stage_preset="battlefield_duel_64", mock=True, num_flashes=30),
                BenchConfig(install_kind="emissary_recomp", stage_preset="battlefield_duel_64", mock=True, num_flashes=30),
                BenchConfig(install_kind="brawlback", stage_preset="battlefield_duel_64", mock=True, num_flashes=30),
            ]
            suite, jpath, hpath = run_benchmark_matrix(configs, output_dir=out_dir, log=lambda _: None)
            self.assertTrue(jpath.is_file())
            self.assertTrue(hpath.is_file())
            self.assertEqual(len(suite.entries), 3)
            self.assertTrue(all(e.latency is not None and e.latency.samples > 0 for e in suite.entries))
            html_txt = render_bench_html_report(suite)
            self.assertIn("Project+ Software Benchmark Comparison", html_txt)
            self.assertIn("EmissaryRecomp (Mock)", html_txt)
            self.assertIn("Brawlback Dolphin (Mock)", html_txt)
            self.assertIn("CPU / Peak RAM", html_txt)
            self.assertIn("Frame Pacing &amp; Flip Diagnostics", html_txt)

            # Emissary backend validation
            self.assertEqual(_normalize_emissary_backend("D3D12"), "d3d12")
            self.assertEqual(_normalize_emissary_backend("Vulkan"), "vulkan")
            with self.assertRaises(ValueError):
                _normalize_emissary_backend("D3D")

            # CLI bench --mock end-to-end (virtual photodiode + exclusive pacing-only)
            rc = cli_main(
                [
                    "bench",
                    "--mock",
                    "--targets",
                    "brawl_online,brawlback",
                    "--stages",
                    "battlefield_duel_64",
                    "--flashes",
                    "20",
                    "--out-dir",
                    str(out_dir),
                ]
            )
            self.assertEqual(rc, 0)

            rc_excl_ok = cli_main(
                [
                    "bench",
                    "--mock",
                    "--pacing-only",
                    "--display-mode",
                    "exclusive",
                    "--targets",
                    "brawl_online",
                    "--out-dir",
                    str(out_dir),
                ]
            )
            self.assertEqual(rc_excl_ok, 0)

            rc_excl_bad = cli_main(
                [
                    "bench",
                    "--mock",
                    "--display-mode",
                    "exclusive",
                    "--targets",
                    "brawl_online",
                    "--out-dir",
                    str(out_dir),
                ]
            )
            self.assertEqual(rc_excl_bad, 2)

    def test_presentmon_recorder_silent_launch_and_graceful_stop(self):
        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "PresentMon-2.6.0-x64.exe"
            fake_exe.write_bytes(b"MZ")

            popen_calls: list[tuple[list[str], dict]] = []
            run_calls: list[tuple[list[str], dict]] = []

            class FakeProc:
                def __init__(self, cmd: list[str], kwargs: dict) -> None:
                    self.cmd = cmd
                    self.kwargs = kwargs
                    self._handle = None
                    self.alive = True
                    self.terminated = False
                    self.killed = False
                    self._wait_calls = 0

                def poll(self):
                    return None if self.alive else 0

                def wait(self, timeout=None):
                    self._wait_calls += 1
                    if self.alive:
                        raise subprocess.TimeoutExpired(self.cmd, timeout or 0)
                    return 0

                def terminate(self):
                    self.terminated = True
                    self.alive = False

                def kill(self):
                    self.killed = True
                    self.alive = False

            holder: dict[str, FakeProc] = {}

            def fake_popen(cmd, **kwargs):
                popen_calls.append((list(cmd), dict(kwargs)))
                fp = FakeProc(list(cmd), dict(kwargs))
                holder["proc"] = fp
                return fp

            def fake_run(cmd, **kwargs):
                run_calls.append((list(cmd), dict(kwargs)))
                # Simulate PresentMon flushing CSV and exiting on --terminate_existing_session
                out_idx = holder["proc"].cmd.index("--output_file") + 1
                csv_path = Path(holder["proc"].cmd[out_idx])
                csv_path.write_text(
                    "TimeInMs,MsBetweenPresents,PresentMode,Dropped,MsGPUTime,MsUntilDisplayed\n"
                    "100.0,16.68,Hardware: Independent Flip,0,2.10,2.50\n"
                    "116.68,16.68,Hardware: Independent Flip,0,2.20,2.60\n",
                    encoding="utf-8",
                )
                holder["proc"].alive = False
                return subprocess.CompletedProcess(cmd, 0)

            rec = PresentMonRecorder(presentmon_exe=fake_exe, skip_initial_seconds=0.0)
            with (
                mock.patch("pplus_lag_test.bench.subprocess.Popen", side_effect=fake_popen),
                mock.patch("pplus_lag_test.bench.subprocess.run", side_effect=fake_run),
                mock.patch("pplus_lag_test.bench.time.sleep", return_value=None),
            ):
                self.assertTrue(rec.start(4242))
                summary = rec.stop_and_parse()
                # Repeated stop_and_parse() is strictly idempotent
                self.assertIsNone(rec.stop_and_parse())

            self.assertIsNotNone(summary)
            assert summary is not None
            self.assertEqual(summary.frames_captured, 2)
            self.assertEqual(summary.primary_present_mode, "Hardware: Independent Flip")
            self.assertEqual(len(popen_calls), 1)
            self.assertEqual(len(run_calls), 1)
            self.assertIn("--terminate_existing_session", run_calls[0][0])

            if os.name == "nt":
                hidden = _hidden_subprocess_kwargs()
                self.assertEqual(hidden["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                self.assertEqual(hidden["startupinfo"].wShowWindow, 0)
                for _cmd, kw in (popen_calls[0], run_calls[0]):
                    self.assertEqual(kw.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                    self.assertIsNotNone(kw.get("startupinfo"))
                    self.assertEqual(kw["startupinfo"].wShowWindow, 0)

    def test_presentmon_recorder_force_kills_hung_process_and_decodes_utf16_stderr(self):
        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "PresentMon-2.6.0-x64.exe"
            fake_exe.write_bytes(b"MZ")

            # 1. UTF-16LE stderr decoding (matches PresentMon 2.6.0 console output)
            utf16_log = Path(td) / "err_utf16.log"
            utf16_log.write_bytes("error: access denied".encode("utf-16"))
            self.assertEqual(_read_text_auto(utf16_log), "error: access denied")

            class HungProc:
                def __init__(self, cmd: list[str]) -> None:
                    self.cmd = cmd
                    self._handle = None
                    self.alive = True
                    self.terminated = False
                    self.killed = False

                def poll(self):
                    return None if self.alive else 1

                def wait(self, timeout=None):
                    if self.alive:
                        raise subprocess.TimeoutExpired(self.cmd, timeout or 0)
                    return 1

                def terminate(self):
                    self.terminated = True

                def kill(self):
                    self.killed = True
                    self.alive = False

            hung_holder: dict[str, HungProc] = {}

            def fake_popen_hung(cmd, **kwargs):
                hp = HungProc(list(cmd))
                hung_holder["proc"] = hp
                return hp

            rec = PresentMonRecorder(presentmon_exe=fake_exe, skip_initial_seconds=0.0)
            with (
                mock.patch("pplus_lag_test.bench.subprocess.Popen", side_effect=fake_popen_hung),
                mock.patch(
                    "pplus_lag_test.bench.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 1),
                ),
                mock.patch("pplus_lag_test.bench.time.sleep", return_value=None),
            ):
                self.assertTrue(rec.start(9999))
                self.assertIsNone(rec.stop_and_parse())
            self.assertTrue(hung_holder["proc"].terminated)
            self.assertTrue(hung_holder["proc"].killed)

            # 2. Immediate exit with UTF-16LE stderr produces readable status_message
            class FailedProc:
                _handle = None

                def poll(self):
                    return 2

                def wait(self, timeout=None):
                    return 2

            def fake_popen_fail(cmd, **kwargs):
                stderr_fh = kwargs["stderr"]
                stderr_fh.write("error: ETW privilege required".encode("utf-16"))
                stderr_fh.flush()
                return FailedProc()

            rec_fail = PresentMonRecorder(presentmon_exe=fake_exe)
            with (
                mock.patch("pplus_lag_test.bench.subprocess.Popen", side_effect=fake_popen_fail),
                mock.patch("pplus_lag_test.bench.time.sleep", return_value=None),
            ):
                self.assertFalse(rec_fail.start(1234))
            self.assertIn("ETW privilege required", rec_fail.status_message)


class BenchGuiApiTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.td.name) / "results"
        self.server, self.state, self.url = create_server(
            port=0,
            output_dir=self.out_dir,
            client_factory=lambda _is_mock: MockAdapterClient(mean_latency_ms=34.5),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.csrf_headers = {"X-CSRF-Token": self.state.csrf_token}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.td.cleanup()

    def test_gui_bench_api_lifecycle_isolation_and_security(self):
        # /api/info includes presentmon status
        code, _, raw = _http_req(self.url + "api/info")
        self.assertEqual(code, 200)
        info = json.loads(raw.decode("utf-8"))
        self.assertIn("presentmon", info)
        self.assertIn("detected", info["presentmon"])

        # Missing CSRF rejected on /api/bench
        code_no_csrf, _, _ = _http_req(
            self.url + "api/bench",
            method="POST",
            body={"targets": ["brawl_online"], "mock": True},
        )
        self.assertEqual(code_no_csrf, 403)

        # Invalid target, invalid display_mode, and exclusive without pacing_only rejected with 400
        for bad_body in (
            {"targets": ["unknown_emu"], "mock": True},
            {"targets": ["project_plus"], "mock": True},
            {"targets": ["brawl_online"], "display_mode": "bogus", "mock": True},
            {"targets": ["brawl_online"], "display_mode": "exclusive", "pacing_only": False, "mock": True},
        ):
            code_bad, _, _ = _http_req(
                self.url + "api/bench",
                method="POST",
                body=bad_body,
                headers=self.csrf_headers,
            )
            self.assertEqual(code_bad, 400, bad_body)

        # Run mock matrix via /api/bench
        code_start, _, _ = _http_req(
            self.url + "api/bench",
            method="POST",
            body={
                "targets": ["brawl_online", "emissary_recomp", "brawlback"],
                "stages": ["battlefield_duel_64"],
                "num_flashes": 25,
                "mock": True,
            },
            headers=self.csrf_headers,
        )
        self.assertEqual(code_start, 202)
        deadline = time.monotonic() + 5.0
        job = {}
        while time.monotonic() < deadline:
            _, _, jraw = _http_req(self.url + "api/bench-job")
            job = json.loads(jraw.decode("utf-8"))
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "done", job)
        fname = job["result_filename"]
        self.assertTrue(fname.startswith("pplus-bench-"))

        # Bench suite appears in /api/benches and NOT in photodiode /api/runs
        _, _, braw = _http_req(self.url + "api/benches")
        benches = json.loads(braw.decode("utf-8"))["benches"]
        self.assertEqual(len(benches), 1)
        self.assertEqual(benches[0]["filename"], fname)

        _, _, rraw = _http_req(self.url + "api/runs")
        self.assertEqual(json.loads(rraw.decode("utf-8"))["runs"], [])

        # Fetch bench JSON and HTML download
        code_j, _, jbytes = _http_req(self.url + f"api/benches/{fname}")
        self.assertEqual(code_j, 200)
        suite = json.loads(jbytes.decode("utf-8"))
        self.assertEqual(len(suite["entries"]), 3)

        code_h, hdrs_h, hbytes = _http_req(self.url + f"api/benches/{fname}/html")
        self.assertEqual(code_h, 200)
        self.assertIn("attachment;", hdrs_h.get("Content-Disposition", ""))
        self.assertIn("Project+ Software Benchmark Comparison", hbytes.decode("utf-8"))

        # Symmetry: /api/runs/<bench> returns 404, and non-finite bench JSON is rejected
        code_run_sym, _, _ = _http_req(self.url + f"api/runs/{fname}")
        self.assertEqual(code_run_sym, 404)
        nan_bench = self.out_dir / "pplus-bench-nan.json"
        nan_bench.write_text('{"entries": [], "bad": NaN}', encoding="utf-8")
        code_nan, _, _ = _http_req(self.url + "api/benches/pplus-bench-nan.json")
        self.assertEqual(code_nan, 400)

        # Path traversal & non-bench filename blocked on /api/benches/
        code_tr, _, _ = _http_req(self.url + "api/benches/..%2F..%2Fwin.ini")
        self.assertEqual(code_tr, 404)
        code_non, _, _ = _http_req(self.url + "api/benches/other.json")
        self.assertEqual(code_non, 404)


if __name__ == "__main__":
    unittest.main()
