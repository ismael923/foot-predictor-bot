#!/usr/bin/env python3
"""Point d'entrée principal pour démarrer le bot Foot Predictor + Dashboard Web.

Lance simultanément :
- Le serveur web dashboard sur http://localhost:8080
- Le collecteur de matchs (1xBet -> Terminat-AI -> Telegram)
"""

import asyncio
import logging
import os
import sys
import threading
from pathlib import Path

# Ajouter le répertoire racine au path Python
sys.path.insert(0, str(Path(__file__).parent))

from src.config import Config

logger = logging.getLogger("foot-predictor-bot")


class BotApplication:
    """Orchestre le cycle de vie du collecteur et du dashboard."""

    def __init__(self) -> None:
        self.host = os.environ.get("HOST", "0.0.0.0")
        self.port = int(os.environ.get("PORT", 8080))
        self.web_thread: threading.Thread | None = None

    async def run_bot_loop(self) -> None:
        """Lance le collecteur temps réel 1xBet -> Terminat-AI -> Telegram."""
        logger.info("Démarrage du collecteur 1xBet + moteur Terminat-AI...")
        from telegram_bot import _run_collector

        await _run_collector()

    async def run_web_server_async(self) -> None:
        """Démarre le serveur web aiohttp dans la boucle courante."""
        from aiohttp import web
        from web_server import create_app

        app = create_app()
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        logger.info(
            "Serveur web Terminat-AI démarré sur http://%s:%d",
            self.host,
            self.port,
        )
        logger.info(
            "Dashboard : http://localhost:%d  (configurer DASHBOARD_USERNAME et DASHBOARD_PASSWORD)",
            self.port,
        )

    def start_web_server_thread(self) -> threading.Thread:
        """Isole aiohttp des appels réseau/SQLite bloquants des collecteurs."""
        ready = threading.Event()
        errors: list[BaseException] = []

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self.run_web_server_async())
                ready.set()
                loop.run_forever()
            except BaseException as exc:
                errors.append(exc)
                ready.set()
            finally:
                loop.close()

        thread = threading.Thread(
            target=_runner,
            name="terminat-web-server",
            daemon=True,
        )
        self.web_thread = thread
        thread.start()
        ready.wait(timeout=10.0)
        if errors:
            raise errors[0]
        return thread

    async def run(self) -> None:
        """Démarre le dashboard puis le collecteur."""
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )

        logger.info("=== Démarrage de foot-predictor-bot ===")
        logger.info("Mode: %s", Config.get("VIRTUAL_MODE", "REAL"))

        if not Config.get("TELEGRAM_BOT_TOKEN"):
            logger.warning(
                "TELEGRAM_BOT_TOKEN non configuré — signaux Telegram désactivés"
            )
        self.start_web_server_thread()

        overnight_enabled = (
            os.environ.get("OVERNIGHT_TRAINING_MODE", "true").strip().lower()
            not in {"0", "false", "no", "off"}
        )
        overnight_trainer = None
        if overnight_enabled:
            try:
                from overnight_trainer import OvernightXBetTrainer

                overnight_trainer = OvernightXBetTrainer()
                overnight_trainer.start()
            except Exception:
                logger.exception("Impossible de démarrer l'entraîneur autonome 1xBet")

        web_only = (
            os.environ.get("WEB_ONLY", "false").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        if web_only:
            logger.info(
                "Mode WEB_ONLY activé : seul le dashboard web est démarré (collecteur désactivé)."
            )
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                logger.info("Arrêt demandé.")
            return

        retry_delay = 10.0
        while True:
            try:
                await self.run_bot_loop()
                retry_delay = 10.0
            except asyncio.CancelledError:
                logger.info("Arrêt demandé.")
                break
            except Exception:
                logger.exception(
                    "Erreur inattendue dans le collecteur ; redémarrage dans %.0f s (le serveur web reste actif)",
                    retry_delay,
                )
                try:
                    await asyncio.sleep(retry_delay)
                except asyncio.CancelledError:
                    logger.info("Arrêt demandé.")
                    break
                retry_delay = min(retry_delay * 2.0, 60.0)


async def run_bot_loop() -> None:
    """Wrapper de compatibilité pour le collecteur."""
    await BotApplication().run_bot_loop()


async def run_web_server_async() -> None:
    """Wrapper de compatibilité pour le serveur web."""
    await BotApplication().run_web_server_async()


def start_web_server_thread() -> threading.Thread:
    """Wrapper de compatibilité pour le démarrage du serveur web."""
    return BotApplication().start_web_server_thread()


async def main() -> None:
    """Lance le bot ET le dashboard web en parallèle."""
    await BotApplication().run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Arrêt propre demandé par l'utilisateur (Ctrl+C).")