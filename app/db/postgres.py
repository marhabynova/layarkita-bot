"""Async PostgreSQL database implementation (Neon / Supabase free tier)."""

import random
from datetime import UTC, datetime, timedelta

import asyncpg

from app.db.base import AffiliateProduct, BotStats, Database, Movie, MovieRequest, SeriesSummary


def _record_to_movie(row: asyncpg.Record) -> Movie:
    return Movie(
        id=row["id"],
        title=row["title"],
        year=row["year"],
        genre=row["genre"],
        quality=row["quality"],
        file_id=row["file_id"],
        channel_message_id=row["channel_message_id"],
        duration_sec=row["duration_sec"],
        views_count=row["views_count"],
        created_at=row["created_at"],
        content_type=str(row["content_type"] or "movie") if "content_type" in row else "movie",
        series_name=row.get("series_name"),
        season=row.get("season"),
        episode=row.get("episode"),
        channel_id=int(row["channel_id"] or 0) if "channel_id" in row else 0,
    )


def _record_to_product(row: asyncpg.Record) -> AffiliateProduct:
    return AffiliateProduct(
        id=row["id"],
        affiliate_url=row["affiliate_url"],
        product_name=row["product_name"],
        keywords=row["keywords"],
        is_active=bool(row["is_active"]),
        clicks_count=row["clicks_count"],
        verified_count=row["verified_count"],
        priority=int(row["priority"]) if "priority" in row else 1,
        platform=str(row["platform"]) if "platform" in row else "shopee",
    )


def _escape_like(value: str) -> str:
    return value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresDatabase(Database):
    """PostgreSQL backend using asyncpg connection pool."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Database pool is not initialized. Call init() first.")
        return self._pool

    async def init(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    referred_by BIGINT,
                    referral_count INTEGER NOT NULL DEFAULT 0,
                    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_active TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS movies (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    year INTEGER,
                    genre TEXT,
                    quality TEXT,
                    file_id TEXT NOT NULL,
                    channel_id BIGINT NOT NULL DEFAULT 0,
                    channel_message_id BIGINT NOT NULL,
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    views_count INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (channel_id, channel_message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_movies_title ON movies(title);
                CREATE INDEX IF NOT EXISTS idx_movies_genre ON movies(genre);

                CREATE TABLE IF NOT EXISTS affiliate_products (
                    id SERIAL PRIMARY KEY,
                    affiliate_url TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    keywords TEXT NOT NULL DEFAULT '',
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    clicks_count INTEGER NOT NULL DEFAULT 0,
                    verified_count INTEGER NOT NULL DEFAULT 0,
                    priority INTEGER NOT NULL DEFAULT 1,
                    platform TEXT NOT NULL DEFAULT 'shopee'
                );

                CREATE TABLE IF NOT EXISTS movie_requests (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    query TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS user_access (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    movie_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL,
                    unlocked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    expires_at TIMESTAMPTZ NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_user_access_lookup
                    ON user_access(user_id, expires_at);

                ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_count INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE affiliate_products ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 1;
                ALTER TABLE affiliate_products ADD COLUMN IF NOT EXISTS platform TEXT NOT NULL DEFAULT 'shopee';
                ALTER TABLE movies ADD COLUMN IF NOT EXISTS content_type TEXT NOT NULL DEFAULT 'movie';
                ALTER TABLE movies ADD COLUMN IF NOT EXISTS series_name TEXT;
                ALTER TABLE movies ADD COLUMN IF NOT EXISTS season INTEGER;
                ALTER TABLE movies ADD COLUMN IF NOT EXISTS episode INTEGER;
                ALTER TABLE movies ADD COLUMN IF NOT EXISTS channel_id BIGINT NOT NULL DEFAULT 0;
                ALTER TABLE movies DROP CONSTRAINT IF EXISTS movies_channel_message_id_key;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_movies_channel_msg
                    ON movies(channel_id, channel_message_id);
                CREATE INDEX IF NOT EXISTS idx_movies_series ON movies(content_type, series_name);
                """
            )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def upsert_user(self, user_id: int, username: str | None) -> None:
        # Zero-PII: never persist Telegram username in the database
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO users (user_id, username, joined_at, last_active)
                VALUES ($1, NULL, NOW(), NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    username = NULL,
                    last_active = NOW()
                """,
                user_id,
            )

    async def add_movie(
        self,
        title: str,
        year: int | None,
        genre: str | None,
        quality: str | None,
        file_id: str,
        channel_message_id: int,
        duration_sec: int = 0,
        content_type: str = "movie",
        series_name: str | None = None,
        season: int | None = None,
        episode: int | None = None,
        channel_id: int = 0,
    ) -> int:
        ctype = "series" if content_type == "series" else "movie"
        async with self.pool.acquire() as conn:
            movie_id = await conn.fetchval(
                """
                INSERT INTO movies (
                    title, year, genre, quality, file_id, channel_id, channel_message_id,
                    duration_sec, content_type, series_name, season, episode
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                ON CONFLICT (channel_id, channel_message_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    year = EXCLUDED.year,
                    genre = EXCLUDED.genre,
                    quality = EXCLUDED.quality,
                    file_id = EXCLUDED.file_id,
                    duration_sec = EXCLUDED.duration_sec,
                    content_type = EXCLUDED.content_type,
                    series_name = EXCLUDED.series_name,
                    season = EXCLUDED.season,
                    episode = EXCLUDED.episode
                RETURNING id
                """,
                title,
                year,
                genre,
                quality,
                file_id,
                channel_id,
                channel_message_id,
                duration_sec,
                ctype,
                series_name,
                season,
                episode,
            )
            return int(movie_id)

    async def search_movies(
        self, query: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        pattern = f"%{_escape_like(query)}%"
        async with self.pool.acquire() as conn:
            total = await conn.fetchval(
                """
                SELECT COUNT(*) FROM movies
                WHERE title ILIKE $1 ESCAPE '\\'
                   OR COALESCE(genre, '') ILIKE $1 ESCAPE '\\'
                   OR CAST(COALESCE(year, 0) AS TEXT) ILIKE $1 ESCAPE '\\'
                """,
                pattern,
            )
            rows = await conn.fetch(
                """
                SELECT * FROM movies
                WHERE title ILIKE $1 ESCAPE '\\'
                   OR COALESCE(genre, '') ILIKE $1 ESCAPE '\\'
                   OR CAST(COALESCE(year, 0) AS TEXT) ILIKE $1 ESCAPE '\\'
                ORDER BY id DESC
                LIMIT $2 OFFSET $3
                """,
                pattern,
                limit,
                offset,
            )
            return [_record_to_movie(r) for r in rows], int(total)

    async def list_recent_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        async with self.pool.acquire() as conn:
            total = await conn.fetchval("SELECT COUNT(*) FROM movies")
            rows = await conn.fetch(
                "SELECT * FROM movies ORDER BY id DESC LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
            return [_record_to_movie(r) for r in rows], int(total)

    async def list_popular_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        async with self.pool.acquire() as conn:
            total = await conn.fetchval("SELECT COUNT(*) FROM movies")
            rows = await conn.fetch(
                "SELECT * FROM movies ORDER BY views_count DESC, id DESC LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
            return [_record_to_movie(r) for r in rows], int(total)

    async def search_by_genre(
        self, genre: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        pattern = f"%{_escape_like(genre)}%"
        async with self.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM movies WHERE COALESCE(genre, '') ILIKE $1 ESCAPE '\\'",
                pattern,
            )
            rows = await conn.fetch(
                """
                SELECT * FROM movies
                WHERE COALESCE(genre, '') ILIKE $1 ESCAPE '\\'
                ORDER BY id DESC LIMIT $2 OFFSET $3
                """,
                pattern,
                limit,
                offset,
            )
            return [_record_to_movie(r) for r in rows], int(total)

    async def list_genres(self, limit: int = 20) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT genre FROM movies WHERE genre IS NOT NULL AND genre != '' LIMIT $1",
                limit * 3,
            )
        seen: set[str] = set()
        genres: list[str] = []
        for row in rows:
            for part in str(row["genre"]).split(","):
                cleaned = part.strip()
                if cleaned and cleaned.lower() not in seen:
                    seen.add(cleaned.lower())
                    genres.append(cleaned)
                    if len(genres) >= limit:
                        return genres
        return genres

    async def get_movie(self, movie_id: int) -> Movie | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM movies WHERE id = $1", movie_id)
            return _record_to_movie(row) if row else None

    async def increment_movie_views(self, movie_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE movies SET views_count = views_count + 1 WHERE id = $1",
                movie_id,
            )

    async def movie_exists_by_title(self, title: str) -> bool:
        async with self.pool.acquire() as conn:
            val = await conn.fetchval(
                "SELECT 1 FROM movies WHERE LOWER(title) = LOWER($1) LIMIT 1",
                title.strip(),
            )
            return val is not None

    async def list_standalone_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        async with self.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM movies WHERE COALESCE(content_type, 'movie') = 'movie'"
            )
            rows = await conn.fetch(
                """
                SELECT * FROM movies
                WHERE COALESCE(content_type, 'movie') = 'movie'
                ORDER BY id DESC LIMIT $1 OFFSET $2
                """,
                limit,
                offset,
            )
            return [_record_to_movie(r) for r in rows], int(total)

    async def list_series(
        self, genre_filter: str | None = None, limit: int = 10, offset: int = 0
    ) -> tuple[list[SeriesSummary], int]:
        async with self.pool.acquire() as conn:
            if genre_filter and genre_filter.strip():
                pat = f"%{_escape_like(genre_filter)}%"
                total = await conn.fetchval(
                    """
                    SELECT COUNT(DISTINCT LOWER(COALESCE(NULLIF(series_name, ''), title)))
                    FROM movies
                    WHERE content_type = 'series' AND COALESCE(genre, '') ILIKE $1 ESCAPE '\\'
                    """,
                    pat,
                )
                rows = await conn.fetch(
                    """
                    SELECT
                        MAX(COALESCE(NULLIF(series_name, ''), title)) AS s_name,
                        MAX(year) AS s_year,
                        MAX(genre) AS s_genre,
                        COUNT(*) AS ep_cnt,
                        MAX(COALESCE(season, 1)) AS max_s,
                        MAX(COALESCE(episode, 1)) AS max_e,
                        MAX(created_at) AS max_dt
                    FROM movies
                    WHERE content_type = 'series' AND COALESCE(genre, '') ILIKE $1 ESCAPE '\\'
                    GROUP BY LOWER(COALESCE(NULLIF(series_name, ''), title))
                    ORDER BY max_dt DESC
                    LIMIT $2 OFFSET $3
                    """,
                    pat,
                    limit,
                    offset,
                )
            else:
                total = await conn.fetchval(
                    """
                    SELECT COUNT(DISTINCT LOWER(COALESCE(NULLIF(series_name, ''), title)))
                    FROM movies WHERE content_type = 'series'
                    """
                )
                rows = await conn.fetch(
                    """
                    SELECT
                        MAX(COALESCE(NULLIF(series_name, ''), title)) AS s_name,
                        MAX(year) AS s_year,
                        MAX(genre) AS s_genre,
                        COUNT(*) AS ep_cnt,
                        MAX(COALESCE(season, 1)) AS max_s,
                        MAX(COALESCE(episode, 1)) AS max_e,
                        MAX(created_at) AS max_dt
                    FROM movies
                    WHERE content_type = 'series'
                    GROUP BY LOWER(COALESCE(NULLIF(series_name, ''), title))
                    ORDER BY max_dt DESC
                    LIMIT $1 OFFSET $2
                    """,
                    limit,
                    offset,
                )
            return [
                SeriesSummary(
                    series_name=str(r["s_name"]),
                    year=r["s_year"],
                    genre=r["s_genre"],
                    episode_count=int(r["ep_cnt"]),
                    latest_season=int(r["max_s"] or 1),
                    latest_episode=int(r["max_e"] or 1),
                    latest_at=r["max_dt"],
                )
                for r in rows
            ], int(total)

    async def list_series_episodes(self, series_name: str) -> list[Movie]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM movies
                WHERE content_type = 'series'
                  AND LOWER(COALESCE(NULLIF(series_name, ''), title)) = LOWER($1)
                ORDER BY COALESCE(season, 1) ASC, COALESCE(episode, 1) ASC, id ASC
                """,
                series_name.strip(),
            )
            return [_record_to_movie(r) for r in rows]

    async def episode_exists(self, series_name: str, season: int, episode: int) -> bool:
        async with self.pool.acquire() as conn:
            val = await conn.fetchval(
                """
                SELECT 1 FROM movies
                WHERE content_type = 'series'
                  AND LOWER(COALESCE(NULLIF(series_name, ''), title)) = LOWER($1)
                  AND COALESCE(season, 1) = $2
                  AND COALESCE(episode, 1) = $3
                LIMIT 1
                """,
                series_name.strip(),
                season,
                episode,
            )
            return val is not None

    async def add_affiliate_product(
        self,
        affiliate_url: str,
        product_name: str,
        keywords: str = "",
        priority: int = 1,
        platform: str = "shopee",
    ) -> int:
        prio = max(1, min(10, priority))
        plat = platform.strip().lower() or "shopee"
        async with self.pool.acquire() as conn:
            pid = await conn.fetchval(
                """
                INSERT INTO affiliate_products (affiliate_url, product_name, keywords, priority, platform)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                affiliate_url.strip(),
                product_name.strip(),
                keywords.strip(),
                prio,
                plat,
            )
            return int(pid)

    async def list_affiliate_products(self, active_only: bool = True) -> list[AffiliateProduct]:
        query = "SELECT * FROM affiliate_products"
        if active_only:
            query += " WHERE is_active = TRUE"
        query += " ORDER BY id DESC"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query)
            return [_record_to_product(r) for r in rows]

    async def delete_affiliate_product(self, product_id: int) -> bool:
        async with self.pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM affiliate_products WHERE id = $1", product_id
            )
            return res.endswith("1")

    async def get_random_affiliate_product(self) -> AffiliateProduct | None:
        products = await self.list_affiliate_products(active_only=True)
        if not products:
            return None
        weights = [max(1, p.priority) for p in products]
        return random.choices(products, weights=weights, k=1)[0]

    async def get_affiliate_product(self, product_id: int) -> AffiliateProduct | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM affiliate_products WHERE id = $1", product_id
            )
            return _record_to_product(row) if row else None

    async def increment_product_click(self, product_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE affiliate_products SET clicks_count = clicks_count + 1 WHERE id = $1",
                product_id,
            )

    async def increment_product_verified(self, product_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE affiliate_products SET verified_count = verified_count + 1 WHERE id = $1",
                product_id,
            )

    async def has_active_access(
        self, user_id: int, movie_id: int, unlock_mode: str
    ) -> bool:
        now = datetime.now(UTC)
        async with self.pool.acquire() as conn:
            if unlock_mode == "per_movie":
                val = await conn.fetchval(
                    """
                    SELECT 1 FROM user_access
                    WHERE user_id = $1 AND movie_id = $2 AND expires_at > $3
                    LIMIT 1
                    """,
                    user_id,
                    movie_id,
                    now,
                )
            else:
                val = await conn.fetchval(
                    """
                    SELECT 1 FROM user_access
                    WHERE user_id = $1 AND expires_at > $2
                    LIMIT 1
                    """,
                    user_id,
                    now,
                )
            return val is not None

    async def get_active_expiry(self, user_id: int) -> datetime | None:
        now = datetime.now(UTC)
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                """
                SELECT expires_at FROM user_access
                WHERE user_id = $1 AND expires_at > $2
                ORDER BY expires_at DESC
                LIMIT 1
                """,
                user_id,
                now,
            )

    async def grant_access(
        self,
        user_id: int,
        movie_id: int,
        product_id: int,
        duration_hours: int,
    ) -> None:
        now = datetime.now(UTC)
        expires = now + timedelta(hours=duration_hours)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO user_access (user_id, movie_id, product_id, unlocked_at, expires_at)
                VALUES ($1, $2, $3, $4, $5)
                """,
                user_id,
                movie_id,
                product_id,
                now,
                expires,
            )

    async def get_stats(self) -> BotStats:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    (SELECT COUNT(*) FROM movies) AS total_movies,
                    (SELECT COUNT(*) FROM users) AS total_users,
                    (SELECT COUNT(*) FROM affiliate_products WHERE is_active = TRUE) AS total_products,
                    (SELECT COUNT(*) FROM user_access) AS total_unlocks,
                    (SELECT COALESCE(SUM(referral_count), 0) FROM users) AS total_referrals,
                    (SELECT COUNT(*) FROM movie_requests) AS pending_requests
                """
            )
            return BotStats(
                total_movies=int(row["total_movies"]),
                total_users=int(row["total_users"]),
                total_products=int(row["total_products"]),
                total_unlocks=int(row["total_unlocks"]),
                total_referrals=int(row["total_referrals"]),
                pending_requests=int(row["pending_requests"]),
            )

    async def record_referral(
        self, user_id: int, referrer_id: int, bonus_hours: int
    ) -> bool:
        if user_id == referrer_id:
            return False
        async with self.pool.acquire() as conn, conn.transaction():
            existing = await conn.fetchval(
                "SELECT referred_by FROM users WHERE user_id = $1", user_id
            )
            if existing is not None:
                return False
            await conn.execute(
                """
                    INSERT INTO users (user_id, referred_by)
                    VALUES ($1, $2)
                    ON CONFLICT (user_id) DO UPDATE SET
                        referred_by = COALESCE(users.referred_by, EXCLUDED.referred_by)
                    """,
                user_id,
                referrer_id,
            )
            await conn.execute(
                """
                    INSERT INTO users (user_id, referral_count)
                    VALUES ($1, 1)
                    ON CONFLICT (user_id) DO UPDATE SET
                        referral_count = users.referral_count + 1
                    """,
                referrer_id,
            )
            now = datetime.now(UTC)
            latest = await conn.fetchval(
                """
                    SELECT expires_at FROM user_access
                    WHERE user_id = $1 AND expires_at > $2
                    ORDER BY expires_at DESC LIMIT 1
                    """,
                referrer_id,
                now,
            )
            base_time = latest if (latest and latest > now) else now
            new_expiry = base_time + timedelta(hours=bonus_hours)
            await conn.execute(
                """
                    INSERT INTO user_access (user_id, movie_id, product_id, unlocked_at, expires_at)
                    VALUES ($1, 0, 0, $2, $3)
                    """,
                referrer_id,
                now,
                new_expiry,
            )
            return True

    async def get_referral_count(self, user_id: int) -> int:
        async with self.pool.acquire() as conn:
            val = await conn.fetchval(
                "SELECT referral_count FROM users WHERE user_id = $1", user_id
            )
            return int(val) if val is not None else 0

    async def add_movie_request(self, user_id: int, query: str) -> int:
        async with self.pool.acquire() as conn:
            rid = await conn.fetchval(
                "INSERT INTO movie_requests (user_id, query) VALUES ($1, $2) RETURNING id",
                user_id,
                query.strip(),
            )
            return int(rid)

    async def list_movie_requests(self, limit: int = 20) -> list[MovieRequest]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM movie_requests ORDER BY id DESC LIMIT $1", limit
            )
            return [
                MovieRequest(
                    id=int(r["id"]),
                    user_id=int(r["user_id"]),
                    query=str(r["query"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def list_all_user_ids(self) -> list[int]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id FROM users")
            return [int(r["user_id"]) for r in rows]
