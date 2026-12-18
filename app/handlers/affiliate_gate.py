"""Shopee affiliate verification gate with link-first lock and multiple-choice quiz."""

import random
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.config import Settings
from app.db.base import AffiliateProduct, Database, Movie
from app.handlers.delivery import deliver_movie
from app.services.verifier import verify_product_name

router = Router(name="affiliate_gate")

# In-memory attempt tracker: user_id -> (failed_count, cooldown_until)
_ATTEMPTS: dict[int, tuple[int, datetime | None]] = {}
# Per-user round-robin rotation index so affiliate products always alternate
_USER_ROTATE_IDX: dict[int, int] = {}
_MIN_LINK_WAIT_SEC = 3.0
_DECOY_LABELS: tuple[str, ...] = (
    "Earphone Bluetooth TWS Pro",
    "Kipas Angin Mini Portable",
    "Tumbler Stainless 500ml",
    "Lampu Meja LED Minimalis",
)


class AffiliateGateState(StatesGroup):
    """FSM state while waiting for the user to open the affiliate link and answer."""

    waiting_product_name = State()


_GATE_PLATFORM_TEXT: dict[str, tuple[str, str]] = {
    "shopee": ("🛍 Buka Produk Shopee", "Shopee"),
    "lazada": ("🛍 Buka Produk Lazada", "Lazada"),
    "blibli": ("🛍 Buka Produk Blibli", "Blibli"),
    "tiktok": ("🛍 Buka Produk TikTok", "TikTok Shop"),
    "tokopedia": ("🛍 Buka Produk Tokopedia", "Tokopedia"),
    "telegram": ("📢 Buka Channel / Bot Partner", "halaman partner"),
}


def _short_choice_label(name: str) -> str:
    """Shorten long marketplace titles cleanly for Telegram inline buttons."""
    clean = " ".join(name.split())
    if len(clean) <= 38:
        return clean
    return clean[:35].rstrip() + "..."


def _build_quiz_choices(
    target_product: AffiliateProduct,
    all_products: list[AffiliateProduct],
) -> list[tuple[str, int]]:
    """Build up to 4 shuffled (label, choice_id) options containing target_product."""
    options: list[tuple[str, int]] = [
        (_short_choice_label(target_product.product_name), target_product.id)
    ]
    used_labels = {options[0][0].lower()}

    for p in all_products:
        if p.id == target_product.id:
            continue
        lbl = _short_choice_label(p.product_name)
        if lbl.lower() not in used_labels:
            used_labels.add(lbl.lower())
            options.append((lbl, p.id))
        if len(options) >= 4:
            break

    for decoy in _DECOY_LABELS:
        if len(options) >= 4:
            break
        if decoy.lower() not in used_labels:
            used_labels.add(decoy.lower())
            options.append((decoy, 0))

    random.shuffle(options)
    return options


async def _grant_and_deliver(
    bot: Bot,
    chat_id: int,
    user_id: int,
    state: FSMContext,
    db: Database,
    settings: Settings,
    movie: Movie,
    product: AffiliateProduct,
) -> None:
    """Record verification, grant access, and deliver the requested movie/episode."""
    _ATTEMPTS.pop(user_id, None)
    await db.increment_product_verified(product.id)
    await db.grant_access(
        user_id=user_id,
        movie_id=movie.id,
        product_id=product.id,
        duration_hours=settings.unlock_duration_hours,
    )
    await state.clear()

    if settings.unlock_mode == "per_movie":
        unlock_msg = "✅ <b>Berhasil!</b> Film sedang dikirim..."
    else:
        unlock_msg = (
            f"✅ <b>Berhasil!</b> Akses semua film terbuka selama "
            f"<b>{settings.unlock_duration_hours} jam</b>.\nMengirim film..."
        )
    await bot.send_message(chat_id=chat_id, text=unlock_msg, parse_mode="HTML")

    ok = await deliver_movie(bot, chat_id, db, settings, movie)
    if not ok:
        await bot.send_message(
            chat_id=chat_id,
            text="❌ Maaf, gagal mengirim file film. Coba beberapa saat lagi.",
        )


def _record_failed_attempt(user_id: int, settings: Settings) -> tuple[bool, int]:
    """Increment failed attempts; return (is_locked, remaining_or_cooldown_minutes)."""
    now = datetime.now(UTC)
    failed_count, _ = _ATTEMPTS.get(user_id, (0, None))
    failed_count += 1
    if failed_count >= settings.max_verify_attempts:
        cooldown_until = now + timedelta(minutes=settings.verify_cooldown_minutes)
        _ATTEMPTS[user_id] = (0, cooldown_until)
        return True, settings.verify_cooldown_minutes
    if len(_ATTEMPTS) > 10_000:
        _ATTEMPTS.clear()
    _ATTEMPTS[user_id] = (failed_count, None)
    return False, settings.max_verify_attempts - failed_count


async def _pick_rotated_product(db: Database, user_id: int) -> AffiliateProduct | None:
    """Return active affiliate products in cross-platform round-robin rotation."""
    products = await db.list_affiliate_products(active_only=True)
    if not products:
        return None
    # Group by platform and interleave so Shopee <-> Lazada <-> Blibli alternate cleanly
    by_plat: dict[str, list[AffiliateProduct]] = {}
    for p in sorted(products, key=lambda x: x.id):
        by_plat.setdefault(p.platform.lower(), []).append(p)
    ordered: list[AffiliateProduct] = []
    buckets = list(by_plat.values())
    max_len = max((len(b) for b in buckets), default=0)
    for i in range(max_len):
        for b in buckets:
            if i < len(b):
                ordered.append(b[i])
    if len(_USER_ROTATE_IDX) > 10_000:
        _USER_ROTATE_IDX.clear()
    next_idx = (_USER_ROTATE_IDX.get(user_id, -1) + 1) % len(ordered)
    _USER_ROTATE_IDX[user_id] = next_idx
    return ordered[next_idx]


async def send_affiliate_gate(
    target: Message | CallbackQuery,
    state: FSMContext,
    db: Database,
    movie_id: int,
    movie_title: str,
    vip_enabled: bool = True,
    unlock_mode: str = "per_movie",
) -> None:
    """Present affiliate link first with clear reminder; hide answer choices until link opened."""
    uid = target.from_user.id if target.from_user else 0
    product = await _pick_rotated_product(db, uid)
    if product is None:
        text = "Belum ada produk affiliate yang dikonfigurasi admin."
        if isinstance(target, CallbackQuery):
            await target.answer(text, show_alert=True)
        else:
            await target.answer(text)
        return

    await db.increment_product_click(product.id)
    await state.set_state(AffiliateGateState.waiting_product_name)
    await state.update_data(
        movie_id=movie_id,
        product_id=product.id,
        gate_sent_at=time.monotonic(),
    )

    btn_label, plat_label = _GATE_PLATFORM_TEXT.get(
        product.platform.lower(), ("🛍 Buka Produk Partner", "halaman partner")
    )
    buttons = [
        [InlineKeyboardButton(text=btn_label, url=product.affiliate_url)],
        [
            InlineKeyboardButton(
                text="✅ Sudah Buka Link — Pilih Produk",
                callback_data=f"gate:open:{movie_id}:{product.id}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔄 Ganti Produk / Link Lain",
                callback_data=f"gate:swap:{movie_id}",
            )
        ],
    ]
    if vip_enabled:
        buttons.append(
            [InlineKeyboardButton(text="⭐ VIP Tanpa Gate (Stars)", callback_data="vip:menu")]
        )
    buttons.append([InlineKeyboardButton(text="❌ Batal", callback_data="gate:cancel")])

    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    intro = (
        "Untuk menonton video ini, <b>wajib</b> jawab verifikasi produk terlebih dahulu:"
        if unlock_mode == "per_movie"
        else "Untuk membuka akses tontonan, ikuti 2 langkah ini:"
    )
    prompt = (
        f"🔒 <b>{escape(movie_title)}</b>\n\n"
        f"{intro}\n"
        f"1️⃣ Klik <b>{btn_label}</b> di bawah lalu <b>ingat nama produk {plat_label}</b> yang muncul "
        "(nanti wajib dijawab di langkah berikutnya).\n"
        "2️⃣ Setelah halaman terbuka, klik <b>Sudah Buka Link — Pilih Produk</b> untuk memilih jawabannya.\n\n"
        "<i>Lupa atau link bermasalah? Klik <b>Ganti Produk / Link Lain</b> untuk dapat produk baru.</i>"
    )
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.answer(prompt, reply_markup=kb, parse_mode="HTML")
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(prompt, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("gate:open:"))
async def reveal_quiz_choices(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
) -> None:
    """Reveal multiple-choice options only after user has had time to open the link."""
    if not callback.from_user or not callback.message:
        return
    parts = callback.data.split(":")
    if len(parts) < 4:
        await callback.answer("Sesi tidak valid.", show_alert=True)
        return
    movie_id = int(parts[2])
    product_id = int(parts[3])

    data = await state.get_data()
    sent_at = float(data.get("gate_sent_at") or 0.0)
    if sent_at <= 0.0 or (time.monotonic() - sent_at) < _MIN_LINK_WAIT_SEC:
        await callback.answer(
            "⏳ Buka & lihat dulu produk di link Shopee di atas, baru klik tombol ini!",
            show_alert=True,
        )
        return

    product = await db.get_affiliate_product(product_id)
    if not product:
        await callback.answer("Produk tidak ditemukan. Silakan pilih film lagi.", show_alert=True)
        return

    all_products = await db.list_affiliate_products(active_only=True)
    choices = _build_quiz_choices(product, all_products)
    btn_label, _ = _GATE_PLATFORM_TEXT.get(
        product.platform.lower(), ("🛍 Buka Produk Partner", "halaman partner")
    )

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=btn_label, url=product.affiliate_url)],
    ]
    for label, choice_id in choices:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📦 {label}",
                    callback_data=f"gate:pick:{movie_id}:{product.id}:{choice_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Lupa / Ganti Produk Lain",
                callback_data=f"gate:swap:{movie_id}",
            ),
            InlineKeyboardButton(text="❌ Batal", callback_data="gate:cancel"),
        ]
    )

    await callback.message.edit_text(
        "❓ <b>Kamu diarahkan ke produk apa di link tadi?</b>\n"
        "Pilih jawaban yang benar di bawah:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("gate:swap:"))
async def swap_affiliate_product(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    settings: Settings,
) -> None:
    """Rotate to a fresh affiliate product if the user forgot or wants another link."""
    if not callback.from_user or not callback.message:
        return
    movie_id = int(callback.data.split(":")[2])
    movie = await db.get_movie(movie_id)
    if not movie:
        await state.clear()
        await callback.answer("Film tidak ditemukan.", show_alert=True)
        return

    product = await _pick_rotated_product(db, callback.from_user.id)
    if not product:
        await callback.answer("Belum ada produk affiliate lain.", show_alert=True)
        return

    await db.increment_product_click(product.id)
    await state.set_state(AffiliateGateState.waiting_product_name)
    await state.update_data(
        movie_id=movie_id,
        product_id=product.id,
        gate_sent_at=time.monotonic(),
    )

    btn_label, plat_label = _GATE_PLATFORM_TEXT.get(
        product.platform.lower(), ("🛍 Buka Produk Partner", "halaman partner")
    )
    buttons = [
        [InlineKeyboardButton(text=btn_label, url=product.affiliate_url)],
        [
            InlineKeyboardButton(
                text="✅ Sudah Buka Link — Pilih Produk",
                callback_data=f"gate:open:{movie_id}:{product.id}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔄 Ganti Produk / Link Lain",
                callback_data=f"gate:swap:{movie_id}",
            )
        ],
    ]
    if settings.vip_stars_7d > 0 or settings.vip_stars_30d > 0:
        buttons.append(
            [InlineKeyboardButton(text="⭐ VIP Tanpa Gate (Stars)", callback_data="vip:menu")]
        )
    buttons.append([InlineKeyboardButton(text="❌ Batal", callback_data="gate:cancel")])

    await callback.message.edit_text(
        f"🔒 <b>{escape(movie.title)}</b>\n\n"
        f"🔄 <b>Produk baru siap!</b> Ikuti 2 langkah ini:\n"
        f"1️⃣ Klik <b>{btn_label}</b> di bawah lalu <b>ingat nama produk {plat_label}</b> yang muncul.\n"
        "2️⃣ Setelah halaman terbuka, klik <b>Sudah Buka Link — Pilih Produk</b> untuk memilih jawabannya.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML",
    )
    await callback.answer("🔄 Produk diganti dengan yang baru!")


@router.callback_query(F.data.startswith("gate:pick:"))
async def verify_quiz_choice(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    db: Database,
    settings: Settings,
) -> None:
    """Verify the user's selected multiple-choice product and unlock access."""
    if not callback.from_user or not callback.message:
        return
    user_id = callback.from_user.id
    now = datetime.now(UTC)
    _, cooldown_until = _ATTEMPTS.get(user_id, (0, None))
    if cooldown_until and now < cooldown_until:
        remaining_min = max(1, int((cooldown_until - now).total_seconds() // 60) + 1)
        await callback.answer(
            f"⏳ Terlalu banyak percobaan salah. Coba lagi dalam {remaining_min} menit.",
            show_alert=True,
        )
        return

    parts = callback.data.split(":")
    if len(parts) < 5:
        await callback.answer("Pilihan tidak valid.", show_alert=True)
        return
    movie_id = int(parts[2])
    product_id = int(parts[3])
    chosen_id = int(parts[4])

    product = await db.get_affiliate_product(product_id)
    movie = await db.get_movie(movie_id)
    if not product or not movie:
        await state.clear()
        await callback.answer("Sesi verifikasi kedaluwarsa. Pilih film lagi.", show_alert=True)
        return

    if chosen_id == product.id:
        await callback.answer("✅ Benar! Membuka akses...")
        with suppress(TelegramBadRequest):
            await callback.message.delete()
        await _grant_and_deliver(
            bot=bot,
            chat_id=callback.message.chat.id,
            user_id=user_id,
            state=state,
            db=db,
            settings=settings,
            movie=movie,
            product=product,
        )
        return

    locked, val = _record_failed_attempt(user_id, settings)
    if locked:
        await state.clear()
        await callback.answer(
            f"❌ Batas percobaan tercapai ({settings.max_verify_attempts}x). Tunggu {val} menit.",
            show_alert=True,
        )
        await callback.message.edit_text(
            f"⏳ Batas percobaan tercapai. Silakan tunggu <b>{val} menit</b> lalu coba lagi.",
            parse_mode="HTML",
        )
    else:
        await callback.answer(
            f"❌ Salah! Cek lagi produk di link Shopee di atas (sisa: {val}x).",
            show_alert=True,
        )


@router.callback_query(F.data == "gate:cancel")
async def cancel_gate_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Cancel pending affiliate verification via inline button."""
    await state.clear()
    if callback.message:
        await callback.message.edit_text("❌ Verifikasi dibatalkan. Ketik judul film lain untuk mencari.")
    await callback.answer()


@router.message(StateFilter(AffiliateGateState.waiting_product_name), Command("cancel"))
async def cancel_gate_command(message: Message, state: FSMContext) -> None:
    """Cancel pending affiliate verification via /cancel."""
    await state.clear()
    await message.answer("❌ Verifikasi dibatalkan. Ketik judul film untuk mencari lagi.")


@router.message(StateFilter(AffiliateGateState.waiting_product_name), F.text)
async def process_product_name(
    message: Message,
    state: FSMContext,
    bot: Bot,
    db: Database,
    settings: Settings,
) -> None:
    """Fallback text verification if user types the product name directly."""
    if not message.from_user or not message.text:
        return

    user_id = message.from_user.id
    now = datetime.now(UTC)
    _, cooldown_until = _ATTEMPTS.get(user_id, (0, None))
    if cooldown_until and now < cooldown_until:
        remaining_min = max(1, int((cooldown_until - now).total_seconds() // 60) + 1)
        await message.answer(
            f"⏳ Terlalu banyak percobaan salah. Coba lagi dalam {remaining_min} menit."
        )
        return

    data = await state.get_data()
    movie_id = data.get("movie_id")
    product_id = data.get("product_id")
    if not movie_id or not product_id:
        await state.clear()
        await message.answer("⚠️ Sesi verifikasi kedaluwarsa. Silakan pilih film lagi.")
        return

    product = await db.get_affiliate_product(int(product_id))
    movie = await db.get_movie(int(movie_id))
    if not product or not movie:
        await state.clear()
        await message.answer("⚠️ Data film atau produk tidak ditemukan.")
        return

    if verify_product_name(message.text, product.product_name, product.keywords):
        await _grant_and_deliver(
            bot=bot,
            chat_id=message.chat.id,
            user_id=user_id,
            state=state,
            db=db,
            settings=settings,
            movie=movie,
            product=product,
        )
        return

    locked, val = _record_failed_attempt(user_id, settings)
    if locked:
        await state.clear()
        await message.answer(
            f"❌ Batas percobaan tercapai ({settings.max_verify_attempts}x). "
            f"Silakan tunggu {val} menit lalu coba lagi."
        )
    else:
        await message.answer(
            f"❌ Nama produk belum sesuai (sisa percobaan: {val}x).\n"
            "Klik link Shopee di atas lalu pilih produknya lewat tombol."
        )
