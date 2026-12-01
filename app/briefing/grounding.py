"""Deterministic grounding check: every specific in the brief must come from
the material the writer was given.

The editorial reviewer catches invented specifics, but only some per pass —
the cached reviews show nearly every draft carrying 4-13 of them (figures,
quotations, "did not respond to requests for comment"). This check needs no
model: it extracts the brief's quantities and quotations and confirms each
appears in the writer's own source material. What it flags becomes a
required correction before the reviewer ever sees the brief, and a
correction that introduces a new one is rejected.

Deliberately narrow so it does not cry wolf: only quantity-like numbers
(percentages, money, decimals, counts >= 10), quotations of three or more
words, and a short list of stock phrases. Machine-generated parts of the
brief (stats header, roundup, SOURCE HEALTH) and link URLs are ignored.
"""

from __future__ import annotations

import contextlib
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

# Sections appended by code, not written by the model.
_MACHINE_SECTIONS = ("## ALSO ON THE FRONT AND BUSINESS PAGES", "## SOURCE HEALTH")
_HEADER_LINE = re.compile(r"(?im)^(estimated reading time|articles reviewed|story clusters)\b.*$")
_LINK = re.compile(r"\]\((?:https?://)?[^)\s]+\)")

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october|"
    "november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
)
# A number with its unit/scale, e.g. "$2.4 billion", "40%", "4.6mn", "1,300".
_QUANTITY = re.compile(
    r"(?P<cur>[$£€¥])?\s?(?P<num>\d[\d,]*(?:\.\d+)?)\s?"
    r"(?P<unit>%|percent\b|per cent\b|bn\b|billion\b|mn\b|million\b|m\b|"
    r"trillion\b|tn\b|bps\b|basis points\b)?",
    re.IGNORECASE,
)
_DAY_AFTER_MONTH = re.compile(rf"(?i)\b(?:{_MONTHS})\.?\s+$")
_LIST_NUMBER_BEFORE = re.compile(r"(?:^|\n)[#*\s-]*$")
_ORDINAL_AFTER = re.compile(r"^(?:st|nd|rd|th)\b", re.IGNORECASE)
# "Section 301", "S&P 500", "Boeing 737": a number naming a thing, not an amount.
_PROPER_BEFORE = re.compile(r"(?:[A-Z][\w&.-]*)\s$")
_QUOTE = re.compile(r"[\"“”]([^\"“”]{3,400})[\"“”]")

STOCK_PHRASES = (
    "did not respond to requests for comment",
    "did not respond to a request for comment",
    "did not immediately respond",
    "declined to comment",
    "could not be reached for comment",
)


@dataclass(frozen=True)
class GroundingCorpus:
    """The writer's material, normalized for lookup."""

    numbers: frozenset[str]
    text: str


def _norm_number(raw: str) -> str:
    value = raw.replace(",", "")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return value


def _norm_text(text: str) -> str:
    """Lowercased words only: quotes match whatever punctuation surrounds them
    ("…were." in the brief vs "…were," in the record)."""
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub("[\u2018\u2019'`]", "", text)
    text = re.sub(r"[^\w%$\s]", " ", text)
    return " ".join(text.split())


def _strings(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)


def build_corpus(material: Iterable[object]) -> GroundingCorpus:
    """From any mix of strings, dicts, lists, and pydantic models."""
    parts: list[str] = []
    for item in material:
        dumped = item.model_dump(mode="json") if hasattr(item, "model_dump") else item
        if isinstance(dumped, str) and dumped.lstrip().startswith(("{", "[")):
            with contextlib.suppress(ValueError):
                dumped = json.loads(dumped)
        parts.extend(_strings(dumped))
    text = "\n".join(parts)
    numbers = frozenset(_norm_number(m.group("num")) for m in _QUANTITY.finditer(text))
    return GroundingCorpus(numbers=numbers, text=_norm_text(text))


def corpus_from_bundles(bundles: Iterable[object]) -> GroundingCorpus:
    """Exactly what the writer saw: syntheses, article summaries, headlines."""
    material: list[object] = []
    for bundle in bundles:
        material.append(bundle.synthesis)  # type: ignore[attr-defined]
        material.extend(bundle.summaries.values())  # type: ignore[attr-defined]
        material.extend(a.headline for a in bundle.cluster.articles)  # type: ignore[attr-defined]
    return build_corpus(material)


def written_text(markdown: str) -> str:
    """The model-written part of the brief, without links or machine frames."""
    cut = len(markdown)
    for heading in _MACHINE_SECTIONS:
        index = markdown.find(heading)
        if index != -1:
            cut = min(cut, index)
    body = _HEADER_LINE.sub("", markdown[:cut])
    return _LINK.sub("]", body)


def _sentence_around(text: str, start: int, end: int) -> str:
    left = max(text.rfind(". ", 0, start), text.rfind("\n", 0, start)) + 1
    right_candidates = [i for i in (text.find(". ", end), text.find("\n", end)) if i != -1]
    right = min(right_candidates) + 1 if right_candidates else len(text)
    sentence = " ".join(text[left:right].split()).strip(" *")
    return sentence[:220] + ("…" if len(sentence) > 220 else "")


def _is_quantity(match: re.Match[str], text: str) -> bool:
    num = match.group("num")
    has_unit = bool(match.group("cur") or match.group("unit"))
    # Measured from the number itself: the match may begin with the space
    # before it, which would hide "Boeing 737" / "August 22" from the checks.
    before = text[: match.start("cur") if match.group("cur") else match.start("num")]
    after = text[match.end() :]
    if _ORDINAL_AFTER.match(after):
        return False
    # "## 11. Title" / "3) item": numbering, not a figure.
    if not has_unit and _LIST_NUMBER_BEFORE.search(before) and after[:1] in (".", ")"):
        return False
    if _DAY_AFTER_MONTH.search(before) and not has_unit:
        return False
    plain = num.replace(",", "")
    if not has_unit and "." not in plain:
        value = int(plain)
        if value < 10 or 1900 <= value <= 2099:
            return False
        if _PROPER_BEFORE.search(before):
            return False
    return True


def find_ungrounded(markdown: str, corpus: GroundingCorpus) -> list[str]:
    """Specifics in the written brief that the writer's material lacks.

    Each entry is phrased as a required correction for the correction pass.
    """
    text = written_text(markdown)
    issues: list[str] = []
    seen: set[str] = set()
    for match in _QUANTITY.finditer(text):
        if not _is_quantity(match, text):
            continue
        number = _norm_number(match.group("num"))
        if number in corpus.numbers or number in seen:
            continue
        seen.add(number)
        shown = match.group(0).strip()
        issues.append(
            f'Unsupported figure "{shown}" appears in no source record — remove it or '
            f'replace it with a figure the records give. Sentence: "'
            f'{_sentence_around(text, match.start(), match.end())}"'
        )
    for match in _QUOTE.finditer(text):
        quoted = match.group(1).strip()
        if len(quoted.split()) < 3:
            continue
        if _norm_text(quoted) in corpus.text:
            continue
        issues.append(
            f'Quotation "{quoted[:120]}" appears in no source record — remove the quote '
            "or paraphrase only what the records say, without quotation marks."
        )
    lowered = _norm_text(text)
    for phrase in STOCK_PHRASES:
        if phrase in lowered and phrase not in corpus.text:
            issues.append(f'"{phrase}" appears in no source record — remove that statement.')
    return issues


# Public names for the helpers other modules reuse (app/quality/fidelity.py
# checks syntheses with exactly these rules). The underscore names remain as
# aliases for existing callers.
QUANTITY = _QUANTITY
QUOTE = _QUOTE
is_quantity = _is_quantity
norm_number = _norm_number
norm_text = _norm_text
iter_strings = _strings
