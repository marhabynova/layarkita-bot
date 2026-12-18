"""Application configuration loaded from environment variables."""

import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.services.channel_setup import resolve_category_key


class Settings(BaseSettings):
    """Typed runtime settings for the Telegram Movie Bot."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str = ""
    admin_ids: Annotated[list[int], NoDecode] = []
    storage_channel_id: int = 0
    category_channels: Annotated[dict[str, int], NoDecode] = {}

    database_url: str = ""
    database_urls: Annotated[list[str], NoDecode] = []
    sqlite_path: str = "movies.db"

    bot_mode: Literal["polling", "webhook"] = "polling"
    webhook_url: str = ""
    webhook_secret: str = ""
    port: int = 7860
    telegram_proxy: str = ""
    telegram_api_base: str = ""
    expose_docs: bool = False
    webapp_url: str = ""

    unlock_mode: Literal["timed", "per_movie"] = "per_movie"
    unlock_duration_hours: int = 12
    max_verify_attempts: int = 5
    verify_cooldown_minutes: int = 10
    referral_bonus_hours: int = 6
    force_sub_channel_id: int = 0
    force_sub_invite_url: str = ""
    video_footer_promo: bool = True

    protect_content: bool = True

    # yt-dlp + Advanced Translation + Quality Enhancement Pipeline
    ytdlp_proxy: str = ""
    ingest_bridge_secret: str = ""
    default_quality_preset: Literal["fast", "enhance", "upscale_1080p"] = "fast"
    auto_translate_subtitles: bool = True
    target_subtitle_lang: str = "id"
    enable_ai_whisper_sub: bool = True
    whisper_model_size: str = "small"
    enable_ai_dubbing: bool = True
    ai_dub_voice: str = "id-ID-ArdiNeural"
    translate_api_url: str = ""
    translate_api_key: str = ""
    translate_model: str = "gpt-4o-mini"
    temp_download_dir: str = "temp_downloads"

    # Automated Trending Pipeline & Telegram Stars VIP
    tmdb_api_key: str = ""
    enable_auto_trending: bool = False
    auto_trending_interval_hours: int = 6
    auto_trending_batch: int = 2
    prowlarr_url: str = "http://127.0.0.1:9696"
    prowlarr_api_key: str = ""
    qbittorrent_url: str = "http://127.0.0.1:8099"
    enable_id_site_sync: bool = True
    enable_prowlarr_sync: bool = False
    cf_sync_url: str = ""
    cf_sync_secret: str = ""
    trending_queries: Annotated[list[str], NoDecode] = [
        "drakor terbaru sub indo trailer",
        "dracin terbaru sub indo trailer",
        "anime movie terbaru trailer",
        "film action terbaru 2025 trailer",
    ]
    vip_stars_7d: int = 25
    vip_stars_30d: int = 75

    @field_validator("admin_ids", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: object) -> list[int]:
        if isinstance(value, list):
            return [int(v) for v in value]
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            return [int(part.strip()) for part in value.split(",") if part.strip()]
        return []

    @field_validator("database_urls", "trending_queries", mode="before")
    @classmethod
    def _parse_str_list(cls, value: object) -> list[str]:
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return []

    @field_validator("category_channels", mode="before")
    @classmethod
    def _parse_category_channels(cls, value: object) -> dict[str, int]:
        if isinstance(value, dict):
            return {str(k).strip().lower(): int(v) for k, v in value.items() if str(v).strip()}
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return {}
            if raw.startswith("{"):
                data = json.loads(raw)
                return {str(k).strip().lower(): int(v) for k, v in data.items()}
            out: dict[str, int] = {}
            for part in raw.split(","):
                if ":" in part:
                    k, v = part.split(":", 1)
                    if k.strip() and v.strip():
                        out[k.strip().lower()] = int(v.strip())
            return out
        return {}

    def get_target_channel_id(self, genre: str | None, title: str | None = None) -> int:
        """Resolve dedicated category channel ID, falling back to storage_channel_id."""
        cat_key = resolve_category_key(genre, title)
        return self.category_channels.get(cat_key) or self.category_channels.get("main") or self.storage_channel_id

    @property
    def all_storage_channel_ids(self) -> set[int]:
        """Return all configured storage/category channel IDs."""
        ids = {cid for cid in self.category_channels.values() if cid}
        if self.storage_channel_id:
            ids.add(self.storage_channel_id)
        return ids

    @property
    def is_postgres(self) -> bool:
        """Return True when DATABASE_URL points to PostgreSQL."""
        url = self.database_url.strip().lower()
        return url.startswith(("postgres://", "postgresql://"))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
