#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.signal import find_peaks, welch

CURRENT_DIR = Path(__file__).resolve().parent
if str(CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(CURRENT_DIR))
PROJECT_ROOT = CURRENT_DIR.parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from .hybrid_pipeline_common import (
        DEFAULT_OUTPUT_DIR,
        create_event_window_image,
        estimate_sample_rate_hz,
        load_cnn_model_bundle,
        load_sleep_recording_frame,
        predict_event_image,
        preprocess_signals,
    )
except ImportError:
    from hybrid_pipeline_common import (
        DEFAULT_OUTPUT_DIR,
        create_event_window_image,
        estimate_sample_rate_hz,
        load_cnn_model_bundle,
        load_sleep_recording_frame,
        predict_event_image,
        preprocess_signals,
    )

from src.utils.sample_rate import DEFAULT_SAMPLE_RATE_HZ

try:
    from src.components.airflow_display_processing import enhance_airflow_for_graph_and_detection
except ImportError:
    enhance_airflow_for_graph_and_detection = None
try:
    from src.components.airflow_display_processing import enhance_airflow_shared
except ImportError:
    enhance_airflow_shared = None


def _enhance_airflow(values: np.ndarray, rate_hz: float) -> np.ndarray | None:
    """Airflow exactly as the chart draws it: ONE function + ONE parameter set."""
    if enhance_airflow_shared is not None:
        return enhance_airflow_shared(values, rate_hz)
    if enhance_airflow_for_graph_and_detection is None:
        return None
    print("WARNING: airflow_display_processing.py has no enhance_airflow_shared; using the built-in copy of the settings")
    return enhance_airflow_for_graph_and_detection(
        values, amplitude=1.10, max_limit=None, spike_threshold=15.0,
        kernel_size=int(round(0.88 * max(float(rate_hz), 1.0))) | 1,
        low_protect_margin=2.0, keep_integer=False,
        savgol_window=int(round(0.88 * max(float(rate_hz), 1.0))) | 1,
        savgol_order=3,
    )


SKIP_MINUTES = 2.0
BASELINE_HOURLY_WINDOW_SEC = 3600.0
MIN_EVENT_SEC = 10.0
# AASM has no upper limit on event length; this is only an artifact guard
# (long flat airflow is more often a displaced sensor than a real apnea).
MAX_EVENT_SEC = 240.0
MIN_STABLE_OCCURRENCE = 30
MIN_STABLE_OCCURRENCE_PERCENT = 5.0
MIN_STABLE_OCCURRENCE_FLOOR = 10
BASELINE_TARGET_OCCURRENCE = 500
BASELINE_OCCURRENCE_TOLERANCE = 50
CANDIDATE_WINDOW_SEC = 1.0
CORE_MIN_SEC = 3.0
# AASM: event continues as long as airflow stays below the hypopnea floor (30%).
EVENT_BOUNDARY_DROP_PERCENT = 30.0
MERGE_GAP_SEC = 2.0
PULSE_FLATLINE_STD_BPM = 1.5
PULSE_HOLD_INTERVAL_SEC = 16.0
PULSE_FLATLINE_MIN_HELD_VALUES = 3


def _pulse_looks_artifactual(
    pulse_segment: np.ndarray, fs: float = DEFAULT_SAMPLE_RATE_HZ
) -> bool:
    """Detect flat pulse updates without mistaking normal sample-and-hold data."""
    values = np.asarray(pulse_segment, dtype=float).reshape(-1)
    values = values[np.isfinite(values) & (values > 0)]
    if values.size < 10:
        return False
    held = values[np.r_[True, np.diff(values) != 0]]
    if held.size >= PULSE_FLATLINE_MIN_HELD_VALUES:
        return float(np.std(held)) < PULSE_FLATLINE_STD_BPM
    expected_updates = (values.size / max(fs, 1e-9)) / PULSE_HOLD_INTERVAL_SEC
    return held.size == 1 and expected_updates >= PULSE_FLATLINE_MIN_HELD_VALUES

# ---------------------------------------------------------------------------
# AASM scoring rules
# ---------------------------------------------------------------------------
# Hypopnea: airflow reduced >=30%, AND SpO2 desaturation >=3% (AASM
# "recommended" rule). The alternative AASM rule allows arousal instead of
# desaturation, but this device has no EEG/arousal signal, so only the
# desaturation path is usable here.
AASM_HYPOPNEA_DROP_PERCENT = 30.0
AASM_HYPOPNEA_SPO2_DESAT_MIN = 3.0
# Apnea (Obstructive/Central/Mixed): airflow reduced >=90% (AASM) for >=10 s.
AASM_APNEA_DROP_PERCENT = 90.0
# Obstructive vs Central is decided by breathing effort (Thorax/Abdomen), not
# by how deep the airflow drop is. ResMed-style two-threshold band: below
# OBSTRUCTIVE_APNEA_EFFORT_THRESHOLD, effort is "absent"; at/above
# CENTRAL_APNEA_EFFORT_THRESHOLD, effort is clearly "present"; the band
# between the two is "borderline". A CSA verdict is only finalized if the
# whole event's effort amplitude also clears the stricter
# CENTRAL_APNEA_AMPLITUDE_CONFIRM_RATIO floor (ResMed's "Amplitude threshold
# for central apnea"). NOTE: only used for the effort-agreement display; event
# typing (OSA/CSA/MSA) is done in classify_apnea_effort_type.
OBSTRUCTIVE_APNEA_EFFORT_THRESHOLD = 0.20
CENTRAL_APNEA_EFFORT_THRESHOLD = 0.60
CENTRAL_APNEA_AMPLITUDE_CONFIRM_RATIO = 0.08
# --- Effort-belt reliability -------------------------------------------------
# Effort (thorax/abdomen) is only trusted for OSA / MSA / CSA when the belt's
# breathing signal clearly stands above its own noise. The noise floor is measured
# on the recording itself: a flat belt still reads a few counts of range in a 3 s
# window, so an amplitude at that level says nothing about effort.
EFFORT_NOISE_MARGIN = 1.25
# Adults: central apnea = apnea (>= MIN_EVENT_SEC) + absent effort. The pediatric 20 s / 3 pt extra rule is not used.
# If airflow meets the apnea rule but effort cannot type the event, score it
# as OSA by the application's configured fallback and flag the assumption.
_EFFORT_NOISE_COUNTS = 0.0
# MSA (effort absent early, back late) is only called when it can be seen
# reliably; otherwise the apnea stays OSA. Each third of the event must hold
# a couple of breaths, and the belt must stand clearly above its own noise.
MSA_MIN_EVENT_SEC = 20.0
MSA_MIN_BELT_SNR = 5.0
_SCORED_LABELS = {"OSA", "CSA", "MSA", "APNEA", "HYPOPNEA"}
DESAT_DROP_PERCENT = 3.0
DESAT_LINK_WINDOW_SEC = 45.0
HSA_DESAT_START_TOLERANCE_SEC = 1.0
# SpO2 sensor dropout handling. A short no-signal interval makes a linked
# desaturation unknown rather than proving that no desaturation occurred.
SPO2_DROPOUT_MIN_SEC = 3.0
DESAT_BASELINE_LOOKBACK_SEC = 60.0   # how far back the pre-desat baseline is taken
# The fall must also be a fall against the RECENT level, not just against the
# best value in the last minute. On a slow drift (99 -> 98 -> 97 -> 96 over a
# minute) the 60 s p90 keeps quoting a value half a minute old and manufactures
# a 3% "desaturation" where nothing ever fell. This is checked only at ONSET;
# once a desaturation has started it runs on the normal baseline, so a long
# event is not truncated when SpO2 sits at its new low level.
DESAT_RECENT_BASELINE_SEC = 20.0
# Pichhle DESAT_BASELINE_LOOKBACK_SEC ka kaunsa level "dip se pehle ka SpO2" maana jaye.
# 0.50 = median (strict). 0.90 = jahan SpO2 aam taur par rehta hai. AASM exact baseline tay nahi karta -> policy choice.
DESAT_BASELINE_QUANTILE = 0.90
# Onset rule ke liye pichhle 20 s ka level. 0.50 = moderate (ODI ~5.7/h). 0.90 = zyada sensitive (ODI ~11.3/h).
DESAT_RECENT_QUANTILE = 0.50
# True  = onset guard ON : fall recent 20 s level se bhi >= drop hona chahiye (drift / +-2 jitter filter).
# False = onset guard OFF: sirf AASM-style "pre-event baseline" (60 s p90) rule.
DESAT_ONSET_GUARD = False
# Desaturation box starts this many seconds before the fall begins, so the top value is inside the box.
DESAT_TOP_LEADIN_SEC = 2.5
# A probe dropout shorter than this does not cut a fall in two.
DESAT_DROPOUT_BRIDGE_SEC = 10.0
# Fall ke top ki minimum tikne ki awadhi (sec).
#   0.0 = data me jo bhi reading hai (1 sec ka 99 bhi) top maani jaati hai: box 99 -> 95.
#   1.5 = 1 sec ka akela blip (98 ke beech ek 99) top nahi; fall agle asli level se shuru hota hai.
DESAT_TOP_MIN_SEC = 0.0
# SpO2 1 Hz par aati hai, par detector 12.5 Hz grid par chalta hai, isliye 3 readings = 36 se 39 samples
# (2.88 - 3.12 s) naapi jaati hain. Itni si tolerance na ho to 3 sec ki girawat kabhi pass, kabhi fail hoti hai.
DESAT_MIN_SEC_TOLERANCE = 0.25
# True : desat tab bhi mark hota hai jab baseline se >= 3 neeche wala hissa chhota (2 readings) ho, par poori girawat
#        (top ke aakhri sample se nadir ke end tak) kam se kam min duration ki ho (98>97>96>95 jaisi seedhi girawat).
# False: sirf purana rule - baseline se >= 3 neeche wala hissa hi min duration tike.
DESAT_COUNT_WHOLE_FALL = True
# Desat ki minimum awadhi (sec). 0.0 = >=3 point ki girawat 1 sec (1 reading) ke liye bhi mark hogi.
# 3.0 = purana rule (kam se kam 3 readings).
DESAT_MIN_SEC = 0.0

# ---------------------------------------------------------------------------
# Adjustable analysis parameters (Settings -> Analysis parameters bridge)
# ---------------------------------------------------------------------------
_ADJUSTABLE_DEFAULTS = {
    "AASM_HYPOPNEA_DROP_PERCENT": AASM_HYPOPNEA_DROP_PERCENT,
    "AASM_APNEA_DROP_PERCENT": AASM_APNEA_DROP_PERCENT,
    "AASM_HYPOPNEA_SPO2_DESAT_MIN": AASM_HYPOPNEA_SPO2_DESAT_MIN,
    "OBSTRUCTIVE_APNEA_EFFORT_THRESHOLD": OBSTRUCTIVE_APNEA_EFFORT_THRESHOLD,
    "CENTRAL_APNEA_EFFORT_THRESHOLD": CENTRAL_APNEA_EFFORT_THRESHOLD,
    "CENTRAL_APNEA_AMPLITUDE_CONFIRM_RATIO": CENTRAL_APNEA_AMPLITUDE_CONFIRM_RATIO,
    "MIN_EVENT_SEC": MIN_EVENT_SEC,
    "MAX_EVENT_SEC": MAX_EVENT_SEC,
}


# Registered here, not in the _ADJUSTABLE_DEFAULTS literal above: that dict is
# built long before this constant exists, so naming it there would be a
# NameError at import.
_ADJUSTABLE_DEFAULTS["DESAT_DROP_PERCENT"] = DESAT_DROP_PERCENT

def get_analysis_parameters() -> dict[str, Any]:
    """Return the currently active adjustable detection parameters."""
    return {key: globals()[key] for key in _ADJUSTABLE_DEFAULTS}


def get_default_analysis_parameters() -> dict[str, Any]:
    """Return the built-in default parameters without changing live settings."""
    return dict(_ADJUSTABLE_DEFAULTS)


def apply_analysis_parameters(values: dict[str, Any]) -> None:
    """Apply user-selected detection parameters at runtime."""
    for key, value in values.items():
        if key in _ADJUSTABLE_DEFAULTS:
            globals()[key] = value



@dataclass
class DetectedApneaEvent:
    event_id: int
    start_sec: float
    end_sec: float
    duration_sec: float
    baseline_airflow: float
    event_min_airflow: float
    event_mean_airflow: float
    event_peak_airflow: float
    event_airflow_amplitude: float
    airflow_amplitude_ratio: float
    airflow_drop_percent: float
    spo2_drop: float
    snoring_mean: float
    movement_mean: float
    variability_score: float
    rule_label: str
    spo2_confirmed: bool = True
    desat_nadir_sec: float | None = None
    desat_nadir_spo2: float | None = None
    desat_baseline_spo2: float | None = None
    ai_label: str | None = None
    ai_confidence: float | None = None
    final_label: str | None = None
    image_path: str | None = None
    evidence: list[str] | None = None
    confidence: float | None = None
    confidence_parts: dict[str, float] | None = None
    flags: list[str] | None = None
    review_reason: str | None = None
    apnea_type_assumed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def stable_max(values: pd.Series | np.ndarray, min_occurrence: int = MIN_STABLE_OCCURRENCE) -> tuple[float, int]:
    series = pd.Series(values).dropna()
    series = pd.to_numeric(series, errors="coerce").dropna()
    rounded = series.round(2)
    counts = rounded.value_counts()
    candidates = [
        (float(value), int(count))
        for value, count in counts.items()
        if int(count) >= int(min_occurrence)
    ]
    if candidates:
        candidates.sort(key=lambda item: (item[1], item[0]), reverse=True)
        return candidates[0]
    fallback_value = float(counts.idxmax())
    fallback_count = int(counts.max())
    return fallback_value, fallback_count


def stable_peak_max(
    values: pd.Series | np.ndarray,
    min_occurrence: int = MIN_STABLE_OCCURRENCE,
) -> tuple[float, int, np.ndarray]:
    series = pd.Series(values).dropna()
    series = pd.to_numeric(series, errors="coerce").dropna()
    if series.empty:
        return 0.0, 0, np.array([], dtype=int)

    signal = series.to_numpy(dtype=float)
    peak_indices, _ = find_peaks(signal)
    if len(peak_indices) == 0:
        value, count = stable_max(signal, min_occurrence=min_occurrence)
        fallback_indices = np.where(np.round(signal, 2) == round(value, 2))[0]
        return value, count, fallback_indices

    peak_values = pd.Series(signal[peak_indices]).round(2)
    counts = peak_values.value_counts()
    candidates = [
        (float(value), int(count))
        for value, count in counts.items()
        if int(count) >= int(min_occurrence)
    ]
    if candidates:
        candidates.sort(key=lambda item: (item[1], item[0]), reverse=True)
        selected_value, selected_count = candidates[0]
    else:
        selected_value = float(counts.idxmax())
        selected_count = int(counts.max())

    selected_indices = peak_indices[np.round(signal[peak_indices], 2) == round(selected_value, 2)]
    return selected_value, selected_count, selected_indices


def _percent_based_min_occurrence(
    window_signal: np.ndarray,
    percent: float = MIN_STABLE_OCCURRENCE_PERCENT,
    floor: int = MIN_STABLE_OCCURRENCE_FLOOR,
) -> int:
    """Scale the minimum-occurrence requirement to the local window."""
    series = pd.Series(window_signal).dropna()
    series = pd.to_numeric(series, errors="coerce").dropna()
    if series.empty:
        return int(floor)

    peak_indices, _ = find_peaks(series.to_numpy(dtype=float))
    total_peaks = len(peak_indices)
    if total_peaks <= 0:
        return int(floor)
    return max(int(floor), int(total_peaks * percent / 100.0))


def compute_hourly_peak_baselines(
    time_sec: np.ndarray,
    airflow: np.ndarray,
    skip_sec: float,
) -> list[dict[str, float | int | None]]:
    hourly_results: list[dict[str, float | int | None]] = []
    analysis_end_sec = float(time_sec[-1]) if len(time_sec) else skip_sec
    window_start = float(skip_sec)
    window_index = 1
    full_window_end_limit = analysis_end_sec - BASELINE_HOURLY_WINDOW_SEC

    while window_start <= full_window_end_limit + 1e-9:
        window_end = window_start + BASELINE_HOURLY_WINDOW_SEC
        window_mask = (time_sec >= window_start) & (time_sec < window_end)
        window_airflow = airflow[window_mask]
        window_time = time_sec[window_mask]
        if len(window_airflow) == 0:
            window_start += BASELINE_HOURLY_WINDOW_SEC
            window_index += 1
            continue

        window_min_occurrence = _percent_based_min_occurrence(window_airflow)
        peak_value, peak_occurrence, peak_indices = stable_peak_max(
            window_airflow,
            min_occurrence=window_min_occurrence,
        )
        peak_times = window_time[peak_indices] if len(peak_indices) > 0 else np.array([], dtype=float)
        hourly_results.append(
            {
                "window_index": int(window_index),
                "window_label": f"Hour {window_index}",
                "window_type": "hour",
                "start_sec": float(window_start),
                "end_sec": float(window_end),
                "duration_sec": float(window_end - window_start),
                "peak_value": float(peak_value),
                "peak_occurrence": int(peak_occurrence),
                "peak_first_time_sec": float(peak_times[0]) if len(peak_times) > 0 else None,
                "peak_last_time_sec": float(peak_times[-1]) if len(peak_times) > 0 else None,
            }
        )

        window_index += 1
        window_start += BASELINE_HOURLY_WINDOW_SEC

    remainder_start = float(skip_sec) + (window_index - 1) * BASELINE_HOURLY_WINDOW_SEC
    remainder_duration_sec = float(analysis_end_sec - remainder_start)
    if remainder_duration_sec > 0:
        remainder_end = analysis_end_sec + 1e-9
        remainder_mask = (time_sec >= remainder_start) & (time_sec <= analysis_end_sec)
        remainder_airflow = airflow[remainder_mask]
        remainder_time = time_sec[remainder_mask]
        if len(remainder_airflow) > 0:
            remainder_min_occurrence = _percent_based_min_occurrence(remainder_airflow)
            peak_value, peak_occurrence, peak_indices = stable_peak_max(
                remainder_airflow,
                min_occurrence=remainder_min_occurrence,
            )
            peak_times = remainder_time[peak_indices] if len(peak_indices) > 0 else np.array([], dtype=float)
            hourly_results.append(
                {
                    "window_index": int(window_index),
                    "window_label": "Remainder Window",
                    "window_type": "remainder",
                    "start_sec": float(remainder_start),
                    "end_sec": float(remainder_end),
                    "duration_sec": float(remainder_duration_sec),
                    "peak_value": float(peak_value),
                    "peak_occurrence": int(peak_occurrence),
                    "peak_first_time_sec": float(peak_times[0]) if len(peak_times) > 0 else None,
                    "peak_last_time_sec": float(peak_times[-1]) if len(peak_times) > 0 else None,
                }
            )

    return hourly_results


def stable_min_from_occurrence_band(
    values: pd.Series | np.ndarray,
    target_occurrence: int = BASELINE_TARGET_OCCURRENCE,
    tolerance: int = BASELINE_OCCURRENCE_TOLERANCE,
) -> tuple[float, int]:
    series = pd.Series(values).dropna()
    series = pd.to_numeric(series, errors="coerce").dropna()

    rounded = series.round(2)
    counts = rounded.value_counts().sort_index(ascending=True)

    lower = target_occurrence - tolerance
    upper = target_occurrence + tolerance

    candidates: list[tuple[float, int]] = []
    for value, count in counts.items():
        if lower <= int(count) <= upper:
            candidates.append((float(value), int(count)))

    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[0]

    closest: list[tuple[float, int]] = []
    min_diff: int | None = None
    for value, count in counts.items():
        diff = abs(int(count) - target_occurrence)
        if min_diff is None or diff < min_diff:
            min_diff = diff
            closest = [(float(value), int(count))]
        elif diff == min_diff:
            closest.append((float(value), int(count)))

    closest.sort(key=lambda item: item[0])
    return closest[0]



# ---------------------------------------------------------------------------
# AASM amplitude engine (peak-to-trough, drift/DC-offset immune)
# ---------------------------------------------------------------------------
BREATH_WINDOW_SEC = 5.0            # one breath cycle fits in this window
ROLLING_BASELINE_WINDOW_SEC = 120.0  # AASM pre-event baseline window
ROLLING_BASELINE_STEP_SEC = 1.0    # baseline recomputed on a 1 s grid
BASELINE_CV_THRESHOLD = 0.25       # stable vs unstable window
BASELINE_EXCLUDE_FIRST_SEC = 45.0
# Big body movements / arousal gasps are NOT "stable breathing". Their huge
# airflow swings must never become the baseline that the next 2 minutes are
# compared against (they inflate it and turn normal shallow breathing into
# fake "apneas"). Seconds around a movement burst are excluded as baseline
# SOURCES only; the events themselves are still scored there.
BASELINE_MOVEMENT_EXCLUDE_THRESHOLD = 4.0  # body_movement units (% of 1 g)
BASELINE_MOVEMENT_EXCLUDE_PAD_SEC = 6.0    # also drop this long before/after
# The 5 s breath window is right for measuring breathing amplitude, but it
# SMEARS the edges of a flat stretch (~2.5 s lost per side), so a genuine 11 s
# apnea measures as 7 s and fails the 10 s rule. Apnea-core DURATION is
# therefore re-measured with a short window.
APNEA_CORE_WINDOW_SEC = 1.0
# Effort belts: a real breath is a peak with prominence >= this fraction of the
# baseline breath amplitude. Quantisation noise never clears it, so counting
# breaths tells "effort absent" apart from "small but present effort".
EFFORT_BREATH_PROMINENCE_RATIO = 0.15
EFFORT_MIN_BREATH_RATE_PER_MIN = 6.0
# Breathing is RHYTHMIC. One lone blip is not a breath -- on a low-resolution
# belt a single quantisation step can clear the prominence test and, divided by
# a short half-event, fake a "10 breaths/min" rate. Require at least two peaks
# so there is at least one real breath-to-breath interval.
EFFORT_MIN_BREATH_PEAKS = 2
# Effort amplitude is measured inside one breath-length window so that slow
# belt drift does not masquerade as breathing.
EFFORT_BREATH_WINDOW_SEC = 3.0

# ---------------------------------------------------------------------------
# Sensor-off / dislodged-cannula detection
# ---------------------------------------------------------------------------
# A dislodged/blocked nasal cannula kills airflow while the chest belt keeps
# moving. A real central apnea silences both, so effort distinguishes them.
# --- Airflow "sensor not connected" gate -----------------------------------
# Every other sensor-off / baseline rule compares airflow with the airflow of the same night, so a
# channel that is noise from the first second looks "normal".  This is the ABSOLUTE check: if the
# typical breath-to-breath swing of the RAW airflow (12-bit ADC counts) is below this, there is no
# breathing signal at all and no airflow event may be scored.
# NOTE: 10 counts is a starting value.  Noise on an unplugged channel measured 2.2-3.5 counts;
# calibrate against a normal recording (real breathing swings tens to hundreds of counts).
AIRFLOW_MIN_VALID_AMPLITUDE_COUNTS = 10.0

# Same idea for the effort belt.  Measured: unplugged thorax swings ~1 count (ADC noise around
# mid-scale 2048); a working belt swings 10-40 counts.  4 counts sits safely between the two.
THORAX_MIN_VALID_SWING_COUNTS = 4.0


def _robust_swing_counts(values, fs, block_sec: float = 5.0, night_percentile: float = 90.0):
    """Per 5 s block: (95th - 5th percentile).  Returns the `night_percentile` of those blocks over the night
    (90 = "the best-connected stretch").  Immune to single spikes; None if too short."""
    x = np.asarray(values, dtype=float).reshape(-1)
    n = max(1, int(round(float(fs) * block_sec)))
    k = x.size // n
    if k < 1:
        return None
    blocks = x[: k * n].reshape(k, n)
    blocks = blocks[np.isfinite(blocks).all(axis=1)]
    if blocks.shape[0] == 0:
        return None
    return float(np.percentile(np.percentile(blocks, 95, axis=1) - np.percentile(blocks, 5, axis=1), night_percentile))

SENSOR_OFF_MIN_SEC = 60.0
SENSOR_OFF_AIRFLOW_RATIO = 0.12
SENSOR_OFF_ERRATIC_RATIO = 1.75
SENSOR_OFF_THORAX_MIN_RATIO = 0.20
SENSOR_OFF_MIN_DEAD_CORE_SEC = 30.0
SENSOR_OFF_REFERENCE_PERCENTILE = 90.0
SENSOR_OFF_EVENT_OVERLAP_RATIO = 0.5
LONG_EVENT_SENSOR_SUSPECT_SEC = 90.0
LONG_EVENT_SPO2_LAG_CHECK_SEC = 45.0
SPO2_CIRCULATION_DELAY_SEC = 20.0
LONG_EVENT_SPO2_MIN_FALL = 2.0
LONG_EVENT_SPO2_END_MARGIN_SEC = 5.0
# --- Cannula-out by loss of breath periodicity ------------------------------
PERIODICITY_WINDOW_SEC = 60.0
PERIODICITY_STEP_SEC = 10.0
PERIODICITY_BREATH_BAND_HZ = (0.12, 0.50)
PERIODICITY_AIRFLOW_MAX_FRAC = 0.15
PERIODICITY_THORAX_MIN_FRAC = 0.30
PERIODICITY_MIN_SEC = 180.0
SENSOR_OFF_REASON_NO_PERIODICITY = "airflow_no_breath_periodicity_effort_present"
# --- Absolute amplitude sanity gate -----------------------------------------
# Relative drops can be inflated by a sigh or arousal burst in the baseline.
NIGHT_REFERENCE_WINDOW_SEC = 1800.0
NIGHT_REFERENCE_MIN_SEC = 300.0
NIGHT_REFERENCE_FLAT_RATIO = 0.15
APNEA_MAX_NIGHT_REF_RATIO = 0.25
# Promotion gate: a hypopnea at the sensor noise floor with a weak local
# baseline is treated as an apnea candidate because the weak reference makes
# the measured drop look smaller than it is.
DEGRADED_BASELINE_NIGHT_RATIO = 0.50
# Recording-edge and displacement gates.
RECORDING_EDGE_SEC = 10.0
POST_MOVEMENT_LOOKBACK_SEC = 15.0
POST_MOVEMENT_BELT_RATIO = 3.0
POST_MOVEMENT_POSITION_SEC = 30.0
DISPLACEMENT_SEGMENT_MIN_SEC = 180.0
DISPLACEMENT_GAP_SEC = 60.0
NIGHT_REFERENCE_MIN_COVERAGE = 0.30

# Secondary evidence and review-tier settings. These support review and
# ranking; they do not replace the AASM event gates.
PULSE_RISE_PRE_SEC = 30.0
PULSE_RISE_POST_SEC = 30.0
PULSE_RISE_AROUSAL_BPM = 15.0
PULSE_VALID_MIN_BPM = 40.0
PULSE_VALID_MAX_BPM = 180.0
SNORE_PRE_SEC = 30.0
SNORE_POST_SEC = 10.0
SNORE_BURST_RATIO = 1.30
SNORE_SPREAD_WINDOW_SEC = 1.0
SNORE_INFORMATIVE_MAX_ACTIVE_FRACTION = 0.80
EFFORT_TREND_CRESCENDO_RATIO = 1.30
EFFORT_TREND_DECRESCENDO_RATIO = 0.70
MOVEMENT_PAD_SEC = 5.0
POSITION_FLICKER_MIN_CHANGES = 3
MOVEMENT_MIN_OVERLAP_RATIO = 0.30
REVIEW_HYPOPNEA_MIN_DROP_PERCENT = 50.0
NEAR_MISS_DESAT_MIN = 1.0
NEAR_MISS_DESAT_MIN_MODERATE_DROP = 2.0
SENSOR_OFF_ADJACENT_SEC = 60.0


def _pulse_response(pulse, time_sec, start_index, end_index):
    result = {"usable": False, "pre_median": None, "post_max": None, "rise_bpm": None}
    if pulse is None or len(pulse) != len(time_sec):
        return result
    start_sec, end_sec = float(time_sec[start_index]), float(time_sec[end_index])
    # time_sec is sorted. Slice the two small local windows instead of
    # allocating full-night boolean masks for every candidate event.
    pre_left = int(np.searchsorted(time_sec, start_sec - PULSE_RISE_PRE_SEC, side="left"))
    pre_right = int(np.searchsorted(time_sec, start_sec, side="left"))
    post_left = int(np.searchsorted(time_sec, end_sec, side="right"))
    post_right = int(np.searchsorted(time_sec, end_sec + PULSE_RISE_POST_SEC, side="right"))
    pre_all = pulse[pre_left:pre_right]
    post_all = pulse[post_left:post_right]
    pre_valid = np.isfinite(pre_all) & (pre_all >= PULSE_VALID_MIN_BPM) & (pre_all <= PULSE_VALID_MAX_BPM)
    post_valid = np.isfinite(post_all) & (post_all >= PULSE_VALID_MIN_BPM) & (post_all <= PULSE_VALID_MAX_BPM)
    pre, post = pre_all[pre_valid], post_all[post_valid]
    if pre.size < 0.5 * max(1, pre_all.size) or post.size < 0.5 * max(1, post_all.size):
        return result
    pre_median, post_max = float(np.median(pre)), float(np.max(post))
    return {"usable": True, "pre_median": pre_median, "post_max": post_max, "rise_bpm": post_max - pre_median}


def _snore_spread(snoring, fs):
    return _continuous_breath_amplitude(np.nan_to_num(snoring, nan=0.0), fs, SNORE_SPREAD_WINDOW_SEC)


def _snore_channel_informative(snore_spread, analysis_mask):
    values = snore_spread[analysis_mask]
    values = values[np.isfinite(values)]
    if values.size == 0:
        return False, 0.0
    floor = float(np.nanpercentile(values, 10))
    active_fraction = float(np.mean(values > 2.0 * max(floor, 1e-9)))
    return active_fraction <= SNORE_INFORMATIVE_MAX_ACTIVE_FRACTION, active_fraction


def _snore_context(snore_spread, time_sec, start_index, end_index):
    start_sec, end_sec = float(time_sec[start_index]), float(time_sec[end_index])
    pre_left = int(np.searchsorted(time_sec, start_sec - SNORE_PRE_SEC, side="left"))
    pre_right = int(np.searchsorted(time_sec, start_sec, side="left"))
    post_left = int(np.searchsorted(time_sec, end_sec, side="right"))
    post_right = int(np.searchsorted(time_sec, end_sec + SNORE_POST_SEC, side="right"))
    pre = snore_spread[pre_left:pre_right]
    post = snore_spread[post_left:post_right]
    during = snore_spread[start_index:end_index + 1]

    def mean(values):
        values = values[np.isfinite(values)]
        return float(np.mean(values)) if values.size else None

    def peak(values):
        values = values[np.isfinite(values)]
        return float(np.max(values)) if values.size else None

    pre_peak, post_peak = peak(pre), peak(post)
    burst_ratio = post_peak / pre_peak if post_peak is not None and pre_peak and pre_peak > 0 else None
    return {
        "pre_mean": mean(pre), "pre_peak": pre_peak, "during_mean": mean(during),
        "post_peak": post_peak, "burst_ratio": burst_ratio,
        "resumption_burst": bool(burst_ratio is not None and burst_ratio >= SNORE_BURST_RATIO),
    }


def _effort_trend(thorax_event, abdomen_event, thorax_baseline_amp, abdomen_baseline_amp, fs):
    candidates = []
    for segment, baseline in ((thorax_event, thorax_baseline_amp), (abdomen_event, abdomen_baseline_amp)):
        if segment is not None and baseline > 0:
            candidates.append((segment, baseline, _effort_amplitude(segment, fs) / baseline))
    if not candidates:
        return {"shape": "unknown", "ratio": None, "first_ratio": None, "last_ratio": None}
    reference, baseline, _ = max(candidates, key=lambda item: item[2])
    if len(reference) < int(fs * 6):
        return {"shape": "unknown", "ratio": None, "first_ratio": None, "last_ratio": None}
    third = len(reference) // 3
    first = _effort_amplitude(reference[:third], fs) / baseline
    last = _effort_amplitude(reference[-third:], fs) / baseline
    ratio = (last + 1e-6) / (first + 1e-6)
    shape = "crescendo" if ratio >= EFFORT_TREND_CRESCENDO_RATIO else "decrescendo" if ratio <= EFFORT_TREND_DECRESCENDO_RATIO else "flat"
    return {"shape": shape, "ratio": float(ratio), "first_ratio": float(first), "last_ratio": float(last)}


def _movement_overlap(
    body_movement, body_position, time_sec, start_index, end_index,
    movement_channel_active=None,
):
    start_sec = float(time_sec[start_index]) - MOVEMENT_PAD_SEC
    end_sec = float(time_sec[end_index]) + MOVEMENT_PAD_SEC
    left = int(np.searchsorted(time_sec, start_sec, side="left"))
    right = int(np.searchsorted(time_sec, end_sec, side="right"))
    if right <= left:
        return {"source": "none", "overlap_ratio": 0.0, "position_changes": 0, "flag": False}
    if movement_channel_active is None:
        movement_channel_active = bool(
            body_movement is not None
            and np.any(np.nan_to_num(body_movement, nan=0.0) != 0)
        )
    if movement_channel_active:
        ratio = float(np.mean(np.nan_to_num(body_movement[left:right], nan=0.0) != 0))
        return {"source": "movement_channel", "overlap_ratio": ratio, "position_changes": 0, "flag": ratio >= MOVEMENT_MIN_OVERLAP_RATIO}
    if body_position is not None and len(body_position) == len(time_sec):
        changes = int(np.sum(np.diff(body_position[left:right]) != 0))
        return {"source": "position_flicker", "overlap_ratio": 0.0, "position_changes": changes, "flag": changes >= POSITION_FLICKER_MIN_CHANGES}
    return {"source": "none", "overlap_ratio": 0.0, "position_changes": 0, "flag": False}


def _event_confidence(event):
    """Return a review-oriented confidence score and supporting flags."""
    drop = float(event.get("airflow_drop_percent", 0.0) or 0.0)
    duration = float(event.get("duration_sec", 0.0) or 0.0)
    label = str(event.get("rule_label", ""))
    apnea = label in {"OSA", "CSA", "MSA", "APNEA", "APNEA_CANDIDATE"}
    parts = {
        "airflow_drop": float(np.clip((drop - (75.0 if apnea else 30.0)) / 25.0, 0.0, 1.0)),
        "duration": float(np.clip((duration - MIN_EVENT_SEC) / 10.0, 0.3, 1.0)),
        "spo2": (
            0.8 if event.get("spo2_confirmed")
            else 0.5 if event.get("spo2_dropout_corroborated")
            else 0.3
        ),
    }
    flags = []
    dropout_sec = float(event.get("spo2_dropout_sec") or 0.0)
    if event.get("spo2_dropout_corroborated"):
        flags.append(
            f"SpO2 sensor dropout {dropout_sec:.0f}s during event; kept on reduced effort"
        )
    elif dropout_sec >= SPO2_DROPOUT_MIN_SEC:
        flags.append(f"SpO2 sensor dropout {dropout_sec:.0f}s near event")
    if event.get("apnea_type_assumed"):
        flags.append("apnea type assumed (effort belt could not decide it)")
    if event.get("pulse_artifact"):
        flags.append("pulse trace artifactual")
    if event.get("movement", {}).get("flag"):
        flags.append("body movement during event")
    if event.get("sensor_off_reason"):
        flags.append("sensor-off overlap")
    score = sum(parts.values()) / len(parts)
    if event.get("spo2_dropout_corroborated"):
        score = min(score, 0.6)
    return float(np.clip(score, 0.0, 1.0)), parts, flags


def _continuous_breath_amplitude(
    airflow: np.ndarray,
    fs: float,
    breath_window_sec: float = BREATH_WINDOW_SEC,
) -> np.ndarray:
    """Per-sample breathing amplitude = (rolling max - rolling min) within one
    breath-sized window. Because it is a difference, any DC offset or slow
    sensor drift cancels out -- this is what makes drop%% valid on
    uncalibrated hardware where 'zero flow' is not stored as 0."""
    window_points = max(3, int(round(fs * breath_window_sec)))
    series = pd.Series(np.asarray(airflow, dtype=float))
    upper = series.rolling(window=window_points, center=True, min_periods=1).max()
    lower = series.rolling(window=window_points, center=True, min_periods=1).min()
    return (upper - lower).to_numpy(dtype=float)


def _movement_burst_mask(
    body_movement: np.ndarray | None,
    fs: float,
    n: int,
    threshold: float = BASELINE_MOVEMENT_EXCLUDE_THRESHOLD,
    pad_sec: float = BASELINE_MOVEMENT_EXCLUDE_PAD_SEC,
) -> np.ndarray | None:
    """True for every sample within ``pad_sec`` of a body-movement burst.

    A burst = the 1 s rolling maximum of body_movement exceeds ``threshold``.
    Returns None when there is no usable movement channel, so the baseline
    then behaves exactly as before.
    """
    if body_movement is None or n <= 0:
        return None
    movement = np.nan_to_num(np.asarray(body_movement, dtype=float), nan=0.0)
    if movement.size != n or not np.any(movement > threshold):
        return None
    one_sec = max(1, int(round(fs)))
    burst = (
        pd.Series(movement).rolling(one_sec, center=True, min_periods=1).max().to_numpy() > threshold
    ).astype(float)
    pad_window = 2 * int(round(fs * pad_sec)) + 1
    return pd.Series(burst).rolling(pad_window, center=True, min_periods=1).max().to_numpy() > 0


def _rolling_aasm_baseline(
    amplitude: np.ndarray,
    fs: float,
    window_sec: float = ROLLING_BASELINE_WINDOW_SEC,
    cv_threshold: float = BASELINE_CV_THRESHOLD,
    step_sec: float = ROLLING_BASELINE_STEP_SEC,
    exclude_mask: np.ndarray | None = None,
) -> np.ndarray:
    """AASM-style baseline for every sample: the mean breathing amplitude of
    the PRECEDING 2 minutes; if that window is unstable (CV > 0.25), the 90th
    percentile of it (~= the largest breaths, AASM's 'largest 3' rule).
    Computed on a 1 s grid and interpolated back for speed."""
    amp = np.asarray(amplitude, dtype=float)
    n = len(amp)
    if n == 0:
        return amp
    step = max(1, int(round(fs * step_sec)))
    win = max(step, int(round(fs * window_sec)))

    # Settling breaths at the start of the recording are excluded as baseline
    # SOURCES (they can still be scored themselves once real history exists).
    amp_source = amp.copy()
    exclude_points = min(n, int(round(fs * BASELINE_EXCLUDE_FIRST_SEC)))
    amp_source[:exclude_points] = np.nan
    if exclude_mask is not None:
        exclude_mask = np.asarray(exclude_mask, dtype=bool)
        if exclude_mask.shape == amp_source.shape:
            amp_source[exclude_mask] = np.nan
    global_fallback = float(np.nanmedian(amp_source)) if np.any(np.isfinite(amp_source)) else float(np.nanmedian(amp))

    series = pd.Series(amp_source)
    rolling = series.rolling(win, min_periods=1)
    roll_mean = rolling.mean().to_numpy(dtype=float)
    roll_std = rolling.std(ddof=0).to_numpy(dtype=float)
    roll_count = rolling.count().to_numpy(dtype=float)
    roll_p90 = rolling.quantile(0.9, interpolation="linear").to_numpy(dtype=float)

    grid = np.arange(0, n, step)
    end_index = np.clip(grid - 1, 0, n - 1)
    mean_val = roll_mean[end_index]
    std_val = roll_std[end_index]
    valid = roll_count[end_index]
    p90 = roll_p90[end_index]

    if grid.size:
        head = amp_source[: max(1, step)]
        if np.any(np.isfinite(head)):
            mean_val[0] = float(np.nanmean(head))
            std_val[0] = float(np.nanstd(head))
            valid[0] = float(np.sum(np.isfinite(head)))
            p90[0] = float(np.nanpercentile(head, 90))
        else:
            valid[0] = 0.0
    cv = std_val / (mean_val + 1e-9)
    use_mean = (cv <= cv_threshold) | (valid < int(fs * 30))
    baseline_grid = np.where(use_mean, mean_val, p90)
    baseline_grid = np.where(valid > 0, baseline_grid, global_fallback)
    baseline_grid = np.where(np.isfinite(baseline_grid), baseline_grid, global_fallback)
    return np.interp(np.arange(n, dtype=float), grid.astype(float), baseline_grid)



def _effort_breath_rate(segment: np.ndarray | None, baseline_amp: float, fs: float) -> float:
    """Breaths per minute visible on an effort belt segment."""
    if segment is None or baseline_amp <= 0:
        return 0.0
    values = np.asarray(segment, dtype=float)
    duration_min = len(values) / fs / 60.0
    if duration_min <= 0 or len(values) < int(fs * 2):
        return 0.0
    peaks, _ = find_peaks(
        values,
        distance=max(2, int(fs * 1.2)),
        prominence=max(
            EFFORT_BREATH_PROMINENCE_RATIO * baseline_amp,
            EFFORT_NOISE_MARGIN * float(_EFFORT_NOISE_COUNTS),
        ),
    )
    if len(peaks) < EFFORT_MIN_BREATH_PEAKS:
        return 0.0
    return float(len(peaks)) / duration_min


def _global_amplitude_reference(
    amplitude: np.ndarray,
    fs: float,
    exclude_first_sec: float = BASELINE_EXCLUDE_FIRST_SEC,
    percentile: float = SENSOR_OFF_REFERENCE_PERCENTILE,
) -> float:
    """Return a fixed whole-recording amplitude reference."""
    amp = np.asarray(amplitude, dtype=float)
    n = len(amp)
    if n == 0:
        return 0.0
    exclude_points = min(n, int(round(fs * exclude_first_sec)))
    source = amp[exclude_points:]
    source = source[np.isfinite(source)]
    if source.size == 0:
        source = amp[np.isfinite(amp)]
    if source.size == 0:
        return 0.0
    return float(np.nanpercentile(source, percentile))


def detect_sensor_off_segments(
    airflow: np.ndarray,
    thorax: np.ndarray | None,
    fs: float,
    time_sec: np.ndarray,
    min_duration_sec: float = SENSOR_OFF_MIN_SEC,
    airflow_dead_ratio: float = SENSOR_OFF_AIRFLOW_RATIO,
    erratic_ratio: float = SENSOR_OFF_ERRATIC_RATIO,
    thorax_min_ratio: float = SENSOR_OFF_THORAX_MIN_RATIO,
    min_dead_core_sec: float = SENSOR_OFF_MIN_DEAD_CORE_SEC,
) -> list[dict[str, Any]]:
    """Find prolonged airflow dropouts while thorax effort continues."""
    airflow = np.asarray(airflow, dtype=float)
    n = len(airflow)
    if n == 0 or thorax is None or len(thorax) != n:
        return []

    airflow_amp = _continuous_breath_amplitude(airflow, fs)
    thorax_amp = _continuous_breath_amplitude(np.asarray(thorax, dtype=float), fs)
    airflow_ref = _global_amplitude_reference(airflow_amp, fs)
    thorax_ref = _global_amplitude_reference(thorax_amp, fs)
    if airflow_ref <= 0:
        return []

    airflow_ratio = airflow_amp / max(airflow_ref, 1e-9)
    thorax_ratio = (
        thorax_amp / max(thorax_ref, 1e-9)
        if thorax_ref > 0
        else np.full(n, np.nan)
    )
    dead_mask = (airflow_ratio <= airflow_dead_ratio) & (thorax_ratio >= thorax_min_ratio)
    unreliable_mask = (
        (airflow_ratio <= airflow_dead_ratio) | (airflow_ratio >= erratic_ratio)
    ) & (thorax_ratio >= thorax_min_ratio)
    raw_segments = _segment_mask(unreliable_mask, time_sec, min_duration_sec)

    results: list[dict[str, Any]] = []
    for start_idx, end_idx, _duration_sec in raw_segments:
        dead_sec = int(np.count_nonzero(dead_mask[start_idx:end_idx + 1])) / fs
        if dead_sec < min_dead_core_sec:
            continue
        # Keep the segment limited to the genuinely dead/erratic range.
        # Extending backward can swallow weak but real breathing into the
        # sensor-off marker.
        idx = start_idx
        results.append({
            "start_sec": float(time_sec[idx]),
            "end_sec": float(time_sec[end_idx]),
            "duration_sec": float(time_sec[end_idx] - time_sec[idx]),
            "dead_core_sec": float(dead_sec),
            "reason": "airflow_unreliable_effort_present",
        })

    results.sort(key=lambda item: item["start_sec"])
    merged: list[dict[str, Any]] = []
    for segment in results:
        if merged and segment["start_sec"] <= merged[-1]["end_sec"] + 1.0:
            merged[-1]["end_sec"] = max(merged[-1]["end_sec"], segment["end_sec"])
            merged[-1]["duration_sec"] = merged[-1]["end_sec"] - merged[-1]["start_sec"]
            merged[-1]["dead_core_sec"] += segment["dead_core_sec"]
        else:
            merged.append(segment)
    return merged


def _breath_band_power_fraction(segment: np.ndarray, fs: float) -> float:
    """Return the fraction of spectral power in the breathing band."""
    x = np.asarray(segment, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < 8:
        return 0.0
    x = x - np.mean(x)
    drift_window = max(3, int(round(fs * 6.0)))
    x = x - pd.Series(x).rolling(drift_window, center=True, min_periods=1).mean().to_numpy()
    if float(np.std(x)) <= 0.0:
        return 0.0
    freqs, power = welch(
        x, fs=fs, nperseg=min(len(x), max(8, int(round(fs * 40.0))))
    )
    total = float(np.sum(power[freqs > 0.02]))
    if total <= 0.0:
        return 0.0
    low, high = PERIODICITY_BREATH_BAND_HZ
    band = (freqs >= low) & (freqs <= high)
    return float(np.sum(power[band]) / total)


def _band_fractions_for_windows(series: np.ndarray, starts: np.ndarray, win: int, fs: float):
    """Breathing-band power fraction of many equal-length windows at once.

    Same recipe as ``_breath_band_power_fraction`` (demean, remove a 6 s centred moving average, Welch,
    band / total) for all windows together instead of one by one.  The moving average uses running sums, so
    the numbers agree with the per-window function to ~1e-13 rather than bit for bit; the caller therefore
    re-computes with the original function every window whose answer is close to a decision threshold.
    Returns (fraction, usable); windows with non-finite samples or a flat / empty spectrum are not usable.
    """
    from numpy.lib.stride_tricks import sliding_window_view

    views = sliding_window_view(np.asarray(series, dtype=float), win)
    count = len(starts)
    fraction = np.zeros(count, dtype=float)
    usable = np.zeros(count, dtype=bool)
    drift_window = max(3, int(round(fs * 6.0)))
    offset = (drift_window - 1) // 2
    index = np.arange(win)
    stop = np.minimum(win, index + 1 + offset)                  # pandas centred window, min_periods=1
    begin = np.maximum(0, index + 1 + offset - drift_window)
    span = (stop - begin).astype(float)
    nperseg = min(win, max(8, int(round(fs * 40.0))))
    low, high = PERIODICITY_BREATH_BAND_HZ
    for chunk in range(0, count, 256):
        rows = views[starts[chunk:chunk + 256]]
        finite = np.isfinite(rows).all(axis=1)
        if not finite.any():
            continue
        x = rows[finite]
        x = x - x.mean(axis=1, keepdims=True)
        running = np.concatenate([np.zeros((x.shape[0], 1)), np.cumsum(x, axis=1)], axis=1)
        x = x - (running[:, stop] - running[:, begin]) / span
        spread = x.std(axis=1)
        freqs, power = welch(x, fs=fs, nperseg=nperseg, axis=-1)
        total = power[:, freqs > 0.02].sum(axis=1)
        band = (freqs >= low) & (freqs <= high)
        band_power = power[:, band].sum(axis=1)
        good = (spread > 1e-9) & (total > 0.0)
        value = np.zeros(x.shape[0], dtype=float)
        value[good] = band_power[good] / total[good]
        block = slice(chunk, chunk + len(rows))
        fraction[block][finite] = value
        usable[block][finite] = good
    return fraction, usable


def _window_fractions(series, starts, win, fs, threshold, margin=1e-6):
    """Per-window fractions: batched, with the original function for unusable and near-threshold windows."""
    fraction, usable = _band_fractions_for_windows(series, starts, win, fs)
    redo = ~usable | (np.abs(fraction - threshold) < margin)
    for position in np.flatnonzero(redo):
        start = int(starts[position])
        fraction[position] = _breath_band_power_fraction(series[start:start + win], fs)
    return fraction, usable


def _periodicity_flagged(airflow, thorax, fs, win, step, airflow_max_frac, thorax_min_frac) -> np.ndarray:
    """Samples inside windows where airflow lost its rhythm while the thorax kept breathing.

    Gives exactly the flags of the original window-by-window loop (kept as the fallback below): the batched
    numbers only decide windows that are clearly away from the thresholds, everything else is decided by the
    original function, and a spot check against the original function switches the batch path off if the two
    ever disagree.
    """
    n = len(airflow)
    starts = np.arange(0, n - win + 1, step)

    def original() -> np.ndarray:
        flagged = np.zeros(n, dtype=bool)
        for start in starts:
            start = int(start)
            stop = start + win
            if _breath_band_power_fraction(airflow[start:stop], fs) >= airflow_max_frac:
                continue
            if _breath_band_power_fraction(thorax[start:stop], fs) >= thorax_min_frac:
                flagged[start:stop] = True
        return flagged

    if len(starts) < 4:
        return original()
    try:
        airflow_fraction, usable = _window_fractions(airflow, starts, win, fs, airflow_max_frac)
        # spot check: batched numbers must agree with the original function on a sample of windows
        check = np.flatnonzero(usable)[:: max(1, int(usable.sum()) // 12)][:12]
        raw, _ = _band_fractions_for_windows(airflow, starts[check], win, fs)
        for position, value in zip(check, raw):
            start = int(starts[position])
            if abs(_breath_band_power_fraction(airflow[start:start + win], fs) - value) > 1e-9:
                return original()
        rhythm_lost = airflow_fraction < airflow_max_frac
        flagged = np.zeros(n, dtype=bool)
        candidates = np.flatnonzero(rhythm_lost)
        if candidates.size:
            thorax_fraction, _ = _window_fractions(thorax, starts[candidates], win, fs, thorax_min_frac)
            for position, value in zip(candidates, thorax_fraction):
                if value >= thorax_min_frac:
                    start = int(starts[position])
                    flagged[start:start + win] = True
        return flagged
    except Exception:
        return original()


def detect_periodicity_loss_segments(
    airflow: np.ndarray,
    thorax: np.ndarray | None,
    fs: float,
    time_sec: np.ndarray,
    window_sec: float = PERIODICITY_WINDOW_SEC,
    step_sec: float = PERIODICITY_STEP_SEC,
    airflow_max_frac: float = PERIODICITY_AIRFLOW_MAX_FRAC,
    thorax_min_frac: float = PERIODICITY_THORAX_MIN_FRAC,
    min_duration_sec: float = PERIODICITY_MIN_SEC,
) -> list[dict[str, Any]]:
    """Find sustained airflow rhythm loss while thorax keeps breathing."""
    airflow = np.asarray(airflow, dtype=float)
    n = len(airflow)
    if n == 0 or thorax is None or len(thorax) != n:
        return []
    thorax = np.asarray(thorax, dtype=float)
    win = max(8, int(round(fs * window_sec)))
    step = max(1, int(round(fs * step_sec)))
    if n < win:
        return []
    flagged = _periodicity_flagged(airflow, thorax, fs, win, step, airflow_max_frac, thorax_min_frac)
    results: list[dict[str, Any]] = []
    for start_idx, end_idx, duration_sec in _segment_mask(flagged, time_sec, min_duration_sec):
        results.append({
            "start_sec": float(time_sec[start_idx]),
            "end_sec": float(time_sec[end_idx]),
            "duration_sec": float(duration_sec),
            "dead_core_sec": float(duration_sec),
            "reason": SENSOR_OFF_REASON_NO_PERIODICITY,
        })
    return results


def _merge_sensor_off_lists(
    primary: list[dict[str, Any]], extra: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Union sensor-off lists and preserve all contributing reasons."""
    combined = sorted(
        [dict(item) for item in primary] + [dict(item) for item in extra],
        key=lambda item: float(item["start_sec"]),
    )
    merged: list[dict[str, Any]] = []
    for segment in combined:
        if merged and float(segment["start_sec"]) <= float(merged[-1]["end_sec"]) + 1.0:
            last = merged[-1]
            last["end_sec"] = max(float(last["end_sec"]), float(segment["end_sec"]))
            last["duration_sec"] = float(last["end_sec"]) - float(last["start_sec"])
            last["dead_core_sec"] = float(last.get("dead_core_sec", 0.0)) + float(
                segment.get("dead_core_sec", 0.0)
            )
            reasons = set(str(last.get("reason", "")).split("+")) | set(
                str(segment.get("reason", "")).split("+")
            )
            last["reason"] = "+".join(sorted(reason for reason in reasons if reason))
        else:
            merged.append(segment)
    return merged


def _extend_boundary_through_flat(
    local_start: int,
    local_end: int,
    airflow_arr: np.ndarray,
    baseline_amp: float,
    fs: float,
    time_arr: np.ndarray,
    max_event_sec: float = MAX_EVENT_SEC,
    short_window_sec: float = 1.0,
    breath_present_ratio: float = 0.30,
) -> tuple[int, int]:
    """Fix the centered-window smear at event edges.

    The 5 s centered amplitude window 'sees' the recovery breath ~2.5 s
    before it visually starts, so the event end lands a couple of seconds
    early and leaves a flat sliver outside the box (same on the start side).
    Extend each boundary through truly-flat samples using a SHORT 1 s
    window: keep extending while no breath >= 30% of baseline is present.
    """
    n = len(airflow_arr)
    w = max(2, int(round(fs * short_window_sec)))
    threshold = breath_present_ratio * max(float(baseline_amp), 1e-9)
    start = int(local_start)
    end = int(local_end)

    while end + 1 < n:
        if float(time_arr[end + 1] - time_arr[start]) > max_event_sec:
            break
        segment = airflow_arr[end + 1: min(n, end + 1 + w)]
        if len(segment) == 0 or float(np.nanmax(segment) - np.nanmin(segment)) >= threshold:
            break
        end += 1

    while start - 1 >= 0:
        if float(time_arr[end] - time_arr[start - 1]) > max_event_sec:
            break
        segment = airflow_arr[max(0, start - w): start]
        if len(segment) == 0 or float(np.nanmax(segment) - np.nanmin(segment)) >= threshold:
            break
        start -= 1

    return start, end



def _segment_mask(mask: np.ndarray, time_sec: np.ndarray, min_event_sec: float) -> list[tuple[int, int, float]]:
    segments: list[tuple[int, int, float]] = []
    start_index: int | None = None
    sample_dt = float(np.nanmedian(np.diff(time_sec))) if len(time_sec) > 1 else 0.0

    for index, is_active in enumerate(mask):
        if is_active and start_index is None:
            start_index = index
            continue

        if not is_active and start_index is not None:
            end_index = index - 1
            duration_sec = float(time_sec[end_index] - time_sec[start_index] + sample_dt)
            if duration_sec >= min_event_sec:
                segments.append((start_index, end_index, duration_sec))
            start_index = None

    if start_index is not None:
        end_index = len(mask) - 1
        duration_sec = float(time_sec[end_index] - time_sec[start_index] + sample_dt)
        if duration_sec >= min_event_sec:
            segments.append((start_index, end_index, duration_sec))

    return segments


def _expand_segment_to_drop_extent(
    start_index: int,
    end_index: int,
    drop_percent: np.ndarray,
    time_sec: np.ndarray,
    boundary_drop_percent: float = EVENT_BOUNDARY_DROP_PERCENT,
    max_event_sec: float = MAX_EVENT_SEC,
) -> tuple[int, int]:
    """Expand a core segment outward until the airflow drop no longer holds.

    The band mask captures only the core of the event. The ramp down and ramp
    up belong to the event too, so we expand the boundaries while the drop
    remains above the boundary threshold.
    """
    total = len(drop_percent)
    new_start = int(start_index)
    new_end = int(end_index)

    while new_start - 1 >= 0 and drop_percent[new_start - 1] >= boundary_drop_percent:
        if float(time_sec[new_end] - time_sec[new_start - 1]) > max_event_sec:
            break
        new_start -= 1

    while new_end + 1 < total and drop_percent[new_end + 1] >= boundary_drop_percent:
        if float(time_sec[new_end + 1] - time_sec[new_start]) > max_event_sec:
            break
        new_end += 1

    return new_start, new_end


def _drop_nan_1d(values) -> np.ndarray:
    """Same values as ``pd.to_numeric(pd.Series(values), errors="coerce").dropna()`` for float input."""
    array = np.asarray(values, dtype=float)
    if array.ndim != 1:                              # keep the old behaviour for unusual shapes
        return pd.to_numeric(pd.Series(array), errors="coerce").dropna().to_numpy(dtype=float)
    return array[~np.isnan(array)]


def _rolling_spread(values: np.ndarray, window: int) -> np.ndarray:
    """max - min inside a centred window; same numbers as the two pandas rolling(window, center=True,
    min_periods=2) calls it replaces, for a series without NaN (the callers drop them first).

    A maximum / minimum involves no arithmetic, so a plain sliding max / min filter gives identical values.
    Near the ends the window is cut short (pandas) -- the filter repeats the edge sample (mode="nearest"),
    which is already inside that shortened window, so the max / min do not change.  scipy's default window
    placement for any size equals pandas' centred placement.
    """
    from scipy.ndimage import maximum_filter1d, minimum_filter1d

    x = np.asarray(values, dtype=float)
    if x.size == 0:
        return x.copy()
    if not np.isfinite(x).all():                     # +-inf: let pandas decide, exactly as before
        series = pd.Series(x)
        return (
            series.rolling(window, center=True, min_periods=2).max()
            - series.rolling(window, center=True, min_periods=2).min()
        ).to_numpy()
    return maximum_filter1d(x, size=int(window), mode="nearest") - minimum_filter1d(x, size=int(window), mode="nearest")


def _robust_signal_amplitude(values: pd.Series | np.ndarray) -> float:
    series = pd.Series(values)
    series = pd.to_numeric(series, errors="coerce").dropna()
    if len(series) == 0:
        return 0.0
    return float(np.nanpercentile(series, 95) - np.nanpercentile(series, 5))


def _effort_amplitude(values: np.ndarray | None, fs: float = DEFAULT_SAMPLE_RATE_HZ) -> float:
    """Breathing amplitude on an effort belt, immune to slow belt drift.

    p95-p5 of the raw segment measures DRIFT as well as breathing: a belt that
    slides monotonically by 20 counts while the patient does not breathe at all
    scores the same as real breathing of that size, which turns a central apnea
    into an obstructive one. Measuring peak-to-trough INSIDE one breath-length
    window removes the drift, exactly as the airflow engine does.
    """
    if values is None:
        return 0.0
    series = _drop_nan_1d(values)
    if len(series) == 0:
        return 0.0
    window_points = max(3, int(round(fs * EFFORT_BREATH_WINDOW_SEC)))
    if len(series) < window_points:
        return _robust_signal_amplitude(series)
    return float(np.nanmedian(_rolling_spread(series, window_points)))


def _effort_ratios(
    thorax_segment: np.ndarray | None,
    abdomen_segment: np.ndarray | None,
    thorax_baseline_amp: float,
    abdomen_baseline_amp: float,
    fs: float = DEFAULT_SAMPLE_RATE_HZ,
) -> float:
    thorax_ratio = (
        _effort_amplitude(thorax_segment, fs) / thorax_baseline_amp
        if (thorax_segment is not None and thorax_baseline_amp > 0)
        else 0.0
    )
    abdomen_ratio = (
        _effort_amplitude(abdomen_segment, fs) / abdomen_baseline_amp
        if (abdomen_segment is not None and abdomen_baseline_amp > 0)
        else 0.0
    )
    return max(thorax_ratio, abdomen_ratio)


def _effort_baseline_amplitude(values: np.ndarray, fs: float) -> float:
    """Baseline breathing amplitude for an effort belt.

    Uses a HIGH percentile of the per-breath spread, not the median: a study
    full of events spends much of its time in reduced breathing, so a median
    baseline is dragged down by the very events being measured. The 90th
    percentile represents the patient's normal breathing. 
    """
    series = _drop_nan_1d(values)
    if len(series) == 0:
        return 0.0
    window_points = max(3, int(round(fs * EFFORT_BREATH_WINDOW_SEC)))
    if len(series) < window_points:
        return _robust_signal_amplitude(series)
    return float(np.nanpercentile(_rolling_spread(series, window_points), 90))


def _compute_effort_baseline(
    thorax: np.ndarray | None,
    abdomen: np.ndarray | None,
    baseline_mask: np.ndarray,
    fs: float = DEFAULT_SAMPLE_RATE_HZ,
) -> tuple[float, float] | None:
    """Return (thorax_baseline_amplitude, abdomen_baseline_amplitude).

    Abdomen is optional: many recordings carry only a thorax belt. In that
    case the abdomen baseline is 0.0 and every downstream check falls back to
    thorax alone -- far better than the old blind "call it OSA" fallback.
    Returns None only when NO usable effort belt exists.
    """
    thorax_baseline_amp = 0.0
    abdomen_baseline_amp = 0.0
    if thorax is not None:
        thorax_baseline_window = thorax[baseline_mask]
        if len(thorax_baseline_window) > 0:
            thorax_baseline_amp = _effort_baseline_amplitude(thorax_baseline_window, fs)
    if abdomen is not None:
        abdomen_baseline_window = abdomen[baseline_mask]
        if len(abdomen_baseline_window) > 0:
            abdomen_baseline_amp = _effort_baseline_amplitude(abdomen_baseline_window, fs)
    if thorax_baseline_amp <= 0 and abdomen_baseline_amp <= 0:
        return None
    return thorax_baseline_amp, abdomen_baseline_amp


def _effort_belt_noise_floor(values, fs, mask=None):
    """Noise of an effort belt in raw counts (typical peak-to-peak over 3 s).

    The noise is measured on the part of the signal that is FASTER than breathing
    (above ~1.5 Hz). The earlier version took the 10th percentile of the 3 s range of
    the whole signal; on a belt that shows breathing all night that value is the
    breathing itself, so even a perfect belt came out as "SNR ~1.5, too weak" and no
    apnea could ever be typed.
    """
    if values is None:
        return 0.0
    series = pd.to_numeric(pd.Series(np.asarray(values, dtype=float)), errors="coerce")
    finite = series.notna().to_numpy()
    if finite.sum() < 10 or fs <= 0:
        return 0.0
    filled = series.interpolate(limit_direction="both").to_numpy(dtype=float)
    cutoff_hz = 1.5
    nyquist = float(fs) / 2.0
    if nyquist > cutoff_hz * 1.2 and filled.size > 30:
        from scipy.signal import butter, sosfiltfilt
        fast = sosfiltfilt(butter(4, cutoff_hz, btype="highpass", fs=float(fs), output="sos"), filled)
        # Only the band above the cutoff was kept; scale back to full-band noise.
        fast = fast * float(np.sqrt(nyquist / (nyquist - cutoff_hz)))
    else:
        fast = filled - pd.Series(filled).rolling(3, center=True, min_periods=1).mean().to_numpy()
    fast_series = pd.Series(np.where(finite, fast, np.nan))
    w = max(3, int(round(fs * EFFORT_BREATH_WINDOW_SEC)))
    spread = (fast_series.rolling(w, center=True, min_periods=2).max()
              - fast_series.rolling(w, center=True, min_periods=2).min()).to_numpy()
    if mask is not None and len(mask) == len(spread):
        spread = spread[np.asarray(mask, dtype=bool)]
    spread = spread[np.isfinite(spread)]
    return float(np.nanmedian(spread)) if spread.size else 0.0


def _effort_state(
    thorax_segment: np.ndarray | None,
    abdomen_segment: np.ndarray | None,
    thorax_baseline_amp: float,
    abdomen_baseline_amp: float,
    fs: float,
    absent_below: float | None = None,
    present_at_or_above: float | None = None,
) -> str:
    """Classify one half-event's breathing effort as 'absent', 'borderline'
    or 'present'.

    Amplitude alone is not enough on a low-resolution belt: when the baseline
    breath is only a few counts tall, quantisation noise keeps the ratio near
    0.3 even on a dead-flat trace. So a segment with NO detectable breaths is
    called absent regardless of that ratio.
    """
    # Resolved at call time, not at def time. Python binds a default argument
    # once, when the function object is created, so these used to keep the
    # 0.20 / 0.60 they were born with -- the Settings dialog could rebind the
    # module globals all it liked and the classifier never noticed.
    if absent_below is None:
        absent_below = OBSTRUCTIVE_APNEA_EFFORT_THRESHOLD
    if present_at_or_above is None:
        present_at_or_above = CENTRAL_APNEA_EFFORT_THRESHOLD

    _ref_baseline = thorax_baseline_amp if thorax_baseline_amp > 0 else abdomen_baseline_amp
    if _ref_baseline > 0 and _EFFORT_NOISE_COUNTS > 0:
        absent_below = max(absent_below, EFFORT_NOISE_MARGIN * _EFFORT_NOISE_COUNTS / _ref_baseline)

    best_ratio = _effort_ratios(
        thorax_segment, abdomen_segment, thorax_baseline_amp, abdomen_baseline_amp, fs
    )
    breath_rate = max(
        _effort_breath_rate(thorax_segment, thorax_baseline_amp, fs),
        _effort_breath_rate(abdomen_segment, abdomen_baseline_amp, fs),
    )
    if breath_rate < EFFORT_MIN_BREATH_RATE_PER_MIN and best_ratio < present_at_or_above:
        return "absent"
    if best_ratio < absent_below:
        return "absent"
    # Countable breathing is the strongest evidence in EITHER direction. During
    # an obstructive apnea the chest keeps moving but often at only 0.3-0.5 of
    # baseline; judging that on amplitude alone wrongly calls it "borderline".
    if breath_rate >= EFFORT_MIN_BREATH_RATE_PER_MIN:
        return "present"
    if best_ratio < present_at_or_above:
        return "absent"
    return "borderline"


def classify_apnea_effort_type(
    thorax_event: np.ndarray | None,
    abdomen_event: np.ndarray | None,
    thorax_baseline_amp: float,
    abdomen_baseline_amp: float,
    fs: float = DEFAULT_SAMPLE_RATE_HZ,
) -> str:
    """Type an apnea from the thorax/abdomen effort channel (AASM).

    No movement at all is CSA; effort absent at the start and present again at
    the end (present or borderline) is MSA; continuing effort is OSA. This intentionally does not use the
    recording-wide SNR gate or an event-to-baseline effort-amplitude ratio.
    A missing effort channel is left untyped by the caller.
    """
    reference = thorax_event if thorax_event is not None else abdomen_event
    if reference is None or len(reference) < 2:
        return "UNDETERMINED"

    def has_movement(segment: np.ndarray | None) -> bool:
        if segment is None:
            return False
        values = _drop_nan_1d(segment)
        if values.size < 3:
            return False
        # Continuing observed movement: at least two changes in the effort
        # trace. This is deliberately absolute/binary, not SNR- or
        # baseline-ratio-based.
        return bool(np.count_nonzero(np.diff(values) != 0) >= 2)

    if not (has_movement(thorax_event) or has_movement(abdomen_event)):
        return "CSA"

    # AASM mixed apnea: effort is absent in the initial portion of the event and
    # resumes (is present) in the later portion. Compare the first and last
    # third of the event; the middle third is left out as the transition.
    # Doubt -> OSA: MSA needs a long enough event and a belt well above noise.
    belt_amp = thorax_baseline_amp if thorax_baseline_amp > 0 else abdomen_baseline_amp
    belt_snr = (
        belt_amp / _EFFORT_NOISE_COUNTS if _EFFORT_NOISE_COUNTS > 0 else float("inf")
    )
    if len(reference) / max(fs, 1e-9) < MSA_MIN_EVENT_SEC or belt_snr < MSA_MIN_BELT_SNR:
        return "OSA"
    n = min(
        len(a) for a in (thorax_event, abdomen_event) if a is not None
    )
    third = n // 3
    if third >= max(3, int(round(2.0 * fs))):
        def part(segment, lo, hi):
            return None if segment is None else segment[lo:hi]

        first_state = _effort_state(
            part(thorax_event, 0, third), part(abdomen_event, 0, third),
            thorax_baseline_amp, abdomen_baseline_amp, fs,
        )
        last_state = _effort_state(
            part(thorax_event, n - third, n), part(abdomen_event, n - third, n),
            thorax_baseline_amp, abdomen_baseline_amp, fs,
        )
        if first_state == "absent" and last_state != "absent":
            return "MSA"
    return "OSA"


def _build_event_evidence(event: dict[str, Any]) -> list[str]:
    """Build the detector evidence lines shown when an event is hovered."""
    lines: list[str] = []

    baseline_amp = float(event.get("baseline_airflow", 0.0) or 0.0)
    event_amp = float(event.get("event_airflow_amplitude", 0.0) or 0.0)
    drop = float(event.get("airflow_drop_percent", 0.0) or 0.0)
    if drop >= AASM_APNEA_DROP_PERCENT:
        tier = f"apnea tier (>={AASM_APNEA_DROP_PERCENT:.0f}%)"
    elif drop >= AASM_HYPOPNEA_DROP_PERCENT:
        tier = f"hypopnea tier ({AASM_HYPOPNEA_DROP_PERCENT:.0f}-{AASM_APNEA_DROP_PERCENT:.0f}%)"
    else:
        tier = "below hypopnea tier"
    if event.get("promoted_from_hypopnea"):
        tier = "apnea tier (flow at noise floor, local baseline degraded)"
    ref_amp = event.get("night_reference_amplitude")
    ratio = event.get("night_amplitude_ratio")
    typical = (
        f"   = {float(ratio) * 100:.0f}% of typical breathing ({float(ref_amp):.0f})"
        if ref_amp and ratio is not None
        else ""
    )
    lines.append(
        f"Airflow   drop {drop:.0f}%   amplitude {baseline_amp:.1f} -> "
        f"{event_amp:.1f}{typical}   {tier}"
    )

    nadir_sec = event.get("desat_nadir_sec")
    base_spo2 = event.get("desat_baseline_spo2")
    nadir_spo2 = event.get("desat_nadir_spo2")
    if nadir_sec is not None and base_spo2 is not None and nadir_spo2 is not None:
        base_spo2 = float(base_spo2)
        nadir_spo2 = float(nadir_spo2)
        delay = float(nadir_sec) - float(event.get("end_sec", 0.0))
        spo2_drop = float(event.get("spo2_drop", 0.0) or 0.0)
        mark = "OK" if spo2_drop >= AASM_HYPOPNEA_SPO2_DESAT_MIN else "below 3%"
        lines.append(
            f"SpO2      {base_spo2:.0f} -> {nadir_spo2:.0f}  (-{base_spo2 - nadir_spo2:.0f}%)   "
            f"nadir {delay:+.0f} s from event end   {mark}"
        )
    else:
        dropout_sec = float(event.get("spo2_dropout_sec") or 0.0)
        if dropout_sec >= SPO2_DROPOUT_MIN_SEC:
            kept = (
                "   kept: effort belt corroborates"
                if event.get("spo2_dropout_corroborated")
                else ""
            )
            lines.append(
                f"SpO2      probe had no signal for {dropout_sec:.0f} s in/after event; "
                f"desaturation unknowable{kept}"
            )
        else:
            claimed_by = event.get("desat_claimed_by_sec")
            if claimed_by is not None:
                lines.append(
                    f"SpO2      nearby dip already belongs to event at {claimed_by:.0f} s   no"
                )
            else:
                lines.append("SpO2      no desaturation linked   no")

    if event.get("apnea_type_assumed"):
        lines.append("Type      apnea type assumed (effort belt could not decide it)   review")
    if event.get("pulse_artifact"):
        lines.append("Pulse     trace looked artifactual during event (probe disturbed)   no")

    effort = event.get("effort_summary") or {}
    if effort:
        trend = str(effort.get("trend", "unknown"))
        trend_note = {
            "crescendo": "effort building through event (obstructive shape)",
            "decrescendo": "effort fading through event",
            "flat": "effort level steady through event",
            "unknown": "effort trend not measurable",
        }.get(trend, trend)
        ratio = effort.get("whole_ratio")
        breaths = effort.get("breaths_per_min")
        detail = (
            f"   belt {float(ratio) * 100:.0f}% of baseline, "
            f"{float(breaths):.0f} breaths/min"
            if ratio is not None and breaths is not None
            else ""
        )
        lines.append(f"Effort    {trend_note}{detail}")

    pulse = event.get("pulse_response") or {}
    if pulse.get("usable"):
        rise = float(pulse.get("rise_bpm") or 0.0)
        mark = "arousal-type rise" if rise >= PULSE_RISE_AROUSAL_BPM else "no clear rise"
        lines.append(
            f"Pulse     {float(pulse['pre_median']):.0f} -> "
            f"{float(pulse['post_max']):.0f} bpm ({rise:+.0f}) after event   {mark}"
        )
    elif pulse:
        lines.append("Pulse     not usable around event (probe off)")

    snore = event.get("snore_context") or {}
    if snore and snore.get("during_mean") is not None:
        pre = snore.get("pre_mean")
        post = snore.get("post_peak")
        mark = (
            "resumption burst after event"
            if snore.get("resumption_burst")
            else "no resumption burst"
        )
        if not event.get("snore_informative"):
            mark = "channel continuous all night, not weighted"
        lines.append(
            f"Snore     pre {float(pre):.0f}  during {float(snore['during_mean']):.0f}  "
            f"post peak {float(post):.0f}   {mark}"
            if pre is not None and post is not None
            else f"Snore     during {float(snore['during_mean']):.0f}   {mark}"
        )

    movement = event.get("movement") or {}
    if movement.get("flag"):
        lines.append(
            f"Movement  {float(movement.get('overlap_ratio', 0.0)) * 100:.0f}% "
            "of padded event moving   artifact risk"
        )
    coverage = event.get("signal_coverage")
    if coverage is not None and float(coverage) < NIGHT_REFERENCE_MIN_COVERAGE:
        lines.append(f"Quality   only {float(coverage) * 100:.0f}% usable airflow nearby")

    reason = event.get("sensor_off_reason")
    if reason:
        lines.append(f"Sensor    reassigned to SENSOR_OFF: {reason}")

    if event.get("review_reason"):
        lines.append(f"Review    {event['review_reason']}")

    if event.get("confidence") is not None:
        flags = event.get("flags") or []
        suffix = f"   flags: {', '.join(flags)}" if flags else ""
        lines.append(f"Confidence {float(event['confidence']) * 100:.0f}%{suffix}")

    return lines


def _build_debug_summary(
    baseline_airflow_reference: float,
    stable_min_airflow: float,
    airflow_reduction_range: float,
    apnea_threshold: float,
    hypopnea_threshold: float,
    raw_segments: int,
    filtered_segments: int,
    merged_segments: int,
    baseline_source: str,
) -> list[str]:
    return [
        f"baseline_source={baseline_source}",
        "baseline_mode=rolling_120s_pre_event_amplitude (hourly values below are legacy reference only)",
        f"baseline_reference_first_window={baseline_airflow_reference:.2f}",
        f"stable_min_airflow={stable_min_airflow:.2f}",
        f"reduction_scale=percent_drop_from_baseline",
        f"airflow_reduction_range={airflow_reduction_range:.2f}",
        f"apnea_threshold={apnea_threshold:.2f}",
        f"hypopnea_threshold={hypopnea_threshold:.2f}",
        f"raw_candidate_segments={raw_segments}",
        f"after_filter_segments={filtered_segments}",
        f"after_merge_segments={merged_segments}",
    ]


def _build_event_debug_line(event: dict[str, Any], event_id: int) -> str:
    return (
        f"Event {event_id}: "
        f"{float(event['start_sec']):.1f}s - {float(event['end_sec']):.1f}s | "
        f"duration={float(event['duration_sec']):.1f}s | "
        f"baseline={float(event['baseline_airflow']):.2f} | "
        f"peak_airflow={float(event['event_peak_airflow']):.2f} | " 
        f"min_airflow={float(event['event_min_airflow']):.2f} | "
        f"amp_ratio={float(event.get('airflow_amplitude_ratio', 0.0)):.2f} | "
        f"drop={float(event['airflow_drop_percent']):.1f}% | "
        f"rule={str(event['rule_label'])}"
    )


def _format_window_duration(duration_sec: float) -> str:
    total_seconds = max(0.0, float(duration_sec))
    hours = int(total_seconds // 3600)
    remaining_after_hours = total_seconds - (hours * 3600)
    minutes = int(remaining_after_hours // 60)
    seconds = remaining_after_hours - (minutes * 60)

    if hours > 0:
        return f"{hours}h {minutes}m {seconds:.1f}s"
    if minutes > 0:
        return f"{minutes}m {seconds:.1f}s"
    return f"{seconds:.1f}s"



def _write_text_report(result: dict[str, Any], recording_path: str | Path, output_dir: str | Path) -> Path:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = output_dir / f"{Path(recording_path).stem}_rule_ai_events_{timestamp}.txt"
    generated_dt = datetime.now()

    lines: list[str] = [
        f"report_type=rule_based_apnea_detection | source_recording={recording_path} | generated_date={generated_dt.strftime('%Y-%m-%d')} | generated_time={generated_dt.strftime('%H:%M:%S')}",
        "formula=drop_percent=(1-event_amplitude/rolling_baseline_amplitude)*100 | amplitude=rolling max-min over a 5 s window | baseline=mean (or mean of 3 largest distinct breaths if unstable) of the preceding 120 s, movement bursts excluded",
        f"label_rules=AASM | Hypopnea:>={AASM_HYPOPNEA_DROP_PERCENT:.0f}%+spo2_desat>={AASM_HYPOPNEA_SPO2_DESAT_MIN:.0f}% | Apnea:>={AASM_APNEA_DROP_PERCENT:.0f}%(OSA/CSA/MSA by effort) | min_event_sec={MIN_EVENT_SEC:.1f}",
        "baseline_note=detection_uses_rolling_120s_pre_event_amplitude_baseline | hourly_peak_baselines_below_are_legacy_reference_only_not_used_for_detection",
        f"baseline_source={result.get('baseline_source', '--')}",
        "hourly_peak_baselines (legacy reference only, NOT used for detection):",
    ]

    hourly_peak_baselines = result.get("hourly_peak_baselines", [])
    if hourly_peak_baselines:
        for item in hourly_peak_baselines:
            display_item = dict(item)
            window_label = str(display_item.get("window_label", "Window"))
            if str(display_item.get("window_type", "")) == "remainder":
                window_label = f"{window_label} ({_format_window_duration(float(display_item.get('duration_sec', 0.0)))})"
            display_item["window_label"] = window_label
            lines.append(
                "window_label={window_label} | range={start_sec:.1f}s-{end_sec:.1f}s | duration={duration_sec:.1f}s | "
                "peak={peak_value:.2f} | occurrence={peak_occurrence} | first={peak_first_time_sec} | "
                "last={peak_last_time_sec}".format(
                    **display_item,
                )
            )
    else:
        lines.append("No hourly peak baselines found.")

    lines.append("summary:")

    for line in result.get("debug_summary", []):
        lines.append(str(line))

    lines.append(f"total_detected_events={len(result.get('events', []))}")
    lines.append("detected_events:")

    debug_events = result.get("debug_events", [])
    if debug_events:
        lines.extend(str(line) for line in debug_events)
    else:
        lines.append("none")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def classify_rule_event(
    drop_ratio: float,
    spo2_drop: float,
    snoring_mean: float,
    movement_mean: float,
    variability_score: float,
    duration_sec: float | None = None,
    airflow_amplitude: float | None = None,
    airflow_amplitude_ratio: float | None = None,
    spo2_usable: bool = True,
) -> str:
    if duration_sec is not None and duration_sec > MAX_EVENT_SEC:
        return "NO_EVENT"

    if duration_sec is None or duration_sec < MIN_EVENT_SEC:
        return "NO_EVENT"

    drop_percent = drop_ratio * 100.0

    # Check the mutually exclusive hypopnea range first. Apnea-range drops
    # continue to effort typing even when a desaturation is present.
    if AASM_HYPOPNEA_DROP_PERCENT <= drop_percent < AASM_APNEA_DROP_PERCENT:
        if spo2_usable and spo2_drop >= AASM_HYPOPNEA_SPO2_DESAT_MIN:
            return "HYPOPNEA"
        return "NO_EVENT"

    if drop_percent >= AASM_APNEA_DROP_PERCENT:
        return "APNEA_CANDIDATE"

    return "NO_EVENT"


def _meets_active_event_rules(event: dict[str, Any], effort_classifiable: bool) -> bool:
    """Final gate using the detector's currently active analysis parameters."""
    label = str(event.get("rule_label", "")).upper()
    duration_sec = float(event.get("duration_sec", 0.0) or 0.0)
    drop_percent = float(event.get("airflow_drop_percent", 0.0) or 0.0)

    if label == "SENSOR_OFF":
        return True
    if not MIN_EVENT_SEC <= duration_sec <= MAX_EVENT_SEC:
        return False
    if label == "HYPOPNEA":
        return bool(
            drop_percent >= AASM_HYPOPNEA_DROP_PERCENT
            and event.get("spo2_confirmed")
            and float(event.get("spo2_drop", 0.0) or 0.0)
            >= AASM_HYPOPNEA_SPO2_DESAT_MIN
        )
    if label not in {"OSA", "CSA", "MSA", "APNEA"}:
        return False
    if drop_percent < AASM_APNEA_DROP_PERCENT:
        return False
    return True



def _raw_spo2_dip(time_sec, spo2, start_sec, end_sec):
    """Return the raw pre-event baseline minus the nearby SpO2 minimum."""
    if spo2 is None:
        return 0.0
    t = np.asarray(time_sec, dtype=float)
    s = np.asarray(spo2, dtype=float)
    pre = (
        (t >= start_sec - DESAT_BASELINE_LOOKBACK_SEC)
        & (t < start_sec)
        & np.isfinite(s)
    )
    post = (
        (t >= start_sec)
        & (t <= end_sec + DESAT_LINK_WINDOW_SEC)
        & np.isfinite(s)
    )
    if not pre.any() or not post.any():
        return 0.0
    return float(np.nanquantile(s[pre], DESAT_BASELINE_QUANTILE) - np.nanmin(s[post]))


def detect_desaturations(
    time_sec: np.ndarray,
    spo2: np.ndarray,
    lookback_sec: float | None = None,
    drop_percent: float | None = None,
    min_event_sec: float | None = None,
) -> list[dict[str, Any]]:
    """Detect AASM-style desaturation events from SpO2.

    The rule is a fall of at least `drop_percent` from the recent pre-event
    baseline. This helper is intentionally small so the report can reuse the
    detector's logic instead of inventing a second counting formula.
    """
    # Same late-binding trap as _effort_state: resolve from the live globals so
    # the Desaturation tab's threshold actually reaches the scorer.
    if drop_percent is None:
        drop_percent = DESAT_DROP_PERCENT
    if lookback_sec is None:
        lookback_sec = DESAT_BASELINE_LOOKBACK_SEC
    if min_event_sec is None:
        min_event_sec = DESAT_MIN_SEC

    time_arr = np.asarray(time_sec, dtype=float).reshape(-1)
    spo2_arr = np.asarray(spo2, dtype=float).reshape(-1)
    if time_arr.size == 0 or spo2_arr.size == 0:
        return []

    sample_count = min(time_arr.size, spo2_arr.size)
    time_arr = time_arr[:sample_count]
    spo2_arr = spo2_arr[:sample_count].copy()
    # 70, not 50: pulse oximeters are only validated down to about 70%, and
    # report_metrics_calculator already rejects below 70. Two different floors
    # meant the dashboard scored 16 desaturations where the report scored 14.
    spo2_arr[~np.isfinite(spo2_arr) | (spo2_arr < 70.0) | (spo2_arr > 100.0)] = np.nan

    finite_diffs = np.diff(time_arr)
    finite_diffs = finite_diffs[np.isfinite(finite_diffs) & (finite_diffs > 0)]
    sample_dt = float(np.median(finite_diffs)) if finite_diffs.size else 0.0
    if sample_dt <= 0.0:
        sample_dt = 1.0

    lookback_samples = max(1, int(round(float(lookback_sec) / sample_dt)))
    recent_samples = max(1, int(round(DESAT_RECENT_BASELINE_SEC / sample_dt)))

    # Use a second pass with already-detected desaturations blanked out so a
    # previous dip cannot drag down the baseline of the next event.
    min_valid = max(1, int(round(lookback_samples * 0.2)))

    def _trailing_median(
        values: np.ndarray, window: int, min_periods: int, quantile: float = 0.50
    ) -> np.ndarray:
        return (
            pd.Series(values)
            .rolling(window=window, min_periods=min_periods)
            .quantile(quantile)
            .shift(1)
            .to_numpy(dtype=float)
        )

    def _desat_pass(baseline_series: np.ndarray, recent_series: np.ndarray) -> np.ndarray:
        """Samples that belong to a desaturation.

        Same rules as the original sample-by-sample loop (kept below as comments), evaluated without a
        Python loop.  Only samples with a finite value and a finite positive baseline take part; samples
        that are not "deep enough" end a desaturation, a deep sample inside a desaturation always
        continues it, and a deep sample that is not yet inside one starts it only if the last few seconds
        (``recent_series``) show the fall as well (onset rule).  A run of deep samples is therefore active
        from its first allowed onset sample to its end.
        """
        active = np.zeros(sample_count, dtype=bool)
        relevant = np.isfinite(spo2_arr) & np.isfinite(baseline_series) & (baseline_series > 0.0)
        positions = np.flatnonzero(relevant)
        if positions.size == 0:
            return active
        value = spo2_arr[positions]
        baseline = baseline_series[positions]
        recent = recent_series[positions]
        threshold = float(drop_percent)
        shallow = (baseline - value) < threshold                 # ends a desaturation
        deep = ~shallow
        if DESAT_ONSET_GUARD:
            onset_blocked = np.isfinite(recent) & ((recent - value) < threshold)
        else:
            onset_blocked = np.zeros_like(deep)
        onset_ok = deep & ~onset_blocked
        segment = np.cumsum(shallow)                             # a shallow sample starts a new segment
        first_ok = np.full(int(segment[-1]) + 1, positions.size, dtype=np.int64)
        ok_index = np.flatnonzero(onset_ok)
        if ok_index.size:
            ok_segment, first_at = np.unique(segment[ok_index], return_index=True)
            first_ok[ok_segment] = ok_index[first_at]
        active[positions] = deep & (np.arange(positions.size) >= first_ok[segment])
        return active

    # Original loop, for reference:
    #   for index, value in enumerate(spo2_arr):
    #       skip non-finite values / non-finite or non-positive baselines (state unchanged)
    #       if baseline - value < drop: in_desaturation = False; continue
    #       if not in_desaturation:
    #           if finite(recent) and recent - value < drop: continue
    #           in_desaturation = True
    #       active[index] = True

    plain_baseline = _trailing_median(spo2_arr, lookback_samples, 1, DESAT_BASELINE_QUANTILE)
    plain_recent = _trailing_median(spo2_arr, recent_samples, 1, DESAT_RECENT_QUANTILE)
    active_first = _desat_pass(plain_baseline, plain_recent)

    stable_values = spo2_arr.copy()
    stable_values[active_first] = np.nan
    stable_baseline = _trailing_median(stable_values, lookback_samples, min_valid, DESAT_BASELINE_QUANTILE)
    stable_recent = _trailing_median(stable_values, recent_samples, 1, DESAT_RECENT_QUANTILE)
    baseline_series = np.where(np.isfinite(stable_baseline), stable_baseline, plain_baseline)
    recent_series = np.where(np.isfinite(stable_recent), stable_recent, plain_recent)
    active = _desat_pass(baseline_series, recent_series)

    # ------------------------------------------------------------------------------------------
    # Turn every candidate into ONE continuous FALL: it starts at the top SpO2 fell from, follows
    # the SpO2 down, and ends the moment SpO2 rises again. It is kept only if that visible fall
    # (top - lowest point) is itself >= drop_percent, so 97 -> 96 inside a box is never a
    # desaturation, and 99 -> 96 -> 97 -> 95 is marked only up to 96 (97 -> 95 is just 2).
    # ------------------------------------------------------------------------------------------
    valid_index = np.flatnonzero(np.isfinite(spo2_arr))
    if valid_index.size < 2:
        return []
    values = spo2_arr[valid_index]
    begins_plateau = np.ones(valid_index.size, dtype=bool)
    begins_plateau[1:] = (np.diff(valid_index) != 1) | (values[1:] != values[:-1])
    first_pos = np.flatnonzero(begins_plateau)
    plateau_first = valid_index[first_pos]
    plateau_last = valid_index[np.r_[first_pos[1:] - 1, valid_index.size - 1]]
    plateau_value = values[first_pos]
    plateau_count = plateau_value.size
    # A fall continues to the next plateau if it is strictly lower and follows directly, or after a
    # short probe dropout (<= DESAT_DROPOUT_BRIDGE_SEC).
    gap_sec = time_arr[plateau_first[1:]] - time_arr[plateau_last[:-1]]
    steps_down = (gap_sec <= DESAT_DROPOUT_BRIDGE_SEC + sample_dt) & (plateau_value[1:] < plateau_value[:-1])
    leadin_samples = max(0, int(round(DESAT_TOP_LEADIN_SEC / sample_dt)))
    plateau_duration = time_arr[plateau_last] - time_arr[plateau_first] + sample_dt

    events: list[dict[str, Any]] = []
    done_falls: set[tuple[int, int]] = set()
    min_effective_sec = max(0.0, float(min_event_sec) - float(DESAT_MIN_SEC_TOLERANCE))
    for candidate_start, candidate_end, _candidate_duration in _segment_mask(
        active, time_arr, 0.0 if DESAT_COUNT_WHOLE_FALL else min_effective_sec
    ):
        deep_long_enough = float(_candidate_duration) >= min_effective_sec
        first_pos = int(np.searchsorted(plateau_first, candidate_start, side="right")) - 1
        last_pos = int(np.searchsorted(plateau_first, candidate_end, side="right")) - 1
        if first_pos < 0:
            continue
        # The first fall reaches back to the top it started from; later falls inside the same
        # below-baseline stretch each start where the SpO2 rose to (their own top).
        top_pos = first_pos
        while top_pos > 0 and steps_down[top_pos - 1]:
            top_pos -= 1
        while top_pos <= last_pos:
            low_pos = top_pos
            # A fall never runs past the end of the candidate's below-baseline stretch.
            while low_pos < min(plateau_count - 1, last_pos) and steps_down[low_pos]:
                low_pos += 1
            next_top = low_pos + 1
            while top_pos < low_pos and plateau_duration[top_pos] < float(DESAT_TOP_MIN_SEC):
                top_pos += 1
            if low_pos == top_pos or low_pos < first_pos or (top_pos, low_pos) in done_falls:
                top_pos = next_top
                continue
            top = float(plateau_value[top_pos])
            nadir = float(plateau_value[low_pos])
            measured_drop = top - nadir
            fall_end_index = min(int(plateau_last[low_pos]), int(candidate_end))
            fall_sec = float(time_arr[fall_end_index] - time_arr[int(plateau_last[top_pos])] + sample_dt)
            if measured_drop >= float(drop_percent) and (deep_long_enough or fall_sec >= min_effective_sec):
                done_falls.add((top_pos, low_pos))
                end_index = fall_end_index                               # last reading at the lowest point
                core_start = int(plateau_last[top_pos])                  # last reading at the top
                # Start a short stretch BEFORE the fall so the top value is inside the box
                # (never earlier than the start of the top plateau itself).
                start_index = max(int(plateau_first[top_pos]), core_start - leadin_samples)
                events.append(
                    {
                        "start_index": int(start_index),
                        "end_index": end_index,
                        "deep_start_sec": float(time_arr[max(int(candidate_start), int(plateau_first[top_pos]))]),
                        "start_sec": float(time_arr[start_index]),
                        "end_sec": float(time_arr[end_index]),
                        "duration_sec": float(time_arr[end_index] - time_arr[start_index] + sample_dt),
                        "baseline_spo2": top,
                        "nadir_sec": float(time_arr[int(plateau_first[low_pos])]),
                        "nadir_spo2": nadir,
                        "drop_percent": float(measured_drop),
                        "threshold_percent": float(drop_percent),
                    }
                )
            top_pos = next_top

    events.sort(key=lambda item: item["start_sec"])
    return events


# ---------------------------------------------------------------------------
# PSG-style desaturation post-processing (AASM + Noxturnal/Profusion/ABOSA)
# One SpO2 drop is one event. A short SpO2/Pulse=0 artifact does not split it.
# Single source of truth: the dashboard chart, the report desaturation index
# and the ODI all count the events returned by detect_scored_desaturations().
# ---------------------------------------------------------------------------
DESAT_SPO2_VALID_RANGE = (50.0, 100.0)
DESAT_ARTIFACT_BRIDGE_SEC = 10.0
DESAT_RECOVERY_RISE = 2.0
DESAT_MAX_FALL_RATE = 4.0
DESAT_MAX_DURATION_SEC = 180.0

def _desat_valid_mask(values):
    values = np.asarray(values, dtype=float)
    low, high = DESAT_SPO2_VALID_RANGE
    return np.isfinite(values) & (values >= low) & (values <= high)


def _desat_index(times, seconds):
    return int(np.searchsorted(times, float(seconds), side="left"))


def merge_split_desaturations(
    desaturations,
    times,
    spo2,
    max_gap_sec=DESAT_ARTIFACT_BRIDGE_SEC,
    recovery_rise=DESAT_RECOVERY_RISE,
):
    """Merge adjacent desaturations when SpO2 did not recover between them."""
    if not desaturations:
        return []

    times = np.asarray(times, dtype=float)
    spo2 = np.asarray(spo2, dtype=float)
    items = sorted(
        (dict(desaturation) for desaturation in desaturations),
        key=lambda desaturation: float(desaturation["start_sec"]),
    )
    merged = [items[0]]

    for next_desaturation in items[1:]:
        current = merged[-1]
        gap = float(next_desaturation["start_sec"]) - float(current["end_sec"])
        start_index = _desat_index(times, current["end_sec"])
        end_index = min(
            len(spo2),
            _desat_index(times, next_desaturation["start_sec"]) + 1,
        )
        gap_values = spo2[start_index:end_index]
        gap_values = gap_values[_desat_valid_mask(gap_values)]

        try:
            current_nadir = float(current.get("nadir_spo2"))
        except (TypeError, ValueError):
            current_nadir = float("nan")

        no_recovery = (
            gap_values.size == 0
            or not np.isfinite(current_nadir)
            or float(gap_values.max()) < current_nadir + float(recovery_rise)
        )
        if gap <= float(max_gap_sec) and no_recovery:
            current["end_sec"] = max(
                float(current["end_sec"]),
                float(next_desaturation["end_sec"]),
            )
            try:
                next_nadir = float(next_desaturation.get("nadir_spo2"))
            except (TypeError, ValueError):
                next_nadir = current_nadir
            nadirs = [
                value
                for value in (current_nadir, next_nadir)
                if np.isfinite(value)
            ]
            if nadirs:
                current["nadir_spo2"] = min(nadirs)
                try:
                    current["drop_percent"] = (
                        float(current.get("baseline_spo2")) - current["nadir_spo2"]
                    )
                except (TypeError, ValueError):
                    pass
            current["duration_sec"] = (
                current["end_sec"] - float(current["start_sec"])
            )
            current["merged_parts"] = int(current.get("merged_parts", 1)) + 1
        else:
            merged.append(next_desaturation)

    return merged


def flag_desat_quality(
    desaturations,
    times,
    spo2,
    max_fall_rate=DESAT_MAX_FALL_RATE,
    max_duration_sec=DESAT_MAX_DURATION_SEC,
):
    """Flag unusually fast (>4%/s) or unusually long desaturations for review."""
    times = np.asarray(times, dtype=float)
    spo2 = np.asarray(spo2, dtype=float)

    for desaturation in desaturations:
        start_index = _desat_index(times, float(desaturation["start_sec"]) - 5.0)
        end_index = min(
            len(spo2),
            _desat_index(times, desaturation["end_sec"]) + 1,
        )
        segment = spo2[start_index:end_index]
        segment_times = times[start_index:end_index]
        valid_indices = np.flatnonzero(_desat_valid_mask(segment))
        flags = []

        if valid_indices.size >= 2:
            inside = valid_indices[
                segment_times[valid_indices] >= float(desaturation["start_sec"])
            ]
            nadir_index = (
                inside[np.argmin(segment[inside])]
                if inside.size
                else valid_indices[-1]
            )
            before = valid_indices[valid_indices < nadir_index]
            if before.size:
                peak_value = segment[before].max()
                fall_start = before[segment[before] >= peak_value].max()
                fall_seconds = max(
                    float(segment_times[nadir_index] - segment_times[fall_start]),
                    1e-3,
                )
                fall_rate = (
                    float(segment[fall_start] - segment[nadir_index]) / fall_seconds
                )
                desaturation["fall_rate_pct_per_sec"] = round(fall_rate, 2)
                if fall_rate > float(max_fall_rate):
                    flags.append("fall_rate_too_fast")

        if (
            float(desaturation["end_sec"]) - float(desaturation["start_sec"])
            > float(max_duration_sec)
        ):
            flags.append("too_long")

        desaturation["quality_flags"] = flags
        desaturation["needs_review"] = bool(flags)

    return desaturations


def detect_scored_desaturations(
    time_sec: np.ndarray,
    spo2: np.ndarray,
    drop_percent: float | None = None,
) -> list[dict[str, Any]]:
    """Desaturations exactly as shown on the dashboard: detected, merged, flagged."""
    events = detect_desaturations(time_sec, spo2, drop_percent=drop_percent)
    if not events:
        return []
    times = np.asarray(time_sec, dtype=float).reshape(-1)
    values = np.asarray(spo2, dtype=float).reshape(-1)
    count = min(times.size, values.size)
    times, values = times[:count], values[:count]
    merged = merge_split_desaturations(events, times, values)
    return flag_desat_quality(merged, times, values)


def _finalize_label(rule_label: str, ai_label: str | None, ai_confidence: float | None) -> str:
    if ai_label is None or ai_confidence is None:
        return rule_label
    if rule_label == "NO_EVENT":
        return rule_label
    if rule_label in {"OSA", "CSA", "MSA", "APNEA", "HYPOPNEA"}:
        return rule_label
    if ai_label == rule_label and ai_confidence >= 0.40:
        return ai_label
    if ai_confidence >= 0.75:
        return ai_label
    return rule_label


def detect_apnea_events_from_dataframe(
    signal_df: pd.DataFrame,
    output_dir: str | Path | None = None,
    enable_ai: bool = False,
) -> dict[str, Any]:
    signal_df = signal_df.copy()
    # Preserve the unenhanced airflow for the periodicity-loss test.
    unenhanced_airflow = (
        signal_df["airflow"].to_numpy(dtype=float).copy()
        if "airflow" in signal_df.columns else None
    )
    airflow_enhancement_applied = False
    if (
        (enhance_airflow_shared is not None or enhance_airflow_for_graph_and_detection is not None)
        and "airflow" in signal_df.columns
    ):
        frame_fs = estimate_sample_rate_hz(signal_df)
        enhanced_airflow = _enhance_airflow(signal_df["airflow"].to_numpy(dtype=float), frame_fs)
        if enhanced_airflow is not None:
            signal_df["airflow"] = enhanced_airflow
            airflow_enhancement_applied = True

    processed_df, preprocess_meta = preprocess_signals(signal_df)

    raw_time_sec = signal_df["time_sec"].to_numpy(dtype=float)
    raw_airflow = signal_df["airflow"].to_numpy(dtype=float)

    time_sec = signal_df["time_sec"].to_numpy(dtype=float)
    airflow = signal_df["airflow"].to_numpy(dtype=float)
    spo2 = signal_df["spo2"].to_numpy(dtype=float)
    pulse = signal_df["pulse"].to_numpy(dtype=float) if "pulse" in signal_df.columns else None
    # 70, not 50: pulse oximeters are only validated down to about 70%, and
    # report_metrics_calculator already rejects below 70. Two different floors
    # meant the dashboard scored 16 desaturations where the report scored 14.
    spo2 = np.where(~np.isfinite(spo2) | (spo2 < 70.0) | (spo2 > 100.0), np.nan, spo2)
    # Airflow-derived snoring is bipolar; detection uses its intensity.
    snoring = np.abs(signal_df["snoring"].to_numpy(dtype=float))
    body_movement = signal_df["body_movement"].to_numpy(dtype=float)
    thorax = signal_df["thorax"].to_numpy(dtype=float) if "thorax" in signal_df.columns else None
    abdomen = signal_df["abdomen"].to_numpy(dtype=float) if "abdomen" in signal_df.columns else None

    estimated_fs = estimate_sample_rate_hz(signal_df)
    sample_dt = 1.0 / estimated_fs if estimated_fs else 0.1

    airflow_not_connected = False
    raw_airflow_median_amplitude = None
    if unenhanced_airflow is not None and len(unenhanced_airflow) > 0:
        _raw_amp = _continuous_breath_amplitude(unenhanced_airflow, estimated_fs)
        _raw_amp = _raw_amp[np.isfinite(_raw_amp)]
        if _raw_amp.size:
            # 90th percentile, NOT the median: a cannula that falls out for half the night must not
            # wipe out the events of the part that was connected.
            raw_airflow_median_amplitude = float(np.percentile(_raw_amp, 90))
            airflow_not_connected = raw_airflow_median_amplitude < AIRFLOW_MIN_VALID_AMPLITUDE_COUNTS

    thorax_not_connected = False
    thorax_raw_swing = None
    if thorax is not None and len(thorax) > 0:
        thorax_raw_swing = _robust_swing_counts(thorax, estimated_fs)
        if thorax_raw_swing is not None and thorax_raw_swing < THORAX_MIN_VALID_SWING_COUNTS:
            thorax_not_connected = True
            # No belt: treat as "no effort channel" so OSA/CSA/MSA is never decided from ADC noise.
            thorax = None

    peak_window_points = max(1, int(round(estimated_fs * CANDIDATE_WINDOW_SEC)))

    # A centrally edge-trimmed upload already starts at stable data. Do not
    # apply the detector's legacy warm-up skip a second time.
    edge_trim_start_sec = float(signal_df.attrs.get("edge_trim_start_sec", 0.0))
    skip_sec = 0.0 if edge_trim_start_sec > 0.0 else SKIP_MINUTES * 60.0
    baseline_mask = raw_time_sec >= skip_sec
    baseline_airflow_window = raw_airflow[baseline_mask]
    if len(baseline_airflow_window) == 0:
        raise ValueError("Baseline airflow window is empty. Recording is too short.")

    hourly_peak_baselines = compute_hourly_peak_baselines(
        time_sec=raw_time_sec,
        airflow=raw_airflow,
        skip_sec=skip_sec,
    )
    if not hourly_peak_baselines:
        raise ValueError("Hourly baseline windows are empty. Recording is too short after skip period.")

    hourly_peak_values = [float(item["peak_value"]) for item in hourly_peak_baselines]
    baseline_airflow_reference = float(hourly_peak_values[0])
    baseline_occurrence = int(sum(int(item["peak_occurrence"]) for item in hourly_peak_baselines))
    baseline_occurrence_duration_sec = (
        float(baseline_occurrence / estimated_fs) if estimated_fs and baseline_occurrence > 0 else 0.0
    )
    baseline_peak_first_time = next(
        (item["peak_first_time_sec"] for item in hourly_peak_baselines if item["peak_first_time_sec"] is not None),
        None,
    )
    baseline_peak_last_time = next(
        (
            item["peak_last_time_sec"]
            for item in reversed(hourly_peak_baselines)
            if item["peak_last_time_sec"] is not None
        ),
        None,
    )
    stable_min_airflow, stable_min_occurrence = stable_min_from_occurrence_band(
        baseline_airflow_window,
        target_occurrence=BASELINE_TARGET_OCCURRENCE,
        tolerance=BASELINE_OCCURRENCE_TOLERANCE,
    )
    airflow_reduction_range = float(baseline_airflow_reference - stable_min_airflow)
    if airflow_reduction_range <= 0:
        airflow_reduction_range = float(baseline_airflow_reference) if baseline_airflow_reference else 1.0
    baseline_airflow_amplitude = _robust_signal_amplitude(baseline_airflow_window)
    if baseline_airflow_amplitude <= 0:
        baseline_airflow_amplitude = airflow_reduction_range
    effort_baseline = _compute_effort_baseline(thorax, abdomen, baseline_mask, estimated_fs)
    _noise_counts = max(
        _effort_belt_noise_floor(thorax, estimated_fs, baseline_mask) if thorax is not None else 0.0,
        _effort_belt_noise_floor(abdomen, estimated_fs, baseline_mask) if abdomen is not None else 0.0,
    )
    globals()["_EFFORT_NOISE_COUNTS"] = float(_noise_counts)
    effort_classifiable = False
    if effort_baseline is not None:
        _belt_amp = effort_baseline[0] if effort_baseline[0] > 0 else effort_baseline[1]
        _snr = (_belt_amp / _noise_counts) if _noise_counts > 0 else float("inf")
        # OSA / CSA typing uses observed effort movement only. Do not suppress
        # labels on a recording-wide SNR or effort-amplitude-ratio threshold.
        effort_classifiable = True
        print(
            f"Effort belt: normal breath {_belt_amp:.1f} counts, noise floor {_noise_counts:.1f} counts "
            f"-> SNR {_snr:.1f} "
            + "(apnea type is classified from observed effort movement)"
        )
    thorax_typical_breath = 0.0
    if thorax is not None and len(thorax) == len(time_sec):
        thorax_typical_breath = float(
            np.nanmedian(_continuous_breath_amplitude(thorax, estimated_fs, 5.0))
        )

    apnea_threshold = baseline_airflow_reference * (1.0 - AASM_APNEA_DROP_PERCENT / 100.0)
    hypopnea_threshold = baseline_airflow_reference * (1.0 - AASM_HYPOPNEA_DROP_PERCENT / 100.0)

    analysis_mask = time_sec >= skip_sec
    analysis_time = time_sec[analysis_mask]
    analysis_airflow = airflow[analysis_mask]
    global_indices = np.where(analysis_mask)[0]

    # ------------------------------------------------------------------
    # AASM amplitude engine: peak-to-trough amplitude per sample (immune to
    # DC offset / sensor drift) + rolling 120 s pre-window baseline.
    # The hourly baselines above are kept for reports only.
    # ------------------------------------------------------------------
    amplitude_all = _continuous_breath_amplitude(airflow, estimated_fs)
    baseline_exclude_mask = _movement_burst_mask(
        body_movement, estimated_fs, len(amplitude_all),
    )
    rolling_baseline_all = _rolling_aasm_baseline(
        amplitude_all, estimated_fs, exclude_mask=baseline_exclude_mask,
    )
    # Do not infer cannula-off periods from floating thorax noise when the
    # recording has no usable airflow channel overall. SpO2-only studies can
    # contain movement in the unused effort channel, which otherwise looks
    # like continued breathing effort beside a disconnected airflow sensor.
    if airflow_not_connected:
        sensor_off_segments = []
        periodicity_loss_segments = []
    else:
        sensor_off_segments = detect_sensor_off_segments(
            airflow=airflow,
            thorax=thorax,
            fs=estimated_fs,
            time_sec=time_sec,
        )
        periodicity_loss_segments = detect_periodicity_loss_segments(
            airflow=unenhanced_airflow if unenhanced_airflow is not None else airflow,
            thorax=thorax,
            fs=estimated_fs,
            time_sec=time_sec,
        )
    for segment in periodicity_loss_segments:
        print(
            f"Cannula-out suspected {segment['start_sec']:.0f}s-{segment['end_sec']:.0f}s "
            f"({segment['duration_sec']:.0f}s): airflow has no breathing rhythm, belt does"
        )
    sensor_off_segments = _merge_sensor_off_lists(
        sensor_off_segments, periodicity_loss_segments
    )

    # Patient-level typical breathing reference for the absolute sanity gate.
    reference_source = np.asarray(amplitude_all, dtype=float).copy()
    reference_source[~analysis_mask] = np.nan
    finite_amp = reference_source[np.isfinite(reference_source)]
    amp_p90 = float(np.nanpercentile(finite_amp, 90)) if finite_amp.size else 0.0
    reference_source[amplitude_all < NIGHT_REFERENCE_FLAT_RATIO * amp_p90] = np.nan
    for segment in sensor_off_segments:
        dead = (time_sec >= float(segment["start_sec"])) & (
            time_sec <= float(segment["end_sec"])
        )
        reference_source[dead] = np.nan
    night_median_amplitude = (
        float(np.nanmedian(reference_source))
        if np.any(np.isfinite(reference_source))
        else 0.0
    )
    rolling_reference = (
        pd.Series(reference_source)
        .rolling(
            window=max(1, int(round(estimated_fs * NIGHT_REFERENCE_WINDOW_SEC))),
            center=True,
            min_periods=max(1, int(round(estimated_fs * NIGHT_REFERENCE_MIN_SEC))),
        )
        .median()
        .to_numpy(dtype=float)
    )
    rolling_reference = np.where(
        np.isfinite(rolling_reference), rolling_reference, night_median_amplitude
    )
    valid_fraction = (
        pd.Series(np.isfinite(reference_source).astype(float))
        .rolling(
            window=max(1, int(round(estimated_fs * NIGHT_REFERENCE_WINDOW_SEC))),
            center=True,
            min_periods=1,
        )
        .mean()
        .to_numpy(dtype=float)
    )
    rolling_reference = np.where(
        valid_fraction >= NIGHT_REFERENCE_MIN_COVERAGE,
        rolling_reference,
        night_median_amplitude,
    )
    night_reference_all = np.maximum(rolling_reference, 0.5 * night_median_amplitude)
    print(
        f"Typical breathing amplitude (night median, flat excluded): "
        f"{night_median_amplitude:.1f}"
    )

    analysis_amplitude = amplitude_all[analysis_mask]
    analysis_window_baseline = rolling_baseline_all[analysis_mask]
    if len(analysis_window_baseline) != len(analysis_time) or (
        not airflow_not_connected and not np.any(analysis_window_baseline > 0)
    ):
        raise ValueError("Rolling amplitude baseline failed for analysis window.")

    amplitude_short = _continuous_breath_amplitude(airflow, estimated_fs, APNEA_CORE_WINDOW_SEC)
    analysis_drop_short = (
        1.0 - (amplitude_short[analysis_mask] / np.maximum(analysis_window_baseline, 1e-9))
    ) * 100.0
    analysis_drop_short = np.clip(np.nan_to_num(analysis_drop_short, nan=0.0), 0.0, 100.0)

    analysis_drop_percent = (
        1.0 - (analysis_amplitude / np.maximum(analysis_window_baseline, 1e-9))
    ) * 100.0
    analysis_drop_percent = np.clip(np.nan_to_num(analysis_drop_percent, nan=0.0), 0.0, 100.0)

    spo2_usable = bool(np.any(np.isfinite(spo2)))
    # Score desaturations independently (AASM reports these as ODI) so they can
    # be drawn on the SpO2 channel and linked to the event they belong to.
    desaturations = detect_desaturations(time_sec, spo2) if spo2_usable else []

    body_position = (
        signal_df["body_position"].to_numpy(dtype=float)
        if "body_position" in signal_df.columns else None
    )
    snore_spread_all = _snore_spread(snoring, estimated_fs)
    snore_informative, snore_active_fraction = _snore_channel_informative(
        snore_spread_all, analysis_mask
    )
    print(
        f"Snore channel active {snore_active_fraction * 100:.0f}% of the night -> "
        f"{'informative' if snore_informative else 'continuous noise, not weighted'}"
    )
    review_candidates: list[dict[str, Any]] = []
    movement_channel_active = bool(
        body_movement is not None
        and np.any(np.nan_to_num(body_movement, nan=0.0) != 0)
    )

    def _secondary_evidence(start_index, end_index, core_start_index, core_end_index):
        pulse_info = _pulse_response(pulse, time_sec, start_index, end_index)
        snore_info = _snore_context(snore_spread_all, time_sec, start_index, end_index)
        movement_info = _movement_overlap(
            body_movement, body_position, time_sec, start_index, end_index,
            movement_channel_active=movement_channel_active,
        )
        link_end = float(time_sec[end_index]) + DESAT_LINK_WINDOW_SEC
        link_left = int(np.searchsorted(time_sec, float(time_sec[start_index]), side="left"))
        link_right = int(np.searchsorted(time_sec, link_end, side="right"))
        link_spo2 = spo2[link_left:link_right]
        spo2_missing = (
            not spo2_usable
            or float(np.mean(np.isfinite(link_spo2))) < 0.5
            if link_spo2.size else True
        )
        spo2_dropout_sec = 0.0
        if spo2_usable and link_spo2.size:
            spo2_dropout_sec = float(
                np.sum(~np.isfinite(link_spo2)) / max(float(estimated_fs), 1e-9)
            )
        mid = (core_start_index + core_end_index) // 2
        return {
            "pulse_response": pulse_info,
            "snore_context": snore_info,
            "snore_informative": bool(snore_informative),
            "movement": movement_info,
            "spo2_missing": bool(spo2_missing),
            "spo2_dropout_sec": float(spo2_dropout_sec),
            "signal_coverage": float(valid_fraction[mid]) if 0 <= mid < len(valid_fraction) else None,
        }

    def _effort_summary_for(label, start_index, end_index):
        if effort_baseline is None:
            return {}
        thorax_baseline_amp, abdomen_baseline_amp = effort_baseline
        thorax_event = thorax[start_index:end_index + 1] if thorax is not None else None
        abdomen_event = abdomen[start_index:end_index + 1] if abdomen is not None else None
        whole_ratio = _effort_ratios(
            thorax_event, abdomen_event, thorax_baseline_amp, abdomen_baseline_amp, estimated_fs
        )
        breaths = max(
            _effort_breath_rate(thorax_event, thorax_baseline_amp, estimated_fs),
            _effort_breath_rate(abdomen_event, abdomen_baseline_amp, estimated_fs),
        )
        trend = _effort_trend(
            thorax_event, abdomen_event, thorax_baseline_amp, abdomen_baseline_amp, estimated_fs
        )
        if label == "CSA":
            gone, silent = whole_ratio < CENTRAL_APNEA_AMPLITUDE_CONFIRM_RATIO, breaths < EFFORT_MIN_BREATH_RATE_PER_MIN
            agreement = 1.0 if gone and silent else 0.7 if gone or silent else 0.4
        elif label == "OSA":
            agreement = 1.0 if breaths >= EFFORT_MIN_BREATH_RATE_PER_MIN else 0.8 if whole_ratio >= CENTRAL_APNEA_EFFORT_THRESHOLD else 0.6 if whole_ratio >= OBSTRUCTIVE_APNEA_EFFORT_THRESHOLD else 0.3
        else:
            agreement = 0.7 if breaths >= EFFORT_MIN_BREATH_RATE_PER_MIN else 0.5
        return {
            "whole_ratio": float(whole_ratio), "breaths_per_min": float(breaths),
            "trend": str(trend["shape"]), "trend_ratio": trend["ratio"],
            "agreement": float(agreement),
        }

    label_specs = [
        (
            "HYPOPNEA",
            lambda x: (x >= AASM_HYPOPNEA_DROP_PERCENT) & (x < AASM_APNEA_DROP_PERCENT),
            CORE_MIN_SEC,
        ),
        (
            # Apnea needs the >=90% short-window drop itself to last >=10 s.
            "APNEA_CANDIDATE",
            lambda x: x >= AASM_APNEA_DROP_PERCENT,
            CORE_MIN_SEC,
        ),
    ]

    model = None
    class_names: list[str] = []
    model_meta: dict[str, Any] = {}
    if enable_ai:
        try:
            model, class_names, model_meta = load_cnn_model_bundle()
        except Exception:
            model = None
            class_names = []
            model_meta = {"ai_disabled_reason": "CNN bundle could not be loaded."}

    event_output_dir = Path(output_dir or DEFAULT_OUTPUT_DIR) / "rule_ai_event_images"
    event_output_dir.mkdir(parents=True, exist_ok=True)

    preliminary_events: list[dict[str, Any]] = []
    raw_segment_count = 0

    for expected_label, label_mask_fn, label_min_sec in label_specs:
        drop_trace = analysis_drop_short if expected_label == "APNEA_CANDIDATE" else analysis_drop_percent
        label_mask = label_mask_fn(drop_trace)
        # APNEA: the >=90% core itself must last >=10 s. HYPOPNEA: a
        # short core is allowed because the 30% boundary expansion below
        # defines the true event extent, then the 10 s rule is applied.
        label_segments = _segment_mask(label_mask, analysis_time, label_min_sec)
        raw_segment_count += len(label_segments)

        for core_start, core_end, _core_duration_sec in label_segments:
            if expected_label == "APNEA_CANDIDATE":
                # This core was found directly on the 1 s amplitude trace.
                core_duration_sec = float(
                    analysis_time[core_end] - analysis_time[core_start] + sample_dt
                )
                if core_duration_sec < MIN_EVENT_SEC:
                    continue
                # An apnea's duration IS the >=90% stretch. Do NOT widen
                # it out to the 30% hypopnea boundary, or the box swallows the
                # normal-looking ramp breaths on either side.
                local_start, local_end = core_start, core_end
                # Flat stretch next to the >=90% core (1 s swing < 15% of baseline) belongs to the apnea;
                # the 5 s amplitude window leaves part of it outside. A real breath stops the walk.
                local_start, local_end = _extend_boundary_through_flat(
                    local_start,
                    local_end,
                    analysis_airflow,
                    float(analysis_window_baseline[core_start]),
                    estimated_fs,
                    analysis_time,
                    breath_present_ratio=0.15,
                )
            else:
                # Hypopnea: the event runs as long as the >=30% drop holds.
                local_start, local_end = _expand_segment_to_drop_extent(
                    core_start,
                    core_end,
                    analysis_drop_percent,
                    analysis_time,
                )
                # If expansion reaches the 120 s cap, score the tightly
                # detected core instead of losing the whole event to the cap.
                capped_duration = float(
                    analysis_time[local_end] - analysis_time[local_start] + sample_dt
                )
                if capped_duration >= MAX_EVENT_SEC:
                    local_start, local_end = core_start, core_end
                local_start, local_end = _extend_boundary_through_flat(
                    local_start,
                    local_end,
                    analysis_airflow,
                    float(analysis_window_baseline[local_start]),
                    estimated_fs,
                    analysis_time,
                    breath_present_ratio=0.15,
                )

            duration_sec = float(
                analysis_time[local_end] - analysis_time[local_start] + sample_dt
            )
            if duration_sec < MIN_EVENT_SEC:
                continue

            start_index = int(global_indices[local_start])
            end_index = int(global_indices[local_end])
            core_start_index = int(global_indices[core_start])
            core_end_index = int(global_indices[core_end])

            event_airflow = airflow[start_index:end_index + 1]
            event_spo2 = spo2[start_index:end_index + 1]
            event_snoring = snoring[start_index:end_index + 1]
            event_movement = body_movement[start_index:end_index + 1]

            # Severity is measured from the core, not the expanded window.
            # Expanded ramps can include higher values that reduce the drop
            # percentage and cause CSA to drift into HSA incorrectly.
            core_airflow = airflow[core_start_index:core_end_index + 1]
            event_window_baseline = analysis_window_baseline[core_start:core_end + 1]
            hourly_fallback_baseline = (
                float(np.nanmean(event_window_baseline))
                if len(event_window_baseline) > 0
                else float(baseline_airflow_reference)
            )

            # AASM baseline: breathing AMPLITUDE of the 2 minutes before event
            # onset (rolling_baseline_all already encodes mean-if-stable /
            # largest-breaths-if-unstable). Taken AT event start so the event
            # itself never contaminates its own baseline.
            event_baseline_airflow = float(rolling_baseline_all[start_index])
            if event_baseline_airflow <= 0:
                event_baseline_airflow = float(hourly_fallback_baseline)

            event_min_airflow = float(np.nanmin(core_airflow))
            event_mean_airflow = float(np.nanmean(core_airflow))
            event_peak_airflow = float(np.nanmax(core_airflow))
            core_amplitude_source = amplitude_short if expected_label == "APNEA_CANDIDATE" else amplitude_all
            core_amplitude = core_amplitude_source[core_start_index:core_end_index + 1]
            event_airflow_amplitude = (
                float(np.nanmedian(core_amplitude))
                if len(core_amplitude) > 0
                else _robust_signal_amplitude(core_airflow)
            )
            airflow_amplitude_ratio = (
                event_airflow_amplitude / event_baseline_airflow
                if event_baseline_airflow
                else 0.0
            )
            event_reference_amplitude = float(
                np.nanmedian(night_reference_all[core_start_index:core_end_index + 1])
            )
            night_amplitude_ratio = (
                event_airflow_amplitude / event_reference_amplitude
                if event_reference_amplitude > 0
                else 0.0
            )
            effort_corroborated = False
            core_effort_ratio = None
            if effort_baseline is not None:
                thorax_baseline_amp, abdomen_baseline_amp = effort_baseline
                core_thorax = thorax[core_start_index:core_end_index + 1] if thorax is not None else None
                core_abdomen = abdomen[core_start_index:core_end_index + 1] if abdomen is not None else None
                core_effort_state = _effort_state(
                    core_thorax,
                    core_abdomen,
                    thorax_baseline_amp,
                    abdomen_baseline_amp,
                    estimated_fs,
                )
                effort_corroborated = core_effort_state != "present"
                core_effort_ratio = float(
                    _effort_ratios(
                        core_thorax, core_abdomen,
                        thorax_baseline_amp, abdomen_baseline_amp, estimated_fs,
                    )
                )

            # AASM drop%%: how far the breathing amplitude fell vs baseline
            # amplitude (NOT raw peak values -- those break on offset sensors).
            drop_ratio = 1.0 - airflow_amplitude_ratio
            drop_ratio = float(np.clip(drop_ratio, 0.0, 1.0))
            drop_percent = drop_ratio * 100.0

            # Attach the scored desaturation whose NADIR sits closest after this
            # event. SpO2 falls with a circulation delay, so the nadir almost
            # always lands after the event is over. Nearest -- not deepest --
            # or one big dip gets claimed by every nearby event.
            linked_desat = None
            best_gap = None
            for candidate in desaturations:
                nadir_sec = float(candidate["nadir_sec"])
                if not (
                    time_sec[start_index]
                    <= nadir_sec
                    <= time_sec[end_index] + DESAT_LINK_WINDOW_SEC
                ):
                    continue
                gap = abs(nadir_sec - time_sec[end_index])
                if best_gap is None or gap < best_gap:
                    best_gap = gap
                    linked_desat = candidate

            # The SCORED desaturation is the single source of truth. The old
            # max-minus-min sweep over a 60 s window could span a slow drift or
            # two unrelated plateaus and report a "drop" where no desaturation
            # was ever scored -- confirming hypopneas that have no dip to point
            # at. When SpO2 is usable, no linked desaturation means 0%.
            if not spo2_usable:
                spo2_drop = 0.0
                spo2_measurable = False
            elif linked_desat is not None:
                spo2_drop = float(linked_desat["drop_percent"])
                spo2_measurable = True
            else:
                spo2_drop = 0.0
                spo2_measurable = True

            snoring_mean = float(np.nanmean(event_snoring))
            movement_mean = float(np.nanmean(event_movement))
            airflow_std = float(np.nanstd(core_airflow))
            variability_score = airflow_std / event_baseline_airflow if event_baseline_airflow else 0.0

            detected_rule_label = classify_rule_event(
                drop_ratio=drop_ratio,
                spo2_drop=spo2_drop,
                snoring_mean=snoring_mean,
                movement_mean=movement_mean,
                variability_score=variability_score,
                duration_sec=float(duration_sec),
                airflow_amplitude=float(event_airflow_amplitude),
                airflow_amplitude_ratio=float(airflow_amplitude_ratio),
                spo2_usable=spo2_usable and spo2_measurable,
            )
            promoted = False
            airflow_unreliable = bool(
                event_reference_amplitude > 0
                and event_baseline_airflow
                < DEGRADED_BASELINE_NIGHT_RATIO * event_reference_amplitude
            )
            secondary = _secondary_evidence(
                start_index, end_index, core_start_index, core_end_index
            )
            candidate_record = {
                "start_index": start_index,
                "end_index": end_index,
                "start_sec": float(time_sec[start_index]),
                "end_sec": float(time_sec[end_index]),
                "duration_sec": float(duration_sec),
                "baseline_airflow": float(event_baseline_airflow),
                "event_min_airflow": event_min_airflow,
                "event_mean_airflow": event_mean_airflow,
                "event_peak_airflow": event_peak_airflow,
                "event_airflow_amplitude": float(event_airflow_amplitude),
                "airflow_amplitude_ratio": float(airflow_amplitude_ratio),
                "airflow_drop_percent": float(drop_percent),
                "night_reference_amplitude": float(event_reference_amplitude),
                "night_amplitude_ratio": float(night_amplitude_ratio),
                "effort_corroborated": bool(effort_corroborated),
                "core_effort_ratio": core_effort_ratio,
                "spo2_drop": spo2_drop,
                "promoted_from_hypopnea": bool(promoted),
                "snoring_mean": snoring_mean,
                "movement_mean": movement_mean,
                "variability_score": float(variability_score),
                "spo2_confirmed": bool(
                    spo2_usable and spo2_measurable
                    and spo2_drop >= AASM_HYPOPNEA_SPO2_DESAT_MIN
                ),
                "desat_nadir_sec": float(linked_desat["nadir_sec"]) if linked_desat else None,
                "desat_nadir_spo2": float(linked_desat["nadir_spo2"]) if linked_desat else None,
                "desat_baseline_spo2": float(linked_desat["baseline_spo2"]) if linked_desat else None,
                "desat_start_sec": float(linked_desat.get("deep_start_sec", linked_desat["start_sec"])) if linked_desat else None,
                **secondary,
            }
            if airflow_unreliable and detected_rule_label != "NO_EVENT":
                already_queued = any(
                    min(float(item["end_sec"]), candidate_record["end_sec"])
                    - max(float(item["start_sec"]), candidate_record["start_sec"])
                    > 0.5 * float(duration_sec)
                    for item in review_candidates
                )
                if already_queued:
                    continue
                candidate_record["rule_label"] = (
                    "HYPOPNEA" if detected_rule_label == "HYPOPNEA" else "APNEA"
                )
                candidate_record["airflow_unreliable"] = True
                candidate_record["review_reason"] = (
                    f"{drop_percent:.0f}% drop for {float(duration_sec):.0f}s, but the airflow "
                    f"baseline before it was only {event_baseline_airflow:.1f} = "
                    f"{event_baseline_airflow / event_reference_amplitude * 100:.0f}% of this "
                    f"patient's typical breathing ({event_reference_amplitude:.0f}) -- cannula "
                    "loose/displaced, airflow cannot score this; check belt + SpO2 manually"
                )
                review_candidates.append(candidate_record)
                print(
                    f"Review {time_sec[start_index]:.0f}s-{time_sec[end_index]:.0f}s: airflow "
                    f"baseline {event_baseline_airflow:.1f} is at noise level "
                    f"({event_baseline_airflow / event_reference_amplitude * 100:.0f}% of typical); "
                    "not scored automatically"
                )
                continue
            if detected_rule_label == "NO_EVENT":
                spo2_dropout_hit = (
                    secondary["spo2_dropout_sec"] >= SPO2_DROPOUT_MIN_SEC
                )
                if (
                    expected_label == "HYPOPNEA"
                    and drop_percent >= AASM_HYPOPNEA_DROP_PERCENT
                    and (secondary["spo2_missing"] or spo2_dropout_hit)
                    and (float(secondary["pulse_response"].get("rise_bpm") or 0.0) >= PULSE_RISE_AROUSAL_BPM
                         or drop_percent >= REVIEW_HYPOPNEA_MIN_DROP_PERCENT)
                ):
                    candidate_record["rule_label"] = "HYPOPNEA"
                    candidate_record["review_reason"] = (
                        "hypopnea-range drop but SpO2 was missing"
                        if secondary["spo2_missing"]
                        else (
                            "hypopnea-range drop but SpO2 probe had no signal for "
                            f"{secondary['spo2_dropout_sec']:.0f}s in/after the event"
                        )
                    )
                    review_candidates.append(candidate_record)
                elif (
                    expected_label == "HYPOPNEA"
                    and not airflow_unreliable
                    and (
                        drop_percent >= REVIEW_HYPOPNEA_MIN_DROP_PERCENT
                        or (
                            drop_percent >= AASM_HYPOPNEA_DROP_PERCENT
                            and _raw_spo2_dip(
                                time_sec, spo2,
                                float(time_sec[start_index]),
                                float(time_sec[end_index]),
                            ) >= NEAR_MISS_DESAT_MIN_MODERATE_DROP
                        )
                    )
                    and not any(
                        min(float(item["end_sec"]), float(time_sec[end_index]))
                        - max(float(item["start_sec"]), float(time_sec[start_index]))
                        > 0.5 * float(duration_sec)
                        for item in review_candidates
                    )
                    and spo2_usable and spo2_measurable
                    and spo2_drop < AASM_HYPOPNEA_SPO2_DESAT_MIN
                    and _raw_spo2_dip(
                        time_sec, spo2,
                        float(time_sec[start_index]),
                        float(time_sec[end_index]),
                    ) >= NEAR_MISS_DESAT_MIN
                ):
                    spo2_drop = _raw_spo2_dip(
                        time_sec, spo2,
                        float(time_sec[start_index]),
                        float(time_sec[end_index]),
                    )
                    candidate_record["rule_label"] = "HYPOPNEA"
                    candidate_record["review_reason"] = (
                        f"{drop_percent:.0f}% airflow drop for {float(duration_sec):.0f}s, but no "
                        f">={AASM_HYPOPNEA_SPO2_DESAT_MIN:.0f}% desaturation could be scored "
                        f"against it (nearby SpO2 dip {spo2_drop:.0f} pt by min-vs-median) -- "
                        "oximeter reads every 16 s with +/-2 pt jitter; confirm manually"
                    )
                    review_candidates.append(candidate_record)
                continue

            demoted = False
            # Sanity guard: an "apnea" whose OWN amplitude is still more than
            # APNEA_MAX_NIGHT_REF_RATIO of this patient's typical breath is not a
            # real >=90% reduction -- the baseline it was compared with was too
            # high. (It used to also require `airflow_unreliable`, but those
            # events are already queued for review and `continue`d above, so the
            # guard could never run.)
            if (
                detected_rule_label == "APNEA_CANDIDATE"
                and night_amplitude_ratio > APNEA_MAX_NIGHT_REF_RATIO
            ):
                if (
                    spo2_usable
                    and spo2_measurable
                    and spo2_drop >= AASM_HYPOPNEA_SPO2_DESAT_MIN
                ):
                    detected_rule_label = "HYPOPNEA"
                    demoted = True
                else:
                    raw_dip = _raw_spo2_dip(
                        time_sec, spo2,
                        float(time_sec[start_index]),
                        float(time_sec[end_index]),
                    )
                    overlaps_review = any(
                        min(float(item["end_sec"]), float(time_sec[end_index]))
                        - max(float(item["start_sec"]), float(time_sec[start_index]))
                        > 0.5 * float(duration_sec)
                        for item in review_candidates
                    )
                    if (
                        not airflow_unreliable
                        and spo2_usable and spo2_measurable
                        and raw_dip >= NEAR_MISS_DESAT_MIN
                        and not overlaps_review
                    ):
                        candidate_record["rule_label"] = "HYPOPNEA"
                        candidate_record["review_reason"] = (
                            f"{drop_percent:.0f}% airflow drop for {float(duration_sec):.0f}s "
                            f"({night_amplitude_ratio * 100:.0f}% of typical breathing left), but no "
                            f">={AASM_HYPOPNEA_SPO2_DESAT_MIN:.0f}% desaturation could be scored "
                            f"against it (nearby SpO2 dip {raw_dip:.0f} pt by min-vs-median) -- "
                            "oximeter reads every 16 s with +/-2 pt jitter; confirm manually"
                        )
                        review_candidates.append(candidate_record)
                        print(
                            f"Review {time_sec[start_index]:.0f}s-{time_sec[end_index]:.0f}s: "
                            f"{drop_percent:.0f}% drop but SpO2 dip only {raw_dip:.0f}%"
                        )
                        continue
                    print(
                        f"Rejected apnea {time_sec[start_index]:.0f}s-"
                        f"{time_sec[end_index]:.0f}s: amplitude "
                        f"{event_airflow_amplitude:.1f} is "
                        f"{night_amplitude_ratio * 100:.0f}% of typical breathing "
                        f"({event_reference_amplitude:.1f})"
                    )
                    continue
            if detected_rule_label == "NO_EVENT":
                continue

            if detected_rule_label != expected_label and not (demoted or promoted):
                continue

            rule_label = detected_rule_label

            if rule_label == "APNEA_CANDIDATE":
                typed = "UNDETERMINED"
                if effort_baseline is not None:
                    thorax_baseline_amp, abdomen_baseline_amp = effort_baseline
                    typed = classify_apnea_effort_type(
                        thorax_event=(
                            thorax[start_index:end_index + 1] if thorax is not None else None
                        ),
                        abdomen_event=(
                            abdomen[start_index:end_index + 1] if abdomen is not None else None
                        ),
                        thorax_baseline_amp=thorax_baseline_amp,
                        abdomen_baseline_amp=abdomen_baseline_amp,
                        fs=estimated_fs,
                    )
                if effort_baseline is None or not effort_classifiable or typed == "UNDETERMINED":
                    # Fallback requested by the scoring workflow: unknown effort
                    # type is counted as OSA, with the assumption retained in metadata.
                    typed = "OSA"
                    candidate_record["apnea_type_assumed"] = True
                    print(
                        f"Apnea at {float(time_sec[start_index]):.0f}s: type cannot be decided "
                        "from effort -> scored as OSA by fallback"
                    )
                rule_label = typed

            candidate_record["rule_label"] = rule_label
            candidate_record["effort_summary"] = _effort_summary_for(
                rule_label, start_index, end_index
            )
            preliminary_events.append(candidate_record)

    filtered_events = sorted(
        preliminary_events,
        key=lambda item: (item["start_sec"], item["end_sec"], item["rule_label"]),
    )

    merged_events: list[dict[str, Any]] = []
    for event in filtered_events:
        if not merged_events:
            merged_events.append(dict(event))
            continue

        previous = merged_events[-1]
        same_label = previous["rule_label"] == event["rule_label"]
        small_gap = (event["start_sec"] - previous["end_sec"]) <= MERGE_GAP_SEC
        merged_duration = float(event["end_sec"]) - float(previous["start_sec"])

        if same_label and small_gap and merged_duration <= MAX_EVENT_SEC:
            previous["end_sec"] = max(previous["end_sec"], event["end_sec"])
            previous["end_index"] = max(previous["end_index"], event["end_index"])
            previous["duration_sec"] = previous["end_sec"] - previous["start_sec"]
            previous["event_min_airflow"] = min(previous["event_min_airflow"], event["event_min_airflow"])
            previous["event_mean_airflow"] = min(previous["event_mean_airflow"], event["event_mean_airflow"])
            previous["event_peak_airflow"] = max(previous["event_peak_airflow"], event["event_peak_airflow"])
            previous["event_airflow_amplitude"] = max(
                previous["event_airflow_amplitude"],
                event["event_airflow_amplitude"],
            )
            previous["airflow_amplitude_ratio"] = max(
                previous["airflow_amplitude_ratio"],
                event["airflow_amplitude_ratio"],
            )
            previous["airflow_drop_percent"] = max(previous["airflow_drop_percent"], event["airflow_drop_percent"])
            previous["spo2_drop"] = max(previous["spo2_drop"], event["spo2_drop"])
            previous["snoring_mean"] = max(previous["snoring_mean"], event["snoring_mean"])
            previous["movement_mean"] = max(previous["movement_mean"], event["movement_mean"])
            previous["variability_score"] = max(previous["variability_score"], event["variability_score"])
            continue

        # A qualified apnea takes the overlapping interval over a hypopnea,
        # even if their drops were measured with different window lengths.
        # Keep a non-overlapping hypopnea portion only if it lasts >=10 s.
        if event["start_sec"] < previous["end_sec"]:
            apnea_labels = {"OSA", "CSA", "MSA"}
            new_is_apnea = event["rule_label"] in apnea_labels
            previous_is_apnea = previous["rule_label"] in apnea_labels
            new_is_deeper = (
                new_is_apnea and not previous_is_apnea
                or (
                    new_is_apnea == previous_is_apnea
                    and float(event["airflow_drop_percent"])
                    > float(previous["airflow_drop_percent"])
                )
            )
            if new_is_deeper:
                kept_end = float(event["start_sec"])
                if kept_end - float(previous["start_sec"]) >= MIN_EVENT_SEC:
                    previous["end_sec"] = kept_end
                    previous["duration_sec"] = kept_end - float(previous["start_sec"])
                    merged_events.append(dict(event))
                else:
                    merged_events[-1] = dict(event)
            else:
                kept_start = float(previous["end_sec"])
                if float(event["end_sec"]) - kept_start >= MIN_EVENT_SEC:
                    trimmed = dict(event)
                    trimmed["start_sec"] = kept_start
                    trimmed["duration_sec"] = float(event["end_sec"]) - kept_start
                    merged_events.append(trimmed)
            continue

        merged_events.append(dict(event))

    # One desaturation should confirm only one event. If multiple events point
    # to the same nadir, keep the event whose end is closest to the dip onset.
    claims: dict[float, list[dict[str, Any]]] = {}
    long_events_for_review: list[dict[str, Any]] = []
    for event in merged_events:
        nadir_sec = event.get("desat_nadir_sec")
        if nadir_sec is None:
            continue
        claims.setdefault(float(nadir_sec), []).append(event)

    for nadir_sec, claimants in claims.items():
        if len(claimants) < 2:
            continue

        def _onset_gap(item: dict[str, Any]) -> float:
            onset = item.get("desat_start_sec")
            anchor = float(onset) if onset is not None else float(nadir_sec)
            return abs(anchor - float(item["end_sec"]))

        winner = min(claimants, key=_onset_gap)
        for loser in claimants:
            if loser is winner:
                continue
            loser["desat_claimed_by_sec"] = float(winner["start_sec"])
            loser["spo2_drop"] = 0.0
            loser["spo2_confirmed"] = False
            loser["desat_nadir_sec"] = None
            loser["desat_nadir_spo2"] = None
            loser["desat_baseline_spo2"] = None
            loser["desat_start_sec"] = None
            print(
                f"Desaturation at {nadir_sec:.0f}s claimed by event "
                f"{winner['start_sec']:.0f}s; event {loser['start_sec']:.0f}s "
                "loses its SpO2 confirmation"
            )

    # An HSA requires both >=30% airflow reduction and a confirmed >=3% SpO2
    # desaturation. Sensor dropout can make the event reviewable, but it can
    # never replace the mandatory desaturation or create a scored hypopnea.
    kept_events: list[dict[str, Any]] = []
    for event in merged_events:
        if (
            event["rule_label"] == "HYPOPNEA"
            and not event.get("spo2_confirmed")
        ):
            claimed_by = event.get("desat_claimed_by_sec")
            if claimed_by is not None:
                claimed_clock = (
                    f"{int(float(claimed_by) // 3600):02d}:"
                    f"{int(float(claimed_by) % 3600 // 60):02d}:"
                    f"{int(float(claimed_by) % 60):02d}"
                )
                event["review_reason"] = (
                    f"{float(event['airflow_drop_percent']):.0f}% drop for "
                    f"{float(event['duration_sec']):.0f}s, but the desaturation it "
                    f"points at is already claimed by the event at "
                    f"{claimed_clock} -- not scored, confirm manually"
                )
                review_candidates.append(event)
                print(
                    f"Review {float(event['start_sec']):.0f}s-"
                    f"{float(event['end_sec']):.0f}s: hypopnea lost its shared "
                    f"desaturation to the event at {float(claimed_by):.0f}s, "
                    "sent to review instead of being dropped"
                )
            continue
        kept_events.append(event)
    merged_events = kept_events

    for event in merged_events:
        event_start = float(event["start_sec"])
        event_end = float(event["end_sec"])
        event_duration = max(0.0, event_end - event_start)
        if event_duration <= 0:
            continue
        noise_overlap = 0.0
        for segment in periodicity_loss_segments:
            overlap = min(event_end, float(segment["end_sec"])) - max(
                event_start, float(segment["start_sec"])
            )
            noise_overlap = max(noise_overlap, overlap / event_duration)
        if noise_overlap >= SENSOR_OFF_EVENT_OVERLAP_RATIO and event["rule_label"] in _SCORED_LABELS:
            event["rule_label"] = "SENSOR_OFF"
            event["sensor_off_reason"] = (
                f"{noise_overlap * 100:.0f}% of event inside a stretch where airflow had "
                "no breathing rhythm while the effort belt did (cannula displaced/blocked)"
            )
            print(
                f"Reassigned {event_start:.0f}s-{event_end:.0f}s to SENSOR_OFF "
                "(airflow was sensor noise, not breathing)"
            )
            continue
        if event["rule_label"] in _SCORED_LABELS and (
            event_end >= float(time_sec[-1]) - RECORDING_EDGE_SEC
        ):
            event["review_reason"] = (
                f"{event_duration:.0f}s event runs into the end of the recording "
                f"({float(time_sec[-1]) - event_end:.0f}s before the file ends) -- "
                "device removal, not scored automatically"
            )
            long_events_for_review.append(event)
            print(
                f"Review {event_start:.0f}s-{event_end:.0f}s: event reaches the end of "
                "the recording, not scored automatically"
            )
            continue

        displaced_after = None
        for segment in sensor_off_segments:
            seg_start = float(segment["start_sec"])
            seg_len = float(segment["end_sec"]) - seg_start
            if (
                seg_len >= DISPLACEMENT_SEGMENT_MIN_SEC
                and 0.0 <= seg_start - event_end <= DISPLACEMENT_GAP_SEC
            ):
                displaced_after = segment
                break
        if displaced_after is not None and event["rule_label"] in _SCORED_LABELS:
            seg_len = float(displaced_after["end_sec"]) - float(displaced_after["start_sec"])
            event["review_reason"] = (
                f"{event_duration:.0f}s drop followed {float(displaced_after['start_sec']) - event_end:.0f}s "
                f"later by {seg_len / 60:.0f} min with no breathing rhythm in the airflow -- "
                "this is the moment the cannula was displaced; confirm on belt + SpO2"
            )
            long_events_for_review.append(event)
            print(
                f"Review {event_start:.0f}s-{event_end:.0f}s: airflow lost right after this "
                f"event for {seg_len:.0f}s (cannula displacement), not scored automatically"
            )
            continue

        if (
            thorax_typical_breath > 0
            and event["rule_label"] in _SCORED_LABELS
            and not event.get("spo2_confirmed")
        ):
            pre_mask = (time_sec >= event_start - POST_MOVEMENT_LOOKBACK_SEC) & (
                time_sec < event_start
            )
            if np.any(pre_mask):
                smooth_n = max(3, int(round(estimated_fs * 2.0)))
                slow_belt = (
                    pd.Series(thorax[pre_mask])
                    .rolling(
                        smooth_n,
                        center=True,
                        min_periods=max(2, smooth_n // 4),
                    )
                    .mean()
                    .to_numpy()
                )
                excursion = float(np.nanmax(slow_belt) - np.nanmin(slow_belt))
                movement_signature = None
                if excursion >= POST_MOVEMENT_BELT_RATIO * thorax_typical_breath:
                    movement_signature = (
                        f"a body movement on the belt "
                        f"({excursion / thorax_typical_breath:.0f}x a normal breath, slow)"
                    )
                elif body_position is not None and len(body_position) == len(time_sec):
                    pos_mask = (time_sec >= event_start - POST_MOVEMENT_POSITION_SEC) & (
                        time_sec <= event_end
                    )
                    if np.any(pos_mask) and np.any(np.diff(body_position[pos_mask]) != 0):
                        movement_signature = "a body-position change"
                if movement_signature is not None:
                    event["review_reason"] = (
                        f"{event_duration:.0f}s pause starting within "
                        f"{POST_MOVEMENT_LOOKBACK_SEC:.0f}s of {movement_signature} and no "
                        "confirmed desaturation -- post-movement pause / signals still "
                        "settling; confirm manually"
                    )
                    long_events_for_review.append(event)
                    print(
                        f"Review {event_start:.0f}s-{event_end:.0f}s: follows "
                        f"{movement_signature}, no desat"
                    )
                    continue

        trust_spo2 = False
        if event.get("spo2_confirmed"):
            trust_spo2 = True
            if pulse is not None and len(pulse) == len(time_sec):
                event_mask = (time_sec >= event_start) & (time_sec <= event_end)
                event_pulse = pulse[event_mask]
                if _pulse_looks_artifactual(event_pulse, estimated_fs):
                    trust_spo2 = False
                    event["pulse_artifact"] = True
                    print(
                        f"Pulse artifact during {event_start:.0f}s-{event_end:.0f}s; "
                        "SpO2 confirmation will not block SENSOR_OFF reassignment"
                    )
            if (
                trust_spo2
                and event_duration >= LONG_EVENT_SPO2_LAG_CHECK_SEC
                and spo2 is not None
                and event.get("desat_baseline_spo2") is not None
            ):
                lag_mask = (
                    (time_sec >= event_start + SPO2_CIRCULATION_DELAY_SEC)
                    & (time_sec <= event_end + LONG_EVENT_SPO2_END_MARGIN_SEC)
                    & np.isfinite(spo2)
                    & (spo2 > 0)
                )
                if np.any(lag_mask):
                    in_event_min = float(np.nanmin(spo2[lag_mask]))
                    base_spo2 = float(event["desat_baseline_spo2"])
                    if base_spo2 - in_event_min < LONG_EVENT_SPO2_MIN_FALL:
                        nadir_gap = (
                            float(event["desat_nadir_sec"]) - event_end
                            if event.get("desat_nadir_sec") is not None
                            else float("nan")
                        )
                        event["review_reason"] = (
                            f"airflow flat for {event_duration:.0f}s but SpO2 never fell "
                            f"below {in_event_min:.0f} during the event (baseline "
                            f"{base_spo2:.0f}); the {base_spo2:.0f}->"
                            f"{float(event.get('desat_nadir_spo2', 0.0)):.0f} reading came "
                            f"{nadir_gap:.0f}s after the event ended -- a real {event_duration:.0f}s "
                            "apnea would desaturate during the event; suspect cannula "
                            "displacement / mouth breathing with an oximeter artifact"
                        )
                        event["spo2_timing_implausible"] = True
                        long_events_for_review.append(event)
                        print(
                            f"Review {event_start:.0f}s-{event_end:.0f}s: {event_duration:.0f}s "
                            f"event but SpO2 stayed >= {in_event_min:.0f} throughout; "
                            "desaturation timing implausible, not scored automatically"
                        )
                        continue

            if trust_spo2:
                if event_duration >= LONG_EVENT_SENSOR_SUSPECT_SEC:
                    event["review_reason"] = (
                        f"{event_duration:.0f}s event close to the {MAX_EVENT_SEC:.0f}s cap; "
                        f"kept alive by a {float(event.get('spo2_drop', 0.0)):.0f}% desaturation"
                    )
                    long_events_for_review.append(event)
                    print(
                        f"Review {event_start:.0f}s-{event_end:.0f}s: long event with "
                        "desaturation, not scored automatically"
                    )
                continue

        reassign = False
        reason = ""
        for segment in sensor_off_segments:
            overlap = min(event_end, float(segment["end_sec"])) - max(
                event_start, float(segment["start_sec"])
            )
            if overlap / event_duration >= SENSOR_OFF_EVENT_OVERLAP_RATIO:
                reassign = True
                reason = "overlaps detected sensor-off segment"
                break

        # Long unconfirmed events near the scoring ceiling are more consistent
        # with a cannula dropout than a genuine sustained apnea.
        if (
            not reassign
            and event_duration >= LONG_EVENT_SENSOR_SUSPECT_SEC
            and not trust_spo2
        ):
            reassign = True
            reason = (
                f"duration {event_duration:.0f}s close to {MAX_EVENT_SEC:.0f}s cap, "
                "no confirmed desaturation"
            )

        if reassign and event["rule_label"] in _SCORED_LABELS:
            event["rule_label"] = "SENSOR_OFF"
            event["sensor_off_reason"] = reason
            print(
                f"Reassigned {event_start:.0f}s-{event_end:.0f}s to SENSOR_OFF "
                f"({reason})"
            )

    if long_events_for_review:
        merged_events = [
            event for event in merged_events if event not in long_events_for_review
        ]
        review_candidates.extend(long_events_for_review)

    # Last scoring gate: secondary processing cannot bypass the active rules.
    # Every threshold referenced here is updated by Analysis Parameters, so
    # this validation automatically follows the user's selected settings.
    merged_events = [
        event
        for event in merged_events
        if _meets_active_event_rules(event, effort_classifiable)
    ]

    # Confidence is a review aid only; it does not alter AASM scoring.
    for event in merged_events:
        event["sensor_off_adjacent"] = any(
            0.0 <= float(segment["start_sec"]) - float(event["end_sec"]) <= SENSOR_OFF_ADJACENT_SEC
            for segment in sensor_off_segments
        )
        confidence, confidence_parts, flags = _event_confidence(event)
        event["confidence"] = confidence
        event["confidence_parts"] = confidence_parts
        event["flags"] = flags

    events: list[DetectedApneaEvent] = []
    ai_candidates_processed = 0

    for event_id, event in enumerate(merged_events, start=1):
        if float(event["duration_sec"]) > MAX_EVENT_SEC:
            continue

        ai_label = None
        ai_confidence = None
        image_path = None

        if model is not None and str(event["rule_label"]) in {"OSA", "CSA", "MSA", "APNEA", "HYPOPNEA"}:
            try:
                ai_candidates_processed += 1
                image_file = event_output_dir / f"event_{event_id:03d}.png"
                candidate_stub = type(
                    "CandidateStub",
                    (),
                    {
                        "event_id": f"event_{event_id:03d}",
                        "start_sec": float(event["start_sec"]),
                        "end_sec": float(event["end_sec"]),
                        "duration_sec": float(event["duration_sec"]),
                    },
                )()
                create_event_window_image(
                    signal_df=processed_df,
                    candidate=candidate_stub,
                    output_path=image_file,
                    pre_event_seconds=30.0,
                    post_event_seconds=30.0,
                )
                prediction = predict_event_image(image_file, model, class_names)
                ai_label = str(prediction["predicted_label"])
                ai_confidence = float(prediction["confidence"])
                image_path = str(image_file)
            except Exception:
                ai_label = None
                ai_confidence = None
                image_path = None

        final_label = _finalize_label(str(event["rule_label"]), ai_label, ai_confidence)

        events.append(
            DetectedApneaEvent(
                event_id=event_id,
                start_sec=float(event["start_sec"]),
                end_sec=float(event["end_sec"]),
                duration_sec=float(event["duration_sec"]),
                baseline_airflow=float(event["baseline_airflow"]),
                event_min_airflow=float(event["event_min_airflow"]),
                event_mean_airflow=float(event["event_mean_airflow"]),
                event_peak_airflow=float(event["event_peak_airflow"]),
                event_airflow_amplitude=float(event["event_airflow_amplitude"]),
                airflow_amplitude_ratio=float(event["airflow_amplitude_ratio"]),
                airflow_drop_percent=float(event["airflow_drop_percent"]),
                spo2_drop=float(event["spo2_drop"]),
                snoring_mean=float(event["snoring_mean"]),
                movement_mean=float(event["movement_mean"]),
                variability_score=float(event["variability_score"]),
                rule_label=str(event["rule_label"]),
                spo2_confirmed=bool(event.get("spo2_confirmed", True)),
                desat_nadir_sec=event.get("desat_nadir_sec"),
                desat_nadir_spo2=event.get("desat_nadir_spo2"),
                desat_baseline_spo2=event.get("desat_baseline_spo2"),
                ai_label=ai_label,
                ai_confidence=ai_confidence,
                final_label=final_label,
                image_path=image_path,
                evidence=_build_event_evidence(event),
                confidence=event.get("confidence"),
                confidence_parts=event.get("confidence_parts"),
                flags=event.get("flags"),
                apnea_type_assumed=bool(event.get("apnea_type_assumed")),
            )
        )

    debug_summary = _build_debug_summary(
        baseline_airflow_reference=float(baseline_airflow_reference),
        stable_min_airflow=float(stable_min_airflow),
        airflow_reduction_range=float(airflow_reduction_range),
        apnea_threshold=float(apnea_threshold),
        hypopnea_threshold=float(hypopnea_threshold),
        raw_segments=int(raw_segment_count),
        filtered_segments=int(len(preliminary_events)),
        merged_segments=int(len(merged_events)),
        baseline_source="rolling_120s_pre_event_amplitude",
    )
    if thorax_not_connected:
        debug_summary = list(debug_summary) + [
            f"EFFORT BELT NOT CONNECTED: thorax swing {thorax_raw_swing:.1f} counts "
            f"< {THORAX_MIN_VALID_SWING_COUNTS:.0f}; apnea type is not decided from effort"
        ]
        print(debug_summary[-1])

    if airflow_not_connected:
        events = []
        review_candidates = []
        debug_summary = list(debug_summary) + [
            f"AIRFLOW NOT CONNECTED: best-stretch (90th pct) breath swing {raw_airflow_median_amplitude:.1f} counts "
            f"< {AIRFLOW_MIN_VALID_AMPLITUDE_COUNTS:.0f}; airflow events not scored (SpO2 desaturations only)"
        ]
        print(debug_summary[-1])

    # Score qualifying review candidates in the main event list. Hypopneas
    # still require a unique, scored >=3-point SpO2 desaturation.
    promoted_events: list[dict[str, Any]] = []
    claimed_desat_nadirs = {
        float(event.desat_nadir_sec)
        for event in events
        if event.desat_nadir_sec is not None
    }
    for candidate in review_candidates:
        suggested_label = str(candidate.get("rule_label") or "").upper()
        candidate_start = float(candidate.get("start_sec", 0.0))
        candidate_end = float(candidate.get("end_sec", candidate_start))
        candidate_drop = float(candidate.get("airflow_drop_percent", 0.0) or 0.0)
        linked_desat = next(
            (
                desat for desat in desaturations
                if float(desat.get("drop_percent", 0.0) or 0.0) >= AASM_HYPOPNEA_SPO2_DESAT_MIN
                and candidate_start - HSA_DESAT_START_TOLERANCE_SEC
                <= float(desat["nadir_sec"])
                <= candidate_end + DESAT_LINK_WINDOW_SEC
                and float(desat["nadir_sec"]) not in claimed_desat_nadirs
            ),
            None,
        )
        if suggested_label in {"HYPOPNEA", "HSA"}:
            event_label = (
                "HSA"
                if (
                    MIN_EVENT_SEC <= float(candidate.get("duration_sec", 0.0) or 0.0) <= MAX_EVENT_SEC
                    and AASM_HYPOPNEA_DROP_PERCENT <= candidate_drop < AASM_APNEA_DROP_PERCENT
                    and candidate.get("desat_claimed_by_sec") is None
                    and linked_desat is not None
                )
                else None
            )
        elif suggested_label in {"OSA", "CSA", "MSA"}:
            event_label = suggested_label
        elif suggested_label in {"APNEA", "APNEA_CANDIDATE"}:
            event_label = "OSA"
        else:
            event_label = None
        if event_label is None:
            continue
        if event_label == "HSA":
            claimed_desat_nadirs.add(float(linked_desat["nadir_sec"]))
        original_review_reason = str(candidate.get("review_reason") or "")
        evidence = _build_event_evidence({
            key: value for key, value in candidate.items() if key != "review_reason"
        })
        if event_label == "HSA":
            desat_note = (
                f"Nearby scored SpO2 drop {float(linked_desat['drop_percent']):.0f} points "
                f"at {float(linked_desat['nadir_sec']):.2f}s"
            )
            evidence.append(desat_note)
        promoted_event = {
            **candidate,
            "rule_label": event_label,
            "final_label": event_label,
            "suggested_label": suggested_label,
            "needs_clinician_confirmation": False,
            "original_review_reason": original_review_reason,
            "evidence": evidence,
        }
        promoted_event.pop("review_reason", None)
        if event_label == "HSA":
            promoted_event.update({
                "spo2_confirmed": True,
                "spo2_drop": float(linked_desat["drop_percent"]),
                "desat_nadir_sec": float(linked_desat["nadir_sec"]),
                "desat_nadir_spo2": float(linked_desat["nadir_spo2"]),
                "desat_baseline_spo2": float(linked_desat["baseline_spo2"]),
                "desat_start_sec": float(linked_desat["start_sec"]),
            })
        promoted_events.append(promoted_event)
    visible_events = [event.to_dict() for event in events] + promoted_events
    # One name for hypopnea in everything the detector hands out: scoring
    # uses "HYPOPNEA" internally and the review-promotion path uses "HSA",
    # but they are the same event, so the output always says HSA.
    for event in visible_events:
        for key in ("rule_label", "final_label"):
            if str(event.get(key) or "").upper() == "HYPOPNEA":
                event[key] = "HSA"
    visible_events.sort(key=lambda event: (float(event["start_sec"]), float(event["end_sec"])))
    for event_id, event in enumerate(visible_events, start=1):
        event["event_id"] = event_id
    debug_summary = list(debug_summary) + [
        f"scored_events={len(visible_events)} | promoted_review_events={len(promoted_events)}"
    ]
    debug_events = [
        _build_event_debug_line(event, event["event_id"])
        for event in visible_events
    ]

    return {
        "baseline_source": "rolling_120s_pre_event_amplitude",
        "pipeline_mode": "rule_first_ai_second",
        "rule_scan_used": True,
        "ai_enabled_requested": bool(enable_ai),
        "ai_model_loaded": model is not None,
        "rule_candidate_segments_found": int(raw_segment_count),
        "rule_candidates_after_filter": int(len(preliminary_events)),
        "rule_candidates_after_merge": int(len(merged_events)),
        "ai_candidates_processed": int(ai_candidates_processed),
        "baseline_airflow": float(baseline_airflow_reference),
        "baseline_airflow_note": "Legacy scalar reference only; detection uses the rolling 120 s pre-event amplitude baseline (see each event's baseline_airflow).",
        "baseline_occurrence": int(baseline_occurrence),
        "stable_peak_baseline": float(baseline_airflow_reference),
        "stable_peak_baseline_note": "Legacy scalar reference only; detection uses the rolling 120 s pre-event amplitude baseline (see each event's baseline_airflow).",
        "stable_peak_occurrence": int(baseline_occurrence),
        "stable_peak_occurrence_duration_sec": float(baseline_occurrence_duration_sec),
        "stable_peak_first_time_sec": float(baseline_peak_first_time) if baseline_peak_first_time is not None else None,
        "stable_peak_last_time_sec": float(baseline_peak_last_time) if baseline_peak_last_time is not None else None,
        "hourly_peak_baselines": hourly_peak_baselines,
        "stable_min_baseline": float(stable_min_airflow),
        "stable_min_occurrence": int(stable_min_occurrence),
        "airflow_reduction_scale": "percent_drop_from_baseline",
        "airflow_reduction_range": float(airflow_reduction_range),
        "hourly_airflow_reduction_ranges": [
            {
                "window_index": int(item["window_index"]),
                "window_label": str(item["window_label"]),
                "airflow_reduction_range": float(float(item["peak_value"]) - stable_min_airflow),
            }
            for item in hourly_peak_baselines
        ],
        "apnea_threshold": float(apnea_threshold),
        "hypopnea_threshold": float(hypopnea_threshold),
        "hourly_apnea_thresholds": [
            {
                "window_index": int(item["window_index"]),
                "window_label": str(item["window_label"]),
                "apnea_threshold": float(float(item["peak_value"]) * (1.0 - AASM_APNEA_DROP_PERCENT / 100.0)),
            }
            for item in hourly_peak_baselines
        ],
        "hourly_hypopnea_thresholds": [
            {
                "window_index": int(item["window_index"]),
                "window_label": str(item["window_label"]),
                "hypopnea_threshold": float(float(item["peak_value"]) * (1.0 - AASM_HYPOPNEA_DROP_PERCENT / 100.0)),
            }
            for item in hourly_peak_baselines
        ],
        "estimated_sample_rate_hz": float(estimated_fs),
        "preprocess_meta": preprocess_meta,
        "airflow_enhancement_applied": bool(airflow_enhancement_applied),
        "model_meta": model_meta,
        "debug_summary": debug_summary,
        "debug_events": debug_events,
        "events": visible_events,
        "confirmed_event_count": len(visible_events),
        "review_events": [],
        "snore_channel_informative": bool(snore_informative),
        "snore_channel_active_fraction": float(snore_active_fraction),
        "desaturations": desaturations,
        "sensor_off_segments": sensor_off_segments,
        "sensor_off_total_sec": float(sum(item["duration_sec"] for item in sensor_off_segments)),
        "desaturation_count": len(desaturations),
        "odi_per_hour": (
            float(len(desaturations) / (float(time_sec[-1]) / 3600.0))
            if (spo2_usable and len(time_sec) and time_sec[-1] > 0)
            else None
        ),
        "spo2_channel_usable": bool(spo2_usable),
        "desat_threshold_percent": float(DESAT_DROP_PERCENT),
        "airflow_not_connected": bool(airflow_not_connected),
        "airflow_median_amplitude_counts": raw_airflow_median_amplitude,
        "thorax_not_connected": bool(thorax_not_connected),
        "thorax_swing_counts": thorax_raw_swing,
        "baseline_trace": {
            "time_sec": time_sec[:: max(1, int(round(2.0 * estimated_fs)))].tolist(),
            "baseline_amplitude": rolling_baseline_all[:: max(1, int(round(2.0 * estimated_fs)))].tolist(),
        },
    }


def detect_apnea_events_from_recording(
    recording_path: str | Path,
    output_dir: str | Path | None = None,
    enable_ai: bool = False,
    trim_start_seconds: float = 0.0,
    trim_end_seconds: float = 0.0,
) -> dict[str, Any]:
    signal_df = load_sleep_recording_frame(
        recording_path,
        trim_start_seconds=trim_start_seconds,
        trim_end_seconds=trim_end_seconds,
    )
    result = detect_apnea_events_from_dataframe(signal_df, output_dir=output_dir, enable_ai=enable_ai)
    result["source_recording"] = str(recording_path)
    if output_dir is not None:
        result["text_report_path"] = str(_write_text_report(
            result, recording_path=recording_path, output_dir=output_dir,
        ))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Rule-based apnea detection with AI-assisted event labeling.")
    parser.add_argument("--input", required=True, help="Input binary recording path")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR / "rule_ai_detector"))
    parser.add_argument("--enable-ai", action="store_true")
    args = parser.parse_args()

    result = detect_apnea_events_from_recording(
        recording_path=args.input,
        output_dir=args.output_dir,
        enable_ai=args.enable_ai,
    )

    print("Rule-based airflow detection summary")
    for line in result.get("debug_summary", []):
        print(f"  {line}")
    if result.get("debug_events"):
        print("Detected events")
        for line in result["debug_events"]:
            print(f"  {line}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / f"{Path(args.input).stem}_rule_ai_events.json"
    report_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    print("=" * 80)
    print("AIRFLOW BASELINE")
    print("=" * 80)
    print("Detection uses a rolling 120 s pre-event AMPLITUDE baseline (per event, see baseline_airflow).")
    print(f"Apnea rule     : event amplitude <= {100 - AASM_APNEA_DROP_PERCENT:.0f}% of that baseline (>= {AASM_APNEA_DROP_PERCENT:.0f}% drop)")
    print(f"Hypopnea rule  : event amplitude <= {100 - AASM_HYPOPNEA_DROP_PERCENT:.0f}% of that baseline (>= {AASM_HYPOPNEA_DROP_PERCENT:.0f}% drop) + SpO2 desat")
    print(f"(legacy hourly raw-peak reference, NOT used for detection: apnea {result['apnea_threshold']:.2f}, hypopnea {result['hypopnea_threshold']:.2f})")
    print("=" * 80)
    print(f"Total candidate events found: {len(result['events'])}")
    print("=" * 80)
    for event in result["events"]:
        print(
            f"Event {event['event_id']}: {event['start_sec']:.1f}s - {event['end_sec']:.1f}s | "
            f"rule={event['rule_label']} | ai={event.get('ai_label')} | final={event.get('final_label')}"
        )
    print("=" * 80)
    print(f"Saved rule+AI event report: {report_path}")


if __name__ == "__main__":
    main()
