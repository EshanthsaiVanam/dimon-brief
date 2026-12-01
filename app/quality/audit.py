"""Weekly independent audit of a published brief.

An outside check that shares nothing with the pipeline's own editorial
reviewer: its own prompt (written separately from ``prompts.EDITORIAL_*``),
its own schema, its own paragraph numbering, and no cache. It reads the most
recent PUBLISHED brief (or a given date) and the source material the writer
had — cluster syntheses, article summaries / key facts, headlines and links,
rebuilt read-only from the database — and asks one question per paragraph:
is each claim supported, correctly attributed, and is the brief balanced
across the papers?

Model: by default NOT the writer's model. The editorial-review model is used
when it differs from the writer's (a model auditing its own prose shares its
blind spots); when both tasks route to the same model, that model is kept.
``--model`` overrides.

Scope (stated in every report): the audit checks the brief against the
STORED syntheses and summaries — the writer's input, which is what the
synthesis-fidelity step left — never the article text (purged after its
retention window, and never sent to a model here). An error introduced while
summarizing or synthesizing is therefore invisible to it; that stage is
covered by app/quality/fidelity.py at run time.

Output: ``data/reports/audit-<date>.md``; a short summary is emailed to the
owner only when email is enabled. Nothing is written to the database.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.briefing.composer import ClusterBundle, display_source
from app.briefing.roundup import ROUNDUP_HEADING
from app.config import Settings
from app.database import models as db
from app.llm.base import LLMProvider, safe_error_label
from app.quality.replay import read_only_session, reconstruct_day

logger = logging.getLogger(__name__)

AUDIT_PROMPT_VERSION = "independent-audit-v1"
MAX_BRIEF_CHARS = 80_000
AUDIT_SCOPE = (
    "This audit checks the brief against the stored cluster syntheses and "
    "article summaries (the writer's input, as left by the synthesis-fidelity "
    "step), not the article text. It cannot catch an error introduced while "
    "summarizing or synthesizing: a figure the synthesis got wrong reads as "
    "supported here. The run's 'Synthesis fidelity' report section covers that stage."
)
_MACHINE_SECTIONS = (ROUNDUP_HEADING, "## SOURCE HEALTH")
_FRAME_LINE = re.compile(
    r"(?i)^\s*(estimated reading time|sources successfully processed|articles reviewed|"
    r"story clusters)\b"
)

AUDIT_SYSTEM = (
    "You are an outside fact-checker hired once a week to audit a finished "
    "news briefing. You did not write or edit it and have no stake in it. "
    "You judge it ONLY against the source material supplied with it — never "
    "against your own knowledge of events — and you quote the briefing "
    "exactly when you report a problem."
)

AUDIT_PROMPT = """Audit the briefing below against its SOURCE MATERIAL.

Go through the briefing paragraph by paragraph ([P1], [P2], ...). For every
factual claim in a paragraph, ask three questions:

1. ACCURACY - Is the claim supported by the source material for that story?
   Figures, dates, names and quotations must appear in the material. A claim
   that adds detail the material does not contain is unsupported, however
   plausible it sounds.
2. ATTRIBUTION - Is the claim credited to the paper that actually reported
   it? Compare each linked paper with the story's article list. Flag
   reporting credited to the wrong paper, opinion presented as news, and
   claims only one paper made that are presented as settled fact.
3. BALANCE - Across the whole briefing, is each paper's contribution
   represented in proportion to what it reported? Flag a paper whose
   reporting is ignored, and contested framing given from one side only.

Score each dimension as an integer from 1 to 5:
5 = no problems found; 4 = minor slips; 3 = several problems a careful
reader would notice; 2 = serious problems; 1 = unreliable.

List every concrete problem in "problems", one per entry, in this form:
[P<n>] "<exact quote from the briefing>" - <what is wrong, and what the
material actually says>
Do not list matters of style. If nothing is wrong, return an empty list.
"summary": two or three plain sentences for the briefing's owner.

BRIEFING DATE: {date}

SOURCE MATERIAL ({stories} stories, {articles} articles):
{material}

BRIEFING (numbered paragraphs; machine-generated footers omitted):
{paragraphs}
"""


class AuditModel(BaseModel):
    """The auditor's verdict."""

    accuracy_score: int = Field(ge=1, le=5)
    attribution_score: int = Field(ge=1, le=5)
    balance_score: int = Field(ge=1, le=5)
    problems: list[str] = Field(default_factory=list)
    summary: str

    @property
    def lowest_score(self) -> int:
        return min(self.accuracy_score, self.attribution_score, self.balance_score)


class AuditError(Exception):
    """The audit could not run (nothing to audit, or the model call failed)."""


@dataclass(frozen=True)
class AuditResult:
    briefing_date: str
    status: str
    model: str
    path: Path
    audit: AuditModel
    emailed: bool


def numbered_paragraphs(markdown: str) -> list[str]:
    """The written part of the brief as ``[Pn] ...`` blocks (links kept for
    attribution; stats frame, headings and machine footers dropped)."""
    cut = len(markdown)
    for heading in _MACHINE_SECTIONS:
        index = markdown.find(heading)
        if index != -1:
            cut = min(cut, index)
    out: list[str] = []
    for block in re.split(r"\n\s*\n", markdown[:cut]):
        lines = [
            line
            for line in block.strip().splitlines()
            if line.strip() and not line.lstrip().startswith("#") and not _FRAME_LINE.match(line)
        ]
        if lines:
            out.append(f"[P{len(out) + 1}] " + "\n".join(lines))
    return out


def _material_block(rank: int, bundle: ClusterBundle) -> str:
    syn = bundle.synthesis
    papers = ", ".join(display_source(s) for s in sorted(bundle.cluster.sources))
    lines = [f"STORY {rank}: {syn.neutral_headline}", f"Papers: {papers}"]
    for label, value in (
        ("What happened", syn.what_happened),
        ("Why it matters", syn.why_it_matters),
        ("What's new", syn.whats_new),
        ("Framing", " ".join(x for x in (syn.emphasis_differences, syn.framing_differences) if x)),
        ("Uncertain", syn.uncertainties),
    ):
        if value and value.strip():
            lines.append(f"{label}: {value.strip()}")
    if syn.unique_facts:
        lines.append("Uniquely reported: " + " | ".join(syn.unique_facts))
    lines.append("Articles:")
    for article in bundle.cluster.articles:
        when = article.published_at.strftime("%Y-%m-%d") if article.published_at else "undated"
        lines.append(
            f"- {display_source(article.source_name)} ({article.article_type.value}, {when}): "
            f'"{article.headline}" {article.canonical_url or article.url}'
        )
        summary = bundle.summaries.get(article.url)
        if summary is not None:
            lines.append(f"  Paper's account: {summary.one_sentence_summary.strip()}")
            facts = [f.fact.strip() for f in summary.key_facts if f.fact.strip()]
            if facts:
                lines.append("  Facts: " + " | ".join(facts))
    return "\n".join(lines)


def build_audit_prompt(markdown: str, bundles: list[ClusterBundle], briefing_date: str) -> str:
    material = "\n\n".join(_material_block(i + 1, b) for i, b in enumerate(bundles))
    return AUDIT_PROMPT.format(
        date=briefing_date,
        stories=len(bundles),
        articles=sum(len(b.cluster.articles) for b in bundles),
        material=material,
        paragraphs="\n\n".join(numbered_paragraphs(markdown[:MAX_BRIEF_CHARS])),
    )


def render_audit_report(
    audit: AuditModel,
    *,
    briefing_date: str,
    status: str,
    model: str,
    stories: int,
    articles: int,
    papers: list[str],
    truncated: bool = False,
) -> str:
    lines = [
        f"# Independent audit — brief of {briefing_date}",
        "",
        f"- Brief status: {status}",
        f"- Auditor model: {model} (prompt {AUDIT_PROMPT_VERSION})",
        f"- Source material: {stories} stories, {articles} articles from "
        f"{', '.join(display_source(p) for p in papers) or 'no papers'}",
    ]
    if truncated:
        lines.append(
            f"- NOTE: the brief exceeded {MAX_BRIEF_CHARS:,} characters; the tail was not audited"
        )
    lines += ["", "## Scope", "", AUDIT_SCOPE]
    lines += [
        "",
        "## Scores",
        "",
        f"- Accuracy: {audit.accuracy_score}/5",
        f"- Attribution: {audit.attribution_score}/5",
        f"- Balance: {audit.balance_score}/5",
        "",
        "## Summary",
        "",
        audit.summary.strip() or "(none given)",
        "",
        f"## Problems ({len(audit.problems)})",
        "",
    ]
    lines += [f"- {p.strip()}" for p in audit.problems] or ["- None found."]
    lines.append("")
    return "\n".join(lines)


def _locate(session: Session, briefing_date: str | None) -> tuple[str, str, str, int]:
    """(date, status, markdown, run_id) of the brief to audit."""
    query = select(db.Briefing).order_by(db.Briefing.briefing_date.desc(), db.Briefing.id.desc())
    if briefing_date:
        brief = session.scalar(query.where(db.Briefing.briefing_date == briefing_date))
        if brief is None:
            raise AuditError(f"no brief stored for {briefing_date}")
    else:
        brief = session.scalar(query.where(db.Briefing.status.like("PUBLISHED%")))
        if brief is None:
            raise AuditError("no published brief to audit")
    run_id = session.scalar(
        select(func.max(db.CollectionRun.id))
        .join(db.StoryCluster, db.StoryCluster.run_id == db.CollectionRun.id)
        .where(db.CollectionRun.briefing_id == brief.id)
        .where(db.CollectionRun.run_date == brief.briefing_date)
    )
    if run_id is None:
        raise AuditError(f"no stored story material for the {brief.briefing_date} brief")
    path = Path(brief.markdown_path) if brief.markdown_path else None
    try:
        markdown = path.read_text(encoding="utf-8") if path and path.is_file() else ""
    except OSError:
        markdown = ""
    if not markdown.strip():
        raise AuditError(f"the {brief.briefing_date} brief file is missing")
    return brief.briefing_date, brief.status, markdown, int(run_id)


def default_audit_model(provider: LLMProvider) -> str:
    """The editorial-review model when it differs from the writer's, else the
    writer's (the same model then): the auditor should not be the model that
    wrote the prose. Either way that is the review route's model."""
    return provider.model_for("editorial_review")


def email_audit_summary(result: AuditResult, settings: Settings) -> bool:
    """Short summary through the existing SMTP path; never when disabled."""
    if not settings.enable_email:
        return False
    from app.delivery.email import send_email

    audit = result.audit
    subject = (
        f"Dimon Brief audit {result.briefing_date}: accuracy {audit.accuracy_score}/5, "
        f"attribution {audit.attribution_score}/5, balance {audit.balance_score}/5"
    )
    items = "".join(f"<li>{html.escape(p)}</li>" for p in audit.problems[:5])
    more = len(audit.problems) - 5
    body = (
        f"<p>{html.escape(audit.summary)}</p>"
        + (f"<ul>{items}</ul>" if items else "<p>No problems found.</p>")
        + (f"<p>…and {more} more.</p>" if more > 0 else "")
        + f"<p>Full report: data/reports/{html.escape(result.path.name)}</p>"
    )
    try:
        return bool(send_email(subject, body, settings))
    except Exception as exc:  # the report is already saved; never lose it to email
        logger.warning("audit summary email failed: %s", type(exc).__name__)
        return False


async def run_audit(
    settings: Settings,
    provider: LLMProvider,
    briefing_date: str | None = None,
    model: str | None = None,
) -> AuditResult:
    """Audit one brief; write the report; email the summary when enabled."""
    with read_only_session() as session:
        day, status, markdown, run_id = _locate(session, briefing_date)
        try:
            bundles = reconstruct_day(session, run_id, settings).bundles
        except Exception as exc:
            raise AuditError(
                f"could not rebuild the source material ({safe_error_label(exc)})"
            ) from exc
    chosen = model or default_audit_model(provider)
    try:
        audit = await provider.complete_structured(
            AuditModel,
            AUDIT_SYSTEM,
            build_audit_prompt(markdown, bundles, day),
            max_tokens=4000,
            model=chosen,
        )
    except Exception as exc:
        raise AuditError(f"audit call failed ({safe_error_label(exc)})") from exc

    papers = sorted({a.source_name for b in bundles for a in b.cluster.articles})
    text = render_audit_report(
        audit,
        briefing_date=day,
        status=status,
        model=chosen,
        stories=len(bundles),
        articles=sum(len(b.cluster.articles) for b in bundles),
        papers=papers,
        truncated=len(markdown) > MAX_BRIEF_CHARS,
    )
    reports_dir = settings.resolve(settings.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"audit-{day}.md"
    path.write_text(text, encoding="utf-8")
    result = AuditResult(day, status, chosen, path, audit, emailed=False)
    emailed = email_audit_summary(result, settings)
    logger.info(
        "audit of %s: accuracy %d, attribution %d, balance %d, %d problem(s)",
        day,
        audit.accuracy_score,
        audit.attribution_score,
        audit.balance_score,
        len(audit.problems),
    )
    return AuditResult(day, status, chosen, path, audit, emailed=emailed)
