"""Local dashboard (FastAPI + Jinja). Local-first: binds 127.0.0.1 by default.

Never renders secrets: the Settings page shows only nonsecret configuration,
and error surfaces show safe messages, not stack traces.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import markdown as md_lib
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, select

from app.config import get_settings
from app.database import models as db
from app.database.engine import init_database, session_scope

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

_run_state = {"running": False, "last_message": ""}


def _start_background_run(synthetic: bool = False) -> bool:
    if _run_state["running"]:
        return False

    def worker() -> None:
        from app.delivery.email import maybe_send_brief_email
        from app.pipeline import purge_expired_content, run_daily
        from app.scheduler.lock import RunLockedError, acquire_run_lock

        _run_state["running"] = True
        try:
            with acquire_run_lock():
                outcome = asyncio.run(run_daily(synthetic=synthetic))
                purge_expired_content()
                maybe_send_brief_email(outcome)
                _run_state["last_message"] = f"Run finished: {outcome.status.value}"
        except RunLockedError:
            _run_state["last_message"] = "Run skipped: another run is in progress."
        except Exception as exc:
            logger.exception("dashboard-triggered run failed")
            _run_state["last_message"] = f"Run failed: {type(exc).__name__}"
        finally:
            _run_state["running"] = False

    threading.Thread(target=worker, daemon=True).start()
    return True


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_database()
        from app.scheduler.schedule import build_scheduler

        scheduler = build_scheduler()
        scheduler.start()
        try:
            yield
        finally:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Dimon Brief", lifespan=lifespan)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> HTMLResponse:
        with session_scope() as session:
            latest_brief = session.scalar(
                select(db.Briefing).order_by(desc(db.Briefing.briefing_date)).limit(1)
            )
            recent_briefs = session.scalars(
                select(db.Briefing).order_by(desc(db.Briefing.briefing_date)).limit(10)
            ).all()
            last_run = session.scalar(
                select(db.CollectionRun).order_by(desc(db.CollectionRun.started_at)).limit(1)
            )
            sources = session.scalars(select(db.Source).order_by(db.Source.name)).all()
        return templates.TemplateResponse(
            request,
            "home.html",
            {
                "brief": latest_brief,
                "recent_briefs": recent_briefs,
                "last_run": last_run,
                "sources": sources,
                "run_state": _run_state,
                "settings": settings,
            },
        )

    @app.get("/quality", response_class=HTMLResponse)
    def quality_page(request: Request) -> HTMLResponse:
        from app.quality.scorecard import QualityThresholds, load_history

        limits = QualityThresholds(
            min_words=settings.quality_min_words,
            max_words=settings.quality_max_words,
            min_stories=settings.quality_min_stories,
            max_stories=settings.quality_max_stories,
            min_citations_per_source=settings.quality_min_citations_per_source,
            max_review_rounds=settings.quality_max_review_rounds,
        )
        history = load_history(settings.resolve(settings.reports_dir))
        return templates.TemplateResponse(
            request, "quality.html", {"history": history, "limits": limits}
        )

    @app.get("/api/quality/history")
    def quality_history() -> dict[str, object]:
        """Scorecards newest first, read-only (for trends and the terminal)."""
        from app.quality.scorecard import load_history

        return {"ok": True, "history": load_history(settings.resolve(settings.reports_dir))}

    @app.get("/api/brief/latest")
    def brief_latest() -> dict[str, object]:
        """The newest brief in the startup terminal's panel contract.

        Read-only; failures are a 200 ``{"ok": false, "error": ...}``.
        """
        from app.api.terminal_feed import load_latest_payload, refused

        try:
            return load_latest_payload()
        except Exception as exc:
            logger.warning("terminal feed failed (%s)", type(exc).__name__)
            return refused("the brief feed is unavailable")

    @app.post("/run-now")
    def run_now() -> RedirectResponse:
        _start_background_run(synthetic=False)
        return RedirectResponse("/", status_code=303)

    @app.post("/run-now-synthetic")
    def run_now_synthetic() -> RedirectResponse:
        _start_background_run(synthetic=True)
        return RedirectResponse("/", status_code=303)

    @app.get("/brief/{brief_id}", response_class=HTMLResponse)
    def brief_page(request: Request, brief_id: int) -> HTMLResponse:
        with session_scope() as session:
            brief = session.get(db.Briefing, brief_id)
            if brief is None:
                raise HTTPException(404, "brief not found")
        md_path = Path(brief.markdown_path)
        content_html = ""
        if md_path.exists():
            content_html = md_lib.markdown(
                md_path.read_text(encoding="utf-8"), extensions=["extra", "sane_lists", "toc"]
            )
        return templates.TemplateResponse(
            request, "brief.html", {"brief": brief, "content": content_html}
        )

    @app.get("/brief/{brief_id}/download/{fmt}")
    def download_brief(brief_id: int, fmt: str) -> FileResponse:
        with session_scope() as session:
            brief = session.get(db.Briefing, brief_id)
            if brief is None:
                raise HTTPException(404, "brief not found")
        path = Path(brief.markdown_path if fmt == "md" else brief.html_path)
        if not path.exists():
            raise HTTPException(404, "file not found")
        return FileResponse(path, filename=path.name)

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request) -> HTMLResponse:
        import json as _json

        from app.collectors.factiva_config import SOURCE_TO_KEY

        settings = get_settings()
        with session_scope() as session:
            latest_run = session.scalar(
                select(db.CollectionRun).order_by(desc(db.CollectionRun.started_at)).limit(1)
            )
            factiva_stats: dict[str, object] = {}
            if latest_run is not None:
                try:
                    metrics = _json.loads(latest_run.llm_metrics_json or "{}")
                    factiva_stats = metrics.get("factiva") or {}
                except ValueError:
                    factiva_stats = {}
        with session_scope() as session:
            sources = session.scalars(select(db.Source).order_by(db.Source.name)).all()
            counts = {
                s.id: session.scalar(
                    select(db.Article.id).where(db.Article.source_id == s.id).limit(1)
                )
                for s in sources
            }
            article_counts = {}
            for s in sources:
                from sqlalchemy import func

                article_counts[s.id] = (
                    session.scalar(
                        select(func.count(db.Article.id)).where(db.Article.source_id == s.id)
                    )
                    or 0
                )
        # Label each publication with how it is ingested today.
        via_factiva = {
            s.name: SOURCE_TO_KEY[s.name]
            for s in sources
            if s.name in SOURCE_TO_KEY
            and settings.ingestion_mode == "factiva_primary"
            and settings.enable_factiva
            and SOURCE_TO_KEY[s.name] in settings.factiva_publication_keys
        }
        return templates.TemplateResponse(
            request,
            "sources.html",
            {
                "sources": sources,
                "article_counts": article_counts,
                "has_any": counts,
                "via_factiva": via_factiva,
                "factiva": factiva_stats,
                "ingestion_mode": settings.ingestion_mode,
            },
        )

    @app.get("/runs", response_class=HTMLResponse)
    def runs_page(request: Request) -> HTMLResponse:
        import json as _json

        with session_scope() as session:
            runs = session.scalars(
                select(db.CollectionRun).order_by(desc(db.CollectionRun.started_at)).limit(30)
            ).all()
            metrics_by_run: dict[int, dict[str, object]] = {}
            for run in runs:
                try:
                    metrics_by_run[run.id] = _json.loads(run.llm_metrics_json or "{}")
                except ValueError:
                    metrics_by_run[run.id] = {}
            events_by_run: dict[int, list[db.RunEvent]] = {}
            for run in runs[:10]:
                events_by_run[run.id] = list(
                    session.scalars(
                        select(db.RunEvent)
                        .where(db.RunEvent.run_id == run.id)
                        .order_by(db.RunEvent.timestamp)
                        .limit(50)
                    ).all()
                )
        return templates.TemplateResponse(
            request,
            "runs.html",
            {"runs": runs, "events_by_run": events_by_run, "metrics_by_run": metrics_by_run},
        )

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> HTMLResponse:
        s = get_settings()
        # Nonsecret configuration only. Secrets are shown as configured/not-configured.
        display: dict[str, object] = {
            "Environment": s.app_env,
            "Timezone": s.app_timezone,
            "Daily run time": s.daily_run_time,
            "LLM provider": "Claude Code CLI (subscription)"
            if s.llm_provider == "claude_cli"
            else s.llm_provider,
            "Model": s.active_model,
            "Max articles per source": s.max_articles_per_source,
            "Max total articles": s.max_total_articles,
            "Brief target words": f"{s.brief_target_min_words}-{s.brief_target_max_words}",
            "Temp retention (hours)": s.temp_article_retention_hours,
            "Email delivery": "enabled" if s.enable_email else "disabled",
            "Headless collection": s.headless_after_initial_auth,
        }
        claude_display: dict[str, object] = {}
        if s.llm_provider == "claude_cli":
            claude_display = _claude_status_display(s)
        else:
            display["Anthropic API key"] = (
                "configured" if s.anthropic_api_key.get_secret_value() else "not set"
            )
            display["OpenAI API key"] = (
                "configured" if s.openai_api_key.get_secret_value() else "not set"
            )
        return templates.TemplateResponse(
            request,
            "settings.html",
            {"display": display, "claude": claude_display, "weights": s.ranking_weights},
        )

    return app


def _claude_status_display(s: object) -> dict[str, object]:
    """Nonsecret Claude CLI status for the dashboard. Never shows tokens,
    credential paths, email addresses, or raw command output."""
    import asyncio as _asyncio

    from app.config import Settings
    from app.llm.claude_capabilities import detect_capabilities, get_auth_status
    from app.llm.claude_errors import ClaudeCLIError

    assert isinstance(s, Settings)
    info: dict[str, object] = {
        "Provider": "Claude Code CLI (subscription — no API key)",
        "Model": s.claude_model or "Claude Code default",
        "Final editorial review": "enabled" if s.claude_enable_final_review else "disabled",
        "Degraded brief mode": "enabled" if s.enable_degraded_brief else "disabled",
        "API fallback": "disabled" if not s.enable_api_providers else "ENABLED (advanced)",
        "Articles per batch": s.claude_articles_per_batch,
        "Max concurrent processes": s.claude_max_concurrent_processes,
    }
    try:
        caps = _asyncio.run(detect_capabilities(s.claude_binary))
        info["Installed"] = f"yes ({caps.version})"
        info["Noninteractive JSON"] = "supported" if caps.usable else "NOT supported"
        info["JSON Schema"] = "native" if caps.supports_json_schema else "prompt fallback"
        info["Tool restriction"] = (
            "supported" if caps.supports_tool_restrictions else "NOT supported"
        )
        auth = _asyncio.run(get_auth_status(s.claude_binary))
        if not auth.available:
            info["Authentication"] = "status not exposed by CLI"
        elif auth.logged_in:
            info["Authentication"] = f"logged in ({auth.subscription_type or 'unknown plan'})"
        else:
            info["Authentication"] = "NOT logged in — run 'claude' and sign in"
    except ClaudeCLIError as exc:
        info["Installed"] = f"NO ({exc.category.value})"
    except Exception:
        info["Installed"] = "status check failed"
    return info
