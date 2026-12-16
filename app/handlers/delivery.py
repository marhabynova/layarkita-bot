"""Shared movie and series episode delivery helper with Next/Prev episode navigation."""

import logging
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.db.base import Database, Movie

logger = logging.getLogger(__name__)


def format_movie_caption(movie: Movie) -> str:
    """Format a clean, distinct caption for standalone movies vs series episodes."""
    if movie.content_type == "series":
        s_name = movie.series_name or movie.title
        s_num = movie.season or 1
        e_num = movie.episode or 1
        parts = [
            f"📺 <b>{escape(s_name)}</b>",
            f"Season {s_num} • <b>Episode {e_num:02d}</b>",
        ]
    else:
        parts = [f"🎬 <b>{escape(movie.title)}</b>"]

    meta = []
    if movie.year:
        meta.append(str(movie.year))
    if movie.quality:
        meta.append(escape(movie.quality))
    if movie.genre:
        meta.append(escape(movie.genre))
    if meta:
        parts.append(" • ".join(meta))
    return "\n".join(parts)


_PLATFORM_LABELS: dict[str, str] = {
    "shopee": "Promo Shopee",
    "lazada": "Promo Lazada",
    "blibli": "Promo Blibli",
    "tiktok": "Promo TikTok Shop",
    "tokopedia": "Promo Tokopedia",
    "telegram": "Partner Telegram",
}
_FOOTER_ROTATE_IDX = 0


async def _pick_footer_product(db: Database):
    """Rotate video footer promos evenly across all active affiliate platforms."""
    global _FOOTER_ROTATE_IDX
    products = await db.list_affiliate_products(active_only=True)
    if not products:
        return None
    by_plat: dict[str, list] = {}
    for p in sorted(products, key=lambda x: x.id):
        by_plat.setdefault(p.platform.lower(), []).append(p)
    ordered = []
    buckets = list(by_plat.values())
    max_len = max((len(b) for b in buckets), default=0)
    for i in range(max_len):
        for b in buckets:
            if i < len(b):
                ordered.append(b[i])
    chosen = ordered[_FOOTER_ROTATE_IDX % len(ordered)]
    _FOOTER_ROTATE_IDX = (_FOOTER_ROTATE_IDX + 1) % len(ordered)
    return chosen


async def _build_promo_markup(
    db: Database, settings: Settings, movie: Movie | None = None
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []

    if movie and movie.content_type == "series" and movie.series_name:
        episodes = await db.list_series_episodes(movie.series_name)
        if len(episodes) > 1:
            idx = next((i for i, ep in enumerate(episodes) if ep.id == movie.id), -1)
            nav_row: list[InlineKeyboardButton] = []
            if idx > 0:
                prev_ep = episodes[idx - 1]
                nav_row.append(
                    InlineKeyboardButton(
                        text=f"⏮ Eps {(prev_ep.episode or idx):02d}",
                        callback_data=f"w:{prev_ep.id}",
                    )
                )
            nav_row.append(
                InlineKeyboardButton(text="📋 Daftar Eps", callback_data=f"ep:{movie.id}")
            )
            if 0 <= idx < len(episodes) - 1:
                next_ep = episodes[idx + 1]
                nav_row.append(
                    InlineKeyboardButton(
                        text=f"⏭ Eps {(next_ep.episode or idx + 2):02d}",
                        callback_data=f"w:{next_ep.id}",
                    )
                )
            rows.append(nav_row)
        elif len(episodes) == 1:
            rows.append(
                [InlineKeyboardButton(text="📋 Info Series", callback_data=f"ep:{movie.id}")]
            )

    if settings.video_footer_promo:
        product = await _pick_footer_product(db)
        if product:
            prefix = _PLATFORM_LABELS.get(product.platform.lower(), "Promo Partner")
            short_name = product.product_name[:24]
            rows.append(
                [InlineKeyboardButton(text=f"{prefix}: {short_name}", url=product.affiliate_url)]
            )

    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def deliver_movie(
    bot: Bot,
    chat_id: int,
    db: Database,
    settings: Settings,
    movie: Movie,
) -> bool:
    """Send the movie or episode to the user via copy_message or file_id fallback."""
    caption = format_movie_caption(movie)
    reply_markup = await _build_promo_markup(db, settings, movie=movie)
    source_chat_id = movie.channel_id or settings.get_target_channel_id(movie.genre, movie.title)
    try:
        if source_chat_id and movie.channel_message_id:
            await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=source_chat_id,
                message_id=movie.channel_message_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
                protect_content=settings.protect_content,
            )
        else:
            await bot.send_video(
                chat_id=chat_id,
                video=movie.file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
                protect_content=settings.protect_content,
            )
        await db.increment_movie_views(movie.id)
        return True
    except TelegramBadRequest as exc:
        logger.warning("copy_message failed for movie %s: %s. Trying send_document.", movie.id, exc)
        try:
            await bot.send_document(
                chat_id=chat_id,
                document=movie.file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
                protect_content=settings.protect_content,
            )
            await db.increment_movie_views(movie.id)
            return True
        except TelegramBadRequest as doc_exc:
            logger.error("Failed to deliver movie %s: %s", movie.id, doc_exc)
            return False
