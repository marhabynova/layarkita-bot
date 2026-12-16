"""Async SQLite database implementation (local dev, testing, and single-node VPS)."""

import random
from datetime import UTC, datetime, timedelta

import aiosqlite

from app.db.base import AffiliateProduct, BotStats, Database, Movie, MovieRequest, SeriesSummary


def _parse_dt(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _row_to_movie(row: aiosqlite.Row) -> Movie:
    keys = row.keys()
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
        created_at=_parse_dt(row["created_at"]),
        content_type=str(row["content_type"] or "movie") if "content_type" in keys else "movie",
        series_name=row["series_name"] if "series_name" in keys else None,
        season=row["season"] if "season" in keys else None,
        episode=row["episode"] if "episode" in keys else None,
        channel_id=int(row["channel_id"] or 0) if "channel_id" in keys else 0,
    )


def _row_to_product(row: aiosqlite.Row) -> AffiliateProduct:
    keys = row.keys()
    return AffiliateProduct(
        id=row["id"],
        affiliate_url=row["affiliate_url"],
        product_name=row["product_name"],
        keywords=row["keywords"],
        is_active=bool(row["is_active"]),
        clicks_count=row["clicks_count"],
        verified_count=row["verified_count"],
        priority=int(row["priority"]) if "priority" in keys else 1,
        platform=str(row["platform"]) if "platform" in keys else "shopee",
    )


def _escape_like(value: str) -> str:
    return value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLiteDatabase(Database):
    """SQLite backend using aiosqlite."""

    def __init__(self, db_path: str = "movies.db") -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not initialized. Call init() first.")
        return self._conn

    async def init(self) -> None:
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        if self._db_path != ":memory:":
            await self._conn.execute("PRAGMA journal_mode=WAL;")
            await self._conn.execute("PRAGMA synchronous=NORMAL;")
            await self._conn.execute("PRAGMA busy_timeout=5000;")
            await self._conn.execute("PRAGMA cache_size=-16000;")
            await self._conn.execute("PRAGMA temp_store=MEMORY;")
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                referred_by INTEGER,
                referral_count INTEGER NOT NULL DEFAULT 0,
                joined_at TEXT NOT NULL,
                last_active TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS movies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                year INTEGER,
                genre TEXT,
                quality TEXT,
                file_id TEXT NOT NULL,
                channel_id INTEGER NOT NULL DEFAULT 0,
                channel_message_id INTEGER NOT NULL,
                duration_sec INTEGER NOT NULL DEFAULT 0,
                views_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(channel_id, channel_message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_movies_title ON movies(title);
            CREATE INDEX IF NOT EXISTS idx_movies_genre ON movies(genre);

            CREATE TABLE IF NOT EXISTS affiliate_products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                affiliate_url TEXT NOT NULL,
                product_name TEXT NOT NULL,
                keywords TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                clicks_count INTEGER NOT NULL DEFAULT 0,
                verified_count INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 1,
                platform TEXT NOT NULL DEFAULT 'shopee'
            );

            CREATE TABLE IF NOT EXISTS movie_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                movie_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                unlocked_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_user_access_lookup
                ON user_access(user_id, expires_at);
            """
        )
        # Safe additive migrations for existing DB files
        for ddl in (
            "ALTER TABLE users ADD COLUMN referred_by INTEGER",
            "ALTER TABLE users ADD COLUMN referral_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE affiliate_products ADD COLUMN priority INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE affiliate_products ADD COLUMN platform TEXT NOT NULL DEFAULT 'shopee'",
            "ALTER TABLE movies ADD COLUMN content_type TEXT NOT NULL DEFAULT 'movie'",
            "ALTER TABLE movies ADD COLUMN series_name TEXT",
            "ALTER TABLE movies ADD COLUMN season INTEGER",
            "ALTER TABLE movies ADD COLUMN episode INTEGER",
            "ALTER TABLE movies ADD COLUMN channel_id INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await self.conn.execute(ddl)
            except aiosqlite.OperationalError:
                pass
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_movies_series ON movies(content_type, series_name)"
        )
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_movies_channel_msg ON movies(channel_id, channel_message_id)"
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def upsert_user(self, user_id: int, username: str | None) -> None:
        now = datetime.now(UTC).isoformat()
        # Zero-PII: never persist Telegram username in the database
        await self.conn.execute(
            """
            INSERT INTO users (user_id, username, joined_at, last_active)
            VALUES (?, NULL, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = NULL,
                last_active = excluded.last_active
            """,
            (user_id, now, now),
        )
        await self.conn.commit()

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
        now = datetime.now(UTC).isoformat()
        ctype = "series" if content_type == "series" else "movie"
        await self.conn.execute(
            """
            INSERT INTO movies (
                title, year, genre, quality, file_id, channel_id, channel_message_id,
                duration_sec, created_at, content_type, series_name, season, episode
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id, channel_message_id) DO UPDATE SET
                title = excluded.title,
                year = excluded.year,
                genre = excluded.genre,
                quality = excluded.quality,
                file_id = excluded.file_id,
                duration_sec = excluded.duration_sec,
                content_type = excluded.content_type,
                series_name = excluded.series_name,
                season = excluded.season,
                episode = excluded.episode
            """,
            (
                title,
                year,
                genre,
                quality,
                file_id,
                channel_id,
                channel_message_id,
                duration_sec,
                now,
                ctype,
                series_name,
                season,
                episode,
            ),
        )
        await self.conn.commit()
        cursor = await self.conn.execute(
            "SELECT id FROM movies WHERE channel_id = ? AND channel_message_id = ?",
            (channel_id, channel_message_id),
        )
        row = await cursor.fetchone()
        return int(row["id"])

    async def search_movies(
        self, query: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        pattern = f"%{_escape_like(query)}%"
        count_cur = await self.conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM movies
            WHERE title LIKE ? ESCAPE '\\' COLLATE NOCASE
               OR COALESCE(genre, '') LIKE ? ESCAPE '\\' COLLATE NOCASE
               OR CAST(COALESCE(year, 0) AS TEXT) LIKE ? ESCAPE '\\'
            """,
            (pattern, pattern, pattern),
        )
        total = int((await count_cur.fetchone())["cnt"])

        cur = await self.conn.execute(
            """
            SELECT * FROM movies
            WHERE title LIKE ? ESCAPE '\\' COLLATE NOCASE
               OR COALESCE(genre, '') LIKE ? ESCAPE '\\' COLLATE NOCASE
               OR CAST(COALESCE(year, 0) AS TEXT) LIKE ? ESCAPE '\\'
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (pattern, pattern, pattern, limit, offset),
        )
        rows = await cur.fetchall()
        return [_row_to_movie(r) for r in rows], total

    async def list_recent_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        count_cur = await self.conn.execute("SELECT COUNT(*) AS cnt FROM movies")
        total = int((await count_cur.fetchone())["cnt"])
        cur = await self.conn.execute(
            "SELECT * FROM movies ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
        )
        rows = await cur.fetchall()
        return [_row_to_movie(r) for r in rows], total

    async def list_popular_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        count_cur = await self.conn.execute("SELECT COUNT(*) AS cnt FROM movies")
        total = int((await count_cur.fetchone())["cnt"])
        cur = await self.conn.execute(
            "SELECT * FROM movies ORDER BY views_count DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        rows = await cur.fetchall()
        return [_row_to_movie(r) for r in rows], total

    async def search_by_genre(
        self, genre: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        pattern = f"%{_escape_like(genre)}%"
        count_cur = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM movies WHERE COALESCE(genre, '') LIKE ? ESCAPE '\\' COLLATE NOCASE",
            (pattern,),
        )
        total = int((await count_cur.fetchone())["cnt"])
        cur = await self.conn.execute(
            """
            SELECT * FROM movies
            WHERE COALESCE(genre, '') LIKE ? ESCAPE '\\' COLLATE NOCASE
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (pattern, limit, offset),
        )
        rows = await cur.fetchall()
        return [_row_to_movie(r) for r in rows], total

    async def list_genres(self, limit: int = 20) -> list[str]:
        cur = await self.conn.execute(
            "SELECT DISTINCT genre FROM movies WHERE genre IS NOT NULL AND genre != '' LIMIT ?",
            (limit * 3,),
        )
        rows = await cur.fetchall()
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
        cur = await self.conn.execute("SELECT * FROM movies WHERE id = ?", (movie_id,))
        row = await cur.fetchone()
        return _row_to_movie(row) if row else None

    async def increment_movie_views(self, movie_id: int) -> None:
        await self.conn.execute(
            "UPDATE movies SET views_count = views_count + 1 WHERE id = ?", (movie_id,)
        )
        await self.conn.commit()

    async def movie_exists_by_title(self, title: str) -> bool:
        cur = await self.conn.execute(
            "SELECT 1 FROM movies WHERE LOWER(title) = LOWER(?) LIMIT 1",
            (title.strip(),),
        )
        return (await cur.fetchone()) is not None

    async def list_standalone_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        count_cur = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM movies WHERE COALESCE(content_type, 'movie') = 'movie'"
        )
        total = int((await count_cur.fetchone())["cnt"])
        cur = await self.conn.execute(
            """
            SELECT * FROM movies
            WHERE COALESCE(content_type, 'movie') = 'movie'
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        rows = await cur.fetchall()
        return [_row_to_movie(r) for r in rows], total

    async def list_series(
        self, genre_filter: str | None = None, limit: int = 10, offset: int = 0
    ) -> tuple[list[SeriesSummary], int]:
        where = "WHERE content_type = 'series'"
        params: list[object] = []
        if genre_filter and genre_filter.strip():
            where += " AND COALESCE(genre, '') LIKE ? ESCAPE '\\' COLLATE NOCASE"
            params.append(f"%{_escape_like(genre_filter)}%")

        count_cur = await self.conn.execute(
            f"""
            SELECT COUNT(DISTINCT LOWER(COALESCE(NULLIF(series_name, ''), title))) AS cnt
            FROM movies {where}
            """,
            tuple(params),
        )
        total = int((await count_cur.fetchone())["cnt"])

        cur = await self.conn.execute(
            f"""
            SELECT
                COALESCE(NULLIF(series_name, ''), title) AS s_name,
                MAX(year) AS s_year,
                MAX(genre) AS s_genre,
                COUNT(*) AS ep_cnt,
                MAX(COALESCE(season, 1)) AS max_s,
                MAX(COALESCE(episode, 1)) AS max_e,
                MAX(created_at) AS max_dt
            FROM movies
            {where}
            GROUP BY LOWER(COALESCE(NULLIF(series_name, ''), title))
            ORDER BY max_dt DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        )
        rows = await cur.fetchall()
        summaries = [
            SeriesSummary(
                series_name=str(r["s_name"]),
                year=r["s_year"],
                genre=r["s_genre"],
                episode_count=int(r["ep_cnt"]),
                latest_season=int(r["max_s"] or 1),
                latest_episode=int(r["max_e"] or 1),
                latest_at=_parse_dt(r["max_dt"]),
            )
            for r in rows
        ]
        return summaries, total

    async def list_series_episodes(self, series_name: str) -> list[Movie]:
        cur = await self.conn.execute(
            """
            SELECT * FROM movies
            WHERE content_type = 'series'
              AND LOWER(COALESCE(NULLIF(series_name, ''), title)) = LOWER(?)
            ORDER BY COALESCE(season, 1) ASC, COALESCE(episode, 1) ASC, id ASC
            """,
            (series_name.strip(),),
        )
        rows = await cur.fetchall()
        return [_row_to_movie(r) for r in rows]

    async def episode_exists(self, series_name: str, season: int, episode: int) -> bool:
        cur = await self.conn.execute(
            """
            SELECT 1 FROM movies
            WHERE content_type = 'series'
              AND LOWER(COALESCE(NULLIF(series_name, ''), title)) = LOWER(?)
              AND COALESCE(season, 1) = ?
              AND COALESCE(episode, 1) = ?
            LIMIT 1
            """,
            (series_name.strip(), season, episode),
        )
        return (await cur.fetchone()) is not None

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
        cur = await self.conn.execute(
            """
            INSERT INTO affiliate_products (affiliate_url, product_name, keywords, priority, platform)
            VALUES (?, ?, ?, ?, ?)
            """,
            (affiliate_url.strip(), product_name.strip(), keywords.strip(), prio, plat),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def list_affiliate_products(self, active_only: bool = True) -> list[AffiliateProduct]:
        query = "SELECT * FROM affiliate_products"
        if active_only:
            query += " WHERE is_active = 1"
        query += " ORDER BY id DESC"
        cur = await self.conn.execute(query)
        rows = await cur.fetchall()
        return [_row_to_product(r) for r in rows]

    async def delete_affiliate_product(self, product_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM affiliate_products WHERE id = ?", (product_id,)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def get_random_affiliate_product(self) -> AffiliateProduct | None:
        products = await self.list_affiliate_products(active_only=True)
        if not products:
            return None
        weights = [max(1, p.priority) for p in products]
        return random.choices(products, weights=weights, k=1)[0]

    async def get_affiliate_product(self, product_id: int) -> AffiliateProduct | None:
        cur = await self.conn.execute(
            "SELECT * FROM affiliate_products WHERE id = ?", (product_id,)
        )
        row = await cur.fetchone()
        return _row_to_product(row) if row else None

    async def increment_product_click(self, product_id: int) -> None:
        await self.conn.execute(
            "UPDATE affiliate_products SET clicks_count = clicks_count + 1 WHERE id = ?",
            (product_id,),
        )
        await self.conn.commit()

    async def increment_product_verified(self, product_id: int) -> None:
        await self.conn.execute(
            "UPDATE affiliate_products SET verified_count = verified_count + 1 WHERE id = ?",
            (product_id,),
        )
        await self.conn.commit()

    async def has_active_access(
        self, user_id: int, movie_id: int, unlock_mode: str
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        if unlock_mode == "per_movie":
            cur = await self.conn.execute(
                """
                SELECT 1 FROM user_access
                WHERE user_id = ? AND movie_id = ? AND expires_at > ?
                LIMIT 1
                """,
                (user_id, movie_id, now),
            )
        else:
            cur = await self.conn.execute(
                """
                SELECT 1 FROM user_access
                WHERE user_id = ? AND expires_at > ?
                LIMIT 1
                """,
                (user_id, now),
            )
        return (await cur.fetchone()) is not None

    async def get_active_expiry(self, user_id: int) -> datetime | None:
        now = datetime.now(UTC).isoformat()
        cur = await self.conn.execute(
            """
            SELECT expires_at FROM user_access
            WHERE user_id = ? AND expires_at > ?
            ORDER BY expires_at DESC
            LIMIT 1
            """,
            (user_id, now),
        )
        row = await cur.fetchone()
        return _parse_dt(row["expires_at"]) if row else None

    async def grant_access(
        self,
        user_id: int,
        movie_id: int,
        product_id: int,
        duration_hours: int,
    ) -> None:
        now = datetime.now(UTC)
        expires = now + timedelta(hours=duration_hours)
        await self.conn.execute(
            """
            INSERT INTO user_access (user_id, movie_id, product_id, unlocked_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, movie_id, product_id, now.isoformat(), expires.isoformat()),
        )
        await self.conn.commit()

    async def get_stats(self) -> BotStats:
        movies_cnt = (
            await (await self.conn.execute("SELECT COUNT(*) AS c FROM movies")).fetchone()
        )["c"]
        users_cnt = (
            await (await self.conn.execute("SELECT COUNT(*) AS c FROM users")).fetchone()
        )["c"]
        products_cnt = (
            await (
                await self.conn.execute(
                    "SELECT COUNT(*) AS c FROM affiliate_products WHERE is_active = 1"
                )
            ).fetchone()
        )["c"]
        unlocks_cnt = (
            await (await self.conn.execute("SELECT COUNT(*) AS c FROM user_access")).fetchone()
        )["c"]
        refs_cnt = (
            await (
                await self.conn.execute(
                    "SELECT COALESCE(SUM(referral_count), 0) AS c FROM users"
                )
            ).fetchone()
        )["c"]
        reqs_cnt = (
            await (await self.conn.execute("SELECT COUNT(*) AS c FROM movie_requests")).fetchone()
        )["c"]
        return BotStats(
            total_movies=int(movies_cnt),
            total_users=int(users_cnt),
            total_products=int(products_cnt),
            total_unlocks=int(unlocks_cnt),
            total_referrals=int(refs_cnt),
            pending_requests=int(reqs_cnt),
        )

    async def record_referral(
        self, user_id: int, referrer_id: int, bonus_hours: int
    ) -> bool:
        if user_id == referrer_id:
            return False
        cur = await self.conn.execute(
            "SELECT referred_by FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cur.fetchone()
        if row and row["referred_by"] is not None:
            return False

        now = datetime.now(UTC)
        await self.upsert_user(user_id, None)
        await self.conn.execute(
            "UPDATE users SET referred_by = ? WHERE user_id = ? AND referred_by IS NULL",
            (referrer_id, user_id),
        )
        await self.upsert_user(referrer_id, None)
        await self.conn.execute(
            "UPDATE users SET referral_count = referral_count + 1 WHERE user_id = ?",
            (referrer_id,),
        )
        # Grant bonus hours to referrer
        latest = await self.get_active_expiry(referrer_id)
        base_time = latest if (latest and latest > now) else now
        new_expiry = (base_time + timedelta(hours=bonus_hours)).isoformat()
        await self.conn.execute(
            """
            INSERT INTO user_access (user_id, movie_id, product_id, unlocked_at, expires_at)
            VALUES (?, 0, 0, ?, ?)
            """,
            (referrer_id, now.isoformat(), new_expiry),
        )
        await self.conn.commit()
        return True

    async def get_referral_count(self, user_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT referral_count FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cur.fetchone()
        return int(row["referral_count"]) if row else 0

    async def add_movie_request(self, user_id: int, query: str) -> int:
        now = datetime.now(UTC).isoformat()
        cur = await self.conn.execute(
            "INSERT INTO movie_requests (user_id, query, created_at) VALUES (?, ?, ?)",
            (user_id, query.strip(), now),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def list_movie_requests(self, limit: int = 20) -> list[MovieRequest]:
        cur = await self.conn.execute(
            "SELECT * FROM movie_requests ORDER BY id DESC LIMIT ?", (limit,)
        )
        rows = await cur.fetchall()
        return [
            MovieRequest(
                id=int(r["id"]),
                user_id=int(r["user_id"]),
                query=str(r["query"]),
                created_at=_parse_dt(r["created_at"]),
            )
            for r in rows
        ]

    async def list_all_user_ids(self) -> list[int]:
        cur = await self.conn.execute("SELECT user_id FROM users")
        rows = await cur.fetchall()
        return [int(r["user_id"]) for r in rows]
