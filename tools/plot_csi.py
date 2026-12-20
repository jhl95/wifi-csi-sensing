import argparse
from pathlib import Path

import numpy as np

from cloud.csi_packet import ACTIVE_BINS, decode_batch


def csi_matrix(packets, corrected=False):
    data = np.stack([p.corrected if corrected else p.raw for p in packets]).copy()
    for i, packet in enumerate(packets):
        if packet.first_word_invalid:
            data[i, 0] = complex(np.nan, np.nan)
        if corrected and not packet.gain_valid:
            data[i] = complex(np.nan, np.nan)
    return data


def plot_capture(packets, output, corrected=False, title=None):
    from matplotlib import pyplot as plt

    data = csi_matrix(packets, corrected)
    if not np.isfinite(data).any():
        raise ValueError("no valid CSI values to plot")
    fig, axes = plt.subplots(2, 1, figsize=(10, 6), sharex=True, layout="constrained")
    for ax, values, panel_title, cmap, limits in [
        (axes[0], np.abs(data), "Magnitude", "viridis", {}),
        (
            axes[1],
            np.angle(data),
            "Wrapped phase (rad)",
            "twilight",
            {"vmin": -np.pi, "vmax": np.pi},
        ),
    ]:
        image = ax.imshow(
            values.T, aspect="auto", origin="lower", interpolation="nearest", cmap=cmap, **limits
        )
        ax.set_ylabel("Active FFT bin")
        ax.set_title(panel_title)
        ticks = [0, 13, 27, 28, 41, 55]
        ax.set_yticks(ticks, ACTIVE_BINS[ticks])
        fig.colorbar(image, ax=ax)
    axes[1].set_xlabel("Record index")
    mode = "gain-corrected CSI" if corrected else "raw CSI"
    fig.suptitle(title or f"{mode} (magnitude and phase)")
    try:
        fig.savefig(output, format="png", dpi=150)
    finally:
        plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description="Plot CSI magnitude and phase")
    parser.add_argument("file", type=Path)
    parser.add_argument("-o", "--output", required=True, type=Path)
    parser.add_argument("--corrected", action="store_true")
    parser.add_argument("--title", help="figure title")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".png":
        parser.error("output must be a .png file")
    try:
        plot_capture(decode_batch(args.file.read_bytes()), args.output, args.corrected, args.title)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
