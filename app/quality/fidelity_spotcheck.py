"""Sampled Claude spot-check of cluster syntheses (see app/quality/fidelity.py).

One cached call over the top-ranked clusters: are the syntheses' statements
supported by the article summaries they were written from? Findings are
returned as flags; acting on them is the orchestrator's job.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.briefing.composer import ClusterBundle
from app.llm.base import LLMProvider
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.quality.fidelity_matching import FidelityFlag, summary_for

logger = logging.getLogger(__name__)

# Clusters the Claude spot-check samples per run (top-ranked first).
DEFAULT_LLM_SAMPLE = 3

FIDELITY_TASK = "synthesis_fidelity"
FIDELITY_PROMPT_VERSION = "fidelity-v1"
# Fidelity checking is review work: it runs on the review model.
_MODEL_TASK = "editorial_review"
_MAX_RECORD_FIELD_CHARS = 2_500

FIDELITY_SYSTEM = (
    "You are a meticulous fact-checker for a daily news briefing. Another model "
    "wrote a SYNTHESIS of each story from per-article summaries. You compare each "
    "synthesis against that story's own ARTICLE EVIDENCE and report statements the "
    "evidence does not support. You never add facts and never rewrite anything."
)

FIDELITY_PROMPT = """Each RECORD below holds one story: the SYNTHESIS to check and the
ARTICLE EVIDENCE (per-article summaries and key facts) it was written from.

Check every statement in a record's synthesis against THAT record's evidence only.
A statement is UNSUPPORTED when a specific in it - a figure, date, name, quotation,
attribution, or causal claim - appears nowhere in the record's evidence, or
contradicts it. Faithful paraphrase, a combination of several evidence facts, and
context the evidence itself states are SUPPORTED. Do not flag wording differences.
When in doubt, treat the statement as SUPPORTED: a false alarm removes true
reporting from the brief.

Return one entry in records_checked for EVERY RECORD_ID:
- record_id: the RECORD_ID.
- unsupported_unique_fact_numbers: the numbers of the UNIQUE FACTS (as listed)
  that are unsupported; empty when all are supported.
- unsupported_statements: short verbatim excerpts (under 25 words each) of any
  other unsupported statements in the synthesis; empty when there are none.

RECORDS:
{records}
"""


class FidelityRecordVerdict(BaseModel):
    record_id: str
    unsupported_unique_fact_numbers: list[int] = Field(default_factory=list)
    unsupported_statements: list[str] = Field(default_factory=list)


class FidelitySpotCheckModel(BaseModel):
    records_checked: list[FidelityRecordVerdict] = Field(default_factory=list)


@dataclass(frozen=True)
class SpotCheckResult:
    sampled: tuple[str, ...] = ()
    # Bundle index (rank order) -> the spot-check's flags for that cluster.
    flags: dict[int, tuple[FidelityFlag, ...]] = field(default_factory=dict)
    unconfirmed: tuple[str, ...] = ()
    from_cache: bool = False
    error: str = ""


def _clip(text: str, limit: int = _MAX_RECORD_FIELD_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _record_block(record_id: str, bundle: ClusterBundle) -> str:
    """Synthesis plus summaries only — article bodies are never sent."""
    syn = bundle.synthesis
    framing = " ".join(x for x in (syn.emphasis_differences, syn.framing_differences) if x)
    lines = [
        f"=== RECORD_ID: {record_id} ===",
        f"STORY: {syn.neutral_headline}",
        "SYNTHESIS:",
        f"  What happened: {_clip(syn.what_happened)}",
        f"  Why it matters: {_clip(syn.why_it_matters)}",
        f"  What's new: {_clip(syn.whats_new) or '(none)'}",
        f"  Framing: {_clip(framing) or '(none)'}",
        f"  Uncertainties: {_clip(syn.uncertainties) or '(none)'}",
        "  UNIQUE FACTS:",
    ]
    lines += [f"    {n}. {_clip(fact, 400)}" for n, fact in enumerate(syn.unique_facts, 1)]
    if not syn.unique_facts:
        lines.append("    (none)")
    lines.append("ARTICLE EVIDENCE:")
    for article in bundle.cluster.articles:
        summary = summary_for(bundle, article)
        lines.append(f"- [{article.source_name}] {article.headline}")
        if summary is None:
            lines.append("  (no summary available)")
            continue
        facts = "; ".join(f.fact for f in summary.key_facts)
        lines += [
            f"  Summary: {summary.one_sentence_summary}",
            f"  Key facts: {_clip(facts) or 'none'}",
            f"  Why it matters: {summary.why_it_matters or 'not stated'}",
            f"  Uncertainties: {'; '.join(summary.uncertainties) or 'none noted'}",
            "  Claims requiring attribution: "
            f"{'; '.join(summary.claims_requiring_attribution) or 'none'}",
        ]
    return "\n".join(lines)


def _interpret(
    verdict: FidelitySpotCheckModel, sample: Sequence[ClusterBundle], from_cache: bool
) -> SpotCheckResult:
    titles = tuple(b.cluster.canonical_title for b in sample)
    by_id = {v.record_id.strip().upper(): v for v in verdict.records_checked}
    flags: dict[int, tuple[FidelityFlag, ...]] = {}
    unconfirmed: list[str] = []
    for i, bundle in enumerate(sample):
        found = by_id.get(f"F{i + 1}")
        if found is None:
            unconfirmed.append(titles[i])
            continue
        n_facts = len(bundle.synthesis.unique_facts)
        cluster_flags = [
            FidelityFlag(f"unique_facts[{n - 1}]", "llm", bundle.synthesis.unique_facts[n - 1])
            for n in sorted(set(found.unsupported_unique_fact_numbers))
            if 1 <= n <= n_facts
        ]
        cluster_flags += [
            FidelityFlag("synthesis", "llm", s.strip()[:200])
            for s in found.unsupported_statements
            if s.strip()
        ]
        if cluster_flags:
            flags[i] = tuple(cluster_flags)
    return SpotCheckResult(titles, flags, tuple(unconfirmed), from_cache)


async def spot_check(
    bundles: Sequence[ClusterBundle],
    provider: LLMProvider,
    session: Session | None,
    *,
    k: int = DEFAULT_LLM_SAMPLE,
) -> SpotCheckResult:
    """One cached Claude call over the top-``k`` clusters. Never raises."""
    sample = list(bundles[: max(0, k)])
    if not sample:
        return SpotCheckResult()
    titles = tuple(b.cluster.canonical_title for b in sample)
    try:
        records = "\n\n".join(_record_block(f"F{i + 1}", b) for i, b in enumerate(sample))
        prompt = FIDELITY_PROMPT.format(records=records)
        model = provider.model_for(_MODEL_TASK)
        key = make_cache_key(
            hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            FIDELITY_TASK,
            model,
            FIDELITY_PROMPT_VERSION,
        )
        cached = cache_get(session, key, FidelitySpotCheckModel) if session is not None else None
        if cached is not None:
            provider.tracker.record_cache_hit()
            return _interpret(cached, sample, from_cache=True)
        verdict = await provider.complete_structured(
            FidelitySpotCheckModel, FIDELITY_SYSTEM, prompt, max_tokens=1500, model=model
        )
        if session is not None:
            cache_put(
                session,
                key,
                verdict,
                model=model,
                task_type=FIDELITY_TASK,
                prompt_version=FIDELITY_PROMPT_VERSION,
            )
        return _interpret(verdict, sample, from_cache=False)
    except Exception as exc:
        logger.warning("fidelity spot-check unavailable: %s", type(exc).__name__)
        return SpotCheckResult(sampled=titles, error=f"unavailable: {type(exc).__name__}")
