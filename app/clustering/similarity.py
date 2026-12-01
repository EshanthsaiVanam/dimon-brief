"""Deterministic, offline similarity primitives for clustering.

No network calls and no ML dependencies: token-frequency cosine similarity plus
capitalized-phrase entity extraction. An LLM adjudication step (optional) is
applied only to ambiguous pairs elsewhere in the pipeline.
"""

from __future__ import annotations

import math
import re
from collections import Counter

from app.normalization import normalize_headline

_SENTENCE_START = re.compile(r"(?:^|[.!?]\s+)([A-Z])")

# Common sentence-leading words that look like entities but are not.
_ENTITY_NOISE = frozenset(
    [
        "The",
        "A",
        "An",
        "In",
        "On",
        "At",
        "After",
        "Before",
        "While",
        "During",
        "It",
        "He",
        "She",
        "They",
        "We",
        "But",
        "And",
        "Or",
        "However",
        "Meanwhile",
        "Officials",
        "President",
        "Senator",
        "Representative",
        "Governor",
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
        "New",
    ]
)


def lexical_vector(text: str, max_tokens: int = 400) -> Counter[str]:
    """Token-frequency vector over the normalized text (headline-style normalization)."""
    tokens = normalize_headline(text).split()[:max_tokens]
    return Counter(tokens)


def cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    dot = sum(a[t] * b[t] for t in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def extract_entities(text: str, limit: int = 25) -> set[str]:
    """Capitalized multi-word phrase extraction (deterministic, no models).

    Grabs runs of capitalized words (e.g. "Federal Reserve", "Jamie Dimon"),
    filtering sentence-initial noise words.
    """
    phrases: list[str] = []
    for match in re.finditer(r"\b([A-Z][A-Za-z&.\-]+(?:\s+[A-Z][A-Za-z&.\-]+)*)\b", text):
        phrase = match.group(1).strip(".")
        words = phrase.split()
        while words and words[0] in _ENTITY_NOISE:
            words = words[1:]
        if not words:
            continue
        cleaned = " ".join(words)
        if len(cleaned) < 3:
            continue
        phrases.append(cleaned)
    counts = Counter(phrases)
    return {p for p, _ in counts.most_common(limit)}


def entity_overlap(a: set[str], b: set[str]) -> float:
    """Jaccard overlap of entity sets."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def pair_similarity(
    text_a: str,
    text_b: str,
    entities_a: set[str] | None = None,
    entities_b: set[str] | None = None,
) -> float:
    """Combined similarity in [0, 1]: 60% lexical cosine, 40% entity overlap."""
    lex = cosine_similarity(lexical_vector(text_a), lexical_vector(text_b))
    ea = entities_a if entities_a is not None else extract_entities(text_a)
    eb = entities_b if entities_b is not None else extract_entities(text_b)
    ent = entity_overlap(ea, eb)
    return 0.6 * lex + 0.4 * ent
