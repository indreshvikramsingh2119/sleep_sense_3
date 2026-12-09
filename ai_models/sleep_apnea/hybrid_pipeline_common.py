#!/usr/bin/env python3

from __future__ import annotations

import json
import sys
import threading
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from PIL import Image

CURRENT_DIR = Path(__file__).resolve().parent
APP_ROOT = CURRENT_DIR.parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

MODELS_DIR = CURRENT_DIR / "models"
DEFAULT_MODEL_PATH = MODELS_DIR / "event_image_cnn_custom.keras"
DEFAULT_META_PATH = MODELS_DIR / "event_image_cnn_meta.json"
DEFAULT_CLASS_NAMES_PATH = MODELS_DIR / "event_image_cnn_class_names.json"
DEFAULT_OUTPUT_DIR = CURRENT_DIR / "hybrid_pipeline_output"
from src.utils.sample_rate import (
    DEFAULT_SAMPLE_RATE_HZ, DETECTION_SAMPLE_RATE_HZ,
)
try:
    from src.utils import sd_record_reader
except ImportError:  # pragma: no cover - exercised only without SD support.
    sd_record_reader = None

MASTER_CHANNEL = "airflow"
# Product rule: a recording must be at least one hour long to be analysed.
MIN_RECORDING_SECONDS = 60.0 * 60.0
_RECORDING_CACHE: dict[str, Any] = {"key": None, "value": None, "value_recorded": None}
_RECORDING_LOCK = threading.RLock()

EVENT_IMAGE_CHANNEL_ORDER = ["airflow", "spo2", "pulse", "body_movement", "snoring"]
EVENT_IMAGE_Y_LIMITS = {
    "airflow": (-10, 110),
    "spo2": (50, 105),
    "pulse": (30, 180),
    "body_movement": (-10, 110),
    "snoring": (-10, 110),
}

@dataclass
class CandidateEvent:
    event_id: str
    start_sec: float
    end_sec: float
    duration_sec: float
    start_index: int
    end_index: int
    airflow_baseline: float
    airflow_min: float
    airflow_drop_percent: float
    spo2_baseline: float
    spo2_min: float
    spo2_drop: float
    movement_mean: float
    snoring_mean: float
    rule_hint: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_existing_path(path_str: str | None, fallback: Path) -> Path:
    if path_str:
        candidate = Path(path_str)
        if candidate.exists():
            return candidate
    return fallback




def _parse_sd_recording(path: Path) -> dict[str, Any]:
    """Parse one SD recording into the plain dict every caller works with (no airflow_recorded copy yet)."""
    recording = sd_record_reader.read_sd_recording(path)
    if recording.record_time_sec.size == 0:
        raise ValueError(f"{path} contains no valid records (sync/CRC check failed everywhere).")
    signals = {name: np.asarray(values, dtype=float) for name, values in recording.signals.items()}
    times = {name: np.asarray(values, dtype=float) for name, values in recording.times.items()}
    rates = {name: float(rate) for name, rate in recording.sample_rates.items()}
    signals["timestamp"] = recording.record_timestamps_ms.astype(float)
    times["timestamp"] = recording.record_time_sec.copy()
    rates["timestamp"] = 1.0
    master = MASTER_CHANNEL if MASTER_CHANNEL in times else max(rates, key=rates.get)
    return {"source_format": "smf", "source_path": str(path), "signals": signals,
            "times": times, "sample_rates": rates, "master_channel": master,
            "time": times[master].copy(), "meta": dict(recording.meta)}


def _with_recorded_airflow(base: dict[str, Any]) -> dict[str, Any]:
    """The same recording plus an untouched copy of the airflow ("airflow_recorded") for plateau analysis."""
    if "airflow" not in base["signals"]:
        return base
    result = {**base, "signals": dict(base["signals"]), "times": dict(base["times"]),
              "sample_rates": dict(base["sample_rates"])}
    result["signals"]["airflow_recorded"] = base["signals"]["airflow"].copy()
    result["times"]["airflow_recorded"] = base["times"]["airflow"].copy()
    result["sample_rates"]["airflow_recorded"] = base["sample_rates"]["airflow"]
    return result


def load_sleep_recording(path: str | Path, *, interpolate_signals: bool = True,
                         preserve_recorded_airflow: bool = False) -> dict[str, Any]:
    """Load a binary SD-card recording with per-channel native rates.

    One parse is shared by everybody: the cache key no longer contains ``preserve_recorded_airflow``
    (the chart asks for it, the detector does not, so the two used to parse the same file twice), and
    the lock makes a second caller that arrives while the first is still parsing wait for that result
    instead of starting a second parse of its own.
    """
    path = Path(path)
    if sd_record_reader is not None and sd_record_reader.is_sd_recording(path):
        try:
            stat = path.stat()
            cache_key = (
                str(path.resolve()),
                int(stat.st_size),
                int(stat.st_mtime_ns),
                bool(interpolate_signals),
            )
        except OSError:
            cache_key = None

        if cache_key is None:
            base = _parse_sd_recording(path)
            return _with_recorded_airflow(base) if preserve_recorded_airflow else base

        with _RECORDING_LOCK:
            if _RECORDING_CACHE["key"] != cache_key:
                _RECORDING_CACHE["value"] = None
                _RECORDING_CACHE["value_recorded"] = None
                _RECORDING_CACHE["value"] = _parse_sd_recording(path)
                _RECORDING_CACHE["key"] = cache_key
            if not preserve_recorded_airflow:
                return _RECORDING_CACHE["value"]
            if _RECORDING_CACHE.get("value_recorded") is None:
                _RECORDING_CACHE["value_recorded"] = _with_recorded_airflow(_RECORDING_CACHE["value"])
            return _RECORDING_CACHE["value_recorded"]

    raise ValueError(
        f"Unsupported recording format: {path.name}. "
        "Only binary SD recordings with a valid sync marker/CRC are supported."
    )


def recording_duration_seconds(recording: dict[str, Any]) -> float:
    """Length of the untrimmed recording in seconds (first to last master sample, inclusive)."""
    master = recording.get("master_channel", MASTER_CHANNEL)
    master_time = np.asarray(
        recording.get("time", recording.get("times", {}).get(master, [])), dtype=float
    ).reshape(-1)
    finite_time = master_time[np.isfinite(master_time)]
    if finite_time.size < 2:
        return 0.0
    rate = float(recording.get("sample_rates", {}).get(master, 0.0) or 0.0)
    sample_period = 1.0 / rate if rate > 0 else 0.0
    return float(finite_time[-1] - finite_time[0]) + sample_period


def require_minimum_recording(
    recording: dict[str, Any],
    minimum_seconds: float = MIN_RECORDING_SECONDS,
) -> float:
    """Raise ValueError when the recording is shorter than the minimum; return its duration."""
    duration = recording_duration_seconds(recording)
    if duration + 1e-6 < float(minimum_seconds):
        raise ValueError(
            f"Recording is too short: {duration / 60.0:.1f} minutes. "
            f"At least {float(minimum_seconds) / 60.0:g} minutes of recording are required."
        )
    return duration


def trim_recording_edges(
    recording: dict[str, Any],
    *,
    start_seconds: float = 0.0,
    end_seconds: float = 0.0,
) -> dict[str, Any]:
    """Return a copied recording with unstable start/end time removed.

    Every native-rate channel is clipped against the master-channel time
    bounds and rebased to start at zero. The input can be the cached object
    returned by ``load_sleep_recording``; it is never modified in place.
    """
    start_seconds = max(0.0, float(start_seconds))
    end_seconds = max(0.0, float(end_seconds))
    if start_seconds == 0.0 and end_seconds == 0.0:
        return recording

    source_times = recording.get("times", {})
    source_signals = recording.get("signals", {})
    master = recording.get("master_channel", MASTER_CHANNEL)
    master_time = np.asarray(
        recording.get("time", source_times.get(master, [])), dtype=float
    ).reshape(-1)
    finite_master = master_time[np.isfinite(master_time)]
    if finite_master.size == 0:
        raise ValueError("Recording has no valid master timeline to trim.")

    original_start = float(finite_master[0])
    original_end = float(finite_master[-1])
    original_span = original_end - original_start
    # Short recordings are allowed; when the requested edge trim would remove
    # the whole recording, keep the available timeline instead.
    if original_span <= start_seconds + end_seconds:
        start_seconds = 0.0
        end_seconds = 0.0

    keep_start = original_start + start_seconds
    keep_end = original_end - end_seconds
    trimmed_times: dict[str, np.ndarray] = {}
    trimmed_signals: dict[str, np.ndarray] = {}

    for name, values in source_times.items():
        channel_time = np.asarray(values, dtype=float).reshape(-1)
        mask = (
            np.isfinite(channel_time)
            & (channel_time >= keep_start)
            & (channel_time <= keep_end)
        )
        # Boolean indexing already returns new arrays, so no extra .copy() is needed, and the time axis is
        # built once (it used to be built twice for every channel that has a signal).
        if name in source_signals:
            channel_values = np.asarray(source_signals[name])
            count = min(channel_time.size, channel_values.shape[0])
            trimmed_times[name] = channel_time[:count][mask[:count]] - keep_start
            trimmed_signals[name] = channel_values[:count][mask[:count]]
        else:
            trimmed_times[name] = channel_time[mask] - keep_start

    master_mask = (
        np.isfinite(master_time)
        & (master_time >= keep_start)
        & (master_time <= keep_end)
    )
    for name, values in source_signals.items():
        if name in trimmed_signals:
            continue
        channel_values = np.asarray(values)
        if name == "snoring_packets" and channel_values.ndim == 2 and channel_values.shape[1] >= 7:
            packet_mask = (
                np.isfinite(channel_values[:, 5])
                & np.isfinite(channel_values[:, 6])
                & (channel_values[:, 5] >= keep_start)
                & (channel_values[:, 6] <= keep_end)
            )
            packets = channel_values[packet_mask].copy()
            if packets.size:
                packets[:, 5:7] -= keep_start
                master_rate = float(recording.get("sample_rates", {}).get(master, 0.0))
                if master_rate > 0:
                    packets[:, 0] = np.rint(packets[:, 5] * master_rate)
                    packets[:, 1] = np.rint(packets[:, 6] * master_rate)
            trimmed_signals[name] = packets
        elif channel_values.ndim >= 1 and channel_values.shape[0] == master_time.size:
            trimmed_signals[name] = channel_values[master_mask].copy()
        else:
            trimmed_signals[name] = channel_values.copy()

    trimmed_master_time = trimmed_times.get(master)
    if trimmed_master_time is None:
        trimmed_master_time = (master_time[master_mask] - keep_start).copy()
    if trimmed_master_time.size == 0:
        raise ValueError("No samples remain after trimming the recording edges.")

    metadata = dict(recording.get("meta", {}))
    metadata.update({
        "original_duration_sec": original_span,
        "edge_trim_start_sec": start_seconds,
        "edge_trim_end_sec": end_seconds,
        "duration_sec": float(trimmed_master_time[-1]),
    })
    return {
        **recording,
        "signals": trimmed_signals,
        "times": trimmed_times,
        "sample_rates": dict(recording.get("sample_rates", {})),
        "time": trimmed_master_time,
        "meta": metadata,
    }


def _align_to_grid(values: np.ndarray, source_time: np.ndarray, grid_time: np.ndarray) -> np.ndarray:
    """Place a slower channel on the master grid using sample-and-hold."""
    values = np.asarray(values, dtype=float).ravel()
    source_time = np.asarray(source_time, dtype=float).ravel()
    n = min(values.size, source_time.size)
    if n == 0:
        return np.full(grid_time.shape, np.nan, dtype=float)
    values, source_time = values[:n], source_time[:n]
    index = np.searchsorted(source_time, grid_time, side="right") - 1
    return values[np.clip(index, 0, n - 1)]


def recording_to_dataframe(recording: dict[str, Any], grid_rate_hz: float | None = None) -> pd.DataFrame:
    """Build an aligned frame, optionally decimated for detector processing."""
    signals, times, rates = recording["signals"], recording["times"], recording["sample_rates"]
    master = recording.get("master_channel", MASTER_CHANNEL)
    master_rate = float(rates.get(master, DEFAULT_SAMPLE_RATE_HZ))
    master_time = np.asarray(recording.get("time", times[master]), dtype=float)
    factor = 1
    if grid_rate_hz and master_rate > float(grid_rate_hz) * 1.01:
        factor = max(1, int(round(master_rate / float(grid_rate_hz))))
    grid_rate = master_rate / factor
    grid_time = master_time[::factor] if factor > 1 else master_time

    def _decimate(values: np.ndarray) -> np.ndarray:
        from scipy.signal import decimate
        values = np.asarray(values, dtype=float)
        if factor == 1 or values.size < 30:
            return values[::factor]
        finite = np.isfinite(values)
        if finite.all():
            filled = values
        elif finite.any():
            filled = np.interp(np.arange(values.size), np.flatnonzero(finite), values[finite])
        else:
            filled = np.zeros_like(values)
        out = decimate(filled, factor, ftype="fir", zero_phase=True)[:grid_time.size]
        if not finite.all():
            out[~finite[::factor][:out.size]] = np.nan
        return out

    def _peak_bins(values: np.ndarray) -> np.ndarray:
        values = np.abs(np.nan_to_num(np.asarray(values, dtype=float), nan=0.0))
        if factor == 1:
            return values
        n_bins = int(np.ceil(values.size / factor))
        padded = np.pad(values, (0, n_bins * factor - values.size))
        return padded.reshape(n_bins, factor).max(axis=1)[:grid_time.size]
    frame = {}
    for name, values in signals.items():
        source_time = times.get(name)
        if source_time is None or len(source_time) != len(values):
            continue
        on_master_grid = name == master or (len(values) == len(master_time) and np.array_equal(source_time, master_time))
        if on_master_grid:
            frame[name] = _peak_bins(values) if name == "snoring" else _decimate(values)
        else:
            frame[name] = _align_to_grid(values, source_time, grid_time)
    signal_df = pd.DataFrame(frame)
    signal_df["time_sec"] = grid_time
    signal_df.attrs["sample_rate_hz"] = float(grid_rate)
    signal_df.attrs["sample_rates"] = dict(rates)
    signal_df.attrs["source_format"] = recording.get("source_format", "csv")
    signal_df.attrs["master_channel"] = master
    signal_df.attrs["edge_trim_start_sec"] = float(
        recording.get("meta", {}).get("edge_trim_start_sec", 0.0)
    )
    signal_df.attrs["edge_trim_end_sec"] = float(
        recording.get("meta", {}).get("edge_trim_end_sec", 0.0)
    )
    return signal_df


def load_sleep_recording_frame(recording_path: str | Path, *, interpolate_signals: bool = True,
                               preserve_recorded_airflow: bool = False,
                               trim_start_seconds: float = 0.0,
                               trim_end_seconds: float = 0.0) -> pd.DataFrame:
    """Load a binary SD recording as an aligned detector frame."""
    path = Path(recording_path)
    recording = load_sleep_recording(
        path, interpolate_signals=interpolate_signals,
        preserve_recorded_airflow=preserve_recorded_airflow,
    )
    # The one-hour minimum is temporarily disabled; apply the requested trim.
    recording = trim_recording_edges(
        recording,
        start_seconds=trim_start_seconds,
        end_seconds=trim_end_seconds,
    )
    return recording_to_dataframe(recording, grid_rate_hz=DETECTION_SAMPLE_RATE_HZ)


def estimate_sample_rate_hz(signal_df: pd.DataFrame) -> float:
    """Sample rate from attrs, else time spacing, else legacy default."""
    try:
        rate = float(signal_df.attrs.get("sample_rate_hz", 0.0))
        if rate > 0:
            return rate
    except (AttributeError, TypeError, ValueError):
        pass
    if "time_sec" in getattr(signal_df, "columns", ()) and len(signal_df) > 2:
        spacing = np.nanmedian(np.diff(signal_df["time_sec"].to_numpy(dtype=float)))
        if np.isfinite(spacing) and spacing > 0:
            return float(1.0 / spacing)
    return DEFAULT_SAMPLE_RATE_HZ


def preprocess_signals(
    signal_df: pd.DataFrame,
    smoothing_seconds: float = 1.5,
    target_sample_rate_hz: float = DEFAULT_SAMPLE_RATE_HZ,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    processed = signal_df.copy()
    estimated_rate_hz = estimate_sample_rate_hz(signal_df)
    smoothing_points = max(3, int(round(estimated_rate_hz * smoothing_seconds)))
    if smoothing_points % 2 == 0:
        smoothing_points += 1

    for channel in EVENT_IMAGE_CHANNEL_ORDER:
        processed[channel] = (
            processed[channel]
            .rolling(window=smoothing_points, center=True, min_periods=1)
            .median()
        )

    metadata = {
        "source_rows": int(len(signal_df)),
        "processed_rows": int(len(processed)),
        "estimated_sample_rate_hz": estimated_rate_hz,
        "target_sample_rate_hz": float(target_sample_rate_hz),
        "smoothing_seconds": float(smoothing_seconds),
        "channels": EVENT_IMAGE_CHANNEL_ORDER,
    }
    return processed, metadata





def create_event_window_image(
    signal_df: pd.DataFrame,
    candidate: CandidateEvent,
    output_path: str | Path,
    pre_event_seconds: float = 30.0,
    post_event_seconds: float = 30.0,
) -> Path:
    output_path = Path(output_path)
    start_sec = max(float(signal_df["time_sec"].min()), candidate.start_sec - pre_event_seconds)
    end_sec = min(float(signal_df["time_sec"].max()), candidate.end_sec + post_event_seconds)
    window_df = signal_df[(signal_df["time_sec"] >= start_sec) & (signal_df["time_sec"] <= end_sec)].copy()
    if window_df.empty:
        raise ValueError(f"No samples found for {candidate.event_id} image window.")

    relative_time = window_df["time_sec"].to_numpy(dtype=float) - candidate.start_sec
    fig, axes = plt.subplots(len(EVENT_IMAGE_CHANNEL_ORDER), 1, figsize=(6, 6), dpi=140, sharex=True)
    fig.patch.set_facecolor("white")

    for axis, channel in zip(axes, EVENT_IMAGE_CHANNEL_ORDER):
        y = window_df[channel].to_numpy(dtype=float)
        axis.plot(relative_time, y, color="#111111", linewidth=1.2)
        axis.axvspan(0.0, max(candidate.duration_sec, 0.1), color="#e5e7eb", alpha=0.9)
        axis.set_ylabel(channel, fontsize=8)
        axis.set_ylim(*EVENT_IMAGE_Y_LIMITS[channel])
        axis.grid(False)
        axis.tick_params(axis="both", labelsize=8)

    axes[-1].set_xlabel("seconds relative to event start", fontsize=9)
    fig.tight_layout(rect=(0, 0, 1, 1))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, dpi=140, facecolor="white")
    plt.close(fig)
    return output_path


def load_cnn_model_bundle(
    model_path: str | Path = DEFAULT_MODEL_PATH,
    meta_path: str | Path = DEFAULT_META_PATH,
    class_names_path: str | Path = DEFAULT_CLASS_NAMES_PATH,
) -> tuple[Any, list[str], dict[str, Any]]:
    try:
        import tensorflow as tf
    except ImportError as error:
        raise ImportError("TensorFlow is required only for AI event classification.") from error

    meta: dict[str, Any] = {}
    meta_candidate = Path(meta_path)
    if meta_candidate.exists():
        meta = json.loads(meta_candidate.read_text(encoding="utf-8"))

    resolved_model_path = _resolve_existing_path(meta.get("model_path"), Path(model_path))
    resolved_class_names_path = _resolve_existing_path(meta.get("class_names_path"), Path(class_names_path))

    if not resolved_model_path.exists():
        raise FileNotFoundError(f"CNN model not found: {resolved_model_path}")
    if not resolved_class_names_path.exists():
        raise FileNotFoundError(f"Class names not found: {resolved_class_names_path}")

    model = tf.keras.models.load_model(resolved_model_path)
    class_names = json.loads(resolved_class_names_path.read_text(encoding="utf-8"))
    meta["resolved_model_path"] = str(resolved_model_path)
    meta["resolved_class_names_path"] = str(resolved_class_names_path)
    return model, class_names, meta


def predict_event_image(
    image_path: str | Path,
    model: Any,
    class_names: list[str],
) -> dict[str, Any]:
    image_path = Path(image_path)
    _, height, width, channels = model.input_shape

    image = Image.open(image_path).convert("L" if channels == 1 else "RGB")
    image = image.resize((width, height))
    image_array = np.asarray(image, dtype=np.float32)
    if channels == 1:
        image_array = image_array[..., None]

    probs = model.predict(np.expand_dims(image_array, axis=0), verbose=0)[0]
    pred_index = int(np.argmax(probs))
    top_pairs = sorted(
        ((class_names[index], float(prob)) for index, prob in enumerate(probs)),
        key=lambda item: item[1],
        reverse=True,
    )

    return {
        "predicted_label": class_names[pred_index],
        "confidence": float(probs[pred_index]),
        "top_probabilities": [
            {"label": label, "confidence": confidence}
            for label, confidence in top_pairs
        ],
    }



def generate_sleep_report(
    rows: list[dict[str, Any]],
    output_dir: str | Path,
    stem: str,
) -> dict[str, Path]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    report_df = pd.DataFrame(rows)
    csv_path = output_dir / f"{stem}_event_report.csv"
    json_path = output_dir / f"{stem}_event_report.json"
    report_df.to_csv(csv_path, index=False)
    json_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return {"csv": csv_path, "json": json_path}

