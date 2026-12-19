"""Pont dynamique Google Colab (GPU) + Ollama pour Terminat-AI et ORYX Assistance.

Permet de connecter le bot à un serveur Ollama distant exécuté sur un GPU gratuit
Google Colab (via tunnel HTTPS Cloudflare/ngrok), ou de basculer sur Ollama local.
La configuration est persistée dans `colab_bridge_config.json` (sans toucher `.env`)
et modifiable à chaud depuis le dashboard ORYX Sport ou l'API REST.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from src.config import OLLAMA_BASE_URL, OLLAMA_MODEL, OLLAMA_SECOND_MODEL

logger = logging.getLogger(__name__)

BRIDGE_CONFIG_PATH = Path(__file__).with_name("colab_bridge_config.json")
COLAB_NOTEBOOK_PATH = Path(__file__).with_name("colab_terminat_lab.ipynb")

_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_PROBE_TTL_SEC = 15.0


def _sanitize_url(raw_url: str | None) -> str:
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return url


def get_colab_bridge_config() -> dict[str, Any]:
    """Lit la configuration active du pont Colab/Ollama."""
    env_colab = _sanitize_url(os.environ.get("COLAB_OLLAMA_URL"))
    env_model = str(os.environ.get("COLAB_OLLAMA_MODEL") or "").strip()
    default_cfg: dict[str, Any] = {
        "colab_ollama_url": env_colab,
        "preferred_model": env_model or OLLAMA_SECOND_MODEL or OLLAMA_MODEL or "qwen2.5:7b",
        "enabled": bool(env_colab),
        "updated_at": None,
    }
    if not BRIDGE_CONFIG_PATH.exists():
        return default_cfg
    try:
        data = json.loads(BRIDGE_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_cfg
        url = _sanitize_url(data.get("colab_ollama_url")) or env_colab
        model = str(data.get("preferred_model") or "").strip() or default_cfg["preferred_model"]
        enabled = bool(data.get("enabled", bool(url))) and bool(url)
        return {
            "colab_ollama_url": url,
            "preferred_model": model,
            "enabled": enabled,
            "updated_at": data.get("updated_at"),
        }
    except Exception:
        return default_cfg


def save_colab_bridge_config(
    *,
    colab_ollama_url: str = "",
    preferred_model: str = "",
    enabled: bool = True,
) -> dict[str, Any]:
    """Sauvegarde à chaud la configuration Google Colab + Ollama."""
    clean_url = _sanitize_url(colab_ollama_url)
    clean_model = str(preferred_model or "").strip() or "qwen2.5:7b"
    payload = {
        "colab_ollama_url": clean_url,
        "preferred_model": clean_model,
        "enabled": bool(enabled and clean_url),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with _LOCK:
        BRIDGE_CONFIG_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _PROBE_CACHE.clear()
    return payload


def _choose_model(available: list[str], preferred: str) -> str:
    if not available:
        return preferred or "qwen2.5:7b"
    if preferred and preferred in available:
        return preferred
    for cand in (preferred, "qwen2.5:7b", "qwen3:4b", "llama3.1:8b", OLLAMA_SECOND_MODEL, OLLAMA_MODEL):
        if cand and cand in available:
            return cand
    return available[0]


def probe_colab_ollama(
    *,
    url: str | None = None,
    preferred_model: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Teste la disponibilité d'Ollama (Google Colab GPU prioritaire, sinon local)."""
    cfg = get_colab_bridge_config()
    target_url = _sanitize_url(url) if url is not None else (
        cfg["colab_ollama_url"] if cfg.get("enabled") else ""
    )
    is_colab_remote = bool(target_url)
    if not target_url:
        target_url = _sanitize_url(os.environ.get("OLLAMA_BASE_URL") or OLLAMA_BASE_URL or "http://127.0.0.1:11434")

    pref = str(preferred_model or cfg.get("preferred_model") or OLLAMA_MODEL or "qwen2.5:7b").strip()
    cache_key = f"{target_url}|{pref}"
    now = time.monotonic()
    if use_cache:
        with _LOCK:
            cached = _PROBE_CACHE.get(cache_key)
            if cached and cached[0] > now:
                return dict(cached[1])

    timeout_sec = 4.0 if is_colab_remote else 0.9
    t0 = time.perf_counter()
    online = False
    models: list[str] = []
    error_msg = ""
    try:
        resp = requests.get(f"{target_url}/api/tags", timeout=timeout_sec)
        if resp.ok:
            raw_models = resp.json().get("models") or []
            models = [
                str(m.get("name") or "").strip()
                for m in raw_models
                if isinstance(m, dict) and m.get("name")
            ]
            online = bool(models)
            if not models:
                error_msg = "Serveur Ollama joignable mais aucun modèle installé."
        else:
            error_msg = f"HTTP {resp.status_code}"
    except Exception as exc:
        error_msg = str(exc)[:140]

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    active_model = _choose_model(models, pref) if online else pref
    mode_label = (
        f"Google Colab GPU ({active_model})"
        if (online and is_colab_remote)
        else (f"Ollama Local ({active_model})" if online else "Hors ligne")
    )
    result: dict[str, Any] = {
        "online": online,
        "is_colab_remote": is_colab_remote,
        "base_url": target_url,
        "colab_ollama_url": cfg.get("colab_ollama_url") or "",
        "enabled": bool(cfg.get("enabled")),
        "preferred_model": pref,
        "active_model": active_model,
        "models": models,
        "latency_ms": latency_ms,
        "mode_label": mode_label,
        "notebook_available": COLAB_NOTEBOOK_PATH.is_file(),
        "error": "" if online else error_msg,
    }
    with _LOCK:
        _PROBE_CACHE[cache_key] = (now + _PROBE_TTL_SEC, result)
    return result


def get_active_ollama_endpoint() -> tuple[str, str, bool] | None:
    """Retourne (base_url, model_name, is_colab_remote) si Colab GPU ou Ollama local répond."""
    status = probe_colab_ollama(use_cache=True)
    if status.get("online"):
        return (
            str(status["base_url"]),
            str(status["active_model"]),
            bool(status["is_colab_remote"]),
        )
    return None


def ask_colab_ollama_analysis(
    prompt: str,
    *,
    system_prompt: str = "",
    temperature: float = 0.18,
    timeout: float = 28.0,
) -> dict[str, Any] | None:
    """Exécute un raisonnement / calcul avancé via Google Colab GPU Ollama (ou Ollama local)."""
    endpoint = get_active_ollama_endpoint()
    if endpoint is None:
        return None
    base_url, model_name, is_colab_remote = endpoint
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    t0 = time.perf_counter()
    try:
        resp = requests.post(
            f"{base_url}/api/chat",
            json={
                "model": model_name,
                "messages": messages,
                "stream": False,
                "options": {"temperature": temperature, "num_predict": 700},
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        content = str(((resp.json().get("message") or {}).get("content") or "")).strip()
        if not content:
            return None
        return {
            "text": content,
            "model": model_name,
            "is_colab_remote": is_colab_remote,
            "provider": f"Google Colab GPU · Ollama ({model_name})" if is_colab_remote else f"Ollama Local ({model_name})",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    except Exception as exc:
        logger.debug("Appel Ollama/Colab échoué (%s) : %s", base_url, exc)
        return None
