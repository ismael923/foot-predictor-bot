"""Regularized probability calibration with an optional native C++ backend."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

try:
    from _probability_native import (
        calibrate_probability as _native_calibrate_probability,
    )
    from _probability_native import fit_calibrators as _native_fit_calibrators
except ImportError:
    _native_calibrate_probability = None
    _native_fit_calibrators = None


MINIMUM_CALIBRATION_SAMPLES = 100
MINIMUM_CLASS_SAMPLES = 10
CALIBRATION_REGULARIZATION = 10.0


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(value, upper))


def _logit(probability: float) -> float:
    safe_probability = _clamp(probability, 1e-6, 1.0 - 1e-6)
    return _clamp(
        math.log(safe_probability / (1.0 - safe_probability)),
        -7.0,
        7.0,
    )


def _sigmoid(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-_clamp(value, -30.0, 30.0)))


def fit_calibrators_python(
    observations: Sequence[tuple[int, float, int]],
    minimum_samples: int = MINIMUM_CALIBRATION_SAMPLES,
    minimum_per_class: int = MINIMUM_CLASS_SAMPLES,
    regularization: float = CALIBRATION_REGULARIZATION,
) -> dict[int, dict[str, float | int]]:
    if not math.isfinite(regularization) or regularization <= 0:
        raise ValueError("regularization must be finite and positive")

    grouped: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for category, probability, outcome in observations:
        if (
            not math.isfinite(probability)
            or not 0.0 <= probability <= 1.0
            or outcome not in (0, 1)
        ):
            continue
        grouped[category].append((_logit(probability), outcome))

    result: dict[int, dict[str, float | int]] = {}
    for category, samples in grouped.items():
        wins = sum(outcome for _, outcome in samples)
        if (
            len(samples) < minimum_samples
            or wins < minimum_per_class
            or len(samples) - wins < minimum_per_class
        ):
            continue

        intercept = 0.0
        slope = 1.0
        for _ in range(50):
            gradient_intercept = -regularization * intercept
            gradient_slope = -regularization * (slope - 1.0)
            hessian_intercept = regularization
            hessian_cross = 0.0
            hessian_slope = regularization

            for value, outcome in samples:
                probability = _sigmoid(intercept + slope * value)
                variance = probability * (1.0 - probability)
                residual = outcome - probability
                gradient_intercept += residual
                gradient_slope += residual * value
                hessian_intercept += variance
                hessian_cross += variance * value
                hessian_slope += variance * value * value

            determinant = (
                hessian_intercept * hessian_slope
                - hessian_cross * hessian_cross
            )
            if determinant <= 1e-12:
                break

            intercept_delta = (
                gradient_intercept * hessian_slope
                - gradient_slope * hessian_cross
            ) / determinant
            slope_delta = (
                gradient_slope * hessian_intercept
                - gradient_intercept * hessian_cross
            ) / determinant
            intercept = _clamp(intercept + intercept_delta, -3.0, 3.0)
            slope = _clamp(slope + slope_delta, 0.2, 3.0)
            if abs(intercept_delta) + abs(slope_delta) < 1e-7:
                break

        result[category] = {
            "intercept": intercept,
            "slope": slope,
            "count": len(samples),
            "wins": wins,
        }
    return result


def fit_calibrators(
    observations: Sequence[tuple[int, float, int]],
    minimum_samples: int = MINIMUM_CALIBRATION_SAMPLES,
    minimum_per_class: int = MINIMUM_CLASS_SAMPLES,
    regularization: float = CALIBRATION_REGULARIZATION,
) -> dict[int, dict[str, float | int]]:
    if _native_fit_calibrators is not None:
        return _native_fit_calibrators(
            observations,
            minimum_samples,
            minimum_per_class,
            regularization,
        )
    return fit_calibrators_python(
        observations,
        minimum_samples,
        minimum_per_class,
        regularization,
    )


def calibrate_probability(
    probability: float,
    model: Mapping[str, Any] | None,
) -> float:
    if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
        raise ValueError("probability must be finite and between 0 and 1")
    if model is None:
        return probability

    intercept = float(model["intercept"])
    slope = float(model["slope"])
    if _native_calibrate_probability is not None:
        return _native_calibrate_probability(probability, intercept, slope)
    return _sigmoid(intercept + slope * _logit(probability))


def native_backend_available() -> bool:
    return _native_fit_calibrators is not None
