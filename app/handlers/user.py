"""User-facing movie browsing, search, inline query, ticket status, and watch handlers."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)

from app.config import Settings
from app.db.base import Database, Movie, SeriesSummary
from app.handlers.affiliate_gate import send_affiliate_gate
from app.handlers.delivery import deliver_movie
from app.services.trending_pipeline import fulfill_user_request

logger = logging.getLogger(__name__)
router = Router(name="user")

PAGE_SIZE = 8
_RATE_LIMIT_SEC = 1.5
_LAST_ACTION: dict[int, float] = {}

STANDARD_GENRES: tuple[str, ...] = (
    "Drakor",
    "Dracin",
    "Anime",
    "Dub Indo",
    "Indonesia",
    "Film Barat",
    "Action",
    "Adventure",
    "Animation",
    "Comedy",
    "Crime",
    "Drama",
    "Fantasy",
    "Horror",
    "Mystery",
    "Romance",
    "Sci-Fi",
    "Series",
    "Thriller",
)


def _is_rate_limited(user_id: int) -> bool:
    now = time.monotonic()
    last = _LAST_ACTION.get(user_id, 0.0)
    if now - last < _RATE_LIMIT_SEC:
        return True
    if len(_LAST_ACTION) > 10_000:
        _LAST_ACTION.clear()
    _LAST_ACTION[user_id] = now
    return False


def _main_menu_kb(settings: Settings | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="🎬 Film Lepas", callback_data="p:m:0"),
            InlineKeyboardButton(text="📺 Semua Series", callback_data="s:all:0"),
        ],
        [
            InlineKeyboardButton(text="Anime", callback_data="s:Anime:0"),
            InlineKeyboardButton(text="Drakor", callback_data="s:Drakor:0"),
            InlineKeyboardButton(text="Donghua", callback_data="s:Donghua:0"),
            InlineKeyboardButton(text="Dracin", callback_data="s:Dracin:0"),
        ],
        [
            InlineKeyboardButton(text="Action", callback_data="g:Action:0"),
            InlineKeyboardButton(text="Horror", callback_data="g:Horror:0"),
            InlineKeyboardButton(text="Sci-Fi", callback_data="g:Sci-Fi:0"),
        ],
        [
            InlineKeyboardButton(text="Comedy", callback_data="g:Comedy:0"),
            InlineKeyboardButton(text="Romance", callback_data="g:Romance:0"),
            InlineKeyboardButton(text="Dub Indo", callback_data="g:Dub Indo:0"),
        ],
        [
            InlineKeyboardButton(text="🔥 Terbaru", callback_data="p:r:0"),
            InlineKeyboardButton(text="⭐ Populer", callback_data="p:p:0"),
        ],
        [
            InlineKeyboardButton(text="🏷 Semua Genre", callback_data="genres"),
            InlineKeyboardButton(
                text=(
                    "🎟 Status Akses"
                    if (settings is None or settings.unlock_mode == "per_movie")
                    else "🎟 Tiket (12 Jam)"
                ),
                callback_data="ticket",
            ),
        ],
    ]
    if settings and (settings.vip_stars_7d > 0 or settings.vip_stars_30d > 0):
        rows.append([InlineKeyboardButton(text="VIP Tanpa Iklan (Stars)", callback_data="vip:menu")])
    if settings and settings.webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Buka Katalog WebApp",
                    web_app=WebAppInfo(url=settings.webapp_url),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _movie_label(movie: Movie) -> str:
    quality = f" [{movie.quality}]" if movie.quality else ""
    if movie.content_type == "series":
        s_name = movie.series_name or movie.title
        s_num = movie.season or 1
        e_num = movie.episode or 1
        return f"📺 {s_name} • S{s_num} Eps {e_num:02d}{quality}"[:62]
    year = f" ({movie.year})" if movie.year else ""
    return f"🎬 {movie.title}{year}{quality}"[:62]


def _series_folder_label(summary: SeriesSummary) -> str:
    year = f" ({summary.year})" if summary.year else ""
    return f"📺 {summary.series_name}{year} • {summary.episode_count} Eps"[:62]


def _series_list_keyboard(
    items: list[SeriesSummary],
    total: int,
    page: int,
    cat: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=_series_folder_label(s),
                callback_data=f"sn:{s.series_name.encode('utf-8')[:56].decode('utf-8', errors='ignore')}",
            )
        ]
        for s in items
    ]
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="‹ Prev", callback_data=f"s:{cat}:{page - 1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Next ›", callback_data=f"s:{cat}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="Menu Utama", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


_EP_PAGE_SIZE = 16


def _episodes_keyboard(
    episodes: list[Movie], season: int | None = None, page: int = 0
) -> tuple[InlineKeyboardMarkup, int, list[int]]:
    """Build season-aware, paginated 2-column episode keyboard under Telegram's button limit."""
    seasons = sorted({ep.season or 1 for ep in episodes})
    active_season = season if season in seasons else seasons[0]
    season_eps = [ep for ep in episodes if (ep.season or 1) == active_season]
    anchor_id = episodes[0].id
    total_pages = max(1, (len(season_eps) + _EP_PAGE_SIZE - 1) // _EP_PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    chunk = season_eps[safe_page * _EP_PAGE_SIZE : (safe_page + 1) * _EP_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    if len(seasons) > 1:
        for idx in range(0, len(seasons), 4):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=(f"• S{s} •" if s == active_season else f"Season {s}"),
                        callback_data=f"eppage:{anchor_id}:{s}:0",
                    )
                    for s in seasons[idx : idx + 4]
                ]
            )

    for idx in range(0, len(chunk), 2):
        pair = chunk[idx : idx + 2]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"▶️ S{ep.season or 1} • Eps {(ep.episode or 1):02d}"
                    + (f" [{ep.quality}]" if ep.quality else ""),
                    callback_data=f"w:{ep.id}",
                )
                for ep in pair
            ]
        )

    if total_pages > 1:
        ep_nav: list[InlineKeyboardButton] = []
        if safe_page > 0:
            ep_nav.append(
                InlineKeyboardButton(
                    text=f"‹ Eps Hal {safe_page}",
                    callback_data=f"eppage:{anchor_id}:{active_season}:{safe_page - 1}",
                )
            )
        if safe_page + 1 < total_pages:
            ep_nav.append(
                InlineKeyboardButton(
                    text=f"Eps Hal {safe_page + 2} ›",
                    callback_data=f"eppage:{anchor_id}:{active_season}:{safe_page + 1}",
                )
            )
        if ep_nav:
            rows.append(ep_nav)

    rows.append(
        [
            InlineKeyboardButton(text="‹ Daftar Series", callback_data="s:all:0"),
            InlineKeyboardButton(text="Menu Utama", callback_data="menu"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows), active_season, seasons


def _movies_keyboard(
    movies: list[Movie],
    total: int,
    page: int,
    prefix: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=_movie_label(m), callback_data=f"w:{m.id}")]
        for m in movies
    ]
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="‹ Prev", callback_data=f"{prefix}:{page - 1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Next ›", callback_data=f"{prefix}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="Menu Utama", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _handle_watch_request(
    target: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
    db: Database,
    settings: Settings,
    user_id: int,
    username: str | None,
    chat_id: int,
    movie_id: int,
) -> None:
    movie = await db.get_movie(movie_id)
    if not movie:
        if isinstance(target, CallbackQuery):
            await target.answer("Film tidak ditemukan.", show_alert=True)
        else:
            await target.answer("Film tidak ditemukan.")
        return

    await db.upsert_user(user_id, username)

    if settings.force_sub_channel_id:
        is_member = False
        try:
            member = await bot.get_chat_member(settings.force_sub_channel_id, user_id)
            if member.status in ("member", "administrator", "creator") or (
                member.status == "restricted" and getattr(member, "is_member", False)
            ):
                is_member = True
        except TelegramBadRequest as exc:
            logger.warning("force_sub check failed for user %s: %s", user_id, exc)
            is_member = False
        if not is_member:
            join_rows = []
            if settings.force_sub_invite_url:
                join_rows.append(
                    [InlineKeyboardButton(text="Gabung Channel", url=settings.force_sub_invite_url)]
                )
            join_rows.append(
                [InlineKeyboardButton(text="Sudah Gabung, Lanjut", callback_data=f"w:{movie.id}")]
            )
            text = "Gabung ke channel resmi dulu untuk lanjut menonton."
            kb = InlineKeyboardMarkup(inline_keyboard=join_rows)
            if isinstance(target, CallbackQuery) and target.message:
                await target.message.answer(text, reply_markup=kb)
                await target.answer()
            elif isinstance(target, Message):
                await target.answer(text, reply_markup=kb)
            return

    has_access = await db.has_active_access(
        user_id=user_id,
        movie_id=movie.id,
        unlock_mode=settings.unlock_mode,
    )
    if has_access:
        if isinstance(target, CallbackQuery):
            await target.answer("Mengirim film...")
        ok = await deliver_movie(bot, chat_id, db, settings, movie)
        if not ok:
            msg = "Gagal mengirim film. Coba lagi sebentar."
            if isinstance(target, CallbackQuery) and target.message:
                await target.message.answer(msg)
            elif isinstance(target, Message):
                await target.answer(msg)
        return

    await send_affiliate_gate(
        target,
        state,
        db,
        movie.id,
        movie.title,
        vip_enabled=bool(settings.vip_stars_7d > 0 or settings.vip_stars_30d > 0),
        unlock_mode=settings.unlock_mode,
    )


async def _send_vip_menu(target: Message | CallbackQuery, settings: Settings) -> None:
    rows: list[list[InlineKeyboardButton]] = []
    if settings.vip_stars_7d > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"VIP 7 Hari ({settings.vip_stars_7d} Stars)",
                    callback_data="vip:buy:7d",
                )
            ]
        )
    if settings.vip_stars_30d > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"VIP 30 Hari ({settings.vip_stars_30d} Stars)",
                    callback_data="vip:buy:30d",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="Menu Utama", callback_data="menu")])
    text = (
        "<b>VIP Bebas Gate</b>\n\n"
        "Akses semua film instan tanpa verifikasi link affiliate selama masa aktif VIP.\n"
        "Pembayaran resmi memakai <b>Telegram Stars</b>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(Command("vip"))
async def cmd_vip(message: Message, settings: Settings) -> None:
    """Show Telegram Stars VIP plans."""
    await _send_vip_menu(message, settings)


@router.callback_query(F.data == "vip:menu")
async def cb_vip_menu(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    """Show VIP plans from inline button."""
    await state.clear()
    await _send_vip_menu(callback, settings)


@router.callback_query(F.data.startswith("vip:buy:"))
async def cb_vip_buy(
    callback: CallbackQuery, bot: Bot, settings: Settings
) -> None:
    """Send Telegram Stars (XTR) invoice for VIP pass."""
    if not callback.message:
        return
    plan = callback.data.split(":")[2]
    if plan == "7d" and settings.vip_stars_7d > 0:
        stars = settings.vip_stars_7d
        days = 7
    elif plan == "30d" and settings.vip_stars_30d > 0:
        stars = settings.vip_stars_30d
        days = 30
    else:
        await callback.answer("Paket VIP tidak tersedia.", show_alert=True)
        return

    await bot.send_invoice(
        chat_id=callback.message.chat.id,
        title=f"Layarkita VIP {days} Hari",
        description=f"Bebas akses semua film selama {days} hari tanpa gate affiliate.",
        payload=f"vip:{days}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"VIP {days} Hari", amount=stars)],
    )
    await callback.answer()


@router.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery) -> None:
    """Approve Telegram Stars checkout."""
    await pre_checkout_query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message, db: Database) -> None:
    """Grant VIP access after successful Telegram Stars payment."""
    if not message.from_user or not message.successful_payment:
        return
    payload = message.successful_payment.invoice_payload
    days = 30 if payload == "vip:30" else 7
    await db.grant_access(
        user_id=message.from_user.id,
        movie_id=0,
        product_id=0,
        duration_hours=days * 24,
    )
    await message.answer(
        f"Pembayaran berhasil. Akunmu sekarang <b>VIP {days} Hari</b> (bebas akses semua film).",
        parse_mode="HTML",
    )


async def _main_menu_text(db: Database) -> str:
    _, movie_total = await db.list_standalone_movies(limit=1, offset=0)
    _, series_total = await db.list_series(limit=1, offset=0)
    return (
        "🎬 <b>LAYARKITA — Bioskop & Series HD</b>\n\n"
        f"📂 Katalog: <b>{movie_total} Film Lepas</b> • <b>{series_total} Series & Anime</b>\n"
        "🔍 Ketik langsung <b>judul</b> yang ingin ditonton, atau pilih menu di bawah:"
    )


_SOSMED_CATEGORY_MAP: dict[str, tuple[str, str]] = {
    "anime": ("series", "Anime"),
    "drakor": ("series", "Drakor"),
    "donghua": ("series", "Donghua"),
    "dracin": ("series", "Dracin"),
    "action": ("genre", "Action"),
    "horror": ("genre", "Horror"),
    "scifi": ("genre", "Sci-Fi"),
    "comedy": ("genre", "Comedy"),
    "romance": ("genre", "Romance"),
    "dubindo": ("genre", "Dub Indo"),
}


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    bot: Bot,
    db: Database,
    settings: Settings,
) -> None:
    """Handle /start and social deep-links (w_<id>, ser_<id>, cat_<key>, ref_<uid>)."""
    await state.clear()
    if message.from_user:
        await db.upsert_user(message.from_user.id, message.from_user.username)

    args = (message.text or "").split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""
    if payload.startswith("ref_") and payload[4:].isdigit() and message.from_user:
        referrer_id = int(payload[4:])
        recorded = await db.record_referral(
            user_id=message.from_user.id,
            referrer_id=referrer_id,
            bonus_hours=settings.referral_bonus_hours,
        )
        if recorded:
            try:
                await bot.send_message(
                    referrer_id,
                    f"Temanmu baru bergabung lewat link undanganmu. "
                    f"Bonus akses <b>+{settings.referral_bonus_hours} jam</b> ditambahkan.",
                    parse_mode="HTML",
                )
            except TelegramBadRequest:
                pass

    if payload.startswith("w_") and payload[2:].isdigit() and message.from_user:
        await _handle_watch_request(
            target=message,
            state=state,
            bot=bot,
            db=db,
            settings=settings,
            user_id=message.from_user.id,
            username=message.from_user.username,
            chat_id=message.chat.id,
            movie_id=int(payload[2:]),
        )
        return

    if payload.startswith("ser_") and payload[4:].isdigit():
        movie = await db.get_movie(int(payload[4:]))
        if movie and movie.series_name:
            await _show_series_episodes(message, db, movie.series_name)
            return

    if payload == "movies":
        movies, total = await db.list_standalone_movies(limit=PAGE_SIZE, offset=0)
        if movies:
            await message.answer(
                f"🎬 <b>Film Lepas / Box Office</b> ({total} film)",
                reply_markup=_movies_keyboard(movies, total, 0, "p:m"),
                parse_mode="HTML",
            )
            return

    if payload == "series":
        series_list, total = await db.list_series(limit=PAGE_SIZE, offset=0)
        if series_list:
            await message.answer(
                f"📺 <b>Semua Series & Anime</b> ({total} judul)\nPilih judul untuk melihat daftar episode:",
                reply_markup=_series_list_keyboard(series_list, total, 0, "all"),
                parse_mode="HTML",
            )
            return

    if payload.startswith("cat_"):
        cat_key = payload[4:].strip().lower()
        route = _SOSMED_CATEGORY_MAP.get(cat_key)
        if route:
            mode, label = route
            if mode == "series":
                series_list, total = await db.list_series(
                    genre_filter=label, limit=PAGE_SIZE, offset=0
                )
                if series_list:
                    await message.answer(
                        f"📺 <b>Series {escape(label)}</b> ({total} judul)\nPilih judul untuk melihat episode:",
                        reply_markup=_series_list_keyboard(series_list, total, 0, label),
                        parse_mode="HTML",
                    )
                    return
            else:
                movies, total = await db.search_by_genre(label, limit=PAGE_SIZE, offset=0)
                if movies:
                    await message.answer(
                        f"🏷 <b>Kategori: {escape(label)}</b> ({total} judul)",
                        reply_markup=_movies_keyboard(movies, total, 0, f"g:{label}"),
                        parse_mode="HTML",
                    )
                    return

    await message.answer(
        await _main_menu_text(db),
        reply_markup=_main_menu_kb(settings),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "menu")
async def cb_main_menu(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    """Return to main menu."""
    if callback.message:
        await callback.message.edit_text(
            await _main_menu_text(db),
            reply_markup=_main_menu_kb(settings),
            parse_mode="HTML",
        )
    await callback.answer()


async def _format_ticket_status(
    db: Database, user_id: int, settings: Settings | None = None
) -> str:
    refs = await db.get_referral_count(user_id)
    if settings is None or settings.unlock_mode == "per_movie":
        return (
            "<b>Mode Akses:</b> Wajib Verifikasi per Video\n"
            f"Total undangan tercatat: <b>{refs}</b>\n\n"
            "Untuk menonton setiap film atau episode baru, pengguna <b>wajib</b> "
            "membuka link partner dan menjawab nama produknya terlebih dahulu."
        )
    expiry = await db.get_active_expiry(user_id)
    if expiry is None:
        return (
            "<b>Status Tiket:</b> Belum aktif\n"
            f"Total undangan berhasil: <b>{refs}</b>\n\n"
            "Pilih film apa saja untuk mengaktifkan tiket bebas nonton, "
            "atau undang teman untuk bonus jam gratis."
        )
    now = datetime.now(UTC)
    exp_utc = expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC)
    remaining = exp_utc - now
    total_mins = max(0, int(remaining.total_seconds() // 60))
    hours, mins = divmod(total_mins, 60)
    return (
        f"<b>Status Tiket:</b> Aktif\n"
        f"Sisa waktu bebas nonton: <b>{hours} jam {mins} menit</b>\n"
        f"Total undangan berhasil: <b>{refs}</b>"
    )


@router.message(Command("tiket"))
async def cmd_ticket(message: Message, db: Database, settings: Settings) -> None:
    """Show active access mode / pass status."""
    if not message.from_user:
        return
    text = await _format_ticket_status(db, message.from_user.id, settings)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Undang Teman", callback_data="invite")]]
    )
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "ticket")
async def cb_ticket(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    """Show active access mode / pass status from menu."""
    if not callback.from_user or not callback.message:
        return
    text = await _format_ticket_status(db, callback.from_user.id, settings)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Undang Teman", callback_data="invite")],
            [InlineKeyboardButton(text="Menu Utama", callback_data="menu")],
        ]
    )
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


async def _send_invite_info(
    target: Message | CallbackQuery, bot: Bot, db: Database, settings: Settings, user_id: int
) -> None:
    me = await bot.get_me()
    bot_username = me.username or ""
    ref_link = f"https://t.me/{bot_username}?start=ref_{user_id}" if bot_username else "-"
    refs = await db.get_referral_count(user_id)
    benefit_line = (
        "Bagikan link berikut ke temanmu untuk mengajak menonton di Layarkita."
        if settings.unlock_mode == "per_movie"
        else (
            f"Bagikan link berikut ke temanmu. Setiap teman baru yang bergabung, "
            f"kamu dapat bonus bebas nonton <b>+{settings.referral_bonus_hours} jam</b>."
        )
    )
    text = (
        "<b>Program Undang Teman</b>\n\n"
        f"{benefit_line}\n\n"
        f"Link kamu:\n<code>{ref_link}</code>\n\n"
        f"Total teman bergabung: <b>{refs}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Menu Utama", callback_data="menu")]]
    )
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(Command("undang"))
async def cmd_invite(message: Message, bot: Bot, db: Database, settings: Settings) -> None:
    """Show personal referral link."""
    if message.from_user:
        await _send_invite_info(message, bot, db, settings, message.from_user.id)


@router.callback_query(F.data == "invite")
async def cb_invite(
    callback: CallbackQuery, bot: Bot, db: Database, settings: Settings
) -> None:
    """Show personal referral link from inline button."""
    if callback.from_user:
        await _send_invite_info(callback, bot, db, settings, callback.from_user.id)


@router.message(Command("request"))
async def cmd_request_movie(
    message: Message, bot: Bot, db: Database, settings: Settings
) -> None:
    """Fulfill a user's movie/series request immediately from catalog or background pipeline."""
    if not message.from_user:
        return
    parts = (message.text or "").split(maxsplit=1)
    query = parts[1].strip() if len(parts) > 1 else ""
    if len(query) < 2:
        await message.answer("Gunakan: <code>/request Judul Film (Tahun)</code>", parse_mode="HTML")
        return

    existing, total = await db.search_movies(query[:120], limit=PAGE_SIZE, offset=0)
    if existing:
        await message.answer(
            f"✅ <b>{escape(query[:120])}</b> sudah tersedia di katalog ({total} item):",
            reply_markup=_movies_keyboard(existing, total, 0, "p:s"),
            parse_mode="HTML",
        )
        return

    await db.add_movie_request(message.from_user.id, query[:120])
    await message.answer(
        f"⏳ Permintaan <b>{escape(query[:120])}</b> dicatat. "
        "Bot sedang mencari sumber Sub Indo / Dub Indo yang jernih dan akan mengabari kamu jika langsung ketemu.",
        parse_mode="HTML",
    )
    asyncio.create_task(
        fulfill_user_request(
            bot=bot,
            db=db,
            settings=settings,
            chat_id=message.chat.id,
            query=query[:120],
        )
    )


@router.callback_query(F.data.startswith("p:m:"))
async def cb_standalone_movies(callback: CallbackQuery, db: Database) -> None:
    """Browse standalone movies only (excluding series episodes)."""
    page = int(callback.data.split(":")[2])
    movies, total = await db.list_standalone_movies(limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    if not movies:
        await callback.answer("Belum ada film lepas di katalog.", show_alert=True)
        return
    kb = _movies_keyboard(movies, total, page, "p:m")
    if callback.message:
        await callback.message.edit_text(
            f"🎬 <b>Film Lepas / Box Office</b> ({total} film)",
            reply_markup=kb,
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data.startswith("s:"))
async def cb_browse_series(callback: CallbackQuery, db: Database) -> None:
    """Browse grouped series folders (all or filtered by Anime/Drakor/Donghua)."""
    _, cat, page_str = callback.data.split(":", 2)
    page = int(page_str)
    g_filter = None if cat == "all" else cat
    series_list, total = await db.list_series(
        genre_filter=g_filter, limit=PAGE_SIZE, offset=page * PAGE_SIZE
    )
    if not series_list:
        label = "Series" if cat == "all" else cat
        await callback.answer(f"Belum ada {label} di katalog.", show_alert=True)
        return
    kb = _series_list_keyboard(series_list, total, page, cat)
    title_label = "Semua Series & Anime" if cat == "all" else f"Series {escape(cat)}"
    if callback.message:
        await callback.message.edit_text(
            f"📺 <b>{title_label}</b> ({total} judul)\nPilih judul untuk melihat daftar episode:",
            reply_markup=kb,
            parse_mode="HTML",
        )
    await callback.answer()


async def _show_series_episodes(
    target: CallbackQuery | Message,
    db: Database,
    series_name: str,
    season: int | None = None,
    page: int = 0,
) -> None:
    episodes = await db.list_series_episodes(series_name)
    if not episodes:
        all_series, _ = await db.list_series(limit=200, offset=0)
        match = next(
            (
                s.series_name
                for s in all_series
                if s.series_name.lower().startswith(series_name.lower())
            ),
            None,
        )
        if match:
            episodes = await db.list_series_episodes(match)
    if not episodes:
        if isinstance(target, CallbackQuery):
            await target.answer("Daftar episode tidak ditemukan.", show_alert=True)
        else:
            await target.answer("Daftar episode tidak ditemukan.")
        return

    first = episodes[0]
    s_title = first.series_name or series_name
    year_str = f" ({first.year})" if first.year else ""
    genre_str = f"\n🏷 {escape(first.genre)}" if first.genre else ""
    kb, active_season, seasons = _episodes_keyboard(episodes, season=season, page=page)
    season_line = f" • Season {active_season}" if len(seasons) > 1 else ""
    text = (
        f"📺 <b>{escape(s_title)}</b>{year_str}"
        f"{genre_str}\n"
        f"📂 Tersedia: <b>{len(episodes)} Episode</b>{season_line}\n\n"
        "Pilih episode yang ingin ditonton:"
    )
    if isinstance(target, CallbackQuery):
        if target.message:
            await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("sn:"))
async def cb_open_series_by_name(callback: CallbackQuery, db: Database) -> None:
    """Open episode list for a selected series folder."""
    series_name = callback.data[3:].strip()
    await _show_series_episodes(callback, db, series_name)


@router.callback_query(F.data.startswith("ep:"))
async def cb_open_series_by_episode_id(callback: CallbackQuery, db: Database) -> None:
    """Open episode list from a delivered video's episode button."""
    movie_id = int(callback.data.split(":")[1])
    movie = await db.get_movie(movie_id)
    if not movie or not movie.series_name:
        await callback.answer("Info series tidak ditemukan.", show_alert=True)
        return
    await _show_series_episodes(callback, db, movie.series_name, season=movie.season)


@router.callback_query(F.data.startswith("eppage:"))
async def cb_paginate_series_episodes(callback: CallbackQuery, db: Database) -> None:
    """Switch Season tab or episode page inside a series."""
    _, anchor_str, season_str, page_str = callback.data.split(":", 3)
    movie = await db.get_movie(int(anchor_str))
    if not movie or not movie.series_name:
        await callback.answer("Daftar episode tidak ditemukan.", show_alert=True)
        return
    await _show_series_episodes(
        callback, db, movie.series_name, season=int(season_str), page=int(page_str)
    )


@router.callback_query(F.data.startswith("p:r:"))
async def cb_recent_movies(callback: CallbackQuery, db: Database) -> None:
    """Browse recent movies and episodes with pagination."""
    page = int(callback.data.split(":")[2])
    movies, total = await db.list_recent_movies(limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    if not movies:
        await callback.answer("Belum ada konten.", show_alert=True)
        return
    kb = _movies_keyboard(movies, total, page, "p:r")
    if callback.message:
        await callback.message.edit_text(
            f"🔥 <b>Update Terbaru</b> ({total} item)",
            reply_markup=kb,
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data.startswith("p:p:"))
async def cb_popular_movies(callback: CallbackQuery, db: Database) -> None:
    """Browse most-viewed movies with pagination."""
    page = int(callback.data.split(":")[2])
    movies, total = await db.list_popular_movies(limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    if not movies:
        await callback.answer("Belum ada film.", show_alert=True)
        return
    kb = _movies_keyboard(movies, total, page, "p:p")
    if callback.message:
        await callback.message.edit_text(
            f"<b>Film Populer</b> ({total} film)",
            reply_markup=kb,
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data == "genres")
async def cb_genres(callback: CallbackQuery, db: Database) -> None:
    """List complete movie categories merged with any custom DB genres."""
    db_genres = await db.list_genres(limit=24)
    seen: set[str] = set()
    genres: list[str] = []
    for g in (*STANDARD_GENRES, *db_genres):
        key = g.strip().lower()
        if key and key not in seen:
            seen.add(key)
            genres.append(g.strip())

    rows: list[list[InlineKeyboardButton]] = []
    series_first_genres = {"drakor", "dracin", "anime", "donghua", "series"}
    for idx in range(0, len(genres), 2):
        pair = genres[idx : idx + 2]
        row: list[InlineKeyboardButton] = []
        for g in pair:
            cb = (
                "s:all:0"
                if g.lower() == "series"
                else (f"s:{g[:25]}:0" if g.lower() in series_first_genres else f"g:{g[:25]}:0")
            )
            row.append(InlineKeyboardButton(text=g, callback_data=cb))
        rows.append(row)
    rows.append([InlineKeyboardButton(text="Menu Utama", callback_data="menu")])
    if callback.message:
        await callback.message.edit_text(
            "<b>Pilih Kategori / Genre:</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data.startswith("g:"))
async def cb_browse_genre(callback: CallbackQuery, db: Database) -> None:
    """Show movies filtered by genre."""
    _, genre, page_str = callback.data.split(":", 2)
    page = int(page_str)
    movies, total = await db.search_by_genre(genre, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    if not movies:
        await callback.answer(f"Tidak ada film di genre {genre}.", show_alert=True)
        return
    kb = _movies_keyboard(movies, total, page, f"g:{genre}")
    if callback.message:
        await callback.message.edit_text(
            f"<b>Genre: {escape(genre)}</b> ({total} film)",
            reply_markup=kb,
            parse_mode="HTML",
        )
    await callback.answer()


async def _run_search(
    message: Message,
    state: FSMContext,
    db: Database,
    query: str,
    page: int = 0,
) -> None:
    query = query.strip()
    if len(query) < 2:
        await message.answer("Ketik minimal 2 huruf untuk mencari film.")
        return
    await state.update_data(last_query=query)
    movies, total = await db.search_movies(query, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    if not movies:
        await message.answer(
            f"Film <b>{escape(query)}</b> tidak ditemukan.\n"
            f"Kirim <code>/request {escape(query[:60])}</code> agar admin segera menambahkannya.",
            parse_mode="HTML",
        )
        return
    kb = _movies_keyboard(movies, total, page, "p:s")
    await message.answer(
        f"🔍 <b>{escape(query)}</b> ({total} hasil)",
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.message(Command("cari"))
async def cmd_search(message: Message, state: FSMContext, db: Database) -> None:
    """Search movies via /cari <query>."""
    parts = (message.text or "").split(maxsplit=1)
    query = parts[1] if len(parts) > 1 else ""
    await _run_search(message, state, db, query)


@router.callback_query(F.data.startswith("p:s:"))
async def cb_search_page(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    """Paginate search results using query stored in FSMContext."""
    page = int(callback.data.split(":")[2])
    data = await state.get_data()
    query = data.get("last_query", "")
    if not query:
        await callback.answer("Ketik ulang judul film untuk mencari.", show_alert=True)
        return
    movies, total = await db.search_movies(query, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    if not movies:
        await callback.answer("Tidak ada hasil lagi.", show_alert=True)
        return
    kb = _movies_keyboard(movies, total, page, "p:s")
    if callback.message:
        await callback.message.edit_text(
            f"🔍 <b>{escape(query)}</b> ({total} hasil)",
            reply_markup=kb,
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data.startswith("w:"))
async def cb_watch_movie(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    db: Database,
    settings: Settings,
) -> None:
    """Handle watch button: deliver immediately if unlocked, else trigger Shopee affiliate gate."""
    if not callback.from_user or not callback.message:
        return
    if _is_rate_limited(callback.from_user.id):
        await callback.answer("⏳ Tunggu sebentar...", show_alert=False)
        return
    movie_id = int(callback.data.split(":")[1])
    await _handle_watch_request(
        target=callback,
        state=state,
        bot=bot,
        db=db,
        settings=settings,
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        chat_id=callback.message.chat.id,
        movie_id=movie_id,
    )


@router.inline_query()
async def inline_search_movies(inline_query: InlineQuery, bot: Bot, db: Database) -> None:
    """Support @BotUsername <judul> inline search from any chat."""
    q = inline_query.query.strip()
    if len(q) < 2:
        movies, _ = await db.list_recent_movies(limit=10, offset=0)
    else:
        movies, _ = await db.search_movies(q, limit=10, offset=0)

    me = await bot.get_me()
    bot_username = me.username or ""
    results = []
    for m in movies:
        desc_parts = [str(m.year) if m.year else "", m.quality or "", m.genre or ""]
        desc = " • ".join(p for p in desc_parts if p) or "Film"
        deep_link = f"https://t.me/{bot_username}?start=w_{m.id}" if bot_username else ""
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🎬 Tonton Film", url=deep_link)]]
            )
            if deep_link
            else None
        )
        results.append(
            InlineQueryResultArticle(
                id=str(m.id),
                title=_movie_label(m),
                description=desc,
                input_message_content=InputTextMessageContent(
                    message_text=f"🎬 <b>{escape(m.title)}</b>\n📌 {escape(desc)}",
                    parse_mode="HTML",
                ),
                reply_markup=kb,
            )
        )
    await inline_query.answer(results, cache_time=10, is_personal=False)


@router.message(StateFilter(None), F.text & ~F.text.startswith("/"))
async def text_search(message: Message, state: FSMContext, db: Database) -> None:
    """Treat plain text messages outside FSM as movie search queries."""
    if message.from_user:
        if _is_rate_limited(message.from_user.id):
            return
        await db.upsert_user(message.from_user.id, message.from_user.username)
    await _run_search(message, state, db, message.text or "")
