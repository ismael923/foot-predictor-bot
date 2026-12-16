"""Parse the public pre-match statistics rendered by eventsstat.com."""

from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser
from typing import Any


_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_TEAM_METRICS = {
    "buts": "goals",
    "goals": "goals",
    "shots": "shots",
    "tirs": "shots",
    "cartons jaunes": "yellow_cards",
    "yellow cards": "yellow_cards",
    "cartons rouges": "red_cards",
    "red cards": "red_cards",
    "corners": "corners",
    "fautes": "fouls",
    "fouls": "fouls",
    "hors-jeu": "offsides",
    "offsides": "offsides",
    "duels aeriens gagnes": "aerial_duels_won",
    "aerial duels won": "aerial_duels_won",
    "possession": "possession_pct",
    "passes reussies": "pass_accuracy_pct",
    "successful passes": "pass_accuracy_pct",
    "note moyenne": "average_rating",
    "average rating": "average_rating",
}

_HEAD_TO_HEAD_METRICS = {
    "victoires": "wins",
    "buts": "goals",
    "cartons jaunes": "yellow_cards",
    "cartons rouges": "red_cards",
}


def _normalized_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _number(value: str) -> int | float | None:
    match = re.search(r"-?\d+(?:[,.]\d+)?", value)
    if match is None:
        return None
    numeric = float(match.group().replace(",", "."))
    return int(numeric) if numeric.is_integer() else numeric


class _StatisticsPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._tag_stack: list[str] = []
        self._row: dict[str, Any] | None = None
        self._row_depth = 0
        self._h2h_line: list[str] | None = None
        self._h2h_depth = 0
        self._capture: tuple[str, str, int, list[str]] | None = None
        self._lineup: dict[str, Any] | None = None
        self._lineup_depth = 0
        self._lineup_item: dict[str, Any] | None = None
        self._lineup_item_depth = 0
        self._lineup_group: str | None = None
        self._lineup_capture: tuple[str, str, int, list[str]] | None = None
        self.team_rows: list[dict[str, Any]] = []
        self.h2h_lines: list[str] = []
        self.lineups: list[dict[str, Any]] = []
        self.page_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = set((dict(attrs).get("class") or "").split())
        if tag not in _VOID_TAGS:
            self._tag_stack.append(tag)
        depth = len(self._tag_stack)

        if self._row is None and "match-stat-table__row" in classes:
            self._row = {"label": "", "values": []}
            self._row_depth = depth
        if self._h2h_line is None and any(
            class_name.startswith("meets-info__line") for class_name in classes
        ):
            self._h2h_line = []
            self._h2h_depth = depth
        if self._lineup is None and "stat-players-list" in classes:
            self._lineup = {
                "team": "",
                "starters": [],
                "not_in_lineup": [],
                "coach": "",
            }
            self._lineup_depth = depth
            self._lineup_group = None
        if (
            self._lineup is not None
            and self._lineup_item is None
            and "stat-players-list__item" in classes
        ):
            self._lineup_item = {
                "classes": classes,
                "title": "",
                "team": "",
                "player": "",
            }
            self._lineup_item_depth = depth
        if self._lineup_item is not None:
            if "stat-players-list__title" in classes:
                self._lineup_capture = ("title", tag, depth, [])
            elif "stat-players-list__info" in classes:
                self._lineup_capture = ("player", tag, depth, [])
            elif (
                "stat-players-list__item--light" in self._lineup_item["classes"]
                and "new-member-name" in classes
                and self._lineup_capture is None
            ):
                self._lineup_capture = ("team", tag, depth, [])
        if self._row is not None:
            if "match-stat-table__event-name" in classes:
                self._capture = ("label", tag, depth, [])
            elif "match-stat-table__event-value" in classes:
                self._capture = ("value", tag, depth, [])

    def handle_endtag(self, tag: str) -> None:
        depth = len(self._tag_stack)
        if self._lineup_capture is not None:
            kind, captured_tag, capture_depth, text = self._lineup_capture
            if captured_tag == tag and capture_depth == depth:
                value = " ".join(" ".join(text).split())
                if self._lineup_item is not None:
                    self._lineup_item[kind] = value
                self._lineup_capture = None

        if self._capture is not None:
            kind, captured_tag, capture_depth, text = self._capture
            if captured_tag == tag and capture_depth == depth:
                value = " ".join(" ".join(text).split())
                if self._row is not None:
                    if kind == "label":
                        self._row["label"] = value
                    else:
                        self._row["values"].append(value)
                self._capture = None

        if self._row is not None and tag == "div" and depth == self._row_depth:
            if self._row["label"] and len(self._row["values"]) >= 2:
                self.team_rows.append(self._row)
            self._row = None
        if self._h2h_line is not None and tag == "div" and depth == self._h2h_depth:
            value = " ".join(" ".join(self._h2h_line).split())
            if value:
                self.h2h_lines.append(value)
            self._h2h_line = None
        if (
            self._lineup_item is not None
            and tag == "div"
            and depth == self._lineup_item_depth
        ):
            self._finish_lineup_item()
        if self._lineup is not None and tag == "div" and depth == self._lineup_depth:
            if self._lineup["team"] and self._lineup["starters"]:
                self.lineups.append(self._lineup)
            self._lineup = None
            self._lineup_group = None

        if tag in self._tag_stack:
            for index in range(len(self._tag_stack) - 1, -1, -1):
                if self._tag_stack[index] == tag:
                    del self._tag_stack[index:]
                    break

    def handle_data(self, data: str) -> None:
        if "script" in self._tag_stack or "style" in self._tag_stack:
            return
        self.page_text.append(data)
        if self._capture is not None:
            self._capture[3].append(data)
        if self._lineup_capture is not None:
            self._lineup_capture[3].append(data)
        if self._h2h_line is not None:
            self._h2h_line.append(data)

    def _finish_lineup_item(self) -> None:
        if self._lineup is None or self._lineup_item is None:
            return
        title = _normalized_text(self._lineup_item["title"]).casefold()
        if title:
            if "onze de depart" in title:
                self._lineup_group = "starters"
            elif "joueurs qui ne sont pas dans la formation" in title:
                self._lineup_group = "not_in_lineup"
            elif "entraineur principal" in title:
                self._lineup_group = "coach"
            else:
                self._lineup_group = None
        elif self._lineup_item["team"] and not self._lineup["team"]:
            self._lineup["team"] = self._lineup_item["team"]
        elif self._lineup_item["player"]:
            player = self._lineup_item["player"]
            if self._lineup_group == "coach":
                self._lineup["coach"] = player
            elif self._lineup_group in ("starters", "not_in_lineup"):
                self._lineup[self._lineup_group].append(player)
        self._lineup_item = None


def parse_match_statistics_html(html: str) -> dict[str, Any]:
    """Return only labeled team-form and head-to-head values from a stats page."""
    if not isinstance(html, str) or not html.strip():
        return {}

    parser = _StatisticsPageParser()
    parser.feed(html)
    page_text = " ".join(" ".join(parser.page_text).split())

    team1_stats: dict[str, int | float] = {}
    team2_stats: dict[str, int | float] = {}
    for row in parser.team_rows:
        normalized_label = _normalized_text(row["label"]).strip().casefold()
        key = _TEAM_METRICS.get(normalized_label)
        if key is None:
            continue
        left, right = (_number(value) for value in row["values"][:2])
        if left is not None and right is not None:
            team1_stats[key] = left
            team2_stats[key] = right

    result: dict[str, Any] = {}
    if team1_stats or team2_stats:
        sample_matches = re.findall(r"\bJou[eé]s\s*:\s*(\d+)", page_text)
        recent_form: dict[str, Any] = {
            "team1": team1_stats,
            "team2": team2_stats,
        }
        if len(sample_matches) >= 2:
            recent_form["sample_matches"] = {
                "team1": int(sample_matches[0]),
                "team2": int(sample_matches[1]),
            }
        result["recent_form"] = recent_form
    if parser.lineups:
        result["lineups"] = {
            f"team{index}": lineup
            for index, lineup in enumerate(parser.lineups[:2], start=1)
        }

    normalized_h2h_lines = [
        _normalized_text(line).casefold() for line in parser.h2h_lines
    ]
    h2h: dict[str, Any] = {}
    for line in normalized_h2h_lines:
        summary = re.search(
            r"matchs\s+joues\s*:\s*(\d+).*?matchs\s+nuls\s*:\s*(\d+)",
            line,
        )
        if summary is not None:
            h2h["matches_played"] = int(summary.group(1))
            h2h["draws"] = int(summary.group(2))
            break

    comparisons: dict[str, dict[str, str]] = {}
    for line in normalized_h2h_lines:
        for label, key in _HEAD_TO_HEAD_METRICS.items():
            if label not in line:
                continue
            ratios = re.findall(r"\d+(?:[,.]\d+)?\s*/\s*\d+(?:[,.]\d+)?", line)
            if len(ratios) == 2:
                comparisons[key] = {
                    "team1": " ".join(ratios[0].split()),
                    "team2": " ".join(ratios[1].split()),
                }
    if comparisons:
        h2h["comparisons"] = comparisons
    if h2h:
        result["head_to_head"] = h2h

    return result
