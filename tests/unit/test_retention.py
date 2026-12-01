from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.database import models as db
from app.database.engine import session_scope
from app.pipeline import purge_expired_content


def _add_article_with_content(session, expires_delta_hours: float) -> int:
    source = db.Source(name=f"src-{expires_delta_hours}", display_name="Test")
    session.add(source)
    session.flush()
    article = db.Article(
        source_id=source.id,
        headline="H",
        canonical_url=f"https://x.example/{expires_delta_hours}",
        content_hash=f"hash-{expires_delta_hours}",
    )
    session.add(article)
    session.flush()
    session.add(
        db.TemporaryArticleContent(
            article_id=article.id,
            text="full article text",
            expires_at=datetime.now(UTC) + timedelta(hours=expires_delta_hours),
        )
    )
    return article.id


class TestRetention:
    def test_expired_content_purged_metadata_kept(self, app_settings):
        with session_scope() as session:
            expired_id = _add_article_with_content(session, -1)
            fresh_id = _add_article_with_content(session, +5)

        removed = purge_expired_content(app_settings)
        assert removed == 1

        with session_scope() as session:
            remaining = session.scalars(select(db.TemporaryArticleContent)).all()
            assert [r.article_id for r in remaining] == [fresh_id]
            # Article metadata survives the purge.
            assert session.get(db.Article, expired_id) is not None

    def test_purge_idempotent(self, app_settings):
        with session_scope() as session:
            _add_article_with_content(session, -1)
        assert purge_expired_content(app_settings) == 1
        assert purge_expired_content(app_settings) == 0

    def test_old_temp_files_removed(self, app_settings):
        import os
        import time

        temp_dir = app_settings.resolve(app_settings.temp_dir)
        temp_dir.mkdir(parents=True, exist_ok=True)
        old_file = temp_dir / "stale.txt"
        old_file.write_text("stale")
        cutoff_seconds = (app_settings.temp_article_retention_hours + 1) * 3600
        old_ts = time.time() - cutoff_seconds
        os.utime(old_file, (old_ts, old_ts))
        purge_expired_content(app_settings)
        assert not old_file.exists()
