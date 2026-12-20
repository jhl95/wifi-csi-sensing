import importlib.util
import tempfile
import unittest
from pathlib import Path

import numpy as np

from far_rc import preprocess as pre
from far_rc import reservoir as rc
from far_rc import kernel


def synthetic_trial(seed):
    rng = np.random.default_rng(seed)
    raw = (rng.normal(size=(3, 600, 56)) + 1j * rng.normal(size=(3, 600, 56))).astype(np.complex64)
    return pre.prepare_trial(raw, raw * 1.5, np.arange(600) * 0.01)


class PreprocessTests(unittest.TestCase):
    def test_common_phase_rejection(self):
        t = np.arange(600) * 0.01
        raw = np.broadcast_to(np.exp(1j * 7 * t)[None, :, None], (3, 600, 56)).copy()
        trial = pre.prepare_trial(raw, np.ones_like(raw), t)
        np.testing.assert_allclose(trial["omega"], 0, atol=2e-5)
        np.testing.assert_allclose(trial["amp_delta"], 0, atol=1e-5)

    def test_polar_interpolation(self):
        t = np.arange(3, dtype=float)
        data = np.broadcast_to(
            np.array([1 + 0j, np.nan + 1j * np.nan, -4 + 0j], np.complex64)[:, None], (3, 56)
        ).copy()
        out = pre.interpolate_csi(data, t)
        np.testing.assert_allclose(out[1], 2j, atol=1e-6)
        np.testing.assert_array_equal(out[[0, 2]], data[[0, 2]])

    def test_progress_and_amplitude(self):
        omega = np.zeros((3, 599, 56), np.float32)
        np.testing.assert_array_equal(
            pre.motion_progress(omega), np.linspace(0, 1, 599, dtype=np.float32)
        )
        omega[:, 300:] = 2
        tau = pre.motion_progress(omega)
        self.assertEqual(tau[299], 0)
        self.assertEqual(tau[300], 1)
        corrected = np.broadcast_to(np.arange(1, 601)[None, :, None], (3, 600, 56)).astype(
            np.complex64
        )
        amp, delta = pre.amplitude_inputs(corrected)
        sd = np.arange(1, 601).std()
        np.testing.assert_allclose(amp[:, 0], (2 - 300.5) / sd, atol=1e-6)
        np.testing.assert_allclose(delta, 1 / sd, atol=1e-6)

    def test_missing_receiver_and_bad_tau(self):
        trial = synthetic_trial(1)
        trial["omega"] = trial["omega"][:1]
        with self.assertRaises(ValueError):
            pre.validate_trial(trial)
        trial = synthetic_trial(1)
        trial["tau"][10] = 1.1
        with self.assertRaises(ValueError):
            pre.validate_trial(trial)

    def test_csv_alignment_and_gain(self):
        import pandas as pd

        seq = np.arange(500, 1100)
        frame = pd.DataFrame(
            dict(
                packet_index=np.arange(200, 800),
                expected_tx_sequence=seq,
                received=1,
                tx_sequence=seq,
                transmitter_tick=seq,
                compensation_factor=2.0,
            )
        )
        cols = {
            f"raw_{iq}{b}": np.ones(600) if iq == "i" else np.zeros(600)
            for b in pre.ACTIVE_BINS
            for iq in ("i", "q")
        }
        frame = pd.concat([frame, pd.DataFrame(cols)], axis=1)
        receivers = [frame.copy() for _ in range(3)]
        for df in receivers:
            df.loc[[0, 25, 599], "received"] = 0
        s, t = pre.master_timeline(receivers)
        np.testing.assert_array_equal(s, seq)
        np.testing.assert_allclose(t, np.arange(600) * 0.01)
        raw, corr = pre.reconstruct(receivers[0], s, t)
        np.testing.assert_allclose(raw, 1)
        np.testing.assert_allclose(corr, 2)
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"rx{i}.csv" for i in range(3)]
            for df, path in zip(receivers, paths):
                df.to_csv(path, index=False)
            trial = pre.from_csv(paths)
            np.testing.assert_allclose(trial["omega"], 0, atol=1e-6)
            with self.assertRaises(ValueError):
                pre.from_csv([paths[0]] * 3)


class ReservoirTests(unittest.TestCase):
    def test_frequency_bank(self):
        hists = np.ones((5, 16384), np.int64)
        bank, width = rc.frequency_bank(hists, 100, 80)
        self.assertEqual(rc.block_sizes(80), [40, 8, 8, 8, 8, 8])
        self.assertTrue((width > 0).all())
        start = 0
        for n in rc.block_sizes(80):
            np.testing.assert_array_equal(bank[start : start + n], -bank[start : start + n][::-1])
            start += n

    @unittest.skipUnless(importlib.util.find_spec("torch"), "PyTorch required")
    def test_topology(self):
        _, _, rec, weights = rc.topology("P", 80)
        start = 0
        for n in rc.block_sizes(80):
            self.assertTrue(
                (
                    (rec[:, start : start + n] >= start) & (rec[:, start : start + n] < start + n)
                ).all()
            )
            start += n
        self.assertTrue((np.abs(weights) == 0.5).all())
        a = rc.topology("A", 64)
        for x, y in zip(a, rc.topology("A", 64)):
            np.testing.assert_array_equal(x, y)
        self.assertFalse(np.array_equal(a[0], rc.topology("TP", 64)[0]))

    def test_pool_and_rx_aggregation(self):
        states = np.array([[[1], [2], [3]], [[3], [4], [5]]], np.float32)
        f = rc.pool(states, np.array([0, 1], np.float32))
        self.assertEqual(f.shape, (3, 20))
        np.testing.assert_allclose(f[:, 0], [2, 3, 4])
        np.testing.assert_allclose(f[:, 1], 1)
        np.testing.assert_array_equal(f[:, 8:16], 0)
        np.testing.assert_allclose(kernel.aggregate_receivers(f)[:, 0], [3, 3, np.sqrt(2 / 3)])
        np.testing.assert_array_equal(
            kernel.aggregate_receivers(f), kernel.aggregate_receivers(f[::-1])
        )

    def test_histogram_training_only(self):
        trials = [synthetic_trial(i) for i in range(5)]
        hists, scale = rc.fit_histograms(trials, np.arange(5))
        self.assertEqual(hists.sum(), 5 * 3 * 599 * 56)
        self.assertGreater(scale, 0)
        np.testing.assert_array_equal(hists.sum(axis=1), np.full(5, 3 * 599 * 56))

    @unittest.skipUnless(importlib.util.find_spec("torch"), "PyTorch required")
    def test_tp_anchor_response(self):
        omega = np.zeros((3, 3, 56), dtype=np.float32)
        omega[:, 1, 0] = 1
        tau = np.array([0, 0.5, 1], dtype=np.float32)
        params = dict(N_TP=1, lambda_TP=1, rho_TP=0, g_TP=1, c_sigma=1)
        index = np.array([[0]])
        weights = np.ones((1, 1), dtype=np.float32)
        topology = (index, weights, index, weights)
        bank = np.zeros(1, dtype=np.float32)
        width = np.ones(1, dtype=np.float32)

        proximity, signed = rc.branch_features(
            {"omega": omega, "tau": tau}, "TP", params, topology, bank, width, 1.0
        )
        shape = (3, 3, 1)
        expected_l = np.broadcast_to(np.array([1, 0.5, 0.5], np.float32)[:, None, None], shape)
        expected_s = np.broadcast_to(np.array([0, 0.5, -0.5], np.float32)[:, None, None], shape)
        np.testing.assert_array_equal(proximity, rc.pool(expected_l, tau))
        np.testing.assert_array_equal(signed, rc.pool(expected_s, tau))


class ModelTests(unittest.TestCase):
    def test_kernel_train_centering(self):
        rng = np.random.default_rng(4)
        train = {k: rng.normal(size=(5, 3, 8)).astype(np.float32) for k in kernel.FEATURE_KEYS}
        test = {k: rng.normal(size=(2, 3, 8)).astype(np.float32) for k in kernel.FEATURE_KEYS}
        p = dict(w_P=1.0, w_TP=0.5, w_TA=0.5, alpha=0.01)
        state = kernel.fit_readout(train, np.arange(5), p)
        scores = kernel.score_readout(test, train, p, state)
        k = kernel.fused_kernel(train, train, p, state["scales"]).astype(np.float64)
        cross = kernel.fused_kernel(test, train, p, state["scales"]).astype(np.float64)
        centered = k - k.mean(0) - k.mean(1)[:, None] + k.mean()
        expected = (cross - cross.mean(1)[:, None] - k.mean(0) + k.mean()) @ np.linalg.solve(
            centered + p["alpha"] * np.eye(5), np.eye(5) - 0.2
        ) + 0.2
        np.testing.assert_allclose(scores, expected, atol=1e-10)
        single = {key: v[:1] for key, v in test.items()}
        np.testing.assert_allclose(
            kernel.score_readout(single, train, p, state)[0], scores[0], atol=1e-6
        )

    @unittest.skipUnless(importlib.util.find_spec("torch"), "PyTorch required")
    def test_features_and_readout(self):
        trials = [synthetic_trial(i) for i in range(5)]
        params = dict(w_P=1.0, w_TP=0.5, w_TA=0.5, alpha=0.01, c_sigma=1.0)
        for branch in rc.BRANCHES:
            params.update(
                {
                    f"N_{branch}": 80,
                    f"lambda_{branch}": 0.5,
                    f"rho_{branch}": 0.5,
                    f"g_{branch}": 1.0,
                }
            )
        params["N_TP"] = 96
        labels = np.arange(5)
        hists, scale = rc.fit_histograms(trials, labels)
        topo = {b: rc.topology(b, params["N_" + b]) for b in rc.BRANCHES}
        anchors = rc.frequency_bank(hists, scale, params["N_P"])

        def features(trial):
            return rc.extract_features(trial, params, hists, scale, topo, anchors)

        samples = [features(trial) for trial in trials]
        self.assertEqual(kernel.GROUPS, (("P_L", "P_S"), ("A",), ("TP_L", "TP_S"), ("TA",)))
        self.assertEqual(tuple(samples[0]), kernel.FEATURE_KEYS)

        tp_anchors = rc.frequency_bank(hists, scale, params["N_TP"])
        with_saved_anchors = rc.extract_features(
            trials[0], params, None, scale, topo, anchors, tp_anchors=tp_anchors
        )
        for key, value in samples[0].items():
            np.testing.assert_array_equal(with_saved_anchors[key], value)

        train = {key: np.stack([s[key] for s in samples]) for key in kernel.FEATURE_KEYS}
        for key, f in train.items():
            n = 96 if key in ("TP_L", "TP_S") else 80
            self.assertEqual(f.shape, (5, 3, n * 20))
            self.assertTrue(np.isfinite(f).all())
        readout = kernel.fit_readout(train, labels, params)
        query = {key: value[None] for key, value in features(synthetic_trial(42)).items()}
        scores = kernel.score_readout(query, train, params, readout)
        self.assertEqual(scores.shape, (1, 5))
        self.assertTrue(np.isfinite(scores).all())


if __name__ == "__main__":
    unittest.main()
