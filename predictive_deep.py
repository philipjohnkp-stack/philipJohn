"""Optional, bounded PyTorch candidates for predictive analytics.

PyTorch is intentionally imported only when a training or prediction operation
needs it, so the rest of the application remains usable without the extra
dependency. Inputs to this module are expected to be model-ready numeric
features (for example, output from predictive.FeatureSpec.transform).
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import importlib
import itertools
import os
import random
from typing import Any, Mapping, Optional, Sequence

# Set before NumPy/PyTorch are imported so restricted containers do not create OpenMP worker pools.
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
import pandas as pd


MAX_DEEP_ROWS = 50_000
MAX_DEEP_FEATURES = 256
MAX_DEEP_EPOCHS = 100
MAX_DEEP_TRIALS = 16
MAX_SEARCH_SPACE_CONFIGS = 256
MAX_SEQUENCE_LENGTH = 512
MAX_FORECAST_HORIZON = 120
DEFAULT_SEED = 42
SEQUENCE_MODEL_TYPES = ("mlp", "lstm", "gru", "cnn", "transformer")


class DeepLearningError(RuntimeError):
    """Base error for the optional deep-learning API."""


class DeepLearningDependencyError(DeepLearningError):
    """PyTorch is needed for this operation but is not installed."""


class DeepLearningUnsupportedError(DeepLearningError):
    """The requested task, model, device, or data shape is unsupported."""


def _require_torch():
    # Deep jobs are bounded for the shared web process and must not create OpenMP worker pools.
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    try:
        torch = importlib.import_module("torch")
        torch.set_num_threads(1)
        return torch
    except (ImportError, ModuleNotFoundError) as exc:
        raise DeepLearningDependencyError(
            "PyTorch candidates were requested, but PyTorch is not installed. "
            "Install the optional 'torch' package to use deep learning."
        ) from exc


def select_torch_device(
    preference: str = "auto", *, allow_cpu_fallback: bool = True
) -> Any:
    """Select a deterministic device string, falling back to CPU when allowed.

    Supported preferences are ``auto``, ``cpu``, ``cuda``, ``cuda:N``, and
    ``mps``. In auto mode CUDA is preferred to MPS and then CPU.
    """
    torch = _require_torch()
    preference = str(preference or "auto").lower()
    if preference.startswith("cuda:"):
        suffix = preference.split(":", 1)[1]
        if not suffix.isdigit():
            raise DeepLearningUnsupportedError(f"Invalid CUDA device: {preference!r}.")
    elif preference not in {"auto", "cpu", "cuda", "mps"}:
        raise DeepLearningUnsupportedError(
            f"Unsupported PyTorch device {preference!r}; use auto, cpu, cuda, cuda:N, or mps."
        )

    if preference == "cpu":
        return "cpu"
    if preference in {"auto", "cuda"} or preference.startswith("cuda:"):
        cuda_available = bool(torch.cuda.is_available())
        if cuda_available:
            device = preference if preference.startswith("cuda:") else "cuda:0"
            index = int(device.split(":", 1)[1])
            if index < torch.cuda.device_count():
                return device
        if preference != "auto":
            if not allow_cpu_fallback:
                raise DeepLearningUnsupportedError(f"{preference} is unavailable on this host.")
            return "cpu"
    if preference in {"auto", "mps"}:
        mps = getattr(torch.backends, "mps", None)
        if mps is not None and bool(mps.is_available()):
            return "mps"
        if preference == "mps":
            if not allow_cpu_fallback:
                raise DeepLearningUnsupportedError("MPS is unavailable on this host.")
            return "cpu"
    return "cpu"


def _bounded_int(name: str, value: int, maximum: int, minimum: int = 1) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise DeepLearningUnsupportedError(f"{name} must be an integer.") from exc
    if not minimum <= number <= maximum:
        raise DeepLearningUnsupportedError(
            f"{name} must be between {minimum} and {maximum}; received {value!r}."
        )
    return number


def _feature_matrix(
    features: Any, expected_fill: Optional[dict[str, float]] = None
) -> tuple[np.ndarray, list[str], dict[str, float]]:
    if isinstance(features, pd.DataFrame):
        columns = [str(column) for column in features.columns]
        numeric = features.apply(pd.to_numeric, errors="coerce")
    else:
        array = np.asarray(features)
        if array.ndim != 2:
            raise DeepLearningUnsupportedError("Features must be a two-dimensional table.")
        columns = [f"feature_{index}" for index in range(array.shape[1])]
        numeric = pd.DataFrame(array, columns=columns).apply(pd.to_numeric, errors="coerce")
    if not columns:
        raise DeepLearningUnsupportedError("At least one numeric feature is required.")
    if len(columns) > MAX_DEEP_FEATURES:
        raise DeepLearningUnsupportedError(
            f"PyTorch candidates support at most {MAX_DEEP_FEATURES} features; received {len(columns)}."
        )
    matrix = numeric.to_numpy(dtype=np.float32)
    usable = np.isfinite(matrix).any(axis=0)
    if expected_fill:
        usable = usable | np.asarray([column in expected_fill for column in columns])
    if not usable.all():
        raise DeepLearningUnsupportedError("Every feature must contain at least one finite numeric value.")
    fill = {}
    for index, column in enumerate(columns):
        finite = matrix[np.isfinite(matrix[:, index]), index]
        fallback = expected_fill.get(column) if expected_fill else None
        value = float(fallback if fallback is not None else 0.0)
        if len(finite):
            value = float(np.nanmedian(finite))
        matrix[~np.isfinite(matrix[:, index]), index] = value
        fill[column] = value
    return matrix, columns, fill


def _sample_rows(
    X: np.ndarray, y: np.ndarray, max_rows: int, seed: int
) -> tuple[np.ndarray, np.ndarray, bool]:
    if len(X) <= max_rows:
        return X, y, False
    indices = np.random.default_rng(seed).choice(len(X), size=max_rows, replace=False)
    indices.sort()
    return X[indices], y[indices], True


def _encode_target(y: Any, task: str) -> tuple[np.ndarray, Optional[list[Any]], dict[str, Any]]:
    if task == "regression":
        values = pd.to_numeric(pd.Series(y), errors="coerce").to_numpy(dtype=np.float32)
        if not np.isfinite(values).all():
            raise DeepLearningUnsupportedError("Regression targets must contain only numeric, finite values.")
        mean, scale = float(values.mean()), float(values.std()) or 1.0
        return ((values - mean) / scale).astype(np.float32), None, {"mean": mean, "scale": scale}
    values = pd.Series(y, copy=False)
    codes, labels = pd.factorize(values, sort=True)
    if (codes < 0).any():
        raise DeepLearningUnsupportedError("Classification targets cannot contain missing values.")
    if not 2 <= len(labels) <= 50:
        raise DeepLearningUnsupportedError("Classification requires between 2 and 50 distinct target values.")
    return codes.astype(np.int64), [item.item() if hasattr(item, "item") else item for item in labels], {}


def _network(torch: Any, input_size: int, output_size: int, kind: str, hidden_size: int, depth: int, dropout: float):
    layers = []
    width = input_size
    activation = torch.nn.LeakyReLU(negative_slope=0.05) if kind == "deep_mlp" else torch.nn.ReLU()
    model_depth = max(1, depth + (1 if kind == "deep_mlp" else 0))
    for _ in range(model_depth):
        layers.extend([torch.nn.Linear(width, hidden_size), activation])
        if dropout:
            layers.append(torch.nn.Dropout(dropout))
        width = hidden_size
    layers.append(torch.nn.Linear(width, output_size))
    return torch.nn.Sequential(*layers)


def _set_deterministic(torch: Any, seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    if hasattr(torch, "use_deterministic_algorithms"):
        torch.use_deterministic_algorithms(True)
    if hasattr(torch.backends, "cudnn"):
        torch.backends.cudnn.benchmark = False
        torch.backends.cudnn.deterministic = True


@dataclass
class TorchCandidate:
    """A prediction bundle compatible with save/load systems that can pickle tensors."""

    task: str
    model_type: str
    parameters: dict[str, Any]
    feature_columns: list[str]
    feature_fill: dict[str, float]
    feature_mean: list[float]
    feature_scale: list[float]
    target: dict[str, Any]
    classes: Optional[list[Any]]
    state_dict: dict[str, Any]
    score: float
    metrics: dict[str, float]
    device: str
    rows_used: int
    sampled: bool
    seed: int

    @property
    def output_size(self) -> int:
        return len(self.classes or []) if self.classes else 1

    def _model(self, torch: Any):
        model = _network(
            torch, len(self.feature_columns), self.output_size, self.model_type,
            int(self.parameters["hidden_size"]), int(self.parameters["depth"]),
            float(self.parameters["dropout"]),
        )
        model.load_state_dict(self.state_dict)
        model.eval()
        return model

    def predict(self, features: Any) -> np.ndarray:
        torch = _require_torch()
        if isinstance(features, pd.DataFrame):
            if [str(column) for column in features.columns] != self.feature_columns:
                raise DeepLearningUnsupportedError("Prediction columns do not match the training feature columns.")
        matrix, columns, _ = _feature_matrix(features, self.feature_fill)
        if columns != self.feature_columns:
            raise DeepLearningUnsupportedError("Prediction columns do not match the training feature columns.")
        normalized = (matrix - np.asarray(self.feature_mean)) / np.asarray(self.feature_scale)
        tensor = torch.tensor(normalized, dtype=torch.float32)
        with torch.no_grad():
            output = self._model(torch)(tensor).numpy()
        if self.task == "regression":
            return output[:, 0] * self.target["scale"] + self.target["mean"]
        return torch.softmax(torch.tensor(output), dim=1).numpy()

    def predict_labels(self, features: Any) -> np.ndarray:
        probabilities = self.predict(features)
        if self.task != "classification":
            return probabilities
        return np.asarray(self.classes)[probabilities.argmax(axis=1)]


@dataclass
class TorchSearchResult:
    """Bounded model-search result; predictive.py can consume ``best_bundle``."""

    best_bundle: TorchCandidate
    candidates: list[dict[str, Any]]
    device: str
    rows_used: int
    sampled: bool
    trials_run: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "best_bundle": self.best_bundle,
            "candidates": self.candidates,
            "device": self.device,
            "rows_used": self.rows_used,
            "sampled": self.sampled,
            "trials_run": self.trials_run,
        }


def _sequence_model(
    torch: Any, kind: str, lookback: int, hidden_size: int,
    depth: int, dropout: float, n_heads: int, kernel_size: int
):
    if kind == "mlp":
        return torch.nn.Sequential(
            torch.nn.Linear(lookback, hidden_size),
            torch.nn.ReLU(),
            torch.nn.Linear(hidden_size, 1),
        )

    if kind in {"lstm", "gru"}:
        recurrent_type = torch.nn.LSTM if kind == "lstm" else torch.nn.GRU

        class RecurrentForecaster(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.recurrent = recurrent_type(
                    input_size=1, hidden_size=hidden_size, num_layers=depth,
                    batch_first=True, dropout=dropout if depth > 1 else 0.0,
                )
                self.output = torch.nn.Linear(hidden_size, 1)

            def forward(self, inputs):
                encoded, _ = self.recurrent(inputs.unsqueeze(-1))
                return self.output(encoded[:, -1])

        return RecurrentForecaster()

    if kind in {"cnn", "conv1d"}:
        kernel_size = min(kernel_size, lookback)

        class CNNForecaster(torch.nn.Module):
            def __init__(self):
                super().__init__()
                padding = kernel_size // 2
                self.conv = torch.nn.Conv1d(
                    1, hidden_size, kernel_size=kernel_size, padding=padding
                )
                self.activation = torch.nn.ReLU()
                self.pool = torch.nn.AdaptiveAvgPool1d(1)
                self.output = torch.nn.Linear(hidden_size, 1)

            def forward(self, inputs):
                encoded = self.pool(self.activation(self.conv(inputs.unsqueeze(1))))
                return self.output(encoded.squeeze(-1))

        return CNNForecaster()

    if kind == "transformer":
        class TransformerForecaster(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.input = torch.nn.Linear(1, hidden_size)
                encoder_layer = torch.nn.TransformerEncoderLayer(
                    d_model=hidden_size, nhead=n_heads,
                    dim_feedforward=hidden_size * 2, dropout=dropout,
                    batch_first=True,
                )
                self.encoder = torch.nn.TransformerEncoder(
                    encoder_layer, num_layers=depth
                )
                self.output = torch.nn.Linear(hidden_size, 1)

            def forward(self, inputs):
                encoded = self.encoder(self.input(inputs.unsqueeze(-1)))
                return self.output(encoded[:, -1])

        return TransformerForecaster()

    raise DeepLearningUnsupportedError(f"Unsupported sequence model type: {kind}.")


@dataclass
class TorchSequenceCandidate:
    """Trained bundle for recursive, univariate sequence forecasting."""

    task: str
    model_type: str
    parameters: dict[str, Any]
    lookback: int
    value_mean: float
    value_scale: float
    state_dict: dict[str, Any]
    score: float
    metrics: dict[str, float]
    device: str
    rows_used: int
    sampled: bool
    seed: int

    def _model(self, torch: Any):
        model = _sequence_model(
            torch, self.model_type, self.lookback,
            int(self.parameters["hidden_size"]), int(self.parameters["depth"]),
            float(self.parameters["dropout"]), int(self.parameters["n_heads"]),
            int(self.parameters["kernel_size"]),
        )
        model.load_state_dict(self.state_dict)
        model.eval()
        return model

    def predict(self, windows: Any) -> np.ndarray:
        torch = _require_torch()
        values = np.asarray(windows, dtype=np.float32)
        if values.ndim == 1:
            values = values.reshape(1, -1)
        if values.ndim != 2 or values.shape[1] != self.lookback:
            raise DeepLearningUnsupportedError(
                f"Prediction windows must have shape (rows, {self.lookback})."
            )
        normalized = (values - self.value_mean) / self.value_scale
        with torch.no_grad():
            output = self._model(torch)(torch.tensor(normalized)).numpy()[:, 0]
        return output * self.value_scale + self.value_mean


@dataclass
class TorchSequenceSearchResult:
    """Bounded comparison of sequence forecasting architectures."""

    best_bundle: TorchSequenceCandidate
    candidates: list[dict[str, Any]]
    device: str
    rows_used: int
    sampled: bool
    trials_run: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "best_bundle": self.best_bundle, "candidates": self.candidates,
            "device": self.device, "rows_used": self.rows_used,
            "sampled": self.sampled, "trials_run": self.trials_run,
        }


@dataclass
class TorchAnomalyCandidate:
    """Autoencoder bundle providing normalized reconstruction-error scores."""

    task: str
    model_type: str
    parameters: dict[str, Any]
    feature_columns: list[str]
    feature_fill: dict[str, float]
    feature_mean: list[float]
    feature_scale: list[float]
    state_dict: dict[str, Any]
    threshold: float
    score: float
    metrics: dict[str, float]
    device: str
    rows_used: int
    sampled: bool
    seed: int

    def _model(self, torch: Any):
        size = len(self.feature_columns)
        model = _autoencoder(
            torch, size, int(self.parameters["hidden_size"]),
            int(self.parameters["latent_size"]), int(self.parameters["depth"]),
            float(self.parameters["dropout"]),
        )
        model.load_state_dict(self.state_dict)
        model.eval()
        return model

    def score_samples(self, features: Any) -> np.ndarray:
        torch = _require_torch()
        if isinstance(features, pd.DataFrame):
            if [str(column) for column in features.columns] != self.feature_columns:
                raise DeepLearningUnsupportedError(
                    "Prediction columns do not match the training feature columns."
                )
        matrix, columns, _ = _feature_matrix(features, self.feature_fill)
        if columns != self.feature_columns:
            raise DeepLearningUnsupportedError(
                "Prediction columns do not match the training feature columns."
            )
        normalized = (matrix - np.asarray(self.feature_mean)) / np.asarray(self.feature_scale)
        with torch.no_grad():
            tensor = torch.tensor(normalized, dtype=torch.float32)
            reconstructed = self._model(torch)(tensor).numpy()
        return np.mean((normalized - reconstructed) ** 2, axis=1)

    def predict(self, features: Any) -> np.ndarray:
        """Return one for an anomaly and zero for an inlier."""
        return (self.score_samples(features) > self.threshold).astype(np.int64)


@dataclass
class TorchAnomalySearchResult:
    """Bounded search result for an autoencoder anomaly scorer."""

    best_bundle: TorchAnomalyCandidate
    candidates: list[dict[str, Any]]
    device: str
    rows_used: int
    sampled: bool
    trials_run: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "best_bundle": self.best_bundle, "candidates": self.candidates,
            "device": self.device, "rows_used": self.rows_used,
            "sampled": self.sampled, "trials_run": self.trials_run,
        }


def _search_configs(
    model_types: Sequence[str], search_space: Optional[Mapping[str, Sequence[Any]]],
    max_trials: int, seed: int
) -> list[dict[str, Any]]:
    models = list(dict.fromkeys(str(item).lower() for item in model_types))
    unsupported = sorted(set(models) - {"mlp", "deep_mlp"})
    if unsupported:
        raise DeepLearningUnsupportedError(f"Unsupported PyTorch model type(s): {', '.join(unsupported)}.")
    if not models:
        raise DeepLearningUnsupportedError("At least one model type is required.")
    space = {
        "hidden_size": [16, 32],
        "depth": [1, 2],
        "dropout": [0.0, 0.1],
        "learning_rate": [0.001],
        "batch_size": [64],
    }
    if search_space:
        invalid = sorted(set(search_space) - set(space))
        if invalid:
            raise DeepLearningUnsupportedError(f"Unsupported hyperparameter(s): {', '.join(invalid)}.")
        space.update({key: list(value) for key, value in search_space.items()})
        if any(not values for values in space.values()):
            raise DeepLearningUnsupportedError("Hyperparameter searches cannot contain empty value lists.")
    keys = sorted(space)
    configs = [
        {"model_type": model, **dict(zip(keys, values))}
        for model in models
        for values in itertools.product(*(space[key] for key in keys))
    ]
    if len(configs) > MAX_SEARCH_SPACE_CONFIGS:
        raise DeepLearningUnsupportedError(
            f"Search space has {len(configs)} configurations; the limit is {MAX_SEARCH_SPACE_CONFIGS}."
        )
    random.Random(seed).shuffle(configs)
    return configs[:max_trials]


def _train_candidate(
    torch: Any, X: np.ndarray, y: np.ndarray, task: str, labels: Optional[list[Any]],
    columns: list[str], fill: dict[str, float], target: dict[str, Any], config: dict[str, Any],
    epochs: int, device: str, seed: int, sampled: bool
) -> TorchCandidate:
    _set_deterministic(torch, seed)
    indices = np.random.default_rng(seed).permutation(len(X))
    validation_size = max(1, min(len(X) // 5, 2_000))
    train_indices, validation_indices = indices[validation_size:], indices[:validation_size]
    if len(train_indices) < 2:
        raise DeepLearningUnsupportedError("At least 3 rows are needed to train and validate a PyTorch candidate.")
    mean = X.mean(axis=0)
    scale = X.std(axis=0)
    scale[scale < 1e-7] = 1.0
    normalized = ((X - mean) / scale).astype(np.float32)
    output_size = len(labels) if task == "classification" else 1
    kind = str(config.pop("model_type"))
    model = _network(
        torch, X.shape[1], output_size, kind, _bounded_int("hidden_size", config["hidden_size"], 512),
        _bounded_int("depth", config["depth"], 5), float(config["dropout"])
    ).to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=float(config["learning_rate"]))
    criterion = torch.nn.CrossEntropyLoss() if task == "classification" else torch.nn.MSELoss()
    batch_size = _bounded_int("batch_size", config["batch_size"], 1024)
    if not 0 <= float(config["dropout"]) < 0.8 or not 1e-6 <= float(config["learning_rate"]) <= 1.0:
        raise DeepLearningUnsupportedError("dropout must be in [0, 0.8) and learning_rate must be in [1e-6, 1].")
    best_state, best_loss = None, float("inf")
    x_validation = torch.tensor(normalized[validation_indices], dtype=torch.float32, device=device)
    y_validation = torch.tensor(
        y[validation_indices], dtype=torch.long if task == "classification" else torch.float32, device=device
    )
    if task == "regression":
        y_validation = y_validation.reshape(-1, 1)
    for epoch in range(epochs):
        model.train()
        order = np.random.default_rng(seed + epoch).permutation(train_indices)
        for start in range(0, len(order), batch_size):
            batch = order[start:start + batch_size]
            x_batch = torch.tensor(normalized[batch], dtype=torch.float32, device=device)
            y_batch = torch.tensor(
                y[batch], dtype=torch.long if task == "classification" else torch.float32, device=device
            )
            if task == "regression":
                y_batch = y_batch.reshape(-1, 1)
            optimizer.zero_grad()
            loss = criterion(model(x_batch), y_batch)
            loss.backward()
            optimizer.step()
        model.eval()
        with torch.no_grad():
            loss_value = float(criterion(model(x_validation), y_validation).item())
        if loss_value < best_loss:
            best_loss = loss_value
            best_state = {key: value.detach().cpu().clone() for key, value in model.state_dict().items()}
    assert best_state is not None
    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        output = model(x_validation).cpu()
    if task == "classification":
        correct = float((output.argmax(dim=1).numpy() == y[validation_indices]).mean())
        metrics, score = {"accuracy": correct}, 1.0 - correct
    else:
        raw = (output.numpy()[:, 0] * target["scale"]) + target["mean"]
        actual = (y[validation_indices] * target["scale"]) + target["mean"]
        rmse = float(np.sqrt(np.mean((raw - actual) ** 2)))
        metrics, score = {"rmse": rmse, "validation_loss": best_loss}, rmse
    parameters = {"model_type": kind, **config}
    return TorchCandidate(
        task, kind, parameters, columns, fill, mean.tolist(), scale.tolist(), target, labels,
        best_state, score, metrics, device, len(X), sampled, seed
    )


def search_torch_tabular(
    features: Any, target_values: Any, *, task: str, model_types: Sequence[str] = ("mlp", "deep_mlp"),
    search_space: Optional[Mapping[str, Sequence[Any]]] = None, max_trials: int = 4,
    max_rows: int = 10_000, max_epochs: int = 20, device: str = "auto",
    allow_cpu_fallback: bool = True, seed: int = DEFAULT_SEED
) -> TorchSearchResult:
    """Train a bounded set of deterministic tabular PyTorch candidates."""
    torch = _require_torch()
    if task not in {"regression", "classification"}:
        raise DeepLearningUnsupportedError("Tabular deep learning supports regression or classification.")
    max_trials = _bounded_int("max_trials", max_trials, MAX_DEEP_TRIALS)
    max_rows = _bounded_int("max_rows", max_rows, MAX_DEEP_ROWS)
    max_epochs = _bounded_int("max_epochs", max_epochs, MAX_DEEP_EPOCHS)
    device_name = select_torch_device(device, allow_cpu_fallback=allow_cpu_fallback)
    X, columns, fill = _feature_matrix(features)
    if len(X) != len(target_values):
        raise DeepLearningUnsupportedError("Features and target must contain the same number of rows.")
    y, labels, target_meta = _encode_target(target_values, task)
    X, y, sampled = _sample_rows(X, y, max_rows, seed)
    if len(X) < 3:
        raise DeepLearningUnsupportedError("At least 3 rows are needed for PyTorch training.")
    configs = _search_configs(model_types, search_space, max_trials, seed)
    trained = []
    for index, config in enumerate(configs):
        candidate = _train_candidate(
            torch, X, y, task, labels, columns, fill, target_meta, deepcopy(config), max_epochs,
            device_name, seed + index, sampled
        )
        trained.append(candidate)
    if not trained:
        raise DeepLearningUnsupportedError("The model search produced no candidates.")
    trained.sort(key=lambda item: item.score)
    summaries = [
        {"model_type": item.model_type, "parameters": item.parameters, "score": item.score,
         "metrics": item.metrics, "device": item.device}
        for item in trained
    ]
    return TorchSearchResult(trained[0], summaries, device_name, len(X), sampled, len(trained))


def _sequence_configs(
    model_types: Sequence[str], search_space: Optional[Mapping[str, Sequence[Any]]],
    max_trials: int, seed: int
) -> list[dict[str, Any]]:
    models = list(dict.fromkeys(str(item).lower() for item in model_types))
    models = ["cnn" if model in {"conv1d", "1d_cnn"} else model for model in models]
    unsupported = sorted(set(models) - set(SEQUENCE_MODEL_TYPES))
    if unsupported:
        raise DeepLearningUnsupportedError(
            f"Unsupported sequence model type(s): {', '.join(unsupported)}."
        )
    if not models:
        raise DeepLearningUnsupportedError("At least one sequence model type is required.")
    space = {
        "hidden_size": [16, 32], "depth": [1, 2], "dropout": [0.0, 0.1],
        "learning_rate": [0.001], "batch_size": [32], "n_heads": [2],
        "kernel_size": [3],
    }
    if search_space:
        invalid = sorted(set(search_space) - set(space))
        if invalid:
            raise DeepLearningUnsupportedError(
                f"Unsupported sequence hyperparameter(s): {', '.join(invalid)}."
            )
        space.update({key: list(value) for key, value in search_space.items()})
    if any(not values for values in space.values()):
        raise DeepLearningUnsupportedError("Hyperparameter searches cannot contain empty value lists.")
    keys = sorted(space)
    configs = [
        {"model_type": model, **dict(zip(keys, values))}
        for model in models
        for values in itertools.product(*(space[key] for key in keys))
    ]
    if len(configs) > MAX_SEARCH_SPACE_CONFIGS:
        raise DeepLearningUnsupportedError(
            f"Search space has {len(configs)} configurations; the limit is {MAX_SEARCH_SPACE_CONFIGS}."
        )
    random.Random(seed).shuffle(configs)
    return configs[:max_trials]


def _train_sequence_candidate(
    torch: Any, X: np.ndarray, y: np.ndarray, config: dict[str, Any], epochs: int,
    device: str, seed: int, sampled: bool
) -> TorchSequenceCandidate:
    _set_deterministic(torch, seed)
    kind = str(config.pop("model_type"))
    hidden = _bounded_int("hidden_size", config["hidden_size"], 256)
    depth = _bounded_int("depth", config["depth"], 5)
    heads = _bounded_int("n_heads", config["n_heads"], 16)
    kernel = _bounded_int("kernel_size", config["kernel_size"], 64)
    batch_size = _bounded_int("batch_size", config["batch_size"], 1024)
    dropout = float(config["dropout"])
    learning_rate = float(config["learning_rate"])
    if not 0 <= dropout < 0.8 or not 1e-6 <= learning_rate <= 1.0:
        raise DeepLearningUnsupportedError(
            "dropout must be in [0, 0.8) and learning_rate must be in [1e-6, 1]."
        )
    if kind == "transformer" and hidden % heads:
        raise DeepLearningUnsupportedError(
            "Transformer hidden_size must be divisible by n_heads."
        )
    mean, scale = float(y.mean()), float(y.std()) or 1.0
    normalized_X = ((X - mean) / scale).astype(np.float32)
    normalized_y = ((y - mean) / scale).astype(np.float32)
    indices = np.random.default_rng(seed).permutation(len(X))
    validation_size = max(1, min(len(X) // 5, 2_000))
    train_indices, validation_indices = indices[validation_size:], indices[:validation_size]
    if len(train_indices) < 2:
        raise DeepLearningUnsupportedError(
            "At least 3 forecast windows are needed to train and validate."
        )
    model = _sequence_model(
        torch, kind, X.shape[1], hidden, depth, dropout, heads, kernel
    ).to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=learning_rate)
    criterion = torch.nn.MSELoss()
    validation_X = torch.tensor(normalized_X[validation_indices], device=device)
    validation_y = torch.tensor(
        normalized_y[validation_indices], device=device
    ).reshape(-1, 1)
    best_state, best_loss = None, float("inf")
    for epoch in range(epochs):
        model.train()
        order = np.random.default_rng(seed + epoch).permutation(train_indices)
        for start in range(0, len(order), batch_size):
            batch = order[start:start + batch_size]
            inputs = torch.tensor(normalized_X[batch], device=device)
            targets = torch.tensor(
                normalized_y[batch], device=device
            ).reshape(-1, 1)
            optimizer.zero_grad()
            loss = criterion(model(inputs), targets)
            loss.backward()
            optimizer.step()
        model.eval()
        with torch.no_grad():
            loss_value = float(criterion(model(validation_X), validation_y).item())
        if loss_value < best_loss:
            best_loss = loss_value
            best_state = {
                key: value.detach().cpu().clone()
                for key, value in model.state_dict().items()
            }
    assert best_state is not None
    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        predicted = model(validation_X).cpu().numpy()[:, 0]
    actual = normalized_y[validation_indices]
    rmse = float(np.sqrt(np.mean((predicted - actual) ** 2)) * scale)
    parameters = {"model_type": kind, **config}
    return TorchSequenceCandidate(
        "forecast", kind, parameters, X.shape[1], mean, scale, best_state,
        rmse, {"rmse": rmse, "validation_loss": best_loss}, device,
        len(X), sampled, seed
    )


def search_torch_sequence_forecaster(
    values: Sequence[float], *, lookback: int = 12, horizon: int = 4,
    model_types: Sequence[str] = SEQUENCE_MODEL_TYPES,
    search_space: Optional[Mapping[str, Sequence[Any]]] = None,
    max_trials: int = 4, max_rows: int = 10_000, max_epochs: int = 20,
    device: str = "auto", allow_cpu_fallback: bool = True,
    seed: int = DEFAULT_SEED
) -> dict[str, Any]:
    """Search bounded MLP/LSTM/GRU/CNN/Transformer sequence forecasters.

    The returned ``search`` contains a reloadable best bundle and trial metrics.
    Predictions are made recursively from the last ``lookback`` observed values.
    """
    lookback = _bounded_int("lookback", lookback, MAX_SEQUENCE_LENGTH)
    horizon = _bounded_int("horizon", horizon, MAX_FORECAST_HORIZON)
    max_trials = _bounded_int("max_trials", max_trials, MAX_DEEP_TRIALS)
    max_rows = _bounded_int("max_rows", max_rows, MAX_DEEP_ROWS)
    max_epochs = _bounded_int("max_epochs", max_epochs, MAX_DEEP_EPOCHS)
    series = pd.to_numeric(pd.Series(values), errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(series).all():
        raise DeepLearningUnsupportedError(
            "Sequence values must contain only numeric, finite values."
        )
    if len(series) <= lookback + 3:
        raise DeepLearningUnsupportedError(
            "Sequence is too short for the selected lookback."
        )
    X = np.asarray(
        [series[index - lookback:index] for index in range(lookback, len(series))],
        dtype=np.float32,
    )
    y = np.asarray(
        [series[index] for index in range(lookback, len(series))],
        dtype=np.float32,
    )
    X, y, sampled = _sample_rows(X, y, max_rows, seed)
    configs = _sequence_configs(model_types, search_space, max_trials, seed)
    torch = _require_torch()
    device_name = select_torch_device(device, allow_cpu_fallback=allow_cpu_fallback)
    trained = [
        _train_sequence_candidate(
            torch, X, y, deepcopy(config), max_epochs, device_name,
            seed + index, sampled
        )
        for index, config in enumerate(configs)
    ]
    trained.sort(key=lambda item: item.score)
    search = TorchSequenceSearchResult(
        trained[0],
        [
            {"model_type": item.model_type, "parameters": item.parameters,
             "score": item.score, "metrics": item.metrics, "device": item.device}
            for item in trained
        ],
        device_name, len(X), sampled, len(trained),
    )
    history = list(series.astype(float))
    predictions = []
    for _ in range(horizon):
        window = np.asarray(history[-lookback:], dtype=np.float32).reshape(1, -1)
        value = float(search.best_bundle.predict(window)[0])
        predictions.append(value)
        history.append(value)
    return {
        "search": search, "predictions": predictions,
        "lookback": lookback, "horizon": horizon,
    }


def _autoencoder(
    torch: Any, input_size: int, hidden_size: int, latent_size: int,
    depth: int, dropout: float
):
    layers = [torch.nn.Linear(input_size, hidden_size), torch.nn.ReLU()]
    if dropout:
        layers.append(torch.nn.Dropout(dropout))
    width = hidden_size
    for _ in range(max(0, depth - 1)):
        next_width = max(latent_size, width // 2)
        layers.extend([torch.nn.Linear(width, next_width), torch.nn.ReLU()])
        if dropout:
            layers.append(torch.nn.Dropout(dropout))
        width = next_width
    layers.append(torch.nn.Linear(width, latent_size))
    layers.append(torch.nn.ReLU())
    decoder_widths = [width, hidden_size, input_size]
    for index, target in enumerate(decoder_widths):
        source = latent_size if index == 0 else decoder_widths[index - 1]
        layers.append(torch.nn.Linear(source, target))
        if target != input_size:
            layers.extend([torch.nn.ReLU(), *( [torch.nn.Dropout(dropout)] if dropout else [])])
    return torch.nn.Sequential(*layers)


def _anomaly_configs(
    search_space: Optional[Mapping[str, Sequence[Any]]], max_trials: int, seed: int
) -> list[dict[str, Any]]:
    space = {
        "hidden_size": [16, 32], "latent_size": [2, 4], "depth": [1, 2],
        "dropout": [0.0], "learning_rate": [0.001], "batch_size": [64],
    }
    if search_space:
        invalid = sorted(set(search_space) - set(space))
        if invalid:
            raise DeepLearningUnsupportedError(
                f"Unsupported autoencoder hyperparameter(s): {', '.join(invalid)}."
            )
        space.update({key: list(value) for key, value in search_space.items()})
    if any(not values for values in space.values()):
        raise DeepLearningUnsupportedError("Hyperparameter searches cannot contain empty value lists.")
    keys = sorted(space)
    configs = [
        dict(zip(keys, values))
        for values in itertools.product(*(space[key] for key in keys))
    ]
    if len(configs) > MAX_SEARCH_SPACE_CONFIGS:
        raise DeepLearningUnsupportedError(
            f"Search space has {len(configs)} configurations; the limit is {MAX_SEARCH_SPACE_CONFIGS}."
        )
    random.Random(seed).shuffle(configs)
    return configs[:max_trials]


def _train_autoencoder_candidate(
    torch: Any, X: np.ndarray, columns: list[str], fill: dict[str, float],
    config: dict[str, Any], epochs: int, contamination: float, device: str,
    seed: int, sampled: bool
) -> TorchAnomalyCandidate:
    _set_deterministic(torch, seed)
    hidden = _bounded_int("hidden_size", config["hidden_size"], 512)
    latent = _bounded_int("latent_size", config["latent_size"], min(hidden, 128))
    depth = _bounded_int("depth", config["depth"], 5)
    batch_size = _bounded_int("batch_size", config["batch_size"], 1024)
    dropout, learning_rate = float(config["dropout"]), float(config["learning_rate"])
    if latent >= hidden:
        raise DeepLearningUnsupportedError("latent_size must be smaller than hidden_size.")
    if latent >= X.shape[1] and X.shape[1] > 1:
        raise DeepLearningUnsupportedError(
            "latent_size must be smaller than the number of input features."
        )
    if not 0 <= dropout < 0.8 or not 1e-6 <= learning_rate <= 1.0:
        raise DeepLearningUnsupportedError(
            "dropout must be in [0, 0.8) and learning_rate must be in [1e-6, 1]."
        )
    mean = X.mean(axis=0)
    scale = X.std(axis=0)
    scale[scale < 1e-7] = 1.0
    normalized = ((X - mean) / scale).astype(np.float32)
    indices = np.random.default_rng(seed).permutation(len(X))
    validation_size = max(1, min(len(X) // 5, 2_000))
    train_indices, validation_indices = indices[validation_size:], indices[:validation_size]
    if len(train_indices) < 2:
        raise DeepLearningUnsupportedError(
            "At least 3 rows are needed to train and validate an autoencoder."
        )
    model = _autoencoder(
        torch, X.shape[1], hidden, latent, depth, dropout
    ).to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=learning_rate)
    criterion = torch.nn.MSELoss()
    best_state, best_loss = None, float("inf")
    validation = torch.tensor(normalized[validation_indices], device=device)
    for epoch in range(epochs):
        model.train()
        order = np.random.default_rng(seed + epoch).permutation(train_indices)
        for start in range(0, len(order), batch_size):
            batch = torch.tensor(normalized[order[start:start + batch_size]], device=device)
            optimizer.zero_grad()
            loss = criterion(model(batch), batch)
            loss.backward()
            optimizer.step()
        model.eval()
        with torch.no_grad():
            loss_value = float(criterion(model(validation), validation).item())
        if loss_value < best_loss:
            best_loss = loss_value
            best_state = {
                key: value.detach().cpu().clone()
                for key, value in model.state_dict().items()
            }
    assert best_state is not None
    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        errors = ((model(validation) - validation) ** 2).mean(dim=1).cpu().numpy()
    threshold = float(np.quantile(errors, 1.0 - contamination))
    score = float(np.mean(errors))
    parameters = {"model_type": "autoencoder", **config}
    return TorchAnomalyCandidate(
        "anomaly", "autoencoder", parameters, columns, fill, mean.tolist(),
        scale.tolist(), best_state, threshold, score,
        {"mean_reconstruction_error": score, "threshold": threshold,
         "validation_loss": best_loss},
        device, len(X), sampled, seed
    )


def search_torch_autoencoder_anomaly(
    features: Any, *, search_space: Optional[Mapping[str, Sequence[Any]]] = None,
    max_trials: int = 4, max_rows: int = 10_000, max_epochs: int = 20,
    contamination: float = 0.05, device: str = "auto",
    allow_cpu_fallback: bool = True, seed: int = DEFAULT_SEED
) -> TorchAnomalySearchResult:
    """Train a bounded autoencoder search and select the best anomaly scorer."""
    max_trials = _bounded_int("max_trials", max_trials, MAX_DEEP_TRIALS)
    max_rows = _bounded_int("max_rows", max_rows, MAX_DEEP_ROWS)
    max_epochs = _bounded_int("max_epochs", max_epochs, MAX_DEEP_EPOCHS)
    if not 0.001 <= float(contamination) <= 0.2:
        raise DeepLearningUnsupportedError(
            "contamination must be between 0.001 and 0.2."
        )
    X, columns, fill = _feature_matrix(features)
    if len(X) < 3:
        raise DeepLearningUnsupportedError(
            "At least 3 rows are needed for autoencoder training."
        )
    sampled = False
    if len(X) > max_rows:
        indices = np.random.default_rng(seed).choice(
            len(X), size=max_rows, replace=False
        )
        indices.sort()
        X, sampled = X[indices], True
    configs = _anomaly_configs(search_space, max_trials, seed)
    torch = _require_torch()
    device_name = select_torch_device(device, allow_cpu_fallback=allow_cpu_fallback)
    trained = [
        _train_autoencoder_candidate(
            torch, X, columns, fill, deepcopy(config), max_epochs,
            float(contamination), device_name, seed + index, sampled
        )
        for index, config in enumerate(configs)
    ]
    trained.sort(key=lambda item: item.score)
    return TorchAnomalySearchResult(
        trained[0],
        [
            {"model_type": item.model_type, "parameters": item.parameters,
             "score": item.score, "metrics": item.metrics, "device": item.device}
            for item in trained
        ],
        device_name, len(X), sampled, len(trained)
    )
