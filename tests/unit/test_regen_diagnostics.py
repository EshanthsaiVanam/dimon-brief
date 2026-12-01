"""Ingestion diagnostics must survive into a regenerated run.

The three-tier volume gate lets a source at exactly ``publish_min - 1``
publish under the DEGRADED label only when its ingestion verifiably
resolved. A regenerated run does not contact Factiva, so it used to have
no diagnostics at all and blocked on "unavailable" — the same corpus
reaching the opposite verdict depending on whether collection happened to
run in that process. The evidence is durable (the collection run stored
it), so a regen judges the same evidence rather than guessing.
"""

from __future__ import annotations

import json

import pytest

from app.database import models as db
from app.database.engine import session_scope


def _store_run(run_date: str, metrics: dict | str) -> int:
    payload = metrics if isinstance(metrics, str) else json.dumps(metrics)
    with session_scope() as session:
        run = db.CollectionRun(run_date=run_date, status="completed", llm_metrics_json=payload)
        session.add(run)
        session.flush()
        return run.id


def _factiva(key: str = "wapo", missing: list[str] | None = None, error: str = "") -> dict:
    return {
        "factiva": {
            "connected": True,
            "editions": [
                {
                    "publication_key": key,
                    "sections_missing": missing or [],
                    "safe_error": error,
                }
            ],
        }
    }


class TestLoadStoredFactivaDiagnostics:
    def test_no_stored_run_stays_unavailable(self, app_settings):
        from app.brief_regen import load_stored_factiva_diagnostics

        assert load_stored_factiva_diagnostics("2026-08-05") is None

    def test_reads_back_the_collection_runs_diagnostics(self, app_settings):
        from app.brief_regen import load_stored_factiva_diagnostics

        _store_run("2026-08-05", _factiva(missing=["World"]))
        stored = load_stored_factiva_diagnostics("2026-08-05")
        assert stored is not None
        assert stored["editions"][0]["sections_missing"] == ["World"]

    def test_another_days_diagnostics_are_never_used(self, app_settings):
        """Stale evidence is worse than none: yesterday's clean collection
        must not vouch for today's corpus."""
        from app.brief_regen import load_stored_factiva_diagnostics

        _store_run("2026-08-04", _factiva())
        assert load_stored_factiva_diagnostics("2026-08-05") is None

    def test_the_latest_collection_of_the_day_wins(self, app_settings):
        """A failed morning followed by a successful re-collect: the gate
        judges the collection that actually produced the corpus."""
        from app.brief_regen import load_stored_factiva_diagnostics

        _store_run("2026-08-05", _factiva(error="session expired"))
        _store_run("2026-08-05", _factiva())
        stored = load_stored_factiva_diagnostics("2026-08-05")
        assert stored is not None
        assert stored["editions"][0]["safe_error"] == ""

    def test_runs_without_diagnostics_are_skipped_not_returned(self, app_settings):
        """Every regen writes its own run row carrying no Factiva block. If
        the lookup took the newest row it would find nothing from the second
        regen onward — the bug this whole change exists to fix."""
        from app.brief_regen import load_stored_factiva_diagnostics

        _store_run("2026-08-05", _factiva())
        _store_run("2026-08-05", {"provider": "claude_cli", "degraded": False})
        stored = load_stored_factiva_diagnostics("2026-08-05")
        assert stored is not None
        assert stored["editions"][0]["publication_key"] == "wapo"

    def test_a_factiva_block_with_no_editions_is_not_evidence(self, app_settings):
        """Connected but collected nothing proves nothing about sections."""
        from app.brief_regen import load_stored_factiva_diagnostics

        _store_run("2026-08-05", {"factiva": {"connected": False, "editions": []}})
        assert load_stored_factiva_diagnostics("2026-08-05") is None

    @pytest.mark.parametrize("payload", ["", "not json", "[]", '{"factiva": "nonsense"}'])
    def test_malformed_metrics_never_raise(self, app_settings, payload):
        from app.brief_regen import load_stored_factiva_diagnostics

        _store_run("2026-08-05", payload)
        assert load_stored_factiva_diagnostics("2026-08-05") is None


class TestGateDiagnosticsResolution:
    """Which diagnostics the volume gate is handed."""

    def test_a_live_collection_uses_its_own_stats(self, app_settings):
        from app.pipeline import _ingestion_diagnostics

        _store_run("2026-08-05", _factiva(missing=["World"]))
        live = {"editions": [{"publication_key": "wapo", "sections_missing": [], "safe_error": ""}]}
        resolved = _ingestion_diagnostics(live, "2026-08-05")
        assert resolved is not None
        assert resolved["editions"][0]["sections_missing"] == []

    def test_a_regen_falls_back_to_the_stored_evidence(self, app_settings):
        from app.pipeline import _ingestion_diagnostics

        _store_run("2026-08-05", _factiva(missing=["World"]))
        resolved = _ingestion_diagnostics({}, "2026-08-05")
        assert resolved is not None
        assert resolved["editions"][0]["sections_missing"] == ["World"]

    def test_a_regen_with_nothing_stored_stays_unavailable(self, app_settings):
        from app.pipeline import _ingestion_diagnostics

        assert _ingestion_diagnostics({}, "2026-08-05") is None


class TestRegenReachesTheSameVerdict:
    """End of the chain: identical corpus, identical verdict."""

    def _blockers(self, factiva):
        from collections import Counter

        from app.config import Settings
        from app.domain.models import SourceResult
        from app.pipeline import _low_volume_blockers

        settings = Settings(_env_file=None, publish_min_articles_per_source=3)
        results = [SourceResult(source_name="washington_post", ok=True)]
        return _low_volume_blockers(results, Counter({"washington_post": 2}), factiva, settings)

    def test_clean_collection_publishes_on_both_paths(self, app_settings):
        from app.pipeline import _ingestion_diagnostics

        live = _factiva()["factiva"]
        _store_run("2026-08-05", _factiva())
        assert self._blockers(live) == []
        assert self._blockers(_ingestion_diagnostics({}, "2026-08-05")) == []

    def test_missing_section_blocks_on_both_paths(self, app_settings):
        from app.pipeline import _ingestion_diagnostics

        live = _factiva(missing=["World"])["factiva"]
        _store_run("2026-08-05", _factiva(missing=["World"]))
        assert "missing sections: World" in self._blockers(live)[0]
        regen = self._blockers(_ingestion_diagnostics({}, "2026-08-05"))
        assert "missing sections: World" in regen[0]
