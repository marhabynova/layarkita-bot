"""Security and hardening tests for FastAPI, webhook validation, and HTML sanitization."""

import logging
from html import escape

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.sqlite import SQLiteDatabase
from app.handlers.delivery import format_movie_caption
from app.main import TokenRedactingFilter, create_app, validate_startup_settings
from app.services.media_pipeline import validate_public_http_url


def test_docs_disabled_and_health_minimal() -> None:
    app = create_app(Settings(bot_token="test:token", expose_docs=False))
    # Use TestClient without lifespan to test routing & docs exposure
    client = TestClient(app, raise_server_exceptions=False)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["x-frame-options"] == "DENY"
    assert health.headers["cache-control"] == "no-store"

    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_webhook_requires_secret() -> None:
    with pytest.raises(RuntimeError, match="WEBHOOK_SECRET"):
        validate_startup_settings(
            Settings(
                bot_token="test:token",
                bot_mode="webhook",
                webhook_url="https://example.com",
                webhook_secret="",
            )
        )


@pytest.mark.asyncio
async def test_html_escape_in_movie_caption() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        mid = await db.add_movie(
            title="<script>alert(1)</script> & Movie",
            year=2024,
            genre="Action<br>",
            quality="1080p",
            file_id="fid_1",
            channel_message_id=999,
        )
        movie = await db.get_movie(mid)
        assert movie is not None
        caption = format_movie_caption(movie)
        assert "<script>" not in caption
        assert escape("<script>alert(1)</script> & Movie") in caption
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sql_wildcard_escaped_in_search() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        await db.add_movie("Batman Begins", 2005, "Action", "1080p", "f1", 1)
        await db.add_movie("100% Wolf", 2020, "Animation", "720p", "f2", 2)

        # Searching "%%%" must not match "Batman Begins"
        results, total = await db.search_movies("%%%", limit=10, offset=0)
        assert total == 0
        assert results == []

        # Searching "100%" matches only "100% Wolf"
        results, total = await db.search_movies("100%", limit=10, offset=0)
        assert total == 1
        assert results[0].title == "100% Wolf"
    finally:
        await db.close()


def test_ssrf_blocks_internal_and_file_urls() -> None:
    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1:8080/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:7860/health",
    ):
        with pytest.raises(ValueError):
            validate_public_http_url(bad)


def test_log_filter_redacts_tokens_and_db_passwords() -> None:
    flt = TokenRedactingFilter()
    fake_tok = "123456789:" + "ABCDEF_1234567890abcdef1234567"
    fake_pg_host = "@ep-1.neon.tech/db"
    fake_pg = f"postgresql://user:SuperSecretPass{fake_pg_host}"
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"Failed https://api.telegram.org/bot{fake_tok}/getMe and {fake_pg}",
        args=(),
        exc_info=None,
    )
    assert flt.filter(record)
    assert "ABCDEF_1234567890abcdef1234567" not in str(record.msg)
    assert "SuperSecretPass" not in str(record.msg)
    assert "[REDACTED_TOKEN]" in str(record.msg)
    assert "[REDACTED]" in str(record.msg)


@pytest.mark.asyncio
async def test_force_sub_fails_closed_on_api_error() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.types import Message

    from app.db.sqlite import SQLiteDatabase
    from app.handlers.user import _handle_watch_request

    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        mid = await db.add_movie("Test Film", 2025, "Action", "1080P", "fid", 999)
        bot = AsyncMock()
        bot.get_chat_member = AsyncMock(
            side_effect=TelegramBadRequest(method=SimpleNamespace(), message="user not found")
        )
        msg = MagicMock(spec=Message)
        msg.answer = AsyncMock()
        state = AsyncMock()
        settings = Settings(
            force_sub_channel_id=-1005774933623,
            force_sub_invite_url="https://t.me/+test",
        )
        await _handle_watch_request(
            target=msg,
            state=state,
            bot=bot,
            db=db,
            settings=settings,
            user_id=12345,
            username=None,
            chat_id=12345,
            movie_id=mid,
        )
        msg.answer.assert_awaited_once()
        assert "Gabung ke channel resmi" in msg.answer.call_args.args[0]
    finally:
        await db.close()
