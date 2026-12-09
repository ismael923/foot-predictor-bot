import unittest
from unittest.mock import AsyncMock, patch

from run_all import BotApplication


class BotApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_dashboard_before_collector(self):
        app = BotApplication()

        with (
            patch.object(app, "start_web_server_thread") as start_web,
            patch.object(app, "run_bot_loop", new_callable=AsyncMock) as run_bot,
            patch("run_all.Config.get", return_value="configured"),
        ):
            await app.run()

        start_web.assert_called_once_with()
        run_bot.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
