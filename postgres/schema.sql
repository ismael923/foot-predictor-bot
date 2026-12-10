CREATE TABLE IF NOT EXISTS sports_matches (
    game_id TEXT PRIMARY KEY,
    sport_id SMALLINT NOT NULL,
    sport_name TEXT NOT NULL,
    competition TEXT,
    team_home TEXT NOT NULL,
    team_away TEXT NOT NULL,
    start_ts TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL,
    final_score_home SMALLINT,
    final_score_away SMALLINT,
    source TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sports_matches_football_finished
    ON sports_matches (start_ts, game_id)
    WHERE sport_id = 1 AND status = 'FINISHED';

CREATE TABLE IF NOT EXISTS sports_model_artifacts (
    id BIGSERIAL PRIMARY KEY,
    model_name TEXT NOT NOT NULL,
    version TEXT NOT NULL,
    artifact_uri TEXT NOT NULL,
    metadata_json JSONB NOT NULL,
    metrics_json JSONB NOT NULL,
    trained_at TIMESTAMPTZ NOT NULL,
    promoted_at TIMESTAMPTZ,
    UNIQUE(model_name, version)
);

CREATE INDEX IF NOT EXISTS idx_sports_model_artifacts_promoted
    ON sports_model_artifacts (model_name, promoted_at DESC);

CREATE TABLE IF NOT EXISTS sports_predictions (
    id BIGSERIAL PRIMARY KEY,
    game_id TEXT NOT NULL REFERENCES sports_matches(game_id) ON DELETE CASCADE,
    artifact_id BIGINT NOT NULL REFERENCES sports_model_artifacts(id),
    predicted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    home_probability DOUBLE PRECISION NOT NULL CHECK (home_probability BETWEEN 0 AND 1),
    draw_probability DOUBLE PRECISION NOT NULL CHECK (draw_probability BETWEEN 0 AND 1),
    away_probability DOUBLE PRECISION NOT NULL CHECK (away_probability BETWEEN 0 AND 1),
    CHECK (ABS(home_probability + draw_probability + away_probability - 1.0) < 0.000001),
    UNIQUE(game_id, artifact_id)
);
