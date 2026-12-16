import json
import sqlite3

import dashboard_data


connection = sqlite3.connect("football_history.db")
connection.row_factory = sqlite3.Row

print("SENT_LAST_24H")
print(
    connection.execute(
        """
        SELECT COUNT(*)
        FROM sent_predictions
        WHERE delivery_status = 'SENT'
          AND sent_at >= datetime('now', '-24 hours')
        """
    ).fetchone()[0]
)

print("LATEST_SENT")
for row in connection.execute(
    """
    SELECT game_id, market_key, market_label, sent_at
    FROM sent_predictions
    WHERE delivery_status = 'SENT'
    ORDER BY sent_at DESC
    LIMIT 10
    """
):
    print(dict(row))

print("LATEST_1XBET_ANALYSES")
found = 0
for row in connection.execute(
    """
    SELECT ah.game_id, ah.approved, ah.reason, ah.review_json,
           mh.team1, mh.team2, mh.status,
           mh.team1_logo_id, mh.team2_logo_id,
           mh.team1_logo_url, mh.team2_logo_url,
           mh.updated_at
    FROM ai_analysis_history ah
    LEFT JOIN matches_history mh ON mh.game_id = ah.game_id
    WHERE ah.game_id NOT LIKE 'espn_%'
    ORDER BY ah.updated_at DESC
    LIMIT 20
    """
):
    found += 1
    data = dict(row)
    review = {}
    try:
        review = json.loads(data["review_json"] or "{}")
    except json.JSONDecodeError:
        pass
    print(
        json.dumps(
            {
                "game_id": data["game_id"],
                "approved": data["approved"],
                "reason": data["reason"],
                "team1": data["team1"],
                "team2": data["team2"],
                "status": data["status"],
                "logo1": data["team1_logo_url"] or data["team1_logo_id"],
                "logo2": data["team2_logo_url"] or data["team2_logo_id"],
                "review": review,
            },
            ensure_ascii=False,
        )
    )
print("FOUND_1XBET_ANALYSES", found)

print("LIVE_FEED")
live_feed = dashboard_data.get_live_feed(limit=100)
print(json.dumps(live_feed, ensure_ascii=False)[:12000])

connection.close()
