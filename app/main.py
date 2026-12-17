"""FastAPI + aiogram 3.x entrypoint supporting 24/7 polling, webhook, and Tor SOCKS5 proxy."""

import asyncio
import hmac
import logging
import re
import shutil
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, Update
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.db import Database, create_database
from app.handlers import admin, affiliate_gate, user
from app.middlewares.security import AntiFloodMiddleware
from app.services.media_pipeline import ingest_url_to_channel
from app.services.trending_pipeline import run_trending_sync
from app.webapp import WEBAPP_HTML

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

_BOT_TOKEN_LOG_RE = re.compile(r"(?:bot)?\d{6,12}:[A-Za-z0-9_-]{25,}")
_PG_CRED_LOG_RE = re.compile(r"(postgres(?:ql)?://[^:\s]+:)([^@\s]+)(@)")
_MAX_BODY_BYTES = 1_048_576


class TokenRedactingFilter(logging.Filter):
    """Mask Telegram bot tokens and DB credentials in log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        masked = _BOT_TOKEN_LOG_RE.sub("[REDACTED_TOKEN]", msg)
        masked = _PG_CRED_LOG_RE.sub(r"\1[REDACTED]\3", masked)
        if masked != msg:
            record.msg = masked
            record.args = ()
        return True


logging.getLogger().addFilter(TokenRedactingFilter())


def build_dispatcher(db: Database, settings: Settings) -> Dispatcher:
    """Create and configure the aiogram Dispatcher with all routers and security middleware."""
    dp = Dispatcher(storage=MemoryStorage())
    dp.workflow_data.update({"db": db, "settings": settings})
    anti_flood = AntiFloodMiddleware(settings)
    dp.message.middleware(anti_flood)
    dp.callback_query.middleware(anti_flood)
    dp.inline_query.middleware(anti_flood)
    dp.include_router(admin.router)
    dp.include_router(affiliate_gate.router)
    dp.include_router(user.router)
    return dp


def build_bot(settings: Settings) -> Bot:
    """Create aiogram Bot with optional SOCKS5/HTTP proxy and Local Bot API server."""
    api = (
        TelegramAPIServer.from_base(settings.telegram_api_base.rstrip("/"), is_local=True)
        if settings.telegram_api_base
        else None
    )
    if api and settings.telegram_proxy:
        session = AiohttpSession(proxy=settings.telegram_proxy, api=api)
    elif api:
        session = AiohttpSession(api=api)
    elif settings.telegram_proxy:
        session = AiohttpSession(proxy=settings.telegram_proxy)
    else:
        session = None
    return Bot(
        token=settings.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def validate_startup_settings(settings: Settings) -> None:
    """Validate mandatory security and runtime configuration."""
    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN is required. Set it in .env or environment variables.")
    if settings.bot_mode == "webhook":
        if not settings.webhook_url:
            raise RuntimeError("WEBHOOK_URL is required when BOT_MODE=webhook.")
        if not settings.webhook_secret:
            raise RuntimeError("WEBHOOK_SECRET is required when BOT_MODE=webhook.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize DB, start Telegram bot (polling or webhook), and clean up on shutdown."""
    settings = get_settings()
    validate_startup_settings(settings)

    # Clean up any stale temporary download folders from prior crashes/restarts
    temp_root = Path(settings.temp_download_dir)
    if temp_root.exists():
        for child in temp_root.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)

    db = create_database(settings)
    await db.init()

    bot = build_bot(settings)
    dp = build_dispatcher(db, settings)
    app.state.db = db
    app.state.bot = bot
    app.state.dp = dp
    app.state.settings = settings

    polling_task: asyncio.Task[None] | None = None
    trending_task: asyncio.Task[None] | None = None

    async def _trending_loop() -> None:
        interval_sec = max(1, settings.auto_trending_interval_hours) * 3600
        await asyncio.sleep(15)
        while True:
            try:
                if not settings.category_channels:
                    logger.info(
                        "Auto-trending paused: CATEGORY_CHANNELS belum diset; menunggu bind 11 channel."
                    )
                    await asyncio.sleep(300)
                    continue
                await run_trending_sync(bot, db, settings)
                await asyncio.sleep(interval_sec)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Auto-trending cycle failed; retrying in 15m")
                await asyncio.sleep(900)

    if settings.enable_auto_trending and settings.storage_channel_id:
        trending_task = asyncio.create_task(_trending_loop())
        logger.info(
            "Auto-trending loop enabled (every %sh).", settings.auto_trending_interval_hours
        )

    if settings.bot_mode == "webhook":
        webhook_endpoint = f"{settings.webhook_url.rstrip('/')}/webhook"
        await bot.set_webhook(
            url=webhook_endpoint,
            secret_token=settings.webhook_secret,
            drop_pending_updates=False,
        )
        logger.info("Bot started in WEBHOOK mode.")
    else:
        await bot.delete_webhook(drop_pending_updates=False)
        polling_task = asyncio.create_task(
            dp.start_polling(bot, handle_signals=False)
        )
        logger.info(
            "Bot started in POLLING mode (proxy=%s).",
            "enabled" if settings.telegram_proxy else "direct",
        )

    with suppress(Exception):
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Menu utama Layarkita"),
                BotCommand(command="cari", description="Cari film, anime, atau drakor"),
                BotCommand(command="tiket", description="Cek status tiket bebas nonton"),
                BotCommand(command="vip", description="Paket VIP bebas gate (Stars)"),
                BotCommand(command="request", description="Request film atau series baru"),
                BotCommand(command="undang", description="Undang teman (+bonus jam)"),
            ]
        )

    try:
        yield
    finally:
        if trending_task is not None:
            trending_task.cancel()
            with suppress(asyncio.CancelledError):
                await trending_task
        if polling_task is not None:
            polling_task.cancel()
            with suppress(asyncio.CancelledError):
                await polling_task
        await bot.session.close()
        await db.close()
        logger.info("Shutdown complete.")


class IngestPayload(BaseModel):
    """Bridge payload for ytdlp-bot -> quick-darwin movie ingestion."""

    url: str
    title: str | None = None
    preset: str | None = None
    translate_sub: bool | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create hardened FastAPI application."""
    cfg = settings or get_settings()
    docs_url = "/docs" if cfg.expose_docs else None
    redoc_url = "/redoc" if cfg.expose_docs else None
    openapi_url = "/openapi.json" if cfg.expose_docs else None

    application = FastAPI(
        title="Quick-Darwin Service",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )

    @application.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        content_len = request.headers.get("content-length")
        if content_len and content_len.isdigit() and int(content_len) > _MAX_BODY_BYTES:
            return Response(status_code=413, content="Payload Too Large")
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    @application.get("/health")
    async def health_check() -> dict[str, str]:
        """Minimal health endpoint for UptimeRobot / Docker without leaking metrics."""
        return {"status": "ok"}

    @application.get("/app", response_class=HTMLResponse)
    async def mini_app() -> HTMLResponse:
        """Serve responsive dark-mode Telegram Mini App UI."""
        return HTMLResponse(content=WEBAPP_HTML)

    @application.get("/api/movies")
    async def api_list_movies(
        q: str = "", genre: str = "", content_type: str = ""
    ) -> dict[str, object]:
        """Public catalog endpoint for the Telegram Mini App."""
        db: Database = application.state.db
        bot: Bot = application.state.bot
        ctype = content_type.strip().lower()
        if q.strip():
            movies, total = await db.search_movies(q.strip(), limit=32, offset=0)
        elif ctype == "movie":
            movies, total = await db.list_standalone_movies(limit=32, offset=0)
        elif genre.strip():
            movies, total = await db.search_by_genre(genre.strip(), limit=32, offset=0)
        else:
            movies, total = await db.list_recent_movies(limit=32, offset=0)

        if ctype in ("movie", "series"):
            movies = [m for m in movies if m.content_type == ctype]
            total = len(movies)

        bot_username = getattr(application.state, "bot_username", "")
        if not bot_username:
            me = await bot.get_me()
            bot_username = me.username or ""
            application.state.bot_username = bot_username

        return {
            "total": total,
            "items": [
                {
                    "id": m.id,
                    "title": m.title,
                    "year": m.year,
                    "genre": m.genre,
                    "quality": m.quality,
                    "content_type": m.content_type,
                    "series_name": m.series_name,
                    "season": m.season,
                    "episode": m.episode,
                    "watch_url": f"https://t.me/{bot_username}?start=w_{m.id}"
                    if bot_username
                    else "#",
                }
                for m in movies
            ],
        }

    @application.post("/webhook")
    async def telegram_webhook(
        request: Request,
        x_telegram_bot_api_secret_token: str | None = Header(default=None),
    ) -> dict[str, bool]:
        """Receive Telegram updates when BOT_MODE=webhook."""
        runtime_settings: Settings = application.state.settings
        if (
            not runtime_settings.webhook_secret
            or not x_telegram_bot_api_secret_token
            or not hmac.compare_digest(
                x_telegram_bot_api_secret_token, runtime_settings.webhook_secret
            )
        ):
            raise HTTPException(status_code=403, detail="Forbidden")

        payload = await request.json()
        update = Update.model_validate(payload, context={"bot": application.state.bot})
        await application.state.dp.feed_update(application.state.bot, update)
        return {"ok": True}

    @application.post("/ingest")
    async def bridge_ingest(
        body: IngestPayload,
        x_bridge_secret: str | None = Header(default=None),
    ) -> dict[str, object]:
        """Bridge endpoint for ytdlp-bot to push new movies into the Storage Channel."""
        runtime_settings: Settings = application.state.settings
        if (
            not runtime_settings.ingest_bridge_secret
            or not x_bridge_secret
            or not hmac.compare_digest(x_bridge_secret, runtime_settings.ingest_bridge_secret)
        ):
            raise HTTPException(status_code=403, detail="Forbidden")

        result = await ingest_url_to_channel(
            bot=application.state.bot,
            db=application.state.db,
            settings=runtime_settings,
            url=body.url,
            custom_title=body.title,
            preset=body.preset,
            translate_sub=body.translate_sub,
        )
        return {
            "ok": True,
            "movie_id": result.movie_id,
            "title": result.title,
            "channel_message_id": result.channel_message_id,
            "preset_used": result.preset_used,
            "subtitle_translated": result.subtitle_translated,
        }

    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn

    cfg = get_settings()
    uvicorn.run("app.main:app", host="0.0.0.0", port=cfg.port, log_level="info")
