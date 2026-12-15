"""Tests for multi-database sharded storage."""

import pytest

from app.config import Settings
from app.db import ShardedDatabase, create_database
from app.db.sqlite import SQLiteDatabase


@pytest.mark.asyncio
async def test_sharded_database_distributes_and_aggregates() -> None:
    shards = [SQLiteDatabase(":memory:"), SQLiteDatabase(":memory:"), SQLiteDatabase(":memory:")]
    db = ShardedDatabase(shards)
    await db.init()
    try:
        ids = []
        # Insert 6 movies with consecutive channel_message_ids -> 2 per shard
        for i in range(1, 7):
            mid = await db.add_movie(
                title=f"Sharded Film {i}",
                year=2024,
                genre="Action" if i % 2 == 0 else "Sci-Fi",
                quality="1080p",
                file_id=f"fid_{i}",
                channel_message_id=100 + i,
            )
            ids.append(mid)

        # Verify each shard received exactly 2 movies
        for shard in shards:
            st = await shard.get_stats()
            assert st.total_movies == 2

        stats = await db.get_stats()
        assert stats.total_movies == 6

        # Lookup by global encoded ID works across shards
        m3 = await db.get_movie(ids[2])
        assert m3 is not None
        assert m3.title == "Sharded Film 3"

        await db.increment_movie_views(ids[2])
        popular, pop_total = await db.list_popular_movies(limit=3, offset=0)
        assert pop_total == 6
        assert popular[0].id == ids[2]

        found, total = await db.search_movies("Sharded Film", limit=10, offset=0)
        assert total == 6
        assert len(found) == 6
    finally:
        await db.close()


def test_create_database_returns_sharded_for_multiple_urls() -> None:
    cfg = Settings(
        database_urls=[
            "sqlite:///:memory:",
            "sqlite:///:memory:",
            "sqlite:///:memory:",
        ]
    )
    db = create_database(cfg)
    assert isinstance(db, ShardedDatabase)
    assert len(db.shards) == 3
