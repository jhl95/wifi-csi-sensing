import numpy as np

from far_rc.preprocess import BINS, CLASSES, validate_trial

EDGES = np.linspace(0, 400, 16385)
BRANCHES = ("P", "A", "TP", "TA")
ANCHOR_BRANCHES = ("P", "TP")


def histogram_quantiles(hist, probs):
    cdf = np.cumsum(hist, dtype=np.float64)
    if cdf[-1] <= 0:
        raise ValueError("empty PTD histogram")
    target = np.asarray(probs) * cdf[-1]
    i = np.clip(np.searchsorted(cdf, target), 0, len(hist) - 1)
    prev = np.where(i > 0, cdf[i - 1], 0)
    count = hist[i]
    frac = np.divide(target - prev, count, out=np.full_like(target, 0.5), where=count > 0)
    return (EDGES[i] + np.clip(frac, 0, 1) * (EDGES[i + 1] - EDGES[i])).astype(np.float32)


def fit_histograms(trials, labels):
    hists = np.zeros((len(CLASSES), len(EDGES) - 1), dtype=np.int64)
    for trial, label in zip(trials, labels, strict=True):
        trial = validate_trial(trial)
        v = np.minimum(np.abs(trial["omega"]), EDGES[-1])
        hists[label] += np.histogram(v, bins=EDGES)[0]
    shared = hists.sum(axis=0)
    return hists, max(float(histogram_quantiles(shared, [0.95])[0]), 1e-6)


def block_sizes(n):
    if n % 4 or n < 40:
        raise ValueError("anchor node count must be divisible by four and >= 40")
    shared = n // 2
    pairs, extra = divmod((n - shared) // 2, len(CLASSES))
    return [shared] + [2 * (pairs + (i < extra)) for i in range(len(CLASSES))]


def frequency_bank(hists, scale, n):
    banks, widths = [], []
    for hist, size in zip([hists.sum(axis=0), *hists], block_sizes(n)):
        pos = size // 2
        tail = min(max(round(0.2 * pos), 1), pos - 1)
        probs = np.sort(
            np.r_[np.linspace(0.02, 0.98, pos - tail), 1 - np.geomspace(0.018, 0.001, tail)]
        )
        positive = histogram_quantiles(hist, probs)
        bank = np.sort(np.r_[-positive[::-1], positive]).astype(np.float32)
        width = np.empty_like(bank)
        width[0], width[-1] = bank[1] - bank[0], bank[-1] - bank[-2]
        width[1:-1] = (bank[2:] - bank[:-2]) / 2
        banks.append(bank / scale)
        widths.append(np.maximum(width, 1e-4) / scale)
    return np.concatenate(banks), np.concatenate(widths)


def topology(branch, n):
    import torch

    def generator(seed):
        return torch.Generator(device="cpu").manual_seed(seed)

    def edges(g, limit, size):
        idx = torch.randint(0, limit, (4, size), generator=g, dtype=torch.long)
        signs = torch.randint(0, 2, (4, size), generator=g, dtype=torch.int8)
        return idx.numpy(), (signs.float() * 2 - 1).numpy() / 2

    if branch == "P":
        inputs, indices, weights = [], [], []
        start = 0
        for block, size in enumerate(block_sizes(n)):
            g = generator(2026 + 300000 + 10000 * block + n)
            idx, w = edges(g, size, size)
            # 37 and 56 are coprime: cycle through all active bins.
            inputs.append(np.arange(size) * 37 % BINS)
            indices.append(idx + start)
            weights.append(w)
            start += size
        return (
            np.concatenate(inputs),
            None,
            np.concatenate(indices, axis=1),
            np.concatenate(weights, axis=1),
        )
    g = generator(2026 + {"A": 400000, "TP": 500000, "TA": 600000}[branch] + n)
    idx, w = edges(g, BINS, n)
    rec, rw = edges(g, n, n)
    return idx, w, rec, rw


def pool(states, tau):
    # Pool the whole trial, then the four motion segments.
    segments = np.minimum((tau * 4).astype(int), 3)
    features = []
    for data in [states, *(states[segments == j] for j in range(4))]:
        if len(data) == 0:
            features.extend([np.zeros(states.shape[1:], np.float32)] * 4)
            continue
        # Match the sequential float32 sums used in the experiment.
        mean = np.cumsum(data, axis=0)[-1] / np.float32(len(data))
        sq = np.cumsum(data * data, axis=0)[-1] / np.float32(len(data))
        std = np.sqrt(np.maximum(sq - mean * mean, 0) + 1e-8)
        features.extend([mean, std, data.max(axis=0), data.min(axis=0)])
    return np.concatenate(features, axis=1)


def branch_features(trial, branch, params, topo, bank, width, scale):
    import torch

    n = params["N_" + branch]
    leak = float(params["lambda_" + branch])
    rho = float(params["rho_" + branch])
    gain = float(params["g_" + branch])
    idx, iw, rec, rw = [torch.as_tensor(a) if a is not None else None for a in topo]

    if branch in ("P", "TP"):
        u = torch.as_tensor(trial["omega"]) / scale
        if branch == "TP":
            u = torch.diff(u, dim=1, prepend=u[:, :1])
    else:
        u = torch.as_tensor(trial["amp" if branch == "A" else "amp_delta"])

    def drive(x, indices, weights):
        out = torch.zeros((3, n), dtype=torch.float32)
        for j, w in zip(indices, weights):
            out.add_(x.index_select(1, j) * w)
        return out

    anchored = branch in ANCHOR_BRANCHES
    # Keep float32 updates for narrow anchors.
    h = torch.zeros((3, n), dtype=torch.float32)
    states = torch.empty((u.shape[1], 3, n), dtype=torch.float32)
    if anchored:
        affinity_state = torch.zeros_like(h)
        affinity = torch.empty_like(states)
        bank = torch.as_tensor(bank)
        width = torch.clamp(params["c_sigma"] * torch.as_tensor(width), min=1e-6)

    for k in range(u.shape[1]):
        x = u[:, k]
        inp = x.index_select(1, idx) if branch == "P" else drive(x, idx, iw)
        excitation = gain * inp + rho * drive(h, rec, rw)
        if anchored:
            delta = (excitation - bank) / width
            denom = 1 + delta * delta
            affinity_state.mul_(1 - leak).add_(1 / denom, alpha=leak)
            h.mul_(1 - leak).add_(delta / denom, alpha=leak)
            affinity[k] = affinity_state
        else:
            h.mul_(1 - leak).add_(torch.tanh(excitation), alpha=leak)
        states[k] = h
    if anchored:
        return pool(affinity.numpy(), trial["tau"]), pool(states.numpy(), trial["tau"])
    return (pool(states.numpy(), trial["tau"]),)


def extract_features(trial, params, hists, scale, topologies=None, anchors=None, *, tp_anchors=None):
    from far_rc.kernel import aggregate_receivers

    trial = validate_trial(trial)
    if topologies is None:
        topologies = {b: topology(b, params["N_" + b]) for b in BRANCHES}
    if hists is None and (anchors is None or tp_anchors is None):
        raise ValueError("provide training histograms or both P and TP anchor banks")
    if anchors is None:
        anchors = frequency_bank(hists, scale, params["N_P"])
    if tp_anchors is None:
        tp_anchors = frequency_bank(hists, scale, params["N_TP"])

    banks = {"P": anchors, "TP": tp_anchors}
    features = {}
    for branch in BRANCHES:
        bank, width = banks.get(branch, (None, None))
        pooled = branch_features(trial, branch, params, topologies[branch], bank, width, scale)
        keys = (f"{branch}_L", f"{branch}_S") if branch in ANCHOR_BRANCHES else (branch,)
        for key, f in zip(keys, pooled):
            features[key] = aggregate_receivers(f)
    return features
