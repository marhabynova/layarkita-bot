"""Global anti-flood and input-size guard middleware for aiogram."""

import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.config import Settings


class AntiFloodMiddleware(BaseMiddleware):
    """Sliding-window rate limiter and input-length guard per Telegram user."""

    def __init__(
        self,
        settings: Settings,
        max_events: int = 15,
        window_sec: float = 10.0,
        mute_sec: float = 30.0,
        max_text_len: int = 400,
    ) -> None:
        self._admin_ids = set(settings.admin_ids)
        self._max_events = max_events
        self._window_sec = window_sec
        self._mute_sec = mute_sec
        self._max_text_len = max_text_len
        self._events: dict[int, deque[float]] = defaultdict(deque)
        self._muted_until: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id in self._admin_ids:
            return await handler(event, data)

        now = time.monotonic()
        uid = user.id

        muted_until = self._muted_until.get(uid, 0.0)
        if now < muted_until:
            if isinstance(event, CallbackQuery):
                await event.answer("⏳ Terlalu cepat. Tunggu sebentar.", show_alert=False)
            return None

        bucket = self._events[uid]
        while bucket and now - bucket[0] > self._window_sec:
            bucket.popleft()
        bucket.append(now)

        if len(bucket) > self._max_events:
            self._muted_until[uid] = now + self._mute_sec
            bucket.clear()
            if isinstance(event, Message):
                await event.answer("⏳ Terlalu banyak permintaan. Tunggu 30 detik.")
            elif isinstance(event, CallbackQuery):
                await event.answer("⏳ Terlalu cepat. Tunggu 30 detik.", show_alert=True)
            return None

        if isinstance(event, Message) and event.text and len(event.text) > self._max_text_len:
            await event.answer("⚠️ Teks terlalu panjang. Ketik judul/nama produk yang singkat saja.")
            return None

        return await handler(event, data)
