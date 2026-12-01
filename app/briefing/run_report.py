"""Persisted per-run report — the paper trail behind every brief.

One markdown file per briefing date (``data/reports/``, git-ignored: it
carries real headlines) recording what was collected, how clusters ranked,
what the brief covered and skipped, and everything the editorial review and
publication gates found. Reviewer findings live HERE and in run events —
never inside the published brief (review #5). The file exists so coverage
and verification claims can be audited without touching the database.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.briefing.review import ReviewOutcome
from app.briefing.validator import ValidationReport
from app.clustering.cluster import ClusterDraft
from app.domain.models import RankingSignals, SourceResult

logger = logging.getLogger(__name__)

_HEADLINE_WIDTH = 100


def _line(text: str) -> str:
    return text[:_HEADLINE_WIDTH]


def _source_section(
    results: Sequence[SourceResult], corpus_counts: Mapping[str, int] | None = None
) -> list[str]:
    lines = ["## Source health", ""]
    for r in sorted(results, key=lambda r: r.source_name):
        state = "OK" if r.ok else f"FAILED ({r.error_category.value if r.error_category else '?'})"
        note = f" — {r.safe_error_message}" if r.safe_error_message else ""
        # Reviewed (in corpus) vs collected are distinct counts — labeling
        # both "reviewed" produced review #7's 44-vs-71 header/footer clash.
        reviewed = (corpus_counts or {}).get(r.source_name)
        counts = f"{len(r.articles)} collected"
        if reviewed is not None:
            counts = f"{reviewed} reviewed ({len(r.articles)} collected)"
        lines.append(f"- **{r.source_name}**: {state}, {counts}{note}")
    return [*lines, ""]


def _factiva_section(factiva: Mapping[str, Any]) -> list[str]:
    editions = factiva.get("editions") or []
    if not editions:
        return []
    lines = ["## Factiva editions", ""]
    trace = factiva.get("auth_trace") or []
    if trace:
        lines.append("- Sign-in path: " + " -> ".join(str(s) for s in trace))
        lines.append("")
    for ed in editions:
        name = ed.get("display_name") or ed.get("publication_key", "?")
        lines.append(f"### {name}")
        lines.append(f"- Edition date: {ed.get('edition_date') or 'not found'}")
        if ed.get("collection_method") == "search":
            lines.append(f"- Collected via search: {ed.get('search_query') or 'no query'}")
        counts = ed.get("section_counts") or {}
        if counts:
            lines.append("- Per section: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
        lines.append(
            f"- Listings: {ed.get('listings_collected', 0)} "
            f"({ed.get('listings_after_dedupe', 0)} after dedupe), "
            f"selected {ed.get('articles_selected', 0)}, "
            f"extracted {ed.get('articles_extracted', 0)}"
        )
        if ed.get("safe_error"):
            lines.append(f"- Note: {ed['safe_error']}")
        for headline in (ed.get("sample_headlines") or [])[:5]:
            lines.append(f"  - · {_line(headline)}")
        excluded = ed.get("excluded_samples") or []
        if excluded:
            lines.append("- Top excluded:")
            for item in excluded:
                lines.append(f"  - x {_line(item)}")
        lines.append("")
    return lines


def _ranking_section(
    ranked: Sequence[tuple[ClusterDraft, RankingSignals, float]],
    covered: Sequence[int],
) -> list[str]:
    covered_set = set(covered)
    lines = ["## Cluster ranking", ""]
    for i, (cluster, signals, score) in enumerate(ranked):
        mark = "COVERED " if i in covered_set else "        "
        flags = []
        if signals.off_topic_penalty > 0:
            flags.append(f"off-topic {signals.off_topic_penalty:.2f}")
        if signals.section_priority >= 0.7:
            flags.append("priority")
        if cluster.heterogeneous:
            flags.append("heterogeneous")
        flag_text = f" [{', '.join(flags)}]" if flags else ""
        sources = ",".join(sorted(cluster.sources))
        lines.append(
            f"- {mark}#{i + 1:>2} {score:6.3f} ({sources}){flag_text} "
            f"{_line(cluster.canonical_title)}"
        )
    return [*lines, ""]


def _review_section(review: ReviewOutcome | None) -> list[str]:
    lines = ["## Editorial review", ""]
    if review is None:
        return [*lines, "- Not run (disabled or degraded mode).", ""]
    lines.append(f"- Publishable: {review.publishable}")
    lines.append(f"- Correction applied: {review.corrected}")
    if review.skipped_reason:
        lines.append(f"- Incomplete: {review.skipped_reason}")
    for name in review.unchecked_clusters:
        lines.append(f"- UNCONFIRMED cluster: {_line(name)}")
    f = review.findings
    if f is not None:
        for label, items in (
            ("Required correction", f.required_corrections),
            ("Unsupported claim", f.unsupported_claims),
            ("Citation issue", f.citation_issues),
            ("Attribution issue", f.publication_attribution_issues),
            ("Opinion labeling", f.opinion_labeling_issues),
            ("Repetition", f.repetition_issues),
            ("Uncertainty language", f.uncertainty_issues),
        ):
            for item in items:
                lines.append(f"- {label}: {item}")
        lines.append(f"- Clusters confirmed: {len(f.clusters_checked)}")
    return [*lines, ""]


def render_run_report(
    *,
    briefing_date: str,
    status: str,
    words: int,
    read_minutes: int,
    articles_reviewed: int,
    results: Sequence[SourceResult],
    ranked: Sequence[tuple[ClusterDraft, RankingSignals, float]],
    covered: Sequence[int],
    review: ReviewOutcome | None,
    validation: ValidationReport | None,
    publish_blockers: Sequence[str],
    factiva: Mapping[str, Any] | None = None,
    degraded: bool = False,
    degraded_reason: str = "",
    corpus_counts: Mapping[str, int] | None = None,
    quality_lines: Sequence[str] = (),
) -> str:
    lines = [
        f"# Run report — {briefing_date}",
        "",
        f"- Brief status: **{status}**",
        f"- Length: {words} words (~{read_minutes} min)",
        f"- Articles reviewed: {articles_reviewed}",
        f"- Clusters: {len(covered)} covered of {len(ranked)} ranked",
    ]
    if degraded:
        lines.append(f"- DEGRADED: {degraded_reason or 'LLM unavailable'}")
    lines.append("")
    lines += list(quality_lines)

    lines += _source_section(results, corpus_counts)
    if factiva:
        lines += _factiva_section(factiva)
    lines += _ranking_section(ranked, covered)

    lines += ["## Publication gates", ""]
    if publish_blockers:
        lines += [f"- BLOCKED: {b}" for b in publish_blockers]
    else:
        lines.append("- No blockers.")
    lines.append("")

    lines += _review_section(review)

    lines += ["## Citation validation", ""]
    if validation is None:
        lines.append("- Not run.")
    else:
        lines.append(
            f"- {'OK' if validation.ok else 'FAILED'} — {validation.checked_links} link(s) checked"
        )
        lines += [f"- Error: {e}" for e in validation.errors]
        lines += [f"- Warning: {w}" for w in validation.warnings]
    lines.append("")
    return "\n".join(lines)


def write_run_report(path: Path, content: str) -> bool:
    """Best-effort write: the report is diagnostics and must never sink a
    run, but a failure is logged loudly rather than swallowed silently."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return True
    except OSError as exc:
        logger.warning("could not write run report %s: %s", path, type(exc).__name__)
        return False
