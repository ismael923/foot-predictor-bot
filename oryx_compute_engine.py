"""Moteur et langage de calcul scientifique, symbolique et financier ORYX Compute v2.

100 % bibliothèque standard Python (`ast`, `math`, `cmath`, `statistics`, `fractions`, `re`),
sans `eval()` ni `exec()`, avec 0 % de consommation CPU au repos.
"""

from __future__ import annotations

import ast
import cmath
import math
import operator
import re
import statistics
from fractions import Fraction
from typing import Any

from oryx_native_bridge import (
    cosine_similarity,
    get_native_engine_status,
    monte_carlo_match,
    run_benchmark,
)
try:
    from oryx_cpp_bridge import (
        dixon_coles_match,
        get_cpp_engine_status,
        run_cpp_benchmark,
    )
except ImportError:
    dixon_coles_match = None  # type: ignore[assignment]
    get_cpp_engine_status = None  # type: ignore[assignment]
    run_cpp_benchmark = None  # type: ignore[assignment]

_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_SAFE_CONSTS: dict[str, float] = {
    "pi": math.pi,
    "π": math.pi,
    "e": math.e,
    "tau": math.tau,
    "phi": (1.0 + math.sqrt(5.0)) / 2.0,
}


def _safe_fact(x: float) -> float:
    n = int(round(x))
    if abs(x - n) > 1e-9 or n < 0:
        raise ValueError("La factorielle exige un entier positif ou nul.")
    if n > 170:
        raise ValueError("Factorielle limitée à 170! pour rester dans les flottants IEEE 754.")
    return float(math.factorial(n))


def _safe_cbrt(x: float) -> float:
    if hasattr(math, "cbrt"):
        return float(math.cbrt(x))
    return math.copysign(abs(x) ** (1.0 / 3.0), x)


def _safe_log(x: float, base: float | None = None) -> float:
    if x <= 0:
        raise ValueError("Le logarithme exige un nombre strictement positif.")
    if base is None:
        return math.log(x)
    if base <= 0 or base == 1:
        raise ValueError("La base du logarithme doit être > 0 et ≠ 1.")
    return math.log(x, base)


def _flatten_numbers(args: tuple[Any, ...]) -> list[float]:
    nums: list[float] = []
    for item in args:
        if isinstance(item, (list, tuple)):
            nums.extend(float(v) for v in item)
        else:
            nums.append(float(item))
    if not nums:
        raise ValueError("Au moins une valeur numérique est requise.")
    return nums


def _safe_gcd(*args: float) -> float:
    ints = [int(round(a)) for a in _flatten_numbers(args)]
    return float(math.gcd(*ints))


def _safe_lcm(*args: float) -> float:
    ints = [int(round(a)) for a in _flatten_numbers(args)]
    return float(math.lcm(*ints))


def _safe_comb(n: float, k: float) -> float:
    ni, ki = int(round(n)), int(round(k))
    if ni < 0 or ki < 0 or ki > ni or ni > 500:
        raise ValueError("comb(n, k) exige 0 ≤ k ≤ n ≤ 500.")
    return float(math.comb(ni, ki))


def _safe_perm(n: float, k: float) -> float:
    ni, ki = int(round(n)), int(round(k))
    if ni < 0 or ki < 0 or ki > ni or ni > 170:
        raise ValueError("perm(n, k) exige 0 ≤ k ≤ n ≤ 170.")
    return float(math.perm(ni, ki))


_SAFE_FUNCS: dict[str, Any] = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "deg": math.degrees,
    "rad": math.radians,
    "sqrt": math.sqrt,
    "racine": math.sqrt,
    "cbrt": _safe_cbrt,
    "abs": abs,
    "round": lambda x, n=0: round(float(x), int(round(n))),
    "floor": lambda x: float(math.floor(x)),
    "ceil": lambda x: float(math.ceil(x)),
    "log": _safe_log,
    "ln": lambda x: _safe_log(x),
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "pow": pow,
    "fact": _safe_fact,
    "factorial": _safe_fact,
    "gcd": _safe_gcd,
    "pgcd": _safe_gcd,
    "lcm": _safe_lcm,
    "ppcm": _safe_lcm,
    "comb": _safe_comb,
    "perm": _safe_perm,
    "min": lambda *a: min(_flatten_numbers(a)),
    "max": lambda *a: max(_flatten_numbers(a)),
    "sum": lambda *a: sum(_flatten_numbers(a)),
    "somme": lambda *a: sum(_flatten_numbers(a)),
    "mean": lambda *a: statistics.mean(_flatten_numbers(a)),
    "moyenne": lambda *a: statistics.mean(_flatten_numbers(a)),
    "median": lambda *a: statistics.median(_flatten_numbers(a)),
    "mediane": lambda *a: statistics.median(_flatten_numbers(a)),
    "std": lambda *a: statistics.stdev(_flatten_numbers(a)) if len(_flatten_numbers(a)) >= 2 else 0.0,
    "ecart_type": lambda *a: statistics.stdev(_flatten_numbers(a)) if len(_flatten_numbers(a)) >= 2 else 0.0,
    "var": lambda *a: statistics.variance(_flatten_numbers(a)) if len(_flatten_numbers(a)) >= 2 else 0.0,
    "variance": lambda *a: statistics.variance(_flatten_numbers(a)) if len(_flatten_numbers(a)) >= 2 else 0.0,
}

# Fonctions à 1 lettre réservées aux appels explicites f(...), afin de laisser a/c libres comme variables
_CALL_ONLY_FUNCS: dict[str, Any] = {
    "c": _safe_comb,
    "a": _safe_perm,
}

_FUNC_NAMES_RE = "|".join(sorted([*_SAFE_FUNCS.keys(), *_CALL_ONLY_FUNCS.keys()], key=len, reverse=True))
_CONST_NAMES_RE = "pi|tau|phi|e"


def _fmt_num(val: float, max_decimals: int = 8) -> str:
    if abs(val) < 1e-12:
        val = 0.0
    if abs(val - round(val)) < 1e-10 and abs(val) < 1e15:
        return f"{int(round(val)):,}".replace(",", " ")
    rounded = round(val, max_decimals)
    text = f"{rounded:.{max_decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def _normalize_math_expr(raw: str, *, allow_x: bool = False) -> str:
    expr = str(raw or "").strip()
    expr = (
        expr.replace("×", "*")
        .replace("÷", "/")
        .replace("−", "-")
        .replace("–", "-")
        .replace("²", "^2")
        .replace("³", "^3")
        .replace("π", "pi")
        .replace(",", ".")
    )
    expr = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", expr)
    # Factorielles : (expr)! ou 5! -> fact(...)
    for _ in range(4):
        updated = re.sub(r"\b(\d+(?:\.\d+)?)\s*!", r"fact(\1)", expr)
        updated = re.sub(r"\(([^()]+)\)\s*!", r"fact(\1)", updated)
        if updated == expr:
            break
        expr = updated
    expr = expr.replace("^", "**")
    # Multiplication implicite sécurisée
    expr = re.sub(r"(\d)\s*\(", r"\1*(", expr)
    expr = re.sub(r"\)\s*\(", r")*(", expr)
    expr = re.sub(r"\)\s*(\d)", r")*\1", expr)
    expr = re.sub(
        rf"(\d)\s*(?=(?:{_FUNC_NAMES_RE})\s*\()",
        r"\1*",
        expr,
        flags=re.IGNORECASE,
    )
    expr = re.sub(
        rf"(\d)\s*\b({_CONST_NAMES_RE})\b",
        r"\1*\2",
        expr,
        flags=re.IGNORECASE,
    )
    if allow_x:
        expr = re.sub(r"(\d)\s*(x)\b", r"\1*\2", expr, flags=re.IGNORECASE)
        expr = re.sub(r"\)\s*(x)\b", r")*\1", expr, flags=re.IGNORECASE)
    return expr.strip()


def _eval_ast_node(node: ast.AST, env: dict[str, float]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        raise ValueError("Constante non numérique interdite.")
    if isinstance(node, (ast.List, ast.Tuple)):
        return [float(_eval_ast_node(elt, env)) for elt in node.elts]
    if isinstance(node, ast.Name):
        key = node.id.lower()
        if key in env:
            return float(env[key])
        if key in _SAFE_CONSTS:
            return float(_SAFE_CONSTS[key])
        raise ValueError(f"Variable ou constante inconnue : `{node.id}`")
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
        left = float(_eval_ast_node(node.left, env))
        right = float(_eval_ast_node(node.right, env))
        if isinstance(node.op, ast.Pow) and abs(right) > 250:
            raise ValueError("Exposant trop grand (max 250).")
        res = _SAFE_BIN_OPS[type(node.op)](left, right)
        return float(res)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
        return float(_SAFE_UNARY_OPS[type(node.op)](float(_eval_ast_node(node.operand, env))))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        fn_name = node.func.id.lower()
        fn = _SAFE_FUNCS.get(fn_name) or _CALL_ONLY_FUNCS.get(fn_name)
        if fn is not None and not node.keywords:
            if len(node.args) > 32:
                raise ValueError("Trop d'arguments.")
            eval_args = tuple(_eval_ast_node(arg, env) for arg in node.args)
            res = fn(*eval_args)
            return float(res)
        raise ValueError(f"Fonction non autorisée : `{node.func.id}`")
    raise ValueError("Expression mathématique non prise en charge.")


def _eval_expr(raw_expr: str, env: dict[str, float] | None = None, *, allow_x: bool = False) -> float:
    local_env = dict(env or {})
    normalized = _normalize_math_expr(raw_expr, allow_x=allow_x)
    tree = ast.parse(normalized, mode="eval")
    val = _eval_ast_node(tree, local_env)
    if isinstance(val, list):
        raise ValueError("Une valeur scalaire est attendue.")
    if not math.isfinite(val):
        raise ValueError("Résultat non fini (division par zéro ou débordement).")
    return float(val)


# =====================================================================
# Polynômes symboliques en `x` (Équations 1er/2nd degré & Dérivées)
# =====================================================================

def _poly_add(a: dict[int, float], b: dict[int, float], sign: float = 1.0) -> dict[int, float]:
    out = dict(a)
    for deg, coeff in b.items():
        val = out.get(deg, 0.0) + sign * coeff
        if abs(val) < 1e-12:
            out.pop(deg, None)
        else:
            out[deg] = val
    return out


def _poly_mul(a: dict[int, float], b: dict[int, float]) -> dict[int, float]:
    out: dict[int, float] = {}
    for d1, c1 in a.items():
        for d2, c2 in b.items():
            d = d1 + d2
            val = out.get(d, 0.0) + c1 * c2
            if abs(val) < 1e-12:
                out.pop(d, None)
            else:
                out[d] = val
    return out


def _ast_to_poly(node: ast.AST) -> dict[int, float]:
    if isinstance(node, ast.Expression):
        return _ast_to_poly(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        v = float(node.value)
        return {0: v} if abs(v) > 1e-12 else {}
    if isinstance(node, ast.Name):
        nid = node.id.lower()
        if nid == "x":
            return {1: 1.0}
        if nid in _SAFE_CONSTS:
            return {0: float(_SAFE_CONSTS[nid])}
        raise ValueError(f"Symbole inconnu dans le polynôme : {node.id}")
    if isinstance(node, ast.UnaryOp):
        inner = _ast_to_poly(node.operand)
        if isinstance(node.op, ast.USub):
            return {d: -c for d, c in inner.items()}
        if isinstance(node.op, ast.UAdd):
            return inner
    if isinstance(node, ast.BinOp):
        left = _ast_to_poly(node.left)
        right = _ast_to_poly(node.right)
        if isinstance(node.op, ast.Add):
            return _poly_add(left, right, 1.0)
        if isinstance(node.op, ast.Sub):
            return _poly_add(left, right, -1.0)
        if isinstance(node.op, ast.Mult):
            return _poly_mul(left, right)
        if isinstance(node.op, ast.Div):
            if set(right.keys()) <= {0} and abs(right.get(0, 0.0)) > 1e-12:
                denom = right[0]
                return {d: c / denom for d, c in left.items()}
        if isinstance(node.op, ast.Pow):
            if set(right.keys()) <= {0}:
                exp_f = right.get(0, 0.0)
                exp_i = int(round(exp_f))
                if abs(exp_f - exp_i) < 1e-9 and 0 <= exp_i <= 12:
                    res: dict[int, float] = {0: 1.0}
                    for _ in range(exp_i):
                        res = _poly_mul(res, left)
                    return res
    raise ValueError("Seuls les polynômes en x sont pris en charge symboliquement.")


def _format_poly(poly: dict[int, float]) -> str:
    if not poly:
        return "0"
    parts: list[str] = []
    for deg in sorted(poly.keys(), reverse=True):
        c = poly[deg]
        if abs(c) < 1e-12:
            continue
        sign = "-" if c < 0 else "+"
        mag = abs(c)
        c_str = _fmt_num(mag)
        if deg == 0:
            term = c_str
        elif deg == 1:
            term = "x" if abs(mag - 1.0) < 1e-10 else f"{c_str}x"
        else:
            term = f"x^{deg}" if abs(mag - 1.0) < 1e-10 else f"{c_str}x^{deg}"
        if not parts:
            parts.append(f"-{term}" if sign == "-" else term)
        else:
            parts.append(f" {sign} {term}")
    return "".join(parts) or "0"


def _solve_equation_query(raw: str) -> dict[str, Any] | None:
    cleaned = raw.strip()
    cleaned = re.sub(
        r"^(?:r[ée]sous|resoudre|r[ée]soudre|solution\s+de|trouve\s+x\s+pour|[ée]quation|equation)\s*[:\-]?\s*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip(" ?.")
    if "=" not in cleaned or cleaned.count("=") != 1:
        return None
    lhs_raw, rhs_raw = [p.strip() for p in cleaned.split("=", 1)]
    if not lhs_raw or not rhs_raw:
        return None
    if not re.search(r"\bx\b|\dx", f"{lhs_raw} {rhs_raw}", flags=re.IGNORECASE):
        return None

    try:
        lhs_poly = _ast_to_poly(ast.parse(_normalize_math_expr(lhs_raw, allow_x=True), mode="eval"))
        rhs_poly = _ast_to_poly(ast.parse(_normalize_math_expr(rhs_raw, allow_x=True), mode="eval"))
    except Exception:
        return None

    poly = _poly_add(lhs_poly, rhs_poly, -1.0)
    max_deg = max(poly.keys(), default=0)
    if max_deg > 2:
        return None

    a = poly.get(2, 0.0)
    b = poly.get(1, 0.0)
    c = poly.get(0, 0.0)
    norm_eq = f"{_format_poly(poly)} = 0"

    if abs(a) < 1e-12:
        if abs(b) < 1e-12:
            verdict = "Infinité de solutions (tout réel x convient)" if abs(c) < 1e-12 else "Aucune solution réelle (équation impossible)"
            md = f"### Résolution d'équation\n\n- Équation : `{cleaned}`\n- Forme réduite : `{norm_eq}`\n- Conclusion : **{verdict}**"
            return {
                "category": "equation",
                "title": "Équation algébrique",
                "answer_markdown": md,
                "speech_text": f"Équation {cleaned}. {verdict}.",
                "result_value": verdict,
            }
        sol = -c / b
        frac_note = ""
        try:
            frac = Fraction(-c).limit_denominator(10000) / Fraction(b).limit_denominator(10000)
            if frac.denominator != 1 and abs(float(frac) - sol) < 1e-9:
                frac_note = f" (fraction exacte : `{frac.numerator}/{frac.denominator}`)"
        except Exception:
            pass
        md = (
            f"### Résolution d'équation du 1er degré\n\n"
            f"- **Équation** : `{cleaned}`\n"
            f"- **Forme réduite** : `{norm_eq}`\n"
            f"- **Étape** : `x = {_fmt_num(-c)} / {_fmt_num(b)}`\n"
            f"- **Solution** : **`x = {_fmt_num(sol)}`**{frac_note}"
        )
        return {
            "category": "equation",
            "title": "Équation du 1er degré",
            "answer_markdown": md,
            "speech_text": f"La solution de {cleaned} est x égal {_fmt_num(sol)}.",
            "result_value": sol,
        }

    # 2nd degré : ax^2 + bx + c = 0
    delta = b * b - 4.0 * a * c
    steps = [
        f"- **Équation** : `{cleaned}`",
        f"- **Forme standard** : `{norm_eq}` (`a = {_fmt_num(a)}`, `b = {_fmt_num(b)}`, `c = {_fmt_num(c)}`)",
        f"- **Discriminant** : `Δ = b² - 4ac = {_fmt_num(delta)}`",
    ]
    if delta > 1e-12:
        sq = math.sqrt(delta)
        x1 = (-b - sq) / (2.0 * a)
        x2 = (-b + sq) / (2.0 * a)
        steps.append(f"- **Deux racines réelles** (`Δ > 0`) : **`x₁ = {_fmt_num(x1)}`** et **`x₂ = {_fmt_num(x2)}`**")
        speech = f"Discriminant positif {_fmt_num(delta)}. Deux solutions réelles : {_fmt_num(x1)} et {_fmt_num(x2)}."
        val: Any = [x1, x2]
    elif abs(delta) <= 1e-12:
        x0 = -b / (2.0 * a)
        steps.append(f"- **Racine double réelle** (`Δ = 0`) : **`x₀ = {_fmt_num(x0)}`**")
        speech = f"Discriminant nul. Solution unique : {_fmt_num(x0)}."
        val = x0
    else:
        sq_c = cmath.sqrt(delta)
        r1 = (-b - sq_c) / (2.0 * a)
        r2 = (-b + sq_c) / (2.0 * a)
        f_r1 = f"{_fmt_num(r1.real)} - {_fmt_num(abs(r1.imag))}i"
        f_r2 = f"{_fmt_num(r2.real)} + {_fmt_num(abs(r2.imag))}i"
        steps.append(f"- **Deux racines complexes** (`Δ < 0`) : **`x₁ = {f_r1}`** et **`x₂ = {f_r2}`**")
        speech = f"Discriminant négatif {_fmt_num(delta)}. Deux racines complexes : {f_r1} et {f_r2}."
        val = [f_r1, f_r2]

    md = "### Résolution d'équation du 2nd degré\n\n" + "\n".join(steps)
    return {
        "category": "equation",
        "title": "Équation du 2nd degré",
        "answer_markdown": md,
        "speech_text": speech,
        "result_value": val,
    }


# =====================================================================
# Analyse : Dérivée symbolique & Intégrale numérique (Simpson)
# =====================================================================

def _solve_calculus_query(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    deriv_m = re.match(
        r"^(?:d[ée]riv[ée]e(?:\s+de)?|derivee(?:\s+de)?)\s*[:\(]?\s*(.+?)\)?$",
        text,
        flags=re.IGNORECASE,
    )
    if deriv_m:
        expr_raw = deriv_m.group(1).strip()
        try:
            poly = _ast_to_poly(ast.parse(_normalize_math_expr(expr_raw, allow_x=True), mode="eval"))
        except Exception:
            return None
        deriv_poly = {deg - 1: deg * coeff for deg, coeff in poly.items() if deg >= 1}
        deriv_str = _format_poly(deriv_poly)
        md = (
            "### Dérivation symbolique\n\n"
            f"- **Fonction** : `f(x) = {_format_poly(poly)}`\n"
            f"- **Dérivée** : **`f'(x) = {deriv_str}`**"
        )
        return {
            "category": "calculus",
            "title": "Dérivée symbolique",
            "answer_markdown": md,
            "speech_text": f"La dérivée de {expr_raw} est {deriv_str}.",
            "result_value": deriv_str,
        }

    # Intégrale : "intégrale de x^2 de 0 à 3" ou "integrale(sin(x), 0, pi)"
    int_fn_m = re.match(
        r"^(?:int[ée]grale?)\s*\(\s*(.+?)\s*,\s*([^,]+)\s*,\s*([^)]+)\s*\)$",
        text,
        flags=re.IGNORECASE,
    )
    int_fr_m = re.match(
        r"^(?:int[ée]grale?)(?:\s+de)?\s+(.+?)\s+(?:de|entre)\s+([^\s]+)\s+(?:[àa]|et)\s+([^\s]+)\s*$",
        text,
        flags=re.IGNORECASE,
    )
    m = int_fn_m or int_fr_m
    if not m:
        return None
    expr_raw, a_raw, b_raw = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
    try:
        a_val = _eval_expr(a_raw)
        b_val = _eval_expr(b_raw)
        norm_expr = _normalize_math_expr(expr_raw, allow_x=True)
        tree = ast.parse(norm_expr, mode="eval")
        n = 1000
        h = (b_val - a_val) / n
        total = _eval_ast_node(tree, {"x": a_val}) + _eval_ast_node(tree, {"x": b_val})
        for i in range(1, n):
            xi = a_val + i * h
            w = 4.0 if i % 2 == 1 else 2.0
            total += w * float(_eval_ast_node(tree, {"x": xi}))
        integral_val = (h / 3.0) * total
        if not math.isfinite(integral_val):
            return None
    except Exception:
        return None

    md = (
        "### Intégrale définie (Méthode de Simpson, n = 1000)\n\n"
        f"- **Intégrande** : `f(x) = {expr_raw}`\n"
        f"- **Bornes** : `[{_fmt_num(a_val)} ; {_fmt_num(b_val)}]`\n"
        f"- **Résultat** : **`∫ f(x) dx ≈ {_fmt_num(integral_val, 8)}`**"
    )
    return {
        "category": "calculus",
        "title": "Intégrale numérique",
        "answer_markdown": md,
        "speech_text": f"L'intégrale de {expr_raw} entre {_fmt_num(a_val)} et {_fmt_num(b_val)} vaut environ {_fmt_num(integral_val, 4)}.",
        "result_value": integral_val,
    }


# =====================================================================
# Statistiques descriptives
# =====================================================================

def _solve_statistics_query(raw: str) -> dict[str, Any] | None:
    m = re.match(
        r"^(?:stats?|statistiques?|moyenne|[ée]cart[\s-]type|ecart[\s-]type|m[ée]diane|mediane|variance)\s*(?:de|des|pour|:)?\s*(.+)$",
        raw.strip(),
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    payload = m.group(1)
    nums = [float(x.replace(",", ".")) for x in re.findall(r"-?\d+(?:[.,]\d+)?", payload)]
    if len(nums) < 2:
        return None

    n = len(nums)
    total = sum(nums)
    mean_v = statistics.mean(nums)
    med_v = statistics.median(nums)
    stdev_v = statistics.stdev(nums) if n >= 2 else 0.0
    var_v = statistics.variance(nums) if n >= 2 else 0.0
    min_v = min(nums)
    max_v = max(nums)

    md = (
        "### Analyse statistique descriptive\n\n"
        "| Indicateur | Valeur |\n"
        "|---|---|\n"
        f"| Effectif (`n`) | **{n}** |\n"
        f"| Somme | `{_fmt_num(total)}` |\n"
        f"| Moyenne | **`{_fmt_num(mean_v, 4)}`** |\n"
        f"| Médiane | `{_fmt_num(med_v, 4)}` |\n"
        f"| Écart-type (échantillon) | `{_fmt_num(stdev_v, 4)}` |\n"
        f"| Variance | `{_fmt_num(var_v, 4)}` |\n"
        f"| Minimum / Maximum | `{_fmt_num(min_v)}` / `{_fmt_num(max_v)}` (étendue `{_fmt_num(max_v - min_v)}`) |"
    )
    return {
        "category": "statistics",
        "title": "Statistiques descriptives",
        "answer_markdown": md,
        "speech_text": f"Sur {n} valeurs : moyenne {_fmt_num(mean_v, 2)}, médiane {_fmt_num(med_v, 2)}, écart-type {_fmt_num(stdev_v, 2)}.",
        "result_value": {"n": n, "mean": mean_v, "median": med_v, "stdev": stdev_v},
    }


# =====================================================================
# Finance, Probabilités & Trading Sportif
# =====================================================================

def _solve_finance_query(raw: str) -> dict[str, Any] | None:
    q = raw.casefold()

    # 1. Probabilité implicite d'une cote
    if "probabilit" in q and "cote" in q and "kelly" not in q and "value" not in q:
        m = re.search(r"cote\s*(?:de|=|:)?\s*(\d+(?:[.,]\d+)?)", q)
        if m:
            odds = float(m.group(1).replace(",", "."))
            if odds > 1.0:
                p_imp = (1.0 / odds) * 100.0
                md = (
                    "### Probabilité implicite (Bookmaker)\n\n"
                    f"- **Cote décimale** : `@{odds:.2f}`\n"
                    f"- **Probabilité implicite brute** : **`{p_imp:.2f} %`** (`1 / {odds:.2f}`)"
                )
                return {
                    "category": "finance",
                    "title": "Probabilité implicite",
                    "answer_markdown": md,
                    "speech_text": f"Une cote de {odds:.2f} correspond à une probabilité implicite de {p_imp:.1f} pour cent.",
                    "result_value": p_imp,
                }

    # 2. Value bet & Critère de Kelly
    if any(k in q for k in ("kelly", "value bet", "valuebet", "espérance", "esperance")):
        m_odds = re.search(r"(?:cote|odds|@)\s*(?:de|=|:)?\s*(\d+(?:[.,]\d+)?)", q)
        m_prob = re.search(r"(?:proba(?:bilit[ée])?|confiance|p)\s*(?:de|=|:)?\s*(\d+(?:[.,]\d+)?)\s*%?", q)
        if m_odds and m_prob:
            odds = float(m_odds.group(1).replace(",", "."))
            p_raw = float(m_prob.group(1).replace(",", "."))
            p = p_raw / 100.0 if p_raw > 1.0 else p_raw
            if odds > 1.0 and 0.0 < p < 1.0:
                b = odds - 1.0
                ev = p * odds
                edge_pct = (ev - 1.0) * 100.0
                kelly_full = max(0.0, ((b * p) - (1.0 - p)) / b)
                kelly_quarter = kelly_full * 0.25
                m_bk = re.search(r"(?:bankroll|capital|mise)\s*(?:de|=|:)?\s*(\d+(?:[\s_]\d+)*(?:[.,]\d+)?)", q)
                bk_val = float(re.sub(r"\s+", "", m_bk.group(1)).replace(",", ".")) if m_bk else None
                verdict = "Rentable (Value positive)" if ev > 1.0 else "Non rentable (Value négative)"

                rows = [
                    f"| Cote | `@{odds:.2f}` (proba implicite `{100.0/odds:.2f} %`) |",
                    f"| Probabilité estimée | `{p*100:.2f} %` |",
                    f"| Expected Value (EV) | **`{ev:.3f}`** (Edge `{edge_pct:+.2f} %`) |",
                    f"| Verdict | **{verdict}** |",
                    f"| Kelly complet | `{kelly_full*100:.2f} %` de la bankroll |",
                    f"| Quart-Kelly prudent (recommandé) | **`{kelly_quarter*100:.2f} %`** de la bankroll |",
                ]
                if bk_val and bk_val > 0:
                    stake_q = bk_val * kelly_quarter
                    rows.append(f"| Mise conseillée (Quart-Kelly sur `{_fmt_num(bk_val)}`) | **`{_fmt_num(stake_q, 2)}`** |")
                md = "### Calcul Trading Sportif · Value Bet & Critère de Kelly\n\n| Métrique | Valeur |\n|---|---|\n" + "\n".join(rows)
                return {
                    "category": "finance",
                    "title": "Value Bet & Critère de Kelly",
                    "answer_markdown": md,
                    "speech_text": f"Expected value {ev:.2f}, soit un avantage de {edge_pct:+.1f} pour cent. Quart Kelly conseillé : {kelly_quarter*100:.1f} pour cent.",
                    "result_value": {"ev": ev, "edge_pct": edge_pct, "kelly_quarter": kelly_quarter},
                }

    # 3. Intérêts composés
    comp_m = re.search(
        r"int[ée]r[êe]ts?\s+compos[ée]s?\s*(?:de)?\s*(\d+(?:[\s_]\d+)*(?:[.,]\d+)?)\s*(?:à|a|avec)?\s*(\d+(?:[.,]\d+)?)\s*%\s*(?:sur|pendant)\s*(\d+)\s*ans?",
        q,
    )
    if comp_m:
        cap = float(re.sub(r"\s+", "", comp_m.group(1)).replace(",", "."))
        rate = float(comp_m.group(2).replace(",", ".")) / 100.0
        years = int(comp_m.group(3))
        if 0 <= years <= 200:
            final_cap = cap * ((1.0 + rate) ** years)
            gain = final_cap - cap
            md = (
                "### Projection d'intérêts composés\n\n"
                "| Paramètre | Valeur |\n|---|---|\n"
                f"| Capital initial | `{_fmt_num(cap, 2)}` |\n"
                f"| Taux annuel | `{rate*100:.2f} %` |\n"
                f"| Durée | `{years} ans` |\n"
                f"| **Capital final** | **`{_fmt_num(final_cap, 2)}`** |\n"
                f"| Intérêts nets générés | `+{_fmt_num(gain, 2)}` |"
            )
            return {
                "category": "finance",
                "title": "Intérêts composés",
                "answer_markdown": md,
                "speech_text": f"Au bout de {years} ans, le capital atteint {_fmt_num(final_cap, 2)}, soit {_fmt_num(gain, 2)} d'intérêts.",
                "result_value": final_cap,
            }

    # 4. TVA
    tva_m = re.search(
        r"tva\s*(?:de|à|a)?\s*(\d+(?:[.,]\d+)?)\s*%\s*(?:sur|de)?\s*(\d+(?:[\s_]\d+)*(?:[.,]\d+)?)",
        q,
    )
    if tva_m:
        taux = float(tva_m.group(1).replace(",", ".")) / 100.0
        ht = float(re.sub(r"\s+", "", tva_m.group(2)).replace(",", "."))
        tva = ht * taux
        ttc = ht + tva
        md = (
            "### Calcul TVA\n\n"
            f"- **Montant HT** : `{_fmt_num(ht, 2)}`\n"
            f"- **TVA ({taux*100:.2f} %)** : `{_fmt_num(tva, 2)}`\n"
            f"- **Montant TTC** : **`{_fmt_num(ttc, 2)}`**"
        )
        return {
            "category": "finance",
            "title": "Calcul TVA",
            "answer_markdown": md,
            "speech_text": f"Montant TTC : {_fmt_num(ttc, 2)}, dont {_fmt_num(tva, 2)} de TVA.",
            "result_value": ttc,
        }

    return None


# =====================================================================
# Arithmétique & Conversions de bases / d'unités
# =====================================================================

def _is_prime(n: int) -> bool:
    if n < 2:
        return False
    if n % 2 == 0:
        return n == 2
    d = 3
    while d * d <= n:
        if n % d == 0:
            return False
        d += 2
    return True


def _prime_factors(n: int) -> list[int]:
    factors: list[int] = []
    d = 2
    rem = n
    while d * d <= rem:
        while rem % d == 0:
            factors.append(d)
            rem //= d
        d += 1 if d == 2 else 2
    if rem > 1:
        factors.append(rem)
    return factors


def _solve_number_theory_and_bases(raw: str) -> dict[str, Any] | None:
    q = " ".join(raw.casefold().split())

    prime_m = re.match(r"^(?:est[\s-]+ce\s+que\s+)?(\d+)\s+est(?:\s+un\s+nombre)?\s+premier\s*\??$", q)
    if prime_m:
        n = int(prime_m.group(1))
        if n > 10**12:
            return None
        res = _is_prime(n)
        if res:
            md = f"### Test de primalité\n\n- **`{n}` est un nombre premier.**"
            speech = f"Oui, {n} est un nombre premier."
        else:
            facs = " × ".join(str(f) for f in _prime_factors(n)) if n >= 2 else "—"
            md = f"### Test de primalité\n\n- **`{n}` n'est pas premier.**\n- Décomposition : `{n} = {facs}`"
            speech = f"Non, {n} n'est pas premier."
        return {"category": "number_theory", "title": "Primalité", "answer_markdown": md, "speech_text": speech, "result_value": res}

    fac_m = re.match(r"^(?:facteurs?\s+premiers?|d[ée]compos(?:e|ition)(?:\s+en\s+facteurs)?)\s*(?:de)?\s*(\d+)\s*$", q)
    if fac_m:
        n = int(fac_m.group(1))
        if n < 2 or n > 10**12:
            return None
        facs = _prime_factors(n)
        expr = " × ".join(str(f) for f in facs)
        md = f"### Décomposition en facteurs premiers\n\n- **`{n} = {expr}`**"
        return {"category": "number_theory", "title": "Facteurs premiers", "answer_markdown": md, "speech_text": f"Les facteurs premiers de {n} sont {expr}.", "result_value": facs}

    base_m = re.match(
        r"^(0x[0-9a-f]+|0b[01]+|0o[0-7]+|\d+)\s+(?:en|vers|to)\s+(binaire|bin|hexad[ée]cimal|hexa|hex|octal|oct|d[ée]cimal|dec)\s*$",
        q,
    )
    if base_m:
        lit, target = base_m.group(1), base_m.group(2)
        try:
            num = int(lit, 0)
        except ValueError:
            return None
        if target in {"binaire", "bin"}:
            out = bin(num)
        elif target.startswith("hex"):
            out = hex(num).upper().replace("0X", "0x")
        elif target.startswith("oct"):
            out = oct(num)
        else:
            out = str(num)
        md = (
            "### Conversion de base numérique\n\n"
            "| Base | Représentation |\n|---|---|\n"
            f"| Décimal | `{num}` |\n"
            f"| Binaire | `{bin(num)}` |\n"
            f"| Octal | `{oct(num)}` |\n"
            f"| Hexadécimal | `{hex(num).upper().replace('0X', '0x')}` |\n\n"
            f"Résultat demandé : **`{out}`**"
        )
        return {"category": "base_conversion", "title": "Conversion de base", "answer_markdown": md, "speech_text": f"{lit} en {target} donne {out}.", "result_value": out}

    return None


def _try_unit_conversion(raw: str) -> dict[str, Any] | None:
    q = " ".join(raw.casefold().split())
    pattern = re.search(
        r"(-?\d+(?:[.,]\d+)?)\s*"
        r"(°?\s*[cfk]|celsius|fahrenheit|kelvin|"
        r"km/h|kmh|m/s|ms|mph|"
        r"km|kilom[èe]tres?|miles?|mi|ft|pieds?|inch|pouces?|m[èe]tres?|m|cm|mm|"
        r"tonnes?|t|kg|kilogrammes?|g|grammes?|mg|lb|livres?|oz|"
        r"octets?|o|ko|mo|go|to|"
        r"eur|euros?|€|fcfa|xof|xaf|cfa|"
        r"jours?|j|heures?|h|minutes?|min|secondes?|s)\b"
        r"(?:\s*(?:en|vers|to|=|->|à)\s*|\s+)"
        r"(°?\s*[cfk]|celsius|fahrenheit|kelvin|"
        r"km/h|kmh|m/s|ms|mph|"
        r"km|kilom[èe]tres?|miles?|mi|ft|pieds?|inch|pouces?|m[èe]tres?|m|cm|mm|"
        r"tonnes?|t|kg|kilogrammes?|g|grammes?|mg|lb|livres?|oz|"
        r"octets?|o|ko|mo|go|to|"
        r"eur|euros?|€|fcfa|xof|xaf|cfa|"
        r"jours?|j|heures?|h|minutes?|min|secondes?|s)\b",
        q,
    )
    if not pattern:
        return None
    val = float(pattern.group(1).replace(",", "."))

    def _norm(u: str) -> str:
        u = u.strip().replace(" ", "")
        mapping = {
            "°c": "c", "c": "c", "celsius": "c",
            "°f": "f", "f": "f", "fahrenheit": "f",
            "°k": "k", "k": "k", "kelvin": "k",
            "km/h": "km/h", "kmh": "km/h", "m/s": "m/s", "ms": "m/s", "mph": "mph",
            "km": "km", "kilomètre": "km", "kilometre": "km", "kilomètres": "km", "kilometres": "km",
            "mile": "miles", "miles": "miles", "mi": "miles",
            "ft": "ft", "pied": "ft", "pieds": "ft",
            "inch": "inch", "pouce": "inch", "pouces": "inch",
            "m": "m", "mètre": "m", "metre": "m", "mètres": "m", "metres": "m",
            "cm": "cm", "mm": "mm",
            "t": "t", "tonne": "t", "tonnes": "t",
            "kg": "kg", "kilogramme": "kg", "kilogrammes": "kg",
            "g": "g", "gramme": "g", "grammes": "g", "mg": "mg",
            "lb": "lb", "livre": "lb", "livres": "lb", "oz": "oz",
            "o": "o", "octet": "o", "octets": "o", "ko": "ko", "mo": "mo", "go": "go", "to": "to",
            "eur": "eur", "euro": "eur", "euros": "eur", "€": "eur",
            "fcfa": "fcfa", "xof": "fcfa", "xaf": "fcfa", "cfa": "fcfa",
            "j": "j", "jour": "j", "jours": "j",
            "h": "h", "heure": "h", "heures": "h",
            "min": "min", "minute": "min", "minutes": "min",
            "s": "s", "seconde": "s", "secondes": "s",
        }
        return mapping.get(u, u)

    src = _norm(pattern.group(2))
    dst = _norm(pattern.group(3))
    res: float | None = None

    if src == dst:
        res = val
    elif src in {"c", "f", "k"} and dst in {"c", "f", "k"}:
        celsius = val if src == "c" else ((val - 32.0) * 5.0 / 9.0 if src == "f" else val - 273.15)
        res = celsius if dst == "c" else (celsius * 9.0 / 5.0 + 32.0 if dst == "f" else celsius + 273.15)
    else:
        groups: tuple[dict[str, float], ...] = (
            {"km": 1000.0, "m": 1.0, "cm": 0.01, "mm": 0.001, "miles": 1609.344, "ft": 0.3048, "inch": 0.0254},
            {"t": 1_000_000.0, "kg": 1000.0, "g": 1.0, "mg": 0.001, "lb": 453.59237, "oz": 28.349523125},
            {"km/h": 1.0 / 3.6, "m/s": 1.0, "mph": 0.44704},
            {"o": 1.0, "ko": 1024.0, "mo": 1024.0**2, "go": 1024.0**3, "to": 1024.0**4},
            {"j": 86400.0, "h": 3600.0, "min": 60.0, "s": 1.0},
            {"eur": 655.957, "fcfa": 1.0},
        )
        for tbl in groups:
            if src in tbl and dst in tbl:
                res = (val * tbl[src]) / tbl[dst]
                break

    if res is None or not math.isfinite(res):
        return None
    formatted = _fmt_num(res, 2 if dst == "fcfa" else 6)
    note = " *(base binaire 1 Ko = 1024 octets)*" if src in {"o", "ko", "mo", "go", "to"} else ""
    md = f"### Conversion d'unités\n\n- **`{_fmt_num(val)} {src.upper()}` = `{formatted} {dst.upper()}`**{note}"
    return {
        "category": "unit_conversion",
        "title": "Conversion d'unités",
        "answer_markdown": md,
        "speech_text": f"{_fmt_num(val)} {src} équivaut à {formatted} {dst}.",
        "result_value": res,
    }


# =====================================================================
# Langage de calcul multi-lignes / variables & Arithmétique
# =====================================================================

def _solve_script_or_arithmetic(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    # Pourcentage rapide "15% de 250000"
    pct_m = re.search(
        r"^\s*(?:combien\s+font|calcule[zr]?\s+)?(\d+(?:[.,]\d+)?)\s*%\s*(?:de|du|des)\s*(\d+(?:[\s_]\d+)*(?:[.,]\d+)?)\s*\??$",
        text.casefold(),
    )
    if pct_m:
        pct = float(pct_m.group(1).replace(",", "."))
        base = float(re.sub(r"\s+", "", pct_m.group(2)).replace(",", "."))
        val = (pct / 100.0) * base
        md = f"### Calcul de pourcentage\n\n- `{pct:g}%` de `{_fmt_num(base)}` = **`{_fmt_num(val)}`**"
        return {
            "category": "arithmetic",
            "title": "Calcul de pourcentage",
            "answer_markdown": md,
            "speech_text": f"{pct:g} pour cent de {_fmt_num(base)} vaut {_fmt_num(val)}.",
            "result_value": val,
        }

    # Découpe en instructions via `;` ou sauts de ligne
    stripped = re.sub(
        r"^(?:calcule[zr]?|calculer?|combien\s+font|quel\s+est\s+le\s+r[ée]sultat\s+de|eval)\s*[:\-]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip(" ?.")

    if ";" in stripped or "\n" in stripped:
        stmts = [s.strip() for s in re.split(r"[;\n]+", stripped) if s.strip()]
    else:
        stmts = [stripped]

    if not stmts or len(stmts) > 25:
        return None

    env: dict[str, float] = {}
    trace: list[tuple[str, float]] = []
    last_val: float | None = None
    has_assignment = False

    # Si une seule instruction sans `=` ni opérateur/fonction mathématique, on ignore
    if len(stmts) == 1 and "=" not in stmts[0]:
        s0 = stmts[0]
        s0_l = s0.casefold()
        s0_l = s0_l.replace("racine carrée de", "sqrt(").replace("racine de", "sqrt(")
        if "sqrt(" in s0_l and s0_l.count("(") > s0_l.count(")"):
            s0_l += ")" * (s0_l.count("(") - s0_l.count(")"))
        s0_l = re.sub(r"\s+fois\s+|\s+x\s+", "*", s0_l)
        s0_l = re.sub(r"\s+divis[ée]\s+par\s+", "/", s0_l)
        s0_l = re.sub(r"\s+plus\s+", "+", s0_l)
        s0_l = re.sub(r"\s+moins\s+", "-", s0_l)
        if not re.search(rf"[+\-*/%^!]|(?:{_FUNC_NAMES_RE})\s*\(", s0_l, flags=re.IGNORECASE):
            return None
        stmts = [s0_l]

    for stmt in stmts:
        if "=" in stmt:
            parts = stmt.split("=")
            if len(parts) != 2:
                return None
            var_name = parts[0].strip().lower()
            rhs = parts[1].strip()
            if not re.fullmatch(r"[a-z_][a-z0-9_]{0,23}", var_name) or var_name in _SAFE_CONSTS or var_name in _SAFE_FUNCS:
                return None
            try:
                val = _eval_expr(rhs, env)
            except Exception:
                return None
            env[var_name] = val
            trace.append((var_name, val))
            last_val = val
            has_assignment = True
        else:
            try:
                val = _eval_expr(stmt, env)
            except Exception:
                return None
            trace.append((stmt, val))
            last_val = val

    if last_val is None:
        return None

    if has_assignment or len(trace) > 1:
        rows = "\n".join(f"| `{lhs}` | `{_fmt_num(val)}` |" for lhs, val in trace)
        md = (
            "### Exécution ORYX Compute (Script mathématique)\n\n"
            "| Expression / Variable | Valeur |\n|---|---|\n"
            f"{rows}\n\n"
            f"**Résultat final : `{_fmt_num(last_val)}`**"
        )
        return {
            "category": "script",
            "title": "Script de calcul scientifique",
            "answer_markdown": md,
            "speech_text": f"Script exécuté sur {len(trace)} instructions. Résultat final : {_fmt_num(last_val, 4)}.",
            "result_value": last_val,
        }

    expr_label = trace[0][0]
    md = f"### Calcul scientifique\n\n- `{expr_label}` = **`{_fmt_num(last_val)}`**"
    return {
        "category": "arithmetic",
        "title": "Calcul scientifique",
        "answer_markdown": md,
        "speech_text": f"Le résultat vaut {_fmt_num(last_val, 4)}.",
        "result_value": last_val,
    }


def _compute_syntax_guide() -> dict[str, Any]:
    md = (
        "### Guide du Langage de Calcul ORYX Compute v3\n\n"
        "| Domaine | Exemples supportés |\n|---|---|\n"
        "| **IA · Monte Carlo** | `montecarlo 1.85 1.15 5000` · `benchmark` |\n"
        "| **IA · Vecteurs & ML** | `cosinus([1, 2, 3], [2, 4, 5])` · `regression (1,2), (2,4), (3,5), (4,8)` |\n"
        "| **Scripts & Variables** | `a = 12; b = 5; c = sqrt(a^2 + b^2); c` |\n"
        "| **Équations 1er / 2nd degré** | `3x + 5 = 20` · `2x^2 - 5x + 2 = 0` |\n"
        "| **Dérivées & Intégrales** | `dérivée de 3x^3 - 4x^2 + 5x` · `intégrale de x^2 de 0 à 3` |\n"
        "| **Statistiques** | `statistiques 12, 15, 18, 10, 14` |\n"
        "| **Finance & Kelly** | `kelly cote 2.10 proba 55% bankroll 100000` · `intérêts composés 100000 à 5% sur 10 ans` |\n"
        "| **Arithmétique & Bases** | `facteurs premiers de 360` · `255 en binaire` · `0xFF en décimal` |\n"
        "| **Conversions d'unités** | `50 eur en fcfa` · `120 km/h en m/s` · `2.5 go en mo` · `37 °c en °f` |"
    )
    return {
        "category": "guide",
        "title": "Guide ORYX Compute",
        "answer_markdown": md,
        "speech_text": "ORYX Compute v3 prend en charge Monte Carlo, vecteurs IA, régression linéaire, variables, équations, dérivées, intégrales, statistiques et finance.",
        "result_value": None,
    }


def _parse_numeric_vector(raw_list: str) -> list[float] | None:
    try:
        parsed = ast.literal_eval(raw_list.strip())
    except Exception:
        return None
    if not isinstance(parsed, (list, tuple)) or not parsed:
        return None
    out: list[float] = []
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        out.append(float(item))
    return out


def _solve_ai_ml_query(raw: str) -> dict[str, Any] | None:
    """Résout les commandes IA / Machine Learning / Monte Carlo / Vecteurs (accélérées Rust FFI)."""
    text = raw.strip()
    q = " ".join(text.casefold().split())

    # 1. Benchmark moteur natif Rust vs Python
    if re.fullmatch(r"benchmark(?:\s+(?:rust|ia|moteur|natif|compute))?", q):
        bench = run_benchmark(5000)
        st = bench["status"]
        note = (
            f"\n- **Bibliothèque Rust chargée** : `{st['library_path']}`"
            if st["rust_active"]
            else f"\n- **Note** : Compilation Rust optionnelle disponible via `{st['build_command']}`."
        )
        md = (
            "### Benchmark Moteur IA ORYX\n\n"
            "| Indicateur | Valeur |\n|---|---|\n"
            f"| Moteur actif | **`{bench['backend']}`** |\n"
            f"| Simulations Monte Carlo | `{bench['iterations']}` matchs |\n"
            f"| Latence mesurée | **`{bench['latency_ms']:.2f} ms`** |\n"
            f"| Débit estimé | **`{bench['sims_per_sec']:,} sim/s`** |\n"
            f"{note}"
        ).replace(",", " ")
        return {
            "category": "ai_ml",
            "title": "Benchmark Moteur IA",
            "answer_markdown": md,
            "speech_text": f"Benchmark sur {bench['iterations']} simulations : {bench['latency_ms']:.2f} millisecondes avec {bench['backend']}.",
            "result_value": bench,
        }

    # 2. Simulation Monte Carlo
    mc_m = re.match(
        r"^(?:monte[\s-]?carlo|montecarlo|simulation(?:\s+monte[\s-]?carlo)?)\s+"
        r"(\d+(?:[.,]\d+)?)\s*(?:vs|,|;|\s)\s*(\d+(?:[.,]\d+)?)(?:\s+(\d+))?\s*$",
        q,
    )
    if mc_m:
        lam1 = float(mc_m.group(1).replace(",", "."))
        lam2 = float(mc_m.group(2).replace(",", "."))
        iters = int(mc_m.group(3)) if mc_m.group(3) else 5000
        mc = monte_carlo_match(lam1, lam2, iterations=iters)
        md = (
            f"### Simulation Monte Carlo ({mc['iterations']} matchs · {mc['backend']})\n\n"
            "| Indicateur | Estimation |\n|---|---|\n"
            f"| Paramètres Poisson | `λ₁ = {lam1:.2f}` · `λ₂ = {lam2:.2f}` |\n"
            f"| 1X2 (Domicile / Nul / Extérieur) | **`{mc['p_home']*100:.1f}%`** / `{mc['p_draw']*100:.1f}%` / `{mc['p_away']*100:.1f}%` |\n"
            f"| Plus de 2.5 buts (Over 2.5) | `{mc['p_over25']*100:.1f}%` |\n"
            f"| Les deux équipes marquent (BTTS) | `{mc['p_btts']*100:.1f}%` |\n"
            f"| Buts simulés moyens | `{mc['avg_goals_1']:.2f}` - `{mc['avg_goals_2']:.2f}` |\n"
            f"| Score exact le plus probable | **`{mc['top_score']}`** (`{mc['top_score_prob']*100:.1f}%`) |\n"
            f"| Latence calcul | `{mc['latency_ms']:.2f} ms` |"
        )
        return {
            "category": "ai_ml",
            "title": f"Monte Carlo ({mc['backend']})",
            "answer_markdown": md,
            "speech_text": (
                f"Simulation Monte Carlo sur {mc['iterations']} matchs : victoire domicile {mc['p_home']*100:.1f} pour cent, "
                f"score le plus fréquent {mc['top_score']}."
            ),
            "result_value": mc,
        }

    # 0. Modèle C++17 Dixon-Coles : "dixoncoles 1.85 1.15" ou "dixon-coles 1.85 1.15 -0.06"
    dc_m = re.match(
        r"^(?:dixon[\s_-]?coles|dc|cpp[\s_-]?match)\s+(\d+(?:[.,]\d+)?)\s+(\d+(?:[.,]\d+)?)(?:\s+(-?\d+(?:[.,]\d+)?))?\s*$",
        q,
    )
    if dc_m and dixon_coles_match is not None:
        l1 = float(dc_m.group(1).replace(",", "."))
        l2 = float(dc_m.group(2).replace(",", "."))
        rho = float(dc_m.group(3).replace(",", ".")) if dc_m.group(3) else -0.06
        dc = dixon_coles_match(l1, l2, rho=rho)
        top_txt = " · ".join(f"**{t['score']}** ({t['prob_pct']}%)" for t in dc["top_scores"])
        md = (
            f"### Modèle Dixon-Coles ({dc['backend']})\n\n"
            "| Indicateur | Probabilité |\n|---|---|\n"
            f"| Paramètres | `λ₁ = {dc['lambda_home']}` · `λ₂ = {dc['lambda_away']}` · `ρ = {dc['rho']}` |\n"
            f"| 1X2 (Domicile / Nul / Extérieur) | **`{dc['p_home_pct']}%`** / `{dc['p_draw_pct']}%` / `{dc['p_away_pct']}%` |\n"
            f"| Plus de 1.5 / Plus de 2.5 buts | `{dc['p_over15_pct']}%` / **`{dc['p_over25_pct']}%`** |\n"
            f"| BTTS Oui / BTTS + Plus de 2.5 | `{dc['p_btts_pct']}%` / **`{dc['p_btts_over25_pct']}%`** |\n"
            f"| Top 3 Scores Exacts | {top_txt} |\n"
            f"| Latence calcul | `{dc['latency_ms']} ms` |"
        )
        return {
            "category": "ai_ml",
            "title": f"Dixon-Coles ({dc['backend']})",
            "answer_markdown": md,
            "speech_text": (
                f"Modèle Dixon-Coles : domicile {dc['p_home_pct']} pour cent, nul {dc['p_draw_pct']} pour cent, "
                f"extérieur {dc['p_away_pct']} pour cent. Score le plus probable : {dc['top_scores'][0]['score']}."
            ),
            "result_value": dc,
        }

    # 0b. Benchmark C++17 + Rust FFI : "benchmark cpp"
    if re.match(r"^(?:benchmark\s+c\+\+|benchmark\s+cpp|cpp\s+benchmark|c\+\+\s+status)\s*$", q) and run_cpp_benchmark is not None:
        cb = run_cpp_benchmark(5000)
        rb = run_benchmark(5000)
        md = (
            "### Benchmark Moteurs Natifs (C++17 FFI + Rust FFI)\n\n"
            "| Moteur | Opération (5 000 itérations) | Latence | Débit |\n|---|---|---|---|\n"
            f"| **{cb['backend']}** | Matrices Dixon-Coles 11×11 | `{cb['latency_ms']} ms` | `{cb['matrices_per_sec']:,} mat/s` |\n"
            f"| **{rb['backend']}** | Simulations Monte Carlo | `{rb['latency_ms']} ms` | `{rb['sims_per_sec']:,} sim/s` |"
        )
        return {
            "category": "ai_ml",
            "title": "Benchmark C++17 + Rust",
            "answer_markdown": md,
            "speech_text": f"Benchmark C plus plus : {cb['latency_ms']} millisecondes. Rust : {rb['latency_ms']} millisecondes.",
            "result_value": {"cpp": cb, "rust": rb},
        }

    # 3. Similarité cosinus / produit scalaire / norme L2
    vec_m = re.match(
        r"^(?:cosinus|cosine|sim|similarit[ée]|dot|produit[\s_]+scalaire|norme|norm)\s*\(\s*(\[[^\]]+\])\s*(?:,\s*(\[[^\]]+\]))?\s*\)\s*$",
        text,
        flags=re.IGNORECASE,
    )
    if vec_m:
        cmd = text.split("(", 1)[0].strip().casefold()
        v1 = _parse_numeric_vector(vec_m.group(1))
        if v1 is None:
            return None
        if cmd in {"norme", "norm"} and vec_m.group(2) is None:
            norm_val = math.sqrt(sum(x * x for x in v1))
            md = f"### Norme Euclidienne (L2)\n\n- `||u||₂` = **`{_fmt_num(norm_val, 6)}`** (dimension `{len(v1)}`)"
            return {
                "category": "ai_ml",
                "title": "Norme vectorielle L2",
                "answer_markdown": md,
                "speech_text": f"La norme L2 du vecteur vaut {_fmt_num(norm_val, 4)}.",
                "result_value": norm_val,
            }
        if vec_m.group(2) is None:
            return None
        v2 = _parse_numeric_vector(vec_m.group(2))
        if v2 is None or len(v1) != len(v2):
            return None
        dot_val = sum(x * y for x, y in zip(v1, v2))
        n1 = math.sqrt(sum(x * x for x in v1))
        n2 = math.sqrt(sum(y * y for y in v2))
        cos_val = cosine_similarity(v1, v2)
        st = get_native_engine_status()
        interp = (
            "Vecteurs très proches" if cos_val >= 0.85
            else ("Corrélation modérée" if cos_val >= 0.4
                  else ("Quasi orthogonaux" if abs(cos_val) < 0.15 else "Orientations opposées"))
        )
        md = (
            f"### Algèbre Vectorielle IA ({st['label']})\n\n"
            "| Métrique | Valeur |\n|---|---|\n"
            f"| Dimension | `{len(v1)}` |\n"
            f"| **Similarité Cosinus** | **`{cos_val:.6f}`** ({interp}) |\n"
            f"| Produit scalaire (`u · v`) | `{_fmt_num(dot_val, 6)}` |\n"
            f"| Normes (`||u||`, `||v||`) | `{_fmt_num(n1, 4)}` · `{_fmt_num(n2, 4)}` |"
        )
        return {
            "category": "ai_ml",
            "title": "Vecteurs & Similarité Cosinus",
            "answer_markdown": md,
            "speech_text": f"Similarité cosinus égale à {cos_val:.4f}. {interp}.",
            "result_value": {"cosine": cos_val, "dot": dot_val},
        }

    # 4. Régression linéaire (Machine Learning - Moindres carrés ordinaires)
    if re.match(r"^(?:r[ée]gression(?:\s+lin[ée]aire)?|linear[\s_]+regression)\b", q):
        pairs = re.findall(r"\(\s*(-?\d+(?:[.,]\d+)?)\s*[,;]\s*(-?\d+(?:[.,]\d+)?)\s*\)", text)
        if len(pairs) >= 2:
            xs = [float(a.replace(",", ".")) for a, _ in pairs]
            ys = [float(b.replace(",", ".")) for _, b in pairs]
            n = len(xs)
            mx = sum(xs) / n
            my = sum(ys) / n
            sxx = sum((x - mx) ** 2 for x in xs)
            if sxx <= 1e-12:
                return None
            sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            slope = sxy / sxx
            intercept = my - slope * mx
            preds = [slope * x + intercept for x in xs]
            ss_res = sum((y - p) ** 2 for y, p in zip(ys, preds))
            ss_tot = sum((y - my) ** 2 for y in ys)
            r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
            mse = ss_res / n
            sorted_x = sorted(xs)
            diffs = [sorted_x[i + 1] - sorted_x[i] for i in range(len(sorted_x) - 1) if sorted_x[i + 1] > sorted_x[i]]
            step = sum(diffs) / len(diffs) if diffs else 1.0
            x_next = max(xs) + step
            y_next = slope * x_next + intercept
            sign_b = "+" if intercept >= 0 else "-"
            eq_str = f"y = {_fmt_num(slope, 4)}x {sign_b} {_fmt_num(abs(intercept), 4)}"
            md = (
                "### Régression Linéaire (Machine Learning · Moindres Carrés)\n\n"
                "| Paramètre | Valeur |\n|---|---|\n"
                f"| Échantillon | `{n}` points |\n"
                f"| **Modèle ajusté** | **`{eq_str}`** |\n"
                f"| Coefficient `R²` | **`{r2:.4f}`** |\n"
                f"| Erreur quadratique moyenne (MSE) | `{mse:.4f}` |\n"
                f"| Prédiction au pas suivant (`x = {_fmt_num(x_next, 2)}`) | **`{_fmt_num(y_next, 4)}`** |"
            )
            return {
                "category": "ai_ml",
                "title": "Régression Linéaire ML",
                "answer_markdown": md,
                "speech_text": f"Modèle ajusté : {eq_str}, avec un R carré de {r2:.2f}.",
                "result_value": {"slope": slope, "intercept": intercept, "r2": r2, "next_y": y_next},
            }

    return None


def evaluate_compute_query(query: str, *, force: bool = False) -> dict[str, Any] | None:
    """Évalue une requête dans le langage de calcul ORYX Compute v3."""
    raw = str(query or "").replace("\r\n", "\n").strip()
    if not raw:
        return _compute_syntax_guide() if force else None

    # Ne pas intercepter un bloc de code Python/JS comme script de calcul
    if not force and (
        "```" in raw
        or re.search(r"^\s*(?:def |class |import |from |function |SELECT )", raw, flags=re.IGNORECASE | re.MULTILINE)
    ):
        return None

    for solver in (
        _solve_ai_ml_query,
        _solve_calculus_query,
        _solve_statistics_query,
        _solve_finance_query,
        _solve_number_theory_and_bases,
        _solve_equation_query,
        _try_unit_conversion,
        _solve_script_or_arithmetic,
    ):
        res = solver(raw)
        if res is not None:
            return res

    return _compute_syntax_guide() if force else None
