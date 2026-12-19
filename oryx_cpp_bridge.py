"""Pont FFI C++17 natif (`oryx_cpp_engine.dll` / `.so`) avec repli Python exact.

Fournit aux deux IA (ORYX Sport / Terminat-AI et ORYX Assistance) :
- Modèle académique Dixon-Coles (Poisson bivarié corrigé en corrélation rho)
- Passe avant C++17 du réseau neuronal Terminat-Net (16 → 24 → 12 → 1)
- Optimiseur de portefeuille Kelly fractionnel C++17
"""

from __future__ import annotations

import ctypes
import math
import platform
import time
from pathlib import Path
from typing import Any, Sequence

_PROJECT_ROOT = Path(__file__).resolve().parent
_CPP_SRC_PATH = _PROJECT_ROOT / "cpp_core" / "oryx_cpp_engine.cpp"


class _DixonColesStruct(ctypes.Structure):
    _fields_ = [
        ("p_home", ctypes.c_double),
        ("p_draw", ctypes.c_double),
        ("p_away", ctypes.c_double),
        ("p_over15", ctypes.c_double),
        ("p_over25", ctypes.c_double),
        ("p_under25", ctypes.c_double),
        ("p_btts_yes", ctypes.c_double),
        ("p_btts_yes_over25", ctypes.c_double),
        ("top1_h", ctypes.c_int32),
        ("top1_a", ctypes.c_int32),
        ("top1_p", ctypes.c_double),
        ("top2_h", ctypes.c_int32),
        ("top2_a", ctypes.c_int32),
        ("top2_p", ctypes.c_double),
        ("top3_h", ctypes.c_int32),
        ("top3_a", ctypes.c_int32),
        ("top3_p", ctypes.c_double),
    ]


def _candidate_cpp_libs() -> list[Path]:
    sys_name = platform.system().lower()
    if sys_name == "windows":
        names = ("oryx_cpp_engine.dll",)
    elif sys_name == "darwin":
        names = ("liboryx_cpp_engine.dylib", "oryx_cpp_engine.dylib")
    else:
        names = ("liboryx_cpp_engine.so", "oryx_cpp_engine.so")
    out: list[Path] = []
    for folder in (_PROJECT_ROOT / "cpp_core" / "build", _PROJECT_ROOT / "cpp_core"):
        for name in names:
            out.append(folder / name)
    return out


_CPP_LIB: ctypes.CDLL | None = None
_CPP_LIB_PATH: str | None = None


def _load_cpp_lib() -> ctypes.CDLL | None:
    global _CPP_LIB, _CPP_LIB_PATH
    if _CPP_LIB is not None:
        return _CPP_LIB
    for path in _candidate_cpp_libs():
        if not path.is_file():
            continue
        try:
            lib = ctypes.CDLL(str(path))
            lib.oryx_cpp_dixon_coles.argtypes = [
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.POINTER(_DixonColesStruct),
            ]
            lib.oryx_cpp_dixon_coles.restype = ctypes.c_int32

            lib.oryx_cpp_mlp_forward.argtypes = [
                ctypes.POINTER(ctypes.c_double),
                ctypes.c_double,
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.c_double,
                ctypes.c_double,
            ]
            lib.oryx_cpp_mlp_forward.restype = ctypes.c_double

            lib.oryx_cpp_kelly_portfolio.argtypes = [
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.c_int32,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.POINTER(ctypes.c_double),
            ]
            lib.oryx_cpp_kelly_portfolio.restype = ctypes.c_int32

            lib.oryx_cpp_benchmark_dc.argtypes = [ctypes.c_int32]
            lib.oryx_cpp_benchmark_dc.restype = ctypes.c_double

            _CPP_LIB = lib
            _CPP_LIB_PATH = str(path)
            return lib
        except OSError:
            continue
    return None


def get_cpp_engine_status() -> dict[str, Any]:
    lib = _load_cpp_lib()
    return {
        "backend": "cpp17_ffi" if lib is not None else "python_fallback",
        "cpp_active": lib is not None,
        "cpp_source_present": _CPP_SRC_PATH.is_file(),
        "library_path": _CPP_LIB_PATH,
        "label": "C++17 FFI natif (actif)" if lib is not None else "Python stdlib (repli prêt pour C++17 FFI)",
        "build_command": "powershell -ExecutionPolicy Bypass -File .\\build_cpp.ps1",
    }


def _py_dixon_coles_tau(x: int, y: int, l1: float, l2: float, rho: float) -> float:
    if x == 0 and y == 0:
        return max(0.05, 1.0 - l1 * l2 * rho)
    if x == 0 and y == 1:
        return max(0.05, 1.0 + l1 * rho)
    if x == 1 and y == 0:
        return max(0.05, 1.0 + l2 * rho)
    if x == 1 and y == 1:
        return max(0.05, 1.0 - rho)
    return 1.0


def dixon_coles_match(
    lambda_home: float,
    lambda_away: float,
    *,
    rho: float = -0.06,
) -> dict[str, Any]:
    """Calcule les probabilités Dixon-Coles (1X2, Over/Under, BTTS, BTTS+2.5, Top 3 scores exacts)."""
    l1 = max(0.15, min(6.0, float(lambda_home)))
    l2 = max(0.15, min(6.0, float(lambda_away)))
    r = max(-0.18, min(0.18, float(rho)))

    lib = _load_cpp_lib()
    t0 = time.perf_counter()
    if lib is not None:
        out = _DixonColesStruct()
        if lib.oryx_cpp_dixon_coles(l1, l2, r, ctypes.byref(out)) == 0:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "backend": "C++17 FFI",
                "lambda_home": round(l1, 3),
                "lambda_away": round(l2, 3),
                "rho": round(r, 3),
                "p_home_pct": round(out.p_home * 100.0, 2),
                "p_draw_pct": round(out.p_draw * 100.0, 2),
                "p_away_pct": round(out.p_away * 100.0, 2),
                "p_over15_pct": round(out.p_over15 * 100.0, 2),
                "p_over25_pct": round(out.p_over25 * 100.0, 2),
                "p_under25_pct": round(out.p_under25 * 100.0, 2),
                "p_btts_pct": round(out.p_btts_yes * 100.0, 2),
                "p_btts_over25_pct": round(out.p_btts_yes_over25 * 100.0, 2),
                "top_scores": [
                    {"score": f"{out.top1_h}-{out.top1_a}", "prob_pct": round(out.top1_p * 100.0, 2)},
                    {"score": f"{out.top2_h}-{out.top2_a}", "prob_pct": round(out.top2_p * 100.0, 2)},
                    {"score": f"{out.top3_h}-{out.top3_a}", "prob_pct": round(out.top3_p * 100.0, 2)},
                ],
                "latency_ms": latency_ms,
            }

    # Repli Python mathématiquement identique
    max_g = 10
    p1 = [math.exp(-l1)]
    p2 = [math.exp(-l2)]
    for k in range(1, max_g + 1):
        p1.append(p1[-1] * l1 / k)
        p2.append(p2[-1] * l2 / k)

    cells: list[tuple[int, int, float]] = []
    norm = 0.0
    for i in range(max_g + 1):
        for j in range(max_g + 1):
            v = p1[i] * p2[j] * _py_dixon_coles_tau(i, j, l1, l2, r)
            cells.append((i, j, v))
            norm += v

    ph = pd = pa = po15 = po25 = pbtts = pbtts_o25 = 0.0
    ranked: list[tuple[float, int, int]] = []
    inv_norm = 1.0 / max(norm, 1e-12)
    for i, j, v in cells:
        p = v * inv_norm
        tot = i + j
        if i > j:
            ph += p
        elif i == j:
            pd += p
        else:
            pa += p
        if tot >= 2:
            po15 += p
        if tot >= 3:
            po25 += p
        if i > 0 and j > 0:
            pbtts += p
            if tot >= 3:
                pbtts_o25 += p
        ranked.append((p, i, j))
    ranked.sort(reverse=True)
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "backend": "Python stdlib",
        "lambda_home": round(l1, 3),
        "lambda_away": round(l2, 3),
        "rho": round(r, 3),
        "p_home_pct": round(ph * 100.0, 2),
        "p_draw_pct": round(pd * 100.0, 2),
        "p_away_pct": round(pa * 100.0, 2),
        "p_over15_pct": round(po15 * 100.0, 2),
        "p_over25_pct": round(po25 * 100.0, 2),
        "p_under25_pct": round(max(0.0, 1.0 - po25) * 100.0, 2),
        "p_btts_pct": round(pbtts * 100.0, 2),
        "p_btts_over25_pct": round(pbtts_o25 * 100.0, 2),
        "top_scores": [
            {"score": f"{i}-{j}", "prob_pct": round(p * 100.0, 2)}
            for p, i, j in ranked[:3]
        ],
        "latency_ms": latency_ms,
    }


def optimize_kelly_portfolio(
    probs: Sequence[float],
    odds: Sequence[float],
    *,
    kelly_fraction: float = 0.5,
    max_total_risk: float = 0.15,
) -> dict[str, Any]:
    """Optimise l'allocation optimale de bankroll sur plusieurs paris simultanés (C++17)."""
    n = min(len(probs), len(odds))
    if n <= 0:
        return {"backend": "Python stdlib", "stakes_pct": [], "total_risk_pct": 0.0}
    lib = _load_cpp_lib()
    if lib is not None:
        arr_p = (ctypes.c_double * n)(*(float(x) for x in probs[:n]))
        arr_o = (ctypes.c_double * n)(*(float(x) for x in odds[:n]))
        arr_out = (ctypes.c_double * n)()
        if lib.oryx_cpp_kelly_portfolio(arr_p, arr_o, n, float(kelly_fraction), float(max_total_risk), arr_out) == 0:
            stakes = [round(arr_out[i] * 100.0, 2) for i in range(n)]
            return {
                "backend": "C++17 FFI",
                "stakes_pct": stakes,
                "total_risk_pct": round(sum(stakes), 2),
            }
    stakes_raw: list[float] = []
    for i in range(n):
        p = max(0.01, min(0.99, float(probs[i])))
        o = float(odds[i])
        if o <= 1.01:
            stakes_raw.append(0.0)
            continue
        b = o - 1.0
        f = (b * p - (1.0 - p)) / b
        stakes_raw.append(min(0.10, f * kelly_fraction) if f > 0 else 0.0)
    tot = sum(stakes_raw)
    if tot > max_total_risk and tot > 1e-12:
        sc = max_total_risk / tot
        stakes_raw = [s * sc for s in stakes_raw]
    stakes = [round(s * 100.0, 2) for s in stakes_raw]
    return {
        "backend": "Python stdlib",
        "stakes_pct": stakes,
        "total_risk_pct": round(sum(stakes), 2),
    }


def run_cpp_benchmark(iterations: int = 5000) -> dict[str, Any]:
    """Mesure le débit de calcul Dixon-Coles (matrices 11×11 par seconde)."""
    n = max(500, min(50000, int(iterations)))
    lib = _load_cpp_lib()
    t0 = time.perf_counter()
    if lib is not None:
        lib.oryx_cpp_benchmark_dc(n)
        backend = "C++17 FFI"
    else:
        for i in range(n):
            lh = 1.1 + 0.0001 * (i % 1500)
            la = 0.9 + 0.0001 * ((i * 7) % 1200)
            dixon_coles_match(lh, la)
        backend = "Python stdlib"
    ms = max(0.01, (time.perf_counter() - t0) * 1000.0)
    return {
        "iterations": n,
        "latency_ms": round(ms, 2),
        "matrices_per_sec": int(round(n / (ms / 1000.0))),
        "backend": backend,
        "status": get_cpp_engine_status(),
    }
