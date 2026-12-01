"""Per-brief quality scorecard: the same numbers every run, checked against
agreed thresholds (user, 2026-10-01: 3,200-3,800 words, 8-12 stories, every
paper cited at least twice, at most 2 review rounds).

Pure computation plus small file helpers. The scorecard is stored as JSON
next to the run report (no database migration) and appended to a history
file the dashboard trends and the watchdog alerts on.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Code-written sections: links there are not the writer's citations.
_MACHINE_SECTIONS = ("## ALSO ON THE FRONT AND BUSINESS PAGES", "## SOURCE HEALTH")
_LINK = re.compile(r"\]\((https?://[^)\s]+)\)")
HISTORY_FILE = "quality-history.jsonl"


@dataclass(frozen=True)
class QualityThresholds:
    min_words: int = 3200
    max_words: int = 3800
    min_stories: int = 8
    max_stories: int = 12
    min_citations_per_source: int = 2
    max_review_rounds: int = 2


@dataclass(frozen=True)
class Scorecard:
    briefing_date: str
    status: str
    words: int
    stories_covered: int
    citations_per_source: dict[str, int]
    grounding_flags: int
    review_rounds: int
    published: bool
    duration_seconds: float | None
    breaches: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def writer_citations(markdown: str, url_sources: Mapping[str, str]) -> dict[str, int]:
    """Citations per source in the model-written part of the brief."""
    cut = len(markdown)
    for heading in _MACHINE_SECTIONS:
        index = markdown.find(heading)
        if index != -1:
            cut = min(cut, index)
    counts: dict[str, int] = {}
    for url in _LINK.findall(markdown[:cut]):
        source = url_sources.get(url)
        if source:
            counts[source] = counts.get(source, 0) + 1
    return counts


def _breaches(card: Scorecard, sources: list[str], limits: QualityThresholds) -> list[str]:
    out: list[str] = []
    if not card.published:
        out.append(f"brief not published ({card.status})")
    if card.words < limits.min_words:
        out.append(f"{card.words} words, below the {limits.min_words} minimum")
    if card.words > limits.max_words:
        out.append(f"{card.words} words, above the {limits.max_words} maximum")
    if card.stories_covered < limits.min_stories:
        out.append(f"{card.stories_covered} stories, below the {limits.min_stories} minimum")
    if card.stories_covered > limits.max_stories:
        out.append(f"{card.stories_covered} stories, above the {limits.max_stories} maximum")
    for source in sources:
        cited = card.citations_per_source.get(source, 0)
        if cited < limits.min_citations_per_source:
            out.append(f"{source} cited {cited} time(s), below {limits.min_citations_per_source}")
    if card.review_rounds > limits.max_review_rounds:
        out.append(
            f"{card.review_rounds} review rounds, above the {limits.max_review_rounds} maximum"
        )
    if card.grounding_flags:
        out.append(f"{card.grounding_flags} ungrounded specific(s) left in the brief")
    return out


def compute_scorecard(
    *,
    briefing_date: str,
    status: str,
    markdown: str,
    words: int,
    stories_covered: int,
    sources: list[str],
    url_sources: Mapping[str, str],
    review_rounds: int,
    grounding_flags: int,
    duration_seconds: float | None,
    thresholds: QualityThresholds | None = None,
) -> Scorecard:
    """Score one brief. ``sources`` are the papers that delivered articles —
    only they are held to the per-source citation floor."""
    limits = thresholds or QualityThresholds()
    card = Scorecard(
        briefing_date=briefing_date,
        status=status,
        words=words,
        stories_covered=stories_covered,
        citations_per_source=writer_citations(markdown, url_sources),
        grounding_flags=grounding_flags,
        review_rounds=review_rounds,
        published=status.startswith("PUBLISHED"),
        duration_seconds=None if duration_seconds is None else round(duration_seconds, 1),
    )
    return Scorecard(**{**asdict(card), "breaches": _breaches(card, sorted(sources), limits)})


def render_section(card: Scorecard) -> list[str]:
    """Run-report lines."""
    lines = ["## Quality scorecard", ""]
    lines.append(f"- Words: {card.words}")
    lines.append(f"- Stories covered: {card.stories_covered}")
    cites = ", ".join(f"{k} {v}" for k, v in sorted(card.citations_per_source.items()))
    lines.append(f"- Citations per paper: {cites or 'none'}")
    lines.append(f"- Review rounds: {card.review_rounds}")
    lines.append(f"- Ungrounded specifics left: {card.grounding_flags}")
    if card.duration_seconds is not None:
        lines.append(f"- Run time: {card.duration_seconds / 60:.0f} min")
    if card.breaches:
        lines += [f"- OUT OF RANGE: {b}" for b in card.breaches]
    else:
        lines.append("- All within range.")
    lines.append("")
    return lines


def save_scorecard(reports_dir: Path, card: Scorecard) -> None:
    """Today's file (overwritten on rerun) + one history line per save.

    Best-effort: diagnostics must never sink a run.
    """
    try:
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / f"quality-{card.briefing_date}.json").write_text(
            card.to_json(), encoding="utf-8"
        )
        with (reports_dir / HISTORY_FILE).open("a", encoding="utf-8") as fh:
            fh.write(card.to_json() + "\n")
    except OSError as exc:
        logger.warning("could not save quality scorecard: %s", type(exc).__name__)


def load_scorecard(reports_dir: Path, briefing_date: str) -> Scorecard | None:
    path = reports_dir / f"quality-{briefing_date}.json"
    try:
        return Scorecard(**json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def load_history(reports_dir: Path, limit: int = 60) -> list[dict[str, Any]]:
    """Latest scorecard per date, newest first (reruns keep the last line)."""
    path = reports_dir / HISTORY_FILE
    by_date: dict[str, dict[str, Any]] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                with_date = json.loads(line)
                by_date[str(with_date.get("briefing_date", ""))] = with_date
    except (OSError, ValueError):
        return []
    return [by_date[d] for d in sorted(by_date, reverse=True)[:limit]]
