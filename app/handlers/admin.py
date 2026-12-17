"""Admin commands and Private Storage Channel auto-indexer."""

import asyncio
import logging
from contextlib import suppress
from html import escape
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
)

from app.config import Settings
from app.db.base import Database
from app.services.channel_setup import (
    CHANNEL_CATEGORIES,
    apply_channel_profile,
)
from app.services.indexer import parse_movie_metadata
from app.services.media_pipeline import ingest_url_to_channel
from app.services.trending_pipeline import run_trending_sync

logger = logging.getLogger(__name__)
router = Router(name="admin")

_VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".webm")
_NOTIFIED_UNBOUND_CHANNELS: set[int] = set()


def _is_admin(message: Message, settings: Settings) -> bool:
    return bool(message.from_user and message.from_user.id in settings.admin_ids)


def _save_category_channels_to_env(mapping: dict[str, int]) -> None:
    env_path = Path(".env")
    if not env_path.exists():
        return
    serialized = ",".join(f"{k}:{v}" for k, v in sorted(mapping.items()))
    lines = env_path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        if line.startswith("CATEGORY_CHANNELS="):
            out.append(f"CATEGORY_CHANNELS={serialized}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"CATEGORY_CHANNELS={serialized}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _channel_bind_keyboard(chat_id: int, settings: Settings) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(0, len(CHANNEL_CATEGORIES), 2):
        pair = CHANNEL_CATEGORIES[idx : idx + 2]
        row: list[InlineKeyboardButton] = []
        for cat in pair:
            bound_id = settings.category_channels.get(cat.key)
            if bound_id == chat_id:
                mark = "✅ "
            elif bound_id:
                mark = "🔒 "
            else:
                mark = ""
            row.append(
                InlineKeyboardButton(
                    text=f"{mark}{cat.title.replace('Layarkita — ', '')}",
                    callback_data=f"bindch:{cat.key}:{chat_id}",
                )
            )
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_bind_checklist(settings: Settings) -> str:
    lines: list[str] = []
    bound_n = 0
    for cat in CHANNEL_CATEGORIES:
        cid = settings.category_channels.get(cat.key)
        short_t = escape(cat.title.replace("Layarkita — ", ""))
        if cid:
            bound_n += 1
            lines.append(f"✅ <b>{short_t}</b> — <code>{cid}</code>")
        else:
            lines.append(f"⬜ <b>{short_t}</b> — <i>belum di-bind</i>")
    return f"📊 <b>Status 11 Channel ({bound_n}/11)</b>\n" + "\n".join(lines)


@router.my_chat_member()
async def on_bot_channel_status(
    event: ChatMemberUpdated, bot: Bot, settings: Settings
) -> None:
    """Log & notify admin with 1-click category selector when bot is promoted in a channel."""
    if event.chat.type != "channel":
        return
    status = event.new_chat_member.status
    logger.info("Bot channel membership update: %s (%s) -> %s", event.chat.title, event.chat.id, status)
    if status == "administrator" and settings.admin_ids:
        with suppress(TelegramAPIError):
            await bot.send_message(
                settings.admin_ids[0],
                f"📢 Channel terdeteksi: <b>{escape(event.chat.title or 'Tanpa Nama')}</b>\n"
                f"ID: <code>{event.chat.id}</code>\n\n"
                "Pilih kategori untuk otomatis pasang <b>Nama + Deskripsi + Logo</b>:",
                reply_markup=_channel_bind_keyboard(event.chat.id, settings),
                parse_mode="HTML",
            )


@router.message(F.forward_origin | F.forward_from_chat)
async def on_admin_forward_channel(message: Message, settings: Settings) -> None:
    """Show 1-click category setup buttons when admin forwards any channel message."""
    if not _is_admin(message, settings):
        return
    ch = None
    if isinstance(message.forward_origin, MessageOriginChannel):
        ch = message.forward_origin.chat
    elif message.forward_from_chat and message.forward_from_chat.type == "channel":
        ch = message.forward_from_chat
    if ch is not None:
        await message.answer(
            f"📢 <b>Channel Terdeteksi:</b> {escape(ch.title or 'Tanpa Nama')}\n"
            f"ID: <code>{ch.id}</code>\n\n"
            "Pilih kategori untuk otomatis atur <b>Nama, Deskripsi & Logo PP</b> channel ini:",
            reply_markup=_channel_bind_keyboard(ch.id, settings),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("bindch:"))
async def cb_bind_channel_category(
    callback: CallbackQuery, bot: Bot, settings: Settings
) -> None:
    """Apply title, description, and brand-consistent logo to a channel and save routing."""
    if not callback.from_user or callback.from_user.id not in settings.admin_ids:
        await callback.answer("Khusus admin.", show_alert=True)
        return
    _, cat_key, chat_id_str = callback.data.split(":", 2)
    chat_id = int(chat_id_str)
    existing_owner = settings.category_channels.get(cat_key)
    if existing_owner and existing_owner != chat_id:
        await callback.answer(
            f"Kategori ini sudah terisi channel {existing_owner}. Pilih kategori ⬜ lainnya agar tidak tertukar.",
            show_alert=True,
        )
        return
    await callback.answer("⏳ Mengatur channel & upload logo...")
    try:
        cat = await apply_channel_profile(bot, chat_id, cat_key)
    except TelegramAPIError as exc:
        if callback.message:
            await callback.message.answer(
                f"❌ Gagal mengatur channel <code>{chat_id}</code>: {escape(str(exc))}\n"
                "Pastikan bot sudah Admin dengan izin ubah info channel.",
                parse_mode="HTML",
            )
        return

    # Prevent the same channel from holding two category slots if re-assigned
    for k, v in list(settings.category_channels.items()):
        if v == chat_id and k != cat_key:
            del settings.category_channels[k]
    settings.category_channels[cat_key] = chat_id
    _save_category_channels_to_env(settings.category_channels)
    if callback.message:
        await callback.message.edit_text(
            f"✅ <b>Channel Siap!</b>\n"
            f"• Nama: <b>{escape(cat.title)}</b>\n"
            f"• ID: <code>{chat_id}</code>\n"
            f"• Logo & Deskripsi: <b>Terpasang</b>\n\n"
            f"{_format_bind_checklist(settings)}\n\n"
            "<i>Pastikan di Telegram tiap channel aktif: Edit Channel → Channel Type → Restrict Saving Content.</i>",
            parse_mode="HTML",
        )


@router.message(Command("bindstatus"))
async def cmd_bind_status(message: Message, settings: Settings) -> None:
    """Show 11-channel category binding checklist."""
    if not _is_admin(message, settings):
        return
    await message.answer(_format_bind_checklist(settings), parse_mode="HTML")


@router.message(Command("share"))
async def cmd_share_kit(
    message: Message, bot: Bot, db: Database, settings: Settings
) -> None:
    """Generate clean social media deep-links and ready-to-post captions."""
    if not _is_admin(message, settings):
        return
    me = await bot.get_me()
    uname = me.username or "LayarkitaBot"
    parts = (message.text or "").split(maxsplit=1)
    query = parts[1].strip() if len(parts) > 1 else ""

    lines: list[str] = [f"📣 <b>Link Siap Sebar Sosmed (@{escape(uname)})</b>\n"]
    if query:
        movies, _ = await db.search_movies(query, limit=5, offset=0)
        if movies:
            for m in movies:
                if m.content_type == "series" and m.series_name:
                    link = f"https://t.me/{uname}?start=ser_{m.id}"
                    ep_link = f"https://t.me/{uname}?start=w_{m.id}"
                    lines.append(
                        f"• <b>{escape(m.series_name)}</b>\n"
                        f"  Semua Eps: <code>{link}</code>\n"
                        f"  Langsung Eps {m.episode or 1:02d}: <code>{ep_link}</code>"
                    )
                else:
                    link = f"https://t.me/{uname}?start=w_{m.id}"
                    lines.append(f"• <b>{escape(m.title)}</b>: <code>{link}</code>")
            lines.append("")
        else:
            lines.append(f"<i>Judul '{escape(query)}' belum ada di katalog.</i>\n")

    lines.extend(
        [
            f"• <b>Menu Utama (Bio Link):</b> <code>https://t.me/{uname}</code>",
            f"• <b>Film Lepas:</b> <code>https://t.me/{uname}?start=movies</code>",
            f"• <b>Semua Series:</b> <code>https://t.me/{uname}?start=series</code>",
        ]
    )
    for key in ("anime", "drakor", "donghua", "dracin", "action", "horror", "scifi", "comedy", "romance", "dubindo"):
        lines.append(f"• <b>{key.title()}:</b> <code>https://t.me/{uname}?start=cat_{key}</code>")

    if settings.force_sub_invite_url:
        lines.append(f"\n• <b>Channel Pusat:</b> <code>{escape(settings.force_sub_invite_url)}</code>")

    lines.append(
        "\n📝 <b>Template Caption Sosmed (TikTok / X / Reels):</b>\n"
        "<code>Nonton sub Indo rapi per season & episode tanpa pop-up iklan.\n"
        f"Pilih judul & kategori langsung di Telegram: https://t.me/{uname}</code>"
    )
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _resolve_chat_ref(bot: Bot, ref: str) -> int:
    clean = ref.strip()
    if clean.startswith("https://t.me/"):
        slug = clean.removeprefix("https://t.me/").strip("/")
        if not slug.startswith("+") and "/" not in slug:
            clean = f"@{slug}"
    if clean.startswith("@"):
        chat = await bot.get_chat(clean)
        return int(chat.id)
    return int(clean)


@router.message(Command("setupchannels"))
async def cmd_setup_channels_bulk(
    message: Message, bot: Bot, settings: Settings
) -> None:
    """Bulk configure channels by IDs or @usernames."""
    if not _is_admin(message, settings):
        return
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2:
        cats_list = ", ".join(c.key for c in CHANNEL_CATEGORIES)
        await message.answer(
            "Kirim daftar ID / @username channel dipisah koma atau baris baru:\n"
            f"Urutan 11 kategori: <code>{cats_list}</code>\n\n"
            "Contoh: <code>/setupchannels -1001,-1002,...</code> atau <code>anime:@ch1,drakor:@ch2</code>\n\n"
            "Jika Restrict Saving Content sudah aktif (tidak bisa forward), cukup ketik "
            "<code>.</code> di masing-masing channel agar bot langsung deteksi otomatis.",
            parse_mode="HTML",
        )
        return

    tokens = [t.strip() for t in raw[1].replace("\n", ",").split(",") if t.strip()]
    pairs: list[tuple[str, str]] = []
    for idx, tok in enumerate(tokens):
        if ":" in tok and not tok.startswith("https:"):
            k, v = tok.split(":", 1)
            pairs.append((k.strip().lower(), v.strip()))
        elif idx < len(CHANNEL_CATEGORIES):
            pairs.append((CHANNEL_CATEGORIES[idx].key, tok))

    ok_lines: list[str] = []
    for cat_key, ref in pairs:
        try:
            cid = await _resolve_chat_ref(bot, ref)
            cat = await apply_channel_profile(bot, cid, cat_key)
            settings.category_channels[cat_key] = cid
            ok_lines.append(f"✅ {cat.title} (<code>{cid}</code>)")
        except (TelegramAPIError, KeyError, ValueError) as exc:
            ok_lines.append(f"❌ {cat_key} (<code>{escape(ref)}</code>): {escape(str(exc))}")
    _save_category_channels_to_env(settings.category_channels)
    await message.answer("\n".join(ok_lines) or "Tidak ada channel diproses.", parse_mode="HTML")


@router.channel_post()
async def auto_index_channel_post(
    message: Message, bot: Bot, db: Database, settings: Settings
) -> None:
    """Detect unbound channels or index videos uploaded to Layarkita Vault Channels."""
    if message.chat.id not in settings.all_storage_channel_ids:
        is_ping = bool(message.text and message.text.strip() in (".", "/bind", "/setup"))
        if is_ping:
            with suppress(TelegramAPIError):
                await message.delete()
        if settings.admin_ids and (is_ping or message.chat.id not in _NOTIFIED_UNBOUND_CHANNELS):
            _NOTIFIED_UNBOUND_CHANNELS.add(message.chat.id)
            logger.info(
                "Unbound channel detected via post: %s (%s)",
                message.chat.title,
                message.chat.id,
            )
            with suppress(TelegramAPIError):
                await bot.send_message(
                    settings.admin_ids[0],
                    f"📢 Channel terdeteksi: <b>{escape(message.chat.title or 'Tanpa Nama')}</b>\n"
                    f"ID: <code>{message.chat.id}</code>\n\n"
                    "Pilih kategori untuk otomatis pasang <b>Nama + Deskripsi + Logo</b>:",
                    reply_markup=_channel_bind_keyboard(message.chat.id, settings),
                    parse_mode="HTML",
                )
        return

    file_id: str | None = None
    file_name: str | None = None
    duration_sec = 0

    if message.video:
        file_id = message.video.file_id
        file_name = message.video.file_name
        duration_sec = message.video.duration or 0
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        doc_name = (message.document.file_name or "").lower()
        if mime.startswith("video/") or doc_name.endswith(_VIDEO_EXTENSIONS):
            file_id = message.document.file_id
            file_name = message.document.file_name

    if not file_id:
        return

    parsed = parse_movie_metadata(message.caption, file_name)
    movie_id = await db.add_movie(
        title=parsed.title,
        year=parsed.year,
        genre=parsed.genre,
        quality=parsed.quality,
        file_id=file_id,
        channel_message_id=message.message_id,
        duration_sec=duration_sec,
        content_type=parsed.content_type,
        series_name=parsed.series_name,
        season=parsed.season,
        episode=parsed.episode,
        channel_id=message.chat.id,
    )
    logger.info(
        "Indexed movie #%s: %s (%s) [msg=%s]",
        movie_id,
        parsed.title,
        parsed.year,
        message.message_id,
    )


@router.message(Command("admin"))
async def cmd_admin_help(message: Message, settings: Settings) -> None:
    """Show admin command reference."""
    if not _is_admin(message, settings):
        return
    await message.answer(
        "🛠 <b>Menu Admin</b>\n\n"
        "• <code>/addproduct url | nama produk | kw1,kw2 | priority | platform</code>\n"
        "• <code>/listproducts</code> — Daftar produk & CTR konversi\n"
        "• <code>/delproduct id</code> — Hapus produk affiliate\n"
        "• <code>/yt url | judul | fast/enhance/upscale_1080p | sub:on/off</code> — Sedot, translate & upgrade kualitas ke Vault\n"
        "• <code>/autotrend [jumlah]</code> — Sedot otomatis film/trailer trending terbaru via yt-dlp\n"
        "• <code>/setpipeline preset translate</code> — Ubah preset default\n"
        "• <code>/requests</code> — Lihat permintaan film dari user\n"
        "• <code>/broadcast teks</code> (atau reply pesan) — Kirim promo/info ke semua user\n"
        "• <code>/share [judul/id]</code> — Generate link & caption rapi siap sebar di sosmed\n"
        "• <code>/bindstatus</code> — Status 11 channel kategori\n"
        "• <code>/stats</code> — Statistik film, user, referral & konversi\n\n"
        "📥 <b>Auto-Index Film:</b>\n"
        "Upload/forward video ke Storage Channel dengan format caption:\n"
        "<code>Judul Film (2024) | Action, Thriller | 1080p</code>",
        parse_mode="HTML",
    )


@router.message(Command("addproduct"))
async def cmd_add_product(message: Message, db: Database, settings: Settings) -> None:
    """Add a Shopee affiliate product for gate verification."""
    if not _is_admin(message, settings):
        return
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2 or "|" not in raw[1]:
        await message.answer(
            "Format salah. Gunakan:\n"
            "<code>/addproduct https://s.shopee.co.id/xxx | Nama Produk Shopee | kw1,kw2</code>",
            parse_mode="HTML",
        )
        return

    parts = [p.strip() for p in raw[1].split("|")]
    url = parts[0]
    product_name = parts[1] if len(parts) > 1 else ""
    keywords = parts[2] if len(parts) > 2 else ""
    priority = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
    platform = (
        parts[4].lower()
        if len(parts) > 4
        and parts[4].lower() in ("shopee", "tiktok", "tokopedia", "lazada", "blibli", "telegram")
        else "shopee"
    )

    if not url.startswith("https://") or not product_name:
        await message.answer("❌ URL harus diawali https:// dan nama produk wajib diisi.")
        return

    pid = await db.add_affiliate_product(
        url, product_name, keywords, priority=priority, platform=platform
    )
    await message.answer(
        f"✅ Produk affiliate <b>#{pid}</b> [{platform.upper()}] ditambahkan!\n"
        f"• Nama: <b>{escape(product_name)}</b>\n"
        f"• Keywords: <code>{escape(keywords or '-')}</code>\n"
        f"• Priority: <b>{max(1, min(10, priority))}</b>\n"
        f"• URL: {escape(url)}",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.message(Command("listproducts"))
async def cmd_list_products(message: Message, db: Database, settings: Settings) -> None:
    """List all active Shopee affiliate products."""
    if not _is_admin(message, settings):
        return
    products = await db.list_affiliate_products(active_only=False)
    if not products:
        await message.answer("Belum ada produk affiliate.")
        return

    lines = ["<b>Daftar Produk Affiliate:</b>\n"]
    for p in products:
        ctr = (p.verified_count / p.clicks_count * 100.0) if p.clicks_count else 0.0
        lines.append(
            f"<b>#{p.id}</b> [{p.platform.upper()} | Prio {p.priority}] — {escape(p.product_name)}\n"
            f"   URL: {escape(p.affiliate_url)}\n"
            f"   Klik: {p.clicks_count} | Lolos: {p.verified_count} ({ctr:.1f}%)"
        )
    await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


@router.message(Command("delproduct"))
async def cmd_del_product(message: Message, db: Database, settings: Settings) -> None:
    """Delete an affiliate product by ID."""
    if not _is_admin(message, settings):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await message.answer("Gunakan: <code>/delproduct 1</code>", parse_mode="HTML")
        return

    pid = int(parts[1].strip())
    deleted = await db.delete_affiliate_product(pid)
    if deleted:
        await message.answer(f"🗑 Produk #{pid} berhasil dihapus.")
    else:
        await message.answer(f"❌ Produk #{pid} tidak ditemukan.")


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: Database, settings: Settings) -> None:
    """Display bot statistics."""
    if not _is_admin(message, settings):
        return
    stats = await db.get_stats()
    await message.answer(
        "<b>Statistik Bot Film</b>\n\n"
        f"Total Film: <b>{stats.total_movies}</b>\n"
        f"Total User: <b>{stats.total_users}</b>\n"
        f"Produk Affiliate Aktif: <b>{stats.total_products}</b>\n"
        f"Total Akses Terbuka: <b>{stats.total_unlocks}</b>\n"
        f"Total Referral Berhasil: <b>{stats.total_referrals}</b>\n"
        f"Permintaan Film Masuk: <b>{stats.pending_requests}</b>\n\n"
        f"Preset Pipeline: <code>{settings.default_quality_preset}</code> | "
        f"Auto-Translate Sub: <b>{'ON' if settings.auto_translate_subtitles else 'OFF'}</b>",
        parse_mode="HTML",
    )


@router.message(Command("requests"))
async def cmd_list_requests(message: Message, db: Database, settings: Settings) -> None:
    """Show recent movie requests submitted by users."""
    if not _is_admin(message, settings):
        return
    reqs = await db.list_movie_requests(limit=20)
    if not reqs:
        await message.answer("Belum ada permintaan film dari user.")
        return
    lines = ["<b>Permintaan Film Terbaru:</b>\n"]
    for r in reqs:
        lines.append(f"• <b>{escape(r.query)}</b> (User <code>{r.user_id}</code>)")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("broadcast"))
async def cmd_broadcast(
    message: Message, bot: Bot, db: Database, settings: Settings
) -> None:
    """Broadcast a promo or announcement to all registered users."""
    if not _is_admin(message, settings):
        return

    parts = (message.text or "").split(maxsplit=1)
    text_body = parts[1].strip() if len(parts) > 1 else ""
    reply_msg = message.reply_to_message
    if not reply_msg and not text_body:
        await message.answer(
            "Gunakan: <code>/broadcast Teks pengumuman</code> atau reply pesan lalu ketik <code>/broadcast</code>.",
            parse_mode="HTML",
        )
        return

    user_ids = await db.list_all_user_ids()
    status = await message.answer(f"Mengirim broadcast ke {len(user_ids)} user...")
    sent_ok = 0
    failed = 0
    for uid in user_ids:
        try:
            if reply_msg:
                await bot.copy_message(
                    chat_id=uid,
                    from_chat_id=reply_msg.chat.id,
                    message_id=reply_msg.message_id,
                )
            else:
                await bot.send_message(chat_id=uid, text=text_body, parse_mode="HTML")
            sent_ok += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            try:
                if reply_msg:
                    await bot.copy_message(
                        chat_id=uid,
                        from_chat_id=reply_msg.chat.id,
                        message_id=reply_msg.message_id,
                    )
                else:
                    await bot.send_message(chat_id=uid, text=text_body, parse_mode="HTML")
                sent_ok += 1
            except TelegramAPIError:
                failed += 1
        except (TelegramForbiddenError, TelegramAPIError):
            failed += 1
        await asyncio.sleep(0.05)

    await status.edit_text(
        f"Broadcast selesai.\nBerhasil: <b>{sent_ok}</b> | Gagal/Blokir: <b>{failed}</b>",
        parse_mode="HTML",
    )


@router.message(Command("setpipeline"))
async def cmd_set_pipeline(message: Message, settings: Settings) -> None:
    """Update default quality preset and subtitle auto-translation at runtime."""
    if not _is_admin(message, settings):
        return
    parts = (message.text or "").split()
    if len(parts) < 3 or parts[1] not in ("fast", "enhance", "upscale_1080p"):
        await message.answer(
            "Gunakan: <code>/setpipeline fast|enhance|upscale_1080p on|off</code>",
            parse_mode="HTML",
        )
        return
    settings.default_quality_preset = parts[1]  # type: ignore[assignment]
    settings.auto_translate_subtitles = parts[2].lower() in ("on", "true", "1", "yes")
    await message.answer(
        f"✅ Pipeline diperbarui:\n"
        f"• Quality Preset: <code>{settings.default_quality_preset}</code>\n"
        f"• Auto-Translate Subtitle ({settings.target_subtitle_lang}): "
        f"<b>{'ON' if settings.auto_translate_subtitles else 'OFF'}</b>",
        parse_mode="HTML",
    )


@router.message(Command("yt"))
async def cmd_yt_ingest(
    message: Message, bot: Bot, db: Database, settings: Settings
) -> None:
    """Download via yt-dlp, translate subtitles, enhance quality, and push to Vault."""
    if not _is_admin(message, settings):
        return
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2:
        await message.answer(
            "Format: <code>/yt https://url-video | Judul (2024) | enhance | sub:on</code>",
            parse_mode="HTML",
        )
        return

    parts = [p.strip() for p in raw[1].split("|")]
    url = parts[0]
    custom_title = parts[1] if len(parts) > 1 and parts[1] else None
    preset = (
        parts[2]
        if len(parts) > 2 and parts[2] in ("fast", "enhance", "upscale_1080p")
        else None
    )
    translate_sub: bool | None = None
    if len(parts) > 3 and parts[3].lower().startswith("sub:"):
        translate_sub = parts[3].split(":", 1)[1].strip().lower() in ("on", "true", "1")

    status_msg = await message.answer("⏳ Memproses unduhan yt-dlp, translate subtitle & ffmpeg...")
    try:
        res = await ingest_url_to_channel(
            bot=bot,
            db=db,
            settings=settings,
            url=url,
            custom_title=custom_title,
            preset=preset,
            translate_sub=translate_sub,
        )
        await status_msg.edit_text(
            f"✅ <b>Film Berhasil Diupdate!</b>\n\n"
            f"🎬 Judul: <b>{escape(res.title)}</b> (ID #{res.movie_id})\n"
            f"⚙️ Preset: <code>{res.preset_used}</code>\n"
            f"🌐 Subtitle Diterjemahkan: <b>{'Ya' if res.subtitle_translated else 'Tidak'}</b>",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.exception("yt-dlp ingest failed")
        await status_msg.edit_text(f"❌ Gagal memproses URL: <code>{escape(str(exc))}</code>")


@router.message(Command("autotrend"))
async def cmd_auto_trend(
    message: Message, bot: Bot, db: Database, settings: Settings
) -> None:
    """Trigger automated trending movie discovery and ingestion."""
    if not _is_admin(message, settings):
        return
    parts = (message.text or "").split()
    limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else settings.auto_trending_batch
    limit = max(1, min(10, limit))

    status_msg = await message.answer(f"⏳ Mencari & menyedot {limit} film/trailer trending...")
    results = await run_trending_sync(bot, db, settings, limit=limit)
    if not results:
        await status_msg.edit_text("Tidak ada item trending baru yang berhasil ditambahkan.")
        return

    lines = [f"✅ <b>Berhasil menambahkan {len(results)} item trending:</b>\n"]
    for r in results:
        lines.append(f"• <b>{escape(r.title)}</b> (ID #{r.movie_id})")
    await status_msg.edit_text("\n".join(lines), parse_mode="HTML")
