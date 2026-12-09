#!/usr/bin/env python3
"""Script to fix the collector.py hardcoded values."""

import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

with open('collector.py', 'r', encoding='utf-8') as f:
    content = f.read()

# Replace the hardcoded values with config values
old_init = """        self.poll_interval = float(kwargs.pop("poll_interval", poll_interval))
        self.session = kwargs.pop("session", None)
        self._running = False

        ms_val = f"1.85.{self.championship_id},2.85.{self.championship_id},10.85.{self.championship_id}"
        self._left_menu_params = {
            "gr": "448",
            "ref": "161",
            "selectedMs": ms_val,
        }
        self._game_events_params = {
            "cfView": "3",
            "countEvents": "250",
            "fcountry": "165",
            "gr": "448",
            "grMode": "4",
            "lng": "fr",
            "ref": "161",
        }"""

new_init = """        self.poll_interval = float(kwargs.pop("poll_interval", poll_interval))
        self.session = kwargs.pop("session", None)
        self._running = False

        # Use config values from .env instead of hardcoded values
        from src.config import FEED_REF, FEED_GR, FEED_COUNT_EVENTS, FEED_CF_VIEW

        self._left_menu_params = {
            "gr": str(FEED_GR),
            "ref": str(FEED_REF),
            "selectedMs": f"1.85.{self.championship_id},2.85.{self.championship_id},10.85.{self.championship_id}",
        }
        self._game_events_params = {
            "cfView": FEED_CF_VIEW,
            "countEvents": FEED_COUNT_EVENTS,
            "fcountry": FEED_FCOUNTRY,
            "gr": FEED_GR,
            "grMode": FEED_GR_MODE,
            "lng": FEED_LNG,
            "ref": FEED_REF,
            "marketType": FEED_MARKET_TYPE,
        }"""

if old_init in content:
    content = content.replace(old_init, new_init)
    with open('collector.py', 'w', encoding='utf-8') as f:
        f.write(content)
    print('File updated successfully')
else:
    print('Pattern not found')
    # Show what's actually around line 74
    lines = content.split('\n')
    for i, line in enumerate(lines[73:82], 74):
        print(f'{i}: {line}')