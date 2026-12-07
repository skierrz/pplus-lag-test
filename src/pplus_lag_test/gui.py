"""Local desktop GUI server for the Project+ Lossless Adapter lag test suite.

Serves a self-contained zero-CDN web application bound strictly to ``127.0.0.1``
with per-session CSRF token protection, and opens it in a standalone desktop app
window (Edge/Chrome ``--app`` mode when available, else the default browser).

Hardware safety:
  - Never polls or opens the USB adapter automatically on startup or page load.
  - Only checks, restores, or arms the adapter when the user explicitly clicks
    "Check Adapter", "Restore Switch/Dolphin Mode", or "Start Project+ Lag Test",
    using ``usb_protocol`` (stock firmware only; optional 1-byte mode-slot selector).
  - Serializes USB adapter access and blocks adapter status checks, mode restores,
    and app shutdown while a live hardware run or USB operation is in progress.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .analysis import (
    BRAWL_VANILLA_CRT_REFERENCE_MS,
    DEFAULT_CRT_REFERENCE_LABEL,
    MELEE_CRT_REFERENCE_MS,
    PPLUS_CRT_MEAN_PHASE_REFERENCE_MS,
    PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    FullLagReport,
    load_capture_json,
    render_html_report,
)
from .bench import (
    BenchConfig,
    PresentTelemetrySummary,
    find_presentmon_exe,
    run_benchmark_matrix,
)
from .config_audit import (
    AuditReport,
    audit_dolphin_setup,
    audit_emissary_setup,
    detect_brawl_online_install,
    detect_brawlback_install,
    detect_emissary_recomp_install,
    detect_running_emulators,
    resolve_brawlback_metadata,
    resolve_emissary_metadata,
)
from .payload import (
    DEFAULT_STAGE_PRESET,
    STAGE_PRESETS,
    resolve_stage_preset,
)
from .runner import (
    VALID_ROLLBACK_MODES,
    RunOptions,
    SettingOverrides,
    build_report_from_capture,
    run_lag_test,
    unique_output_stem,
)
from .usb_protocol import (
    AdapterClient,
    AdapterProtocolError,
    DeviceId,
    LibUsbAdapterClient,
    MockAdapterClient,
)

def _resolve_static_dir() -> Path:
    """Resolve the bundled ``static/`` web assets for both source and frozen PyInstaller builds."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "pplus_lag_test" / "static"
        if cand.is_dir():
            return cand
    return Path(__file__).resolve().parent / "static"


STATIC_DIR = _resolve_static_dir()
MAX_POST_BYTES = 20 * 1024 * 1024  # 20 MiB cap for imported JSON captures
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.json$")
CLIENT_CLOSE_GRACE_SECONDS = 5.0
CLIENT_IDLE_TIMEOUT_SECONDS = 180.0


def _reject_non_finite_json(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {val}")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clean_optional_path(raw: Any, field_name: str) -> Path | None:
    """Validate an optional user-supplied filesystem path string (rejecting NUL bytes)."""
    s = str(raw or "").strip()
    if not s:
        return None
    if "\x00" in s:
        raise ValueError(f"Invalid {field_name}: path contains NUL byte.")
    return Path(s)


def _sanitize_overrides_summary(raw: Any) -> dict[str, Any]:
    """Keep only small, finite JSON scalars from a saved overrides_applied mapping."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if len(out) >= 20:
            break
        ks = str(k)[:48]
        if isinstance(v, bool):
            out[ks] = v
        elif isinstance(v, int):
            out[ks] = v
        elif isinstance(v, float):
            if math.isfinite(v):
                out[ks] = v
        elif isinstance(v, str):
            out[ks] = v[:64]
    return out


def _parse_strict_int(raw: Any, field_name: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or isinstance(raw, float):
        raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.")
    if isinstance(raw, str):
        s = raw.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.")
        val = int(s)
    elif isinstance(raw, int):
        val = raw
    else:
        raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.")
    if not (lo <= val <= hi):
        raise ValueError(f"{field_name} must be between {lo} and {hi}.")
    return val


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def resolve_default_output_dir(output_dir: Path | None = None) -> Path:
    """Resolve output directory, falling back to Documents if default location is read-only."""
    if output_dir is not None:
        return output_dir.resolve()
    if getattr(sys, "frozen", False):
        cand = (Path(sys.executable).resolve().parent / "lag-test-results").resolve()
    else:
        cand = Path("lag-test-results").resolve()
    try:
        cand.mkdir(parents=True, exist_ok=True)
        probe = cand / ".write_probe"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        return cand
    except OSError:
        return (Path.home() / "Documents" / "pplus-lag-test-results").resolve()


@dataclass
class JobState:
    """Thread-safe state for an active or completed lag-test run."""

    status: str = "idle"  # "idle" | "running" | "done" | "error"
    mode: str = ""  # "hardware" | "mock"
    started_at: float = 0.0
    finished_at: float = 0.0
    logs: list[str] = field(default_factory=list)
    error: str = ""
    result_filename: str = ""
    html_filename: str = ""


class GuiAppState:
    """Shared state for the local desktop GUI server."""

    def __init__(
        self,
        *,
        output_dir: Path = Path("lag-test-results"),
        client_factory: Callable[[bool], AdapterClient] | None = None,
    ) -> None:
        self.output_dir = output_dir.resolve()
        self.csrf_token = secrets.token_hex(32)
        self.lock = threading.Lock()
        self._usb_lock = threading.Lock()
        self._usb_ops_active = 0
        self.job = JobState()
        self.bench_job = JobState()
        self._client_factory = client_factory or (
            lambda is_mock: MockAdapterClient() if is_mock else LibUsbAdapterClient()
        )
        self.shutdown_event = threading.Event()
        self.client_seen = False
        self.last_client_ping = time.monotonic()
        self.client_closed_at: float | None = None

    def make_client(self, *, mock: bool = False) -> AdapterClient:
        return self._client_factory(mock)

    def record_heartbeat(self) -> None:
        with self.lock:
            self.client_seen = True
            self.last_client_ping = time.monotonic()
            self.client_closed_at = None

    def record_client_close(self) -> None:
        with self.lock:
            self.client_seen = True
            self.client_closed_at = time.monotonic()

    def is_job_running(self) -> bool:
        with self.lock:
            return (
                self.job.status == "running"
                or self.bench_job.status == "running"
                or self._usb_ops_active > 0
            )

    def snapshot_job(self) -> dict[str, Any]:
        with self.lock:
            return asdict(self.job)

    def snapshot_bench_job(self) -> dict[str, Any]:
        with self.lock:
            return asdict(self.bench_job)

    def check_adapter_status(self, *, mock: bool = False) -> tuple[HTTPStatus, dict[str, Any]]:
        """Explicit user-triggered read-only adapter mode probe across Game and Config modes."""
        if not self._usb_lock.acquire(blocking=False):
            return (
                HTTPStatus.CONFLICT,
                {"error": "Another adapter USB operation is already in progress."},
            )
        try:
            with self.lock:
                if not mock and self.job.status == "running" and self.job.mode == "hardware":
                    return (
                        HTTPStatus.CONFLICT,
                        {"error": "Cannot check adapter while a hardware lag test is actively running."},
                    )
                self._usb_ops_active += 1
            try:
                client = self.make_client(mock=mock)
                try:
                    info = client.probe_status()
                    info["mock"] = mock
                    return HTTPStatus.OK, info
                except AdapterProtocolError as exc:
                    return (
                        HTTPStatus.OK,
                        {
                            "connected": False,
                            "device_id": 0,
                            "device_mode": "DISCONNECTED",
                            "ready_for_lag_test": False,
                            "auto_switch_supported": False,
                            "can_restore_dolphin": False,
                            "mock": mock,
                            "message": str(exc),
                        },
                    )
            finally:
                with self.lock:
                    self._usb_ops_active = max(0, self._usb_ops_active - 1)
        finally:
            self._usb_lock.release()

    def restore_adapter_dolphin_mode(self, *, mock: bool = False) -> tuple[HTTPStatus, dict[str, Any]]:
        """Explicit user-triggered recovery back to Switch/Dolphin mode."""
        if not self._usb_lock.acquire(blocking=False):
            return (
                HTTPStatus.CONFLICT,
                {"error": "Another adapter USB operation is already in progress."},
            )
        try:
            with self.lock:
                if not mock and self.job.status == "running" and self.job.mode == "hardware":
                    return (
                        HTTPStatus.CONFLICT,
                        {"error": "Cannot switch adapter mode while a hardware lag test is actively running."},
                    )
                self._usb_ops_active += 1
            try:
                client = self.make_client(mock=mock)
                try:
                    res = client.switch_to_dolphin_mode()
                    res["mock"] = mock
                    return HTTPStatus.OK, res
                except AdapterProtocolError as exc:
                    return (
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
            finally:
                with self.lock:
                    self._usb_ops_active = max(0, self._usb_ops_active - 1)
        finally:
            self._usb_lock.release()

    def list_runs(self) -> list[dict[str, Any]]:
        """Return strictly typed metadata summaries for saved JSON runs, newest first."""
        if not self.output_dir.is_dir():
            return []
        entries: list[tuple[float, Path]] = []
        for p in self.output_dir.glob("*.json"):
            if not SAFE_FILENAME_RE.match(p.name) or p.is_symlink():
                continue
            try:
                if p.resolve().parent != self.output_dir:
                    continue
                mtime = p.stat().st_mtime
            except OSError:
                continue
            entries.append((mtime, p))
        entries.sort(key=lambda pair: pair[0], reverse=True)

        items: list[dict[str, Any]] = []
        for mtime, p in entries:
            if p.name.startswith("pplus-bench-"):
                continue
            try:
                raw = json.loads(
                    p.read_text(encoding="utf-8", errors="replace"),
                    parse_constant=_reject_non_finite_json,
                )
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            if "entries" in raw and "run_analyses" not in raw:
                continue
            analyses = raw.get("run_analyses")
            if not isinstance(analyses, list):
                analyses = []
            pidx = _safe_int(raw.get("primary_run_index", 0), 0)
            primary = analyses[pidx] if (analyses and 0 <= pidx < len(analyses)) else None
            if not isinstance(primary, dict):
                primary = None
            raw_notes = raw.get("notes")
            notes = raw_notes if isinstance(raw_notes, list) else []
            sg = raw.get("setup_grade") if isinstance(raw.get("setup_grade"), dict) else {}
            ov = _sanitize_overrides_summary(raw.get("overrides_applied"))
            rb = raw.get("rollback_session") if isinstance(raw.get("rollback_session"), dict) else {}
            items.append(
                {
                    "filename": p.name,
                    "mtime": float(mtime),
                    "target_emulator": str(raw.get("target_emulator") or "Project+ Dolphin"),
                    "crt_reference_ms": _safe_float(
                        raw.get("crt_reference_ms"), PPLUS_CRT_REFERENCE_ESTIMATE_MS
                    ),
                    "crt_reference_label": str(raw.get("crt_reference_label") or ""),
                    "average80_ms": _safe_float(primary.get("average80_ms"), 0.0) if primary else 0.0,
                    "median_ms": _safe_float(primary.get("median_ms"), 0.0) if primary else 0.0,
                    "response_0_80_ms": _safe_float(primary.get("response_0_80_ms"), 0.0)
                    if primary
                    else 0.0,
                    "nb_measures": _safe_int(primary.get("nb_measures"), 0) if primary else 0,
                    "polling_rate_hz": _safe_float(primary.get("polling_rate_hz"), 0.0)
                    if primary
                    else 0.0,
                    "grade": str(sg.get("grade") or "")[:6],
                    "grade_color": (
                        str(sg.get("color"))
                        if isinstance(sg.get("color"), str)
                        and re.fullmatch(r"#[0-9A-Fa-f]{6}", sg.get("color", ""))
                        else ""
                    ),
                    "overrides_applied": ov,
                    "rollback_mode": str(rb.get("mode") or "offline"),
                    "rollback_delay_frames": _safe_int(rb.get("delay_frames"), 0)
                    if rb.get("mode") == "active_rollback"
                    else 0,
                    "is_mock": any("Mock adapter" in str(n) for n in notes),
                }
            )
        return items

    def list_benches(self) -> list[dict[str, Any]]:
        """Return metadata summaries for saved software benchmark suites, newest first."""
        if not self.output_dir.is_dir():
            return []
        entries: list[tuple[float, Path]] = []
        for p in self.output_dir.glob("pplus-bench-*.json"):
            if not SAFE_FILENAME_RE.match(p.name) or p.is_symlink():
                continue
            try:
                if p.resolve().parent != self.output_dir:
                    continue
                mtime = p.stat().st_mtime
            except OSError:
                continue
            entries.append((mtime, p))
        entries.sort(key=lambda pair: pair[0], reverse=True)
        items: list[dict[str, Any]] = []
        for mtime, p in entries:
            try:
                raw = json.loads(
                    p.read_text(encoding="utf-8", errors="replace"),
                    parse_constant=_reject_non_finite_json,
                )
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
                continue
            items.append(
                {
                    "filename": p.name,
                    "mtime": float(mtime),
                    "created_at": str(raw.get("created_at") or ""),
                    "is_mock": bool(raw.get("is_mock", False)),
                    "entry_count": len(raw["entries"]),
                }
            )
        return items

    def load_run_path(self, filename: str) -> Path:
        if not SAFE_FILENAME_RE.match(filename):
            raise ValueError("Invalid run filename")
        raw_path = self.output_dir / filename
        if raw_path.is_symlink():
            raise FileNotFoundError(filename)
        path = raw_path.resolve()
        if path.parent != self.output_dir or not path.is_file():
            raise FileNotFoundError(filename)
        return path

    def delete_run(self, filename: str) -> None:
        """Delete a saved lag-test JSON report and its companion HTML file safely."""
        if filename.startswith("pplus-bench-"):
            raise FileNotFoundError(filename)
        json_path = self.load_run_path(filename)
        html_sibling = json_path.with_suffix(".html")
        json_path.unlink()
        try:
            if (
                html_sibling.exists()
                and not html_sibling.is_symlink()
                and html_sibling.resolve().parent == self.output_dir
                and html_sibling.is_file()
            ):
                html_sibling.unlink()
        except OSError:
            pass

    def start_bench_job(self, payload: dict[str, Any]) -> tuple[HTTPStatus, str]:
        """Validate options and launch a software benchmark matrix on a worker thread."""
        is_mock = bool(payload.get("mock", False))
        valid_targets = ("brawl_online", "emissary_recomp", "brawlback")
        raw_targets = payload.get("targets")
        if not isinstance(raw_targets, list) or not raw_targets:
            return HTTPStatus.BAD_REQUEST, "Select at least one target emulator to benchmark."
        if len(raw_targets) > 16:
            return HTTPStatus.BAD_REQUEST, "Too many benchmark targets specified."
        targets: list[str] = []
        for t in raw_targets:
            ts = str(t or "").strip()
            if ts not in valid_targets:
                return HTTPStatus.BAD_REQUEST, f"Invalid benchmark target: {ts!r}"
            if ts not in targets:
                targets.append(ts)

        raw_stages = payload.get("stages")
        if not isinstance(raw_stages, list) or not raw_stages:
            stages = [DEFAULT_STAGE_PRESET]
        else:
            if len(raw_stages) > 32:
                return HTTPStatus.BAD_REQUEST, "Too many benchmark stages specified."
            stages = []
            for st in raw_stages:
                try:
                    k = resolve_stage_preset(str(st or "")).key
                except ValueError as exc:
                    return HTTPStatus.BAD_REQUEST, str(exc)
                if k not in stages:
                    stages.append(k)

        display_mode = str(payload.get("display_mode") or "borderless").strip().lower()
        if display_mode not in ("borderless", "windowed", "exclusive", "inherit"):
            return (
                HTTPStatus.BAD_REQUEST,
                f"Invalid display_mode {display_mode!r}; expected borderless, windowed, exclusive, or inherit.",
            )

        flashes = max(5, min(500, _safe_int(payload.get("num_flashes", 80), 80)))
        pacing_only = bool(payload.get("pacing_only", False))
        if display_mode == "exclusive" and not pacing_only:
            return (
                HTTPStatus.BAD_REQUEST,
                "Exclusive fullscreen requires pacing_only=true (DXGI Desktop Duplication cannot sample pixels in Exclusive Fullscreen).",
            )
        duration_s = max(2.0, min(300.0, _safe_float(payload.get("pacing_duration_s", 15.0), 15.0)))
        try:
            pm_exe = _clean_optional_path(payload.get("presentmon_exe"), "presentmon_exe")
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, str(exc)

        configs: list[BenchConfig] = [
            BenchConfig(
                install_kind=t,
                stage_preset=st,
                display_mode=display_mode,
                num_flashes=flashes,
                pacing_only=pacing_only,
                pacing_duration_s=duration_s,
                presentmon_exe=pm_exe,
                mock=is_mock,
            )
            for t in targets
            for st in stages
        ]

        with self.lock:
            if self.job.status == "running" or self.bench_job.status == "running":
                return HTTPStatus.CONFLICT, "Another test or benchmark job is already running."
            self.bench_job = JobState(
                status="running",
                mode="mock" if is_mock else "software",
                started_at=time.time(),
                logs=[],
            )

        def _log(msg: str) -> None:
            with self.lock:
                for line in str(msg).splitlines():
                    self.bench_job.logs.append(line)

        def _worker() -> None:
            try:
                _, json_path, html_path = run_benchmark_matrix(
                    configs, output_dir=self.output_dir, log=_log
                )
                with self.lock:
                    self.bench_job.status = "done"
                    self.bench_job.finished_at = time.time()
                    self.bench_job.result_filename = json_path.name
                    self.bench_job.html_filename = html_path.name
                    self.last_client_ping = time.monotonic()
                    self.client_closed_at = None
            except Exception as exc:
                with self.lock:
                    self.bench_job.status = "error"
                    self.bench_job.finished_at = time.time()
                    self.bench_job.error = str(exc)
                    self.bench_job.logs.append(f"ERROR: {exc}")
                    self.last_client_ping = time.monotonic()
                    self.client_closed_at = None

        t = threading.Thread(target=_worker, name="pplus-lag-test-bench", daemon=True)
        try:
            t.start()
        except Exception as exc:
            with self.lock:
                self.bench_job.status = "error"
                self.bench_job.finished_at = time.time()
                self.bench_job.error = str(exc)
            return HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to start benchmark worker: {exc}"
        return HTTPStatus.ACCEPTED, "started"

    def start_run_job(self, payload: dict[str, Any]) -> tuple[HTTPStatus, str]:
        """Validate options and launch a lag test (real or mock) on a worker thread."""
        is_mock = bool(payload.get("mock", False))

        try:
            dolphin_exe = _clean_optional_path(payload.get("dolphin_exe"), "dolphin_exe")
            launcher_dol = _clean_optional_path(payload.get("launcher_dol"), "launcher_dol")
            user_dir = _clean_optional_path(payload.get("user_dir"), "user_dir")
            brawl_iso = _clean_optional_path(payload.get("brawl_iso"), "brawl_iso")
            sd_raw = _clean_optional_path(payload.get("sd_raw"), "sd_raw")
            emissary_game_dir = _clean_optional_path(payload.get("emissary_game_dir"), "emissary_game_dir")
            online_user_dir = _clean_optional_path(payload.get("online_user_dir"), "online_user_dir")
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, str(exc)

        kind = str(payload.get("kind") or "brawl_online")
        if kind not in ("brawl_online", "brawlback", "emissary_recomp", "project_plus"):
            kind = "brawl_online"

        raw_stage = str(payload.get("stage_preset") or DEFAULT_STAGE_PRESET)
        try:
            stage_preset = resolve_stage_preset(raw_stage).key
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, str(exc)

        crt_preset = str(payload.get("crt_preset") or "pplus_est")
        if crt_preset == "melee_crt":
            crt_ms = MELEE_CRT_REFERENCE_MS
            crt_label = "Melee Console + CRT + PDF (58.2 ms)"
        elif crt_preset == "pplus_mean":
            crt_ms = PPLUS_CRT_MEAN_PHASE_REFERENCE_MS
            crt_label = "Project+ 3.2.1 Wii + CRT Mean Phase (79.0 ms)"
        elif crt_preset == "brawl_plus1f":
            crt_ms = BRAWL_VANILLA_CRT_REFERENCE_MS
            crt_label = "Vanilla Brawl Wii + CRT (83.9 ms)"
        elif crt_preset == "custom":
            raw_crt = payload.get("crt_reference_ms", PPLUS_CRT_REFERENCE_ESTIMATE_MS)
            try:
                crt_ms = float(raw_crt)
            except (TypeError, ValueError):
                return HTTPStatus.BAD_REQUEST, "Custom CRT reference must be a valid number."
            if not math.isfinite(crt_ms) or crt_ms <= 0.0:
                return HTTPStatus.BAD_REQUEST, "Custom CRT reference must be a positive finite number."
            crt_label = str(payload.get("crt_reference_label") or f"Custom CRT ({crt_ms:.1f} ms)")
        else:
            crt_ms = PPLUS_CRT_REFERENCE_ESTIMATE_MS
            crt_label = DEFAULT_CRT_REFERENCE_LABEL

        rollback_mode = str(payload.get("rollback_mode") or "offline").strip().lower()
        if rollback_mode not in VALID_ROLLBACK_MODES:
            return (
                HTTPStatus.BAD_REQUEST,
                f"Invalid rollback_mode {rollback_mode!r}; expected offline or active_rollback.",
            )
        if rollback_mode == "active_rollback" and kind not in ("brawl_online", "brawlback"):
            if kind == "emissary_recomp":
                return (
                    HTTPStatus.BAD_REQUEST,
                    "Active Rollback peer-delay mode is supported on Brawl Online Dolphin and Brawlback Dolphin. "
                    "Use Offline Baseline (0f) with Per-Run Overrides on EmissaryRecomp.",
                )
            return (
                HTTPStatus.BAD_REQUEST,
                "Active Rollback mode requires Brawl Online Dolphin or Brawlback Dolphin.",
            )
        auto_boot_flag = bool(payload.get("auto_boot", True))
        if rollback_mode == "active_rollback" and kind == "brawl_online" and not auto_boot_flag:
            return (
                HTTPStatus.BAD_REQUEST,
                "Brawl Online Active Rollback requires auto-boot enabled so the headless localhost P2 peer "
                "enters the same match automatically.",
            )
        try:
            rb_delay = _parse_strict_int(
                payload.get("rollback_delay_frames", 2), "rollback_delay_frames", 0, 10
            )
            rb_window = _parse_strict_int(
                payload.get("rollback_window", 5), "rollback_window", 1, 10
            )
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, str(exc)

        raw_overrides = payload.get("overrides")
        try:
            overrides = (
                SettingOverrides.from_dict(raw_overrides, install_kind=kind)
                if raw_overrides is not None
                else None
            )
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, str(exc)

        opts = RunOptions(
            dolphin_exe=dolphin_exe,
            launcher_dol=launcher_dol,
            user_dir=user_dir,
            brawl_iso=brawl_iso,
            sd_raw=sd_raw,
            emissary_game_dir=emissary_game_dir,
            online_user_dir=online_user_dir,
            install_kind=kind,
            stage_preset=stage_preset,
            output_dir=self.output_dir,
            crt_reference_ms=crt_ms,
            crt_reference_label=crt_label,
            await_button_press=bool(payload.get("await_button_press", False)),
            use_variance_reduction=bool(payload.get("use_variance_reduction", True)),
            auto_boot=auto_boot_flag,
            suppress_pause=bool(payload.get("suppress_pause", True)),
            auto_switch_mode=bool(payload.get("auto_switch_mode", True)),
            mock_adapter=is_mock,
            skip_dolphin_launch=is_mock,
            overrides=overrides,
            rollback_mode=rollback_mode,
            rollback_delay_frames=rb_delay,
            rollback_window=rb_window,
            rollback_stress=bool(payload.get("rollback_stress", False)),
        )

        # Acquire _usb_lock -> self.lock in the same order as check_adapter_status()
        # so no USB check can slip in before job.status transitions to "running".
        usb_acquired = False
        if not is_mock:
            usb_acquired = self._usb_lock.acquire(blocking=False)
            if not usb_acquired:
                return (
                    HTTPStatus.CONFLICT,
                    "Another adapter USB operation is currently in progress. Wait a moment and retry.",
                )
        try:
            with self.lock:
                if self.job.status == "running" or self.bench_job.status == "running":
                    return HTTPStatus.CONFLICT, "A lag-test or benchmark run is already in progress."
                self.job = JobState(
                    status="running",
                    mode="mock" if is_mock else "hardware",
                    started_at=time.time(),
                    logs=[],
                )
        finally:
            if usb_acquired:
                self._usb_lock.release()

        def _log(msg: str) -> None:
            with self.lock:
                for line in str(msg).splitlines():
                    self.job.logs.append(line)

        def _worker() -> None:
            try:
                client = self.make_client(mock=is_mock)
                _, json_path, html_path = run_lag_test(opts, client=client, log=_log)
                with self.lock:
                    self.job.status = "done"
                    self.job.finished_at = time.time()
                    self.job.result_filename = json_path.name
                    self.job.html_filename = html_path.name
                    self.last_client_ping = time.monotonic()
                    self.client_closed_at = None
            except Exception as exc:
                with self.lock:
                    self.job.status = "error"
                    self.job.finished_at = time.time()
                    self.job.error = str(exc)
                    self.job.logs.append(f"ERROR: {exc}")
                    self.last_client_ping = time.monotonic()
                    self.client_closed_at = None

        t = threading.Thread(target=_worker, name="pplus-lag-test-run", daemon=True)
        try:
            t.start()
        except Exception as exc:
            with self.lock:
                self.job.status = "error"
                self.job.finished_at = time.time()
                self.job.error = str(exc)
            return HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to start run worker: {exc}"
        return HTTPStatus.ACCEPTED, "started"

    def import_capture_text(
        self,
        raw_text: str,
        *,
        source_name: str = "imported.json",
        crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
        crt_reference_label: str = DEFAULT_CRT_REFERENCE_LABEL,
    ) -> tuple[FullLagReport, Path]:
        """Parse uploaded pplus-lag-test or LAM2 v5 JSON text and save normalized report."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td) / "upload.json"
            tmp.write_text(raw_text, encoding="utf-8")
            capture, meta = load_capture_json(tmp)

        is_lam2 = meta.get("source_format") == "lam2_v5"
        raw_saved = meta.get("raw") if (not is_lam2 and isinstance(meta.get("raw"), dict)) else {}
        saved_audit = AuditReport.from_dict(raw_saved.get("audit")) if raw_saved else None
        saved_target = str(raw_saved.get("target_emulator") or "").strip() if raw_saved else ""

        if is_lam2 and crt_reference_ms == PPLUS_CRT_REFERENCE_ESTIMATE_MS:
            crt_reference_ms = MELEE_CRT_REFERENCE_MS
            crt_reference_label = "Melee Console + CRT + PDF"
        elif raw_saved:
            saved_crt = _safe_float(raw_saved.get("crt_reference_ms"), 0.0)
            if saved_crt > 0.0:
                crt_reference_ms = saved_crt
            saved_crt_lbl = str(raw_saved.get("crt_reference_label") or "").strip()
            if saved_crt_lbl:
                crt_reference_label = saved_crt_lbl

        if is_lam2:
            target_emulator = f"Imported LAM2 Capture ({Path(source_name).name})"
            eff_kind: str | None = None
            include_proj = False
        else:
            target_emulator = saved_target or "Project+ Dolphin"
            if saved_audit is not None and saved_audit.install_kind in (
                "brawl_online",
                "brawlback",
                "emissary_recomp",
                "project_plus",
            ):
                eff_kind = saved_audit.install_kind
            elif "brawlback" in target_emulator.lower():
                eff_kind = "brawlback"
            elif "emissary" in target_emulator.lower():
                eff_kind = "emissary_recomp"
            elif "brawl online" in target_emulator.lower():
                eff_kind = "brawl_online"
            else:
                eff_kind = "project_plus"
            saved_projs = raw_saved.get("online_projections")
            if isinstance(saved_projs, list):
                include_proj = len(saved_projs) > 0
            else:
                include_proj = eff_kind in ("brawl_online", "brawlback", "emissary_recomp")

        clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(source_name).stem).strip("._-") or "capture"
        stamp = time.strftime("%Y-%m-%d-%H-%M-%S")

        saved_pt = PresentTelemetrySummary.from_dict(raw_saved.get("present_telemetry")) if raw_saved else None
        saved_ov = raw_saved.get("overrides_applied") if isinstance(raw_saved.get("overrides_applied"), dict) else None
        saved_rb = raw_saved.get("rollback_session") if isinstance(raw_saved.get("rollback_session"), dict) else None
        saved_bd = raw_saved.get("breakdown") if isinstance(raw_saved.get("breakdown"), dict) else None
        if is_lam2:
            saved_eng_frames: int | None = 0
        elif saved_bd is not None:
            saved_eng_frames = _safe_int(saved_bd.get("engine_pipeline_frames", 0), 0)
        else:
            saved_eng_frames = None
        report = build_report_from_capture(
            capture,
            saved_audit,
            target_emulator=target_emulator,
            install_kind=eff_kind,
            crt_reference_ms=crt_reference_ms,
            crt_reference_label=crt_reference_label,
            include_online_projections=include_proj,
            present_telemetry=saved_pt,
            overrides_applied=saved_ov,
            rollback_session=saved_rb,
            engine_pipeline_frames=saved_eng_frames,
            extra_notes=[f"Imported from {Path(source_name).name}."],
        )
        self.output_dir.mkdir(parents=True, exist_ok=True)
        stem = unique_output_stem(self.output_dir, f"import-{stamp}-{clean_stem[:40]}")
        out_path = self.output_dir / f"{stem}.json"
        out_path.write_text(json.dumps(report.to_dict(), indent=2, allow_nan=False), encoding="utf-8")
        return report, out_path


def _resolve_brawl_online_metadata(
    user_dir: Path | None,
) -> tuple[Path | None, str, Path | None]:
    """Attach Brawl Online version and launcher Settings path even when user_dir is explicit."""
    bo = detect_brawl_online_install()
    if user_dir is None:
        if bo is None:
            return None, "", None
        return bo.user_dir, bo.version, bo.launcher_settings_path

    resolved_user = user_dir.resolve()
    if bo is not None and bo.user_dir is not None and bo.user_dir.resolve() == resolved_user:
        return user_dir, bo.version, bo.launcher_settings_path

    # Custom Brawl Online portable path: <bo_root>/netplay/User -> <bo_root>/Settings
    if resolved_user.parent.name.lower() == "netplay":
        cand_settings = resolved_user.parent.parent / "Settings"
        if cand_settings.is_file():
            return user_dir, "", cand_settings
    return user_dir, "", None


def _make_handler(state: GuiAppState, port: int) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    if port == 80:
        allowed_hosts.update({"127.0.0.1", "localhost"})
        allowed_origins.update({"http://127.0.0.1", "http://localhost"})

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep console quiet during normal GUI usage
            return

        def _check_local_headers(self, *, require_csrf: bool = False) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if not host or host not in allowed_hosts:
                self._send_json({"error": "Forbidden or missing Host header"}, HTTPStatus.FORBIDDEN, close=True)
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin not in allowed_origins:
                self._send_json({"error": "Forbidden cross-origin request"}, HTTPStatus.FORBIDDEN, close=True)
                return False
            if require_csrf:
                tok = (self.headers.get("X-CSRF-Token") or "").strip()
                if not secrets.compare_digest(tok, state.csrf_token):
                    self._send_json({"error": "Missing or invalid CSRF token"}, HTTPStatus.FORBIDDEN, close=True)
                    return False
            return True

        def _read_json_body(self) -> dict[str, Any] | None:
            if self.headers.get("Transfer-Encoding"):
                self._send_json(
                    {"error": "Transfer-Encoding is not supported"},
                    HTTPStatus.BAD_REQUEST,
                    close=True,
                )
                return None
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) > 1:
                self._send_json(
                    {"error": "Multiple Content-Length headers are not allowed"},
                    HTTPStatus.BAD_REQUEST,
                    close=True,
                )
                return None
            raw_len = cl_headers[0] if cl_headers else "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json({"error": "Invalid Content-Length"}, HTTPStatus.BAD_REQUEST, close=True)
                return None
            if length < 0:
                self._send_json({"error": "Negative Content-Length"}, HTTPStatus.BAD_REQUEST, close=True)
                return None
            if length > MAX_POST_BYTES:
                self._send_json(
                    {"error": "Request body too large"},
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    close=True,
                )
                return None
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(
                    body.decode("utf-8"),
                    parse_constant=_reject_non_finite_json,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json({"error": f"Invalid JSON body: {exc}"}, HTTPStatus.BAD_REQUEST, close=True)
                return None
            if not isinstance(parsed, dict):
                self._send_json({"error": "Expected JSON object"}, HTTPStatus.BAD_REQUEST, close=True)
                return None
            return parsed

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            status: HTTPStatus = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
            *,
            close: bool = False,
        ) -> None:
            should_close = close or int(status) >= 400
            if should_close:
                self.close_connection = True
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            if should_close:
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(
            self,
            obj: Any,
            status: HTTPStatus = HTTPStatus.OK,
            *,
            close: bool = False,
        ) -> None:
            payload = json.dumps(obj, allow_nan=False).encode("utf-8")
            self._send_bytes(
                payload,
                "application/json; charset=utf-8",
                status=status,
                close=close,
            )

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_local_headers(require_csrf=False):
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                state.record_heartbeat()
                html_file = STATIC_DIR / "index.html"
                text = html_file.read_text(encoding="utf-8")
                text = text.replace("__PPLUS_CSRF_TOKEN__", state.csrf_token)
                text = text.replace("__PPLUS_VERSION__", __version__)
                self._send_bytes(text.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/api/info":
                state.record_heartbeat()
                bo = detect_brawl_online_install()
                bb = detect_brawlback_install()
                em = detect_emissary_recomp_install()
                pm_exe = find_presentmon_exe()
                self._send_json(
                    {
                        "version": __version__,
                        "output_dir": str(state.output_dir),
                        "running_emulators": detect_running_emulators(),
                        "presentmon": {
                            "detected": pm_exe is not None,
                            "path": str(pm_exe) if pm_exe else "",
                        },
                        "default_stage_preset": DEFAULT_STAGE_PRESET,
                        "stage_presets": [
                            {
                                "key": preset.key,
                                "label": preset.label,
                                "stage_id": preset.stage_id,
                                "asl_mask": preset.asl_mask,
                                "description": preset.description,
                            }
                            for preset in STAGE_PRESETS.values()
                        ],
                        "crt_presets": {
                            "pplus_est": {
                                "ms": PPLUS_CRT_REFERENCE_ESTIMATE_MS,
                                "label": DEFAULT_CRT_REFERENCE_LABEL,
                            },
                            "pplus_mean": {
                                "ms": PPLUS_CRT_MEAN_PHASE_REFERENCE_MS,
                                "label": "Project+ 3.2.1 Wii + CRT Mean Phase (79.0 ms)",
                            },
                            "melee_crt": {
                                "ms": MELEE_CRT_REFERENCE_MS,
                                "label": "Melee Console + CRT + PDF (58.2 ms)",
                            },
                            "brawl_plus1f": {
                                "ms": BRAWL_VANILLA_CRT_REFERENCE_MS,
                                "label": "Vanilla Brawl Wii + CRT (83.9 ms)",
                            },
                        },
                        "brawl_online": {
                            "detected": bo is not None,
                            "version": bo.version if bo else "",
                            "dolphin_exe": str(bo.dolphin_exe) if (bo and bo.dolphin_exe) else "",
                            "launcher_dol": str(bo.launcher_dol) if (bo and bo.launcher_dol) else "",
                            "user_dir": str(bo.user_dir) if (bo and bo.user_dir) else "",
                            "brawl_iso": str(bo.brawl_iso) if (bo and bo.brawl_iso) else "",
                            "sd_raw": str(bo.sd_raw) if (bo and bo.sd_raw) else "",
                        },
                        "brawlback": {
                            "detected": bb is not None,
                            "version": bb.version if bb else "",
                            "dolphin_exe": str(bb.dolphin_exe) if (bb and bb.dolphin_exe) else "",
                            "launcher_dol": str(bb.launcher_dol) if (bb and bb.launcher_dol) else "",
                            "user_dir": str(bb.user_dir) if (bb and bb.user_dir) else "",
                            "brawl_iso": str(bb.brawl_iso) if (bb and bb.brawl_iso) else "",
                            "sd_raw": str(bb.sd_raw) if (bb and bb.sd_raw) else "",
                        },
                        "emissary_recomp": {
                            "detected": em is not None,
                            "version": em.version if em else "",
                            "dolphin_exe": str(em.dolphin_exe) if (em and em.dolphin_exe) else "",
                            "user_dir": str(em.user_dir) if (em and em.user_dir) else "",
                            "emissary_game_dir": str(em.emissary_game_dir)
                            if (em and em.emissary_game_dir)
                            else "",
                            "sd_raw": str(em.sd_raw) if (em and em.sd_raw) else "",
                            "online_user_dir": str(em.online_user_dir)
                            if (em and em.online_user_dir)
                            else "",
                        },
                    }
                )
                return

            if path == "/api/running-emulators":
                state.record_heartbeat()
                self._send_json({"running_emulators": detect_running_emulators()})
                return

            if path == "/api/job":
                state.record_heartbeat()
                snap = state.snapshot_job()
                self._send_json(snap)
                return

            if path == "/api/bench-job":
                state.record_heartbeat()
                self._send_json(state.snapshot_bench_job())
                return

            if path == "/api/benches":
                self._send_json({"benches": state.list_benches()})
                return

            if path.startswith("/api/benches/"):
                tail = urllib.parse.unquote(path[len("/api/benches/") :])
                if tail.endswith("/html"):
                    fname = tail[: -len("/html")]
                    if not fname.startswith("pplus-bench-"):
                        self._send_json({"error": "Bench not found"}, HTTPStatus.NOT_FOUND)
                        return
                    try:
                        b_path = state.load_run_path(fname)
                    except (ValueError, FileNotFoundError):
                        self._send_json({"error": "Bench not found"}, HTTPStatus.NOT_FOUND)
                        return
                    raw_html_sibling = b_path.with_suffix(".html")
                    if raw_html_sibling.is_symlink():
                        self._send_json({"error": "Bench HTML report not found"}, HTTPStatus.NOT_FOUND)
                        return
                    html_sibling = raw_html_sibling.resolve()
                    if html_sibling.parent != state.output_dir or not html_sibling.is_file():
                        self._send_json({"error": "Bench HTML report not found"}, HTTPStatus.NOT_FOUND)
                        return
                    dl_name = Path(fname).with_suffix(".html").name
                    self._send_bytes(
                        html_sibling.read_bytes(),
                        "text/html; charset=utf-8",
                        extra_headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
                    )
                    return
                if not tail.startswith("pplus-bench-"):
                    self._send_json({"error": "Bench not found"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    b_path = state.load_run_path(tail)
                except (ValueError, FileNotFoundError):
                    self._send_json({"error": "Bench not found"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    parsed_bench = json.loads(
                        b_path.read_text(encoding="utf-8", errors="replace"),
                        parse_constant=_reject_non_finite_json,
                    )
                    if not isinstance(parsed_bench, dict):
                        raise ValueError("Bench JSON must be an object")
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json({"error": "Invalid or non-finite bench JSON"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(parsed_bench)
                return

            if path == "/api/runs":
                self._send_json({"runs": state.list_runs()})
                return

            if path.startswith("/api/runs/"):
                tail = urllib.parse.unquote(path[len("/api/runs/") :])
                if tail.endswith("/html"):
                    fname = tail[: -len("/html")]
                    if fname.startswith("pplus-bench-"):
                        self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                        return
                    try:
                        run_path = state.load_run_path(fname)
                    except (ValueError, FileNotFoundError):
                        self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                        return
                    html_sibling = run_path.with_suffix(".html")
                    resolved_sibling = html_sibling.resolve()
                    if (
                        not html_sibling.is_symlink()
                        and resolved_sibling.parent == state.output_dir
                        and resolved_sibling.is_file()
                    ):
                        html_bytes = resolved_sibling.read_bytes()
                    else:
                        try:
                            cap, _ = load_capture_json(run_path)
                            raw = json.loads(
                                run_path.read_text(encoding="utf-8", errors="replace"),
                                parse_constant=_reject_non_finite_json,
                            )
                            if not isinstance(raw, dict):
                                raise ValueError("Run JSON must be an object")
                            crt_ms = _safe_float(
                                raw.get("crt_reference_ms"), PPLUS_CRT_REFERENCE_ESTIMATE_MS
                            )
                            if crt_ms <= 0.0:
                                crt_ms = PPLUS_CRT_REFERENCE_ESTIMATE_MS
                            saved_audit = AuditReport.from_dict(raw.get("audit"))
                            saved_pt = PresentTelemetrySummary.from_dict(raw.get("present_telemetry"))
                            saved_ov = _sanitize_overrides_summary(raw.get("overrides_applied"))
                            saved_rb = raw.get("rollback_session") if isinstance(raw.get("rollback_session"), dict) else None
                            saved_target = str(raw.get("target_emulator") or "Project+ Dolphin")
                            if saved_audit is not None and saved_audit.install_kind in (
                                "brawl_online",
                                "brawlback",
                                "emissary_recomp",
                                "project_plus",
                            ):
                                eff_kind_html: str | None = saved_audit.install_kind
                            elif "brawlback" in saved_target.lower():
                                eff_kind_html = "brawlback"
                            elif "emissary" in saved_target.lower():
                                eff_kind_html = "emissary_recomp"
                            elif "brawl online" in saved_target.lower():
                                eff_kind_html = "brawl_online"
                            else:
                                eff_kind_html = "project_plus"
                            saved_bd_html = raw.get("breakdown") if isinstance(raw.get("breakdown"), dict) else None
                            saved_eng_html: int | None = (
                                _safe_int(saved_bd_html.get("engine_pipeline_frames", 0), 0)
                                if saved_bd_html is not None
                                else None
                            )
                            rep = build_report_from_capture(
                                cap,
                                saved_audit,
                                target_emulator=saved_target,
                                install_kind=eff_kind_html,
                                crt_reference_ms=crt_ms,
                                crt_reference_label=str(raw.get("crt_reference_label") or ""),
                                include_online_projections=bool(raw.get("online_projections")),
                                present_telemetry=saved_pt,
                                overrides_applied=saved_ov,
                                rollback_session=saved_rb,
                                engine_pipeline_frames=saved_eng_html,
                            )
                            html_bytes = render_html_report(rep).encode("utf-8")
                        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                            self._send_json(
                                {"error": f"Could not render HTML report: {exc}"},
                                HTTPStatus.BAD_REQUEST,
                            )
                            return
                    dl_name = Path(fname).with_suffix(".html").name
                    self._send_bytes(
                        html_bytes,
                        "text/html; charset=utf-8",
                        extra_headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
                    )
                    return

                if tail.startswith("pplus-bench-"):
                    self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    run_path = state.load_run_path(tail)
                except (ValueError, FileNotFoundError):
                    self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_bytes(run_path.read_bytes(), "application/json; charset=utf-8")
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_local_headers(require_csrf=True):
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/api/heartbeat":
                if self._read_json_body() is None:
                    return
                state.record_heartbeat()
                self._send_json({"ok": True})
                return

            if path == "/api/client-close":
                if self._read_json_body() is None:
                    return
                state.record_client_close()
                self._send_json({"ok": True}, close=True)
                return

            if path == "/api/audit":
                body = self._read_json_body()
                if body is None:
                    return
                kind = str(body.get("kind") or "brawl_online")
                if kind not in ("brawl_online", "brawlback", "emissary_recomp", "project_plus"):
                    kind = "brawl_online"
                try:
                    explicit_user = _clean_optional_path(body.get("user_dir"), "user_dir")
                    explicit_game = _clean_optional_path(body.get("emissary_game_dir"), "emissary_game_dir")
                    explicit_online = _clean_optional_path(body.get("online_user_dir"), "online_user_dir")
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                if kind == "emissary_recomp":
                    user_dir, em_ver, game_dir, online_ud, settings_path = resolve_emissary_metadata(
                        explicit_user, explicit_game, explicit_online
                    )
                    if user_dir is None or not user_dir.is_dir():
                        self._send_json(
                            {"error": "EmissaryRecomp UserData directory not found. Enter a valid UserData folder path."},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    rep = audit_emissary_setup(
                        user_dir,
                        emissary_version=em_ver,
                        emissary_game_dir=game_dir,
                        online_user_dir=online_ud,
                        launcher_settings_path=settings_path,
                    )
                else:
                    if kind == "brawl_online":
                        user_dir, ver, settings_path = _resolve_brawl_online_metadata(explicit_user)
                    elif kind == "brawlback":
                        user_dir, ver, settings_path = resolve_brawlback_metadata(explicit_user)
                    else:
                        user_dir, ver, settings_path = explicit_user, "", None
                    if user_dir is None or not user_dir.is_dir():
                        self._send_json(
                            {"error": "Dolphin User directory not found. Enter a valid User folder path."},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    rep = audit_dolphin_setup(
                        user_dir,
                        install_kind=kind,
                        dolphin_version=ver,
                        launcher_settings_path=settings_path,
                    )
                self._send_json(rep.to_dict())
                return

            if path == "/api/adapter-status":
                body = self._read_json_body()
                if body is None:
                    return
                http_status, status_obj = state.check_adapter_status(mock=bool(body.get("mock", False)))
                self._send_json(status_obj, http_status)
                return

            if path == "/api/adapter-restore":
                body = self._read_json_body()
                if body is None:
                    return
                http_status, status_obj = state.restore_adapter_dolphin_mode(
                    mock=bool(body.get("mock", False))
                )
                self._send_json(status_obj, http_status)
                return

            if path == "/api/run":
                body = self._read_json_body()
                if body is None:
                    return
                http_status, msg = state.start_run_job(body)
                if http_status != HTTPStatus.ACCEPTED:
                    self._send_json({"error": msg}, http_status)
                    return
                self._send_json({"status": "running"}, HTTPStatus.ACCEPTED)
                return

            if path == "/api/bench":
                body = self._read_json_body()
                if body is None:
                    return
                http_status, msg = state.start_bench_job(body)
                if http_status != HTTPStatus.ACCEPTED:
                    self._send_json({"error": msg}, http_status)
                    return
                self._send_json({"status": "running"}, HTTPStatus.ACCEPTED)
                return

            if path == "/api/import":
                body = self._read_json_body()
                if body is None:
                    return
                raw_text = body.get("content")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    self._send_json({"error": "Missing JSON capture content"}, HTTPStatus.BAD_REQUEST)
                    return
                source_name = str(body.get("filename") or "imported.json")
                try:
                    report, out_path = state.import_capture_text(raw_text, source_name=source_name)
                except Exception as exc:
                    self._send_json({"error": f"Could not import capture: {exc}"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(
                    {
                        "filename": out_path.name,
                        "report": report.to_dict(),
                    }
                )
                return

            if path == "/api/shutdown":
                if self._read_json_body() is None:
                    return
                if state.is_job_running():
                    self._send_json(
                        {"error": "Cannot quit while a lag test, benchmark, or adapter USB operation is actively running. Close the emulator or wait for it to finish first."},
                        HTTPStatus.CONFLICT,
                        close=True,
                    )
                    return
                self._send_json({"status": "shutting_down"}, close=True)
                state.shutdown_event.set()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._check_local_headers(require_csrf=True):
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path.startswith("/api/runs/"):
                fname = urllib.parse.unquote(path[len("/api/runs/") :])
                if "/" in fname or "\\" in fname or not fname:
                    self._send_json({"error": "Invalid run filename"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    state.delete_run(fname)
                except ValueError:
                    self._send_json({"error": "Invalid run filename"}, HTTPStatus.BAD_REQUEST)
                    return
                except FileNotFoundError:
                    self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                    return
                except OSError as exc:
                    self._send_json({"error": f"Failed to delete run: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json({"deleted": fname})
                return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return Handler


def find_app_browser() -> str | None:
    """Locate Microsoft Edge or Google Chrome for standalone ``--app`` window mode."""
    if os.name == "nt":
        env_paths = [
            ("PROGRAMFILES(X86)", Path("Microsoft") / "Edge" / "Application" / "msedge.exe"),
            ("PROGRAMFILES", Path("Microsoft") / "Edge" / "Application" / "msedge.exe"),
            ("PROGRAMFILES", Path("Google") / "Chrome" / "Application" / "chrome.exe"),
            ("PROGRAMFILES(X86)", Path("Google") / "Chrome" / "Application" / "chrome.exe"),
            ("LOCALAPPDATA", Path("Google") / "Chrome" / "Application" / "chrome.exe"),
        ]
        for env_name, rel in env_paths:
            raw_root = (os.environ.get(env_name) or "").strip()
            if not raw_root:
                continue
            root = Path(raw_root)
            if not root.is_absolute():
                continue
            cand = root / rel
            if cand.is_file():
                return str(cand)
    for exe in ("msedge", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def open_app_window(url: str) -> None:
    """Open the GUI in a standalone desktop app window (or fallback browser tab)."""
    browser_exe = find_app_browser()
    if browser_exe:
        try:
            subprocess.Popen(
                [browser_exe, f"--app={url}", "--window-size=1260,860"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError:
            pass
    webbrowser.open(url)


def create_server(
    *,
    port: int = 0,
    output_dir: Path | None = None,
    client_factory: Callable[[bool], AdapterClient] | None = None,
) -> tuple[ThreadingHTTPServer, GuiAppState, str]:
    """Create and bind the localhost-only GUI HTTP server without blocking."""
    resolved_out = resolve_default_output_dir(output_dir)
    state = GuiAppState(output_dir=resolved_out, client_factory=client_factory)
    # Bind first with a temporary handler class, then bind exact port into Host/Origin checks
    server = ThreadingHTTPServer(("127.0.0.1", port), BaseHTTPRequestHandler)
    actual_port = int(server.server_address[1])
    server.RequestHandlerClass = _make_handler(state, actual_port)
    url = f"http://127.0.0.1:{actual_port}/"
    return server, state, url


def _start_lifecycle_watchdog(
    server: ThreadingHTTPServer,
    state: GuiAppState,
    *,
    close_grace_s: float = CLIENT_CLOSE_GRACE_SECONDS,
    idle_timeout_s: float = CLIENT_IDLE_TIMEOUT_SECONDS,
) -> threading.Thread:
    """Stop the local server cleanly when the desktop app window is closed."""

    def _watch() -> None:
        while not state.shutdown_event.wait(1.0):
            with state.lock:
                running = (
                    state.job.status == "running"
                    or state.bench_job.status == "running"
                    or state._usb_ops_active > 0
                )
                seen = state.client_seen
                closed_at = state.client_closed_at
                last_ping = state.last_client_ping
            if running or not seen:
                continue
            now = time.monotonic()
            if closed_at is not None and (now - closed_at) >= close_grace_s:
                state.shutdown_event.set()
                threading.Thread(target=server.shutdown, daemon=True).start()
                return
            if (now - last_ping) >= idle_timeout_s:
                state.shutdown_event.set()
                threading.Thread(target=server.shutdown, daemon=True).start()
                return

    t = threading.Thread(target=_watch, name="pplus-gui-watchdog", daemon=True)
    t.start()
    return t


def launch_gui(
    *,
    port: int = 0,
    output_dir: Path | None = None,
    open_browser: bool = True,
    auto_shutdown: bool | None = None,
) -> int:
    """Start the local GUI server, open the desktop app window, and serve until exit."""
    server, state, url = create_server(port=port, output_dir=output_dir)
    if sys.stdout is not None:
        print(f"Project+ Lag Test GUI running at {url}")
        print("Press Ctrl+C in this window or click Quit in the app to exit.")
    should_watch = open_browser if auto_shutdown is None else auto_shutdown
    if should_watch:
        _start_lifecycle_watchdog(server, state)
    if open_browser:
        open_app_window(url)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        state.shutdown_event.set()
        server.server_close()
    return 0
