import importlib
import unittest
from unittest.mock import patch

import numpy as np

from predictive_deep import (
    DeepLearningDependencyError,
    DeepLearningUnsupportedError,
    MAX_DEEP_EPOCHS,
    MAX_DEEP_ROWS,
    MAX_FORECAST_HORIZON,
    _anomaly_configs,
    _sequence_configs,
    search_torch_autoencoder_anomaly,
    search_torch_sequence_forecaster,
    search_torch_tabular,
    select_torch_device,
)


class OptionalDependencyTests(unittest.TestCase):
    @patch("predictive_deep.importlib.import_module", side_effect=ModuleNotFoundError("torch"))
    def test_missing_torch_has_an_explicit_error(self, _import):
        with self.assertRaises(DeepLearningDependencyError):
            search_torch_tabular([[1], [2], [3]], [1, 2, 3], task="regression")

    @patch("predictive_deep._require_torch")
    def test_unavailable_requested_gpu_does_not_fail_silently(self, require_torch):
        torch = require_torch.return_value
        torch.cuda.is_available.return_value = False
        torch.backends.mps.is_available.return_value = False
        with self.assertRaises(DeepLearningUnsupportedError):
            select_torch_device("cuda:1", allow_cpu_fallback=False)
        self.assertEqual(select_torch_device("cuda:1"), "cpu")
        self.assertEqual(select_torch_device("auto"), "cpu")

    def test_bounds_are_validated_before_training(self):
        with patch("predictive_deep._require_torch", return_value=object()):
            with self.assertRaisesRegex(DeepLearningUnsupportedError, "max_epochs"):
                search_torch_tabular([], [], task="regression", max_epochs=MAX_DEEP_EPOCHS + 1)
            with self.assertRaisesRegex(DeepLearningUnsupportedError, "max_rows"):
                search_torch_tabular([], [], task="regression", max_rows=MAX_DEEP_ROWS + 1)

    def test_unsupported_input_and_tasks_are_clear(self):
        with patch("predictive_deep._require_torch", return_value=object()):
            with self.assertRaisesRegex(DeepLearningUnsupportedError, "regression or classification"):
                search_torch_tabular([[1], [2], [3]], [1, 2, 3], task="clustering")
        with self.assertRaisesRegex(DeepLearningUnsupportedError, "lookback"):
            search_torch_sequence_forecaster(range(10), lookback=MAX_DEEP_ROWS)

    def test_non_numeric_and_large_feature_tables_are_rejected(self):
        with patch("predictive_deep._require_torch", return_value=object()):
            with self.assertRaisesRegex(DeepLearningUnsupportedError, "finite numeric"):
                search_torch_tabular(
                    [["red"], ["blue"], ["green"]], [1, 2, 3], task="regression", device="cpu"
                )
            with self.assertRaisesRegex(DeepLearningUnsupportedError, "features"):
                search_torch_tabular(
                    np.ones((3, 257)), [1, 2, 3], task="regression", device="cpu"
                )

    def test_new_sequence_architectures_are_validated_and_bounded(self):
        for kind in ("lstm", "gru", "cnn", "1d_cnn", "transformer"):
            configs = _sequence_configs(
                (kind,), {"hidden_size": [8], "depth": [1]}, 1, 42
            )
            self.assertEqual(len(configs), 1)
            self.assertEqual(configs[0]["model_type"], "cnn" if kind == "1d_cnn" else kind)
        with self.assertRaisesRegex(DeepLearningUnsupportedError, "Unsupported sequence"):
            _sequence_configs(("rnn",), None, 1, 42)
        with self.assertRaisesRegex(DeepLearningUnsupportedError, "horizon"):
            search_torch_sequence_forecaster(range(100), horizon=MAX_FORECAST_HORIZON + 1)

    def test_autoencoder_search_space_is_bounded_and_input_checked(self):
        self.assertEqual(
            len(_anomaly_configs({"hidden_size": [8], "latent_size": [2]}, 1, 42)),
            1,
        )
        with self.assertRaisesRegex(DeepLearningUnsupportedError, "contamination"):
            search_torch_autoencoder_anomaly([[1], [2], [3]], contamination=0.5)
        with self.assertRaisesRegex(DeepLearningUnsupportedError, "finite numeric"):
            with patch("predictive_deep.select_torch_device", return_value="cpu"):
                with patch("predictive_deep._require_torch", return_value=object()):
                    search_torch_autoencoder_anomaly([["x"], ["y"], ["z"]])

    @patch("predictive_deep.importlib.import_module", side_effect=ModuleNotFoundError("torch"))
    def test_new_public_apis_report_missing_torch(self, _import):
        with self.assertRaises(DeepLearningDependencyError):
            search_torch_sequence_forecaster(np.arange(20), lookback=4, horizon=2)
        with self.assertRaises(DeepLearningDependencyError):
            search_torch_autoencoder_anomaly(np.arange(30).reshape(10, 3))


@unittest.skipUnless(importlib.util.find_spec("torch"), "optional torch dependency is not installed")
class TorchTrainingTests(unittest.TestCase):
    def test_tabular_regression_is_deterministic_and_bounded(self):
        rng = np.random.default_rng(3)
        X = rng.normal(size=(40, 3))
        y = X[:, 0] * 3 - X[:, 1]
        kwargs = dict(
            task="regression", model_types=("mlp",), max_trials=1, max_rows=40,
            max_epochs=3, device="cpu", search_space={"hidden_size": [8], "depth": [1],
                                                     "dropout": [0], "batch_size": [20],
                                                     "learning_rate": [0.01]}
        )
        first = search_torch_tabular(X, y, **kwargs)
        second = search_torch_tabular(X, y, **kwargs)
        np.testing.assert_allclose(first.best_bundle.predict(X[:4]), second.best_bundle.predict(X[:4]))
        self.assertEqual(first.trials_run, 1)
        self.assertEqual(first.best_bundle.task, "regression")

    def test_classification_and_sequence_predictions(self):
        X = np.arange(120, dtype=float).reshape(30, 4)
        y = np.where(X[:, 0] < 60, "low", "high")
        classification = search_torch_tabular(
            X, y, task="classification", model_types=("mlp",), max_trials=1, max_epochs=2,
            device="cpu", search_space={"hidden_size": [8], "depth": [1]}
        )
        self.assertEqual(classification.best_bundle.predict(X[:2]).shape, (2, 2))
        sequence = search_torch_sequence_forecaster(
            np.sin(np.arange(36) / 3), lookback=6, horizon=3, model_types=("mlp",),
            max_trials=1, max_epochs=2, device="cpu"
        )
        self.assertEqual(len(sequence["predictions"]), 3)

    def test_all_sequence_architectures_produce_forecasts(self):
        values = np.sin(np.arange(48) / 4)
        for kind in ("lstm", "gru", "cnn", "transformer"):
            with self.subTest(kind=kind):
                result = search_torch_sequence_forecaster(
                    values, lookback=8, horizon=2, model_types=(kind,),
                    max_trials=1, max_epochs=2, device="cpu",
                    search_space={"hidden_size": [8], "depth": [1],
                                  "n_heads": [2], "kernel_size": [3],
                                  "dropout": [0], "batch_size": [20],
                                  "learning_rate": [0.01]},
                )
                self.assertEqual(result["search"].best_bundle.model_type, kind)
                self.assertEqual(len(result["predictions"]), 2)

    def test_autoencoder_anomaly_scorer_predictions_are_bounded(self):
        X = np.concatenate([
            np.random.default_rng(5).normal(size=(40, 4)),
            [[10, 10, 10, 10], [-10, -10, -10, -10]],
        ])
        result = search_torch_autoencoder_anomaly(
            X, max_trials=1, max_epochs=3, device="cpu",
            search_space={"hidden_size": [8], "latent_size": [2],
                          "depth": [1], "dropout": [0], "batch_size": [20],
                          "learning_rate": [0.01]},
        )
        scores = result.best_bundle.score_samples(X)
        flags = result.best_bundle.predict(X)
        self.assertEqual(scores.shape, (len(X),))
        self.assertEqual(flags.shape, (len(X),))
        self.assertTrue(np.isfinite(scores).all())
        self.assertTrue(((flags == 0) | (flags == 1)).all())


if __name__ == "__main__":
    unittest.main()
