"""Deterministic mock LLM provider for tests and offline synthetic runs.

Produces schema-valid output derived only from the prompt content (no
invented facts): summaries echo the first sentences of the supplied text.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.llm.base import LLMProvider, TokenUsage


def _first_sentences(text: str, n: int = 2) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(sentences[:n]).strip()


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class MockProvider(LLMProvider):
    name = "mock"
    model = "mock-model"

    def __init__(self) -> None:
        super().__init__(max_concurrency=8, timeout_seconds=10.0)

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        payload = self._fabricate(system, prompt)
        text = json.dumps(payload, ensure_ascii=False)
        return text, TokenUsage(_approx_tokens(system + prompt), _approx_tokens(text))

    def _fabricate(self, system: str, prompt: str) -> dict[str, Any]:
        """Build a plausible object for whichever schema the system message embeds."""
        schema_start = system.find("Schema: {")
        schema: dict[str, Any] = {}
        if schema_start != -1:
            try:
                schema = json.loads(system[schema_start + len("Schema: ") :])
            except json.JSONDecodeError:
                schema = {}
        props: dict[str, Any] = schema.get("properties", {})
        body = _extract_marked(prompt, "ARTICLE TEXT")
        headline = _extract_marked(prompt, "EVENT WORKING TITLE") or _extract_marked(
            prompt, "HEADLINE"
        )
        if not body:
            # Cluster-synthesis prompts carry per-article "Summary:" lines
            # instead of one article body; synthesize from those.
            summaries = re.findall(r"Summary:\s*(.+)", prompt)
            body = " ".join(summaries) if summaries else prompt
        if not headline:
            headline = _first_sentences(body, 1)[:120]
        summary = _first_sentences(body, 2) or "No content available."
        publications = [
            p.strip() for p in _extract_marked(prompt, "PUBLICATIONS").split(",") if p.strip()
        ]

        result: dict[str, Any] = {}
        for key, spec in props.items():
            result[key] = self._value_for(key, spec, headline, summary, body, publications)
        return result

    def _value_for(
        self,
        key: str,
        spec: dict[str, Any],
        headline: str,
        summary: str,
        body: str,
        publications: list[str],
    ) -> Any:
        t = spec.get("type")
        if "anyOf" in spec:
            first = spec["anyOf"][0]
            t = first.get("type")
            spec = first
        if key == "one_sentence_summary":
            return _first_sentences(body, 1) or headline
        if key in ("neutral_headline", "canonical_title"):
            return headline
        if key == "what_happened":
            return summary
        if key == "key_facts":
            return [
                {
                    "fact": _first_sentences(body, 1),
                    "source_support": "article text",
                    "confidence": 0.9,
                }
            ]
        if key == "entities":
            caps = re.findall(r"\b[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?\b", body)
            seen: list[str] = []
            for c in caps:
                if c not in seen:
                    seen.append(c)
            return seen[:5]
        if key == "publications_covering":
            return publications
        if key == "article_type":
            return "reporting"
        if key == "article_markdown":
            # A plausible one-article brief: prose plus every citation link
            # offered in the prompt, so citation validation is satisfiable.
            links = list(dict.fromkeys(re.findall(r"\[[^\]]+\]\(https?://[^)]+\)", body)))
            prose = (
                "The day's coverage centered on connected developments across "
                "markets and policy, with the publications broadly agreeing on "
                "the underlying facts while differing in emphasis. "
            ) * 45
            return f"{prose}{' '.join(links)}"
        if key == "takeaways":
            return ["Mock takeaway one.", "Mock takeaway two."]
        if key == "event_date":
            # The mock invents nothing: without a stated event date the
            # summary must carry null, not a fabricated string.
            return None
        if key == "clusters_checked":
            # The editorial reviewer must confirm every record it received;
            # echo each RECORD_ID found in the records block, as a diligent
            # reviewer would.
            return re.findall(r'"record_id":\s*"([^"]+)"', body)
        if t == "string":
            if spec.get("enum"):
                return spec["enum"][0]
            return (
                summary[:200]
                if "summary" in key or "matters" in key
                else f"Mock {key.replace('_', ' ')}."
            )
        if t == "number":
            return 0.5
        if t == "integer":
            return 1
        if t == "boolean":
            return True
        if t == "array":
            return []
        if t == "object":
            return {}
        return None


def _extract_marked(text: str, marker: str) -> str:
    """Pull `MARKER: value` or a fenced block following `MARKER:` from a prompt."""
    m = re.search(rf"{marker}:\s*(.+)", text)
    return m.group(1).strip() if m else ""
