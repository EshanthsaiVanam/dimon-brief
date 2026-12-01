"""Synthesis fidelity: is each cluster synthesis faithful to its own articles?

The pipeline runs article text -> per-article summary -> cluster synthesis ->
writer -> reviewer. The reviewer and the deterministic grounding check
(app/briefing/grounding.py) both treat the SYNTHESIS as ground truth, so an
error introduced while summarizing or synthesizing ships as "sourced". This
module closes that gap before the writer sees a synthesis:

1. Deterministic check (every cluster): quantity-like figures, quotations of
   three or more words, and stock "declined to comment" phrases in the
   synthesis must appear in a member article — its full body text, or its
   summary when the body is unavailable (resumed runs after the temporary
   text was purged, paywall teasers) or is not about its own headline (a
   wrong article fetched).
2. Safe remediation: only ``unique_facts`` entries are ever removed, and only
   when every member article's full text was available, the specific is not
   in any member summary either and does not look derived from source
   figures (a total, difference or percent change), and the cluster is not
   mass-flagged (see ``_mass_flag_reason``). A cluster's last remaining
   fact(s) (two or fewer facts in all) need a second, independent signal —
   the Claude spot-check flagging the same fact. Prose fields are flagged,
   never rewritten. No cluster is ever dropped.
3. Optional sampled Claude spot-check (top-ranked ``k`` clusters, ONE call
   per run, cached) over the syntheses as synthesized: are their statements
   supported by the article summaries they were written from? Findings are
   recorded; stripping them is opt-in (except as the corroborating signal).
4. Persistence: what was removed is stored per synthesis (llm_cache,
   ``fidelity_removals``) and re-applied to an identical synthesis on any
   later run — a catch-up run after the temporary text was purged has only
   summaries as evidence and would otherwise let the fact back in.

Calibration: stripping a true fact is far worse than missing an invented
one. Matching is therefore lenient — unit and scale forms ("4.6mn" = "4.6
million" = "4,600,000", "$50k" = "$50,000"), fractions ("a quarter-point" =
25 basis points, "half" = 50%), rounding ("$2.37 billion" -> "$2.4
billion"), spelled-out numbers, quotation punctuation and elisions.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.briefing.composer import ClusterBundle
from app.domain.models import ClusterSynthesisModel
from app.llm.base import LLMProvider
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.quality.fidelity_matching import (
    DERIVED_MAX_RELATIVE,
    EVIDENCE_FULL,
    EVIDENCE_MIXED,
    EVIDENCE_SUMMARIES,
    MAX_DERIVED_VALUES,
    MIN_FULL_TEXT_WORDS,
    MIN_HEADLINE_OVERLAP,
    ROUNDING_MAX_RELATIVE,
    TEXT_FIELDS,
    FidelityFlag,
    SourceEvidence,
    Specific,
    body_matches_headline,
    build_evidence,
    check_synthesis,
    field_fact_index,
    source_evidence,
    synthesis_specifics,
    to_flags,
)
from app.quality.fidelity_spotcheck import (
    DEFAULT_LLM_SAMPLE,
    FIDELITY_PROMPT,
    FIDELITY_PROMPT_VERSION,
    FIDELITY_SYSTEM,
    FIDELITY_TASK,
    FidelityRecordVerdict,
    FidelitySpotCheckModel,
    SpotCheckResult,
    spot_check,
)

logger = logging.getLogger(__name__)

# Names other modules and the tests import from here: the matching and
# spot-check halves live in fidelity_matching.py / fidelity_spotcheck.py.
__all__ = [
    "DEFAULT_LLM_SAMPLE",
    "DERIVED_MAX_RELATIVE",
    "EVIDENCE_FULL",
    "EVIDENCE_MIXED",
    "EVIDENCE_SUMMARIES",
    "FIDELITY_PROMPT",
    "FIDELITY_PROMPT_VERSION",
    "FIDELITY_SYSTEM",
    "FIDELITY_TASK",
    "MAX_DERIVED_VALUES",
    "MIN_FULL_TEXT_WORDS",
    "MIN_HEADLINE_OVERLAP",
    "ROUNDING_MAX_RELATIVE",
    "TEXT_FIELDS",
    "ClusterFidelity",
    "FidelityFlag",
    "FidelityRecordVerdict",
    "FidelityRemovals",
    "FidelityReport",
    "FidelitySpotCheckModel",
    "SourceEvidence",
    "SpotCheckResult",
    "apply_deterministic",
    "body_matches_headline",
    "build_evidence",
    "check_bundle",
    "check_synthesis",
    "load_removals",
    "removals_key",
    "run_fidelity",
    "sanitize_synthesis",
    "save_removals",
    "source_evidence",
    "spot_check",
]

# Mass-flag guard: this share of a synthesis's checkable specifics flagged
# (with at least MASS_FLAG_MIN flags), or this many flags in the prose
# fields, points at wrong or partial evidence: every removal is withheld.
MASS_FLAG_RATIO = 0.4
MASS_FLAG_MIN = 2
PROSE_FLAG_LIMIT = 2
# Removing every fact of a cluster this small needs a second signal.
SMALL_CLUSTER_FACTS = 2
# Per-run caps on what lands in run events and the run report.
MAX_EVENTS = 25
MAX_REPORT_LINES = 30

# Persisted removal lists (llm_cache rows; no model is involved).
REMOVALS_TASK = "fidelity_removals"
REMOVALS_VERSION = "fidelity-removals-v1"
_REMOVALS_MODEL = "deterministic"

# --- Remediation -------------------------------------------------------------------


def sanitize_synthesis(
    synthesis: ClusterSynthesisModel, indices: Iterable[int]
) -> tuple[ClusterSynthesisModel, tuple[str, ...]]:
    """A copy without the given ``unique_facts`` entries, and what was removed.
    Prose fields are never touched; the input is never mutated."""
    drop = set(indices)
    if not drop:
        return synthesis, ()
    kept = [f for i, f in enumerate(synthesis.unique_facts) if i not in drop]
    removed = tuple(f for i, f in enumerate(synthesis.unique_facts) if i in drop)
    return synthesis.model_copy(update={"unique_facts": kept}), removed


def _mass_flag_reason(specifics: Sequence[Specific]) -> str:
    """Why removal is withheld for the whole cluster, or "".

    Many flags at once point at the evidence (wrong or partial text), not at
    a synthesis that invented them all; flags in the prose too — which the
    synthesizer wrote from the same summaries — are the strongest sign.
    """
    unsupported = [s for s in specifics if not s.supported]
    prose = sum(1 for s in unsupported if field_fact_index(s.field) is None)
    if prose >= PROSE_FLAG_LIMIT:
        return f"{prose} flags in the prose fields"
    if len(unsupported) >= MASS_FLAG_MIN and len(unsupported) >= MASS_FLAG_RATIO * len(specifics):
        return f"{len(unsupported)} of {len(specifics)} specifics unsupported"
    return ""


@dataclass(frozen=True)
class ClusterFidelity:
    title: str
    evidence: str
    flags: tuple[FidelityFlag, ...] = ()
    removed_facts: tuple[str, ...] = ()
    removal_withheld: bool = False
    withheld_reason: str = ""
    # Indices into the synthesis as synthesized (before any removal).
    removed_indices: tuple[int, ...] = ()
    # A small cluster's last fact(s), flagged but kept until the spot-check
    # flags the same fact.
    pending_facts: tuple[int, ...] = ()
    # Removals re-applied from an earlier run of the same synthesis.
    reapplied: int = 0


def _mark_removed(
    flags: Sequence[FidelityFlag], indices: set[int], kinds: set[str] | None = None
) -> tuple[FidelityFlag, ...]:
    return tuple(
        dataclasses.replace(f, removed=True)
        if f.fact_index in indices and (kinds is None or f.kind in kinds)
        else f
        for f in flags
    )


def _plan(
    specifics: Sequence[Specific], fact_count: int, level: str, stored: set[int]
) -> tuple[set[int], set[int], str]:
    """(indices to remove now, indices pending a second signal, withheld reason)."""
    live = [s for s in specifics if field_fact_index(s.field) not in stored]
    removable = {
        index
        for s in live
        if not s.supported
        and not s.in_summaries
        and not s.derived
        and (index := field_fact_index(s.field)) is not None
    }
    if not removable or level != EVIDENCE_FULL:
        return set(), set(), ""
    reason = _mass_flag_reason(live)
    if reason:
        return set(), set(), reason
    remaining = set(range(fact_count)) - stored - removable
    if fact_count - len(stored) <= SMALL_CLUSTER_FACTS and not remaining:
        return set(), removable, ""
    return removable, set(), ""


def check_bundle(
    bundle: ClusterBundle,
    *,
    min_full_text_words: int = MIN_FULL_TEXT_WORDS,
    prior_removals: Sequence[str] = (),
) -> tuple[ClusterBundle, ClusterFidelity]:
    """Deterministic check + safe remediation for one cluster.

    ``prior_removals``: facts an earlier run removed from this same
    synthesis; they are removed again whatever the evidence is now.
    """
    evidence, summaries = source_evidence(bundle, min_full_text_words=min_full_text_words)
    facts = bundle.synthesis.unique_facts
    prior = set(prior_removals)
    stored = {i for i, fact in enumerate(facts) if fact in prior}
    specifics = synthesis_specifics(bundle.synthesis, evidence, summaries)
    flags = to_flags(specifics)
    flagged = {f.fact_index for f in flags}
    flags += tuple(
        FidelityFlag(f"unique_facts[{i}]", "stored", facts[i])
        for i in sorted(stored)
        if i not in flagged
    )
    removable, pending, reason = _plan(specifics, len(facts), evidence.level, stored)
    indices = stored | removable
    synthesis, removed = sanitize_synthesis(bundle.synthesis, indices)
    result = ClusterFidelity(
        bundle.cluster.canonical_title,
        evidence.level,
        _mark_removed(flags, indices),
        removed,
        removal_withheld=bool(reason),
        withheld_reason=reason,
        removed_indices=tuple(sorted(indices)),
        pending_facts=tuple(sorted(pending)),
        reapplied=len(stored),
    )
    return (dataclasses.replace(bundle, synthesis=synthesis) if indices else bundle), result


def apply_deterministic(
    bundles: Sequence[ClusterBundle],
    *,
    min_full_text_words: int = MIN_FULL_TEXT_WORDS,
    prior: Sequence[Sequence[str]] | None = None,
) -> tuple[list[ClusterBundle], list[ClusterFidelity]]:
    """Check every bundle; returns new bundles (same order, none dropped)."""
    checked: list[ClusterBundle] = []
    results: list[ClusterFidelity] = []
    for i, bundle in enumerate(bundles):
        new_bundle, result = check_bundle(
            bundle,
            min_full_text_words=min_full_text_words,
            prior_removals=prior[i] if prior is not None else (),
        )
        checked.append(new_bundle)
        results.append(result)
    return checked, results


# --- Persisted removals ------------------------------------------------------------


class FidelityRemovals(BaseModel):
    """Facts removed from one synthesis, re-applied whenever it recurs.

    Lists only grow. To undo a false positive, delete the llm_cache rows
    with task_type ``fidelity_removals`` (or bump REMOVALS_VERSION); a
    rewritten synthesis gets a new key and starts clean anyway.
    """

    removed_facts: list[str] = Field(default_factory=list)


def removals_key(synthesis: ClusterSynthesisModel) -> str:
    """Keyed by the synthesis as synthesized: identical on every rerun that
    reuses the cached synthesis, different as soon as it is rewritten."""
    digest = hashlib.sha256(synthesis.model_dump_json().encode("utf-8")).hexdigest()
    return make_cache_key(digest, REMOVALS_TASK, _REMOVALS_MODEL, REMOVALS_VERSION)


def load_removals(
    session: Session | None, synthesis: ClusterSynthesisModel
) -> tuple[str, ...] | None:
    """The stored removal list (empty when none); None when it is unreadable
    — the caller must then not overwrite it with a shorter one."""
    if session is None:
        return ()
    try:
        stored = cache_get(session, removals_key(synthesis), FidelityRemovals)
    except Exception as exc:
        logger.warning("stored fidelity removals unavailable: %s", type(exc).__name__)
        return None
    return tuple(stored.removed_facts) if stored is not None else ()


def save_removals(
    session: Session,
    originals: Sequence[ClusterBundle],
    results: Sequence[ClusterFidelity],
    loaded: Sequence[Sequence[str] | None],
) -> None:
    """Store each cluster's removal list when it grew. Never raises.

    Only adds to the session (no flush), like the spot-check's cache write.
    """
    try:
        written: set[str] = set()
        for bundle, result, before in zip(originals, results, loaded, strict=True):
            if before is None:
                continue  # unreadable: never replace it with a partial list
            removed = list(dict.fromkeys([*before, *result.removed_facts]))
            if not removed or set(removed) == set(before):
                continue
            key = removals_key(bundle.synthesis)
            if key in written:
                continue
            cache_put(
                session,
                key,
                FidelityRemovals(removed_facts=removed),
                model=_REMOVALS_MODEL,
                task_type=REMOVALS_TASK,
                prompt_version=REMOVALS_VERSION,
            )
            written.add(key)
    except Exception as exc:
        logger.warning("could not store fidelity removals: %s", type(exc).__name__)


def _merge_spot_check(
    originals: Sequence[ClusterBundle],
    bundles: list[ClusterBundle],
    results: list[ClusterFidelity],
    spot: SpotCheckResult,
    strip: bool,
) -> tuple[list[ClusterBundle], list[ClusterFidelity]]:
    """Add the spot-check's flags. A pending fact the spot-check also flags
    is removed (two independent signals); other LLM-flagged facts only when
    ``strip``. Indices refer to the syntheses as synthesized (``originals``)."""
    bundles, results = list(bundles), list(results)
    for i, llm_flags in spot.flags.items():
        result = results[i]
        llm_indices = {idx for f in llm_flags if (idx := f.fact_index) is not None}
        pending = set(result.pending_facts)
        extra = (llm_indices & pending) | (llm_indices if strip else set())
        extra -= set(result.removed_indices)
        flags = result.flags + llm_flags
        if extra:
            indices = set(result.removed_indices) | extra
            synthesis, removed = sanitize_synthesis(originals[i].synthesis, indices)
            bundles[i] = dataclasses.replace(originals[i], synthesis=synthesis)
            flags = _mark_removed(flags, indices)
            result = dataclasses.replace(
                result,
                removed_facts=removed,
                removed_indices=tuple(sorted(indices)),
                pending_facts=tuple(sorted(pending - extra)),
            )
        results[i] = dataclasses.replace(result, flags=flags)
    return bundles, results


# --- Report --------------------------------------------------------------------------


@dataclass(frozen=True)
class FidelityReport:
    clusters: tuple[ClusterFidelity, ...] = ()
    spot_check: SpotCheckResult | None = None
    error: str = ""

    @property
    def flags(self) -> list[tuple[str, FidelityFlag]]:
        return [(c.title, f) for c in self.clusters for f in c.flags]

    @property
    def removed_count(self) -> int:
        return sum(len(c.removed_facts) for c in self.clusters)

    def _flag_line(self, title: str, flag: FidelityFlag) -> str:
        if flag.kind == "llm":
            source = "Claude spot-check"
        elif flag.kind == "stored":
            source = "removed on an earlier run of this synthesis"
        else:
            source = f"unsupported {flag.kind}"
        if flag.removed:
            action = "removed"
        elif flag.in_summaries:
            action = "flagged; in a summary but not the article text"
        elif flag.derived:
            action = "flagged; may be derived from source figures, not removed"
        else:
            action = "flagged"
        return f'"{title[:70]}" {flag.field}: {source} "{flag.item[:160]}" ({action})'

    def summary_line(self) -> str:
        if self.error:
            return f"synthesis fidelity check failed: {self.error}"
        line = (
            f"synthesis fidelity: {len(self.clusters)} cluster(s) checked, "
            f"{len(self.flags)} unsupported specific(s), "
            f"{self.removed_count} removed from unique facts"
        )
        reapplied = sum(c.reapplied for c in self.clusters)
        if reapplied:
            line += f" ({reapplied} re-applied from an earlier run)"
        withheld = sum(1 for c in self.clusters if c.removal_withheld)
        if withheld:
            line += f", removal withheld in {withheld} mass-flagged cluster(s)"
        pending = sum(len(c.pending_facts) for c in self.clusters)
        if pending:
            line += f", {pending} sole fact(s) kept awaiting a second signal"
        spot = self.spot_check
        if spot is not None and spot.sampled:
            if spot.error:
                line += f"; spot-check {spot.error}"
            else:
                line += (
                    f"; spot-check sampled {len(spot.sampled)}"
                    f"{' (cached)' if spot.from_cache else ''}, "
                    f"{len(spot.unconfirmed)} without a verdict"
                )
        return line

    def events(self) -> list[tuple[str, str]]:
        """(severity, message) pairs for the run's events, capped."""
        events = [("warning", self._flag_line(t, f)[:490]) for t, f in self.flags[:MAX_EVENTS]]
        if len(self.flags) > MAX_EVENTS:
            events.append(("warning", f"{len(self.flags) - MAX_EVENTS} more fidelity flag(s)"))
        spot = self.spot_check
        if spot is not None and spot.error:
            events.append(("warning", f"fidelity spot-check {spot.error}"[:490]))
        events.append(("info", self.summary_line()[:490]))
        return events

    def render_section(self) -> list[str]:
        """Run-report lines."""
        lines = ["## Synthesis fidelity", "", f"- {self.summary_line()}"]
        levels = [c.evidence for c in self.clusters]
        if levels:
            lines.append(
                "- Evidence: "
                + ", ".join(
                    f"{levels.count(level)} {level.replace('_', ' ')}"
                    for level in (EVIDENCE_FULL, EVIDENCE_MIXED, EVIDENCE_SUMMARIES)
                    if levels.count(level)
                )
            )
        lines += [
            f'- "{c.title[:70]}": removal withheld ({c.withheld_reason})'
            for c in self.clusters
            if c.removal_withheld
        ]
        lines += [f"- {self._flag_line(t, f)}" for t, f in self.flags[:MAX_REPORT_LINES]]
        if len(self.flags) > MAX_REPORT_LINES:
            lines.append(f"- … {len(self.flags) - MAX_REPORT_LINES} more")
        lines.append("")
        return lines


async def run_fidelity(
    bundles: Sequence[ClusterBundle],
    provider: LLMProvider | None,
    session: Session | None,
    *,
    llm_sample: int = DEFAULT_LLM_SAMPLE,
    strip_llm_flagged: bool = False,
    min_full_text_words: int = MIN_FULL_TEXT_WORDS,
) -> tuple[list[ClusterBundle], FidelityReport]:
    """Stored removals, the deterministic check on every bundle, then the
    sampled spot-check (over the syntheses as synthesized, so its prompt —
    and cache key — does not depend on what the evidence allowed removing).

    Never raises: on an internal failure the bundles come back unchanged and
    the report carries the error.
    """
    originals = list(bundles)
    try:
        loaded = [load_removals(session, b.synthesis) for b in originals]
        checked, results = apply_deterministic(
            originals,
            min_full_text_words=min_full_text_words,
            prior=[stored or () for stored in loaded],
        )
    except Exception as exc:
        logger.warning("synthesis fidelity check failed: %s", type(exc).__name__)
        return originals, FidelityReport(error=type(exc).__name__)
    spot: SpotCheckResult | None = None
    if provider is not None and llm_sample > 0:
        spot = await spot_check(originals, provider, session, k=llm_sample)
        try:
            checked, results = _merge_spot_check(
                originals, checked, results, spot, strip_llm_flagged
            )
        except Exception as exc:
            logger.warning("fidelity spot-check merge failed: %s", type(exc).__name__)
            spot = dataclasses.replace(spot, flags={}, error=f"failed: {type(exc).__name__}")
    if session is not None:
        save_removals(session, originals, results, loaded)
    return checked, FidelityReport(clusters=tuple(results), spot_check=spot)
