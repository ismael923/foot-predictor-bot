#!/usr/bin/env python3
"""Déploiement automatique du dashboard ORYX Sport et du bot sur Hugging Face Spaces.

Ce script :
1. Récupère automatiquement votre pseudo Hugging Face via l'API (`whoami`).
2. Crée le Space Docker gratuit (CPU basic) s'il n'existe pas encore.
3. Injecte en toute sécurité les 4 secrets requis depuis le `.env` local
   (sans jamais exposer ni téléverser le fichier `.env`).
4. Envoie uniquement les fichiers nécessaires du projet vers le Space.
"""

from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

REQUIRED_SECRET_KEYS = (
    "DASHBOARD_USERNAME",
    "DASHBOARD_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)

UPLOAD_IGNORE_PATTERNS = [
    ".env",
    ".env.*",
    ".venv",
    ".venv/**",
    "venv",
    "venv/**",
    ".git",
    ".git/**",
    ".vs",
    ".vs/**",
    ".vscode",
    ".vscode/**",
    ".copilot-azure",
    ".copilot-azure/**",
    "__pycache__",
    "__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
    "**/*.pyd",
    "*.log",
    "*.bak*",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.sqlite",
    "*.sqlite3",
    "data/logo_cache",
    "data/logo_cache/**",
    "rapport_match.txt*",
    "tests",
    "tests/**",
    "tools_verify_web_ai_temp.py",
    "bot_output.txt",
    "botlog.txt",
    "output.txt",
    "terminal_output.txt",
    "test_result.txt",
    "deploy_hf_space.py",
]


def _read_selected_env_secrets(env_path: Path) -> dict[str, str]:
    """Lit uniquement les clés nécessaires depuis .env en lecture seule."""
    secrets: dict[str, str] = {}
    if not env_path.is_file():
        return secrets
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key not in REQUIRED_SECRET_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if value:
            secrets[key] = value
    return secrets


def main() -> int:
    try:
        from huggingface_hub import HfApi
    except ImportError:
        print(
            "Le paquet 'huggingface_hub' n'est pas installé.\n"
            "Exécutez d'abord :\n"
            "  .\\.venv\\Scripts\\python.exe -m pip install huggingface_hub"
        )
        return 1

    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        print("Créez un token (type Write) sur : https://huggingface.co/settings/tokens/new?tokenType=write")
        token = getpass.getpass("Collez votre token Hugging Face (saisie masquée) : ").strip()
    if not token:
        print("Erreur : aucun token fourni.")
        return 1

    api = HfApi(token=token)
    try:
        who = api.whoami()
    except Exception as exc:
        print(f"Impossible de vérifier le token Hugging Face : {exc}")
        return 1

    username = str(who.get("name") or "").strip()
    if not username:
        print("Erreur : impossible de récupérer votre pseudo Hugging Face.")
        return 1

    print(f"Connecté en tant que : {username}")
    raw_space = input("Nom du Space à créer/mettre à jour [oryx-sport] : ").strip()
    space_name = raw_space or "oryx-sport"
    repo_id = f"{username}/{space_name}"

    print(f"Création / vérification du Space Docker {repo_id}...")
    api.create_repo(
        repo_id=repo_id,
        repo_type="space",
        space_sdk="docker",
        private=False,
        exist_ok=True,
    )

    project_root = Path(__file__).resolve().parent
    env_secrets = _read_selected_env_secrets(project_root / ".env")
    missing_keys: list[str] = []
    for key in REQUIRED_SECRET_KEYS:
        val = os.environ.get(key, "").strip() or env_secrets.get(key, "")
        if val:
            api.add_space_secret(repo_id=repo_id, key=key, value=val)
            print(f"Secret ajouté : {key}")
        else:
            missing_keys.append(key)

    if missing_keys:
        print(
            "Attention, secrets absents de .env (à ajouter manuellement dans Settings si nécessaire) : "
            + ", ".join(missing_keys)
        )

    print("Envoi des fichiers du site et du bot vers Hugging Face Spaces...")
    api.upload_folder(
        folder_path=str(project_root),
        repo_id=repo_id,
        repo_type="space",
        ignore_patterns=UPLOAD_IGNORE_PATTERNS,
        commit_message="Déploiement ORYX Sport (mode léger sans Ollama)",
    )

    slug = f"{username}-{space_name}".lower().replace("_", "-")
    space_url = f"https://huggingface.co/spaces/{repo_id}"
    direct_url = f"https://{slug}.hf.space"
    print("\nDéploiement envoyé avec succès !")
    print(f"- Page du Space (build & logs) : {space_url}")
    print(f"- Paramètres / Secrets         : {space_url}/settings")
    print(f"- URL directe de votre site    : {direct_url}")
    print(f"- URL anti-veille (cron-job)   : {direct_url}/healthz")
    return 0


if __name__ == "__main__":
    sys.exit(main())
