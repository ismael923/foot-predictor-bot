"""Moteur Google Gemini natif (`google-genai` Interactions API + Google Search + URL Context).

Supporte deux chemins d'exécution avec bascule automatique :
1. SDK officiel `google-genai` (`client.interactions.create` avec `tools=[{"type": "google_search"}]`
   et/ou `[{"type": "url_context"}]` lorsqu'une URL est présente dans la requête).
2. Repli REST officiel Gemini `v1beta/models/{model}:generateContent` avec Grounding
   `google_search` + `url_context` et extraction automatique des citations Google (`groundingChunks`).

Lit uniquement `GEMINI_API_KEY` et `GEMINI_MODEL` depuis l'environnement / `.env`.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Mapping, Sequence

import requests

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>'\"()]+", re.IGNORECASE)

try:
    from google import genai as _google_genai
except ImportError:
    _google_genai = None


def has_url(text: str) -> bool:
    return bool(_URL_RE.search(str(text or "")))


def _candidate_gemini_models() -> list[str]:
    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    ordered = [
        env_model,
        "gemini-2.5-flash",
        "gemini-3.8-flash",
        "gemini-2.0-flash",
    ]
    out: list[str] = []
    for m in ordered:
        if m and m not in out:
            out.append(m)
    return out


def _extract_interaction_text(interaction: Any) -> str:
    """Extrait proprement le texte d'une réponse `client.interactions.create(...)`."""
    direct = getattr(interaction, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    outputs = getattr(interaction, "outputs", None)
    if isinstance(outputs, (list, tuple)):
        parts: list[str] = []
        for item in outputs:
            txt = getattr(item, "text", None)
            if isinstance(txt, str) and txt.strip():
                parts.append(txt.strip())
            elif isinstance(item, Mapping):
                val = item.get("text")
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
        if parts:
            return "\n\n".join(parts)
    return ""


def _extract_grounding_sources(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    """Extrait les URLs et titres officiels retournés par Google Search Grounding."""
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    cands = payload.get("candidates")
    if not isinstance(cands, list) or not cands:
        return sources
    gmeta = cands[0].get("groundingMetadata") if isinstance(cands[0], Mapping) else None
    if not isinstance(gmeta, Mapping):
        return sources
    chunks = gmeta.get("groundingChunks") or []
    for ch in chunks:
        if not isinstance(ch, Mapping):
            continue
        web = ch.get("web")
        if not isinstance(web, Mapping):
            continue
        url = str(web.get("uri") or "").strip()
        title = str(web.get("title") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        sources.append(
            {
                "source": "Google Search",
                "title": title or url[:70],
                "url": url,
                "snippet": "Source vérifiée par Google Search Grounding (Gemini).",
            }
        )
        if len(sources) >= 5:
            break
    return sources


def ask_gemini_with_google_tools(
    question: str,
    *,
    api_key: str | None = None,
    system_prompt: str = "",
    history: Sequence[Mapping[str, Any]] = (),
    enable_google_search: bool = True,
    enable_url_context: bool = True,
    timeout: float = 22.0,
) -> dict[str, Any] | None:
    """Interroge Gemini avec `google_search` et/ou `url_context` (SDK Interactions puis REST)."""
    key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key:
        return None

    clean_q = str(question or "").strip()
    if not clean_q:
        return None

    contains_url = has_url(clean_q)
    use_url = bool(enable_url_context and contains_url)
    use_search = bool(enable_google_search)
    models = _candidate_gemini_models()

    # ── 1. Chemin SDK officiel google-genai : client.interactions.create(...) ──
    if _google_genai is not None:
        try:
            client = _google_genai.Client(api_key=key)
            interactions_api = getattr(client, "interactions", None)
            if interactions_api is not None and hasattr(interactions_api, "create"):
                tools: list[dict[str, str]] = []
                if use_url:
                    tools.append({"type": "url_context"})
                if use_search:
                    tools.append({"type": "google_search"})

                full_input = clean_q
                if history:
                    hist_lines = [
                        f"{'Utilisateur' if m.get('role') != 'assistant' else 'Assistant'} : {str(m.get('content') or '')[:450]}"
                        for m in list(history)[-4:]
                        if str(m.get("content") or "").strip()
                    ]
                    if hist_lines:
                        full_input = "Contexte récent :\n" + "\n".join(hist_lines) + "\n\nQuestion :\n" + clean_q

                for model_name in models:
                    try:
                        kwargs: dict[str, Any] = {
                            "model": model_name,
                            "input": full_input,
                        }
                        if system_prompt:
                            kwargs["system_instruction"] = system_prompt
                        if tools:
                            kwargs["tools"] = tools
                        interaction = interactions_api.create(**kwargs)
                        text = _extract_interaction_text(interaction)
                        if text:
                            tool_tags = "+".join(t["type"] for t in tools) or "base"
                            return {
                                "text": text,
                                "model": model_name,
                                "provider": f"Gemini Interactions ({model_name} · {tool_tags})",
                                "sources": [],
                                "used_url_context": use_url,
                                "used_google_search": use_search,
                            }
                    except Exception as sdk_exc:
                        logger.debug("Gemini Interactions (%s) ignoré : %s", model_name, sdk_exc)
                        continue
        except Exception as exc:
            logger.debug("Initialisation SDK google-genai ignorée : %s", exc)

    # ── 2. Repli REST officiel Gemini v1beta avec google_search + url_context ──
    rest_tools: list[dict[str, Any]] = []
    if use_url:
        rest_tools.append({"url_context": {}})
    if use_search:
        rest_tools.append({"google_search": {}})

    contents: list[dict[str, Any]] = []
    for msg in list(history)[-6:]:
        role = "model" if msg.get("role") == "assistant" else "user"
        txt = str(msg.get("content") or "").strip()
        if txt:
            contents.append({"role": role, "parts": [{"text": txt[:1200]}]})
    contents.append({"role": "user", "parts": [{"text": clean_q}]})

    for model_name in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={key}"
        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 950},
        }
        if system_prompt:
            body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        if rest_tools:
            body["tools"] = rest_tools
        try:
            resp = requests.post(url, json=body, timeout=timeout)
            if resp.status_code == 400 and rest_tools:
                # Si url_context n'est pas supporté sur ce modèle, retenter avec google_search seul
                body["tools"] = [{"google_search": {}}] if use_search else []
                if not body["tools"]:
                    body.pop("tools", None)
                resp = requests.post(url, json=body, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            cands = data.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, Mapping)).strip()
            if text:
                grounding_sources = _extract_grounding_sources(data)
                tool_tags = "+".join(
                    k for t in (body.get("tools") or []) for k in t.keys()
                ) or "base"
                return {
                    "text": text,
                    "model": model_name,
                    "provider": f"Gemini Cloud ({model_name} · {tool_tags})",
                    "sources": grounding_sources,
                    "used_url_context": use_url,
                    "used_google_search": use_search,
                }
        except Exception as rest_exc:
            logger.debug("Gemini REST (%s) échoué : %s", model_name, rest_exc)
            continue

    return None


def gemini_team_web_research(
    team1: str,
    team2: str,
    *,
    sport: str = "football",
    league: str = "",
) -> dict[str, Any] | None:
    """Utilise Gemini + Google Search pour collecter blessures, suspensions et forme réelle d'un match."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    prompt = (
        f"Recherche Google temps réel pour le match {sport} : {team1} vs {team2}"
        + (f" ({league})" if league else "")
        + ".\nDonne en 3 points factuels courts (français, zéro invention) : "
        "1) blessures ou suspensions confirmées récentes, "
        "2) forme des 5 derniers matchs de chaque équipe, "
        "3) enjeu ou fait marquant."
    )
    res = ask_gemini_with_google_tools(
        prompt,
        api_key=key,
        system_prompt="Analyste sportif rigoureux. Cite uniquement des faits vérifiés par Google Search.",
        enable_google_search=True,
        enable_url_context=False,
        timeout=12.0,
    )
    return res
