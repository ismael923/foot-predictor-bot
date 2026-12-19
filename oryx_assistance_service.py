"""Moteur conversationnel universel ORYX Assistance (séparé du bot Terminat-AI).

Principes :
- Universel par défaut : répond aux salutations, questions générales, culture,
  calculs mathématiques sécurisés (`ast`), date/heure et recherche Web multi-sources.
- Cloisonné : n'injecte JAMAIS de matchs ni de statistiques de paris sauf si
  l'utilisateur en parle explicitement ou active le mode `sport` / `bot`.
- Évolutif à 0 % CPU local : si une clé LLM Cloud (`GEMINI_API_KEY`, `GROQ_API_KEY`,
  `OPENAI_API_KEY` ou `ANTHROPIC_API_KEY`) est définie dans l'environnement,
  ORYX Assistance s'appuie dessus automatiquement tout en conservant le Web RAG.
"""

from __future__ import annotations

import ast
import logging
import math
import operator
import os
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from oryx_compute_engine import evaluate_compute_query
from src.config import HISTORY_DB_PATH, OLLAMA_BASE_URL, OLLAMA_MODEL, OLLAMA_SECOND_MODEL
try:
    from colab_ollama_bridge import get_active_ollama_endpoint as _get_colab_ollama_endpoint
except ImportError:
    _get_colab_ollama_endpoint = None
try:
    from pc_security_guardian import (
        get_pc_live_status as _get_pc_live_status,
        run_security_audit as _run_pc_security_audit,
        scan_local_file_security as _scan_local_file_security,
        trigger_defender_quick_scan as _trigger_defender_quick_scan,
    )
except ImportError:
    _get_pc_live_status = None
    _run_pc_security_audit = None
    _scan_local_file_security = None
    _trigger_defender_quick_scan = None
try:
    from gemini_web_engine import (
        ask_gemini_with_google_tools as _ask_gemini_with_google_tools,
        has_url as _has_url,
    )
except ImportError:
    _ask_gemini_with_google_tools = None
    _has_url = None
from web_research_service import (
    TerminatAssistant,
    _search_duckduckgo_html,
    _search_duckduckgo_instant,
    _search_duckduckgo_lite,
    _search_google_news_rss,
    _search_wikipedia_en,
    _search_wikipedia_fr,
    extract_compact_keywords,
    extract_search_query,
    suggest_wikipedia_spelling,
)

logger = logging.getLogger(__name__)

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
_SAFE_FUNCS = {
    "sqrt": math.sqrt,
    "abs": abs,
    "round": round,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
}
_SAFE_CONSTS = {
    "pi": math.pi,
    "e": math.e,
}

_FR_DAYS = (
    "lundi",
    "mardi",
    "mercredi",
    "jeudi",
    "vendredi",
    "samedi",
    "dimanche",
)
_FR_MONTHS = (
    "",
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)

_GREETING_EXACT = frozenset(
    {
        "bonjour",
        "salut",
        "coucou",
        "bonsoir",
        "hello",
        "hi",
        "hey",
        "yo",
        "wesh",
        "cc",
        "slt",
        "bjr",
        "bsr",
        "merci",
        "ok",
        "daccord",
        "d'accord",
        "ca va",
        "ça va",
        "comment vas tu",
        "comment tu vas",
        "tu vas bien",
        "cv",
        "au revoir",
        "bonne nuit",
        "a plus",
        "à plus",
    }
)

_IDENTITY_KEYWORDS = (
    "qui es-tu",
    "qui es tu",
    "tu es qui",
    "ton nom",
    "comment tu t'appelles",
    "comment t'appelles",
    "presente-toi",
    "présente-toi",
    "presente toi",
    "présente toi",
    "que peux-tu faire",
    "que peux tu faire",
    "tu fais quoi",
    "c'est quoi oryx",
)

_DATETIME_KEYWORDS = (
    "quelle heure",
    "il est quelle heure",
    "quel jour",
    "quelle date",
    "nous sommes quel",
    "date d'aujourd'hui",
    "date aujourd'hui",
)

_BOT_BRAIN_KEYWORDS = (
    "terminat",
    "brier",
    "log-loss",
    "logloss",
    "auto-apprentissage",
    "autoapprentissage",
    "pronostic",
    "pronostics",
    "tickets",
    "marchés rentables",
    "marches rentables",
    "roi du bot",
    "mon bot",
    "seuils adaptatifs",
    "soutenance",
)

_SPORT_KEYWORDS = (
    "match",
    "matchs",
    "score",
    "scores",
    "cote",
    "cotes",
    "classement",
    "ligue",
    "champions league",
    "premier league",
    "liga",
    "serie a",
    "bundesliga",
    "nba",
    "atp",
    "wta",
    "football",
    "basketball",
    "tennis",
    "buteur",
    "buts",
    "blessure",
    "blessures",
    "1xbet",
    " vs ",
)

_CYBER_KEYWORDS = (
    "cyber",
    "securite de mon pc",
    "sécurité de mon pc",
    "securite pc",
    "sécurité pc",
    "protege mon pc",
    "protège mon pc",
    "defense de mon pc",
    "défense de mon pc",
    "audit pc",
    "audit securite",
    "audit sécurité",
    "pare-feu",
    "pare feu",
    "firewall",
    "windows defender",
    "antivirus",
    "ports ouverts",
    "port ouvert",
    "connexions reseau",
    "connexions réseau",
    "processus suspects",
    "demarrage windows",
    "démarrage windows",
    "malware",
    "virus",
    "sha256",
    "scan defender",
    "analyse defender",
)

_PC_STATUS_KEYWORDS = (
    "etat de mon pc",
    "état de mon pc",
    "etat du pc",
    "état du pc",
    "sante de mon pc",
    "santé de mon pc",
    "niveau de batterie",
    "ma batterie",
    "batterie du pc",
    "mon cpu",
    "utilisation cpu",
    "charge cpu",
    "ma ram",
    "memoire ram",
    "mémoire ram",
    "espace disque",
    "disque dur",
)


def _safe_eval_ast(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _safe_eval_ast(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name):
        key = node.id.lower()
        if key in _SAFE_CONSTS:
            return float(_SAFE_CONSTS[key])
        raise ValueError(f"Symbole non autorisé : {node.id}")
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
        left = _safe_eval_ast(node.left)
        right = _safe_eval_ast(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("Exposant trop grand")
        return float(_SAFE_BIN_OPS[type(node.op)](left, right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
        return float(_SAFE_UNARY_OPS[type(node.op)](_safe_eval_ast(node.operand)))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        fn_name = node.func.id.lower()
        if fn_name in _SAFE_FUNCS and len(node.args) == 1 and not node.keywords:
            return float(_SAFE_FUNCS[fn_name](_safe_eval_ast(node.args[0])))
    raise ValueError("Expression mathématique non prise en charge")


def _try_solve_math(question: str) -> tuple[str, float] | None:
    """Détecte et résout proprement un calcul mathématique ou un pourcentage."""
    raw = str(question or "").strip()
    lowered = raw.casefold()

    pct_match = re.search(
        r"(\d+(?:[.,]\d+)?)\s*%\s*(?:de|du|des)\s*(\d+(?:[\s_]\d+)*(?:[.,]\d+)?)",
        lowered,
    )
    if pct_match:
        pct = float(pct_match.group(1).replace(",", "."))
        base = float(re.sub(r"\s+", "", pct_match.group(2)).replace(",", "."))
        result = (pct / 100.0) * base
        expr = f"{pct:g}% de {base:g}"
        return expr, result

    cleaned = lowered
    cleaned = re.sub(
        r"^(?:(?:hey|ok|dis|salut|bonjour)\s+)?(?:oryx|orix|aurix|boris)\s+",
        "",
        cleaned,
    ).strip()
    cleaned = re.sub(
        r"^(?:combien\s+font|calcule[zr]?|calculer?|quel\s+est\s+le\s+r[ée]sultat\s+de|r[ée]sous|resous)\s+",
        "",
        cleaned,
    ).strip(" ?=!.")
    cleaned = cleaned.replace("racine carrée de", "sqrt(").replace("racine de", "sqrt(")
    if "sqrt(" in cleaned and cleaned.count("(") > cleaned.count(")"):
        cleaned += ")" * (cleaned.count("(") - cleaned.count(")"))
    cleaned = cleaned.replace(",", ".").replace("×", "*").replace("÷", "/")
    cleaned = re.sub(r"\s+fois\s+", "*", cleaned)
    cleaned = re.sub(r"\s+x\s+", "*", cleaned)
    cleaned = re.sub(r"\s+divis[ée]\s+par\s+", "/", cleaned)
    cleaned = re.sub(r"\s+plus\s+", "+", cleaned)
    cleaned = re.sub(r"\s+moins\s+", "-", cleaned)
    cleaned = re.sub(r"(?<=\d)\s+(?=\d)", "", cleaned)

    if not re.search(r"[+\-*/%]|sqrt\(", cleaned):
        return None
    if not re.fullmatch(r"[0-9a-zA-Z_+\-*/%().\s]+", cleaned):
        return None
    try:
        tree = ast.parse(cleaned, mode="eval")
        val = _safe_eval_ast(tree)
        if not math.isfinite(val):
            return None
        return cleaned.strip(), val
    except Exception:
        return None


_LLM_ENV_KEYS = frozenset(
    {
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "ORYX_ALLOW_OLLAMA_CHAT",
        "ORYX_OLLAMA_MODEL",
    }
)

_FRENCH_JOKES = (
    "Pourquoi les développeurs n'aiment-ils pas la nature ? Parce qu'il y a trop de bugs !",
    "Qu'est-ce qu'un algorithme qui fait du sport ? Un algorithme qui court en boucle.",
    "Que dit une base de données à une autre ? « On se rejoint sur la clé primaire ! »",
    "Pourquoi le serveur web est-il allé chez le médecin ? Parce qu'il avait une erreur 500 de tension.",
    "Quel est le comble pour une intelligence artificielle ? Perdre le fil de sa pensée pendant une soutenance !",
)


def _refresh_llm_env_keys() -> None:
    """Relit à chaud les clés LLM depuis `.env` si elles sont vides en mémoire."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key not in _LLM_ENV_KEYS:
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1].strip()
            if val and not os.environ.get(key, "").strip():
                os.environ[key] = val
    except OSError:
        return


def _try_convert_units(question: str) -> str | None:
    """Convertit les unités courantes (longueur, masse, température, devises FCFA/EUR, temps)."""
    raw = " ".join(str(question or "").split())
    pattern = re.search(
        r"(-?\d+(?:[.,]\d+)?)\s*"
        r"(°?\s*[cf]|celsius|fahrenheit|km|kilom[èe]tres?|miles?|mi|m[èe]tres?|m|cm|"
        r"kg|kilogrammes?|g|grammes?|lb|livres?|eur|euros?|€|fcfa|xof|xaf|cfa|"
        r"heures?|h|minutes?|min|secondes?|s)\b"
        r"(?:\s*(?:en|vers|to|=|->|à)\s*|\s+)"
        r"(°?\s*[cf]|celsius|fahrenheit|km|kilom[èe]tres?|miles?|mi|m[èe]tres?|m|cm|"
        r"kg|kilogrammes?|g|grammes?|lb|livres?|eur|euros?|€|fcfa|xof|xaf|cfa|"
        r"heures?|h|minutes?|min|secondes?|s)\b",
        raw.casefold(),
    )
    if not pattern:
        return None
    val = float(pattern.group(1).replace(",", "."))

    def _norm_unit(u: str) -> str:
        u = u.strip().replace(" ", "")
        if u in {"°c", "c", "celsius"}:
            return "c"
        if u in {"°f", "f", "fahrenheit"}:
            return "f"
        if u in {"km", "kilomètre", "kilometre", "kilomètres", "kilometres"}:
            return "km"
        if u in {"mile", "miles", "mi"}:
            return "miles"
        if u in {"m", "mètre", "metre", "mètres", "metres"}:
            return "m"
        if u == "cm":
            return "cm"
        if u in {"kg", "kilogramme", "kilogrammes"}:
            return "kg"
        if u in {"g", "gramme", "grammes"}:
            return "g"
        if u in {"lb", "livre", "livres"}:
            return "lb"
        if u in {"eur", "euro", "euros", "€"}:
            return "eur"
        if u in {"fcfa", "xof", "xaf", "cfa"}:
            return "fcfa"
        if u in {"h", "heure", "heures"}:
            return "h"
        if u in {"min", "minute", "minutes"}:
            return "min"
        if u in {"s", "seconde", "secondes"}:
            return "s"
        return u

    src = _norm_unit(pattern.group(2))
    dst = _norm_unit(pattern.group(3))
    if src == dst:
        return f"{val:g} {src} = {val:g} {dst}"

    res: float | None = None
    # Températures
    if src == "c" and dst == "f":
        res = val * 9.0 / 5.0 + 32.0
    elif src == "f" and dst == "c":
        res = (val - 32.0) * 5.0 / 9.0
    # Longueurs
    elif src in {"km", "m", "cm", "miles"} and dst in {"km", "m", "cm", "miles"}:
        to_m = {"km": 1000.0, "m": 1.0, "cm": 0.01, "miles": 1609.344}
        res = (val * to_m[src]) / to_m[dst]
    # Masses
    elif src in {"kg", "g", "lb"} and dst in {"kg", "g", "lb"}:
        to_g = {"kg": 1000.0, "g": 1.0, "lb": 453.59237}
        res = (val * to_g[src]) / to_g[dst]
    # Devises zone CFA / Euro (parité fixe officielle 1 EUR = 655.957 FCFA)
    elif src == "eur" and dst == "fcfa":
        res = val * 655.957
    elif src == "fcfa" and dst == "eur":
        res = val / 655.957
    # Durées
    elif src in {"h", "min", "s"} and dst in {"h", "min", "s"}:
        to_s = {"h": 3600.0, "min": 60.0, "s": 1.0}
        res = (val * to_s[src]) / to_s[dst]

    if res is None or not math.isfinite(res):
        return None
    formatted = f"{res:,.2f}".replace(",", " ") if dst == "fcfa" else f"{res:.6g}"
    return f"Conversion : {val:g} {src.upper()} = {formatted} {dst.upper()}"


def _try_local_conversation(question: str) -> tuple[str, str] | None:
    """Répond naturellement aux échanges quotidiens légers hors LLM externe."""
    q = " ".join(str(question or "").casefold().split())
    if any(k in q for k in ("blague", "fais-moi rire", "fais moi rire", "raconte une histoire drole", "drôle", "drole")):
        idx = abs(hash(question + str(int(time.time() // 5)))) % len(_FRENCH_JOKES)
        joke = _FRENCH_JOKES[idx]
        return f"😄 Voici une petite blague :\n\n{joke}", joke
    if any(k in q for k in ("tu dors", "tu manges", "tu es humain", "es-tu humain", "tu as quel âge", "tu as quel age")):
        txt = (
            "Je suis une intelligence artificielle (ORYX Assistance) : je ne dors ni ne mange, "
            "et je fonctionne 24h/24 sur votre ordinateur pour vous aider dans vos recherches, calculs et projets !"
        )
        return txt, txt
    if any(k in q for k in ("je m'ennuie", "je m ennuie", "j'ennuie")):
        txt = (
            "On peut s'occuper ensemble ! Demandez-moi une blague, un fait scientifique étonnant sur le Web, "
            "un quiz rapide ou un coup de main pour préparer votre soutenance."
        )
        return txt, txt
    if any(k in q for k in ("j'ai faim", "jai faim")):
        txt = "Bon appétit d'avance ! Si vous cherchez une idée de recette rapide, dites-moi quels ingrédients vous avez."
        return txt, txt
    if any(k in q for k in ("comment réviser", "comment reviser", "conseil soutenance", "préparer ma soutenance", "preparer ma soutenance")):
        txt = (
            "Pour réussir votre soutenance :\n"
            "• Structurez en 3 temps : Problématique → Architecture & Choix techniques → Démonstration live & Résultats.\n"
            "• Préparez des chiffres concrets (Brier Score, Log-Loss, ROI, séparation ORYX Assistance / Terminat-AI).\n"
            "• Anticipez 3 questions du jury (sécurité `.env`, gestion mémoire/CPU, gestion des erreurs réseau)."
        )
        return txt, "Pour réussir votre soutenance, structurez votre présentation entre problématique, architecture, démonstration et chiffres mesurés."
    if q in {"aide", "aide-moi", "aide moi", "au secours", "help"}:
        txt = (
            "Je suis là pour vous aider ! Dites-moi ce dont vous avez besoin :\n"
            "• Une recherche Web factuelle (ex. : « Qu'est-ce que l'apprentissage par renforcement ? »)\n"
            "• Un calcul ou une conversion (ex. : « 15% de 250000 » ou « 50 eur en fcfa »)\n"
            "• Un conseil de code/soutenance ou une analyse sportive."
        )
        return txt, "Dites-moi ce que vous cherchez : question Web, calcul, conversion, ou aide à votre projet."
    if any(k in q for k in ("merci beaucoup", "c'est gentil", "bravo", "super", "génial", "genial", "parfait", "nickel")):
        txt = "Avec grand plaisir ! N'hésitez pas dès que vous avez une autre question."
        return txt, txt
    if re.fullmatch(r"(?:test|1\s*2\s*3|allo|allô|ping)\b.*", q):
        txt = "Tout fonctionne parfaitement ! ORYX Assistance est prêt : posez votre question à l'écrit ou au micro."
        return txt, txt
    return None


_GROUNDING_STOP_WORDS = frozenset(
    {
        "les", "des", "une", "dans", "pour", "avec", "sans", "sur", "sous", "vers",
        "chez", "entre", "mais", "donc", "alors", "est", "sont", "etre", "avoir",
        "fait", "faire", "peux", "peut", "moi", "toi", "mon", "ton", "son", "mes",
        "tes", "ses", "notre", "votre", "leur", "leurs", "que", "qui", "quoi",
        "quel", "quelle", "quels", "quelles", "comment", "pourquoi", "quand",
        "combien", "tout", "tous", "toute", "toutes", "cette", "cet", "ces",
        "ceci", "cela", "dis", "dites", "explique", "expliquez", "parle", "donne",
        "cherche", "trouve", "savoir", "connais", "connaitre", "bonjour", "salut",
        "merci", "sil", "plait", "stp", "svp", "plus", "moins", "tres", "bien",
        "aussi", "comme", "ete", "etait", "sera", "gagne", "gagner", "annee",
        "cest", "quest", "quil", "elle", "ils", "elles", "aux", "par", "pas",
    }
)

_SOURCE_PRIORITY = {
    "Wikipédia FR": 5,
    "DuckDuckGo Synthèse": 4,
    "Wikipédia EN": 3,
    "Web (DuckDuckGo)": 2,
    "DuckDuckGo": 2,
    "Actualités Web": 1,
}


def _strip_accents(text: str) -> str:
    nfd = unicodedata.normalize("NFD", str(text or ""))
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")


def _significant_tokens(text: str) -> list[str]:
    """Extrait les tokens porteurs de sens (>= 3 car., sigles >= 2 car. majuscules, nombres >= 2 chiffres)."""
    raw = _strip_accents(text)
    tokens: list[str] = []
    seen: set[str] = set()
    for raw_tok in re.findall(r"[A-Za-z0-9]{2,}", raw):
        low = raw_tok.casefold()
        if low in _GROUNDING_STOP_WORDS:
            continue
        is_acronym = raw_tok.isupper() and len(raw_tok) >= 2
        is_num = raw_tok.isdigit() and len(raw_tok) >= 2
        if len(low) >= 3 or is_acronym or is_num:
            if low not in seen:
                seen.add(low)
                tokens.append(low)
    return tokens


def _score_source_relevance(question: str, source_item: Mapping[str, str]) -> float:
    q_tokens = _significant_tokens(question)
    if not q_tokens:
        return 0.0
    title_norm = _strip_accents(str(source_item.get("title") or "")).casefold()
    snip_norm = _strip_accents(str(source_item.get("snippet") or "")).casefold()
    combined = f"{title_norm} {snip_norm}"

    score_sum = 0.0
    for tok in q_tokens:
        pat = rf"\b{re.escape(tok)}"
        if re.search(pat, title_norm):
            score_sum += 1.0
        elif re.search(pat, snip_norm):
            score_sum += 0.65

    score = score_sum / len(q_tokens)

    # Contrôle strict des années mentionnées (évite les confusions temporelles ou années fictives)
    q_years = re.findall(r"\b(?:19\d{2}|20\d{2})\b", question)
    for yr in q_years:
        if re.search(rf"\b{yr}\b", combined):
            score += 0.25
        else:
            score -= 0.45

    return max(0.0, score)


def _filter_relevant_sources(
    question: str,
    sources: list[dict[str, str]],
    max_results: int = 5,
) -> list[dict[str, str]]:
    """Ne conserve que les sources Web réellement pertinentes par rapport à la question."""
    q_tokens = _significant_tokens(question)
    if not q_tokens:
        return []
    min_score = 0.50 if len(q_tokens) <= 2 else 0.35
    scored: list[tuple[float, int, dict[str, str]]] = []
    for item in sources:
        rel = _score_source_relevance(question, item)
        if rel >= min_score:
            prio = _SOURCE_PRIORITY.get(str(item.get("source") or ""), 0)
            scored.append((round(rel, 3), prio, item))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [t[2] for t in scored[:max_results]]


def _is_factual_question(question: str) -> bool:
    """Distingue une question factuelle vérifiable d'une tâche rédactionnelle/créative."""
    raw = str(question or "").strip()
    low = _strip_accents(raw).casefold()
    creative_verbs = (
        "ecris", "redige", "traduis", "reformule", "corrige",
        "plan de", "idees de", "poeme", "email", "e-mail", "lettre de",
        "invente", "imagine", "raconte", "resume",
    )
    if any(low.startswith(v) or f" {v} " in f" {low} " for v in creative_verbs):
        return False

    factual_markers = (
        "qui est", "qui a", "quand", "en quelle annee", "ou se", "ou est",
        "quelle est", "quel est", "quels sont", "quelles sont", "combien",
        "definition", "capitale", "president", "population", "prix",
        "actualite", "histoire de", "date de", "fondateur", "inventeur",
    )
    if any(m in low for m in factual_markers):
        return True
    if re.search(r"\b(?:19\d{2}|20\d{2})\b", raw):
        return True
    # Entités nommées internes (mot commençant par une majuscule après le début de phrase)
    words = raw.split()
    if len(words) >= 2 and any(w[:1].isupper() and w[1:].islower() for w in words[1:]):
        return True
    return len(_significant_tokens(raw)) >= 2 and "?" in raw


def _is_too_small_for_chat(model_name: str) -> bool:
    """Les modèles <= 1.5B (ex. qwen3:0.6b) hallucinent et bouclent sur l'historique."""
    low = str(model_name or "").casefold()
    return any(tag in low for tag in ("0.5b", "0.6b", "1b", "1.1b", "1.5b", "tiny"))


def _is_small_ollama_model(model_name: str) -> bool:
    low = str(model_name or "").casefold()
    return any(tag in low for tag in ("0.5b", "0.6b", "1b", "1.5b", "1.7b", "2b", "3b", "4b", "mini", "tiny"))


class OryxAssistanceEngine:
    """Moteur universel ORYX Assistance (style Claude / Gemini / ChatGPT)."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        brain: Any | None = None,
    ) -> None:
        self.db_path = str(HISTORY_DB_PATH if db_path is None else db_path)
        self._brain = brain
        self._ollama_cache: tuple[float, tuple[str, str] | None] | None = None

    def _detect_cloud_llm(self) -> tuple[str, str, str] | None:
        """Retourne (id, libellé, clé) du premier LLM Cloud configuré."""
        _refresh_llm_env_keys()
        candidates = (
            ("gemini", "Gemini Cloud", "GEMINI_API_KEY"),
            ("groq", "Groq Cloud (Llama 3.3)", "GROQ_API_KEY"),
            ("openai", "OpenAI GPT", "OPENAI_API_KEY"),
            ("anthropic", "Anthropic Claude", "ANTHROPIC_API_KEY"),
        )
        for pid, label, env_key in candidates:
            val = os.environ.get(env_key, "").strip()
            if val:
                return pid, label, val
        return None

    def _detect_local_ollama(self) -> tuple[str, str] | None:
        """Détecte Ollama sur Google Colab GPU (prioritaire) ou en local (0 % CPU si fermé)."""
        _refresh_llm_env_keys()
        allow = os.environ.get("ORYX_ALLOW_OLLAMA_CHAT", "true").strip().lower()
        if allow in {"0", "false", "no", "off"}:
            return None
        now = time.monotonic()
        if self._ollama_cache is not None and self._ollama_cache[0] > now:
            return self._ollama_cache[1]

        detected: tuple[str, str] | None = None
        if _get_colab_ollama_endpoint is not None:
            try:
                ep = _get_colab_ollama_endpoint()
                if ep is not None:
                    detected = (ep[0], ep[1])
            except Exception:
                detected = None

        if detected is None:
            base_url = (os.environ.get("OLLAMA_BASE_URL") or OLLAMA_BASE_URL or "http://127.0.0.1:11434").rstrip("/")
            try:
                resp = requests.get(f"{base_url}/api/tags", timeout=0.7)
                if resp.ok:
                    models = resp.json().get("models") or []
                    names = [str(m.get("name") or "").strip() for m in models if isinstance(m, dict) and m.get("name")]
                    if names:
                        capable = [n for n in names if not _is_too_small_for_chat(n)]
                        preferred = os.environ.get("ORYX_OLLAMA_MODEL", "").strip()
                        chosen = ""
                        if preferred and preferred in names and not _is_too_small_for_chat(preferred):
                            chosen = preferred
                        else:
                            for cand in (OLLAMA_SECOND_MODEL, OLLAMA_MODEL):
                                if cand and cand in capable:
                                    chosen = cand
                                    break
                        if not chosen and capable:
                            chosen = capable[0]
                        if chosen:
                            detected = (base_url, chosen)
            except Exception:
                detected = None

        self._ollama_cache = (now + 15.0, detected)
        return detected

    def get_engine_info(self) -> dict[str, Any]:
        cloud = self._detect_cloud_llm()
        ollama = None if cloud is not None else self._detect_local_ollama()
        is_colab = bool(ollama is not None and not ollama[0].startswith(("http://127.0.0.1", "http://localhost")))
        if cloud is not None:
            provider = cloud[1]
        elif ollama is not None:
            provider = f"Google Colab GPU · Ollama ({ollama[1]})" if is_colab else f"Ollama Local ({ollama[1]})"
        else:
            provider = "ORYX Web Autonome (gratuit)"
        return {
            "name": "ORYX Assistance",
            "llm_provider": provider,
            "cloud_llm_active": cloud is not None,
            "ollama_chat_active": ollama is not None,
            "compute_engine": "ORYX Compute v2 (AST · Algèbre · Analyse · Stats · Finance)",
            "anti_hallucination": "Actif (RAG filtré · T=0.15/0.2 · Abstention stricte)",
            "capabilities": [
                "Markdown",
                "Calcul scientifique",
                "Analyse de code",
                "Recherche Web",
                "Anti-hallucination",
                "Voix FR",
            ],
        }

    def _handle_code_and_text_assistant(self, question: str) -> dict[str, Any] | None:
        """Analyse statique Python (`ast`), modèles de code et analyseur de documents."""
        raw = str(question or "").strip()
        q_low = raw.casefold()

        # 1. Extraction éventuelle d'un bloc ```lang ... ``` ou d'un fichier joint
        file_match = re.match(r"^\[Fichier:\s*([^\]]+)\]\s*\n(.*)$", raw, flags=re.DOTALL | re.IGNORECASE)
        file_name = file_match.group(1).strip() if file_match else ""
        body = file_match.group(2).strip() if file_match else raw

        code_match = re.search(r"```([a-zA-Z0-9_-]*)\n(.*?)```", body, flags=re.DOTALL)
        code_lang = (code_match.group(1) or "").strip().casefold() if code_match else ""
        code_text = code_match.group(2).strip() if code_match else ""

        looks_like_python = (
            code_lang in {"py", "python"}
            or file_name.casefold().endswith(".py")
            or bool(re.search(r"^\s*(?:def |class |import |from .+ import )", body, flags=re.MULTILINE))
        )
        if looks_like_python:
            src_code = code_text or body
            # Si le message mélange une consigne et du code brut sans backticks, on tente d'isoler le code
            if not code_text and not file_name:
                m_py = re.search(r"((?:def |class |import |from ).+)$", body, flags=re.DOTALL | re.MULTILINE)
                if m_py:
                    src_code = m_py.group(1).strip()
            lines = src_code.splitlines()
            try:
                tree = ast.parse(src_code)
            except SyntaxError as err:
                md = (
                    "### Analyse statique Python (`ast`)\n\n"
                    f"- **Statut** : Erreur de syntaxe détectée à la **ligne {err.lineno or '?'}**, colonne {err.offset or '?'}\n"
                    f"- **Détail** : `{err.msg}`\n"
                    + (f"- **Extrait** : `{err.text.strip()}`" if err.text else "")
                )
                return {
                    "title": "Analyseur Python AST",
                    "answer": md,
                    "speech_text": f"Erreur de syntaxe Python à la ligne {err.lineno or 1} : {err.msg}.",
                }

            funcs = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            classes = [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
            imports: list[str] = []
            bare_excepts = 0
            risky_calls: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                elif isinstance(node, ast.ExceptHandler) and node.type is None:
                    bare_excepts += 1
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id in {"eval", "exec"}:
                        risky_calls.append(node.func.id)

            warnings_list: list[str] = []
            if bare_excepts:
                warnings_list.append(f"{bare_excepts} bloc(s) `except:` nu(s) — préférez `except Exception:`")
            if risky_calls:
                warnings_list.append(f"Appel(s) dynamique(s) à éviter : `{', '.join(sorted(set(risky_calls)))}`")
            if not warnings_list:
                warnings_list.append("Aucun défaut structurel critique détecté.")

            label = f"`{file_name}`" if file_name else "extrait Python"
            md = (
                f"### Analyse statique Python ({label})\n\n"
                "| Métrique | Valeur |\n|---|---|\n"
                "| Validité syntaxique | **Valide (0 erreur)** |\n"
                f"| Lignes de code | `{len(lines)}` |\n"
                f"| Imports (`{len(imports)}`) | `{', '.join(imports[:8]) or 'Aucun'}` |\n"
                f"| Classes (`{len(classes)}`) | `{', '.join(classes[:8]) or 'Aucune'}` |\n"
                f"| Fonctions (`{len(funcs)}`) | `{', '.join(funcs[:10]) or 'Aucune'}` |\n\n"
                "**Recommandations qualité :**\n" + "\n".join(f"- {w}" for w in warnings_list)
            )
            return {
                "title": "Analyseur Python AST",
                "answer": md,
                "speech_text": f"Code Python valide sur {len(lines)} lignes, avec {len(funcs)} fonctions et {len(classes)} classes.",
            }

        # 2. Bibliothèque de modèles de code propres
        if any(k in q_low for k in ("poisson", "probabilit")) and any(k in q_low for k in ("code", "python", "fonction", "script", "exemple")):
            md = (
                "### Modèle Python · Loi de Poisson pour scores de match\n\n"
                "```python\n"
                "import math\n\n"
                "def poisson_pmf(lam: float, k: int) -> float:\n"
                "    return math.exp(-lam) * (lam ** k) / math.factorial(k)\n\n"
                "def match_probabilities(lambda_home: float, lambda_away: float, max_goals: int = 7) -> dict:\n"
                "    p_home = p_draw = p_away = 0.0\n"
                "    for g1 in range(max_goals + 1):\n"
                "        pg1 = poisson_pmf(lambda_home, g1)\n"
                "        for g2 in range(max_goals + 1):\n"
                "            p = pg1 * poisson_pmf(lambda_away, g2)\n"
                "            if g1 > g2:\n"
                "                p_home += p\n"
                "            elif g1 == g2:\n"
                "                p_draw += p\n"
                "            else:\n"
                "                p_away += p\n"
                "    return {'home': round(p_home, 4), 'draw': round(p_draw, 4), 'away': round(p_away, 4)}\n"
                "```"
            )
            return {"title": "Modèle Python Poisson", "answer": md, "speech_text": "Voici une implémentation Python complète de la loi de Poisson."}

        if any(k in q_low for k in ("api", "fastapi", "aiohttp", "rest")) and any(k in q_low for k in ("code", "python", "exemple", "modèle", "modele")):
            md = (
                "### Modèle Python · Endpoint REST asynchrone (`aiohttp`)\n\n"
                "```python\n"
                "from aiohttp import web\n\n"
                "async def health_handler(request: web.Request) -> web.Response:\n"
                "    return web.json_response({'status': 'ok', 'service': 'oryx-api'})\n\n"
                "app = web.Application()\n"
                "app.router.add_get('/health', health_handler)\n"
                "```"
            )
            return {"title": "Modèle API Python", "answer": md, "speech_text": "Voici un modèle d'endpoint REST asynchrone en Python avec aiohttp."}

        if "sql" in q_low and any(k in q_low for k in ("code", "requête", "requete", "exemple", "select")):
            md = (
                "### Modèle SQL · Agrégation & Taux de réussite\n\n"
                "```sql\n"
                "SELECT market_key,\n"
                "       COUNT(*) AS total_paris,\n"
                "       ROUND(100.0 * SUM(CASE WHEN status = 'WON' THEN 1 ELSE 0 END) / COUNT(*), 2) AS winrate_pct\n"
                "FROM sent_predictions\n"
                "WHERE status IN ('WON', 'LOST')\n"
                "GROUP BY market_key\n"
                "HAVING COUNT(*) >= 10\n"
                "ORDER BY winrate_pct DESC;\n"
                "```"
            )
            return {"title": "Modèle SQL", "answer": md, "speech_text": "Voici une requête SQL d'agrégation pour calculer le taux de réussite par marché."}

        if any(k in q_low for k in ("javascript", "fetch", "js ")) and any(k in q_low for k in ("code", "exemple", "api")):
            md = (
                "### Modèle JavaScript · Appel API sécurisé (`fetch`)\n\n"
                "```javascript\n"
                "async function callComputeApi(expression) {\n"
                "  const res = await fetch('/api/v1/oryx-assistance/compute', {\n"
                "    method: 'POST',\n"
                "    headers: { 'Content-Type': 'application/json' },\n"
                "    body: JSON.stringify({ expression }),\n"
                "  });\n"
                "  if (!res.ok) throw new Error(`HTTP ${res.status}`);\n"
                "  return await res.json();\n"
                "}\n"
                "```"
            )
            return {"title": "Modèle JavaScript", "answer": md, "speech_text": "Voici un exemple JavaScript asynchrone avec fetch pour interroger l'API."}

        # 3. Analyseur de texte / document collé ou joint
        text_target = code_text or body
        is_text_request = bool(file_name) or any(
            k in q_low for k in ("résume ce texte", "resume ce texte", "analyse ce texte", "compte les mots", "résumer", "resumer")
        )
        if is_text_request and len(text_target) >= 25:
            words = re.findall(r"[a-zA-ZÀ-ÿ0-9'-]+", text_target)
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text_target) if len(s.strip()) > 12]
            stop_fr = {"dans", "pour", "avec", "sans", "plus", "vous", "nous", "elles", "cette", "sont", "mais", "donc", "être", "avoir", "faire", "comme", "tout", "entre"}
            freq = Counter(
                w.casefold() for w in words if len(w) >= 4 and w.casefold() not in stop_fr
            )
            top_kw = ", ".join(f"`{k}` ({v})" for k, v in freq.most_common(6)) or "—"
            read_sec = max(5, round(len(words) / 3.3))
            extracts = "\n".join(f"> {s[:220]}" for s in sentences[:3])
            title_doc = f"Analyse du document `{file_name}`" if file_name else "Analyse & Résumé de texte"
            md = (
                f"### {title_doc}\n\n"
                "| Mesure | Valeur |\n|---|---|\n"
                f"| Mots | **{len(words)}** |\n"
                f"| Caractères | `{len(text_target)}` |\n"
                f"| Phrases / Lignes | `{len(sentences)}` |\n"
                f"| Temps de lecture estimé | `~{read_sec} s` |\n"
                f"| Mots-clés principaux | {top_kw} |\n\n"
                + (f"**Points clés extraits :**\n{extracts}" if extracts else "")
            )
            return {
                "title": "Analyseur de texte",
                "answer": md,
                "speech_text": f"Texte analysé : {len(words)} mots sur {len(sentences)} phrases.",
            }

        if raw and any(k in q_low for k in ("aide code", "guide code", "calcul & code", "mode code")):
            md = (
                "### Assistant Code & Documents ORYX\n\n"
                "- Collez du code Python (ou importez un fichier `.py` via le bouton trombone) pour lancer une **analyse syntaxique AST**.\n"
                "- Demandez un modèle précis : *« exemple code python poisson »*, *« exemple code sql »*, *« exemple code api python »*, *« exemple code js fetch »*.\n"
                "- Importez un fichier `.txt` / `.md` / `.csv` pour obtenir statistiques et résumé automatique."
            )
            return {"title": "Guide Code ORYX", "answer": md, "speech_text": "Collez un extrait Python ou joignez un fichier pour l'analyser."}

        return None

    def _classify_intent(self, question: str, mode: str) -> str:
        clean_mode = (mode or "general").strip().casefold()
        q_raw = str(question or "")
        looks_like_code = (
            "```" in q_raw
            or q_raw.lstrip().startswith("[Fichier:")
            or any(
                k in q_raw.casefold()
                for k in (
                    "analyse ce code",
                    "vérifie ce code",
                    "verifie ce code",
                    "exemple code",
                    "résume ce texte",
                    "resume ce texte",
                    "analyse ce texte",
                    "compte les mots",
                )
            )
            or bool(re.search(r"^\s*(?:def |class |import |from .+ import )", q_raw, flags=re.MULTILINE))
        )
        if clean_mode in {"bot", "brain"}:
            return "bot_brain"
        if clean_mode == "cyber":
            return "cyber"
        if clean_mode == "sport":
            return "sport"
        if clean_mode == "code":
            return "code"
        if clean_mode == "compute":
            return "code" if looks_like_code else "compute"

        norm = " ".join(
            re.sub(r"[?!.,;:'\"()]+", " ", q_raw.casefold()).split()
        )
        if norm in _GREETING_EXACT or any(
            k in norm for k in ("tu es nul", "t es nul", "tu racontes n importe quoi")
        ) or (
            len(norm.split()) <= 5
            and any(norm.startswith(g) for g in ("bonjour", "salut", "bonsoir", "coucou", "hello", "hey"))
            and not any(kw in norm for kw in _SPORT_KEYWORDS)
            and not any(kw in norm for kw in _BOT_BRAIN_KEYWORDS)
        ):
            return "greeting"
        if any(kw in norm for kw in _IDENTITY_KEYWORDS):
            return "identity"
        if any(kw in norm for kw in _DATETIME_KEYWORDS):
            return "datetime"
        if looks_like_code:
            return "code"

        if evaluate_compute_query(q_raw, force=False) is not None:
            return "compute"
        if _try_solve_math(question) is not None:
            return "math"
        if _try_convert_units(question) is not None:
            return "conversion"

        padded = f" {norm} "
        if any(kw in norm for kw in _PC_STATUS_KEYWORDS):
            return "pc_status"
        if any(kw in norm for kw in _CYBER_KEYWORDS):
            return "cyber"
        if any(kw in padded for kw in _BOT_BRAIN_KEYWORDS):
            return "bot_brain"
        if any(kw in padded for kw in _SPORT_KEYWORDS):
            return "sport"
        return "general_web"

    def _run_web_providers(
        self,
        providers: Sequence[tuple[str, Any]],
        *,
        timeout: float,
    ) -> list[dict[str, str]]:
        bucketed: list[list[dict[str, str]]] = [[] for _ in providers]
        pool = ThreadPoolExecutor(max_workers=max(1, len(providers)))
        try:
            future_map = {
                pool.submit(fn): (idx, name)
                for idx, (name, fn) in enumerate(providers)
            }
            done, _ = wait(future_map, timeout=timeout)
            for future in done:
                idx, name = future_map[future]
                try:
                    bucketed[idx] = future.result() or []
                except Exception as exc:
                    logger.debug("Source Web généraliste %s indisponible : %s", name, exc)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        merged: list[dict[str, str]] = []
        for items in bucketed:
            merged.extend(items)
        return merged

    def _get_spelling_suggestions(self, query: str) -> list[str]:
        """Récupère des suggestions orthographiques sans ralentir les réponses trouvées."""
        try:
            return suggest_wikipedia_spelling(query, lang="fr", max_suggestions=3)
        except Exception:
            return []

    def _search_general_web(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        """Recherche Web généraliste en 2 passes (Wikipédia FR + DuckDuckGo Lite + Actualités)."""
        primary_query = extract_search_query(query) or query.strip()
        compact_query = extract_compact_keywords(query)

        # Ordre de priorité : Wikipédia FR (requête complète + mots-clés compacts en parallèle)
        # pour trouver l'article exact même sur les questions longues ("date d'indépendance de la République du Gabon")
        pass1_list: list[tuple[str, Any]] = [
            ("Wikipédia FR", lambda: _search_wikipedia_fr(primary_query, 3)),
            ("DuckDuckGo Instant", lambda: _search_duckduckgo_instant(primary_query)),
            ("DuckDuckGo Lite", lambda: _search_duckduckgo_lite(primary_query, 4)),
            ("Actualités Web", lambda: _search_google_news_rss(primary_query, 3)),
            ("DuckDuckGo HTML", lambda: _search_duckduckgo_html(primary_query, 3)),
        ]
        if compact_query and compact_query.casefold() != primary_query.casefold():
            pass1_list.append(("Wikipédia FR (mots-clés)", lambda: _search_wikipedia_fr(compact_query, 3)))
        collected = self._run_web_providers(tuple(pass1_list), timeout=6.5)

        # Passe 2 avec Wikipédia EN + derniers mots-clés si la passe 1 n'a rien remonté
        if not collected and compact_query:
            pass2_providers = (
                ("Wikipédia FR (mots-clés)", lambda: _search_wikipedia_fr(compact_query, 3)),
                ("DuckDuckGo Lite (mots-clés)", lambda: _search_duckduckgo_lite(compact_query, 4)),
                ("Actualités Web (mots-clés)", lambda: _search_google_news_rss(compact_query, 3)),
                ("Wikipédia EN", lambda: _search_wikipedia_en(compact_query, 2)),
            )
            collected = self._run_web_providers(pass2_providers, timeout=5.0)

        deduped: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        seen_titles: set[str] = set()
        for item in collected:
            url = str(item.get("url") or "").strip()
            tkey = str(item.get("title") or "").strip().casefold()
            if not tkey or url in seen_urls or tkey in seen_titles:
                continue
            seen_urls.add(url)
            seen_titles.add(tkey)
            deduped.append(item)
        filtered = _filter_relevant_sources(query, deduped, max_results=max_results)
        if not filtered and compact_query:
            # Tentative de secours sur les entités finales (ex. "Gabon" dans "date d'indépendance de la République du Gabon")
            tail_words = [w for w in compact_query.split() if len(w) >= 4]
            if tail_words:
                sub_q = " ".join(tail_words[:2])
                extra = self._run_web_providers(
                    (
                        ("Wikipédia FR (entité)", lambda: _search_wikipedia_fr(sub_q, 2)),
                        ("DuckDuckGo Lite (entité)", lambda: _search_duckduckgo_lite(sub_q, 3)),
                    ),
                    timeout=4.0,
                )
                for item in extra:
                    url = str(item.get("url") or "").strip()
                    tkey = str(item.get("title") or "").strip().casefold()
                    if tkey and url not in seen_urls and tkey not in seen_titles:
                        seen_urls.add(url)
                        seen_titles.add(tkey)
                        deduped.append(item)
                filtered = _filter_relevant_sources(query, deduped, max_results=max_results)
        return filtered

    def _call_cloud_llm(
        self,
        question: str,
        history: Sequence[Mapping[str, Any]],
        web_sources: list[dict[str, str]],
        internal_block: str = "",
    ) -> tuple[str, str] | None:
        cloud = self._detect_cloud_llm()
        if cloud is None:
            return None
        pid, label, api_key = cloud

        today_str = datetime.now().strftime("%d/%m/%Y")
        system_prompt = (
            f"Tu es ORYX Assistance, un assistant IA universel, rigoureux et honnête en français. Date du jour : {today_str}.\n"
            "RÈGLE ABSOLUE ANTI-HALLUCINATION :\n"
            "- N'invente JAMAIS de faits, de dates, de noms, de chiffres, de lois ou de citations.\n"
            "- Si des sources Web sont fournies ci-dessous, appuie-toi PRIORITAIREMENT dessus et cite-les.\n"
            "- Si tu n'es pas certain ou si l'information manque, réponds honnêtement : "
            "« Je ne dispose pas d'une information fiable et vérifiée pour répondre avec certitude à cette question. »\n"
            "- Formate tes réponses en Markdown soigné (titres, tableaux, listes, blocs ```lang```).\n"
            "- Ne parle JAMAIS de matchs ni de paris sportifs sauf si l'utilisateur le demande explicitement."
        )
        context_parts: list[str] = []
        if web_sources:
            snippets = "\n".join(
                f"- [{s.get('source', 'Web')}] {s.get('title', '')} : {s.get('snippet', '')}"
                for s in web_sources[:5]
            )
            context_parts.append("Informations Web récentes vérifiées :\n" + snippets)
        elif _is_factual_question(question):
            context_parts.append(
                "[Avertissement : aucune source Web vérifiée n'a été trouvée pour cette requête. "
                "Ne devine surtout pas et abstiens-toi si tu n'es pas certain à 100 %.]"
            )
        if internal_block:
            context_parts.append("Données internes demandées :\n" + internal_block)

        user_prompt = question
        if context_parts:
            user_prompt = "\n\n".join(context_parts) + f"\n\nQuestion de l'utilisateur : {question}"

        try:
            if pid == "gemini":
                if _ask_gemini_with_google_tools is not None:
                    gem = _ask_gemini_with_google_tools(
                        user_prompt,
                        api_key=api_key,
                        system_prompt=system_prompt,
                        history=history,
                        enable_google_search=True,
                        enable_url_context=True,
                        timeout=22.0,
                    )
                    if gem and gem.get("text"):
                        for gs in gem.get("sources") or []:
                            if isinstance(gs, dict) and gs.get("url"):
                                if not any(s.get("url") == gs["url"] for s in web_sources):
                                    web_sources.append(gs)
                        return str(gem["text"]), str(gem.get("provider") or label)
                primary_model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
                gemini_models = list(dict.fromkeys([primary_model, "gemini-2.0-flash"]))
                contents = []
                for msg in list(history)[-6:]:
                    role = "model" if msg.get("role") == "assistant" else "user"
                    txt = str(msg.get("content") or "").strip()
                    if txt:
                        contents.append({"role": role, "parts": [{"text": txt[:1200]}]})
                contents.append({"role": "user", "parts": [{"text": user_prompt}]})
                last_exc: Exception | None = None
                for model in gemini_models:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                    try:
                        resp = requests.post(
                            url,
                            json={
                                "systemInstruction": {"parts": [{"text": system_prompt}]},
                                "contents": contents,
                                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 900},
                            },
                            timeout=18,
                        )
                        resp.raise_for_status()
                        cands = resp.json().get("candidates") or []
                        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                        text = "".join(str(p.get("text") or "") for p in parts).strip()
                        if text:
                            return text, label
                    except Exception as model_exc:
                        last_exc = model_exc
                        continue
                if last_exc is not None:
                    raise last_exc

            elif pid in {"groq", "openai"}:
                base_url = (
                    "https://api.groq.com/openai/v1/chat/completions"
                    if pid == "groq"
                    else os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1/chat/completions").strip()
                )
                model = (
                    os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
                    if pid == "groq"
                    else os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
                )
                messages = [{"role": "system", "content": system_prompt}]
                for msg in list(history)[-6:]:
                    r = "assistant" if msg.get("role") == "assistant" else "user"
                    txt = str(msg.get("content") or "").strip()
                    if txt:
                        messages.append({"role": r, "content": txt[:1200]})
                messages.append({"role": "user", "content": user_prompt})
                resp = requests.post(
                    base_url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 900},
                    timeout=18,
                )
                resp.raise_for_status()
                choices = resp.json().get("choices") or []
                text = str(((choices[0].get("message") or {}).get("content") or "") if choices else "").strip()
                if text:
                    return text, label

            elif pid == "anthropic":
                model = os.environ.get("ANTHROPIC_MODEL", "claude-3-5-haiku-latest").strip() or "claude-3-5-haiku-latest"
                messages = []
                for msg in list(history)[-6:]:
                    r = "assistant" if msg.get("role") == "assistant" else "user"
                    txt = str(msg.get("content") or "").strip()
                    if txt:
                        messages.append({"role": r, "content": txt[:1200]})
                messages.append({"role": "user", "content": user_prompt})
                resp = requests.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json={"model": model, "system": system_prompt, "messages": messages, "temperature": 0.2, "max_tokens": 900},
                    timeout=18,
                )
                resp.raise_for_status()
                content = resp.json().get("content") or []
                text = "".join(str(b.get("text") or "") for b in content if isinstance(b, dict)).strip()
                if text:
                    return text, label
        except Exception as exc:
            logger.warning("Repli autonome après échec LLM Cloud (%s) : %s", label, exc)
        return None

    def _call_local_ollama(
        self,
        question: str,
        history: Sequence[Mapping[str, Any]],
        web_sources: list[dict[str, str]],
        internal_block: str = "",
    ) -> tuple[str, str] | None:
        """Sollicite Ollama local à la demande uniquement si déjà démarré (0 % CPU au repos)."""
        ollama = self._detect_local_ollama()
        if ollama is None:
            return None
        base_url, model_name = ollama
        today_str = datetime.now().strftime("%d/%m/%Y")
        if web_sources:
            system_prompt = (
                "Tu es ORYX AI, un assistant personnel francophone clair, direct et précis.\n"
                "Des sources Web vérifiées sont fournies ci-dessous.\n"
                "- Réponds DIRECTEMENT et clairement à la question de l'utilisateur en t'appuyant UNIQUEMENT sur ces sources.\n"
                "- Donne la réponse exacte (date, chiffre, nom ou explication) dès la première phrase.\n"
                "- N'invente jamais une date qui n'est pas dans les sources.\n"
                "- Ne parle jamais de paris sportifs sauf si demandé."
            )
        else:
            system_prompt = (
                f"Tu es ORYX AI, un assistant IA universel, rigoureux et honnête en français. Date du jour : {today_str}.\n"
                "RÈGLE ANTI-HALLUCINATION :\n"
                "- N'invente JAMAIS de faits, de dates, de noms, de chiffres ou de citations.\n"
                "- Si tu n'es pas certain, réponds : « Je ne dispose pas d'une information fiable et vérifiée pour répondre avec certitude à cette question. »\n"
                "- Réponds en Markdown structuré et ne parle JAMAIS de matchs ni de paris sportifs sauf si demandé."
            )
        context_parts: list[str] = []
        if web_sources:
            snippets = "\n".join(
                f"- [{s.get('source', 'Web')}] {s.get('title', '')} : {s.get('snippet', '')}"
                for s in web_sources[:4]
            )
            context_parts.append("Informations Web récentes vérifiées :\n" + snippets)
        elif _is_factual_question(question):
            context_parts.append(
                "[Avertissement : aucune source Web vérifiée n'a été trouvée pour cette requête. "
                "Ne devine surtout pas et abstiens-toi si tu n'es pas certain à 100 %.]"
            )
        if internal_block:
            context_parts.append("Données internes demandées :\n" + internal_block)

        user_prompt = question
        if context_parts:
            user_prompt = "\n\n".join(context_parts) + f"\n\nQuestion de l'utilisateur : {question}"

        messages = [{"role": "system", "content": system_prompt}]
        # Les modèles <= 4B répètent l'historique en boucle : on ne le passe qu'aux modèles >= 7B
        if not _is_small_ollama_model(model_name):
            for msg in list(history)[-4:]:
                role = "assistant" if msg.get("role") == "assistant" else "user"
                txt = str(msg.get("content") or "").strip()
                if txt:
                    messages.append({"role": role, "content": txt[:800]})
        messages.append({"role": "user", "content": user_prompt})

        try:
            resp = requests.post(
                f"{base_url}/api/chat",
                json={
                    "model": model_name,
                    "messages": messages,
                    "stream": False,
                    "think": False,
                    "keep_alive": "2m",
                    "options": {
                        "temperature": 0.15,
                        "top_p": 0.85,
                        "repeat_penalty": 1.12,
                        "num_predict": 450,
                        "num_ctx": 2048,
                    },
                },
                timeout=35,
            )
            resp.raise_for_status()
            raw_text = str(((resp.json().get("message") or {}).get("content") or "")).strip()
            clean_text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
            if clean_text:
                return clean_text, f"Ollama Local ({model_name})"
        except Exception as exc:
            logger.debug("Repli autonome après échec Ollama local (%s) : %s", model_name, exc)
            self._ollama_cache = None
        return None

    def answer(
        self,
        question: str,
        *,
        use_web: bool = True,
        mode: str = "general",
        history: Sequence[Mapping[str, Any]] = (),
        allow_local_cyber: bool = False,
    ) -> dict[str, Any]:
        """Répond de façon universelle, sans mélanger le bot quand ce n'est pas demandé."""
        t0 = time.monotonic()
        clean_q = str(question or "").replace("\r\n", "\n").strip()[:6000]
        if not clean_q:
            raise ValueError("La question ne peut pas être vide.")

        intent = self._classify_intent(clean_q, mode)
        engine_info = self.get_engine_info()
        web_sources: list[dict[str, str]] = []
        internal_block = ""
        internal_matches: list[dict[str, Any]] = []
        provider_used = engine_info["llm_provider"]

        # 1. Réponses instantanées conversationnelles / utilitaires (hors sport/bot)
        if intent == "greeting":
            q_low = clean_q.casefold()
            if any(k in q_low for k in ("tu es nul", "t'es nul", "es bête", "es bete", "n'importe quoi")):
                text = (
                    "Désolé si ma réponse précédente n'était pas bonne ! "
                    "Redites-moi votre question ou votre calcul, je vais vérifier directement sur mes sources fiables."
                )
            elif "merci" in q_low:
                text = "Avec plaisir ! N'hésitez pas si vous avez une autre question sur n'importe quel sujet."
            elif "au revoir" in q_low or "bonne nuit" in q_low:
                text = "À bientôt ! Je reste disponible dès que vous avez besoin."
            elif "ça va" in q_low or "ca va" in q_low or "vas bien" in q_low or "vas tu" in q_low:
                text = (
                    "Très bien, merci ! Je suis ORYX Assistance, votre assistant IA universel. "
                    "Posez-moi n'importe quelle question (culture, maths, actualités Web, aide à la rédaction ou sport si vous le souhaitez)."
                )
            else:
                text = (
                    "Bonjour ! Je suis ORYX Assistance. Comment puis-je vous aider aujourd'hui ? "
                    "Vous pouvez me poser n'importe quelle question générale, faire un calcul, chercher une info sur le Web ou me demander une analyse sportive."
                )
            return {
                "question": clean_q,
                "intent": intent,
                "verification_level": "ai_generated",
                "answer": text,
                "speech_text": text,
                "sources": [],
                "internal_matches": [],
                "used_web": False,
                "engine_provider": "ORYX Assistance",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

        if intent == "identity":
            text = (
                "Je suis ORYX Assistance, votre assistant IA universel séparé du bot de pronostics.\n\n"
                "Je peux :\n"
                "• Répondre à vos questions générales grâce au Web en temps réel (Wikipédia, DuckDuckGo, Actualités FR)\n"
                "• Effectuer des calculs mathématiques et pourcentages\n"
                "• Échanger à l'écrit comme à la voix en français (micro + synthèse vocale)\n"
                "• Basculer en mode Sport ou Cerveau Bot uniquement quand vous me le demandez."
            )
            return {
                "question": clean_q,
                "intent": intent,
                "verification_level": "ai_generated",
                "answer": text,
                "speech_text": "Je suis ORYX Assistance, votre assistant IA universel connecté au Web et pilotable à la voix.",
                "sources": [],
                "internal_matches": [],
                "used_web": False,
                "engine_provider": "ORYX Assistance",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

        if intent == "datetime":
            now_local = datetime.now()
            day_name = _FR_DAYS[now_local.weekday()]
            month_name = _FR_MONTHS[now_local.month]
            text = (
                f"Nous sommes le {day_name} {now_local.day} {month_name} {now_local.year}, "
                f"et il est {now_local.strftime('%H:%M')}."
            )
            return {
                "question": clean_q,
                "intent": intent,
                "verification_level": "exact",
                "answer": text,
                "speech_text": text,
                "sources": [],
                "internal_matches": [],
                "used_web": False,
                "engine_provider": "ORYX Assistance",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

        if intent == "pc_status":
            if not allow_local_cyber:
                msg = (
                    "### Accès PC local protégé (Zero Trust)\n\n"
                    "La lecture de l'état de votre PC (CPU, RAM, batterie, disque) est autorisée uniquement depuis "
                    "**`localhost` avec une session authentifiée** (ou via l'agent vocal Windows local)."
                )
                return {
                    "question": clean_q,
                    "intent": "pc_status",
                    "verification_level": "abstained",
                    "answer": msg,
                    "speech_text": "Connectez-vous dans Paramètres sur votre PC local pour lire l'état matériel.",
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": "ORYX PC Monitor (Verrouillé)",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }
            if _get_pc_live_status is not None:
                st = _get_pc_live_status()
                return {
                    "question": clean_q,
                    "intent": "pc_status",
                    "verification_level": "exact",
                    "answer": st["markdown_report"],
                    "speech_text": st["speech_text"],
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": "ORYX PC Monitor (Direct)",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        if intent == "cyber":
            if not allow_local_cyber:
                msg = (
                    "### Accès Cyber Défense protégé (Zero Trust)\n\n"
                    "Pour protéger votre PC contre tout accès non autorisé sur le réseau, l'audit système local "
                    "n'est exécuté que depuis **`localhost` avec une session authentifiée**.\n\n"
                    "1. Ouvrez **Paramètres** (en bas à gauche d'ORYX Assistance) et connectez-vous avec vos identifiants.\n"
                    "2. Cliquez ensuite sur **Audit Cyber PC** ou relancez votre demande."
                )
                return {
                    "question": clean_q,
                    "intent": "cyber",
                    "verification_level": "abstained",
                    "answer": msg,
                    "speech_text": "L'accès cybersécurité est protégé. Connectez-vous dans Paramètres depuis votre PC local pour lancer l'audit.",
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": "ORYX Cyber Guardian (Verrouillé)",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

            # Détection éventuelle d'un chemin de fichier Windows à vérifier en SHA-256
            file_m = re.search(r"([A-Za-z]:\\[^\r\n\"'<>|]+)", clean_q)
            if file_m and _scan_local_file_security is not None:
                fres = _scan_local_file_security(file_m.group(1).strip())
                if fres.get("ok"):
                    warn_txt = (
                        "\n- **ALERTE** : double extension trompeuse détectée !"
                        if fres.get("double_extension_warning")
                        else ""
                    )
                    md = (
                        f"### Analyse de sécurité du fichier `{fres['file_name']}`\n\n"
                        f"- **SHA-256** : `{fres['sha256']}`\n"
                        f"- **Taille** : `{fres['size_bytes']:,} octets`\n"
                        f"- **Signature numérique Windows** : **{fres['signature_status']}**"
                        f"{warn_txt}\n"
                        f"- **Vérification VirusTotal** : [{fres['virustotal_url']}]({fres['virustotal_url']})"
                    )
                    return {
                        "question": clean_q,
                        "intent": "cyber",
                        "verification_level": "exact",
                        "answer": md,
                        "speech_text": f"Fichier {fres['file_name']} vérifié. Signature Windows : {fres['signature_status']}.",
                        "sources": [],
                        "internal_matches": [],
                        "used_web": False,
                        "engine_provider": "ORYX Cyber Guardian (SHA-256)",
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    }

            if any(k in clean_q.casefold() for k in ("lance windows defender", "lancer windows defender", "lance defender", "scan defender", "analyse rapide defender")) and _trigger_defender_quick_scan is not None:
                res = _trigger_defender_quick_scan()
                md = (
                    "### Windows Defender · Analyse rapide\n\n"
                    f"- **Statut** : {'Lancée en arrière-plan' if res.get('started') else 'Échec'}\n"
                    f"- **Détail** : {res.get('message', '')}"
                )
                return {
                    "question": clean_q,
                    "intent": "cyber",
                    "verification_level": "exact",
                    "answer": md,
                    "speech_text": str(res.get("message") or "Analyse Windows Defender lancée."),
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": "ORYX Cyber Guardian (Defender)",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

            if _run_pc_security_audit is not None:
                audit = _run_pc_security_audit()
                return {
                    "question": clean_q,
                    "intent": "cyber",
                    "verification_level": "exact",
                    "answer": audit["markdown_report"],
                    "speech_text": audit["speech_text"],
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": f"ORYX Cyber Guardian ({audit['score']}/100)",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        if intent == "compute":
            comp_res = evaluate_compute_query(clean_q, force=(mode == "compute"))
            if comp_res is not None:
                return {
                    "question": clean_q,
                    "intent": "compute",
                    "verification_level": "exact",
                    "answer": comp_res["answer_markdown"],
                    "speech_text": comp_res["speech_text"],
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": f"ORYX Compute · {comp_res['title']}",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        if intent == "code":
            # En mode `code` explicite : analyseur local AST/modèles directement ;
            # sinon, en mode général avec LLM actif, on laisse le LLM traiter s'il s'agit d'une question ouverte sans erreur de syntaxe.
            code_res = self._handle_code_and_text_assistant(clean_q)
            if code_res is not None and (
                mode == "code"
                or (self._detect_cloud_llm() is None and self._detect_local_ollama() is None)
                or code_res["title"] == "Analyseur Python AST"
            ):
                return {
                    "question": clean_q,
                    "intent": "code",
                    "verification_level": "exact",
                    "answer": code_res["answer"],
                    "speech_text": code_res["speech_text"],
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": code_res["title"],
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        if intent == "math":
            solved = _try_solve_math(clean_q)
            if solved is not None:
                expr, val = solved
                formatted = f"{int(val):,}".replace(",", " ") if val.is_integer() else f"{val:.6g}"
                text = f"Résultat de {expr} = {formatted}"
                return {
                    "question": clean_q,
                    "intent": intent,
                    "verification_level": "exact",
                    "answer": text,
                    "speech_text": text,
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": "Calculatrice ORYX",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        if intent == "conversion":
            conv_text = _try_convert_units(clean_q)
            if conv_text is not None:
                return {
                    "question": clean_q,
                    "intent": intent,
                    "verification_level": "exact",
                    "answer": conv_text,
                    "speech_text": conv_text,
                    "sources": [],
                    "internal_matches": [],
                    "used_web": False,
                    "engine_provider": "Convertisseur ORYX",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        # 2. Routage dédié Sport ou Cerveau Bot (UNIQUEMENT si demandé explicitement)
        if intent in {"sport", "bot_brain"}:
            sport_assistant = TerminatAssistant(db_path=self.db_path, brain=self._brain)
            bot_query = clean_q
            if intent == "bot_brain" and "apprentissage" not in clean_q.casefold():
                bot_query = f"apprentissage cerveau {clean_q}"
            bot_res = sport_assistant.answer(
                bot_query,
                use_web=(bool(use_web) and intent != "bot_brain"),
            )
            web_sources = list(bot_res.get("sources") or [])
            internal_matches = list(bot_res.get("internal_matches") or [])
            internal_block = str(bot_res.get("answer") or "")
            llm_reply = self._call_cloud_llm(clean_q, history, web_sources, internal_block)
            if llm_reply is not None:
                answer_text, provider_used = llm_reply
                speech_text = answer_text[:340]
            else:
                answer_text = internal_block
                speech_text = str(bot_res.get("speech_text") or answer_text)[:340]
                provider_used = "ORYX Sport & Bot"

            return {
                "question": clean_q,
                "intent": intent,
                "verification_level": "web_grounded" if web_sources else "exact",
                "answer": answer_text,
                "speech_text": speech_text,
                "sources": web_sources,
                "internal_matches": internal_matches,
                "used_web": bool(use_web) and intent != "bot_brain",
                "engine_provider": provider_used,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

        # 3. Mode Universel Général (ZÉRO match ni statistique du bot)
        cloud_active = self._detect_cloud_llm() is not None
        ollama_info = None if cloud_active else self._detect_local_ollama()
        ollama_active = ollama_info is not None
        factual = _is_factual_question(clean_q)

        if cloud_active or ollama_active:
            if use_web:
                web_sources = self._search_general_web(clean_q, max_results=5)

            # Garde-fou anti-hallucination : un petit modèle Ollama local sans aucune source Web fiable
            # sur une question factuelle doit s'abstenir plutôt qu'inventer.
            if (
                not cloud_active
                and ollama_info is not None
                and _is_small_ollama_model(ollama_info[1])
                and factual
                and not web_sources
            ):
                compact_hint = extract_compact_keywords(clean_q) or clean_q
                suggestions = self._get_spelling_suggestions(clean_q) if use_web else []
                sugg_line = (
                    f"\n- **Vouliez-vous dire :** {', '.join(f'`{s}`' for s in suggestions)} ?"
                    if suggestions
                    else ""
                )
                answer_text = (
                    "### Information non vérifiée\n\n"
                    f"Je ne dispose pas d'une source Web fiable pour répondre avec certitude à « {clean_q} ».\n\n"
                    "Par principe **anti-hallucination**, je préfère m'abstenir plutôt que d'inventer une réponse incertaine."
                    f"{sugg_line}\n"
                    f"- Reformulez avec 2 ou 3 mots-clés précis (ex. : « {compact_hint} ») avec **Web temps réel** activé.\n"
                    "- Ou connectez un modèle Cloud (`GEMINI_API_KEY` / `GROQ_API_KEY` dans `.env`)."
                )
                speech_text = (
                    f"Je n'ai pas trouvé de source fiable. Vouliez-vous dire {suggestions[0]} ?"
                    if suggestions
                    else "Je ne dispose pas d'une source fiable pour répondre avec certitude, je préfère ne pas inventer."
                )
                return {
                    "question": clean_q,
                    "intent": intent,
                    "verification_level": "abstained",
                    "answer": answer_text,
                    "speech_text": speech_text,
                    "sources": [],
                    "suggestions": suggestions,
                    "internal_matches": [],
                    "used_web": bool(use_web),
                    "engine_provider": "ORYX Garde-fou Anti-Hallucination",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

            llm_reply = (
                self._call_cloud_llm(clean_q, history, web_sources)
                if cloud_active
                else self._call_local_ollama(clean_q, history, web_sources)
            )
            if llm_reply is not None:
                answer_text, provider_used = llm_reply
                abstained_by_llm = "je ne dispose pas d'une information fiable" in answer_text.casefold()
                # Si un petit modèle local s'abstient par excès de prudence alors qu'on a déjà des sources Web vérifiées,
                # on privilégie directement la synthèse factuelle des sources Web plutôt qu'un faux refus !
                if abstained_by_llm and web_sources:
                    top = web_sources[0]
                    others = "\n".join(
                        f"- **[{s['source']}]** {s['title']} — {s['snippet'][:240]}"
                        for s in web_sources[1:4]
                    )
                    head = f"### {top['title']} ({top['source']})\n\n{top['snippet']}"
                    answer_text = f"{head}\n\n**Sources Web complémentaires :**\n{others}" if others else head
                    speech_text = f"D'après {top['source']} : {top['snippet'][:320]}"
                    provider_used = "ORYX Web Vérifié"
                    verif = "web_grounded"
                else:
                    speech_text = answer_text[:360]
                    if abstained_by_llm:
                        verif = "abstained"
                    elif web_sources:
                        verif = "web_grounded"
                    else:
                        verif = "ai_generated"
                return {
                    "question": clean_q,
                    "intent": intent,
                    "verification_level": verif,
                    "answer": answer_text,
                    "speech_text": speech_text,
                    "sources": web_sources,
                    "internal_matches": [],
                    "used_web": bool(use_web),
                    "engine_provider": provider_used,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }

        local_conv = _try_local_conversation(clean_q)
        if local_conv is not None:
            answer_text, speech_text = local_conv
            return {
                "question": clean_q,
                "intent": "conversation",
                "verification_level": "ai_generated",
                "answer": answer_text,
                "speech_text": speech_text,
                "sources": [],
                "internal_matches": [],
                "used_web": False,
                "engine_provider": "ORYX Assistance",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

        if use_web and not web_sources:
            web_sources = self._search_general_web(clean_q, max_results=5)

        suggestions: list[str] = []
        if web_sources:
            top = web_sources[0]
            others = "\n".join(
                f"• [{s['source']}] {s['title']} — {s['snippet'][:240]}"
                for s in web_sources[1:4]
            )
            head = f"### {top['title']} ({top['source']})\n\n{top['snippet']}"
            answer_text = f"{head}\n\n**Sources Web complémentaires :**\n{others}" if others else head
            speech_text = f"D'après {top['source']} : {top['title']}. {top['snippet'][:240]}"
            provider_used = "ORYX Web Autonome"
            verif_level = "web_grounded"
        else:
            compact_hint = extract_compact_keywords(clean_q) or clean_q
            suggestions = self._get_spelling_suggestions(clean_q) if use_web else []
            sugg_line = (
                f"- **Vouliez-vous dire :** {', '.join(f'`{s}`' for s in suggestions)} ?\n"
                if suggestions
                else ""
            )
            answer_text = (
                "### Information non trouvée\n\n"
                f"Je n'ai trouvé aucune source Web fiable correspondant à « {clean_q} ». "
                "Pour éviter toute erreur factuelle, je préfère ne pas inventer de réponse.\n\n"
                f"{sugg_line}"
                f"- Essayez avec 2 ou 3 mots-clés directs (par exemple : « {compact_hint} »).\n"
                "- Pour des questions libres ou rédactionnelles, ajoutez `GEMINI_API_KEY` ou `GROQ_API_KEY` dans `.env`."
            )
            speech_text = (
                f"Je n'ai trouvé aucune source fiable. Vouliez-vous dire {suggestions[0]} ?"
                if suggestions
                else "Je n'ai trouvé aucune source fiable pour cette question et je préfère ne pas inventer de réponse."
            )
            provider_used = "ORYX Garde-fou Anti-Hallucination"
            verif_level = "abstained"

        return {
            "question": clean_q,
            "intent": intent,
            "verification_level": verif_level,
            "answer": answer_text,
            "speech_text": speech_text,
            "sources": web_sources,
            "suggestions": suggestions,
            "internal_matches": [],
            "used_web": bool(use_web),
            "engine_provider": provider_used,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
