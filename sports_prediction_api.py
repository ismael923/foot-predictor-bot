"""API locale pour le modèle football 1X2 produit par le bot."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from aiohttp import web

from sports_prediction_model import (
    SportsPredictionModel,
    train_sports_prediction_model,
)
from src.config import HISTORY_DB_PATH, SPORTS_PREDICTION_MODEL_PATH

logger = logging.getLogger(__name__)


def create_sports_prediction_app(
    *,
    model_path: Path | str = SPORTS_PREDICTION_MODEL_PATH,
    history_db_path: Path | str = HISTORY_DB_PATH,
) -> web.Application:
    model = SportsPredictionModel(
        model_path=model_path,
        history_db_path=history_db_path,
    )
    model.load()
    training_lock = asyncio.Lock()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "provider": "sports-prediction-model",
                "model": str(model.model_path),
                "trained_at": model._metadata.get("trained_at"),
            }
        )

    async def predict(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except json.JSONDecodeError:
            raise web.HTTPBadRequest(text="JSON invalide")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Le corps doit être un objet JSON")
        required = ("game_id", "start_ts", "home_team", "away_team")
        missing = [field for field in required if field not in payload]
        if missing:
            raise web.HTTPBadRequest(text=f"Champs requis: {', '.join(missing)}")
        try:
            result = await asyncio.to_thread(
                model.predict,
                game_id=payload["game_id"],
                start_ts=payload["start_ts"],
                home_team=payload["home_team"],
                away_team=payload["away_team"],
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        return web.json_response(result)

    async def train(_request: web.Request) -> web.Response:
        if training_lock.locked():
            raise web.HTTPConflict(text="Un entraînement est déjà en cours")
        async with training_lock:
            try:
                result = await asyncio.to_thread(
                    train_sports_prediction_model,
                    db_path=history_db_path,
                    model_path=model_path,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                logger.exception("Échec de l'entraînement du modèle sportif")
                raise web.HTTPInternalServerError(text=str(exc)) from exc
            model.load()
        return web.json_response(
            {
                "status": "ok",
                "samples": result.samples,
                "train_samples": result.train_samples,
                "validation_samples": result.validation_samples,
                "metrics": result.metrics,
                "model": str(result.model_path),
            }
        )

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_post("/predict", predict)
    app.router.add_post("/train", train)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    host = os.getenv("SPORTS_MODEL_API_HOST", "127.0.0.1")
    port = int(os.getenv("SPORTS_MODEL_API_PORT", "8001"))
    web.run_app(create_sports_prediction_app(), host=host, port=port)


if __name__ == "__main__":
    main()
