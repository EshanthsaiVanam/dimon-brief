"""Offline extractive provider: a brief with no LLM, no account, no network.

This is what makes the zero-credential quickstart produce a readable brief.
It answers every structured request extractively — sentences lifted from the
text it was given, de-duplicated, never paraphrased or invented — and leaves
every interpretive field (why it matters, framing, open questions) empty
rather than pretending to judge. The composer omits empty fields, so the
result is an honest headline-and-abstract digest, clustered and ranked by
the same deterministic code the LLM path uses.

The pipeline treats ``name == "offline"`` specially: it always uses the
deterministic digest format and skips the LLM editorial reviewer (there is
no reviewer to consult). Deterministic validation and grounding still run.
"""

from __future__ import annotations

import re
from typing import Any

from app.llm.mock import MockProvider

# Fields that require judgment the offline provider does not have. They are
# returned empty (or neutral) and the composer leaves them out.
_INTERPRETIVE_KEYS = frozenset(
    {
        "why_it_matters",
        "whats_new",
        "factual_agreement",
        "emphasis_differences",
        "framing_differences",
        "reporting_vs_opinion",
        "uncertainties",
        "market_implications",
        "policy_implications",
        "international_implications",
        "tone",
    }
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")
# Sentence-final characters: punctuation plus closing quotes/brackets.
_FINAL_CHARS = frozenset(".!?" + '"' + "')" + chr(0x2026) + chr(0x201D) + chr(0x2019))


def _terminated(sentence: str) -> str:
    """Feed abstracts often omit the final period (the FT's always do);
    without one, joined abstracts run together into a single sentence."""
    sentence = sentence.strip()
    if sentence and sentence[-1] not in _FINAL_CHARS:
        return sentence + "."
    return sentence


def distinct_sentences(text: str, limit: int) -> str:
    """Up to ``limit`` sentences of ``text``, dropping exact and
    near-exact repeats (several outlets often carry the same wire abstract)."""
    seen: set[str] = set()
    kept: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(text.strip()):
        sentence = sentence.strip()
        key = re.sub(r"\W+", " ", sentence.lower()).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(sentence)
        if len(kept) >= limit:
            break
    return " ".join(kept)


class OfflineProvider(MockProvider):
    name = "offline"
    model = "extractive"

    def __init__(self) -> None:
        super().__init__()
        # No tokens are bought: report a zero cost, never an estimate.
        self.tracker.billing_type = "none"

    def _fabricate(self, system: str, prompt: str) -> dict[str, Any]:
        # Instructions addressed to an LLM are not article text.
        from app.summarization.prompts import ABSTRACT_ONLY_NOTE

        return super()._fabricate(system, prompt.replace(ABSTRACT_ONLY_NOTE, "").strip())

    def _value_for(
        self,
        key: str,
        spec: dict[str, Any],
        headline: str,
        summary: str,
        body: str,
        publications: list[str],
    ) -> Any:
        if key in _INTERPRETIVE_KEYS:
            return [] if spec.get("type") == "array" else ""
        if key == "what_happened":
            return distinct_sentences(body, 3) or headline
        if key == "one_sentence_summary":
            # The whole (short) abstract, terminated, so per-article
            # summaries joined later stay separate sentences.
            return _terminated(distinct_sentences(body, 2) or headline)
        if key in ("key_facts", "unique_facts", "takeaways", "claims_requiring_attribution"):
            # A "key fact" lifted from a two-sentence abstract would only
            # repeat the summary printed directly above it.
            return []
        if key in ("market_relevance", "political_relevance", "international_relevance"):
            return 0.0
        value = super()._value_for(key, spec, headline, summary, body, publications)
        if isinstance(value, str) and value.startswith("Mock "):
            return ""
        return value
