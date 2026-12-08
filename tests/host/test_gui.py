"""Headless host unit tests for the local desktop GUI server, CSRF guards, nits calibration, and diagnostics."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.analysis import (  # noqa: E402
    adc_to_nits,
    analyze_run,
    compute_breakdown,
    compute_diagnostics,
    convert_waveforms_to_nits,
)
from pplus_lag_test.config_audit import audit_dolphin_setup  # noqa: E402
from pplus_lag_test.gui import _start_lifecycle_watchdog, create_server  # noqa: E402
from pplus_lag_test.usb_protocol import (  # noqa: E402
    LagTestRunInfo,
    MockAdapterClient,
)


def _http_req(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


class NitsAndDiagnosticsTests(unittest.TestCase):
    def test_adc_to_nits_handles_rising_and_inverted_boards(self):
        # Rev 3.8 (0x0308 = 776): rising ADC -> higher ADC means brighter
        dark = adc_to_nits(690, photo_config_id=1, board_revision_bcd=0x0308)
        bright = adc_to_nits(2850, photo_config_id=1, board_revision_bcd=0x0308)
        self.assertGreater(bright, dark)
        self.assertGreater(bright, 250.0)
        # photoConfigId=0 has 10x gain on rev 3.3+
        bright_g0 = adc_to_nits(1000, photo_config_id=0, board_revision_bcd=0x0308)
        bright_g1 = adc_to_nits(1000, photo_config_id=1, board_revision_bcd=0x0308)
        self.assertAlmostEqual(bright_g0, bright_g1 * 10.0, places=3)

        # Rev 3.1 (0x0301 = 769): inverted ADC -> LOWER ADC means brighter
        old_dark = adc_to_nits(4080, photo_config_id=3, board_revision_bcd=0x0301)
        old_bright = adc_to_nits(2000, photo_config_id=3, board_revision_bcd=0x0301)
        self.assertGreater(old_bright, old_dark)

        # convert_waveforms_to_nits divides 16x-oversampled firmware waveform sums by 16
        # (e.g. rev 3.8 real hardware capture: 11082 -> ~1.5 nits black, 32845 -> ~205.4 nits white)
        wf_nits = convert_waveforms_to_nits([[11082, 32845]], photo_config_id=1, board_revision_bcd=0x0308)
        self.assertEqual(len(wf_nits), 1)
        self.assertAlmostEqual(wf_nits[0][0], 1.5, places=1)
        self.assertAlmostEqual(wf_nits[0][1], 205.4, places=1)

    def test_compute_diagnostics_flags_headroom_and_negative_unattributed(self):
        # 50 measures around 12.0 ms on a 60 Hz display -> negative unattributed lag
        measures = [120] * 50
        info = LagTestRunInfo(
            start_index=0,
            end_index=50,
            delta10=-25,   # -0.05 ms -> sub-1ms OLED transition
            delta60=-10,
            delta90=5,
            delta_count=50,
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
        res = analyze_run(info, measures)
        bd = compute_breakdown(res, refresh_hz=60)
        diags = compute_diagnostics(res, bd, crt_reference_ms=74.9)
        titles = [d["title"] for d in diags]
        self.assertTrue(any("CRT headroom" in t for t in titles))
        self.assertTrue(any("Negative unattributed" in t for t in titles))
        self.assertTrue(any("Sub-millisecond panel transition" in t for t in titles))

    def test_adc_to_nits_handles_zero_and_unknown_revision(self):
        self.assertEqual(adc_to_nits(2500, photo_config_id=1, board_revision_bcd=0), 0.0)
        self.assertEqual(convert_waveforms_to_nits([[700, 2500]], 1, 0), [])

    def test_compute_diagnostics_handles_zero_crt_and_negative_delta(self):
        measures = [300] * 50
        info = LagTestRunInfo(
            start_index=0,
            end_index=50,
            delta10=50,  # corrupted positive delta10 -> avg10 > avg80
            delta60=10,
            delta90=20,
            delta_count=50,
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
        res = analyze_run(info, measures)
        bd = compute_breakdown(res, refresh_hz=60)
        diags = compute_diagnostics(res, bd, crt_reference_ms=0.0)
        titles = [d["title"] for d in diags]
        self.assertFalse(any("CRT" in t for t in titles))
        self.assertFalse(any("Sub-millisecond" in t for t in titles))


class GuiServerTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.td.name) / "results"
        # Inject mock-only client factory so GUI tests can NEVER open real USB
        self.server, self.state, self.url = create_server(
            port=0,
            output_dir=self.out_dir,
            client_factory=lambda _is_mock: MockAdapterClient(mean_latency_ms=34.0, sample_count=60),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.csrf_headers = {"X-CSRF-Token": self.state.csrf_token}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.td.cleanup()

    def test_index_injects_csrf_and_info_endpoint_works(self):
        code, _, raw = _http_req(self.url)
        self.assertEqual(code, 200)
        html_txt = raw.decode("utf-8")
        self.assertNotIn("__PPLUS_CSRF_TOKEN__", html_txt)
        self.assertIn(self.state.csrf_token, html_txt)
        self.assertIn("STOCK FW | AUTO MODE SWITCH", html_txt)
        self.assertIn('id="chk-autoswitch"', html_txt)
        self.assertIn('id="btn-restore-adapter"', html_txt)

        code2, _, info_raw = _http_req(self.url + "api/info")
        self.assertEqual(code2, 200)
        info = json.loads(info_raw.decode("utf-8"))
        self.assertIn("crt_presets", info)
        self.assertIn("brawl_online", info)
        self.assertIn("emissary_recomp", info)
        self.assertIn("stage_presets", info)
        self.assertEqual(info["default_stage_preset"], "dream_land_hd")
        preset_keys = [p["key"] for p in info["stage_presets"]]
        self.assertEqual(
            preset_keys[:4],
            ["dream_land_hd", "pokemon_stadium_2", "final_destination", "battlefield_duel_64"],
        )
        self.assertIn("training_greenscreen", preset_keys)

    def test_emissary_audit_and_stage_preset_validation(self):
        # Invalid stage preset returns HTTP 400
        code_bad, _, _ = _http_req(
            self.url + "api/run",
            method="POST",
            body={"mock": True, "kind": "emissary_recomp", "stage_preset": "invalid_stage"},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_bad, 400)

        # Embedded NUL byte in path fields returns HTTP 400 (never 500)
        code_nul1, _, _ = _http_req(
            self.url + "api/audit",
            method="POST",
            body={"kind": "emissary_recomp", "user_dir": "C:\\bad\x00path"},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_nul1, 400)
        code_nul2, _, _ = _http_req(
            self.url + "api/run",
            method="POST",
            body={"mock": True, "kind": "emissary_recomp", "user_dir": "C:\\bad\x00path"},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_nul2, 400)

        # EmissaryRecomp audit endpoint parses Config.toml cleanly
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game = root / "game" / "DATA"
            game.mkdir(parents=True)
            ud = root / "UserData"
            ud.mkdir(parents=True)
            (ud / "Config.toml").write_text(
                f'[paths]\ndvd_root = "{str(game).replace(chr(92), "/")}"\n'
                '[video]\ndisplay_mode = "exclusive"\nvsync = "auto"\n'
                'frame_interpolation_fps = 180\nframe_interpolation_mode = "predict"\n',
                encoding="utf-8",
            )
            code_aud, _, raw_aud = _http_req(
                self.url + "api/audit",
                method="POST",
                body={"kind": "emissary_recomp", "user_dir": str(ud)},
                headers=self.csrf_headers,
            )
            self.assertEqual(code_aud, 200)
            aud = json.loads(raw_aud.decode("utf-8"))
            self.assertEqual(aud["install_kind"], "emissary_recomp")
            self.assertEqual(aud["frame_interpolation_fps"], 180)
            self.assertEqual(aud["frame_interpolation_mode"], "predict")

        # Mock run targeting emissary_recomp + training_greenscreen succeeds
        code_run, _, _ = _http_req(
            self.url + "api/run",
            method="POST",
            body={
                "mock": True,
                "kind": "emissary_recomp",
                "stage_preset": "training_greenscreen",
            },
            headers=self.csrf_headers,
        )
        self.assertEqual(code_run, 202)
        deadline = time.monotonic() + 5.0
        job = {}
        while time.monotonic() < deadline:
            _, _, jraw = _http_req(self.url + "api/job")
            job = json.loads(jraw.decode("utf-8"))
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "done", job)
        _, _, draw = _http_req(self.url + f"api/runs/{job['result_filename']}")
        detail = json.loads(draw.decode("utf-8"))
        self.assertIn("EmissaryRecomp", detail["target_emulator"])
        self.assertTrue(any("Training Greenscreen" in n for n in detail["notes"]))
        self.assertTrue(len(detail["online_projections"]) >= 1)

    def test_brawlback_api_info_audit_and_mock_run(self):
        code, _, raw = _http_req(self.url + "api/info")
        self.assertEqual(code, 200)
        info = json.loads(raw.decode("utf-8"))
        self.assertIn("brawlback", info)
        self.assertIn("detected", info["brawlback"])
        self.assertNotIn("token", info["brawlback"])

        # Synthetic Brawlback Dolphin User dir audit via /api/audit
        bb_root = Path(self.td.name) / "bb_test"
        bb_user = bb_root / "Dolphin" / "User"
        (bb_user / "Config").mkdir(parents=True)
        (bb_user / "GameSettings").mkdir(parents=True)
        (bb_user / "Config" / "Dolphin.ini").write_text("[DSP]\nVolume = 8\n", encoding="utf-8")
        (bb_user / "Config" / "GFX.ini").write_text("[Hardware]\nVSync = False\n", encoding="utf-8")
        (bb_user / "GameSettings" / "ID-Project+ Offline Launcher.ini").write_text(
            "[Core]\nGPUDeterminismMode = fake-completion\nMMU = False\n",
            encoding="utf-8",
        )
        (bb_root / "brawlback-client.json").write_text(
            json.dumps(
                {
                    "token": "NEVER_EXPOSE_IN_GUI",
                    "settings": {
                        "videoBackend": "Vulkan",
                        "startFullscreen": True,
                        "internalResolution": 3,
                        "latencyMode": "safe",
                    },
                }
            ),
            encoding="utf-8",
        )

        code_a, _, araw = _http_req(
            self.url + "api/audit",
            method="POST",
            body={"kind": "brawlback", "user_dir": str(bb_user)},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_a, 200)
        audit = json.loads(araw.decode("utf-8"))
        self.assertNotIn("NEVER_EXPOSE_IN_GUI", araw.decode("utf-8"))
        self.assertEqual(audit["install_kind"], "brawlback")
        self.assertEqual(audit["gfx_backend"], "Vulkan")
        self.assertEqual(audit["brawlback_internal_resolution"], 3)
        self.assertEqual(audit["brawlback_gpu_determinism"], "fake-completion")

        # Mock run targeting brawlback succeeds and emits GekkoNet Whole-Machine HTML
        code_run, _, _ = _http_req(
            self.url + "api/run",
            method="POST",
            body={
                "mock": True,
                "kind": "brawlback",
                "user_dir": str(bb_user),
                "stage_preset": "battlefield_duel_64",
            },
            headers=self.csrf_headers,
        )
        self.assertEqual(code_run, 202)
        deadline = time.monotonic() + 5.0
        job = {}
        while time.monotonic() < deadline:
            _, _, jraw = _http_req(self.url + "api/job")
            job = json.loads(jraw.decode("utf-8"))
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "done", job)
        _, _, draw = _http_req(self.url + f"api/runs/{job['result_filename']}")
        detail = json.loads(draw.decode("utf-8"))
        self.assertIn("Brawlback Dolphin", detail["target_emulator"])
        self.assertTrue(len(detail["online_projections"]) >= 1)
        code_h, _, hraw = _http_req(self.url + f"api/runs/{job['result_filename']}/html")
        self.assertEqual(code_h, 200)
        self.assertIn("GekkoNet Whole-Machine Rollback", hraw.decode("utf-8"))

        # Re-importing saved Brawlback JSON must preserve Brawlback identity + projections (not Brawl Online!)
        code_imp, _, imp_raw = _http_req(
            self.url + "api/import",
            method="POST",
            body={"filename": "my_run.json", "content": draw.decode("utf-8")},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_imp, 200)
        imp_obj = json.loads(imp_raw.decode("utf-8"))
        self.assertIn("Brawlback Dolphin", imp_obj["report"]["target_emulator"])
        self.assertEqual(imp_obj["report"]["audit"]["install_kind"], "brawlback")
        self.assertIn(
            "Whole-machine",
            imp_obj["report"]["online_projections"][1]["present_pacing_range_ms"],
        )
        # HTML fallback for imported Brawlback run (no sibling .html) must still render Brawlback HTML
        code_ih, _, ih_raw = _http_req(self.url + f"api/runs/{imp_obj['filename']}/html")
        self.assertEqual(code_ih, 200)
        self.assertIn("GekkoNet Whole-Machine Rollback", ih_raw.decode("utf-8"))
        self.assertNotIn("Est. Online (w/ Host Decode)", ih_raw.decode("utf-8"))

    def test_csrf_origin_and_path_traversal_guards(self):
        # Missing CSRF token -> 403
        code, _, _ = _http_req(self.url + "api/adapter-status", method="POST", body={"mock": True})
        self.assertEqual(code, 403)

        # Wrong CSRF token -> 403
        code, _, _ = _http_req(
            self.url + "api/adapter-status",
            method="POST",
            body={"mock": True},
            headers={"X-CSRF-Token": "wrong-token"},
        )
        self.assertEqual(code, 403)

        # Cross-origin POST -> 403
        code, _, _ = _http_req(
            self.url + "api/adapter-status",
            method="POST",
            body={"mock": True},
            headers={**self.csrf_headers, "Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)

        # Path traversal attempt -> 404
        code, _, _ = _http_req(self.url + "api/runs/..%2F..%2FWindows%2Fwin.ini")
        self.assertEqual(code, 404)

    def test_adapter_status_mock_run_history_html_export_and_import(self):
        # 1. Explicit adapter-status check
        code, _, raw = _http_req(
            self.url + "api/adapter-status",
            method="POST",
            body={"mock": True},
            headers=self.csrf_headers,
        )
        self.assertEqual(code, 200)
        st = json.loads(raw.decode("utf-8"))
        self.assertTrue(st["ready_for_lag_test"])
        self.assertEqual(st["board_revision"], "3.8")
        self.assertEqual(st["program_version"], "5.2")

        # 2. Start mock run job and wait for completion
        code, _, _ = _http_req(
            self.url + "api/run",
            method="POST",
            body={"mock": True, "kind": "brawl_online"},
            headers=self.csrf_headers,
        )
        self.assertEqual(code, 202)
        deadline = time.monotonic() + 5.0
        job = {}
        while time.monotonic() < deadline:
            _, _, jraw = _http_req(self.url + "api/job")
            job = json.loads(jraw.decode("utf-8"))
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "done", job)
        fname = job["result_filename"]
        self.assertTrue(fname.endswith(".json"))

        # 3. Verify run appears in /api/runs and loads with waveforms_nits + diagnostics
        _, _, rraw = _http_req(self.url + "api/runs")
        runs = json.loads(rraw.decode("utf-8"))["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["filename"], fname)

        _, _, draw = _http_req(self.url + f"api/runs/{fname}")
        detail = json.loads(draw.decode("utf-8"))
        self.assertEqual(len(detail["waveforms_nits"]), 4)
        self.assertTrue(len(detail["diagnostics"]) >= 1)

        # 4. Download standalone HTML report
        code_h, hdrs_h, hraw = _http_req(self.url + f"api/runs/{fname}/html")
        self.assertEqual(code_h, 200)
        self.assertIn("attachment;", hdrs_h.get("Content-Disposition", ""))
        self.assertIn("<svg", hraw.decode("utf-8"))

        # 5. Import a LAM2 v5 JSON capture via /api/import
        lam2_payload = {
            "staticLagTesterData": {
                "bootloaderVersionBcd": 0x0207,
                "boardRevisionBcd": 0x0308,
                "lagTestProgramVersionBcd": 0x05010000,
            },
            "dynamicLagTesterData": {"milliPerSoF": 1.0, "maxIndex": 4, "photoConfigId": 1},
            "lagTestRunInfo": {
                "startIndex": 0,
                "endIndex": 5,
                "delta10": -50,
                "delta60": -10,
                "delta90": 10,
                "deltaCount": 5,
                "pollingRate": 1000.0,
                "indexChart1": 0,
                "indexChart2": 1,
                "indexChart3": 2,
                "indexChart4": 3,
                "microsecondsBetweenAdcReads": 100,
                "numberOfInitialIterations": 2,
                "blackToWhite": 1,
                "totalLengthOfAnInitialIterationInUs": 500000,
                "totalLengthOfASteadyStateIterationInUs": 150000,
            },
            "measures": [310, 315, 320, 325, 330],
            "monitorResponses": [{"measureIndex": 0, "data": [11200, 19200, 38400, 44800]}],
        }
        code_i, _, iraw = _http_req(
            self.url + "api/import",
            method="POST",
            body={"filename": "sample_lam2.txt", "content": json.dumps(lam2_payload)},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_i, 200)
        imp = json.loads(iraw.decode("utf-8"))
        self.assertTrue(imp["filename"].startswith("import-"))
        self.assertAlmostEqual(imp["report"]["run_analyses"][0]["average80_ms"], 32.0, places=3)

        # 6. Second import within same second must deduplicate filename instead of overwriting
        code_i2, _, iraw2 = _http_req(
            self.url + "api/import",
            method="POST",
            body={"filename": "sample_lam2.txt", "content": json.dumps(lam2_payload)},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_i2, 200)
        imp2 = json.loads(iraw2.decode("utf-8"))
        self.assertNotEqual(imp2["filename"], imp["filename"])

    def test_security_headers_malformed_json_and_non_finite_rejection(self):
        # Security headers on root page
        code, hdrs, _ = _http_req(self.url)
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", hdrs.get("Content-Security-Policy", ""))

        # Portless Host header rejected on non-80 port
        code, hdrs, _ = _http_req(self.url + "api/info", headers={"Host": "127.0.0.1"})
        self.assertEqual(code, 403)
        self.assertEqual(hdrs.get("Connection"), "close")

        # Non-finite JSON (NaN) rejected with 400
        req = urllib.request.Request(
            self.url + "api/run",
            data=b'{"mock": true, "crt_preset": "custom", "crt_reference_ms": NaN}',
            headers={**self.csrf_headers, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("Expected HTTP 400 for NaN JSON")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 400)

        # Malformed JSON and crafted string nb_measures in output_dir do not 500 or leak raw string
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "bad_array.json").write_text("[1, 2, 3]", encoding="utf-8")
        (self.out_dir / "crafted.json").write_text(
            json.dumps(
                {
                    "primary_run_index": 0,
                    "run_analyses": [{"nb_measures": "<img src=x onerror=alert(1)>", "average80_ms": 30.0}],
                }
            ),
            encoding="utf-8",
        )
        code, _, raw = _http_req(self.url + "api/runs")
        self.assertEqual(code, 200)
        runs = json.loads(raw.decode("utf-8"))["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["filename"], "crafted.json")
        self.assertEqual(runs[0]["nb_measures"], 0)

        # Malformed HTML fallback returns 400 instead of 500
        code_h, _, _ = _http_req(self.url + "api/runs/bad_array.json/html")
        self.assertEqual(code_h, 400)

    def test_concurrent_usb_guard_shutdown_conflict_and_watchdog(self):
        # Simulate an active hardware run
        with self.state.lock:
            self.state.job.status = "running"
            self.state.job.mode = "hardware"
        try:
            code_usb, _, _ = _http_req(
                self.url + "api/adapter-status",
                method="POST",
                body={"mock": False},
                headers=self.csrf_headers,
            )
            self.assertEqual(code_usb, 409)

            code_quit, _, _ = _http_req(
                self.url + "api/shutdown",
                method="POST",
                body={},
                headers=self.csrf_headers,
            )
            self.assertEqual(code_quit, 409)
        finally:
            with self.state.lock:
                self.state.job.status = "idle"
                self.state.job.mode = ""

        # Heartbeat + client-close + watchdog triggers clean shutdown
        srv2, state2, url2 = create_server(
            port=0,
            output_dir=self.out_dir,
            client_factory=lambda _mock: MockAdapterClient(),
        )
        t2 = threading.Thread(target=srv2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t2.start()
        try:
            _start_lifecycle_watchdog(srv2, state2, close_grace_s=0.1, idle_timeout_s=10.0)
            hdrs2 = {"X-CSRF-Token": state2.csrf_token}
            code_hb, _, _ = _http_req(url2 + "api/heartbeat", method="POST", body={}, headers=hdrs2)
            self.assertEqual(code_hb, 200)
            code_cl, _, _ = _http_req(url2 + "api/client-close", method="POST", body={}, headers=hdrs2)
            self.assertEqual(code_cl, 200)
            t2.join(timeout=3.0)
            self.assertFalse(t2.is_alive(), "Watchdog did not shut down server after client close")
        finally:
            state2.shutdown_event.set()
            srv2.shutdown()
            srv2.server_close()

    def test_audit_brawl_online_settings_null_and_explicit_user_dir(self):
        # Create a fake <bo_root>/netplay/User with <bo_root>/Settings having "settings": null
        bo_root = Path(self.td.name) / "bo_null"
        user_dir = bo_root / "netplay" / "User"
        (user_dir / "Config").mkdir(parents=True)
        (user_dir / "Config" / "Dolphin.ini").write_text("[Core]\nGFXBackend = Vulkan\n", encoding="utf-8")
        (user_dir / "Config" / "GFX.ini").write_text("[Hardware]\nVSync = False\n", encoding="utf-8")
        (bo_root / "Settings").write_text('{"lastRunVersion": "0.2.16", "settings": null}', encoding="utf-8")

        rep = audit_dolphin_setup(
            user_dir,
            install_kind="brawl_online",
            launcher_settings_path=bo_root / "Settings",
            monitors=[],
        )
        self.assertEqual(rep.dolphin_version, "0.2.16")

        code, _, raw = _http_req(
            self.url + "api/audit",
            method="POST",
            body={"kind": "brawl_online", "user_dir": str(user_dir)},
            headers=self.csrf_headers,
        )
        self.assertEqual(code, 200)
        parsed = json.loads(raw.decode("utf-8"))
        self.assertEqual(parsed["dolphin_version"], "0.2.16")

    def test_adapter_restore_endpoint_and_status_modes(self):
        # Missing CSRF token -> 403
        code, _, _ = _http_req(self.url + "api/adapter-restore", method="POST", body={"mock": True})
        self.assertEqual(code, 403)

        # Cross-origin POST -> 403
        code_xo, _, _ = _http_req(
            self.url + "api/adapter-restore",
            method="POST",
            body={"mock": True},
            headers={**self.csrf_headers, "Origin": "https://evil.example"},
        )
        self.assertEqual(code_xo, 403)

        # Active hardware run blocks /api/adapter-restore with 409
        with self.state.lock:
            self.state.job.status = "running"
            self.state.job.mode = "hardware"
        try:
            code_busy, _, _ = _http_req(
                self.url + "api/adapter-restore",
                method="POST",
                body={"mock": False},
                headers=self.csrf_headers,
            )
            self.assertEqual(code_busy, 409)
        finally:
            with self.state.lock:
                self.state.job.status = "idle"
                self.state.job.mode = ""

        # Valid restore request succeeds cleanly
        code_ok, _, raw_ok = _http_req(
            self.url + "api/adapter-restore",
            method="POST",
            body={"mock": True},
            headers=self.csrf_headers,
        )
        self.assertEqual(code_ok, 200)
        res = json.loads(raw_ok.decode("utf-8"))
        self.assertTrue(res["restored"])
        self.assertEqual(res["device_mode"], "SWITCH_DOLPHIN")

        # Adapter status reports Switch/Dolphin auto-switch capability via probe_status()
        class SwitchModeMock(MockAdapterClient):
            def probe_status(self):
                return {
                    "connected": True,
                    "device_id": 3,
                    "device_mode": "SWITCH_DOLPHIN",
                    "ready_for_lag_test": True,
                    "auto_switch_supported": True,
                    "can_restore_dolphin": False,
                    "message": "Ready in SWITCH_DOLPHIN mode.",
                }

        srv2, state2, url2 = create_server(
            port=0,
            output_dir=self.out_dir,
            client_factory=lambda _mock: SwitchModeMock(),
        )
        t2 = threading.Thread(target=srv2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t2.start()
        try:
            code_st, _, raw_st = _http_req(
                url2 + "api/adapter-status",
                method="POST",
                body={"mock": False},
                headers={"X-CSRF-Token": state2.csrf_token},
            )
            self.assertEqual(code_st, 200)
            st = json.loads(raw_st.decode("utf-8"))
            self.assertTrue(st["ready_for_lag_test"])
            self.assertTrue(st["auto_switch_supported"])
            self.assertEqual(st["device_mode"], "SWITCH_DOLPHIN")
        finally:
            srv2.shutdown()
            srv2.server_close()
            t2.join(timeout=3)

        # In-flight /api/adapter-restore blocks concurrent /api/run (hardware) and /api/shutdown with 409
        entered = threading.Event()
        release = threading.Event()

        class BlockingRestoreMock(MockAdapterClient):
            def switch_to_dolphin_mode(self, *, log=None):
                entered.set()
                release.wait(timeout=3.0)
                return super().switch_to_dolphin_mode(log=log)

        srv3, state3, url3 = create_server(
            port=0,
            output_dir=self.out_dir,
            client_factory=lambda _mock: BlockingRestoreMock(),
        )
        t3 = threading.Thread(target=srv3.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t3.start()
        hdrs3 = {"X-CSRF-Token": state3.csrf_token}
        restore_result: dict[str, int] = {}

        def _call_restore():
            code_r, _, _ = _http_req(url3 + "api/adapter-restore", method="POST", body={"mock": False}, headers=hdrs3)
            restore_result["code"] = code_r

        tr = threading.Thread(target=_call_restore, daemon=True)
        tr.start()
        try:
            self.assertTrue(entered.wait(timeout=2.0), "restore did not enter switch_to_dolphin_mode")
            code_run_conflict, _, _ = _http_req(
                url3 + "api/run", method="POST", body={"mock": False, "kind": "brawl_online"}, headers=hdrs3
            )
            self.assertEqual(code_run_conflict, 409)
            code_shut_conflict, _, _ = _http_req(
                url3 + "api/shutdown", method="POST", body={}, headers=hdrs3
            )
            self.assertEqual(code_shut_conflict, 409)
        finally:
            release.set()
            tr.join(timeout=3.0)
            srv3.shutdown()
            srv3.server_close()
            t3.join(timeout=3)
        self.assertEqual(restore_result.get("code"), 200)

    def test_delete_run_and_running_emulators_endpoint(self):
        # Running emulators endpoint works cleanly
        code_e, _, raw_e = _http_req(self.url + "api/running-emulators")
        self.assertEqual(code_e, 200)
        self.assertIsInstance(json.loads(raw_e.decode("utf-8")).get("running_emulators"), list)

        # Create dummy run JSON + HTML sibling and a bench JSON
        self.out_dir.mkdir(parents=True, exist_ok=True)
        run_json = self.out_dir / "test-del-run.json"
        run_html = self.out_dir / "test-del-run.html"
        bench_json = self.out_dir / "pplus-bench-2026.json"
        run_json.write_text('{"run_analyses": []}', encoding="utf-8")
        run_html.write_text("<html></html>", encoding="utf-8")
        bench_json.write_text('{"entries": []}', encoding="utf-8")

        # Missing CSRF -> 403
        code_no_csrf, _, _ = _http_req(self.url + "api/runs/test-del-run.json", method="DELETE")
        self.assertEqual(code_no_csrf, 403)
        self.assertTrue(run_json.exists())

        # Refuses bench JSON -> 404
        code_bench, _, _ = _http_req(
            self.url + "api/runs/pplus-bench-2026.json", method="DELETE", headers=self.csrf_headers
        )
        self.assertEqual(code_bench, 404)
        self.assertTrue(bench_json.exists())

        # Valid DELETE removes both JSON and HTML sibling
        code_ok, _, raw_ok = _http_req(
            self.url + "api/runs/test-del-run.json", method="DELETE", headers=self.csrf_headers
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(json.loads(raw_ok.decode("utf-8"))["deleted"], "test-del-run.json")
        self.assertFalse(run_json.exists())
        self.assertFalse(run_html.exists())


if __name__ == "__main__":
    unittest.main()
