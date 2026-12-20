import numpy as np

GROUPS = (("P_L", "P_S"), ("A",), ("TP_L", "TP_S"), ("TA",))
FEATURE_KEYS = tuple(k for group in GROUPS for k in group)


def aggregate_receivers(features):
    if features.ndim != 2 or features.shape[0] != 3:
        raise ValueError("expected three independent RX feature vectors")
    return np.stack(
        (features.mean(axis=0), np.median(features, axis=0), features.std(axis=0, ddof=0))
    ).astype(np.float32)


def branch_gram(left, right, group):
    # Sum receiver statistics and the L/S components of each anchored branch.
    result = None
    for key in group:
        a, b = left[key], right[key]
        k = a[:, 0] @ b[:, 0].T
        for i in (1, 2):
            k += a[:, i] @ b[:, i].T
        result = k if result is None else result + k
    return result


def centered_energy(k):
    k = k.astype(np.float64)
    energy = float(np.trace(k) / len(k) - k.mean())
    return energy if np.isfinite(energy) and energy >= 1e-12 else 1.0


def weights(params):
    return np.array([params["w_P"], 1, params["w_TP"], params["w_TA"]], np.float32)


def fused_kernel(left, right, params, scales):
    w = weights(params)
    result = None
    for group, scale, weight in zip(GROUPS, scales, w):
        k = (branch_gram(left, right, group) / float(scale)).astype(np.float32)
        result = weight * k if result is None else result + weight * k
    return (result / w.sum()).astype(np.float32)


def fit_readout(features, labels, params):
    # Fit the kernel scales and centering terms on the training set.
    scales = np.array([centered_energy(branch_gram(features, features, g)) for g in GROUPS])
    k = fused_kernel(features, features, params, scales).astype(np.float64)
    mean = k.mean(axis=0)
    grand = float(k.mean())
    centered = k - mean[None, :] - mean[:, None] + grand
    y = np.eye(5, dtype=np.float64)[labels]
    y_mean = y.mean(axis=0)
    dual = np.linalg.solve(centered + params["alpha"] * np.eye(len(y)), y - y_mean)
    return {
        "scales": scales,
        "kernel_mean": mean,
        "kernel_grand": np.array(grand),
        "y_mean": y_mean,
        "dual": dual,
    }


def score_readout(features, train_features, params, readout):
    k = fused_kernel(features, train_features, params, readout["scales"]).astype(np.float64)
    k = (
        k
        - k.mean(axis=1, keepdims=True)
        - readout["kernel_mean"][None, :]
        + readout["kernel_grand"]
    )
    return k @ readout["dual"] + readout["y_mean"]
