"""Calcul des statistiques par équipe et par championnat.

Extrait dynamiquement toute statistique disponible (FT, 1re MT, corners,
cartons, expulsion, tirs cadrés, hors-jeu, fautes, VAR, équipe médicale,
sauvetages, etc.) à partir des données historiques et des flux API, et
signale proprement les données manquantes sans jamais inventer de valeurs.

Supporte plusieurs formats de champs de score :
  - score1 / score2
  - final_score1 / final_score2
  - score_ft1 / score_ft2
  - home_score / away_score
  - goals_home / goals_away
  - ft_score1 / ft_score2
  - score (string "2-1")
  - half_time_score1 / half_time_score2
  - ht_score1 / ht_score2
  - score_ht1 / score_ht2
  - half_time (string "1-0")
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from livescore_results import normalize_team_name


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_score_pair(value: Any) -> tuple[int, int] | None:
    """Parse une paire de scores depuis différents formats (dict, string, tuple)."""
    if isinstance(value, dict):
        for keys in (("score1", "score2"), ("home", "away"), ("team1", "team2")):
            v1 = _safe_int(value.get(keys[0]))
            v2 = _safe_int(value.get(keys[1]))
            if v1 is not None and v2 is not None:
                return v1, v2
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        v1 = _safe_int(value[0])
        v2 = _safe_int(value[1])
        if v1 is not None and v2 is not None:
            return v1, v2
        return None
    if isinstance(value, str):
        parts = value.replace(":", "-").split("-", 1)
        if len(parts) == 2:
            v1 = _safe_int(parts[0].strip())
            v2 = _safe_int(parts[1].strip())
            if v1 is not None and v2 is not None:
                return v1, v2
    return None


def _extract_ft_score(match: dict[str, Any]) -> tuple[int, int] | None:
    """Extrait le score FT depuis n'importe quel champ disponible."""
    for keys in (
        ("score1", "score2"),
        ("final_score1", "final_score2"),
        ("score_ft1", "score_ft2"),
        ("home_score", "away_score"),
        ("goals_home", "goals_away"),
        ("ft_score1", "ft_score2"),
    ):
        v1 = _safe_int(match.get(keys[0]))
        v2 = _safe_int(match.get(keys[1]))
        if v1 is not None and v2 is not None:
            return v1, v2
    score = match.get("score") or match.get("ft_score") or match.get("full_time_score")
    if score is not None:
        return _parse_score_pair(score)
    return None


def _extract_ht_score(match: dict[str, Any]) -> tuple[int, int] | None:
    """Extrait le score HT depuis n'importe quel champ disponible."""
    for keys in (
        ("half_time_score1", "half_time_score2"),
        ("ht_score1", "ht_score2"),
        ("score_ht1", "score_ht2"),
        ("home_ht", "away_ht"),
    ):
        v1 = _safe_int(match.get(keys[0]))
        v2 = _safe_int(match.get(keys[1]))
        if v1 is not None and v2 is not None:
            return v1, v2
    ht = match.get("half_time") or match.get("ht_score") or match.get("ht")
    if ht is not None:
        return _parse_score_pair(ht)
    return None


def _has_final_score(match: dict[str, Any]) -> bool:
    """Indique si le match dispose d'un score final exploitable."""
    return _extract_ft_score(match) is not None


def _historical_match_is_home(
    match: dict[str, Any], team_name: str
) -> bool | None:
    is_home = match.get("is_home")
    if isinstance(is_home, bool):
        return is_home

    team_key = normalize_team_name(team_name)
    home_team = match.get("home_team") or match.get("team1")
    away_team = match.get("away_team") or match.get("team2")
    if not team_key or not isinstance(home_team, str) or not isinstance(away_team, str):
        return None
    if normalize_team_name(home_team) == team_key:
        return True
    if normalize_team_name(away_team) == team_key:
        return False
    return None


def _extract_numeric_fields(match: dict[str, Any]) -> dict[str, list[Any]]:
    """Extrait tous les champs numériques d'un match (corners, cartons, etc.)."""
    dynamic: dict[str, list[Any]] = defaultdict(list)
    if not isinstance(match, dict):
        return dict(dynamic)
    for key, value in match.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            dynamic[key].append(value)
        elif isinstance(value, str) and value.replace(".", "", 1).isdigit():
            dynamic[key].append(float(value))
    return dict(dynamic)


class TeamFeatures:
    """Agrège les statistiques d'une équipe sur un ensemble de matchs."""

    def __init__(self, team_name: str) -> None:
        self.team_name = team_name
        self.matches: list[dict[str, Any]] = []
        self._home: list[dict[str, Any]] = []
        self._away: list[dict[str, Any]] = []
        self._matches_with_ft_score: list[dict[str, Any]] = []
        self._matches_with_ht_score: list[dict[str, Any]] = []
        self._match_sides: dict[int, bool] = {}

    def add_match(self, match: dict[str, Any], is_home: bool) -> None:
        self.matches.append(match)
        self._match_sides[id(match)] = is_home
        if is_home:
            self._home.append(match)
        else:
            self._away.append(match)

        historical_matches = match.get("historical_matches")
        if isinstance(historical_matches, list):
            for historical_match in historical_matches:
                if (
                    not isinstance(historical_match, dict)
                    or historical_match.get("status") != "FINISHED"
                ):
                    continue
                hist_match = dict(historical_match)
                if not _has_final_score(hist_match):
                    continue
                self.matches.append(hist_match)
                historical_is_home = _historical_match_is_home(
                    hist_match, self.team_name
                )
                if historical_is_home is not None:
                    self._match_sides[id(hist_match)] = historical_is_home
                    (self._home if historical_is_home else self._away).append(
                        hist_match
                    )
                self._matches_with_ft_score.append(hist_match)
                if _extract_ht_score(hist_match) is not None:
                    self._matches_with_ht_score.append(hist_match)

        if _has_final_score(match):
            self._matches_with_ft_score.append(match)
        # HT score extraction - only if match has HT data
        ht = _extract_ht_score(match)
        if ht is not None:
            self._matches_with_ht_score.append(match)

    @property
    def count(self) -> int:
        return len(self.matches)

    @property
    def home_count(self) -> int:
        return len(self._home)

    @property
    def away_count(self) -> int:
        return len(self._away)

    @property
    def matches_with_ft_score(self) -> int:
        return len(self._matches_with_ft_score)

    @property
    def matches_with_ht_score(self) -> int:
        return len(self._matches_with_ht_score)

    @property
    def matches_without_score(self) -> int:
        return self.count - self.matches_with_ft_score

    def _team_goals(self, match: dict[str, Any], is_home: bool) -> int | None:
        score = _extract_ft_score(match)
        if score is None:
            return None
        return score[0] if is_home else score[1]

    def _opponent_goals(self, match: dict[str, Any], is_home: bool) -> int | None:
        score = _extract_ft_score(match)
        if score is None:
            return None
        return score[1] if is_home else score[0]

    def avg_goals_for(self, phase: str = "FT") -> float | None:
        values = []
        source = self._matches_with_ft_score if phase == "FT" else self._matches_with_ht_score
        for m in source:
            is_home = self._match_sides.get(id(m))
            if is_home is None:
                continue
            if phase == "FT":
                v = self._team_goals(m, is_home)
            else:
                ht = _extract_ht_score(m)
                if ht is None:
                    continue
                v = float(ht[0] if is_home else ht[1])
            if v is not None:
                values.append(v)
        return sum(values) / len(values) if values else None

    def avg_goals_against(self, phase: str = "FT") -> float | None:
        values = []
        source = self._matches_with_ft_score if phase == "FT" else self._matches_with_ht_score
        for m in source:
            is_home = self._match_sides.get(id(m))
            if is_home is None:
                continue
            if phase == "FT":
                v = self._opponent_goals(m, is_home)
            else:
                ht = _extract_ht_score(m)
                if ht is None:
                    continue
                v = float(ht[1] if is_home else ht[0])
            if v is not None:
                values.append(v)
        return sum(values) / len(values) if values else None

    def win_rate(self, phase: str = "FT") -> float | None:
        wins = 0
        total = 0
        source = self._matches_with_ft_score if phase == "FT" else self._matches_with_ht_score
        for m in source:
            is_home = m in self._home
            if phase == "FT":
                gf = self._team_goals(m, is_home)
                ga = self._opponent_goals(m, is_home)
            else:
                ht = _extract_ht_score(m)
                if ht is None:
                    continue
                gf = float(ht[0] if is_home else ht[1])
                ga = float(ht[1] if is_home else ht[0])
            if gf is None or ga is None:
                continue
            total += 1
            if gf > ga:
                wins += 1
        return wins / total if total else None

    def btts_rate(self) -> float | None:
        count = 0
        total = 0
        for m in self._matches_with_ft_score:
            score = _extract_ft_score(m)
            if score is None:
                continue
            total += 1
            if score[0] > 0 and score[1] > 0:
                count += 1
        return count / total if total else None

    def over_rate(self, line: float = 2.5, phase: str = "FT") -> float | None:
        count = 0
        total = 0
        source = self._matches_with_ft_score if phase == "FT" else self._matches_with_ht_score
        for m in source:
            if phase == "FT":
                score = _extract_ft_score(m)
                if score is None:
                    continue
                total_goals = score[0] + score[1]
            else:
                ht = _extract_ht_score(m)
                if ht is None:
                    continue
                total_goals = ht[0] + ht[1]
            total += 1
            if total_goals > line:
                count += 1
        return count / total if total else None

    def extract_dynamic_stats(self) -> dict[str, Any]:
        dynamic: dict[str, list[Any]] = defaultdict(list)
        for m in self.matches:
            extracted = _extract_numeric_fields(m)
            for key, values in extracted.items():
                dynamic[key].extend(values)
        return dict(dynamic)

    def summary(self) -> dict[str, Any]:
        return {
            "team": self.team_name,
            "matches": self.count,
            "matches_with_score": self.matches_with_ft_score,
            "matches_without_score": self.matches_without_score,
            "home_matches": self.home_count,
            "away_matches": self.away_count,
            "avg_goals_for_ft": self.avg_goals_for("FT"),
            "avg_goals_against_ft": self.avg_goals_against("FT"),
            "avg_goals_for_ht": self.avg_goals_for("HT"),
            "avg_goals_against_ht": self.avg_goals_against("HT"),
            "win_rate_ft": self.win_rate("FT"),
            "win_rate_ht": self.win_rate("HT"),
            "btts_rate": self.btts_rate(),
            "over_25_rate_ft": self.over_rate(2.5, "FT"),
            "over_25_rate_ht": self.over_rate(2.5, "HT"),
            "dynamic_fields": sorted(self.extract_dynamic_stats().keys()),
        }



class LeagueFeatures:
    """Agrège les statistiques d'un championnat (référence pour comparaisons)."""

    def __init__(self, league_name: str) -> None:
        self.league_name = league_name
        self.teams: dict[str, TeamFeatures] = {}
        self.matches: list[dict[str, Any]] = []
        self._matches_with_ft_score: list[dict[str, Any]] = []

    def get_or_create_team(self, team_name: str) -> TeamFeatures:
        if team_name not in self.teams:
            self.teams[team_name] = TeamFeatures(team_name)
        return self.teams[team_name]

    def add_match(self, match: dict[str, Any]) -> None:
        self.matches.append(match)
        if _has_final_score(match):
            self._matches_with_ft_score.append(match)
        team1 = match.get("team1") or match.get("opponent1")
        team2 = match.get("team2") or match.get("opponent2")
        if team1:
            self.get_or_create_team(str(team1)).add_match(match, is_home=True)
        if team2:
            self.get_or_create_team(str(team2)).add_match(match, is_home=False)

    @property
    def matches_with_score(self) -> int:
        return len(self._matches_with_ft_score)

    @property
    def matches_without_score(self) -> int:
        return len(self.matches) - self.matches_with_score

    def avg_goals_per_match(self, phase: str = "FT") -> float | None:
        values: list[float] = []
        source = self._matches_with_ft_score if phase == "FT" else []
        for m in source:
            if phase == "FT":
                score = _extract_ft_score(m)
                if score is None:
                    continue
                values.append(float(score[0] + score[1]))
            else:
                ht = _extract_ht_score(m)
                if ht is None:
                    continue
                values.append(float(ht[0] + ht[1]))
        return sum(values) / len(values) if values else None

    def summary(self) -> dict[str, Any]:
        return {
            "league": self.league_name,
            "matches": len(self.matches),
            "matches_with_score": self.matches_with_score,
            "matches_without_score": self.matches_without_score,
            "teams": len(self.teams),
            "avg_goals_per_match_ft": self.avg_goals_per_match("FT"),
            "avg_goals_per_match_ht": self.avg_goals_per_match("HT"),
        }
