"""Integration tests for database scalability (thousands of movies) and affiliate gate flow."""

import pytest

from app.db.sqlite import SQLiteDatabase


@pytest.mark.asyncio
async def test_thousands_of_movies_and_search() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        # Insert 2,000 movies to verify catalog scalability
        for i in range(1, 2001):
            genre = "Action" if i % 2 == 0 else "Comedy"
            await db.add_movie(
                title=f"Sample Movie {i}",
                year=2000 + (i % 25),
                genre=genre,
                quality="1080p",
                file_id=f"file_{i}",
                channel_message_id=10000 + i,
                duration_sec=5400,
            )

        stats = await db.get_stats()
        assert stats.total_movies == 2000

        results, total = await db.search_movies("Sample Movie 1999", limit=10, offset=0)
        assert total == 1
        assert results[0].title == "Sample Movie 1999"

        recent, recent_total = await db.list_recent_movies(limit=8, offset=0)
        assert recent_total == 2000
        assert len(recent) == 8
        assert recent[0].title == "Sample Movie 2000"

        genres = await db.list_genres()
        assert set(genres) == {"Action", "Comedy"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_multi_channel_same_message_id_isolated() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        id_a = await db.add_movie(
            title="Solo Leveling Ep 1",
            year=2024,
            genre="Anime",
            quality="720P",
            file_id="fid_anime_1",
            channel_message_id=2,
            channel_id=-100111,
        )
        id_b = await db.add_movie(
            title="Queen of Tears Ep 1",
            year=2024,
            genre="Drakor",
            quality="720P",
            file_id="fid_drakor_1",
            channel_message_id=2,
            channel_id=-100222,
        )
        assert id_a != id_b
        m_a = await db.get_movie(id_a)
        m_b = await db.get_movie(id_b)
        assert m_a is not None and m_a.channel_id == -100111
        assert m_b is not None and m_b.channel_id == -100222
        assert (await db.get_stats()).total_movies == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_affiliate_gate_timed_and_per_movie() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        await db.upsert_user(111, "tester")
        m1 = await db.add_movie("Film A", 2024, "Action", "1080p", "fid_a", 101)
        m2 = await db.add_movie("Film B", 2024, "Drama", "720p", "fid_b", 102)
        p1 = await db.add_affiliate_product(
            "https://s.shopee.co.id/test1",
            "Kipas Angin Mini Portable 4000mAh",
            "kipas,mini",
        )

        # Initially locked
        assert not await db.has_active_access(111, m1, "timed")
        assert not await db.has_active_access(111, m1, "per_movie")

        # Grant access after Shopee product verification
        await db.grant_access(user_id=111, movie_id=m1, product_id=p1, duration_hours=12)
        assert await db.get_active_expiry(111) is not None

        await db.increment_movie_views(m2)
        popular, _ = await db.list_popular_movies(limit=2, offset=0)
        assert popular[0].id == m2

        # In timed mode, both m1 and m2 are unlocked
        assert await db.has_active_access(111, m1, "timed")
        assert await db.has_active_access(111, m2, "timed")

        # In per_movie mode, only m1 is unlocked
        assert await db.has_active_access(111, m1, "per_movie")
        assert not await db.has_active_access(111, m2, "per_movie")

        assert await db.delete_affiliate_product(p1)
        assert await db.list_affiliate_products(active_only=False) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_affiliate_gate_requires_link_open_before_quiz() -> None:
    import time
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.types import CallbackQuery, Message

    from app.config import Settings
    from app.handlers import affiliate_gate

    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        m1 = await db.add_movie("Film Quiz", 2025, "Action", "1080P", "fid_q", 555)
        p1 = await db.add_affiliate_product("https://s.shopee.co.id/a", "Tissue Nice Facial 10 Pack", "tissue")
        await db.add_affiliate_product("https://s.shopee.co.id/b", "AIDA Bergo Instan Rayon", "bergo")
        await db.add_affiliate_product("https://s.shopee.co.id/c", "Bantal Tidur Hotel Dacron", "bantal")

        # 1. Immediate click on gate:open without waiting must be blocked
        cb = MagicMock(spec=CallbackQuery)
        cb.from_user = MagicMock(id=9999)
        cb.message = MagicMock(spec=Message)
        cb.message.chat = MagicMock(id=9999)
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        cb.data = f"gate:open:{m1}:{p1}"

        state = AsyncMock()
        state.get_data = AsyncMock(return_value={"gate_sent_at": time.monotonic()})
        await affiliate_gate.reveal_quiz_choices(cb, state, db)
        cb.answer.assert_awaited_once()
        assert cb.answer.call_args.kwargs.get("show_alert") is True
        cb.message.edit_text.assert_not_awaited()

        # 2. After wait >= 3s, quiz choices are revealed
        cb.answer.reset_mock()
        state.get_data = AsyncMock(return_value={"gate_sent_at": time.monotonic() - 5.0})
        await affiliate_gate.reveal_quiz_choices(cb, state, db)
        cb.message.edit_text.assert_awaited_once()
        kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
        pick_buttons = [
            btn
            for row in kb.inline_keyboard
            for btn in row
            if (btn.callback_data or "").startswith("gate:pick:")
        ]
        assert len(pick_buttons) == 4

        # 3. Picking the right product unlocks access
        cb_pick = MagicMock(spec=CallbackQuery)
        cb_pick.from_user = MagicMock(id=9999)
        cb_pick.message = MagicMock(spec=Message)
        cb_pick.message.chat = MagicMock(id=9999)
        cb_pick.message.delete = AsyncMock()
        cb_pick.answer = AsyncMock()
        cb_pick.data = f"gate:pick:{m1}:{p1}:{p1}"
        bot = AsyncMock()
        bot.send_message = AsyncMock()
        bot.copy_message = AsyncMock()
        await affiliate_gate.verify_quiz_choice(
            cb_pick, state, bot, db, Settings(storage_channel_id=-100123)
        )
        assert await db.has_active_access(9999, m1, "timed")

        # 4. Verify per-user auto-rotation cycles through all 3 products without repeating
        affiliate_gate._USER_ROTATE_IDX.pop(7777, None)
        p_first = await affiliate_gate._pick_rotated_product(db, 7777)
        p_second = await affiliate_gate._pick_rotated_product(db, 7777)
        p_third = await affiliate_gate._pick_rotated_product(db, 7777)
        p_fourth = await affiliate_gate._pick_rotated_product(db, 7777)
        assert p_first and p_second and p_third and p_fourth
        assert len({p_first.id, p_second.id, p_third.id}) == 3
        assert p_fourth.id == p_first.id
    finally:
        await db.close()


def test_season_episode_pagination_and_sosmed_routes() -> None:
    from datetime import UTC, datetime

    from app.db.base import Movie
    from app.handlers.user import _SOSMED_CATEGORY_MAP, _episodes_keyboard, _main_menu_kb

    now = datetime.now(UTC)
    eps = [
        Movie(
            id=i,
            title=f"Solo Leveling — S{1 if i <= 20 else 2} • Eps {i if i <= 20 else i - 20:02d}",
            year=2024,
            genre="Anime",
            quality="720P",
            file_id=f"f{i}",
            channel_message_id=i,
            duration_sec=1440,
            views_count=0,
            created_at=now,
            content_type="series",
            series_name="Solo Leveling",
            season=1 if i <= 20 else 2,
            episode=i if i <= 20 else i - 20,
        )
        for i in range(1, 25)
    ]

    kb1, active_s, seasons = _episodes_keyboard(eps, season=1, page=0)
    assert active_s == 1
    assert seasons == [1, 2]
    all_cbs = [btn.callback_data for row in kb1.inline_keyboard for btn in row]
    assert f"eppage:{eps[0].id}:2:0" in all_cbs
    assert f"eppage:{eps[0].id}:1:1" in all_cbs

    kb2, active_s2, _ = _episodes_keyboard(eps, season=2, page=0)
    assert active_s2 == 2
    s2_watch = [btn.callback_data for row in kb2.inline_keyboard for btn in row if (btn.callback_data or "").startswith("w:")]
    assert len(s2_watch) == 4

    menu_cbs = {btn.callback_data for row in _main_menu_kb().inline_keyboard for btn in row}
    assert {"p:m:0", "s:all:0", "s:Anime:0", "s:Drakor:0", "s:Donghua:0", "s:Dracin:0", "g:Action:0", "g:Dub Indo:0"} <= menu_cbs
    assert set(_SOSMED_CATEGORY_MAP) == {"anime", "drakor", "donghua", "dracin", "action", "horror", "scifi", "comedy", "romance", "dubindo"}


@pytest.mark.asyncio
async def test_publish_showcase_card_only_posts_to_pusat_hub() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.config import Settings
    from app.services.media_pipeline import publish_showcase_card

    bot = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="LayarkitaBot"))
    bot.send_message = AsyncMock()
    cfg = Settings(force_sub_channel_id=-1005774933623, storage_channel_id=-1005774933623)

    # Skips if video was uploaded directly to Pusat itself
    await publish_showcase_card(
        bot=bot,
        settings=cfg,
        movie_id=10,
        title="Test Film",
        year=2025,
        genre="Action",
        quality="720P",
        vault_chat_id=-1005774933623,
    )
    bot.send_message.assert_not_awaited()

    # Posts card with stream deep-link button when uploaded to Private Vault
    await publish_showcase_card(
        bot=bot,
        settings=cfg,
        movie_id=11,
        title="Attack on Titan — S1 • Eps 01",
        year=2013,
        genre="Anime, Action",
        quality="720P",
        content_type="series",
        series_name="Attack on Titan",
        season=1,
        episode=1,
        vault_chat_id=-1005934555040,
    )
    bot.send_message.assert_awaited_once()
    call_kw = bot.send_message.call_args.kwargs
    assert call_kw["chat_id"] == -1005774933623
    urls = [b.url for row in call_kw["reply_markup"].inline_keyboard for b in row]
    assert "https://t.me/LayarkitaBot?start=w_11" in urls
    assert "https://t.me/LayarkitaBot?start=ser_11" in urls


@pytest.mark.asyncio
async def test_per_movie_strict_affiliate_gate_default() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.types import Message

    from app.config import Settings
    from app.handlers import affiliate_gate

    cfg = Settings()
    assert cfg.unlock_mode == "per_movie"

    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        m1 = await db.add_movie("Ip Man", 2008, "Action", "720P", "fid_1", 1)
        m2 = await db.add_movie("Interstellar", 2014, "Sci-Fi", "720P", "fid_2", 2)
        p1 = await db.add_affiliate_product("https://s.shopee.co.id/x", "Produk Tes", "tes")
        await db.grant_access(user_id=42, movie_id=m1, product_id=p1, duration_hours=12)

        assert await db.has_active_access(42, m1, cfg.unlock_mode)
        assert not await db.has_active_access(42, m2, cfg.unlock_mode)

        msg = MagicMock(spec=Message)
        msg.from_user = MagicMock(id=42)
        msg.answer = AsyncMock()
        await affiliate_gate.send_affiliate_gate(
            msg, AsyncMock(), db, m2, "Interstellar", vip_enabled=False, unlock_mode="per_movie"
        )
        prompt_text = msg.answer.call_args.args[0]
        assert "wajib" in prompt_text.lower()
        assert "12 jam" not in prompt_text.lower()
    finally:
        await db.close()
