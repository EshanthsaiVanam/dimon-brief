"""Fidelity matching: do a synthesis's figures, quotes and stock phrases
appear in its member articles?

Pure text logic with no I/O: unit and scale forms ("4.6mn" = "4.6 million" =
"4,600,000", "$50k" = "$50,000"), fractions ("a quarter-point" = 25 basis
points, "half" = 50%), rounding, spelled-out numbers, derived-figure detection
(a total, difference or percent change of source figures), quotation
punctuation and elisions. See app/quality/fidelity.py for how the flags are
used.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

from app.briefing.composer import ClusterBundle
from app.briefing.grounding import (
    QUANTITY,
    QUOTE,
    STOCK_PHRASES,
    is_quantity,
    iter_strings,
    norm_number,
    norm_text,
)
from app.domain.models import ArticleSummaryModel, ClusterSynthesisModel, RetrievedArticle

# A body shorter than this is a teaser or a failed extraction, not the
# article: it still counts as evidence, but never licenses a removal.
MIN_FULL_TEXT_WORDS = 150
# A body is its article's text only when it shares this many key words with
# the article's (or the cluster's) headline.
MIN_HEADLINE_OVERLAP = 2
# A rounded figure matches a source figure only this close (relative).
ROUNDING_MAX_RELATIVE = 0.2
# Source values considered when testing whether a figure is derived (the
# largest first), and how close a derivation must land (relative).
MAX_DERIVED_VALUES = 200
DERIVED_MAX_RELATIVE = 0.05

# Synthesis prose fields checked (unique_facts is checked item by item).
TEXT_FIELDS = (
    "neutral_headline",
    "what_happened",
    "why_it_matters",
    "whats_new",
    "factual_agreement",
    "emphasis_differences",
    "framing_differences",
    "reporting_vs_opinion",
    "uncertainties",
)

EVIDENCE_FULL = "full_text"
EVIDENCE_MIXED = "mixed"
EVIDENCE_SUMMARIES = "summaries"

_SCALES = {
    "mn": 1e6,
    "million": 1e6,
    "m": 1e6,
    "bn": 1e9,
    "billion": 1e9,
    "tn": 1e12,
    "trillion": 1e12,
}
_PERCENT_UNITS = {"%", "percent", "per cent"}
_BPS_UNITS = {"bps", "basis points"}
# "$50k", "12 thousand": grounding's pattern stops at the number.
_THOUSANDS_AFTER = re.compile(r"\s?(?:k|thousand)\b", re.IGNORECASE)

_WORD_UNITS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "dozen": 12,
}  # fmt: skip
_WORD_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
_WORD_SCALES = {
    "hundred": 1e2, "thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12,
}  # fmt: skip
_WORD_NUMBER = re.compile(
    rf"\b(?:(?P<tens>{'|'.join(_WORD_TENS)})(?:[\s-](?P<tail>{'|'.join(_WORD_UNITS)}))?"
    rf"|(?P<unit>{'|'.join(_WORD_UNITS)}))"
    rf"(?:\s+(?P<scale>{'|'.join(_WORD_SCALES)}))?\b",
    re.IGNORECASE,
)
# "half", "a third", "two-thirds", "a quarter-point", "half a percentage point".
_FRACTIONS = {"half": 0.5, "halves": 0.5, "quarter": 0.25, "quarters": 0.25}
_FRACTIONS |= {"third": 1 / 3, "thirds": 1 / 3}
_FRACTION_COUNTS = {"a": 1, "one": 1, "two": 2, "three": 3}
_FRACTION = re.compile(
    r"\b(?:(?P<count>a|one|two|three)[\s-]+)?(?P<frac>half|halves|quarters?|thirds?)\b"
    r"(?P<point>[\s-]+(?:of\s+an?\s+|a\s+)?"
    r"(?:percentage[\s-]+points?|points?|percent\b|per\s+cent\b))?",
    re.IGNORECASE,
)
# Ordinals and idioms, not amounts: "the second quarter", "first half",
# "a third-party audit", "a third straight month", "half-hearted".
_HALF_BEFORE_SKIP = re.compile(
    r"\b(?:first|second|third|fourth|last|next|prior|fiscal|the|back|latter|former|other)"
    r"[\s-]*$",
    re.IGNORECASE,
)
_FRACTION_AFTER_SKIP = re.compile(
    r"[\s-]*(?:hearted|party|parties|straight|consecutive|time|round|term|place|century)\b",
    re.IGNORECASE,
)
# Calendar and clock forms are not quantities ("2026-09-30", "10:30 a.m.").
_DATE_OR_TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}\b")
_ELLIPSIS = re.compile(r"\.\.\.|…")
_KEY_WORD = re.compile(r"\b[a-z][a-z0-9]{2,}\b")
_STOPWORDS = frozenset({
    "the", "and", "for", "are", "was", "were", "but", "not", "you", "his", "her", "its",
    "has", "had", "have", "with", "from", "that", "this", "into", "over", "after", "about",
    "amid", "than", "then", "they", "them", "their", "there", "what", "when", "where",
    "which", "who", "whom", "will", "would", "could", "should", "said", "says", "say",
    "new", "more", "most", "also", "just", "been", "being", "out", "off", "now", "how",
    "why", "our", "all", "any", "can", "may", "one", "two", "per", "via", "while",
})  # fmt: skip

# A stock phrase is supported when the source says the same thing in any of
# these words ("a request" vs "requests" is the same non-response).
_NO_RESPONSE = (
    "did not respond",
    "did not immediately respond",
    "didnt respond",
    "didnt immediately respond",
    "has not responded",
    "had not responded",
    "have not responded",
)
_PHRASE_EQUIVALENTS: dict[str, tuple[str, ...]] = {
    "did not respond to requests for comment": _NO_RESPONSE,
    "did not respond to a request for comment": _NO_RESPONSE,
    "did not immediately respond": _NO_RESPONSE,
    "declined to comment": (
        "declined to comment",
        "declined a request for comment",
        "declined requests for comment",
        "declined to discuss",
    ),
    "could not be reached for comment": ("could not be reached", "couldnt be reached"),
}
_FACT_FIELD = re.compile(r"^unique_facts\[(\d+)\]$")


def field_fact_index(field_name: str) -> int | None:
    match = _FACT_FIELD.match(field_name)
    return int(match.group(1)) if match else None


# --- Evidence ---------------------------------------------------------------


@dataclass(frozen=True)
class _Quantity:
    raw: str  # grounding-normalized digits ("4.6", "1300")
    kind: str  # "pct" | "abs"
    value: float  # in base units (4.6 million -> 4_600_000.0)
    tolerance: float  # half a unit of the last written digit, in base units


@dataclass(frozen=True)
class SourceEvidence:
    """Normalized lookup material for one cluster."""

    numbers: frozenset[str]
    values: dict[str, tuple[float, ...]]
    text: str
    level: str = EVIDENCE_FULL


def _quantity(match: re.Match[str]) -> _Quantity | None:
    num = match.group("num")
    plain = num.replace(",", "")
    try:
        number = float(plain)
    except ValueError:
        return None
    if "." in plain:
        step = 10.0 ** -len(plain.split(".", 1)[1])
    else:
        stripped = plain.rstrip("0")
        step = 10.0 ** (len(plain) - len(stripped)) if stripped else 1.0
    unit = " ".join((match.group("unit") or "").lower().split())
    if unit in _PERCENT_UNITS:
        kind, scale = "pct", 1.0
    elif unit in _BPS_UNITS:
        kind, scale = "pct", 0.01
    elif not unit and _THOUSANDS_AFTER.match(match.string, match.end("num")):
        kind, scale = "abs", 1e3
    else:
        kind, scale = "abs", _SCALES.get(unit, 1.0)
    return _Quantity(norm_number(num), kind, number * scale, step * scale / 2)


def _word_numbers(text: str) -> Iterable[tuple[str, float]]:
    """(raw digits, value) for spelled-out numbers: "two million" -> ("2", 2e6)."""
    for match in _WORD_NUMBER.finditer(text):
        if match.group("tens"):
            base = _WORD_TENS[match.group("tens").lower()]
            if match.group("tail"):
                base += _WORD_UNITS[match.group("tail").lower()]
        else:
            base = _WORD_UNITS[match.group("unit").lower()]
        value = base * _WORD_SCALES.get((match.group("scale") or "").lower(), 1.0)
        yield str(base), value
        if value != base and value.is_integer():
            yield str(int(value)), value


def _fraction_values(text: str) -> Iterable[tuple[str, float]]:
    """(kind, value) for fractions: "a quarter-point" -> ("pct", 0.25);
    "two-thirds" -> ("pct", 66.7) and ("abs", 0.667)."""
    for match in _FRACTION.finditer(text):
        frac = match.group("frac").lower()
        if match.group("count") is None and (
            not frac.startswith("half")  # "second quarter", "third-party"
            or _HALF_BEFORE_SKIP.search(text, max(0, match.start() - 24), match.start())
        ):
            continue
        if not match.group("point") and _FRACTION_AFTER_SKIP.match(text, match.end("frac")):
            continue
        count = _FRACTION_COUNTS.get((match.group("count") or "a").lower(), 1)
        value = _FRACTIONS[frac] * count
        if match.group("point"):
            yield "pct", value  # percentage points
        else:
            yield "pct", value * 100
            yield "abs", value


def build_evidence(texts: Iterable[str], level: str = EVIDENCE_FULL) -> SourceEvidence:
    text = "\n".join(t for t in texts if t)
    numbers: set[str] = set()
    values: dict[str, list[float]] = {"pct": [], "abs": []}
    for match in QUANTITY.finditer(text):
        numbers.add(norm_number(match.group("num")))
        quantity = _quantity(match)
        if quantity is not None:
            values[quantity.kind].append(quantity.value)
    for raw, value in _word_numbers(text):
        numbers.add(raw)
        values["abs"].append(value)
    for kind, value in _fraction_values(text):
        values[kind].append(value)
    return SourceEvidence(
        numbers=frozenset(numbers),
        values={kind: tuple(vals) for kind, vals in values.items()},
        text=norm_text(text),
        level=level,
    )


def _summary_texts(summary: ArticleSummaryModel | None) -> list[str]:
    return list(iter_strings(summary.model_dump(mode="json"))) if summary is not None else []


def summary_for(bundle: ClusterBundle, article: RetrievedArticle) -> ArticleSummaryModel | None:
    return bundle.summaries.get(article.url) or bundle.summaries.get(article.canonical_url)


def _key_words(text: str) -> set[str]:
    words = _KEY_WORD.findall(norm_text(text))
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in words} - _STOPWORDS


def body_matches_headline(body: str, headlines: Iterable[str]) -> bool:
    """Whether ``body`` is about one of ``headlines`` (shares key words).

    Guards against wrong or partial evidence: a body fetched for the wrong
    article must not license removing a fact its real article supports.
    """
    words = _key_words(body)
    for headline in headlines:
        wanted = _key_words(headline or "")
        if wanted and len(wanted & words) >= min(MIN_HEADLINE_OVERLAP, len(wanted)):
            return True
    return False


def source_evidence(
    bundle: ClusterBundle, *, min_full_text_words: int = MIN_FULL_TEXT_WORDS
) -> tuple[SourceEvidence, SourceEvidence]:
    """(member-article evidence, member-summary evidence) for one cluster.

    Each article contributes its headline and body text. A body counts as
    the article's full text only when it is long enough AND about the
    article's (or the cluster's) headline; otherwise the article's summary
    joins the evidence and the cluster is not full-text (no removal).
    """
    texts: list[str] = []
    full = 0
    articles = bundle.cluster.articles
    cluster_headline = bundle.cluster.canonical_title if articles else ""
    for article in articles:
        texts += [article.headline, article.subheadline]
        body = article.body_text or ""
        texts.append(body)
        if len(body.split()) >= min_full_text_words and body_matches_headline(
            body, (article.headline, cluster_headline)
        ):
            full += 1
        else:
            texts += _summary_texts(summary_for(bundle, article))
    if articles and full == len(articles):
        level = EVIDENCE_FULL
    elif full:
        level = EVIDENCE_MIXED
    else:
        level = EVIDENCE_SUMMARIES
    summary_texts = [a.headline for a in articles]
    for summary in bundle.summaries.values():
        summary_texts += _summary_texts(summary)
    return build_evidence(texts, level), build_evidence(summary_texts, level)


# --- Deterministic check ---------------------------------------------------------


@dataclass(frozen=True)
class FidelityFlag:
    """One synthesis specific no member article supports."""

    field: str  # "what_happened", "unique_facts[2]", or "synthesis" (spot-check)
    kind: str  # "figure" | "quotation" | "phrase" | "llm" | "stored"
    item: str
    # Found in a member summary but not the article text: summarization-stage
    # drift. Recorded, never stripped (it may be a legitimate conversion).
    in_summaries: bool = False
    # A total, difference or percent change of source figures: may be a
    # legitimate computation. Recorded, never stripped.
    derived: bool = False
    removed: bool = False

    @property
    def fact_index(self) -> int | None:
        return field_fact_index(self.field)


@dataclass(frozen=True)
class Specific:
    """One checkable specific in a synthesis field, supported or not."""

    field: str
    kind: str
    item: str
    supported: bool
    in_summaries: bool = False
    derived: bool = False


def _close(value: float, quantity: _Quantity) -> bool:
    if math.isclose(value, quantity.value, rel_tol=1e-9):
        return True  # same amount in another unit or scale
    diff = abs(value - quantity.value)
    # The synthesis rounded the source figure.
    return diff < quantity.tolerance and diff <= ROUNDING_MAX_RELATIVE * abs(quantity.value)


def _quantity_supported(quantity: _Quantity, evidence: SourceEvidence) -> bool:
    if quantity.raw in evidence.numbers:
        return True
    return any(_close(v, quantity) for v in evidence.values.get(quantity.kind, ()))


def _derived_close(value: float, quantity: _Quantity) -> bool:
    """``_close`` with a tight relative cap: a derivation must land on the
    figure, not merely near it."""
    diff = abs(value - quantity.value)
    return math.isclose(value, quantity.value, rel_tol=1e-9) or (
        diff < quantity.tolerance and diff <= DERIVED_MAX_RELATIVE * abs(quantity.value)
    )


def _operands(values: Iterable[float], kind: str) -> list[float]:
    """Source values that can enter a derivation: bare years and small
    counts (dates, "3 banks") are not amounts anyone adds up."""
    usable = {
        v
        for v in values
        if v and not (kind == "abs" and v.is_integer() and (v < 10 or 1900 <= v <= 2099))
    }
    return sorted(usable, reverse=True)[:MAX_DERIVED_VALUES]


def _looks_derived(quantity: _Quantity, evidence: SourceEvidence) -> bool:
    """A sum, difference or percent change of two source figures."""
    same = _operands(evidence.values.get(quantity.kind, ()), quantity.kind)
    for i, a in enumerate(same):
        for b in same[i + 1 :]:
            if _derived_close(a + b, quantity) or _derived_close(a - b, quantity):
                return True
    if quantity.kind != "pct":
        return False
    amounts = _operands(evidence.values.get("abs", ()), "abs")
    return any(
        _derived_close(abs(b - a) / a * 100, quantity) for a in amounts for b in amounts if a != b
    )


def _quote_supported(quoted: str, evidence: SourceEvidence) -> bool:
    fragments = [f for f in _ELLIPSIS.split(quoted) if len(f.split()) >= 3]
    return all(norm_text(f) in evidence.text for f in fragments)


def _phrase_supported(phrase: str, evidence: SourceEvidence) -> bool:
    return any(marker in evidence.text for marker in _PHRASE_EQUIVALENTS.get(phrase, (phrase,)))


def _field_specifics(
    name: str, text: str, evidence: SourceEvidence, summaries: SourceEvidence
) -> list[Specific]:
    found: list[Specific] = []
    scan = _DATE_OR_TIME.sub(" ", text)
    seen: set[str] = set()
    for match in QUANTITY.finditer(scan):
        if not is_quantity(match, scan):
            continue
        quantity = _quantity(match)
        if quantity is None or quantity.raw in seen:
            continue
        seen.add(quantity.raw)
        item = match.group(0).strip()
        if _quantity_supported(quantity, evidence):
            found.append(Specific(name, "figure", item, True))
            continue
        in_summaries = _quantity_supported(quantity, summaries)
        derived = _looks_derived(quantity, evidence)
        found.append(Specific(name, "figure", item, False, in_summaries, derived))
    for match in QUOTE.finditer(text):
        quoted = match.group(1).strip()
        if len(quoted.split()) < 3:
            continue
        ok = _quote_supported(quoted, evidence)
        in_summaries = not ok and _quote_supported(quoted, summaries)
        found.append(Specific(name, "quotation", quoted[:160], ok, in_summaries))
    normalized = norm_text(text)
    for phrase in STOCK_PHRASES:
        if phrase in normalized:
            ok = _phrase_supported(phrase, evidence)
            in_summaries = not ok and _phrase_supported(phrase, summaries)
            found.append(Specific(name, "phrase", phrase, ok, in_summaries))
    return found


def synthesis_specifics(
    synthesis: ClusterSynthesisModel, evidence: SourceEvidence, summaries: SourceEvidence
) -> list[Specific]:
    fields: list[tuple[str, str]] = [(name, getattr(synthesis, name)) for name in TEXT_FIELDS]
    fields += [(f"unique_facts[{i}]", fact) for i, fact in enumerate(synthesis.unique_facts)]
    found: list[Specific] = []
    for name, text in fields:
        if text:
            found += _field_specifics(name, text, evidence, summaries)
    return found


def to_flags(specifics: Iterable[Specific]) -> tuple[FidelityFlag, ...]:
    return tuple(
        FidelityFlag(s.field, s.kind, s.item, in_summaries=s.in_summaries, derived=s.derived)
        for s in specifics
        if not s.supported
    )


def check_synthesis(
    synthesis: ClusterSynthesisModel, evidence: SourceEvidence, summaries: SourceEvidence
) -> tuple[FidelityFlag, ...]:
    return to_flags(synthesis_specifics(synthesis, evidence, summaries))
