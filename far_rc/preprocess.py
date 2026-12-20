import argparse
from pathlib import Path

import numpy as np

ACTIVE_BINS = np.r_[1:29, 36:64]
PACKETS = 600
STEPS = 599
RX = 3
BINS = 56
EPS = 1e-8
CLASSES = ("empty", "falling", "sit_down", "standing_still", "walking")
INPUTS = ("omega", "tau", "amp", "amp_delta")


def validate_trial(trial):
    normalized = {}
    for key, shape in zip(
        INPUTS, [(RX, STEPS, BINS), (STEPS,), (RX, STEPS, BINS), (RX, STEPS, BINS)]
    ):
        a = np.asarray(trial[key], dtype=np.float32)
        if a.shape != shape or not np.isfinite(a).all():
            raise ValueError(f"invalid {key}: expected finite {shape}")
        normalized[key] = a
    tau = normalized["tau"]
    if np.any(tau < 0) or np.any(tau > 1) or np.any(np.diff(tau) < 0) or tau[-1] != 1:
        raise ValueError("invalid motion progress")
    return normalized


def load_trial(path):
    with np.load(path, allow_pickle=False) as z:
        trial = {k: z[k].astype(np.float32) for k in INPUTS}
    validate_trial(trial)
    return trial


def load_receiver(path):
    import pandas as pd

    df = pd.read_csv(path, low_memory=False)
    for col in (
        "packet_index",
        "expected_tx_sequence",
        "received",
        "tx_sequence",
        "transmitter_tick",
    ):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "compensation_factor" in df:
        df["compensation_factor"] = pd.to_numeric(df["compensation_factor"], errors="coerce")
    # The experiment defines the 600-packet action window as [200, 800).
    df = df[df.packet_index.between(200, 799)].sort_values("packet_index")
    if not np.array_equal(df.packet_index.to_numpy(), np.arange(200, 800)):
        raise ValueError(f"{path}: expected packet indices 200..799")
    return df


def master_timeline(receivers):
    if len(receivers) != RX:
        raise ValueError("three receivers are required")
    seq = receivers[0].expected_tx_sequence.to_numpy(dtype=np.float64)
    if not np.isfinite(seq).all() or np.any(seq != np.floor(seq)) or not np.all(np.diff(seq) == 1):
        raise ValueError("expected consecutive TX sequence")
    candidates = [[] for _ in seq]
    index = {int(s): i for i, s in enumerate(seq)}
    for df in receivers:
        if not np.array_equal(seq, df.expected_tx_sequence.to_numpy()):
            raise ValueError("receiver TX sequences differ")
        for received, s, tick in zip(df.received, df.tx_sequence, df.transmitter_tick):
            if received == 1 and np.isfinite(s) and s in index and np.isfinite(tick):
                candidates[index[s]].append(tick)
    ticks = np.array([np.median(c) if c else np.nan for c in candidates])
    known = np.flatnonzero(np.isfinite(ticks))
    if len(known) < 2:
        raise ValueError("insufficient TX ticks")
    step = np.median(np.diff(ticks[known]) / np.diff(known))
    if step <= 0:
        raise ValueError("invalid TX tick step")
    grid = np.arange(PACKETS)
    filled = np.interp(grid, known, ticks[known])
    first, last = known[0], known[-1]
    filled[:first] = ticks[first] + (grid[:first] - first) * step
    filled[last + 1 :] = ticks[last] + (grid[last + 1 :] - last) * step
    # Experiment CSV: one TX tick = 10 ms.
    time = (filled - filled[0]) * 0.01
    if not np.all(np.diff(time) > 0):
        raise ValueError("non-monotonic TX time")
    return seq.astype(np.int64), time


def interpolate_csi(sparse, time):
    out = sparse.copy()
    for f in range(BINS):
        v = sparse[:, f]
        observed = np.isfinite(v)
        if not observed.any():
            raise ValueError(f"no CSI for active bin {f}")
        valid = observed & (np.abs(v) > EPS)
        if valid.sum() < 2:
            valid = observed
        if valid.sum() == 1:
            out[:, f] = v[valid][0]
        else:
            logmag = np.log(np.maximum(np.abs(v[valid]), EPS))
            phase = np.unwrap(np.angle(v[valid]))
            out[:, f] = np.exp(np.interp(time, time[valid], logmag)) * np.exp(
                1j * np.interp(time, time[valid], phase)
            )
        out[observed, f] = v[observed]
    return out.astype(np.complex64)


def reconstruct(df, sequence, time):
    def complex_columns(prefix):
        i = [f"{prefix}_i{b}" for b in ACTIVE_BINS]
        q = [f"{prefix}_q{b}" for b in ACTIVE_BINS]
        if not all(c in df for c in i + q):
            return None
        return df[i].to_numpy(np.float32) + 1j * df[q].to_numpy(np.float32)

    raw = complex_columns("raw")
    agc = complex_columns("agc")
    factors = df.compensation_factor.to_numpy(np.float32) if "compensation_factor" in df else None
    if raw is None or (agc is None and factors is None):
        raise ValueError("raw CSI and floating gain correction required")
    raw_grid = np.full((PACKETS, BINS), complex(np.nan, np.nan), np.complex64)
    corrected = raw_grid.copy()
    index = {s: i for i, s in enumerate(sequence)}
    for row, (received, s) in enumerate(zip(df.received, df.tx_sequence)):
        if received != 1 or s not in index or not np.isfinite(raw[row]).all():
            continue
        pos = index[s]
        raw_grid[pos] = raw[row]
        if agc is not None and np.isfinite(agc[row]).all():
            corrected[pos] = agc[row]
        elif factors is not None and np.isfinite(factors[row]) and factors[row] > 0:
            corrected[pos] = raw[row] * factors[row]
        else:
            raise ValueError("missing floating gain correction for received CSI")
    return interpolate_csi(raw_grid, time), interpolate_csi(corrected, time)


def compute_ptd(raw, time):
    dt = np.diff(time).astype(np.float32)
    if not np.isfinite(dt).all() or np.any(dt <= 0):
        raise ValueError("invalid time intervals")
    product = raw[:, 1:] * raw[:, :-1].conj()
    delta = np.angle(product)
    delta[np.abs(product) <= EPS] = 0
    circular = np.sum(np.exp(1j * delta), axis=-1)
    beta = np.angle(circular)
    beta[np.abs(circular) <= EPS] = 0
    return (np.angle(np.exp(1j * (delta - beta[..., None]))) / dt[None, :, None]).astype(np.float32)


def amplitude_inputs(corrected):
    mag = np.abs(corrected).astype(np.float32)
    z = np.empty_like(mag)
    for rx in range(RX):
        mean = float(mag[rx].mean(dtype=np.float64))
        sd = float(mag[rx].std(dtype=np.float64))
        z[rx] = (mag[rx] - mean) / (sd if sd >= EPS else 1.0)
    return z[:, 1:].copy(), np.diff(z, axis=1)


def motion_progress(omega):
    d = np.zeros_like(omega)
    d[:, 1:] = np.diff(omega, axis=1)
    energy = np.median(np.mean(np.abs(d), axis=2, dtype=np.float64), axis=0)
    total = energy.sum()
    if total <= 1e-12:
        return np.linspace(0, 1, STEPS, dtype=np.float32)
    tau = np.maximum.accumulate(np.clip(np.cumsum(energy) / total, 0, 1)).astype(np.float32)
    tau[-1] = 1
    return tau


def prepare_trial(raw, corrected, time):
    raw, corrected = np.asarray(raw, np.complex64), np.asarray(corrected, np.complex64)
    time = np.asarray(time, np.float64)
    if raw.shape != (RX, PACKETS, BINS) or corrected.shape != raw.shape or time.shape != (PACKETS,):
        raise ValueError("expected 3 x 600 x 56 CSI and 600 timestamps in seconds")
    if not np.isfinite(raw).all() or not np.isfinite(corrected).all():
        raise ValueError("interpolate missing CSI before feature extraction")
    omega = compute_ptd(raw, time)
    amp, amp_delta = amplitude_inputs(corrected)
    trial = {
        "omega": omega,
        "tau": motion_progress(omega),
        "amp": amp,
        "amp_delta": amp_delta,
    }
    validate_trial(trial)
    return trial


def from_csv(paths):
    if len(paths) != RX or len({Path(p).resolve() for p in paths}) != RX:
        raise ValueError("three distinct receiver CSV files are required")
    receivers = [load_receiver(p) for p in paths]
    seq, time = master_timeline(receivers)
    raw, corrected = zip(*(reconstruct(df, seq, time) for df in receivers))
    return prepare_trial(raw, corrected, time)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Preprocess CSI from three receivers")
    parser.add_argument("receivers", nargs=3)
    parser.add_argument("-o", "--output", required=True)
    args = parser.parse_args()
    np.savez(args.output, **from_csv(args.receivers))
