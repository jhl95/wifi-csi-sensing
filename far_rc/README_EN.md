# FAR-RC

FAR-RC classifies human activities from changes in CSI amplitude and phase. Using one TX and three RX devices, the research collected 600 packets per receiver (100 Hz, around 6 seconds) and analyzed 56 active subcarriers. The five classes are empty room, falling, sitting down, standing still and walking.

The following files implement the approach described in [Engineering portfolio](https://leejeongheon-engineering.jhl1346.workers.dev/#algorithm). [日本語](README.md)

| File | Implementation |
|---|---|
| [preprocess.py](preprocess.py) | Packet alignment and interpolation, common phase rotation removal, Phase Temporal Derivative (PTD), gain correction, cumulative motion energy (`motion_progress`) |
| [reservoir.py](reservoir.py) | Anchored L/S reservoirs for P and T_P, leaky-tanh reservoirs for A and T_A, and segment-level feature extraction |
| [kernel.py](kernel.py) | Cross-receiver mean, median and population standard deviation, kernel centering, normalization and fusion, kernel ridge regression (KRR) |

TX sequence numbers and ticks align the three receivers. Missing CSI is interpolated in log magnitude and unwrapped phase. The complex conjugate product of consecutive packets gives the phase difference. Its circular mean across subcarriers estimates the common rotation, which is subtracted before dividing by the packet interval to obtain PTD in rad/s. Gain-corrected amplitude is standardized per receiver and trial.

The paper uses anchored L/S for both P and T_P. P takes PTD normalized by the 95th percentile of absolute PTD in the training data, and T_P takes its temporal difference. Both compute the offset `d = (r - ω) / b` from the drive `r`, anchor position `ω` and width `b` to give the instantaneous proximity `L* = 1/(1+d²)` and signed response `S* = d/(1+d²)`. The leak rate mixes each response with its previous state. Each branch builds its banks from the training PTD distribution using its own node count: one common bank and five activity-specific banks. Inference evaluates all six banks without using the trial label. A and T_A use leaky-tanh reservoirs for amplitude and its temporal difference.

For each RX, the reservoir states are summarized by their mean, standard deviation, maximum and minimum over the full trial and four segments defined by cumulative motion energy. The kernel combines `P_L` and `P_S` within P, and `TP_L` and `TP_S` within T_P. The four branch kernels are centered and normalized using training statistics and combined with weights for five-class KRR. Inference reuses the training anchors and kernel statistics.

## Research paper results

For E1 (regular indoor environment), one of eight participants at a time was held out for evaluation, with training on the remaining seven (LOSO: Leave-One-Subject-Out).

| Evaluation | Correct / trials | Accuracy |
|---|---:|---:|
| E1 regular indoor, 8-participant cross-validation | 563 / 600 | 93.83% |
| E2 soundproof room, 3 participants from E1 | 216 / 225 | 96.00% |
| Additional participant, E1 | 68 / 75 | 90.67% |
| Same additional participant, E2 | 72 / 75 | 96.00% |

For each E1 split, preprocessing reference values and classifiers were determined from the training data. The model for E2 and additional participant evaluation was trained on all E1 data. Hyperparameter selection used validation results from E1 and E2. The additional participant was a follow-up evaluation with some results reviewed in advance.

In E2, 44 of 45 falls (97.78%) and 39 of 45 sitting-down trials (86.67%) were classified correctly. The confusion matrix also shows errors between sitting down and standing still.

This repository contains the preprocessing, feature extraction and kernel classification functions. Experimental data, trained models, optimized parameters and experiment scripts are maintained separately. The table reports the paper's results. The repository tests use synthetic inputs.

The code uses NumPy, pandas (CSV input) and PyTorch (reservoir computations). Run the module tests from the repository root:

```sh
python -m unittest discover -s tests -p test_far_rc.py -v
```
