"""Client public Forebet et extraction des informations de matchs."""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

import requests

logger = logging.getLogger(__name__)

FOREBET_BASE_URL = "https://www.forebet.com"
FOREBET_PAGE_URLS = (
    f"{FOREBET_BASE_URL}/en/football-predictions-from-yesterday",
    f"{FOREBET_BASE_URL}/en/football-tips-and-predictions-for-today",
    f"{FOREBET_BASE_URL}/en/football-tips-and-predictions-for-tomorrow",
)
FOREBET_GSV_URL = f"{FOREBET_BASE_URL}/gsv/"
FOREBET_LIVE_STREAM_URL = f"{FOREBET_BASE_URL}/glvs/"
FOREBET_CACHE_TTL_SEC = 300


@dataclass(eq=False)
class _Element:
    tag: str
    attrs: dict[str, str]
    parent: _Element | None = None
    children: list[_Element | str] = field(default_factory=list)


class _TreeParser(HTMLParser):
    _VOID_TAGS = {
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

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Element("document", {})
        self._stack = [self.root]

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        element = _Element(
            tag.casefold(),
            {key.casefold(): value or "" for key, value in attrs},
            parent=self._stack[-1],
        )
        self._stack[-1].children.append(element)
        if element.tag not in self._VOID_TAGS:
            self._stack.append(element)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        element = _Element(
            tag.casefold(),
            {key.casefold(): value or "" for key, value in attrs},
            parent=self._stack[-1],
        )
        self._stack[-1].children.append(element)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if self._stack[-1].tag not in {"script", "style"} and data:
            self._stack[-1].children.append(data)


def _walk(element: _Element) -> Iterator[_Element]:
    yield element
    for child in element.children:
        if isinstance(child, _Element):
            yield from _walk(child)


def _text(element: _Element | None) -> str:
    if element is None:
        return ""
    parts: list[str] = []
    for child in element.children:
        if isinstance(child, str):
            parts.append(child)
        else:
            parts.append(_text(child))
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def _classes(element: _Element) -> set[str]:
    return set(element.attrs.get("class", "").split())


def _find_all(
    element: _Element, predicate: Callable[[_Element], bool]
) -> list[_Element]:
    return [candidate for candidate in _walk(element) if predicate(candidate)]


def _first_class(element: _Element, class_name: str) -> _Element | None:
    return next(
        (candidate for candidate in _walk(element) if class_name in _classes(candidate)),
        None,
    )


def _score(value: str) -> tuple[int | None, int | None]:
    match = re.search(r"(?<!\d)(\d+)\s*[-:–]\s*(\d+)(?!\d)", value)
    if match is None:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    match = re.fullmatch(r"\s*\d+\s*", str(value or ""))
    return int(match.group(0)) if match else None


def _iter_forebet_sse_payloads(
    lines: Iterable[str | bytes],
) -> Iterator[dict[str, dict[str, Any]]]:
    data_lines: list[str] = []
    for raw_line in lines:
        line = (
            raw_line.decode("utf-8-sig")
            if isinstance(raw_line, bytes)
            else raw_line.lstrip("\ufeff")
        )
        if not line:
            if data_lines:
                payload_text = "\n".join(data_lines)
                data_lines = []
                try:
                    payload = json.loads(payload_text)
                except json.JSONDecodeError as exc:
                    raise ValueError("Un événement SSE Forebet contient un JSON invalide") from exc
                if not isinstance(payload, Mapping):
                    raise ValueError("Un événement SSE Forebet doit contenir un objet JSON")
                yield {
                    str(event_id): dict(score)
                    for event_id, score in payload.items()
                    if isinstance(score, Mapping)
                }
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())

    if data_lines:
        try:
            payload = json.loads("\n".join(data_lines))
        except json.JSONDecodeError as exc:
            raise ValueError("Un événement SSE Forebet contient un JSON invalide") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("Un événement SSE Forebet doit contenir un objet JSON")
        yield {
            str(event_id): dict(score)
            for event_id, score in payload.items()
            if isinstance(score, Mapping)
        }


def parse_forebet_sse(lines: Iterable[str | bytes]) -> dict[str, dict[str, Any]]:
    """Fusionne les instantanés de scores reçus dans les événements SSE Forebet."""
    scores: dict[str, dict[str, Any]] = {}
    for payload in _iter_forebet_sse_payloads(lines):
        scores.update(payload)
    return scores


def _is_true(value: Any) -> bool:
    return value is True or (
        isinstance(value, str) and value.strip().casefold() in {"1", "true", "yes"}
    )


def _competition(row: _Element) -> str:
    for element in _walk(row):
        onclick = element.attrs.get("onclick", "")
        match = re.search(
            r"getstag\s*\(\s*this\s*,\s*\d+\s*,\s*'[^']*'\s*,\s*'([^']*)'",
            onclick,
        )
        if match:
            return match.group(1).strip()
    short_tag = _first_class(row, "shortTag")
    return _text(short_tag)


def _team_name(row: _Element, class_name: str) -> str:
    team = _first_class(row, class_name)
    if team is None:
        return ""
    name = next(
        (
            element
            for element in _walk(team)
            if element.attrs.get("itemprop") == "name"
        ),
        None,
    )
    return _text(name or team)


def _recent_form(details: _Element | None) -> dict[str, dict[str, Any]]:
    if details is None:
        return {}
    form_block = _first_class(details, "prsb_frm")
    if form_block is None:
        return {}
    lines = _find_all(form_block, lambda element: "prsb_ln" in _classes(element))
    result: dict[str, dict[str, Any]] = {}
    for team, line in zip(("home", "away"), lines[:2]):
        outcomes: list[str] = []
        for element in _walk(line):
            classes = _classes(element)
            if "prsb_bx" not in classes:
                continue
            outcome = next(
                (
                    label[-1].upper()
                    for label in classes
                    if label in {"prsb_w", "prsb_d", "prsb_l"}
                ),
                None,
            )
            if outcome:
                outcomes.append(outcome)
        position = _first_class(line, "prsb_ps")
        result[team] = {
            "results": outcomes,
            "position": _text(position) or None,
        }
    return result


def _associated_details(row: _Element) -> _Element | None:
    parent = row.parent
    if parent is None:
        return None
    siblings = parent.children
    try:
        index = siblings.index(row)
    except ValueError:
        return None
    for sibling in siblings[index + 1 :]:
        if not isinstance(sibling, _Element):
            continue
        classes = _classes(sibling)
        if "rcnt" in classes:
            return None
        if "prsb_det" in classes:
            return sibling
    return None


def _status(minute: str, running: Any) -> str:
    label = minute.strip().casefold().replace(".", "")
    if label in {"ft", "aet", "ap", "final", "finished", "ft aet", "ft pen", "pen"}:
        return "FINISHED"
    if _is_true(running):
        return "LIVE"
    if label in {"ht", "live", "1st", "2nd", "1h", "2h"} or re.fullmatch(
        r"\d{1,2}(?:\+\d{1,2})?\s*['′]?", label
    ):
        return "LIVE"
    return "PRE-MATCH"


def parse_forebet_matches(
    html: str, gsv_payload: Any = None
) -> list[dict[str, Any]]:
    """Parse les lignes de matchs Forebet et leur associe les scores de /gsv/."""
    if not isinstance(html, str):
        raise TypeError("Le contenu Forebet doit être du texte HTML")
    parser = _TreeParser()
    parser.feed(html)

    gsv = gsv_payload if isinstance(gsv_payload, Mapping) else {}
    events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    rows = _find_all(
        parser.root,
        lambda element: element.tag == "div" and "rcnt" in _classes(element),
    )
    for row in rows:
        forebet_id = next(
            (
                element.attrs.get("id", "").strip()
                for element in _walk(row)
                if element.attrs.get("id", "").strip().isdigit()
            ),
            "",
        )
        team1 = _team_name(row, "homeTeam")
        team2 = _team_name(row, "awayTeam")
        if not forebet_id or forebet_id in seen_ids or not team1 or not team2:
            continue
        seen_ids.add(forebet_id)

        live_data = gsv.get(forebet_id)
        if not isinstance(live_data, Mapping):
            live_data = {}
        minute_element = _first_class(row, "lmin_td")
        minute = str(live_data.get("minute") or _text(minute_element)).strip()
        if minute.casefold().replace(".", "") in {
            "postp",
            "canc",
            "canceled",
            "cancelled",
            "aban",
            "abandoned",
        }:
            continue

        score_element = _first_class(row, "l_scr")
        html_score1, html_score2 = _score(_text(score_element))
        score1 = _integer(live_data.get("host_sc"))
        score2 = _integer(live_data.get("guest_sc"))
        if score1 is None:
            score1 = html_score1
        if score2 is None:
            score2 = html_score2

        half_element = _first_class(row, "ht_scr")
        html_half1, html_half2 = _score(_text(half_element))
        half1 = _integer(live_data.get("ht_home"))
        half2 = _integer(live_data.get("ht_away"))
        if half1 is None:
            half1 = html_half1
        if half2 is None:
            half2 = html_half2

        time_element = next(
            (element for element in _walk(row) if element.tag == "time"), None
        )
        kickoff_element = _first_class(row, "date_bah")
        kickoff = _text(kickoff_element)
        start_date = (
            time_element.attrs.get("datetime", "").strip()
            if time_element is not None
            else ""
        )
        details = _associated_details(row)
        probability_container = _first_class(row, "fprc")
        probability_values = (
            [
                _integer(_text(element))
                for element in _find_all(
                    probability_container,
                    lambda element: element.tag == "span",
                )
            ]
            if probability_container is not None
            else []
        )
        probabilities = (
            {
                "home": probability_values[0],
                "draw": probability_values[1],
                "away": probability_values[2],
            }
            if len(probability_values) >= 3
            and all(value is not None for value in probability_values[:3])
            else {}
        )
        prediction = _text(_first_class(row, "forepr")) or None
        predicted_score_text = _text(_first_class(row, "scrmobpred")) or _text(
            _first_class(row, "ex_sc")
        )
        predicted_score1, predicted_score2 = _score(predicted_score_text)
        predicted_score = (
            f"{predicted_score1}-{predicted_score2}"
            if predicted_score1 is not None and predicted_score2 is not None
            else None
        )
        average_goals = _text(_first_class(row, "avg_sc"))
        try:
            average_goals_value = float(average_goals)
        except ValueError:
            average_goals_value = None
        trend = _text(_first_class(details, "prsb_tx")) or None

        events.append(
            {
                "event_id": f"forebet:{forebet_id}",
                "forebet_id": forebet_id,
                "competition": _competition(row),
                "team1": team1,
                "team2": team2,
                "start_ts": None,
                "kickoff_date": start_date or None,
                "kickoff": kickoff or None,
                "status": _status(minute, live_data.get("running")),
                "score1": score1,
                "score2": score2,
                "half_time_score1": half1,
                "half_time_score2": half2,
                "forebet": {
                    "probabilities_pct": probabilities,
                    "prediction": prediction,
                    "predicted_score": predicted_score,
                    "average_goals": average_goals_value,
                    "recent_form": _recent_form(details),
                    "trend": trend,
                },
            }
        )
    return events


class ForebetClient:
    """Charge les pages publiques Forebet sans cookie ni automatisation de challenge."""

    def __init__(
        self,
        timeout_seconds: float = 15.0,
        cache_ttl_seconds: float = FOREBET_CACHE_TTL_SEC,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._cache_ttl_seconds = cache_ttl_seconds
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "text/html,application/json",
                "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
                "Referer": f"{FOREBET_BASE_URL}/en/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            }
        )
        self._cache_until = 0.0
        self._cached_events: list[dict[str, Any]] = []

    def _fetch_live_scores(self) -> dict[str, dict[str, Any]]:
        try:
            with self._session.get(
                FOREBET_LIVE_STREAM_URL,
                headers={
                    "Accept": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                },
                stream=True,
                timeout=(self._timeout_seconds, 4),
            ) as response:
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "")
                if content_type and not content_type.casefold().startswith(
                    "text/event-stream"
                ):
                    raise ValueError(
                        "Forebet /glvs/ n’a pas renvoyé un flux text/event-stream"
                    )
                return next(
                    _iter_forebet_sse_payloads(
                        response.iter_lines(decode_unicode=True)
                    ),
                    {},
                )
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Flux de scores Forebet /glvs/ indisponible : %s", exc)
            return {}

    def fetch_matches(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if now < self._cache_until:
            return copy.deepcopy(self._cached_events)

        gsv_payload: Any = self._fetch_live_scores()
        if not gsv_payload:
            try:
                response = self._session.get(
                    FOREBET_GSV_URL, timeout=self._timeout_seconds
                )
                response.raise_for_status()
                gsv_payload = response.json()
            except (requests.RequestException, ValueError) as exc:
                logger.warning(
                    "Données de scores Forebet /gsv/ indisponibles : %s", exc
                )

        events_by_id: dict[str, dict[str, Any]] = {}
        successful_pages = 0
        last_error: requests.RequestException | None = None
        for url in FOREBET_PAGE_URLS:
            try:
                response = self._session.get(url, timeout=self._timeout_seconds)
                response.raise_for_status()
            except requests.RequestException as exc:
                last_error = exc
                logger.warning("Page Forebet indisponible (%s) : %s", url, exc)
                continue

            page_html = response.text
            if "challenge-platform" in page_html.casefold() or "just a moment" in page_html.casefold():
                logger.warning("Forebet a renvoyé une page de vérification pour %s", url)
                continue
            successful_pages += 1
            for event in parse_forebet_matches(page_html, gsv_payload):
                events_by_id[event["event_id"]] = event

        if not successful_pages:
            if last_error is not None:
                raise last_error
            raise RuntimeError("Forebet n’a fourni aucune page de matchs exploitable")

        self._cached_events = list(events_by_id.values())
        self._cache_until = time.monotonic() + self._cache_ttl_seconds
        return copy.deepcopy(self._cached_events)
