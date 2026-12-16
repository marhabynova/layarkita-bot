"""11-channel category architecture, brand-consistent logo generator, and channel router."""

import subprocess
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile


@dataclass(frozen=True, slots=True)
class ChannelCategory:
    """Metadata and brand-accent hue for a dedicated Layarkita category channel."""

    key: str
    title: str
    description: str
    hue_mod: int


CHANNEL_CATEGORIES: tuple[ChannelCategory, ...] = (
    ChannelCategory(
        key="anime",
        title="Layarkita — Anime",
        description=(
            "Katalog serial dan film Anime dengan takarir Bahasa Indonesia.\n"
            "Cari judul dan putar episode lengkap melalui @LayarkitaBot."
        ),
        hue_mod=110,
    ),
    ChannelCategory(
        key="drakor",
        title="Layarkita — Drakor",
        description=(
            "Arsip Drama Korea pilihan dengan takarir Bahasa Indonesia.\n"
            "Telusuri daftar episode tersusun rapi melalui @LayarkitaBot."
        ),
        hue_mod=82,
    ),
    ChannelCategory(
        key="donghua",
        title="Layarkita — Donghua",
        description=(
            "Katalog serial animasi 3D (Donghua) dengan takarir Bahasa Indonesia.\n"
            "Putar episode berurutan dan terkurasi melalui @LayarkitaBot."
        ),
        hue_mod=122,
    ),
    ChannelCategory(
        key="dracin",
        title="Layarkita — Dracin",
        description=(
            "Koleksi Drama China (Wuxia, Kolosal, Modern) takarir Bahasa Indonesia.\n"
            "Akses katalog serial lengkap melalui @LayarkitaBot."
        ),
        hue_mod=105,
    ),
    ChannelCategory(
        key="action",
        title="Layarkita — Action",
        description=(
            "Koleksi film Box Office Action, Crime, dan Thriller pilihan.\n"
            "Cari dan tonton judul lengkap melalui @LayarkitaBot."
        ),
        hue_mod=94,
    ),
    ChannelCategory(
        key="horror",
        title="Layarkita — Horror",
        description=(
            "Arsip film Horror, Mystery, dan Thriller psikologis pilihan.\n"
            "Akses seluruh koleksi melalui @LayarkitaBot."
        ),
        hue_mod=66,
    ),
    ChannelCategory(
        key="scifi",
        title="Layarkita — Sci-Fi",
        description=(
            "Koleksi film Sci-Fi, Fantasi Epik, dan Fiksi Ilmiah pilihan.\n"
            "Telusuri judul favoritmu melalui @LayarkitaBot."
        ),
        hue_mod=195,
    ),
    ChannelCategory(
        key="comedy",
        title="Layarkita — Comedy",
        description=(
            "Koleksi film Komedi dan Keluarga pilihan.\n"
            "Akses katalog tontonan lengkap melalui @LayarkitaBot."
        ),
        hue_mod=148,
    ),
    ChannelCategory(
        key="romance",
        title="Layarkita — Romance",
        description=(
            "Arsip film Drama dan Romantis pilihan.\n"
            "Putar judul pilihanmu langsung melalui @LayarkitaBot."
        ),
        hue_mod=88,
    ),
    ChannelCategory(
        key="dubindo",
        title="Layarkita — Dub Indo",
        description=(
            "Koleksi film dan serial dengan audio Bahasa Indonesia (Dubbing).\n"
            "Akses katalog lengkap melalui @LayarkitaBot."
        ),
        hue_mod=220,
    ),
    ChannelCategory(
        key="main",
        title="Layarkita — Pusat",
        description=(
            "Gerbang resmi dan indeks pembaruan katalog Layarkita.\n"
            "Akses pencarian film dan serial lengkap melalui @LayarkitaBot."
        ),
        hue_mod=100,
    ),
)

CATEGORY_BY_KEY: dict[str, ChannelCategory] = {c.key: c for c in CHANNEL_CATEGORIES}


def generate_channel_logos(
    out_dir: Path = Path("assets/channels"),
    base_logo: Path = Path("assets/bot_logo.jpg"),
) -> dict[str, Path]:
    """Generate 11 brand-consistent 1024x1024 logos derived from official bot_logo.jpg."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for cat in CHANNEL_CATEGORIES:
        out_path = out_dir / f"{cat.key}.jpg"
        subprocess.run(
            [
                "magick",
                str(base_logo),
                "-modulate",
                f"100,108,{cat.hue_mod}",
                "-quality",
                "94",
                str(out_path),
            ],
            check=True,
        )
        paths[cat.key] = out_path
    return paths


def resolve_category_key(genre: str | None, title: str | None = None) -> str:
    """Map movie/series genre & title to one of the 11 channel category keys."""
    text = f"{genre or ''} {title or ''}".lower()
    if any(k in text for k in ("dub indo", "dubbing indo", "audio indo")):
        return "dubindo"
    if "donghua" in text:
        return "donghua"
    if "drakor" in text or "kdrama" in text:
        return "drakor"
    if "dracin" in text or "cdrama" in text:
        return "dracin"
    if "anime" in text or "animation" in text:
        return "anime"
    if "horror" in text or "mystery" in text:
        return "horror"
    if "sci-fi" in text or "scifi" in text or "fantasy" in text:
        return "scifi"
    if "comedy" in text or "family" in text:
        return "comedy"
    if "romance" in text or "drama" in text:
        return "romance"
    if "action" in text or "crime" in text or "thriller" in text or "martial" in text:
        return "action"
    return "main"


async def apply_channel_profile(
    bot: Bot, chat_id: int, category_key: str, logo_dir: Path = Path("assets/channels")
) -> ChannelCategory:
    """Apply clean category title, description, and brand-consistent PP to a channel."""
    cat = CATEGORY_BY_KEY[category_key]
    logo_path = logo_dir / f"{cat.key}.jpg"
    if not logo_path.exists():
        generate_channel_logos(logo_dir)
    try:
        await bot.set_chat_title(chat_id=chat_id, title=cat.title)
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    try:
        await bot.set_chat_description(chat_id=chat_id, description=cat.description)
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    await bot.set_chat_photo(chat_id=chat_id, photo=FSInputFile(logo_path))
    return cat
