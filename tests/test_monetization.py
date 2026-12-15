"""Tests for monetization features: weighted affiliate priority, referrals, requests, and promo footer."""

import pytest

from app.config import Settings
from app.db.sqlite import SQLiteDatabase
from app.handlers.delivery import _build_promo_markup


@pytest.mark.asyncio
async def test_referral_bonus_and_anti_self_referral() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        # Self-referral must fail
        assert not await db.record_referral(user_id=100, referrer_id=100, bonus_hours=6)

        # Valid referral grants +6h pass and increments referral_count
        assert await db.record_referral(user_id=200, referrer_id=100, bonus_hours=6)
        assert await db.get_referral_count(100) == 1
        assert await db.get_active_expiry(100) is not None

        # Duplicate referral for same user must fail
        assert not await db.record_referral(user_id=200, referrer_id=300, bonus_hours=6)
        assert await db.get_referral_count(300) == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_movie_requests_and_broadcast_user_list() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        await db.upsert_user(10, "u10")
        await db.upsert_user(20, "u20")
        rid = await db.add_movie_request(10, "Interstellar 2014")
        assert rid > 0

        reqs = await db.list_movie_requests(limit=10)
        assert len(reqs) == 1
        assert reqs[0].query == "Interstellar 2014"

        user_ids = await db.list_all_user_ids()
        assert set(user_ids) == {10, 20}

        stats = await db.get_stats()
        assert stats.pending_requests == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_weighted_affiliate_and_video_footer_promo() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        await db.add_affiliate_product(
            "https://s.shopee.co.id/high",
            "TWS Pro Max High Commission",
            "tws,pro",
            priority=10,
        )
        markup = await _build_promo_markup(db, Settings(video_footer_promo=True))
        assert markup is not None
        btn = markup.inline_keyboard[0][0]
        assert btn.url == "https://s.shopee.co.id/high"
        assert "Promo Shopee:" in btn.text

        no_markup = await _build_promo_markup(db, Settings(video_footer_promo=False))
        assert no_markup is None
    finally:
        await db.close()
