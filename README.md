---
title: ORYX Sport
emoji: ⚽
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# ORYX Sport — Foot Predictor Bot & Dashboard

Application Python multi-sports (Football, Basketball, Tennis) combinant :
- Collecte temps réel des cotes et matchs (`1xBet API`)
- Analyse statistique calibrée (`Terminat-AI`) et sélection de marchés filtrée
- Notifications Telegram enrichies et dashboard web temps réel (`aiohttp` sur le port `7860`, route `/healthz`)
