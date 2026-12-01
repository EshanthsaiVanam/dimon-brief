"""Final editorial review — structured findings, not a free rewrite.

The reviewer receives the composed brief plus the structured cluster records
and returns findings (EditorialReviewModel). The brief then runs a bounded
loop: review -> narrow correction -> deterministic validation -> review
AGAIN, until the reviewer passes it or the round limit is reached. A
correction is never published on validation alone (2026-10-01: one was, and
a correction that failed validation ended the day with no reason recorded
and no second attempt). Rejected corrections are retried with the
validator's reasons; corrections may only cite approved article URLs. No
unlimited loops, no new facts.

The review is a publication REQUIREMENT, not an optional pass: a brief whose
review was skipped, failed, or did not confirm every covered cluster is never
publishable (review #5 shipped six unreviewed clusters — including a
number-role error the review exists to catch — because the records block was
silently truncated and the gate treated a missing review as a pass).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.briefing.composer import ClusterBundle
from app.briefing.validator import ValidationReport
from app.domain.models import EditorialCorrectionModel, EditorialReviewModel
from app.llm.base import LLMProvider
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.summarization import prompts
from app.summarization.batch import route_and_date

logger = logging.getLogger(__name__)

MAX_BRIEF_CHARS = 60_000
# Correction rounds before the brief is left as a draft. Each round is one
# correction plus (when it validates) one re-review, ~5 minutes of Claude.
DEFAULT_MAX_ROUNDS = 3
# Correction attempts spent on deterministic grounding issues before the
# first review (they do not count against max_rounds).
GROUNDING_PASSES = 2
# Per-RECORD base budget. Records are trimmed individually and NEVER
# dropped: a record missing from the reviewer's input disables every
# fidelity check for that cluster, invisibly (the review-#5 regression).
# Budgets SCALE with cluster size: review #7's 14-member cluster was
# clipped to the same budget as a 1-article cluster, its figures became
# unverifiable, and the correction pass stripped them all.
#
# PARITY RULE: the reviewer must see at least what the writer saw. The
# narrative story blocks carry the FULL what_happened/whats_new; run 16's
# reviewer, working from records clipped at 1,200 chars, flagged facts the
# writer legitimately took from the clipped-away tail as "unsupported"
# ("the supplied text cuts off before this point") and rejected the draft.
MAX_RECORD_CHARS = 5_000
# When the serialized records exceed this, the review runs in batches so each
# call still receives complete, well-formed records for its clusters. High
# enough that a normal day fits ONE call: run 20 split 13 records across two
# batches and each batch's reviewer flagged the OTHER batch's legitimately
# sourced paragraphs as "fabricated — not in any record", and the correction
# deleted them. Multi-batch calls also carry a manifest of the other
# batches' records for exactly this reason.
MAX_RECORDS_BLOCK_CHARS = 100_000


def _record_budget(n_articles: int) -> int:
    return min(12_000, MAX_RECORD_CHARS + 500 * max(0, n_articles - 3))


def _what_happened_clip(n_articles: int) -> int:
    # Covers real synthesis outputs whole; the clip is a runaway guard, not
    # a working truncation.
    return min(4_500, 3_000 + 150 * max(0, n_articles - 3))


@dataclass
class ReviewOutcome:
    markdown: str
    findings: EditorialReviewModel | None
    corrected: bool
    publishable: bool
    skipped_reason: str = ""
    # Covered clusters the reviewer did not confirm checking ("R3: headline").
    # Non-empty means the review is incomplete and the brief must not publish.
    unchecked_clusters: list[str] = field(default_factory=list)
    # Correction rounds attempted, and every deterministic-validation reason a
    # correction was rejected for (recorded so a failed loop explains itself).
    rounds: int = 0
    validation_failures: list[str] = field(default_factory=list)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _bundle_record(record_id: str, bundle: ClusterBundle) -> dict[str, object]:
    """One complete, individually budgeted record. Trimming happens inside
    fields (facts shortened, lists capped) — the record itself always ships,
    and its budget grows with the cluster it must substantiate."""
    syn = bundle.synthesis
    n_articles = len(bundle.cluster.articles)
    # Dated ground truth for the session and stale-event checks: without
    # these the reviewer's date rules had nothing to check against
    # (review #7: a January conviction ran as Monday's news, unflagged).
    article_dates = [f"{a.source_name} ({route_and_date(a)})" for a in bundle.cluster.articles[:8]]
    event_dates = [
        f"{a.source_name}: {s.event_date}"
        for a in bundle.cluster.articles[:8]
        if (s := bundle.summaries.get(a.url)) is not None and s.event_date
    ]
    record: dict[str, object] = {
        "record_id": record_id,
        "headline": syn.neutral_headline,
        "publications": sorted(bundle.cluster.sources),
        "article_dates": article_dates,
        "event_dates": event_dates,
        "what_happened": _clip(syn.what_happened, _what_happened_clip(n_articles)),
        "whats_new": _clip(syn.whats_new, 1_200),
        "unique_facts": [_clip(f, 300) for f in syn.unique_facts[: max(12, n_articles * 2)]],
        "article_urls": [a.canonical_url or a.url for a in bundle.cluster.articles],
        "opinion_articles": [
            a.canonical_url or a.url
            for a in bundle.cluster.articles
            if a.article_type.value in ("opinion", "editorial")
        ],
    }
    # PARITY: the writer's story block also carries WHY IT MATTERS, FRAMING
    # and UNCERTAIN. Without them the reviewer flagged facts drawn from those
    # fields as fabricated and the correction loop deleted real reporting
    # (2026-10-01: a 2027 disarmament pledge, a dropped Powell inquiry, the
    # WSJ's "foiled attack" framing). They ship whole, outside the budget.
    writer_fields = {
        "why_it_matters": _clip(syn.why_it_matters, 2_000),
        "framing": _clip(
            " ".join(x for x in (syn.emphasis_differences, syn.framing_differences) if x),
            2_500,
        ),
        "uncertainties": _clip(syn.uncertainties, 2_000),
    }
    record.update({key: value for key, value in writer_fields.items() if value})
    budget = _record_budget(n_articles) + len(json.dumps(writer_fields, ensure_ascii=False))
    while len(json.dumps(record, ensure_ascii=False)) > budget:
        facts = record["unique_facts"]
        # Never below the three unique facts the writer is shown.
        if isinstance(facts, list) and len(facts) > 3:
            facts.pop()
            continue
        # Last resort only — never blind the reviewer to the record's core.
        record["what_happened"] = _clip(str(record["what_happened"]), 1_500)
        break
    return record


def _record_batches(
    bundles: list[ClusterBundle],
) -> list[list[tuple[str, ClusterBundle]]]:
    """Split (record_id, bundle) pairs into batches whose serialized records
    fit MAX_RECORDS_BLOCK_CHARS. Every bundle lands in exactly one batch."""
    batches: list[list[tuple[str, ClusterBundle]]] = []
    current: list[tuple[str, ClusterBundle]] = []
    current_size = 0
    for i, bundle in enumerate(bundles):
        record_id = f"R{i + 1}"
        size = len(json.dumps(_bundle_record(record_id, bundle), ensure_ascii=False))
        if current and current_size + size > MAX_RECORDS_BLOCK_CHARS:
            batches.append(current)
            current = []
            current_size = 0
        current.append((record_id, bundle))
        current_size += size
    if current:
        batches.append(current)
    return batches


def _merge_findings(parts: list[EditorialReviewModel]) -> EditorialReviewModel:
    merged = EditorialReviewModel(publishable=all(p.publishable for p in parts))
    for p in parts:
        merged.unsupported_claims += p.unsupported_claims
        merged.citation_issues += p.citation_issues
        merged.opinion_labeling_issues += p.opinion_labeling_issues
        merged.publication_attribution_issues += p.publication_attribution_issues
        merged.repetition_issues += p.repetition_issues
        merged.uncertainty_issues += p.uncertainty_issues
        merged.required_corrections += p.required_corrections
        merged.clusters_checked += p.clusters_checked
    return merged


def _other_records_manifest(
    batches: list[list[tuple[str, ClusterBundle]]], current_index: int
) -> str:
    """Compact manifest of the records reviewed in PARALLEL calls, so a
    batch's reviewer never mistakes their content for fabrication (run 20:
    two legitimately sourced paragraphs were deleted this way)."""
    entries = []
    for i, batch in enumerate(batches):
        if i == current_index:
            continue
        for rid, bundle in batch:
            entries.append(
                {
                    "record_id": rid,
                    "headline": bundle.synthesis.neutral_headline,
                    "publications": sorted(bundle.cluster.sources),
                    "article_urls": [a.canonical_url or a.url for a in bundle.cluster.articles],
                }
            )
    if not entries:
        return "(none — you hold every record for this edition)"
    return json.dumps(entries, ensure_ascii=False)


async def _review_batch(
    markdown: str,
    brief_hash: str,
    batches: list[list[tuple[str, ClusterBundle]]],
    batch_index: int,
    provider: LLMProvider,
    session: Session | None,
) -> EditorialReviewModel:
    batch = batches[batch_index]
    records = json.dumps([_bundle_record(rid, b) for rid, b in batch], ensure_ascii=False)
    other_records = _other_records_manifest(batches, batch_index)
    review_model = provider.model_for("editorial_review")
    records_hash = hashlib.sha256((records + other_records).encode("utf-8")).hexdigest()[:16]
    cache_key = make_cache_key(
        f"{brief_hash}:{records_hash}",
        "editorial_review",
        review_model,
        prompts.EDITORIAL_REVIEW_VERSION,
    )
    if session is not None:
        cached = cache_get(session, cache_key, EditorialReviewModel)
        if cached is not None:
            provider.tracker.record_cache_hit()
            return cached
    findings = await provider.complete_structured(
        EditorialReviewModel,
        prompts.EDITORIAL_REVIEW_SYSTEM,
        prompts.EDITORIAL_REVIEW_PROMPT.format(
            records=records, other_records=other_records, brief=markdown[:MAX_BRIEF_CHARS]
        ),
        max_tokens=1500,
        model=review_model,
    )
    if session is not None:
        cache_put(
            session,
            cache_key,
            findings,
            model=review_model,
            task_type="editorial_review",
            prompt_version=prompts.EDITORIAL_REVIEW_VERSION,
        )
    return findings


async def _review_all(
    markdown: str,
    batches: list[list[tuple[str, ClusterBundle]]],
    provider: LLMProvider,
    session: Session | None,
) -> EditorialReviewModel:
    brief_hash = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    parts = [
        await _review_batch(markdown, brief_hash, batches, i, provider, session)
        for i in range(len(batches))
    ]
    return _merge_findings(parts)


def _unchecked(
    findings: EditorialReviewModel, batches: list[list[tuple[str, ClusterBundle]]]
) -> list[str]:
    """Covered clusters the reviewer did not confirm, whatever its prose says."""
    checked = {c.strip().upper() for c in findings.clusters_checked}
    return [
        f"{rid}: {bundle.synthesis.neutral_headline[:80]}"
        for batch in batches
        for rid, bundle in batch
        if rid.upper() not in checked
    ]


def _approved_links(batches: list[list[tuple[str, ClusterBundle]]]) -> str:
    """Every citable URL, per record — a correction that must re-point a
    citation picks from these instead of guessing (2026-10-01)."""
    entries = []
    for batch in batches:
        for rid, bundle in batch:
            urls: list[str] = []
            for article in bundle.cluster.articles:
                for url in (article.url, article.canonical_url):
                    if url and url not in urls:
                        urls.append(url)
            entries.append(
                {
                    "record_id": rid,
                    "headline": bundle.synthesis.neutral_headline,
                    "article_urls": urls,
                }
            )
    return json.dumps(entries, ensure_ascii=False)


Grounding = Callable[[str], list[str]]


async def _correct(
    markdown: str,
    corrections: list[str],
    approved_links: str,
    feedback: list[str],
    provider: LLMProvider,
    strict: bool = False,
    session: Session | None = None,
) -> str | None:
    """One narrow correction. None when the call failed or returned nothing.

    ``strict`` asks for flagged claims to be removed, not rewritten: a
    rewrite can introduce a new error, a deletion cannot.
    """
    listed = "\n".join(f"- {c}" for c in corrections[:12])
    if strict:
        listed += prompts.EDITORIAL_CORRECTION_STRICT
    validation_feedback = (
        prompts.EDITORIAL_CORRECTION_FEEDBACK.format(
            reasons="\n".join(f"- {reason}" for reason in feedback)
        )
        if feedback
        else ""
    )
    prompt = prompts.EDITORIAL_CORRECTION_PROMPT.format(
        corrections=listed,
        approved_links=approved_links,
        validation_feedback=validation_feedback,
        brief=markdown[:MAX_BRIEF_CHARS],
    )
    model = provider.model_for("editorial_correction")
    # Cached like every other Claude step: a rerun of an unchanged day must
    # make zero calls, and a resumed run must not re-pay for corrections.
    cache_key = make_cache_key(
        hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "editorial_correction",
        model,
        prompts.EDITORIAL_CORRECTION_VERSION,
    )
    if session is not None:
        cached = cache_get(session, cache_key, EditorialCorrectionModel)
        if cached is not None:
            provider.tracker.record_cache_hit()
            return cached.corrected_markdown.strip() or None
    try:
        correction = await provider.complete_structured(
            EditorialCorrectionModel,
            prompts.EDITORIAL_CORRECTION_SYSTEM,
            prompt,
            max_tokens=8000,
            model=model,
        )
    except Exception as exc:
        logger.warning("editorial correction failed: %s", type(exc).__name__)
        return None
    if session is not None:
        cache_put(
            session,
            cache_key,
            correction,
            model=model,
            task_type="editorial_correction",
            prompt_version=prompts.EDITORIAL_CORRECTION_VERSION,
        )
    return correction.corrected_markdown.strip() or None


def _rejections(
    candidate: str,
    current: str,
    validator: Callable[[str], ValidationReport],
    grounding: Grounding | None,
) -> list[str]:
    """Why a correction may not replace the current brief ([] = accept).

    It must pass deterministic validation (no invented links, reviewer
    disclaimers — review #5's laundering) and add no ungrounded specifics.
    """
    reasons = list(validator(candidate).errors[:6])
    if grounding is not None:
        before = set(grounding(current))
        reasons += [f"introduced: {issue}" for issue in grounding(candidate) if issue not in before]
    return reasons[:8]


async def _ground_before_review(
    markdown: str,
    approved_links: str,
    provider: LLMProvider,
    validator: Callable[[str], ValidationReport],
    grounding: Grounding,
    failures: list[str],
    session: Session | None,
) -> tuple[str, bool]:
    """Fix invented figures/quotes before the reviewer spends a pass on them."""
    current, corrected = markdown, False
    feedback: list[str] = []
    for _ in range(GROUNDING_PASSES):
        issues = grounding(current)
        if not issues:
            break
        logger.info(
            "grounding: %d ungrounded specific(s) before review: %s",
            len(issues),
            " | ".join(issue[:140] for issue in issues[:5]),
        )
        candidate = await _correct(
            current, issues, approved_links, feedback, provider, session=session
        )
        if candidate is None or candidate == current.strip():
            break  # nothing changed: another identical call cannot help
        feedback = _rejections(candidate, current, validator, grounding)
        if feedback:
            failures.extend(feedback)
            continue
        current, corrected = candidate, True
    return current, corrected


def _unavailable(
    markdown: str,
    exc: Exception,
    corrected: bool = False,
    rounds: int = 0,
    failures: list[str] | None = None,
) -> ReviewOutcome:
    # A skipped or failed review means an UNREVIEWED brief: it may still be
    # delivered, but only as DRAFT_REVIEW_REQUIRED, never published (review
    # #5: "review unavailable" used to pass as publishable).
    logger.warning("editorial review unavailable: %s", type(exc).__name__)
    return ReviewOutcome(
        markdown=markdown,
        findings=None,
        corrected=corrected,
        publishable=False,
        skipped_reason=f"review unavailable: {type(exc).__name__}",
        rounds=rounds,
        validation_failures=list(failures or []),
    )


async def run_editorial_review(
    markdown: str,
    bundles: list[ClusterBundle],
    provider: LLMProvider,
    validator: Callable[[str], ValidationReport],
    session: Session | None = None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    grounding: Grounding | None = None,
) -> ReviewOutcome:
    """ground -> review -> correct -> validate -> review again, until the
    reviewer passes the brief or ``max_rounds`` corrections have been tried."""
    batches = _record_batches(bundles)
    approved_links = _approved_links(batches)
    failures: list[str] = []
    feedback: list[str] = []
    current, corrected, rounds = markdown, False, 0
    if grounding is not None:
        current, corrected = await _ground_before_review(
            markdown, approved_links, provider, validator, grounding, failures, session
        )
    try:
        findings = await _review_all(current, batches, provider, session)
    except Exception as exc:
        return _unavailable(current, exc)

    while True:
        unchecked = _unchecked(findings, batches)
        if unchecked:
            logger.warning(
                "editorial review did not confirm %d of %d covered clusters",
                len(unchecked),
                len(bundles),
            )
            return ReviewOutcome(
                markdown=current,
                findings=findings,
                corrected=corrected,
                publishable=False,
                skipped_reason=f"review did not confirm {len(unchecked)} cluster(s)",
                unchecked_clusters=unchecked,
                rounds=rounds,
                validation_failures=failures,
            )
        if findings.publishable or not findings.required_corrections or rounds >= max_rounds:
            if not findings.publishable and rounds >= max_rounds:
                logger.warning(
                    "editorial review still rejects the brief after %d correction round(s)",
                    rounds,
                )
            return ReviewOutcome(
                markdown=current,
                findings=findings,
                corrected=corrected,
                publishable=findings.publishable,
                rounds=rounds,
                validation_failures=failures,
            )

        rounds += 1
        corrections = list(findings.required_corrections) + (
            grounding(current) if grounding is not None else []
        )
        # Round 1 rewrites; later rounds REMOVE what is still flagged, so the
        # loop converges instead of trading one small error for another.
        candidate = await _correct(
            current,
            corrections,
            approved_links,
            feedback,
            provider,
            strict=rounds > 1,
            session=session,
        )
        if candidate is None:
            continue
        rejected = _rejections(candidate, current, validator, grounding)
        if rejected:
            feedback = rejected
            failures.extend(feedback)
            logger.warning(
                "correction round %d failed validation; retrying with the reasons: %s",
                rounds,
                "; ".join(reason[:160] for reason in feedback),
            )
            continue
        current, corrected, feedback = candidate, True, []
        logger.info("correction round %d validated; reviewing the corrected brief", rounds)
        try:
            findings = await _review_all(current, batches, provider, session)
        except Exception as exc:
            return _unavailable(current, exc, corrected=True, rounds=rounds, failures=failures)
