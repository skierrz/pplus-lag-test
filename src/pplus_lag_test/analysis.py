"""Latency statistics, online delay projections, and standalone HTML report generation.

Computes quantiles, outlier filtering, display pixel response time, attributable vs
unattributed system latency breakdown, and Brawl Online / Brawlback offline/online
comparisons from Lossless Adapter photodiode runs.
"""

from __future__ import annotations

import html
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .config_audit import (
    FRAME_MS,
    AuditReport,
    brawl_online_delay_for_ping,
    brawl_online_delay_label,
    brawlback_latency_label,
)
from .usb_protocol import (
    AdapterCapture,
    BinaryLogEntry,
    DynamicLagTesterData,
    LagTestRunInfo,
    StaticLagTesterData,
)

# Reference constants
GAME_QUANTIZATION_AVG_MS = FRAME_MS / 2.0  # ~8.342 ms (59.94 Hz uniform phase)
GCC_POLL_OVERHEAD_MS = 0.26
OUTLIER_WINDOW_MS = 30.0

# Verified Brawl / Project+ 3.2.1 host engine pipeline depths (PADRead -> Present):
#   - Offline Brawl Online Dolphin (0.2.35+ 0xFFE0 Frame-End Present, OfflineInputDelay=0)
#     and EmissaryRecomp (v0.7.15 Frame-End Present):
#       1 host engine frame (16.683 ms): 0xFFE0 Frame-End Present removes the next-frame
#       GXCopyDisp wait, while Brawl's gfPadReadThread still reads 1 field before
#       ipPad::update (~17.5 ms).
#   - Offline Brawlback Dolphin & regular Project+ Dolphin (ImmediateXFB + Rush):
#       1 host engine frame (16.683 ms).
#   - Online Brawl Online / EmissaryRecomp (Gprb::Session w/ GC Host Decode + 0xFFE0):
#       0 extra host engine frames + D online delay frames: HostDecodeReadAt reads right
#       after PaceLoopTop(), so Online 1f (~17.6-17.9 ms) matches raw offline (~17.5 ms),
#       Online 0f is 1f faster than offline, and Online D = raw offline + (D - 1) * FRAME_MS.
#   - Online Brawl Online / EmissaryRecomp WITHOUT Host Decode (real Wii Remote):
#       1 host engine frame (gfPadReadThread) + D online delay frames = raw offline + D * FRAME_MS.
BRAWL_OFFLINE_ENGINE_FRAMES = 1
BRAWL_ONLINE_FRAME_END_ENGINE_FRAMES = 0
BRAWL_ONLINE_ENGINE_FRAMES = BRAWL_ONLINE_FRAME_END_ENGINE_FRAMES
BRAWL_NO_HOST_DECODE_ENGINE_FRAMES = 1

# Physically derived Console + CRT references (50% vertical screen center):
#   - Melee + PDF (Console + CRT):         58.2 ms (~3.49f; update+render+GXCopyDisp in 1 field)
#   - Project+ 3.2.1 (Wii + CRT, best):    67.2 ms (~4.03f; optimal gfPadReadThread phase phi)
#   - Project+ 3.2.1 (Wii + CRT, mean):    79.0 ms (~4.73f; average across un-locked 60 Hz pad drift)
#   - Vanilla Brawl (Wii + CRT, best):     83.9 ms (~5.03f; +1f unpatched m_padQueue)
MELEE_CRT_REFERENCE_MS = 58.2
PPLUS_CRT_REFERENCE_ESTIMATE_MS = 67.2
PPLUS_CRT_MEAN_PHASE_REFERENCE_MS = 79.0
BRAWL_VANILLA_CRT_REFERENCE_MS = 83.9
DEFAULT_CRT_REFERENCE_LABEL = "Project+ 3.2.1 Wii + CRT (67.2 ms)"

# Absolute 0-frame setup grade bands matching Lossless Adapter Manager 2's X / SSS..F scale.
# Grades always evaluate base_0f_ms directly (never shifted by custom CRT targets), while
# CRT parity and recommended delay compare against the selected crt_reference_ms.
_GRADE_BANDS: tuple[tuple[float, str, str, str], ...] = (
    (11.0, "X", "#c084fc", "Below physical floor - check sensor placement and refresh calibration."),
    (15.5, "SSS", "#22d3ee", "Approaches theoretical perfection."),
    (18.0, "SS", "#38bdf8", "Elite low-latency setup."),
    (21.0, "S+", "#34d399", "Tournament-grade; comfortably ahead of Console + CRT even at 2f delay."),
    (24.0, "S", "#4ade80", "Faster than Console + CRT even with 2f online delay."),
    (26.5, "A+", "#86efac", "Matches Console + CRT timing at 2f online delay."),
    (29.0, "A", "#a3e635", "Very close to Console + CRT parity."),
    (32.0, "B+", "#fde047", "Slightly slower than CRT parity at 2f delay; small tuning gains available."),
    (35.0, "B", "#facc15", "Solid setup with ~3-8 ms of reclaimable latency."),
    (38.0, "B-", "#fbbf24", "Moderate extra latency; review graphics and fullscreen settings."),
    (43.0, "C+", "#fb923c", "Noticeable extra latency; check Setup Audit warnings."),
    (49.0, "C", "#f97316", "High latency; check VSync, exclusive fullscreen, backend, and monitor mode."),
    (55.0, "C-", "#f87171", "Very high latency; major display or OS compositor bottleneck."),
    (float("inf"), "F", "#ef4444", "Severe input lag; fix display and emulator setup before competitive play."),
)


@dataclass
class SetupGrade:
    """Photodiode-measured setup grade (X / SSS..F) and Console + CRT parity summary."""

    grade: str
    color: str
    summary: str
    measured_avg80_ms: float
    base_0f_ms: float
    grade_score_ms: float
    crt_reference_ms: float
    measured_delay_frames: int
    host_decode_active: bool
    recommended_crt_delay_frames: int
    projected_at_recommended_delay_ms: float
    delta_at_recommended_delay_ms: float
    delta_at_2f_ms: float
    tuning_direction: str  # "deoptimize_to_crt" | "at_crt_parity" | "optimize_lower" | "check_calibration"
    tuning_tips: list[str] = field(default_factory=list)
    engine_pipeline_ms: float = 0.0
    analog_crt_delay_frames: float = 0.0
    configured_online_delay_frames: int = 2
    projected_at_configured_delay_ms: float = 0.0
    delta_at_configured_delay_ms: float = 0.0
    analog_crt_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _reject_non_finite_json(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {val}")


def _safe_bounded_int(raw: Any, default: int = 0, lo: int = 0, hi: int = 60) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
        return default
    try:
        v = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, v))


def compute_setup_grade(
    analysis: RunAnalysis,
    *,
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    crt_reference_label: str = "",
    measured_delay_frames: int = 0,
    configured_online_delay_frames: int | None = None,
    host_decode_active: bool = False,
    is_active_rollback: bool = False,
    engine_pipeline_frames: int = 0,
    refresh_hz: float = 60.0,
    vsync_enabled: bool | None = None,
    gfx_backend: str = "",
    audio_backend: str = "",
    borderless_or_windowed: bool = False,
    install_kind: str = "",
) -> SetupGrade | None:
    """Grade a photodiode run strictly from measured latency on the X / SSS..F scale.

    The letter grade depends ONLY on the measured photodiode latency (normalized
    by subtracting any live rollback delay and Brawl's inherent 1-frame EFB
    pipeline so PC + Emulator + GPU + Monitor + Adapter overhead sits on the
    universal 0f X / SSS..F scale). Emulator/display settings never adjust the
    grade; they only inform optional optimization tips below.
    """
    if (
        analysis.nb_measures <= 0
        or not math.isfinite(analysis.average80_ms)
        or analysis.average80_ms <= 0.0
        or not math.isfinite(crt_reference_ms)
        or crt_reference_ms <= 0.0
    ):
        return None

    eff_delay = max(0, min(60, int(measured_delay_frames)))
    eff_engine_frames = max(0, min(10, int(engine_pipeline_frames)))
    engine_ms = eff_engine_frames * FRAME_MS

    # Pure 0-frame measured system overhead (PC + Emulator + GPU + Monitor + Adapter).
    base_0f_ms = analysis.average80_ms - (eff_delay * FRAME_MS) - engine_ms
    physical_floor_ms = 11.0
    grade_score_ms = base_0f_ms

    if base_0f_ms < physical_floor_ms:
        _, grade, color, summary = _GRADE_BANDS[0]
    else:
        grade = "F"
        color = "#ef4444"
        summary = _GRADE_BANDS[-1][3]
        for upper, g_label, g_color, g_desc in _GRADE_BANDS[1:]:
            if grade_score_ms < upper:
                grade, color, summary = g_label, g_color, g_desc
                break

    # Compute true full-pipeline CRT parity & exact signed analog CRT-matching delay.
    # - Brawl Online 0.2.35+ / EmissaryRecomp v0.7.15+ (Frame-End Present + Host Decode):
    #     Online GC / host-decoded play has 0 extra engine frames beyond base_0f_ms, so
    #     Delay D projects to base_0f_ms + D * FRAME_MS (= raw_offline + (D - 1) * FRAME_MS).
    #     Without Host Decode during active rollback (eff_delay > 0, host_decode_active=False),
    #     gfPadReadThread adds 1 engine frame -> base_0f_ms + (1 + D) * FRAME_MS.
    # - Brawlback / regular Project+ Dolphin (eff_engine_frames > 0):
    #     Online play keeps 1 host engine frame -> base_0f_ms + (1 + D) * FRAME_MS.
    # - Melee / 0f captures (eff_engine_frames == 0):
    #     Delay D projects to base_0f_ms + D * FRAME_MS.
    active_rb = bool(is_active_rollback) or (eff_delay > 0)
    uses_frame_end_host_decode = install_kind in ("brawl_online", "emissary_recomp") and (
        (not active_rb) or host_decode_active
    )
    online_base_engine_f = 0 if (eff_engine_frames == 0 or uses_frame_end_host_decode) else 1
    online_baseline_ms = base_0f_ms + online_base_engine_f * FRAME_MS
    analog_delay_f = (crt_reference_ms - online_baseline_ms) / FRAME_MS
    recommended_delay = max(0, int(round(analog_delay_f)))
    proj_rec_ms = online_baseline_ms + recommended_delay * FRAME_MS

    cfg_delay = (
        max(0, min(60, int(configured_online_delay_frames)))
        if configured_online_delay_frames is not None
        else (eff_delay if eff_delay > 0 else 2)
    )
    proj_cfg_ms = online_baseline_ms + cfg_delay * FRAME_MS
    delta_cfg_ms = proj_cfg_ms - crt_reference_ms
    proj_2f_ms = online_baseline_ms + 2.0 * FRAME_MS
    delta_rec_ms = proj_rec_ms - crt_reference_ms
    delta_2f_ms = proj_2f_ms - crt_reference_ms

    crt_lbl = crt_reference_label.strip() or f"Console + CRT ({crt_reference_ms:.1f} ms)"
    faster_word = "faster" if delta_cfg_ms < 0.0 else "slower"
    analog_crt_summary = (
        f"If online delay were analog, a delay of {analog_delay_f:.2f}f would match {crt_lbl}. "
        f"At {cfg_delay}f online delay ({proj_cfg_ms:.2f} ms), your setup is "
        f"{abs(delta_cfg_ms):.2f} ms {faster_word} than {crt_lbl}."
    )

    is_brawlback = install_kind == "brawlback"
    delay_mode_label = (
        f"Brawlback {cfg_delay}f delay"
        if is_brawlback
        else (
            f"{cfg_delay}f online delay"
            if (eff_engine_frames > 0 or install_kind in ("brawl_online", "emissary_recomp"))
            else f"{cfg_delay}f delay"
        )
    )

    spread_10_90 = max(0.0, analysis.quantile90_ms - analysis.quantile10_ms)
    tips: list[str] = []
    if grade == "X":
        direction = "check_calibration"
        tips.append(
            "Normalized 0f system latency is faster than the 11.0 ms physical floor for a center-screen photodiode test. "
            "Verify the sensor was held at vertical screen center (not near the top edge) and confirm your monitor refresh rate."
        )
    elif delta_cfg_ms < -2.5:
        direction = "deoptimize_to_crt"
        tips.append(
            f"At {delay_mode_label} ({proj_cfg_ms:.1f} ms), this setup is {-delta_cfg_ms:.1f} ms faster than "
            f"{crt_lbl}. Analog CRT-matching delay is {analog_delay_f:.2f}f; "
            f"use {recommended_delay}f ({proj_rec_ms:.1f} ms, {delta_rec_ms:+.1f} ms vs CRT) to match console timing."
        )
        if vsync_enabled is False or spread_10_90 > 19.0:
            tips.append(
                "To tighten frame-to-frame consistency while moving closer to CRT timing, try turning VSync ON "
                "(adds ~half a refresh cycle and tightens 10%-90% spread toward ~16.7 ms)."
            )
    elif abs(delta_cfg_ms) <= 2.5:
        direction = "at_crt_parity"
        tips.append(
            f"At {delay_mode_label} ({proj_cfg_ms:.1f} ms), this setup sits right at Console + CRT parity "
            f"({delta_cfg_ms:+.1f} ms vs {crt_reference_ms:.1f} ms; analog CRT-matching delay: {analog_delay_f:.2f}f)."
        )
        if vsync_enabled is False and spread_10_90 > 20.0:
            tips.append(
                "If you prefer tighter timing consistency over raw minimum latency, compare VSync ON vs OFF "
                "in the Per-Run Tuning Overrides panel."
            )
    else:
        direction = "optimize_lower"
        tips.append(
            f"At {delay_mode_label} ({proj_cfg_ms:.1f} ms), this setup is +{delta_cfg_ms:.1f} ms slower than "
            f"{crt_lbl} (analog CRT-matching delay: {analog_delay_f:.2f}f). "
            f"Target {recommended_delay}f delay ({proj_rec_ms:.1f} ms, {delta_rec_ms:+.1f} ms vs CRT) or reclaim system latency below."
        )
        if vsync_enabled is True:
            tips.append("Disable VSync in the emulator (reclaims ~half a display refresh cycle).")
        if borderless_or_windowed:
            tips.append(
                "Switch to Exclusive Fullscreen and disable Windows Fullscreen Optimizations on the emulator .exe "
                "(often saves 3-4 ms on Windows)."
            )
        if gfx_backend and "vulkan" not in gfx_backend.lower():
            tips.append(
                f"Currently using {gfx_backend}; test Vulkan in Per-Run Overrides (generally lowest latency on modern GPUs)."
            )
        if audio_backend and audio_backend.lower() != "wasapi" and install_kind != "emissary_recomp":
            tips.append("Switch Audio Backend to WASAPI Exclusive (saves 2-3 frames of audio latency vs Cubeb).")
        if refresh_hz < 120.0:
            hz_fmt = f"{refresh_hz:.2f}".rstrip("0").rstrip(".")
            tips.append(
                f"Display is running at {hz_fmt} Hz; verify Windows Display Settings is at your monitor's maximum refresh rate."
            )
        tips.append(
            "Check monitor OSD: enable Instant Mode / Low-Latency / Game Mode and set AMA/Overdrive to High."
        )

    return SetupGrade(
        grade=grade,
        color=color,
        summary=summary,
        measured_avg80_ms=round(analysis.average80_ms, 2),
        base_0f_ms=round(base_0f_ms, 2),
        grade_score_ms=round(grade_score_ms, 2),
        crt_reference_ms=round(crt_reference_ms, 2),
        measured_delay_frames=eff_delay,
        host_decode_active=bool(host_decode_active),
        recommended_crt_delay_frames=recommended_delay,
        projected_at_recommended_delay_ms=round(proj_rec_ms, 2),
        delta_at_recommended_delay_ms=round(delta_rec_ms, 2),
        delta_at_2f_ms=round(delta_2f_ms, 2),
        tuning_direction=direction,
        tuning_tips=tips,
        engine_pipeline_ms=round(engine_ms, 2),
        analog_crt_delay_frames=round(analog_delay_f, 2),
        configured_online_delay_frames=cfg_delay,
        projected_at_configured_delay_ms=round(proj_cfg_ms, 2),
        delta_at_configured_delay_ms=round(delta_cfg_ms, 2),
        analog_crt_summary=analog_crt_summary,
    )


# Exact piecewise affine + quadratic irradiance calibration curves for Rev 2.x / 3.0 boards
_REV2_THRESHOLDS: tuple[int, ...] = (105, 260, 395, 520)
_REV2_AFFINE_COEFFS: dict[int, tuple[int, int]] = {
    0: (109758780317, -539184035512),
    1: (54935192819, -1300902606144),
    2: (33820173787, -337938095452),
    3: (19104433692, -344319414061),
    4: (4447019038, -546017804569),
    5: (3133096941, -411904254154),
    6: (1562359680, -190805189893),
}
_REV2_QUAD_COEFFS: dict[int, tuple[int, int, int]] = {
    0: (-335124554, 189659003234, -5235363051409),
    1: (-110023366, 112335002038, -8744939821017),
    2: (-32898529, 61135649527, -5996312380793),
    3: (-7385607, 29573614022, -3335447896062),
}


def max_sensitivity_level(board_revision_bcd: int) -> int:
    """Return the maximum photosensor sensitivity level (1-based denominator) for a board revision."""
    rev = int(board_revision_bcd)
    if rev <= 0:
        return 0
    if rev < 513:  # <= 0x0200
        return 1
    if rev <= 769:  # 0x0201..0x0301
        return 4
    return 2  # >= 0x0302


def _trunc_div(a: int, b: int) -> int:
    """Signed integer division truncating toward zero."""
    q = abs(a) // abs(b)
    return -q if (a < 0) ^ (b < 0) else q


def adc_to_nits(adc_reading: float, photo_config_id: int, board_revision_bcd: int) -> float:
    """Convert a 12-bit photodiode ADC sample to approximate luminance in nits.

    Handles newer rising-voltage board revisions (>= 0x0302 / 770), Rev 3.1
    (0x0301), piecewise affine+quadratic irradiance calibration for Rev 2.x/3.0
    (0x0200..0x0300), and inverted linear Rev 1.x (< 0x0200).
    """
    rev = int(board_revision_bcd)
    cfg = int(photo_config_id)
    val = float(adc_reading)
    if rev <= 0:
        return 0.0

    if rev >= 778:  # 0x030A+
        gain = 10.0 if cfg == 0 else 1.0
        return max(0.0, (val - 1241.0) * (373.0 / 2488.0) / 0.894 * gain)
    if rev >= 771:  # 0x0303..0x0309 (e.g. rev 3.8 = 0x0308 = 776)
        gain = 10.0 if cfg == 0 else 1.0
        return max(0.0, (val - 682.0) * (373.0 / 2488.0) * gain)
    if rev == 770:  # 0x0302
        gain = 1.0 if cfg == 0 else 4.7
        return max(0.0, (val - 682.0) * (373.0 / 2488.0) * gain)

    # Rev 2.x / 3.0 (0x0200..0x0300): piecewise quadratic + affine irradiance model
    if 512 <= rev <= 768:
        adc_u16 = max(0, min(65535, int(val)))
        inv_i = 4095 - adc_u16
        a_aff, b_aff = _REV2_AFFINE_COEFFS.get(cfg, (0, 1))
        aff_val = a_aff * inv_i + b_aff
        if cfg >= 4 or cfg < 0:
            irrad = aff_val
        else:
            qa, qb, qc = _REV2_QUAD_COEFFS[cfg]
            quad_val = qa * inv_i * inv_i + qb * inv_i + qc
            thresh = _REV2_THRESHOLDS[cfg]
            if inv_i <= thresh - 16:
                irrad = quad_val
            elif inv_i >= thresh + 16:
                irrad = aff_val
            else:
                irrad = _trunc_div((thresh + 16 - inv_i) * quad_val + (inv_i - thresh + 16) * aff_val, 32)
        if rev < 768:
            irrad = _trunc_div(irrad, 54) * 55
        if irrad <= 0:
            return 0.0
        factor = 3.7538241760326634e-11 if rev == 768 else 2.6461435978482942e-11
        return max(0.0, factor * float(irrad))

    # Older boards (< 0x0200 or 0x0301): inverted 12-bit ADC (4095 - reading)
    inv = max(0.0, 4095.0 - val)
    if rev == 769:  # 0x0301
        mult = {3: 1.0, 2: 2.0, 1: 4.0, 0: 8.0}.get(cfg, 1.0)
        return max(0.0, mult * (inv - 10.0) * (423.0 / 616.0))
    # Rev 1.x (< 512)
    return max(0.0, inv * (1000.0 / 910.0))


def _reverse_bits16(num: int) -> int:
    x = num & 0xFFFF
    out = 0
    for _ in range(16):
        out = (out << 1) | (x & 1)
        x >>= 1
    return out


def eager_sweep_phases_ms(count: int, period_us: int = 16683) -> list[float]:
    """Generate the 16-bit bit-reversed Van der Corput phase sweep sequence in ms."""
    n = max(0, int(count))
    p = max(1, int(period_us))
    return [(((_reverse_bits16(i) * p) // 65536) & 0xFFFF) / 1000.0 for i in range(n)]


def _neg_mod(a: float, n: float) -> float:
    """Wrap ``a`` into ``(-n, 0]`` matching truncated-remainder signed modulo."""
    return math.fmod(math.fmod(a, n) - n, n)


def _l05_norm_variance(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return (sum(math.sqrt(abs(v - mean)) for v in values) / n) ** 2


def compute_phase_sweep(
    run_info: LagTestRunInfo,
    measures_ticks: Sequence[int],
    *,
    milli_per_sof: float = 1.0,
    drift_adjustment_ppm: float = 0.0,
    deadline_phase_ms: float | None = None,
    period_ms: float = FRAME_MS,
) -> dict[str, Any] | None:
    """Compute phase-unwrapped timing sweep arrays and L0.5-optimal deadline phase.

    Uses the exact 16,683 us (59.94 Hz) bit-reversed Van der Corput phase sequence,
    seed crystal drift ``-(milli_per_sof - 1.0) * 1e6`` ppm, and searches 101
    candidate deadline phases minimizing L0.5-norm variance.
    """
    count = min(max(run_info.number_of_measures, 0), len(measures_ticks))
    if count < 2:
        return None
    tick_ms = run_info.microseconds_between_adc_reads / 1000.0
    actual_ms = [measures_ticks[i] * tick_ms for i in range(count)]
    period_us = int(round(period_ms * 1000.0))
    phases = eager_sweep_phases_ms(count, period_us=period_us)
    neg_phases = [_neg_mod(p, period_ms) for p in phases]

    iter_us = run_info.total_length_of_a_steady_state_iteration_in_us
    x_period_s = (iter_us / 1_000_000.0) if iter_us and iter_us > 0 else 0.6
    times_s = [round(i * x_period_s, 4) for i in range(count)]

    base_drift_ppm = -(float(milli_per_sof) - 1.0) * 1_000_000.0 if milli_per_sof else 0.0
    total_drift_ppm = base_drift_ppm + float(drift_adjustment_ppm)
    orig_avg = sum(actual_ms) / count

    def _eval(dl: float) -> tuple[list[float], list[float], list[float]]:
        offsets: list[float] = []
        projected: list[float] = []
        for i in range(count):
            off = _neg_mod(neg_phases[i] - dl + (total_drift_ppm / 1000.0) * i * x_period_s, period_ms)
            offsets.append(off)
            projected.append(actual_ms[i] + off + period_ms / 2.0)
        avg_proj = sum(projected) / count
        expected = [avg_proj - offsets[i] - period_ms / 2.0 for i in range(count)]
        return projected, offsets, expected

    if deadline_phase_ms is None:
        best_err = float("inf")
        best_dl = 0.0
        best_avg_diff = float("inf")
        for k in range(101):
            cand = (period_ms * k) / 100.0
            proj_k, _, _ = _eval(cand)
            err_k = _l05_norm_variance(proj_k)
            avg_diff = abs((sum(proj_k) / count) - orig_avg)
            if err_k < best_err - 1e-9 or (abs(err_k - best_err) <= 1e-9 and avg_diff < best_avg_diff):
                best_err = err_k
                best_dl = cand
                best_avg_diff = avg_diff
        chosen_dl = best_dl
    else:
        chosen_dl = max(0.0, min(period_ms, float(deadline_phase_ms)))

    projected, offsets, expected = _eval(chosen_dl)
    l05_err = _l05_norm_variance(projected)
    proj_sorted = sorted(projected)
    proj_med = linear_quantile(proj_sorted, 0.5)
    proj_q10 = linear_quantile(proj_sorted, 0.10)
    proj_q90 = linear_quantile(proj_sorted, 0.90)

    return {
        "count": count,
        "period_ms": period_ms,
        "x_period_s": x_period_s,
        "base_drift_ppm": round(base_drift_ppm, 2),
        "drift_adjustment_ppm": round(float(drift_adjustment_ppm), 2),
        "deadline_phase_ms": round(chosen_dl, 4),
        "l05_error": round(l05_err, 4),
        "projected_median_ms": round(proj_med, 2),
        "projected_spread_10_90_ms": round(max(0.0, proj_q90 - proj_q10), 2),
        "times_s": times_s,
        "actual_ms": [round(v, 2) for v in actual_ms],
        "expected_ms": [round(v, 2) for v in expected],
        "projected_ms": [round(v, 2) for v in projected],
        "offset_phase_ms": [round(v, 3) for v in offsets],
    }


def convert_waveforms_to_nits(
    waveforms: Sequence[Sequence[int]],
    photo_config_id: int,
    board_revision_bcd: int,
) -> list[list[float]]:
    """Convert all captured adapter ADC waveforms to calibrated nits series.

    Stock Lossless Adapter monitor-response waveforms (``bRequest=29``) store
    16x oversampled 12-bit ADC sums, so each sample is scaled by ``// 16``
    before applying the board-revision calibration curve.

    Returns an empty list when ``board_revision_bcd <= 0`` (unknown board
    revision), allowing callers to fall back cleanly to raw ADC units.
    """
    if int(board_revision_bcd) <= 0:
        return []
    return [
        [round(adc_to_nits(int(v) // 16, photo_config_id, board_revision_bcd), 2) for v in series]
        for series in waveforms
    ]


def compute_diagnostics(
    analysis: RunAnalysis,
    breakdown: LagBreakdown | None,
    *,
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    is_active_rollback: bool = False,
) -> list[dict[str, str]]:
    """Produce physical sanity diagnostics matching Lossless Adapter test heuristics."""
    diags: list[dict[str, str]] = []
    if analysis.nb_measures == 0:
        diags.append(
            {
                "severity": "fail",
                "title": "No valid flash measurements",
                "detail": "Ensure you press the adapter button to start flashes, hold for 20+ seconds, and press again to stop before closing Dolphin.",
            }
        )
        return diags

    avg_noun = "Measured active-rollback average" if is_active_rollback else "Offline average"
    if crt_reference_ms > 0.0:
        headroom_frames = (crt_reference_ms - analysis.average80_ms) / FRAME_MS
        if headroom_frames >= 1.5:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"CRT headroom: {headroom_frames:+.2f} frames",
                    "detail": (
                        f"{avg_noun} ({analysis.average80_ms:.2f} ms) is "
                        f"{crt_reference_ms - analysis.average80_ms:.2f} ms faster than the "
                        f"{crt_reference_ms:.1f} ms CRT baseline."
                    ),
                }
            )
        elif headroom_frames >= 0.0:
            diags.append(
                {
                    "severity": "info",
                    "title": f"CRT headroom: {headroom_frames:+.2f} frames",
                    "detail": (
                        f"{avg_noun} ({analysis.average80_ms:.2f} ms) is close to the "
                        f"{crt_reference_ms:.1f} ms CRT baseline; check Setup Audit items to reclaim latency."
                    ),
                }
            )
        else:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Slower than CRT baseline ({headroom_frames:+.2f} frames)",
                    "detail": (
                        f"{avg_noun} ({analysis.average80_ms:.2f} ms) exceeds the "
                        f"{crt_reference_ms:.1f} ms CRT baseline by {analysis.average80_ms - crt_reference_ms:.2f} ms."
                    ),
                }
            )

    if analysis.nb_measures < 15:
        diags.append(
            {
                "severity": "warn",
                "title": f"Too few measures recorded (n={analysis.nb_measures})",
                "detail": "Fewer than 15 measures were registered; results won't be accurate. Hold the adapter steady for 20+ seconds (100+ flashes).",
            }
        )
    elif analysis.nb_measures < 40:
        diags.append(
            {
                "severity": "info",
                "title": f"Short run sample count (n={analysis.nb_measures})",
                "detail": "Hold the adapter steady for 20+ seconds (100+ flashes) for tighter ~1 ms accuracy.",
            }
        )

    if analysis.outliers_excluded > (math.sqrt(analysis.nb_measures) / 2.0):
        diags.append(
            {
                "severity": "warn",
                "title": f"Excessive outliers excluded ({analysis.outliers_excluded} of {analysis.nb_measures + analysis.outliers_excluded})",
                "detail": (
                    "Too many outlier measures indicate unstable USB polling or CPU/GPU frame hitches. "
                    "Plug the adapter directly into a rear motherboard USB port (no hub/extension) and close heavy background apps."
                ),
            }
        )

    if analysis.polling_rate_hz >= 960.0:
        diags.append(
            {
                "severity": "pass",
                "title": f"USB polling rate healthy ({analysis.polling_rate_hz:.1f} Hz)",
                "detail": "Adapter is polling at full native 1000 Hz speed (~0.5 ms average USB latency).",
            }
        )
    elif analysis.polling_rate_hz >= 900.0:
        diags.append(
            {
                "severity": "info",
                "title": f"USB polling rate slightly under 1000 Hz ({analysis.polling_rate_hz:.1f} Hz)",
                "detail": "Normal on some USB hubs or extension cables. Plug directly into a rear motherboard port for peak stability.",
            }
        )
    elif analysis.polling_rate_hz > 0.0 and analysis.polling_rate_hz < 115.0:
        diags.append(
            {
                "severity": "warn",
                "title": f"USB polling rate severely capped ({analysis.polling_rate_hz:.1f} Hz)",
                "detail": (
                    "Consistent with a 125 Hz HIDUSBF underclock combined with a faulty/half-rate USB port "
                    "or unpowered hub. Remove any HIDUSBF override, plug directly into a rear motherboard port, and verify WinUSB."
                ),
            }
        )
    elif analysis.polling_rate_hz > 0.0 and analysis.polling_rate_hz < 130.0:
        diags.append(
            {
                "severity": "warn",
                "title": f"USB polling rate capped near ~125 Hz ({analysis.polling_rate_hz:.1f} Hz)",
                "detail": (
                    "Consistent with a 125 Hz HIDUSBF / stock-adapter polling cap. "
                    "Check HIDUSBF settings (set 1000 Hz / bInterval=1) or reinstall WinUSB via Zadig."
                ),
            }
        )
    elif analysis.polling_rate_hz > 0.0 and analysis.polling_rate_hz < 260.0:
        diags.append(
            {
                "severity": "warn",
                "title": f"USB polling rate capped near ~250 Hz ({analysis.polling_rate_hz:.1f} Hz)",
                "detail": (
                    "Matches a leftover 250 Hz HIDUSBF override (common from older adapter setups). "
                    "Either set HIDUSBF to 1000 Hz (bInterval=1) or clear the filter by switching driver to libusbK and back to WinUSB in Zadig."
                ),
            }
        )
    elif analysis.polling_rate_hz > 0.0 and analysis.polling_rate_hz < 520.0:
        diags.append(
            {
                "severity": "warn",
                "title": f"USB polling rate capped near ~500 Hz ({analysis.polling_rate_hz:.1f} Hz)",
                "detail": (
                    "Common half-rate USB controller quirk on some AMD Ryzen motherboards. "
                    "Test different rear motherboard USB ports (CPU-direct vs chipset) while checking live polling Hz in Dolphin."
                ),
            }
        )
    elif analysis.polling_rate_hz > 0.0:
        if analysis.outliers_excluded > (math.sqrt(analysis.nb_measures) / 5.0):
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Unstable USB polling rate ({analysis.polling_rate_hz:.1f} Hz with {analysis.outliers_excluded} outliers)",
                    "detail": (
                        "Sub-900 Hz polling accompanied by elevated outliers indicates USB contention, hub/extension drop-outs, "
                        "or heavy CPU preemption. Try another rear motherboard USB port and re-test."
                    ),
                }
            )
        elif analysis.outliers_excluded == 0:
            diags.append(
                {
                    "severity": "info",
                    "title": f"USB polling rate below 900 Hz ({analysis.polling_rate_hz:.1f} Hz, 0 outliers)",
                    "detail": (
                        "Occasional missed polls under load with zero outliers; minor real-world impact, "
                        "though plugging directly into a rear motherboard port without a hub is still recommended."
                    ),
                }
            )
        else:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"USB polling rate below 900 Hz ({analysis.polling_rate_hz:.1f} Hz)",
                    "detail": "Plug directly into a rear motherboard USB port (no hub/extension) and close heavy background apps.",
                }
            )

    spread_10_90 = max(0.0, analysis.quantile90_ms - analysis.quantile10_ms)
    if analysis.nb_measures >= 20:
        expected_vsync_off = FRAME_MS + (breakdown.display_scanout_ms if breakdown is not None else 8.33)
        if spread_10_90 > max(26.0, expected_vsync_off + 6.0):
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Wide 10%-90% latency spread ({spread_10_90:.2f} ms)",
                    "detail": (
                        f"Timing variance is larger than expected (~{FRAME_MS:.1f} ms with VSync On, "
                        f"~{expected_vsync_off:.1f} ms with VSync Off). Check for background frame drops, "
                        "DWM composition, or inconsistent GPU load."
                    ),
                }
            )
        elif spread_10_90 <= 18.0:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"Tight 10%-90% latency spread ({spread_10_90:.2f} ms)",
                    "detail": "Consistent frame delivery near the theoretical 1-frame (16.7 ms) quantization window.",
                }
            )

    if breakdown is not None:
        unattr = breakdown.unattributed_system_ms
        if unattr < 0.0:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Negative unattributed lag ({unattr:+.2f} ms)",
                    "detail": (
                        "A negative remainder is not physically expected. Verify the sensor was held at "
                        "50% vertical center of the display (not near the top edge) "
                        "and that monitor refresh rate matches the reported Hz."
                    ),
                }
            )
        elif unattr < 1.0:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Suspiciously low unattributed lag ({unattr:+.2f} ms)",
                    "detail": (
                        "Exceptionally fast remainder (< 1.0 ms). Confirm the sensor was held at 50% vertical "
                        "center rather than near the top edge of the monitor."
                    ),
                }
            )
        elif unattr < 3.0:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"Excellent unattributed system lag ({unattr:+.2f} ms)",
                    "detail": "Pipeline performs beyond expectations (minimal CPU/GPU/display processing overhead).",
                }
            )
        elif unattr < 5.5:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"Very good unattributed system lag ({unattr:+.2f} ms)",
                    "detail": "No hidden latency issues detected outside game quantization, scanout, and pixel response.",
                }
            )
        elif unattr < 7.5:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"Good unattributed system lag ({unattr:+.2f} ms)",
                    "detail": "Healthy system overhead (includes frame compute, GPU render/present, and monitor signal processing).",
                }
            )
        elif unattr < 10.0:
            diags.append(
                {
                    "severity": "info",
                    "title": f"Moderate unattributed system lag ({unattr:+.2f} ms)",
                    "detail": (
                        "Slightly higher than ideal (normal with heavier GPU load, shaders, or monitor processing). "
                        "Compare Vulkan vs D3D11/D3D12 or check monitor Game / Instant mode in Per-Run Overrides."
                    ),
                }
            )
        elif unattr < 12.0:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Elevated unattributed system lag ({unattr:+.2f} ms)",
                    "detail": (
                        "Higher than expected overhead. Check monitor Game / Instant mode, Exclusive Fullscreen, "
                        "Windows Fullscreen Optimizations, VSync, and graphics backend."
                    ),
                }
            )
        else:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"High unattributed system lag ({unattr:+.2f} ms)",
                    "detail": (
                        "Significant extra latency remains outside quantization, scanout, and pixel response. "
                        "Check monitor Game/Low-Latency mode, VSync, exclusive fullscreen, and graphics backend."
                    ),
                }
            )

        if analysis.remanence_measured:
            half_refresh = breakdown.display_scanout_ms
            delta_10_80 = analysis.average80_ms - analysis.average10_ms
            if 0.0 <= delta_10_80 < 1.0:
                diags.append(
                    {
                        "severity": "pass",
                        "title": "Sub-millisecond panel transition (< 1.0 ms)",
                        "detail": "Characteristic of OLED, CRT, or strobed/BFI displays with near-instant pixel response.",
                    }
                )
            elif (analysis.average80_ms - analysis.average60_ms) > 3.75 * max(
                analysis.average60_ms - analysis.average10_ms, 0.01
            ):
                diags.append(
                    {
                        "severity": "warn",
                        "title": "Abnormal upper-tail rise (possible light leak or backlight strobing)",
                        "detail": (
                            "The 60% to 80% luminance rise took >3.75x longer than 10% to 60%. Two common causes: "
                            "(1) ambient light leaking around the phototransistor (especially on curved monitors), "
                            "which corrupts the 10% floor and invalidates the estimated pixel response time - hold "
                            "the adapter flat/sealed or dim room lights and re-test; or (2) backlight strobing "
                            "(Zowie DyAc / BFI / ULMB) creating stepped pulses in the waveform chart. Inspect the "
                            "Monitor Response waveform below to confirm."
                        ),
                    }
                )
            if analysis.response_0_80_ms > 4.0 * half_refresh:
                diags.append(
                    {
                        "severity": "warn",
                        "title": f"Very slow pixel response ({analysis.response_0_80_ms:.2f} ms)",
                        "detail": (
                            "Pixel transition time exceeds 2 full refresh cycles. Check monitor Overdrive / AMA OSD "
                            "settings (and rtings recommended overdrive level), check for ambient light leak on "
                            "curved displays, and inspect the Monitor Response waveform chart."
                        ),
                    }
                )
            elif analysis.response_0_80_ms > 3.0 * half_refresh:
                diags.append(
                    {
                        "severity": "info",
                        "title": f"Moderate pixel response ({analysis.response_0_80_ms:.2f} ms)",
                        "detail": "Pixel transition time exceeds 1.5 refresh cycles.",
                    }
                )
    return diags


def linear_quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linearly interpolated quantile matching standard continuous quantile semantics."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    q_clamped = min(1.0, max(0.0, float(q)))
    pos = (n - 1) * q_clamped
    lo = int(pos)
    hi = lo + 1
    if hi >= n:
        return float(sorted_values[-1])
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


@dataclass
class RunAnalysis:
    """Statistical summary of one Lossless Adapter photodiode measurement run."""

    nb_measures: int
    outliers_excluded: int
    polling_rate_hz: float
    black_to_white: bool
    remanence_measured: bool
    added_delay_frames: int
    average10_ms: float
    average60_ms: float
    average80_ms: float
    average90_ms: float
    quantile01_ms: float
    quantile1_ms: float
    quantile10_ms: float
    median_ms: float
    quantile90_ms: float
    quantile99_ms: float
    quantile999_ms: float
    response_0_80_ms: float
    min_ms: float
    max_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LagBreakdown:
    """Decomposed latency budget for a Project+ Dolphin / Recomp setup."""

    measured_avg80_ms: float
    refresh_hz: float
    polling_rate_hz: float
    game_quantization_ms: float
    display_scanout_ms: float
    pixel_response_ms: float
    usb_polling_ms: float
    gcc_controller_ms: float
    added_delay_ms: float
    attributable_total_ms: float
    unattributed_system_ms: float
    engine_pipeline_ms: float = 0.0
    engine_pipeline_frames: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OnlineProjectionRow:
    """Projected Brawl Online effective latency for one network/delay scenario."""

    scenario: str
    delay_frames: int
    raw_added_delay_ms: float
    projected_no_host_decode_ms: float
    projected_with_host_decode_ms: float
    present_pacing_range_ms: str
    vs_crt_delta_ms: float
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FullLagReport:
    """Complete analysis payload persisted to JSON and rendered to HTML."""

    tool_version: str
    target_emulator: str
    crt_reference_ms: float
    crt_reference_label: str
    primary_run_index: int
    run_analyses: list[RunAnalysis]
    breakdown: LagBreakdown | None
    online_projections: list[OnlineProjectionRow]
    audit: AuditReport | None
    capture: AdapterCapture | None = None
    waveforms_nits: list[list[float]] = field(default_factory=list)
    diagnostics: list[dict[str, str]] = field(default_factory=list)
    present_telemetry: dict[str, Any] | None = None
    setup_grade: SetupGrade | None = None
    overrides_applied: dict[str, Any] = field(default_factory=dict)
    rollback_session: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_version": self.tool_version,
            "target_emulator": self.target_emulator,
            "crt_reference_ms": self.crt_reference_ms,
            "crt_reference_label": self.crt_reference_label,
            "primary_run_index": self.primary_run_index,
            "run_analyses": [r.to_dict() for r in self.run_analyses],
            "breakdown": self.breakdown.to_dict() if self.breakdown else None,
            "online_projections": [p.to_dict() for p in self.online_projections],
            "audit": self.audit.to_dict() if self.audit else None,
            "capture": self.capture.to_dict() if self.capture else None,
            "waveforms_nits": self.waveforms_nits,
            "diagnostics": self.diagnostics,
            "present_telemetry": self.present_telemetry,
            "setup_grade": self.setup_grade.to_dict() if self.setup_grade else None,
            "overrides_applied": self.overrides_applied,
            "rollback_session": self.rollback_session,
            "notes": self.notes,
        }


def analyze_run(
    run_info: LagTestRunInfo,
    measures_ticks: Sequence[int],
    *,
    added_delay_frames: int = 0,
) -> RunAnalysis:
    """Analyze one adapter run's raw ADC tick measurements."""
    tick_ms = run_info.microseconds_between_adc_reads / 1000.0
    delay_ms = added_delay_frames * FRAME_MS
    count = min(max(run_info.number_of_measures, 0), len(measures_ticks))
    if count <= 0:
        return RunAnalysis(
            nb_measures=0,
            outliers_excluded=0,
            polling_rate_hz=float(run_info.polling_rate),
            black_to_white=bool(run_info.black_to_white),
            remanence_measured=run_info.delta_count != 0,
            added_delay_frames=added_delay_frames,
            average10_ms=0.0,
            average60_ms=0.0,
            average80_ms=0.0,
            average90_ms=0.0,
            quantile01_ms=0.0,
            quantile1_ms=0.0,
            quantile10_ms=0.0,
            median_ms=0.0,
            quantile90_ms=0.0,
            quantile99_ms=0.0,
            quantile999_ms=0.0,
            response_0_80_ms=0.0,
            min_ms=0.0,
            max_ms=0.0,
        )

    raw_ms = sorted(measures_ticks[i] * tick_ms + delay_ms for i in range(count))
    med_raw = linear_quantile(raw_ms, 0.5)
    filtered = [x for x in raw_ms if abs(x - med_raw) <= OUTLIER_WINDOW_MS]
    outliers = len(raw_ms) - len(filtered)
    if not filtered:
        filtered = raw_ms
        outliers = 0

    avg80 = sum(filtered) / len(filtered)
    rem = run_info.delta_count != 0
    if rem:
        avg10 = avg80 + (run_info.delta10 * tick_ms) / run_info.delta_count
        avg60 = avg80 + (run_info.delta60 * tick_ms) / run_info.delta_count
        avg90 = avg80 + (run_info.delta90 * tick_ms) / run_info.delta_count
        # Extrapolate 0%->10% rise using Input Integrity's empirical 1/6 slope factor
        # on the 10%->60% interval, then add 10%->80% directly.
        resp_0_80 = max(0.0, (avg80 - avg10) + (avg60 - avg10) / 6.0)
    else:
        avg10 = avg60 = avg90 = 0.0
        resp_0_80 = 0.0

    return RunAnalysis(
        nb_measures=len(filtered),
        outliers_excluded=outliers,
        polling_rate_hz=float(run_info.polling_rate),
        black_to_white=bool(run_info.black_to_white),
        remanence_measured=rem,
        added_delay_frames=added_delay_frames,
        average10_ms=avg10,
        average60_ms=avg60,
        average80_ms=avg80,
        average90_ms=avg90,
        quantile01_ms=linear_quantile(filtered, 0.001),
        quantile1_ms=linear_quantile(filtered, 0.01),
        quantile10_ms=linear_quantile(filtered, 0.10),
        median_ms=linear_quantile(filtered, 0.50),
        quantile90_ms=linear_quantile(filtered, 0.90),
        quantile99_ms=linear_quantile(filtered, 0.99),
        quantile999_ms=linear_quantile(filtered, 0.999),
        response_0_80_ms=resp_0_80,
        min_ms=filtered[0],
        max_ms=filtered[-1],
    )


def compute_breakdown(
    analysis: RunAnalysis,
    *,
    refresh_hz: float = 60.0,
    measured_active_delay_frames: int = 0,
    engine_pipeline_frames: int = 0,
) -> LagBreakdown:
    """Break measured average latency into known physical/emulation components."""
    eff_refresh = max(float(refresh_hz), 1.0)
    eff_poll = analysis.polling_rate_hz if analysis.polling_rate_hz > 1.0 else 1000.0
    scanout_ms = 500.0 / eff_refresh
    usb_poll_ms = 500.0 / eff_poll
    total_delay_frames = max(0, int(analysis.added_delay_frames)) + max(0, int(measured_active_delay_frames))
    delay_ms = total_delay_frames * FRAME_MS
    eff_engine_frames = max(0, min(10, int(engine_pipeline_frames)))
    engine_ms = eff_engine_frames * FRAME_MS
    attributable = (
        GAME_QUANTIZATION_AVG_MS
        + engine_ms
        + scanout_ms
        + analysis.response_0_80_ms
        + usb_poll_ms
        + GCC_POLL_OVERHEAD_MS
        + delay_ms
    )
    unattributed = analysis.average80_ms - attributable
    return LagBreakdown(
        measured_avg80_ms=analysis.average80_ms,
        refresh_hz=eff_refresh,
        polling_rate_hz=eff_poll,
        game_quantization_ms=GAME_QUANTIZATION_AVG_MS,
        display_scanout_ms=scanout_ms,
        pixel_response_ms=analysis.response_0_80_ms,
        usb_polling_ms=usb_poll_ms,
        gcc_controller_ms=GCC_POLL_OVERHEAD_MS,
        added_delay_ms=delay_ms,
        attributable_total_ms=attributable,
        unattributed_system_ms=unattributed,
        engine_pipeline_ms=engine_ms,
        engine_pipeline_frames=eff_engine_frames,
    )


def build_brawl_online_projections(
    offline_avg80_ms: float,
    *,
    configured_input_delay: int = 0,
    rollback_present_pacing: bool = True,
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    target_emulator: str = "Project+ Dolphin",
    stage_label: str = "selected stage",
    engine_profile_frames: int = 1,
    configured_offline_delay_frames: int = 0,
) -> list[OnlineProjectionRow]:
    """Project effective Brawl Online latency from a raw offline (0f) measurement.

    Verified against Brawl Online 0.2.35+/0.2.36 (`0xFFE0` Frame-End Present,
    `GameplaySession.h`, `DolphinEngine.cpp`, `launcher/src/common/input_delay.ts`)
    and EmissaryRecomp v0.7.15:
      - Raw offline Project+ (`OfflineInputDelay = 0`) still pays 1 field (~17.5 ms)
        from Brawl's `gfPadReadThread`.
      - If Brawl Online's `"Same delay offline"` (`[Online] OfflineInputDelay = K`) is
        configured, normal offline play runs at ``offline_0f + K * 16.683 ms`` (while
        this lag test forces ``OfflineInputDelay = 0`` in its isolated temp config).
      - Online `Gprb::Session` with GC / host-decoded controllers reads after
        `PaceLoopTop()` (0 pad-thread frames), so Delay 1f online (~17.6-17.9 ms)
        matches raw offline (~17.5 ms), and Delay D = ``offline_0f + (D - 1) * 16.683 ms``.
        Automatic profiles add ``engine_profile_frames`` (`+1f` with Frame-End Present).
      - Without Host Decode (real Wii Remote), `gfPadReadThread` stays active and
        `EngineProfileFrames()` is 0, so Delay D_no_hd = ``offline_0f + D_no_hd * 16.683 ms``.
      - Online adaptive present pacing adds ``0 to +8 ms`` hold when enabled.
    """
    pacing_str = "0 to +8.0 ms (adaptive)" if rollback_present_pacing else "0.0 ms (disabled)"
    offline_name = target_emulator.strip() or "Project+ Dolphin"
    rows: list[OnlineProjectionRow] = []

    # Row 0: Raw offline 0f (measured directly with OfflineInputDelay = 0)
    rows.append(
        OnlineProjectionRow(
            scenario=f"Offline {offline_name} (0f raw, measured directly)",
            delay_frames=0,
            raw_added_delay_ms=0.0,
            projected_no_host_decode_ms=offline_avg80_ms,
            projected_with_host_decode_ms=offline_avg80_ms,
            present_pacing_range_ms="0.0 ms (offline)",
            vs_crt_delta_ms=offline_avg80_ms - crt_reference_ms,
            notes=(
                f"Direct photodiode measurement ({stage_label}) with OfflineInputDelay = 0 "
                "(1f gfPadReadThread pipeline; matches 1f online with GC Host Decode)."
            ),
        )
    )

    cfg_off = max(0, min(9, int(configured_offline_delay_frames)))
    if cfg_off > 0:
        off_add = cfg_off * FRAME_MS
        proj_off = offline_avg80_ms + off_add
        rows.append(
            OnlineProjectionRow(
                scenario=f"Offline {offline_name} (Saved OfflineInputDelay = {cfg_off}f)",
                delay_frames=cfg_off,
                raw_added_delay_ms=off_add,
                projected_no_host_decode_ms=proj_off,
                projected_with_host_decode_ms=proj_off,
                present_pacing_range_ms="0.0 ms (offline)",
                vs_crt_delta_ms=proj_off - crt_reference_ms,
                notes=(
                    f"Brawl Online 'Same delay offline' adds +{cfg_off}f (+{off_add:.2f} ms) during normal "
                    f"offline play to match {cfg_off + 1}f online with GC Host Decode."
                ),
            )
        )

    cfg_label = brawl_online_delay_label(configured_input_delay)
    eff_eng = max(0, min(9, int(engine_profile_frames)))
    auto_suffix = (
        f" (+{eff_eng}f Frame-End auto adjustment)"
        if eff_eng > 0
        else ""
    )
    scenarios = [
        (
            f"Online - Low Ping (~40 ms RTT, {cfg_label})",
            40.0,
            f"Typical regional match (Auto Normal < ~73 ms ping = {1 + eff_eng}f{auto_suffix}).",
        ),
        (
            f"Online - Mid Ping (~90 ms RTT, {cfg_label})",
            90.0,
            f"Cross-region match (Auto Normal 74 to 123 ms ping = {2 + eff_eng}f{auto_suffix}).",
        ),
        (
            f"Online - High Ping (~140 ms RTT, {cfg_label})",
            140.0,
            f"Long-distance match (Auto Normal 124 to 173 ms ping = {3 + eff_eng}f{auto_suffix}).",
        ),
    ]

    for label, ping_ms, note in scenarios:
        d_hd = brawl_online_delay_for_ping(configured_input_delay, ping_ms, engine_profile_frames=eff_eng)
        d_no_hd = brawl_online_delay_for_ping(configured_input_delay, ping_ms, engine_profile_frames=0)
        raw_add = d_hd * FRAME_MS
        with_hd = max(0.0, offline_avg80_ms + (d_hd - 1) * FRAME_MS)
        no_hd = max(0.0, offline_avg80_ms + d_no_hd * FRAME_MS)
        rows.append(
            OnlineProjectionRow(
                scenario=label,
                delay_frames=d_hd,
                raw_added_delay_ms=raw_add,
                projected_no_host_decode_ms=no_hd,
                projected_with_host_decode_ms=with_hd,
                present_pacing_range_ms=pacing_str,
                vs_crt_delta_ms=with_hd - crt_reference_ms,
                notes=note,
            )
        )
    return rows


def build_brawlback_projections(
    offline_avg80_ms: float,
    *,
    latency_mode: str = "safe",
    override_enabled: bool = False,
    override_delay: int = 1,
    override_rollback: int = 5,
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    target_emulator: str = "Brawlback Dolphin",
    stage_label: str = "selected stage",
) -> list[OnlineProjectionRow]:
    """Project effective Brawlback online latency from an offline measurement.

    Brawlback runs Project+ on GekkoNet whole-machine rollback at the
    ``vi_begin_field`` boundary:
      - Offline play runs at ``0f`` added delay (``input_delay_override = 0``).
      - Online play adds ``+D * 16.683 ms`` for ``D`` frames of input delay
        (chosen automatically by Brawlback Dolphin in ``Auto (Safe)`` mode, or
        fixed via Manual Latency Override ``0f..10f`` in UI, clamped ``0..60``
        per ``managed-launch-v1.schema.json`` / ``1f..10f`` rollback).
      - Unlike Brawl Online's ``Gprb::Session``, Brawlback rolls back the whole
        emulated Wii rather than bypassing Brawl's pad queue at the gameplay layer,
        so no ``-1f`` host-decode offset is subtracted here.
    """
    offline_name = target_emulator.strip() or "Brawlback Dolphin"
    d_cfg = max(0, min(60, 1 if isinstance(override_delay, bool) else int(override_delay)))
    r_cfg = max(1, min(10, 5 if isinstance(override_rollback, bool) else int(override_rollback)))
    mode_label = brawlback_latency_label(
        latency_mode,
        override_enabled=override_enabled,
        override_delay=d_cfg,
        override_rollback=r_cfg,
    )
    rows: list[OnlineProjectionRow] = [
        OnlineProjectionRow(
            scenario=f"Offline {offline_name} (measured directly)",
            delay_frames=0,
            raw_added_delay_ms=0.0,
            projected_no_host_decode_ms=offline_avg80_ms,
            projected_with_host_decode_ms=offline_avg80_ms,
            present_pacing_range_ms="0.0 ms (offline)",
            vs_crt_delta_ms=offline_avg80_ms - crt_reference_ms,
            notes=f"Direct photodiode measurement ({stage_label}) at 0f added delay.",
        )
    ]

    tiers: list[tuple[str, int, str]] = []
    seen_delays: set[int] = set()
    if override_enabled:
        tiers.append(
            (
                f"Online - Configured Override ({d_cfg}f delay / {r_cfg}f rollback)",
                d_cfg,
                f"Active Brawlback Manual Latency Override ({mode_label}).",
            )
        )
        seen_delays.add(d_cfg)

    for d_ref, desc in (
        (1, f"Reference 1f online input delay (+{FRAME_MS:.2f} ms; {mode_label})."),
        (2, f"Reference 2f online input delay (+{2 * FRAME_MS:.2f} ms; {mode_label})."),
        (3, f"Reference 3f online input delay (+{3 * FRAME_MS:.2f} ms; {mode_label})."),
    ):
        if d_ref in seen_delays:
            continue
        tiers.append((f"Online - {d_ref}f Added Delay", d_ref, desc))

    for label, d_frames, note in tiers:
        raw_add = d_frames * FRAME_MS
        proj = offline_avg80_ms + raw_add
        rows.append(
            OnlineProjectionRow(
                scenario=label,
                delay_frames=d_frames,
                raw_added_delay_ms=raw_add,
                projected_no_host_decode_ms=proj,
                projected_with_host_decode_ms=proj,
                present_pacing_range_ms="Whole-machine (vi_begin_field)",
                vs_crt_delta_ms=proj - crt_reference_ms,
                notes=note,
            )
        )
    return rows


def load_capture_json(path: Path) -> tuple[AdapterCapture, dict[str, Any]]:
    """Load either a native ``pplus-lag-test`` JSON capture or an imported LAM2 v5 JSON file.

    Returns ``(AdapterCapture, metadata_dict)``.
    """
    raw = json.loads(
        path.read_text(encoding="utf-8", errors="replace"),
        parse_constant=_reject_non_finite_json,
    )
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")

    # Native pplus-lag-test JSON format
    if "capture" in raw and isinstance(raw["capture"], dict):
        cap = raw["capture"]
        st = cap["static_data"]
        dyn = cap["dynamic_data"]
        runs = [LagTestRunInfo(**r) for r in cap.get("runs", [])]
        def _decode_log_entry(e: dict[str, Any]) -> BinaryLogEntry:
            ts_us_raw = e.get("timestamp_us")
            ts_us = int(ts_us_raw) if ts_us_raw is not None else None
            return BinaryLogEntry(
                log_id=int(e["log_id"]),
                timestamp_ms=int(e["timestamp_ms"]),
                args=tuple(int(a) for a in e.get("args", ())),
                timestamp_us=ts_us,
                description=str(e.get("description", "")),
            )

        core0 = [_decode_log_entry(e) for e in cap.get("core0_logs", [])]
        core1 = [_decode_log_entry(e) for e in cap.get("core1_logs", [])]
        dyn_by_run = [
            DynamicLagTesterData(
                milli_per_sof=float(d["milli_per_sof"]),
                max_index=int(d["max_index"]),
                photo_config_id=int(d["photo_config_id"]),
            )
            for d in cap.get("dynamic_data_by_run", [])
            if isinstance(d, dict)
        ]
        wf_indices = [int(x) for x in cap.get("waveform_measure_indices", []) if not isinstance(x, bool)]
        return (
            AdapterCapture(
                static_data=StaticLagTesterData(
                    bootloader_version_bcd=int(st["bootloader_version_bcd"]),
                    board_revision_bcd=int(st["board_revision_bcd"]),
                    lag_test_program_version_bcd=int(st["lag_test_program_version_bcd"]),
                ),
                dynamic_data=DynamicLagTesterData(
                    milli_per_sof=float(dyn["milli_per_sof"]),
                    max_index=int(dyn["max_index"]),
                    photo_config_id=int(dyn["photo_config_id"]),
                ),
                dynamic_data_by_run=dyn_by_run,
                runs=runs,
                measures_by_run=[list(m) for m in cap.get("measures_by_run", [])],
                waveforms=[list(w) for w in cap.get("waveforms", [])],
                waveform_measure_indices=wf_indices,
                core0_logs=core0,
                core1_logs=core1,
            ),
            {"source_format": "pplus_lag_test", "raw": raw},
        )

    # Imported LAM2 LagTestDataAndContexts-v5 JSON format
    if "lagTestRunInfo" in raw and "measures" in raw:
        st = raw.get("staticLagTesterData", {})
        dyn = raw.get("dynamicLagTesterData", {})
        r = raw["lagTestRunInfo"]
        info = LagTestRunInfo(
            start_index=int(r["startIndex"]),
            end_index=int(r["endIndex"]),
            delta10=int(r["delta10"]),
            delta60=int(r["delta60"]),
            delta90=int(r["delta90"]),
            delta_count=int(r["deltaCount"]),
            polling_rate=float(r["pollingRate"]),
            index_chart1=int(r["indexChart1"]),
            index_chart2=int(r["indexChart2"]),
            index_chart3=int(r["indexChart3"]),
            index_chart4=int(r["indexChart4"]),
            microseconds_between_adc_reads=int(r["microsecondsBetweenAdcReads"]),
            number_of_initial_iterations=int(r["numberOfInitialIterations"]),
            black_to_white=int(r["blackToWhite"]),
            total_length_of_an_initial_iteration_in_us=int(
                r["totalLengthOfAnInitialIterationInUs"]
            ),
            total_length_of_a_steady_state_iteration_in_us=int(
                r["totalLengthOfASteadyStateIterationInUs"]
            ),
        )
        raw_measures = [int(v) for v in raw.get("measures", [])]
        # In v5 single-run exports, measures[] is already sliced to this run (len == NumberOfMeasures)
        if len(raw_measures) >= info.end_index and info.start_index > 0 and info.end_index >= info.start_index:
            run_measures = raw_measures[info.start_index : info.end_index]
        else:
            run_measures = raw_measures[: max(info.number_of_measures, 0)]
        waveforms = [
            [int(v) for v in (m.get("data") or [])]
            for m in raw.get("monitorResponses", [])
            if isinstance(m, dict)
        ]
        return (
            AdapterCapture(
                static_data=StaticLagTesterData(
                    bootloader_version_bcd=int(st.get("bootloaderVersionBcd", 0)),
                    board_revision_bcd=int(st.get("boardRevisionBcd", 0)),
                    lag_test_program_version_bcd=int(st.get("lagTestProgramVersionBcd", 0)),
                ),
                dynamic_data=DynamicLagTesterData(
                    milli_per_sof=float(dyn.get("milliPerSoF", 1.0)),
                    max_index=int(dyn.get("maxIndex", 0)),
                    photo_config_id=int(dyn.get("photoConfigId", 0)),
                ),
                runs=[info],
                measures_by_run=[run_measures],
                waveforms=waveforms,
            ),
            {"source_format": "lam2_v5", "raw_context": raw.get("slippiInfo", {})},
        )

    raise ValueError(f"Unrecognized capture JSON format in {path}")


def _render_waveform_svg(
    waveforms: Sequence[Sequence[float]],
    tick_us: int,
    *,
    y_label: str = "Light (nits)",
) -> str:
    """Render an inline SVG photodiode luminance rise waveform chart."""
    non_empty = [w for w in waveforms if len(w) >= 2]
    if not non_empty:
        return "<p class='muted'>No photodiode waveform data captured.</p>"

    w_px, h_px = 760, 220
    pad_l, pad_r, pad_t, pad_b = 52, 20, 18, 34
    plot_w = w_px - pad_l - pad_r
    plot_h = h_px - pad_t - pad_b

    max_len = max(len(w) for w in non_empty)
    all_vals = [float(v) for w in non_empty for v in w]
    vmin, vmax = min(all_vals), max(all_vals)
    vspan = max(vmax - vmin, 1e-3)
    max_ms = (max_len - 1) * (tick_us / 1000.0)

    colors = ("#38bdf8", "#a78bfa", "#34d399", "#fbbf24")
    polylines: list[str] = []
    for idx, series in enumerate(non_empty[:4]):
        pts: list[str] = []
        step = max(1, len(series) // 300)
        for i in range(0, len(series), step):
            x = pad_l + (i / max(max_len - 1, 1)) * plot_w
            y = pad_t + plot_h - ((float(series[i]) - vmin) / vspan) * plot_h
            pts.append(f"{x:.1f},{y:.1f}")
        col = colors[idx % len(colors)]
        polylines.append(
            f'<polyline fill="none" stroke="{col}" stroke-width="2" '
            f'stroke-opacity="0.9" points="{" ".join(pts)}" />'
        )

    grid: list[str] = []
    for g in range(5):
        gy = pad_t + (g / 4.0) * plot_h
        grid.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w_px - pad_r}" y2="{gy:.1f}" '
            f'stroke="#334155" stroke-dasharray="3,3" />'
        )
    for t_idx in range(6):
        gx = pad_l + (t_idx / 5.0) * plot_w
        t_ms = (t_idx / 5.0) * max_ms
        grid.append(
            f'<line x1="{gx:.1f}" y1="{pad_t}" x2="{gx:.1f}" y2="{pad_t + plot_h}" '
            f'stroke="#1e293b" />'
        )
        grid.append(
            f'<text x="{gx:.1f}" y="{h_px - 10}" fill="#94a3b8" font-size="11" '
            f'text-anchor="middle">{t_ms:.0f} ms</text>'
        )

    return (
        f'<svg viewBox="0 0 {w_px} {h_px}" width="100%" style="max-width:{w_px}px;height:auto;'
        f'background:#0f172a;border-radius:8px;border:1px solid #1e293b">'
        + "".join(grid)
        + "".join(polylines)
        + f'<text x="14" y="{pad_t + plot_h / 2:.1f}" fill="#94a3b8" font-size="11" '
        f'transform="rotate(-90 14 {pad_t + plot_h / 2:.1f})" text-anchor="middle">{html.escape(y_label)}</text>'
        + "</svg>"
    )


def render_html_report(report: FullLagReport) -> str:
    """Generate a self-contained HTML report with inline SVG charts and setup audit."""
    esc = html.escape
    primary = (
        report.run_analyses[report.primary_run_index]
        if report.run_analyses and 0 <= report.primary_run_index < len(report.run_analyses)
        else None
    )

    rb = report.rollback_session if isinstance(report.rollback_session, dict) else None
    is_active_rb = bool(rb and rb.get("mode") == "active_rollback")
    rb_delay_int = _safe_bounded_int(rb.get("delay_frames") if rb else 0, 0, 0, 60)
    avg_card_label = (
        f"Measured Active-Rollback Avg ({rb_delay_int}f, 80%)"
        if is_active_rb
        else "Measured Offline P+ Avg (80%)"
    )

    grade_html = ""
    if report.setup_grade is not None:
        g = report.setup_grade
        g_col = g.color if (isinstance(g.color, str) and len(g.color) == 7 and g.color.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in g.color[1:])) else "#22d3ee"
        tips_li = "".join(f"<li>{esc(t)}</li>" for t in g.tuning_tips)
        tips_block = f"<ul style='margin:8px 0 0;padding-left:18px;color:#cbd5e1;'>{tips_li}</ul>" if tips_li else ""
        rec_sign = "+" if g.delta_at_recommended_delay_ms >= 0 else ""
        crt_summary_block = (
            f"<div style='margin-top:6px;color:#e2e8f0;font-size:0.93rem;'>{esc(g.analog_crt_summary)}</div>"
            if g.analog_crt_summary
            else ""
        )
        grade_html = f"""
        <div class="card" style="display:flex;gap:18px;align-items:flex-start;margin:18px 0;border-color:{g_col};">
          <div style="min-width:86px;text-align:center;padding:10px 14px;border-radius:10px;background:#020617;border:2px solid {g_col};">
            <div style="font-size:0.72rem;text-transform:uppercase;color:#94a3b8;letter-spacing:0.06em;">Grade</div>
            <div style="font-size:2.2rem;font-weight:800;line-height:1.1;color:{g_col};">{esc(g.grade)}</div>
          </div>
          <div style="flex:1;">
            <div style="font-weight:700;font-size:1.02rem;color:#f8fafc;">{esc(g.summary)}</div>
            {crt_summary_block}
            <div class="muted" style="margin-top:4px;">
              System 0f Score: <code>{g.base_0f_ms:.2f} ms</code>{f" | Project+ Engine Pipeline: <code>+{g.engine_pipeline_ms:.2f} ms</code>" if g.engine_pipeline_ms > 0.0 else ""} |
              Analog CRT Delay: <code>{g.analog_crt_delay_frames:.2f}f</code> |
              Recommended: <code>{g.recommended_crt_delay_frames}f</code>
              ({g.projected_at_recommended_delay_ms:.1f} ms, {rec_sign}{g.delta_at_recommended_delay_ms:.1f} ms vs {g.crt_reference_ms:.1f} ms CRT)
            </div>
            {tips_block}
          </div>
        </div>
        """

    meta_pills_html = ""
    pills: list[str] = []
    if is_active_rb and rb is not None:
        eng_lbl = str(rb.get("engine_label") or rb.get("engine") or "Active Rollback")
        status_suffix = (
            " | Verified Live"
            if rb.get("verified_running")
            else (" | Mock Preview" if rb.get("mock_preview") else " | Unverified")
        )
        pills.append(
            f"<span class='badge info'>ACTIVE ROLLBACK: {esc(eng_lbl)} | {rb_delay_int}f delay"
            f"{esc(status_suffix)}</span>"
        )
    if report.overrides_applied:
        ov_items = ", ".join(f"{k}={v}" for k, v in report.overrides_applied.items())
        pills.append(f"<span class='badge ok'>PER-RUN OVERRIDES: {esc(ov_items)}</span>")
    if pills:
        meta_pills_html = f"<div style='display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 4px;'>{''.join(pills)}</div>"

    summary_cards = ""
    if primary is not None:
        delta_crt = primary.average80_ms - report.crt_reference_ms
        sign = "+" if delta_crt >= 0 else ""
        unattr = (
            f"{report.breakdown.unattributed_system_ms:+.2f} ms"
            if report.breakdown is not None
            else "n/a"
        )
        resp_big = f"{primary.response_0_80_ms:.2f} ms" if primary.remanence_measured else "n/a"
        resp_sub = (
            f"10%: {primary.average10_ms:.2f} | 60%: {primary.average60_ms:.2f} | 90%: {primary.average90_ms:.2f} ms"
            if primary.remanence_measured
            else "Remanence deltas not captured on this run"
        )
        sens_str = ""
        crys_str = ""
        if report.capture is not None:
            dyn_cur = (
                report.capture.dynamic_data_by_run[report.primary_run_index]
                if report.capture.dynamic_data_by_run
                and 0 <= report.primary_run_index < len(report.capture.dynamic_data_by_run)
                else report.capture.dynamic_data
            )
            max_s = max_sensitivity_level(report.capture.static_data.board_revision_bcd)
            sens_lvl = int(dyn_cur.photo_config_id) + 1
            sens_str = f" | Sens {sens_lvl}/{max_s}" if max_s > 0 else f" | Sens {sens_lvl}"
            if dyn_cur.milli_per_sof and math.isfinite(dyn_cur.milli_per_sof):
                ppm = int(round((dyn_cur.milli_per_sof - 1.0) * 1_000_000.0))
                crys_str = f" | Crystal {ppm:+d} ppm"
        summary_cards = f"""
        <div class="grid">
          <div class="card">
            <div class="label">{esc(avg_card_label)}</div>
            <div class="big">{primary.average80_ms:.2f} ms</div>
            <div class="sub">Median {primary.median_ms:.2f} ms | n={primary.nb_measures} ({primary.outliers_excluded} outliers)</div>
          </div>
          <div class="card">
            <div class="label">vs {esc(report.crt_reference_label)}</div>
            <div class="big">{sign}{delta_crt:.2f} ms</div>
            <div class="sub">Reference baseline: {report.crt_reference_ms:.1f} ms</div>
          </div>
          <div class="card">
            <div class="label">Pixel Response (0% to 80%)</div>
            <div class="big">{resp_big}</div>
            <div class="sub">{resp_sub}</div>
          </div>
          <div class="card">
            <div class="label">Unattributed System Lag</div>
            <div class="big">{unattr}</div>
            <div class="sub">Polling: {primary.polling_rate_hz:.1f} Hz{esc(sens_str)}{esc(crys_str)}</div>
          </div>
        </div>
        """

    quantile_rows = ""
    if primary is not None:
        quantile_rows = f"""
        <h2>Latency Distribution (Primary Run)</h2>
        <table>
          <thead><tr><th>0.1%</th><th>1%</th><th>10%</th><th>50% (Median)</th><th>90%</th><th>99%</th><th>99.9%</th></tr></thead>
          <tbody><tr>
            <td>{primary.quantile01_ms:.2f} ms</td>
            <td>{primary.quantile1_ms:.2f} ms</td>
            <td>{primary.quantile10_ms:.2f} ms</td>
            <td><strong>{primary.median_ms:.2f} ms</strong></td>
            <td>{primary.quantile90_ms:.2f} ms</td>
            <td>{primary.quantile99_ms:.2f} ms</td>
            <td>{primary.quantile999_ms:.2f} ms</td>
          </tr></tbody>
        </table>
        """

    breakdown_html = ""
    if report.breakdown is not None:
        b = report.breakdown
        hz_fmt = f"{b.refresh_hz:.2f}".rstrip("0").rstrip(".")
        engine_row_html = (
            f"<tr><td>Brawl / Project+ Engine Pipeline ({b.engine_pipeline_frames}f)</td>"
            f"<td>{b.engine_pipeline_ms:.2f} ms</td>"
            f"<td>{'Brawl gfPadReadThread / EFB frame pipeline (1f host frame)' if b.engine_pipeline_frames == 1 else 'async pad-thread + EFB render pipeline (2f)'}</td></tr>"
            if b.engine_pipeline_ms > 0.0
            else ""
        )
        delay_row_html = (
            f"<tr><td>Active Rollback / Added Input Delay</td><td>{b.added_delay_ms:.2f} ms</td>"
            f"<td>{b.added_delay_ms / FRAME_MS:.1f}f configured delay</td></tr>"
            if b.added_delay_ms > 0.0
            else ""
        )
        breakdown_html = f"""
        <h2>Latency Breakdown</h2>
        <table>
          <thead><tr><th>Component</th><th>Contribution</th><th>Notes</th></tr></thead>
          <tbody>
            <tr><td>59.94 Hz Game Frame Quantization</td><td>{b.game_quantization_ms:.2f} ms</td><td>Average half-frame phase (16.683 / 2)</td></tr>
            {engine_row_html}
            <tr><td>Display Scanout ({hz_fmt} Hz, center)</td><td>{b.display_scanout_ms:.2f} ms</td><td>500 / {hz_fmt} Hz</td></tr>
            <tr><td>Display Pixel Response (0% to 80%)</td><td>{b.pixel_response_ms:.2f} ms</td><td>Estimated from 10% / 60% / 80% thresholds</td></tr>
            <tr><td>Adapter USB Polling ({b.polling_rate_hz:.0f} Hz)</td><td>{b.usb_polling_ms:.2f} ms</td><td>500 / {b.polling_rate_hz:.0f} Hz</td></tr>
            <tr><td>GameCube Controller Overhead</td><td>{b.gcc_controller_ms:.2f} ms</td><td>Standard GCC wire baseline</td></tr>
            {delay_row_html}
            <tr><td><strong>Unattributed System / Emulator / Display Processing</strong></td><td><strong>{b.unattributed_system_ms:+.2f} ms</strong></td><td>Measured total minus attributable budget</td></tr>
          </tbody>
        </table>
        """

    proj_html = ""
    if report.online_projections:
        is_brawlback_rep = (
            (report.audit is not None and report.audit.install_kind == "brawlback")
            or "brawlback" in (report.target_emulator or "").lower()
        )
        if is_brawlback_rep:
            rows = "".join(
                f"<tr><td>{esc(p.scenario)}</td><td>{p.delay_frames}f</td>"
                f"<td>{p.projected_no_host_decode_ms:.2f} ms</td>"
                f"<td>{esc(p.present_pacing_range_ms)}</td>"
                f"<td>{p.vs_crt_delta_ms:+.2f} ms</td>"
                f"<td class='muted'>{esc(p.notes)}</td></tr>"
                for p in report.online_projections
            )
            proj_html = f"""
        <h2>Brawlback Online Latency Projections (GekkoNet Whole-Machine Rollback)</h2>
        <p class="muted">Brawlback runs 0f added delay offline. Online matches use GekkoNet whole-machine rollback on <code>vi_begin_field</code> and add +16.683 ms per frame of input delay selected automatically by Brawlback Dolphin or configured via Manual Latency Override.</p>
        <table>
          <thead><tr><th>Scenario</th><th>Delay</th><th>Projected Online</th><th>Rollback Model</th><th>vs CRT Ref</th><th>Notes</th></tr></thead>
          <tbody>{rows}</tbody>
        </table>
        """
        else:
            rows = "".join(
                f"<tr><td>{esc(p.scenario)}</td><td>{p.delay_frames}f</td>"
                f"<td>{p.projected_with_host_decode_ms:.2f} ms</td>"
                f"<td>{p.projected_no_host_decode_ms:.2f} ms</td>"
                f"<td>{esc(p.present_pacing_range_ms)}</td>"
                f"<td>{p.vs_crt_delta_ms:+.2f} ms</td>"
                f"<td class='muted'>{esc(p.notes)}</td></tr>"
                for p in report.online_projections
            )
            proj_html = f"""
        <h2>Brawl Online Effective Latency Projections</h2>
        <p class="muted">With <code>0xFFE0</code> Frame-End Present (Brawl Online 0.2.35+ / EmissaryRecomp v0.7.15+), raw offline play (<code>OfflineInputDelay = 0</code>) still carries 1f (16.683 ms) from Brawl's <code>gfPadReadThread</code>. Online GC / host-decoded matches read right after loop-top pacing, so 1f online matches raw offline and Delay D = raw offline + (D - 1) * 16.683 ms (plus optional 0 to 8 ms adaptive present pacing). Automatic profiles include +1f (<code>Engine::ProfileDelayFrames()</code>) on host-decoded controllers; Fixed delays stay as set. Real Wii Remotes (No Host Decode) keep the 1f pad thread and do not receive the +1f auto-profile bump (<code>EngineProfileFrames = 0</code>), so Automatic profiles match GC Host Decode while Fixed delays add +Df over raw offline.</p>
        <table>
          <thead><tr><th>Scenario</th><th>Delay</th><th>Est. Online (w/ Host Decode)</th><th>No Host Decode (Wii Remote)</th><th>Present Pacing</th><th>vs CRT Ref</th><th>Notes</th></tr></thead>
          <tbody>{rows}</tbody>
        </table>
        """

    waveform_html = ""
    if report.waveforms_nits:
        tick_us = (
            report.capture.runs[report.primary_run_index].microseconds_between_adc_reads
            if report.capture and report.capture.runs and 0 <= report.primary_run_index < len(report.capture.runs)
            else 100
        )
        waveform_html = (
            "<h2>Photodiode Luminance Waveforms (Calibrated Nits)</h2>"
            + _render_waveform_svg(report.waveforms_nits, tick_us, y_label="Luminance (nits)")
        )
    elif report.capture is not None and report.capture.waveforms:
        tick_us = (
            report.capture.runs[report.primary_run_index].microseconds_between_adc_reads
            if report.capture.runs and 0 <= report.primary_run_index < len(report.capture.runs)
            else 100
        )
        waveform_html = (
            "<h2>Photodiode Luminance Waveforms</h2>"
            + _render_waveform_svg(report.capture.waveforms, tick_us, y_label="ADC Light")
        )

    diag_html = ""
    if report.diagnostics:
        badge_map_d = {"pass": "ok", "info": "info", "warn": "warn", "fail": "fail"}
        d_rows = "".join(
            f"<tr><td><span class='badge {badge_map_d.get(d.get('severity', 'info'), 'info')}'>"
            f"{esc(d.get('severity', 'info').upper())}</span></td>"
            f"<td><strong>{esc(d.get('title', ''))}</strong></td>"
            f"<td>{esc(d.get('detail', ''))}</td></tr>"
            for d in report.diagnostics
        )
        diag_html = (
            "<h2>Physical Sanity Diagnostics</h2>"
            "<table><thead><tr><th>Status</th><th>Finding</th><th>Details</th></tr></thead>"
            f"<tbody>{d_rows}</tbody></table>"
        )

    def _pt_float(d: dict[str, Any], key: str, default: float = 0.0) -> float:
        v = d.get(key)
        if isinstance(v, bool) or v is None:
            return default
        try:
            fv = float(v)
            return fv if math.isfinite(fv) else default
        except (TypeError, ValueError):
            return default

    def _pt_opt_float(d: dict[str, Any], key: str) -> float | None:
        v = d.get(key)
        if isinstance(v, bool) or v is None:
            return None
        try:
            fv = float(v)
            return fv if math.isfinite(fv) else None
        except (TypeError, ValueError):
            return None

    def _pt_int(d: dict[str, Any], key: str, default: int = 0) -> int:
        v = d.get(key)
        if isinstance(v, bool) or v is None:
            return default
        try:
            fv = float(v)
            return int(fv) if math.isfinite(fv) else default
        except (TypeError, ValueError):
            return default

    pt_html = ""
    if isinstance(report.present_telemetry, dict) and _pt_int(report.present_telemetry, "frames_captured") > 0:
        pt = report.present_telemetry
        gpu_avg = _pt_opt_float(pt, "gpu_render_avg_ms")
        disp_avg = _pt_opt_float(pt, "display_latency_avg_ms")
        api_avg = _pt_opt_float(pt, "present_api_avg_ms")
        disp_label = str(pt.get("display_latency_label") or "MsUntilDisplayed")
        pt_html = f"""
        <h2>Frame Pacing &amp; Flip Model ({esc(str(pt.get('source') or 'presentmon'))})</h2>
        <table>
          <thead><tr><th>Metric</th><th>Value</th><th>Notes</th></tr></thead>
          <tbody>
            <tr><td>Primary Windows PresentMode</td><td><code>{esc(str(pt.get('primary_present_mode') or 'n/a'))}</code></td><td>Direct Hardware Flip avoids DWM composition queue</td></tr>
            <tr><td>Average / 1% Low / 0.1% Low FPS</td><td>{_pt_float(pt, 'avg_fps'):.1f} / {_pt_float(pt, 'fps_1pct_low'):.1f} / {_pt_float(pt, 'fps_01pct_low'):.1f} FPS</td><td>n={_pt_int(pt, 'frames_captured')} frames ({_pt_int(pt, 'dropped_frames')} dropped)</td></tr>
            <tr><td>Frame Time (p50 / p95 / p99 / max)</td><td>{_pt_float(pt, 'frame_time_p50_ms'):.2f} / {_pt_float(pt, 'frame_time_p95_ms'):.2f} / {_pt_float(pt, 'frame_time_p99_ms'):.2f} / {_pt_float(pt, 'frame_time_max_ms'):.2f} ms</td><td>Hitches: {_pt_int(pt, 'stutters_over_20ms')} &gt;20ms, {_pt_int(pt, 'stutters_over_25ms')} &gt;25ms</td></tr>
            <tr><td>GPU Render / Present API / {esc(disp_label)}</td><td>{f'{gpu_avg:.2f} ms' if gpu_avg is not None else 'n/a'} / {f'{api_avg:.2f} ms' if api_avg is not None else 'n/a'} / {f'{disp_avg:.2f} ms' if disp_avg is not None else 'n/a'}</td><td>Kernel ETW GPU render, Present() stall, and {esc(disp_label)}</td></tr>
          </tbody>
        </table>
        """

    audit_html = ""
    if report.audit is not None:
        badge_map = {"pass": "ok", "info": "info", "warn": "warn", "fail": "fail"}
        rows = "".join(
            f"<tr><td><span class='badge {badge_map.get(f.severity, 'info')}'>{esc(f.severity.upper())}</span></td>"
            f"<td>{esc(f.category)}</td><td>{esc(f.setting)}</td>"
            f"<td><code>{esc(f.actual)}</code></td><td><code>{esc(f.recommended)}</code></td>"
            f"<td>{esc(f.message)}</td></tr>"
            for f in report.audit.findings
        )
        audit_html = f"""
        <h2>Setup Audit ({esc(report.audit.install_kind)} {esc(report.audit.dolphin_version)})</h2>
        <table>
          <thead><tr><th>Status</th><th>Area</th><th>Setting</th><th>Actual</th><th>Recommended</th><th>Details</th></tr></thead>
          <tbody>{rows}</tbody>
        </table>
        """

    phase_sweep_html = ""
    phase_sweep_data: dict[str, Any] | None = None
    if (
        report.capture is not None
        and report.capture.runs
        and 0 <= report.primary_run_index < len(report.capture.runs)
        and report.primary_run_index < len(report.capture.measures_by_run)
    ):
        pri_run = report.capture.runs[report.primary_run_index]
        pri_meas = report.capture.measures_by_run[report.primary_run_index]
        pri_dyn = (
            report.capture.dynamic_data_by_run[report.primary_run_index]
            if report.capture.dynamic_data_by_run
            and 0 <= report.primary_run_index < len(report.capture.dynamic_data_by_run)
            else report.capture.dynamic_data
        )
        phase_sweep_data = compute_phase_sweep(
            pri_run,
            pri_meas,
            milli_per_sof=pri_dyn.milli_per_sof,
        )
    if phase_sweep_data is not None:
        ps_json = json.dumps(phase_sweep_data).replace("</", "<\\/")
        phase_sweep_html = f"""
        <h2>Phase Sweep &amp; Frame Pacing Stability</h2>
        <div class="card">
          <div style="display:flex;flex-wrap:wrap;gap:16px;align-items:center;margin-bottom:10px;font-size:0.86rem;">
            <label>Deadline Phase: <input id="ps-dl" type="range" min="0" max="{phase_sweep_data['period_ms']:.4f}" step="0.1668" value="{phase_sweep_data['deadline_phase_ms']:.4f}" style="vertical-align:middle;"> <code id="ps-dl-val">{phase_sweep_data['deadline_phase_ms']:.2f} ms</code></label>
            <label>Drift Adj: <input id="ps-drift" type="range" min="-1000" max="1000" step="1" value="0" style="vertical-align:middle;"> <code id="ps-drift-val">+0 ppm</code></label>
            <button id="ps-fit" type="button" style="background:#1e293b;color:#f8fafc;border:1px solid #334155;border-radius:6px;padding:4px 10px;cursor:pointer;">Auto-Fit Phase</button>
            <span class="muted">L0.5 Err: <code id="ps-err">{phase_sweep_data['l05_error']:.3f}</code> | Unwrapped 10-90%: <code id="ps-spr">{phase_sweep_data['projected_spread_10_90_ms']:.2f} ms</code> | Base Crystal: <code>{phase_sweep_data['base_drift_ppm']:+.0f} ppm</code></span>
          </div>
          <div class="muted" style="font-size:0.8rem;margin-bottom:6px;">Chart 1: Actual (blue) vs Constant+Phase Model (green) with Residuals (red)</div>
          <canvas id="ps-c1" width="960" height="170" style="width:100%;height:auto;background:#020617;border-radius:6px;border:1px solid #1e293b;display:block;margin-bottom:8px;"></canvas>
          <div class="muted" style="font-size:0.8rem;margin-bottom:6px;">Chart 2: Phase-Corrected Implied Latency (green dashed = Median, red dashed = Median +/- 16.68 ms frame-skip bands)</div>
          <canvas id="ps-c2" width="960" height="170" style="width:100%;height:auto;background:#020617;border-radius:6px;border:1px solid #1e293b;display:block;margin-bottom:8px;"></canvas>
          <div class="muted" style="font-size:0.8rem;margin-bottom:6px;">Chart 3: Phase Offset to Deadline (-16.683 to 0 ms)</div>
          <canvas id="ps-c3" width="960" height="115" style="width:100%;height:auto;background:#020617;border-radius:6px;border:1px solid #1e293b;display:block;"></canvas>
        </div>
        <script>
        (function(){{
          const PS = {ps_json};
          const P = PS.period_ms, N = PS.actual_ms.length, basePpm = PS.base_drift_ppm, xPer = PS.x_period_s;
          const periodUs = Math.round(P * 1000);
          function rev16(x){{ let r=0; for(let b=0;b<16;b++){{ r=(r<<1)|(x&1); x>>=1; }} return r; }}
          function negMod(a, n){{ let r = a % n; r = (r - n) % n; return r; }}
          const negPhases = [];
          for(let i=0;i<N;i++){{ const ph = Math.floor((rev16(i) * periodUs) / 65536) / 1000.0; negPhases.push(negMod(ph, P)); }}
          function l05(arr){{ if(arr.length<2) return 0; const m=arr.reduce((a,b)=>a+b,0)/arr.length; const s=arr.reduce((a,v)=>a+Math.sqrt(Math.abs(v-m)),0)/arr.length; return s*s; }}
          function calc(dl, drift){{
            const proj=[], off=[], exp=[];
            for(let i=0;i<N;i++){{
              const o = negMod(negPhases[i] - dl + ((basePpm + drift)/1000.0)*i*xPer, P);
              off.push(o); proj.push(PS.actual_ms[i] + o + P/2.0);
            }}
            const avg = proj.reduce((a,b)=>a+b,0)/N;
            for(let i=0;i<N;i++) exp.push(avg - off[i] - P/2.0);
            return {{proj, off, exp}};
          }}
          function drawBox(ctx, W, H, xMax, yMin, yMax, yFmt){{
            ctx.clearRect(0,0,W,H);
            const pL=54, pR=16, pT=12, pB=24, pw=W-pL-pR, ph=H-pT-pB;
            ctx.strokeStyle='#1e293b'; ctx.lineWidth=1; ctx.fillStyle='#94a3b8'; ctx.font='11px monospace';
            for(let g=0;g<=4;g++){{
              const y=pT + ph*g/4, val=yMax - (yMax-yMin)*g/4;
              ctx.beginPath(); ctx.moveTo(pL,y); ctx.lineTo(W-pR,y); ctx.stroke();
              ctx.textAlign='right'; ctx.fillText(yFmt(val), pL-6, y+4);
            }}
            for(let g=0;g<=5;g++){{
              const x=pL + pw*g/5, t=xMax*g/5;
              ctx.textAlign='center'; ctx.fillText(t.toFixed(1)+'s', x, H-6);
            }}
            return {{sx: t => pL + (t/Math.max(xMax,1e-6))*pw, sy: v => pT + ph - ((v-yMin)/Math.max(yMax-yMin,1e-6))*ph, pL, pR, pT, pw, ph}};
          }}
          function render(){{
            const dl = parseFloat(document.getElementById('ps-dl').value);
            const drift = parseFloat(document.getElementById('ps-drift').value);
            document.getElementById('ps-dl-val').textContent = dl.toFixed(2)+' ms';
            document.getElementById('ps-drift-val').textContent = (drift>=0?'+':'')+drift+' ppm';
            const res = calc(dl, drift);
            const err = l05(res.proj);
            const ps = [...res.proj].sort((a,b)=>a-b);
            const med = ps[Math.floor(ps.length*0.5)];
            const q10 = ps[Math.floor(ps.length*0.1)], q90 = ps[Math.min(ps.length-1, Math.floor(ps.length*0.9))];
            document.getElementById('ps-err').textContent = err.toFixed(3);
            document.getElementById('ps-spr').textContent = Math.max(0, q90-q10).toFixed(2)+' ms';
            const xMax = PS.times_s[N-1] || 1;
            const c1 = document.getElementById('ps-c1').getContext('2d');
            const y1Min = Math.min(...PS.actual_ms, ...res.exp) - 2, y1Max = Math.max(...PS.actual_ms, ...res.exp) + 2;
            const g1 = drawBox(c1, 960, 170, xMax, y1Min, y1Max, v => v.toFixed(1));
            c1.strokeStyle='rgba(248,113,113,0.45)'; c1.lineWidth=1;
            for(let i=0;i<N;i++){{ const x=g1.sx(PS.times_s[i]); c1.beginPath(); c1.moveTo(x, g1.sy(PS.actual_ms[i])); c1.lineTo(x, g1.sy(res.exp[i])); c1.stroke(); }}
            c1.fillStyle='#38bdf8'; for(let i=0;i<N;i++){{ c1.beginPath(); c1.arc(g1.sx(PS.times_s[i]), g1.sy(PS.actual_ms[i]), 2.6, 0, Math.PI*2); c1.fill(); }}
            c1.fillStyle='#4ade80'; for(let i=0;i<N;i++){{ c1.beginPath(); c1.arc(g1.sx(PS.times_s[i]), g1.sy(res.exp[i]), 2.1, 0, Math.PI*2); c1.fill(); }}
            const c2 = document.getElementById('ps-c2').getContext('2d');
            const y2Min = Math.min(med - P - 2, ...res.proj) - 1, y2Max = Math.max(med + P + 2, ...res.proj) + 1;
            const g2 = drawBox(c2, 960, 170, xMax, y2Min, y2Max, v => v.toFixed(1));
            function hline(y, col){{ c2.save(); c2.setLineDash([6,4]); c2.strokeStyle=col; c2.lineWidth=1.4; c2.beginPath(); c2.moveTo(g2.pL, g2.sy(y)); c2.lineTo(960-g2.pR, g2.sy(y)); c2.stroke(); c2.restore(); }}
            hline(med, '#4ade80'); hline(med+P, 'rgba(248,113,113,0.75)'); hline(med-P, 'rgba(248,113,113,0.75)');
            c2.fillStyle='#a78bfa'; for(let i=0;i<N;i++){{ c2.beginPath(); c2.arc(g2.sx(PS.times_s[i]), g2.sy(res.proj[i]), 2.6, 0, Math.PI*2); c2.fill(); }}
            const c3 = document.getElementById('ps-c3').getContext('2d');
            const g3 = drawBox(c3, 960, 115, xMax, -P, 0, v => v.toFixed(1));
            c3.fillStyle='#fbbf24'; for(let i=0;i<N;i++){{ c3.beginPath(); c3.arc(g3.sx(PS.times_s[i]), g3.sy(res.off[i]), 2.2, 0, Math.PI*2); c3.fill(); }}
          }}
          document.getElementById('ps-dl').addEventListener('input', render);
          document.getElementById('ps-drift').addEventListener('input', render);
          document.getElementById('ps-fit').addEventListener('click', function(){{
            const drift = parseFloat(document.getElementById('ps-drift').value);
            let bestErr=1e18, bestDl=0;
            for(let k=0;k<=100;k++){{ const cand=P*k/100; const e=l05(calc(cand,drift).proj); if(e<bestErr){{ bestErr=e; bestDl=cand; }} }}
            document.getElementById('ps-dl').value = bestDl.toFixed(4);
            render();
          }});
          render();
        }})();
        </script>
        """

    logs_html = ""
    if report.capture is not None and (report.capture.core0_logs or report.capture.core1_logs):
        c0_txt = "\n".join(e.format_line() for e in report.capture.core0_logs) or "(none)"
        c1_txt = "\n".join(e.format_line() for e in report.capture.core1_logs) or "(none)"
        logs_html = f"""
        <details style="margin-top:22px;">
          <summary style="cursor:pointer;color:#cbd5e1;font-weight:600;padding:8px 0;">Adapter Firmware Debug Logs (Core 0: {len(report.capture.core0_logs)} | Core 1: {len(report.capture.core1_logs)})</summary>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:8px;">
            <div class="card"><div class="label" style="margin-bottom:6px;">Core 0 (USB / Setup)</div><pre style="margin:0;font-size:0.78rem;max-height:260px;overflow:auto;color:#cbd5e1;">{esc(c0_txt)}</pre></div>
            <div class="card"><div class="label" style="margin-bottom:6px;">Core 1 (Photodiode / ADC)</div><pre style="margin:0;font-size:0.78rem;max-height:260px;overflow:auto;color:#cbd5e1;">{esc(c1_txt)}</pre></div>
          </div>
        </details>
        """

    notes_html = ""
    if report.notes:
        items = "".join(f"<li>{esc(n)}</li>" for n in report.notes)
        notes_html = f"<h2>Notes</h2><ul>{items}</ul>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Project+ Lossless Adapter Lag Test Report</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #020617; color: #e2e8f0; margin: 0; padding: 28px; line-height: 1.5; }}
    .wrap {{ max-width: 1120px; margin: 0 auto; }}
    h1 {{ margin: 0 0 6px; font-size: 1.7rem; color: #f8fafc; }}
    h2 {{ margin: 28px 0 10px; font-size: 1.15rem; color: #cbd5e1; border-bottom: 1px solid #1e293b; padding-bottom: 6px; }}
    .muted {{ color: #94a3b8; font-size: 0.92rem; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; margin: 20px 0; }}
    .card {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 10px; padding: 16px; }}
    .label {{ color: #94a3b8; font-size: 0.82rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    .big {{ font-size: 1.85rem; font-weight: 700; color: #38bdf8; margin: 4px 0; }}
    .sub {{ color: #94a3b8; font-size: 0.85rem; }}
    table {{ width: 100%; border-collapse: collapse; margin: 10px 0 18px; font-size: 0.9rem; background: #0f172a; border-radius: 8px; overflow: hidden; }}
    th, td {{ text-align: left; padding: 9px 12px; border-bottom: 1px solid #1e293b; vertical-align: top; }}
    th {{ background: #1e293b; color: #cbd5e1; font-weight: 600; }}
    code {{ background: #1e293b; padding: 2px 5px; border-radius: 4px; font-size: 0.85em; }}
    .badge {{ display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 0.75rem; font-weight: 700; }}
    .ok {{ background: #064e3b; color: #6ee7b7; }}
    .info {{ background: #1e3a8a; color: #93c5fd; }}
    .warn {{ background: #78350f; color: #fcd34d; }}
    .fail {{ background: #7f1d1d; color: #fca5a5; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Project+ Lossless Adapter Lag Test Report</h1>
    <div class="muted">Target: {esc(report.target_emulator)} | Tool v{esc(report.tool_version)}</div>
    {meta_pills_html}
    {grade_html}
    {summary_cards}
    {diag_html}
    {quantile_rows}
    {breakdown_html}
    {proj_html}
    {pt_html}
    {waveform_html}
    {phase_sweep_html}
    {audit_html}
    {logs_html}
    {notes_html}
  </div>
</body>
</html>
"""
