"""Dimon Brief command-line interface.

python -m app.cli setup
python -m app.cli auth-init [--source factiva]
python -m app.cli doctor [--source factiva] [--skip-live-claude-test]
python -m app.cli run-daily [--synthetic] [--resume]
python -m app.cli run-source factiva [--dry-run] [--limit 2]
python -m app.cli generate-brief
python -m app.cli purge-expired
python -m app.cli replay-briefs [--days 5] [--mock]
python -m app.cli audit-brief [--latest | --date YYYY-MM-DD] [--mock]
python -m app.cli serve
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.config import PROJECT_ROOT, get_settings
from app.logging_setup import setup_logging

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_WARNINGS = 2


def cmd_setup(_: argparse.Namespace) -> int:
    from app.database.engine import init_database

    settings = get_settings()
    settings.ensure_directories()
    init_database()
    print("Data directories created and database initialized.")
    print(f"  Database: {settings.database_url}")
    print(f"  Browser profile: {settings.browser_profile_dir}")
    if settings.llm_provider == "claude_cli":
        print("LLM: Claude Code CLI (your Claude subscription — no API key needed).")
        print("  If you have not signed in yet, run 'claude' once and complete the")
        print("  official login flow, then verify with: python -m app.cli doctor")
    elif settings.llm_provider == "offline":
        print("LLM: offline (extractive digest, no account needed).")
        print("  For full synthesis set LLM_PROVIDER=claude_cli — see README.")
    if settings.collector == "factiva":
        print("Next: python -m app.cli doctor, then python -m app.cli auth-init")
    else:
        print("Next: python -m app.cli run-daily   (public RSS feeds, no credentials)")
    return EXIT_OK


def cmd_auth_init(args: argparse.Namespace) -> int:
    from app.auth.initialize import run_auth_init

    return asyncio.run(run_auth_init(only_source=args.source))


def cmd_doctor(args: argparse.Namespace) -> int:
    """Environment health check. Never prints secret values."""
    from importlib.util import find_spec

    problems = 0
    settings = get_settings()
    print("Dimon Brief doctor\n" + "=" * 40)

    print(f"[ok] Python {sys.version.split()[0]}")
    for module in ("fastapi", "sqlalchemy", "playwright", "httpx", "trafilatura", "feedparser"):
        if find_spec(module) is None:
            print(f"[!!] missing package: {module}")
            problems += 1
    else:
        print("[ok] required packages importable")

    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        print("[ok] .env file found")
    else:
        # Defaults are a complete RSS + offline configuration; .env is only
        # needed to change them (Claude CLI, Factiva, email, ...).
        print("[--] no .env file — using defaults (copy .env.example to customize)")
    print(f"[ok] collector: {settings.collector}")

    provider = settings.llm_provider
    if provider in ("anthropic", "openai") and not settings.enable_api_providers:
        print(f"[!!] LLM_PROVIDER={provider} requires ENABLE_API_PROVIDERS=true (advanced)")
        problems += 1
    elif provider == "anthropic" and not settings.anthropic_api_key.get_secret_value():
        print("[!!] LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is empty")
        problems += 1
    elif provider == "openai" and not settings.openai_api_key.get_secret_value():
        print("[!!] LLM_PROVIDER=openai but OPENAI_API_KEY is empty")
        problems += 1
    else:
        print(f"[ok] LLM provider: {provider} (model: {settings.active_model})")

    if provider == "claude_cli":
        from app.llm.claude_doctor import claude_doctor_report

        run_live = not getattr(args, "skip_live_claude_test", False)
        lines, claude_problems = asyncio.run(claude_doctor_report(settings, run_live))
        for line in lines:
            print(line)
        problems += claude_problems

    if settings.collector == "factiva":
        profile = settings.resolve(settings.browser_profile_dir)
        if profile.exists() and any(profile.iterdir()):
            print("[ok] browser profile exists (auth-init has been run)")
        else:
            print("[--] browser profile empty — run: python -m app.cli auth-init")

    source = getattr(args, "source", None)
    if (
        settings.collector == "factiva"
        and source in (None, "factiva")
        and settings.ingestion_mode == "factiva_primary"
    ):
        problems += _doctor_factiva(
            settings,
            check_live=source == "factiva",
            headed=bool(getattr(args, "headed", False)),
        )

    try:
        from app.database.engine import get_engine

        with get_engine().connect():
            pass
        print("[ok] database reachable")
    except Exception as exc:
        print(f"[!!] database error: {type(exc).__name__}")
        problems += 1

    try:
        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--dry-run", "chromium"],
            capture_output=True,
            timeout=30,
            text=True,
        )
        installed = (
            "is already installed" in (result.stdout + result.stderr) or result.returncode == 0
        )
        print(
            "[ok] playwright chromium available"
            if installed
            else "[--] run: python -m playwright install chromium"
        )
    except Exception:
        print("[--] could not verify playwright browsers")

    print("=" * 40)
    print("No blocking problems found." if problems == 0 else f"{problems} problem(s) found.")
    return EXIT_OK if problems == 0 else EXIT_FAILED


def _doctor_factiva(settings, check_live: bool, headed: bool = False) -> int:
    """Report Factiva ingestion configuration and, with --source factiva,
    whether the saved session actually reaches the Newsstand."""
    from app.collectors.factiva_config import PUBLICATIONS

    problems = 0
    keys = settings.factiva_publication_keys
    print(f"[ok] Ingestion mode: {settings.ingestion_mode}")
    if not settings.enable_factiva:
        print("[!!] ENABLE_FACTIVA=false but ingestion mode is factiva_primary")
        return 1
    print(
        "[ok] Factiva publications: "
        + ", ".join(PUBLICATIONS[k].display_name for k in keys if k in PUBLICATIONS)
    )
    print(f"[ok] Factiva sections: {', '.join(settings.factiva_section_list)}")
    print(f"[ok] Direct NY Post: {'enabled' if settings.enable_direct_nypost else 'disabled'}")
    direct_on = [
        name
        for name in ("wsj", "ny_times", "washington_post", "financial_times")
        if settings.direct_enabled(name)
    ]
    print(
        "[ok] Direct WSJ/NYT/WaPo/FT: disabled (Factiva-backed)"
        if not direct_on
        else f"[--] Direct adapters also enabled: {', '.join(direct_on)}"
    )
    print(
        "[ok] Model routing: selection="
        f"{settings.claude_selection_model}, summary={settings.claude_article_summary_model}, "
        f"synthesis={settings.claude_cluster_synthesis_model}, "
        f"composition={settings.claude_brief_composition_model}, "
        f"review={settings.claude_editorial_review_model}"
    )

    print(f"[ok] Factiva entry URL (auth): {settings.factiva_entry_url}")
    print(f"[ok] Factiva start URL (collection): {settings.factiva_start_url}")

    # Presence only — the value is never read here, printed, or logged. Without
    # stored credentials an unattended run CANNOT sign back in when the session
    # lapses, and nothing used to say so anywhere (2026-08-12).
    from app.auth.credentials import load_ut_credentials

    try:
        has_credentials = load_ut_credentials() is not None
    except Exception as exc:
        has_credentials = False
        print(f"[!!] UT credential store unreadable ({type(exc).__name__})")
        problems += 1
    if has_credentials:
        print("[ok] UT credentials stored: yes (unattended UT SSO sign-in possible)")
    else:
        print(
            "[!!] UT credentials stored: NO — when the Factiva session lapses the "
            "daily run cannot sign back in. Fix: python -m app.cli auth-store"
        )
        problems += 1

    if not check_live:
        print("[--] Factiva session not probed (use: doctor --source factiva)")
        return problems

    from app.auth.session_state import load_cookies, state_path, summarize_cookies
    from app.collectors.factiva_browser import PlaywrightFactivaSource
    from app.collectors.factiva_parser import PageKind
    from app.collectors.factiva_session import (
        SessionStatus,
        SessionVerdict,
        classify_session,
        format_diagnostics,
    )

    saved = load_cookies(settings)
    if saved:
        print(f"[ok] Saved browser session: {summarize_cookies(saved)}")
    else:
        print(
            f"[--] No saved browser session ({state_path(settings).name} missing) — "
            "run auth-init to create it"
        )

    async def probe() -> tuple[SessionVerdict, int]:
        """Reuse the saved profile + cookies, open the Factiva URL, and
        inspect EVERY open page (Factiva may land in a new tab or popup)."""
        source = PlaywrightFactivaSource(settings, headless=not headed)
        async with source:
            await source.open_start_page()
            return classify_session(await source.page_observations()), source.restored_cookies

    try:
        verdict, restored = asyncio.run(probe())
    except Exception as exc:
        print(f"[!!] Factiva page could not be opened: {type(exc).__name__}")
        return problems + 1

    print(f"[ok] Restored {restored} cookie(s) into the browser context")

    print("--- Factiva session diagnostics (sanitized host/path only) ---")
    for line in format_diagnostics(verdict):
        print(f"    {line}")
    print("--------------------------------------------------------------")

    if verdict.status == SessionStatus.AUTHENTICATED:
        print(f"[ok] Factiva session active at {verdict.selected_location}")
    elif verdict.status == SessionStatus.AUTH_REQUIRED:
        location = verdict.selected_location or ""
        if "idp" in location or "login.utexas.edu" in location:
            # Landing on the SSO endpoint means the UT/EZproxy session cookies
            # are gone — they are session-scoped and do not survive a browser
            # restart unless auth-init saved them.
            print(
                "[!!] Redirected to UT single sign-on: the EZproxy/Shibboleth session is "
                "not active in this browser context.\n"
                "     UT session cookies expire (typically a few hours) and are not "
                "restored by the profile alone.\n"
                "     Fix: python -m app.cli auth-init --source factiva\n"
                "     (auth-init now saves the session so later runs reuse it; if this "
                "keeps happening immediately after signing in, retry with "
                "'doctor --source factiva --headed' to watch the redirect.)"
            )
        else:
            print(
                "[!!] Factiva needs reauthentication — run: "
                "python -m app.cli auth-init --source factiva"
            )
        problems += 1
    elif verdict.status == SessionStatus.LAYOUT_CHANGED:
        # Authenticated, but the DOM is unfamiliar. Not an auth problem.
        print(
            f"[--] Factiva is loaded at {verdict.selected_location} but its layout was not "
            "recognized. The session is fine; collection may need selector updates.\n"
            "     Next: python -m app.cli run-source factiva --dry-run"
        )
    elif verdict.selected_kind == PageKind.CHALLENGE:
        print("[!!] Factiva presented a verification challenge — stop and sign in manually")
        problems += 1
    else:
        print("[!!] No open page resembled Factiva. Check the network and the start URL.")
        problems += 1
    return problems


def _print_outcome(outcome: object) -> int:
    from app.domain.enums import RunStatus
    from app.pipeline import RunOutcome

    assert isinstance(outcome, RunOutcome)
    print(f"Run {outcome.run_id}: {outcome.status.value}")
    print(f"  Articles: {outcome.article_count}  Clusters: {outcome.cluster_count}")
    if outcome.briefing_status:
        print(f"  Brief status: {outcome.briefing_status.value}")
    if outcome.usage:
        print(f"  LLM usage: {outcome.usage}")
    for msg in outcome.messages:
        print(f"  ! {msg}")
    if outcome.status == RunStatus.FAILED:
        return EXIT_FAILED
    if outcome.status == RunStatus.COMPLETED_WITH_WARNINGS:
        return EXIT_WARNINGS
    return EXIT_OK


def cmd_run_daily(args: argparse.Namespace) -> int:
    from app.database.engine import init_database
    from app.delivery.email import maybe_send_brief_email
    from app.pipeline import purge_expired_content, run_daily
    from app.scheduler.lock import RunLockedError, acquire_run_lock

    init_database()
    try:
        with acquire_run_lock():
            outcome = asyncio.run(
                run_daily(synthetic=args.synthetic, resume=getattr(args, "resume", False))
            )
            purge_expired_content()
            maybe_send_brief_email(outcome)
    except RunLockedError as exc:
        print(f"BLOCKED: {exc}")
        return EXIT_FAILED
    return _print_outcome(outcome)


def cmd_run_source(args: argparse.Namespace) -> int:
    from app.database.engine import init_database
    from app.pipeline import run_daily

    init_database()
    if args.source == "factiva":
        return _run_factiva_source(args)
    outcome = asyncio.run(run_daily(synthetic=args.synthetic, only_source=args.source))
    return _print_outcome(outcome)


def _dump_factiva_dom(
    settings,
    headed: bool,
    url: str | None = None,
    wait: float | None = None,
    click: str | None = None,
    search: bool = False,
    article: bool = False,
    view_all: str | None = None,
) -> int:
    """Write a sanitized structure outline of the live Factiva page.

    Structure only — element shapes, control labels, link paths, frames. No
    article prose is captured, and output goes to the git-ignored temp area.
    """
    from datetime import UTC, datetime

    from app.collectors.factiva_browser import PlaywrightFactivaSource
    from app.collectors.factiva_probe import format_outline, summarize_dom

    async def probe() -> list[tuple[str, str]]:
        source = PlaywrightFactivaSource(settings, headless=not headed)
        async with source:
            await source.open_start_page()  # establishes the session
            render_wait = wait if wait is not None else 25.0
            if article:
                # Open a headline the way a reader does, so the article view's
                # shape can be read (extraction currently finds no body text).
                await source._await_render(wait_seconds=render_wait)
                if not await source.click_first_article():
                    print("Could not find a headline to open.")
                await source._await_render(wait_seconds=render_wait)
            elif view_all:
                # Outline a column's View All results page: its rows are
                # collected but their triggers cannot be found again at
                # retrieval time, and only their real markup can say why.
                import contextlib as _contextlib

                from app.collectors.factiva_config import resolve_publication_keys

                keys = resolve_publication_keys(view_all)
                key = keys[0] if keys else view_all
                await source._await_render(wait_seconds=render_wait)
                await source.select_section(key, "Front Page")
                opened = await source.open_view_all(key)
                if not opened:
                    print("View All could not be opened.")
                await source._await_render(wait_seconds=render_wait)
                tab = getattr(source, "_view_all_page", None)
                if tab is not None:
                    with _contextlib.suppress(Exception):
                        return [(str(tab.url), str(await tab.content()))]
            elif search:
                # Run the real FT search and outline its results page, which
                # is what the attribution logic has to read.
                from app.collectors.factiva_config import get_publication
                from app.collectors.factiva_search import build_source_query

                codes = (
                    settings.factiva_ft_source_codes or get_publication("ft").search_source_codes
                )
                query = build_source_query(codes)
                print(f"Running search: {query}")
                if not await source.run_search(
                    query,
                    date_range=settings.factiva_search_date_range,
                    sort=settings.factiva_search_sort,
                ):
                    print("The search did not return a results page.")
                await source._await_render(wait_seconds=render_wait)
            elif click:
                # Drive the SPA the way a user does: some screens (the /sb/
                # search page) only boot when reached via their nav control,
                # not by direct URL navigation.
                clicked = await source.click_nav_text(click)
                if not clicked:
                    print(f"Could not find a control with text '{click}' to click.")
                await source._await_render(wait_seconds=render_wait)
            elif url:
                await source.open_url(url)
                await source._await_render(wait_seconds=render_wait)
            return await source.frame_snapshots()

    try:
        snapshots = asyncio.run(probe())
    except Exception as exc:
        print(f"Could not open Factiva: {type(exc).__name__}")
        return EXIT_FAILED
    if not snapshots:
        print("No page content was captured.")
        return EXIT_FAILED

    reports = []
    for index, (url, html) in enumerate(snapshots):
        outline = summarize_dom(html, url)
        outline.frame_count = len(snapshots)
        outline.frame_locations = [
            __import__("app.collectors.factiva_session", fromlist=["sanitize_url"]).sanitize_url(u)
            for u, _ in snapshots
        ]
        header = f"===== FRAME {index} =====" if len(snapshots) > 1 else "===== PAGE ====="
        reports.append(f"{header}\n{format_outline(outline)}")
    report = "\n\n".join(reports)

    out_dir = settings.resolve(settings.temp_dir) / "factiva-dom"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"dom-outline-{stamp}.txt"
    path.write_text(report, encoding="utf-8")

    # A cp1252 console cannot print every character a live page uses; the
    # probe must never crash over an ellipsis it captured.
    import contextlib as _contextlib
    import sys as _sys

    with _contextlib.suppress(Exception):
        _sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    print(report)
    print(f"\nSaved to: {path}")
    print("This is structure only (no article text) and is safe to share for selector work.")
    return EXIT_OK


def _run_factiva_source(args: argparse.Namespace) -> int:
    """Factiva-only run. --dry-run reports metadata without opening articles;
    --limit N caps full extraction per publication for graduated live tests."""
    from app.collectors.factiva import FactivaCollector
    from app.collectors.factiva_browser import PlaywrightFactivaSource
    from app.database.engine import get_session_factory
    from app.llm import get_provider

    settings = get_settings()
    settings.ensure_directories()
    dry_run = bool(getattr(args, "dry_run", False))
    limit = getattr(args, "limit", None)

    provider = None
    if not getattr(args, "no_selection", False):
        try:
            provider = get_provider(settings)
        except Exception as exc:
            print(f"LLM provider unavailable ({type(exc).__name__}); using heuristic selection.")

    headed = bool(getattr(args, "headed", False))
    if getattr(args, "dump_dom", False):
        return _dump_factiva_dom(
            settings,
            headed,
            url=getattr(args, "url", None),
            wait=getattr(args, "wait", None),
            click=getattr(args, "click", None),
            search=bool(getattr(args, "search", False)),
            article=bool(getattr(args, "article", False)),
            view_all=getattr(args, "view_all", None),
        )

    engine = FactivaCollector(
        settings=settings,
        page_source=PlaywrightFactivaSource(settings, headless=not headed if headed else None),
        provider=provider,
        session_factory=get_session_factory(),
        dry_run=dry_run,
        limit_per_publication=limit,
    )

    async def run() -> None:
        for key in settings.factiva_publication_keys:
            await engine.results_for(key)

    asyncio.run(run())
    stats = engine.stats

    print("\nFactiva run report" + (" (DRY RUN — no article text retrieved)" if dry_run else ""))
    print("=" * 62)
    print(f"Session reachable: {'yes' if stats.connected else 'NO'}")
    if stats.safe_error:
        print(f"Session note: {stats.safe_error}")
    for edition in stats.editions:
        print(f"\n  {edition.display_name or edition.publication_key}")
        print(f"    Edition date:      {edition.edition_date or 'not found'}")
        if edition.collection_method == "search":
            print(f"    Collected via:     Factiva search ({edition.search_query or 'no query'})")
        print(f"    Sections found:    {', '.join(edition.sections_found) or 'none'}")
        if edition.sections_missing:
            print(f"    Sections missing:  {', '.join(edition.sections_missing)}")
        print(
            f"    Listings:          {edition.listings_collected} "
            f"({edition.listings_after_dedupe} after dedupe)"
        )
        if edition.section_counts:
            print(
                "    Per section:       "
                + ", ".join(f"{name}={count}" for name, count in edition.section_counts.items())
            )
        print(f"    Selected:          {edition.articles_selected}")
        if not dry_run:
            print(f"    Extracted:         {edition.articles_extracted}")
        if edition.safe_error:
            print(f"    Note:              {edition.safe_error}")
        # Headlines are metadata, not article text. Printing a few makes a
        # wrong-column read obvious at a glance instead of only in the counts.
        for headline in edition.sample_headlines[:3]:
            print(f"      · {headline[:88]}")
        if edition.excluded_samples:
            print("    Top excluded:")
            for excluded in edition.excluded_samples:
                print(f"      x {excluded[:88]}")
    print("=" * 62)
    overlaps = stats.shared_documents()
    for first, second, count in overlaps:
        print(
            f"ATTRIBUTION FAILURE: {count} article(s) appear under both {first} and "
            f"{second}. One publication's reporting was read as another's; do not "
            "trust this run."
        )
        # Same headline under both = contamination. Different headlines under
        # one id = the id is not unique, and the overlap is an artefact.
        for document_id, first_headline, second_headline in stats.shared_document_examples(
            first, second
        ):
            print(f"  id {document_id}")
            print(f"    {first:<5} {first_headline[:72]}")
            print(f"    {second:<5} {second_headline[:72]}")
    if not stats.connected:
        print("Factiva could not be reached. If the session expired, run:")
        print("  python -m app.cli auth-init --source factiva")
        return EXIT_FAILED
    if not stats.editions:
        return EXIT_FAILED
    if overlaps:
        return EXIT_FAILED  # never report a contaminated run as a success
    return EXIT_OK if (dry_run or stats.total_extracted) else EXIT_WARNINGS


def cmd_run_scheduled(args: argparse.Namespace) -> int:
    """Production entry point for Windows Task Scheduler.

    Same pipeline, caching, review, and gates as run-daily — plus catch-up
    skip (safe to fire at every logon), whole-loop overlap locking, bounded
    retries with backoff, an auth preflight, timing telemetry in the run
    report, and an alert when the day still ends FAILED.
    """
    from app.database.engine import init_database
    from app.delivery.email import maybe_send_brief_email
    from app.pipeline import purge_expired_content
    from app.scheduler.production import run_scheduled

    init_database()
    report = run_scheduled(trigger=getattr(args, "trigger", "manual"))
    if report.skipped:
        print(f"SKIPPED: {report.skipped_reason}")
        return EXIT_OK
    if report.outcome is None:
        print("FAILED: every attempt crashed; see logs and data/alerts/")
        return EXIT_FAILED
    purge_expired_content()
    maybe_send_brief_email(report.outcome)
    print(f"  retries: {report.retry_count}  auth preflight: {report.auth_preflight}")
    return _print_outcome(report.outcome)


def cmd_watchdog(args: argparse.Namespace) -> int:
    """Classify today's scheduled run and alert on anything but success.

    A silently skipped morning run is not acceptable: 'never started',
    'started but failed', and 'completed as draft' all produce a recorded
    alert; 'still running' and 'ok' are logged without noise.
    """
    from app.scheduler.watchdog import ALERT_KINDS, run_watchdog

    verdict = run_watchdog()
    print(f"watchdog: {verdict.kind} — {verdict.message}")
    if verdict.kind in ("never_started", "failed"):
        return EXIT_FAILED
    if verdict.kind in ALERT_KINDS:
        return EXIT_WARNINGS  # draft_review: alerted, but expected-manual state
    return EXIT_OK


def cmd_auth_store(args: argparse.Namespace) -> int:
    """Prompt for UT credentials (hidden input) and save them to the OS keyring.

    Nothing is echoed, logged, or written to a file; the values go straight
    into the Windows Credential Manager. Duo is untouched — only the SSO
    password form is ever auto-filled from this store.
    """
    import getpass

    from app.auth.credentials import store_ut_credentials

    eid = input("UT EID: ").strip()
    password = getpass.getpass("UT password (hidden): ")
    try:
        store_ut_credentials(eid, password)
    except ValueError as exc:
        print(f"Not stored: {exc}")
        return EXIT_FAILED
    print(
        "Stored in the Windows Credential Manager. The daily run will now sign "
        "back in through UT SSO automatically; Duo still uses your trusted "
        "device and is never automated."
    )
    return EXIT_OK


def cmd_auth_clear(args: argparse.Namespace) -> int:
    from app.auth.credentials import clear_ut_credentials

    if clear_ut_credentials():
        print("Stored UT credentials removed from the OS keyring.")
    else:
        print("No stored UT credentials found.")
    return EXIT_OK


def cmd_purge_synthetic(args: argparse.Namespace) -> int:
    """Delete synthetic test articles (and their dependents) from the DB.

    Synthetic fixtures written by --synthetic dev runs share dates with real
    articles; a regenerated brief composed over the mix shipped fabricated
    stories. This removes every article whose URL carries the synthetic
    marker, with its temporary text, summary, and cluster memberships.
    """
    from sqlalchemy import delete, or_, select

    from app.briefing.validator import SYNTHETIC_URL_MARKER
    from app.database import models as db
    from app.database.engine import init_database, session_scope

    init_database()
    marker = f"%{SYNTHETIC_URL_MARKER}%"
    with session_scope() as session:
        ids = list(
            session.scalars(
                select(db.Article.id).where(
                    or_(db.Article.url.like(marker), db.Article.canonical_url.like(marker))
                )
            )
        )
        if not ids:
            print("No synthetic articles found.")
            return EXIT_OK
        for table in (db.TemporaryArticleContent, db.ArticleSummary, db.ClusterMembership):
            session.execute(delete(table).where(table.article_id.in_(ids)))
        session.execute(delete(db.Article).where(db.Article.id.in_(ids)))
    print(f"Deleted {len(ids)} synthetic article(s) and their dependent rows.")
    return EXIT_OK


def cmd_generate_brief(args: argparse.Namespace) -> int:
    """Regenerate today's brief from already-collected articles (no collection)."""
    from app.brief_regen import regenerate_brief

    ok = asyncio.run(regenerate_brief())
    return EXIT_OK if ok else EXIT_FAILED


def cmd_email_test(_: argparse.Namespace) -> int:
    """Send a styled test email to verify SMTP settings end to end."""
    from app.delivery.email import recipient_list, send_email
    from app.delivery.newsletter import render_newsletter_html

    settings = get_settings()
    if not settings.enable_email:
        print(
            "Email is disabled. Set ENABLE_EMAIL=true plus SMTP_HOST, SMTP_USERNAME, "
            "SMTP_PASSWORD, EMAIL_FROM and EMAIL_TO in .env (Gmail: smtp.gmail.com, "
            "port 587, an App Password — not your account password)."
        )
        return EXIT_FAILED
    recipients = recipient_list(settings)
    if not (settings.smtp_host and settings.email_from and recipients):
        print("Email is enabled but SMTP settings are incomplete; check .env.")
        return EXIT_FAILED

    sample = (
        "# DIMON BRIEF\n\n## Email Delivery Test\n\n"
        "Estimated reading time: 1 minute\n\n"
        "## This Is a Test of the Newsletter Pipeline\n\n"
        "If you are reading this with a serif masthead, ruled section "
        "headers, and styled links, HTML delivery works end to end.\n\n"
        "## TAKEAWAYS\n\n- SMTP settings are valid.\n- The newsletter "
        "template renders in your mail client.\n"
    )
    html = render_newsletter_html(sample, footer_note="Test message — no brief attached.")
    if send_email("Dimon Brief — email delivery test", html, settings):
        pretty = ", ".join(recipients)
        print(f"Test email sent to: {pretty}")
        return EXIT_OK
    print("Send failed — see the log line above for the error class (credentials? port?).")
    return EXIT_FAILED


def cmd_send_brief_email(args: argparse.Namespace) -> int:
    """Email a day's brief as the full newsletter (published briefs only by default)."""
    from app.database.engine import init_database
    from app.delivery.brief_email import send_brief_newsletter

    init_database()
    result = send_brief_newsletter(args.date, allow_draft=args.allow_draft)
    print(("SENT: " if result.sent else "NOT SENT: ") + result.reason)
    return EXIT_OK if result.sent else EXIT_FAILED


def cmd_publish_web(args: argparse.Namespace) -> int:
    """Upload a day's brief to the reader website (published briefs only by default)."""
    from app.database.engine import init_database
    from app.delivery.web_publish import fetch_web_subscribers, publish_brief_to_web

    init_database()
    result = publish_brief_to_web(args.date, allow_draft=args.allow_draft)
    print(("PUBLISHED: " if result.sent else "NOT PUBLISHED: ") + result.reason)
    if result.sent:
        count = len(fetch_web_subscribers())
        print(f"  site subscriber list: {count} email(s)")
    return EXIT_OK if result.sent else EXIT_FAILED


def cmd_purge_expired(_: argparse.Namespace) -> int:
    from app.database.engine import init_database
    from app.pipeline import purge_expired_content

    init_database()
    count = purge_expired_content()
    print(f"Purged {count} expired temporary items.")
    return EXIT_OK


def cmd_replay_briefs(args: argparse.Namespace) -> int:
    """Re-run writing + review over the last N stored days and compare
    scorecards (read-only; writes only data/reports/replay-<timestamp>.md).
    Deliberately no init_database(): a missing database fails, never gets created."""
    from app.llm import get_provider
    from app.llm.base import safe_error_label
    from app.llm.mock import MockProvider
    from app.quality.replay import ReplayRefused, check_replay_allowed, cost_note, run_replay

    settings = get_settings()
    days = max(1, args.days)
    try:
        check_replay_allowed(days)
        provider = MockProvider() if args.mock else get_provider(settings)
        if not args.mock:
            print(cost_note(provider, settings, days))
        result = asyncio.run(run_replay(settings, provider, days=days))
    except ReplayRefused as exc:
        print(f"REPLAY NOT RUN: {exc}")
        return EXIT_FAILED
    except Exception as exc:
        print(f"REPLAY NOT RUN: {safe_error_label(exc)}")
        return EXIT_FAILED
    print(result.text)
    print(f"Replay report: {result.path}")
    if not any(c.after is not None for c in result.comparisons):
        return EXIT_FAILED
    return EXIT_WARNINGS if any(c.error for c in result.comparisons) else EXIT_OK


def cmd_audit_brief(args: argparse.Namespace) -> int:
    """Independent audit of the latest published brief (or --date).
    Read-only against the database (no init_database())."""
    from app.llm import get_provider
    from app.llm.base import safe_error_label
    from app.llm.mock import MockProvider
    from app.quality.audit import AuditError, run_audit

    settings = get_settings()
    try:
        provider = MockProvider() if args.mock else get_provider(settings)
        result = asyncio.run(
            run_audit(settings, provider, briefing_date=args.date, model=args.model)
        )
    except AuditError as exc:
        print(f"AUDIT NOT RUN: {exc}")
        return EXIT_FAILED
    except Exception as exc:
        print(f"AUDIT NOT RUN: {safe_error_label(exc)}")
        return EXIT_FAILED
    audit = result.audit
    print(
        f"Audit of {result.briefing_date} ({result.status}, model {result.model}): "
        f"accuracy {audit.accuracy_score}/5, attribution {audit.attribution_score}/5, "
        f"balance {audit.balance_score}/5, {len(audit.problems)} problem(s)"
    )
    print(f"  {audit.summary}")
    print(f"Audit report: {result.path}" + ("  (summary emailed)" if result.emailed else ""))
    return EXIT_WARNINGS if audit.lowest_score <= 2 else EXIT_OK


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from app.database.engine import init_database

    init_database()
    settings = get_settings()
    uvicorn.run(
        "app.api.server:create_app",
        factory=True,
        host=settings.app_host,
        port=settings.app_port,
        log_level="info",
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Dimon Brief")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="create data dirs and initialize the database").set_defaults(
        func=cmd_setup
    )

    p = sub.add_parser("auth-init", help="open a visible browser to sign in manually")
    p.add_argument("--source", default=None, help="only open one source's login page")
    p.set_defaults(func=cmd_auth_init)

    p = sub.add_parser("doctor", help="environment health check")
    p.add_argument(
        "--skip-live-claude-test",
        action="store_true",
        help="skip the one tiny live Claude invocation (saves subscription allowance)",
    )
    p.add_argument(
        "--source",
        default=None,
        choices=["factiva"],
        help="also probe this source's saved session (opens a browser page)",
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help="probe with a visible browser window (useful for watching redirects)",
    )
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("run-daily", help="run the full daily pipeline once")
    p.add_argument(
        "--synthetic", action="store_true", help="use synthetic fixture articles (offline)"
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="reuse today's already-collected articles; cached LLM results are never re-generated",
    )
    p.set_defaults(func=cmd_run_daily)

    p = sub.add_parser(
        "run-scheduled",
        help="production daily run for Task Scheduler (catch-up safe, retries, alerts)",
    )
    p.add_argument(
        "--trigger",
        choices=["scheduled", "logon", "manual"],
        default="manual",
        help="which trigger fired this invocation (recorded in the run report)",
    )
    p.set_defaults(func=cmd_run_scheduled)

    sub.add_parser(
        "watchdog",
        help="verify today's scheduled run happened; alert on skip/failure/draft",
    ).set_defaults(func=cmd_watchdog)

    p = sub.add_parser("run-source", help="collect one source only")
    p.add_argument(
        "source",
        choices=[
            "factiva",
            "ny_post",
            "washington_post",
            "ny_times",
            "wsj",
            "financial_times",
        ],
        help="'factiva' collects WSJ/NYT/WaPo/FT through the shared Factiva session",
    )
    p.add_argument("--synthetic", action="store_true")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="factiva: report sections, edition dates, listing and selection counts only "
        "(no article text is retrieved)",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="factiva: retrieve full text for at most N articles per publication",
    )
    p.add_argument(
        "--no-selection",
        action="store_true",
        help="factiva: skip Claude triage and use the deterministic heuristic",
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help="factiva: run with a visible browser window (troubleshooting)",
    )
    p.add_argument(
        "--dump-dom",
        action="store_true",
        help="factiva: print/save a sanitized structure outline of the live page "
        "(no article text) to adapt selectors",
    )
    p.add_argument(
        "--url",
        default=None,
        help="factiva: with --dump-dom, probe this Factiva path instead of the "
        "home page (e.g. /sb/default.aspx for the search screen)",
    )
    p.add_argument(
        "--search",
        action="store_true",
        help="factiva: with --dump-dom, run the Financial Times source search "
        "and outline its results page (structure only)",
    )
    p.add_argument(
        "--article",
        action="store_true",
        help="factiva: with --dump-dom, open the first headline and outline "
        "the article view (structure only, no article text)",
    )
    p.add_argument(
        "--view-all",
        default=None,
        metavar="PUBLICATION",
        help="factiva: with --dump-dom, open this publication's Front Page "
        "View All and outline its results page (structure only)",
    )
    p.add_argument(
        "--wait",
        type=float,
        default=None,
        help="factiva: with --dump-dom --url, seconds to let the page render "
        "(default 25; raise for slow SPA screens)",
    )
    p.add_argument(
        "--click",
        default=None,
        help="factiva: with --dump-dom, click the nav control with this visible "
        "text (e.g. 'Search') instead of navigating by URL — some SPA screens "
        "only boot when reached the way a user reaches them",
    )
    p.set_defaults(func=cmd_run_source)

    sub.add_parser(
        "generate-brief", help="regenerate today's brief from collected articles"
    ).set_defaults(func=cmd_generate_brief)
    sub.add_parser(
        "auth-store",
        help="save UT EID + password to the OS keyring (hidden prompt) so the "
        "daily run can sign back in through UT SSO; Duo is never automated",
    ).set_defaults(func=cmd_auth_store)
    sub.add_parser(
        "auth-clear", help="remove stored UT credentials from the OS keyring"
    ).set_defaults(func=cmd_auth_clear)
    sub.add_parser(
        "purge-synthetic",
        help="delete synthetic test articles from the database (they must never "
        "reach a real brief)",
    ).set_defaults(func=cmd_purge_synthetic)
    sub.add_parser("purge-expired", help="delete expired temporary article text").set_defaults(
        func=cmd_purge_expired
    )
    sub.add_parser(
        "email-test", help="send a styled test email to verify SMTP settings"
    ).set_defaults(func=cmd_email_test)
    p = sub.add_parser(
        "send-brief-email",
        help="email a day's brief as the full newsletter (published briefs only "
        "unless --allow-draft, which adds a DRAFT banner)",
    )
    p.add_argument("--date", default=None, help="briefing date YYYY-MM-DD (default: today)")
    p.add_argument(
        "--allow-draft",
        action="store_true",
        help="send a DRAFT_REVIEW_REQUIRED brief for manual review (banner + [DRAFT] subject)",
    )
    p.set_defaults(func=cmd_send_brief_email)
    p = sub.add_parser(
        "publish-web",
        help="upload a day's brief to the reader website (published only unless --allow-draft)",
    )
    p.add_argument("--date", default=None, help="briefing date YYYY-MM-DD (default: today)")
    p.add_argument(
        "--allow-draft",
        action="store_true",
        help="publish a DRAFT_REVIEW_REQUIRED brief to the site with a DRAFT banner",
    )
    p.set_defaults(func=cmd_publish_web)
    p = sub.add_parser(
        "replay-briefs",
        help="re-run the current writer + review over the last N stored days and "
        "compare quality scorecards (read-only; report in data/reports)",
    )
    p.add_argument(
        "--days", type=int, default=5, help="how many stored dates (default 5, at most 10)"
    )
    p.add_argument("--mock", action="store_true", help="dry run with the mock provider")
    p.set_defaults(func=cmd_replay_briefs)
    p = sub.add_parser(
        "audit-brief",
        help="independent audit of the latest published brief against its source material",
    )
    which = p.add_mutually_exclusive_group()
    which.add_argument(
        "--latest", action="store_true", help="the most recent published brief (default)"
    )
    which.add_argument("--date", default=None, help="briefing date YYYY-MM-DD (any status)")
    p.add_argument(
        "--model",
        default=None,
        help="auditor model (default: the editorial-review model when it differs "
        "from the writer's, else the writer's)",
    )
    p.add_argument("--mock", action="store_true", help="dry run with the mock provider")
    p.set_defaults(func=cmd_audit_brief)
    sub.add_parser("serve", help="start the local dashboard (with scheduler)").set_defaults(
        func=cmd_serve
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
