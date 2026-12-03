# Azure Debug Plan

> This plan is the source of truth for generating the
> VS Code debug setup in this workspace.
>
> **Status:** Planning
> **Execution Mode:** Guided
> **Created:** 2026-12-03T18:14:35Z
> **Last Updated:** 2026-12-03T18:14:35Z
>
> <!-- Guided Mode - hand-holds the user through review and approval before generating. -->

---

## Prerequisites

| Tool / Extension | Category | Service(s) | Installed | Version |
|------------------|----------|------------|-----------|---------|
| Python | Runtime | `foot-predictor-bot` | ✅ | CPython 3.13.15 |
| pip | Package manager | `foot-predictor-bot` | ✅ | pip 26.2.1 |
| `ms-python.python` | VS Code extension | `foot-predictor-bot` | ✅ | 2026.13.2026120202-win32-x64 |
| `ms-python.debugpy` | VS Code extension | `foot-predictor-bot` | ✅ | 2026.7.13341010-win32-x64 |

> ⚠️ **Action required:** L’existant `.venv` utilise Python 3.13.15, tandis que le `Dockerfile` cible Python 3.11. Confirmer que cette différence est acceptable avant approbation. Aucun émulateur Azure local n’a été détecté.

---

## Debug Configurations

Each checked row below produces a VS Code debug configuration in the `.vscode/launch.json`.

| Generate | Debug Config Name | Service Label | Service Root | Project Type | Runtime | Version | Azure Dependencies |
|----------|--------------------|---------------|--------------|--------------|---------|---------|--------------------|
| [x] | Foot Predictor - Bot + Web | Foot Predictor Bot | `.` | container-app | python | 3.13.15 local / 3.11 Docker | Azure OpenAI, Microsoft Entra Managed Identity |

<details>
<summary>ℹ️ Project Type Descriptions</summary>

| Project Type | Description |
|-------------|-------------|
| container-app | Application Python conteneurisée lancée par le `Dockerfile`, avec le processus principal défini dans `run_all.py` |

</details>

---

## Emulators

No local emulator is planned. Azure OpenAI and Microsoft Entra authentication use hosted Azure services; no emulator package or binding has been detected.

| Dependent Service | Emulator | Purpose |
|-------------------|----------|---------|
| — | — | — |

---

## Architecture Diagram

Le service Python lance le collecteur multi-sports et le dashboard aiohttp, puis appelle les services hébergés Azure OpenAI avec une identité Microsoft Entra.

```mermaid
graph LR
    APP["Foot Predictor<br/>Python Container"] -->|"aiohttp HTTP"| WEB["Dashboard Local<br/>127.0.0.1:8080"]
    APP -->|"collecteur"| FEEDS["1xBet<br/>Sources de matchs"]
    APP -->|"azure.identity"| ENTRA["Microsoft Entra<br/>DefaultAzureCredential"]
    APP -->|"OpenAI Responses"| AZURE["Azure OpenAI<br/>gpt-5-mini"]
    APP -->|"SQLite"| DB["Bases locales SQLite"]
```

---

## Migrations

Le projet utilise SQLite directement pour plusieurs bases locales. Aucun outil de migration (Alembic, Django, Prisma, etc.) n’a été détecté.

| Generate | Service | Migration Tool |
|----------|---------|---------------|
| [ ] | Foot Predictor Bot | ⚠️ Not detected |

---

## API Test Collections

Le dashboard expose des routes HTTP testables via aiohttp.

| Generate | Service | Description |
|----------|---------|-------------|
| [x] | Foot Predictor Bot | <details><summary>HTTP Endpoints (12)</summary><br>GET /<br>GET /assets/fonts/{filename}<br>GET /login<br>POST /login<br>POST /logout<br>GET /api/stats<br>GET /api/history<br>GET /api/matches<br>GET /api/exact-scores<br>GET /api/retro-reviews<br>GET /api/rejections<br>GET /api/ai-status<br></details> |

---

## Convenience Scripts

Aucun script de lancement ou de test n’est enregistré dans un gestionnaire de scripts (`package.json`, `pyproject.toml` ou `setup.py`). Le processus principal reste `python run_all.py`.

| Generate | Script | Registered In | Description |
|----------|--------|---------------|-------------|
