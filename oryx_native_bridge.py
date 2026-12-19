"""Pont FFI transparent entre Python et le noyau natif Rust (`native_core`).

Charge automatiquement `oryx_rust_engine.dll` / `.so` / `.dylib` si compilé,
et fournit un repli 100 % compatible en Python standard lorsque la DLL n'est pas encore compilée.
"""

from __future__ import annotations

import ctypes
import math
import platform
import random
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_ROOT_DIR = Path(__file__).resolve().parent
_NATIVE_CORE_DIR = _ROOT_DIR / "native_core"


def _candidate_library_paths() -> list[Path]:
    sys_name = platform.system().lower()
    if sys_name == "windows":
        names = ("oryx_rust_engine.dll", "liboryx_rust_engine.dll")
    elif sys_name == "darwin":
        names = ("liboryx_rust_engine.dylib",)
    else:
        names = ("liboryx_rust_engine.so",)

    paths: list[Path] = []
    for base in (_NATIVE_CORE_DIR / "target" / "release", _ROOT_DIR):
        for name in names:
            paths.append(base / name)
    return paths


def _load_rust_library() -> tuple[ctypes.CDLL | None, Path | None]:
    for cand in _candidate_library_paths():
        if not cand.is_file():
            continue
        try:
            lib = ctypes.CDLL(str(cand))
            lib.oryx_poisson_1x2_btts.argtypes = [
                ctypes.c_double,
                ctypes.c_double,
                ctypes.POINTER(ctypes.c_double),
            ]
            lib.oryx_poisson_1x2_btts.restype = ctypes.c_int32

            lib.oryx_monte_carlo_match.argtypes = [
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_uint32,
                ctypes.c_uint64,
                ctypes.POINTER(ctypes.c_double),
            ]
            lib.oryx_monte_carlo_match.restype = ctypes.c_int32

            lib.oryx_cosine_similarity.argtypes = [
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.c_size_t,
            ]
            lib.oryx_cosine_similarity.restype = ctypes.c_double

            lib.oryx_brier_logloss.argtypes = [
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_double),
            ]
            lib.oryx_brier_logloss.restype = ctypes.c_int32
            return lib, cand
        except OSError:
            continue
    return None, None


_RUST_LIB, _RUST_LIB_PATH = _load_rust_library()


def get_native_engine_status() -> dict[str, Any]:
    """Retourne l'état du noyau natif Rust FFI et la commande de compilation."""
    rust_src = (_NATIVE_CORE_DIR / "src" / "lib.rs").is_file()
    if _RUST_LIB is not None and _RUST_LIB_PATH is not None:
        return {
            "backend": "rust_ffi",
            "rust_active": True,
            "rust_source_present": rust_src,
            "library_path": str(_RUST_LIB_PATH),
            "label": "Rust FFI natif (actif)",
            "build_command": "cd native_core; cargo build --release; cd ..",
        }
    return {
        "backend": "python_fallback",
        "rust_active": False,
        "rust_source_present": rust_src,
        "library_path": None,
        "label": "Python stdlib (repli prêt pour Rust FFI)",
        "build_command": "cd native_core; cargo build --release; cd ..",
    }


def poisson_1x2_btts(lam1: float, lam2: float) -> dict[str, float]:
    """Calcule les probabilités 1X2, Plus de 2.5 buts et BTTS via Rust FFI ou Python."""
    l1 = min(max(float(lam1), 0.05), 10.0)
    l2 = min(max(float(lam2), 0.05), 10.0)

    if _RUST_LIB is not None:
        out = (ctypes.c_double * 5)()
        rc = _RUST_LIB.oryx_poisson_1x2_btts(l1, l2, out)
        if rc == 0:
            return {
                "p_home": float(out[0]),
                "p_draw": float(out[1]),
                "p_away": float(out[2]),
                "p_over25": float(out[3]),
                "p_btts": float(out[4]),
            }

    pmf1 = [math.exp(-l1) * (l1 ** k) / math.factorial(k) for k in range(9)]
    pmf2 = [math.exp(-l2) * (l2 ** k) / math.factorial(k) for k in range(9)]
    p_home = p_draw = p_away = p_over25 = p_btts = 0.0
    for g1, p1 in enumerate(pmf1):
        for g2, p2 in enumerate(pmf2):
            prob = p1 * p2
            if g1 > g2:
                p_home += prob
            elif g1 == g2:
                p_draw += prob
            else:
                p_away += prob
            if g1 + g2 >= 3:
                p_over25 += prob
            if g1 > 0 and g2 > 0:
                p_btts += prob
    total = max(1e-12, p_home + p_draw + p_away)
    return {
        "p_home": p_home / total,
        "p_draw": p_draw / total,
        "p_away": p_away / total,
        "p_over25": max(0.0, min(1.0, p_over25)),
        "p_btts": max(0.0, min(1.0, p_btts)),
    }


def monte_carlo_match(
    lam1: float,
    lam2: float,
    *,
    iterations: int = 5000,
    seed: int = 42,
) -> dict[str, Any]:
    """Simule `iterations` rencontres selon Poisson(lam1, lam2) (Rust FFI ou Python)."""
    iters = max(10, min(1_000_000, int(iterations)))
    l1 = min(max(float(lam1), 0.05), 10.0)
    l2 = min(max(float(lam2), 0.05), 10.0)
    t0 = time.perf_counter()

    if _RUST_LIB is not None:
        out = (ctypes.c_double * 10)()
        rc = _RUST_LIB.oryx_monte_carlo_match(l1, l2, iters, int(seed) & 0xFFFFFFFFFFFFFFFF, out)
        if rc == 0:
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "p_home": float(out[0]),
                "p_draw": float(out[1]),
                "p_away": float(out[2]),
                "p_over25": float(out[3]),
                "p_btts": float(out[4]),
                "avg_goals_1": float(out[5]),
                "avg_goals_2": float(out[6]),
                "top_score": f"{int(round(out[7]))}-{int(round(out[8]))}",
                "top_score_prob": float(out[9]),
                "iterations": iters,
                "latency_ms": dt_ms,
                "backend": "Rust FFI",
            }

    rng = random.Random(seed)
    e1 = math.exp(-l1)
    e2 = math.exp(-l2)

    def _sample(target: float) -> int:
        k = 0
        p = 1.0
        while True:
            k += 1
            p *= rng.random()
            if p <= target or k >= 64:
                return k - 1

    wins1 = draws = wins2 = over25 = btts = 0
    sum_g1 = sum_g2 = 0
    scores: dict[tuple[int, int], int] = {}
    for _ in range(iters):
        g1 = _sample(e1)
        g2 = _sample(e2)
        if g1 > g2:
            wins1 += 1
        elif g1 == g2:
            draws += 1
        else:
            wins2 += 1
        if g1 + g2 >= 3:
            over25 += 1
        if g1 > 0 and g2 > 0:
            btts += 1
        sum_g1 += g1
        sum_g2 += g2
        key = (min(g1, 10), min(g2, 10))
        scores[key] = scores.get(key, 0) + 1

    top_pair, top_cnt = max(scores.items(), key=lambda kv: kv[1])
    dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "p_home": wins1 / iters,
        "p_draw": draws / iters,
        "p_away": wins2 / iters,
        "p_over25": over25 / iters,
        "p_btts": btts / iters,
        "avg_goals_1": sum_g1 / iters,
        "avg_goals_2": sum_g2 / iters,
        "top_score": f"{top_pair[0]}-{top_pair[1]}",
        "top_score_prob": top_cnt / iters,
        "iterations": iters,
        "latency_ms": dt_ms,
        "backend": "Python stdlib",
    }


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Calcule la similarité cosinus entre deux vecteurs d'embeddings."""
    n = len(vec_a)
    if n == 0 or n != len(vec_b):
        raise ValueError("Les deux vecteurs doivent être non vides et de même dimension.")
    fa = [float(x) for x in vec_a]
    fb = [float(y) for y in vec_b]

    if _RUST_LIB is not None:
        arr_a = (ctypes.c_double * n)(*fa)
        arr_b = (ctypes.c_double * n)(*fb)
        return float(_RUST_LIB.oryx_cosine_similarity(arr_a, arr_b, n))

    dot = sum(x * y for x, y in zip(fa, fb))
    na = math.sqrt(sum(x * x for x in fa))
    nb = math.sqrt(sum(y * y for y in fb))
    denom = na * nb
    if denom <= 1e-15:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def brier_and_logloss(probs: Sequence[float], outcomes: Sequence[float]) -> tuple[float, float]:
    """Calcule Brier Score et Log-Loss via Rust FFI ou Python."""
    n = len(probs)
    if n == 0 or n != len(outcomes):
        raise ValueError("Les séquences doivent être non vides et de même longueur.")
    fp = [float(p) for p in probs]
    fy = [float(y) for y in outcomes]

    if _RUST_LIB is not None:
        arr_p = (ctypes.c_double * n)(*fp)
        arr_y = (ctypes.c_double * n)(*fy)
        out = (ctypes.c_double * 2)()
        if _RUST_LIB.oryx_brier_logloss(arr_p, arr_y, n, out) == 0:
            return float(out[0]), float(out[1])

    brier_sum = 0.0
    ll_sum = 0.0
    for p_raw, y_raw in zip(fp, fy):
        p = max(1e-6, min(1.0 - 1e-6, p_raw))
        y = max(0.0, min(1.0, y_raw))
        brier_sum += (p - y) ** 2
        ll_sum -= y * math.log(p) + (1.0 - y) * math.log(1.0 - p)
    return brier_sum / n, ll_sum / n


def run_benchmark(iterations: int = 5000) -> dict[str, Any]:
    """Mesure la vitesse réelle du moteur actif (Rust FFI vs Python)."""
    res = monte_carlo_match(1.72, 1.18, iterations=iterations, seed=2026)
    elapsed_sec = max(res["latency_ms"] / 1000.0, 1e-5)
    sims_per_sec = int(round(res["iterations"] / elapsed_sec))
    return {
        "iterations": res["iterations"],
        "latency_ms": res["latency_ms"],
        "sims_per_sec": sims_per_sec,
        "backend": res["backend"],
        "status": get_native_engine_status(),
    }
