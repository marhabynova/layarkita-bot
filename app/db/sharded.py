"""Multi-database sharded repository for scaling beyond single free-tier DB limits."""

import asyncio
from datetime import datetime

from app.db.base import AffiliateProduct, BotStats, Database, Movie, MovieRequest, SeriesSummary


class ShardedDatabase(Database):
    """Distributes movie catalog across multiple DB shards while keeping auth/gate on Shard 0."""

    def __init__(self, shards: list[Database]) -> None:
        if not shards:
            raise ValueError("ShardedDatabase requires at least one Database shard.")
        self._shards = shards
        self._primary = shards[0]

    @property
    def shards(self) -> list[Database]:
        return self._shards

    async def init(self) -> None:
        await asyncio.gather(*(s.init() for s in self._shards))

    async def close(self) -> None:
        await asyncio.gather(*(s.close() for s in self._shards))

    async def upsert_user(self, user_id: int, username: str | None) -> None:
        await self._primary.upsert_user(user_id, username)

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
        # Deterministic shard placement by (channel_id, channel_message_id)
        shard_idx = abs(channel_id * 1_000_003 + channel_message_id) % len(self._shards)
        local_id = await self._shards[shard_idx].add_movie(
            title=title,
            year=year,
            genre=genre,
            quality=quality,
            file_id=file_id,
            channel_message_id=channel_message_id,
            duration_sec=duration_sec,
            content_type=content_type,
            series_name=series_name,
            season=season,
            episode=episode,
            channel_id=channel_id,
        )
        # Encode shard index into global movie ID: local_id * 100 + shard_idx (supports up to 100 shards)
        return local_id * 100 + shard_idx

    def _decode_id(self, global_id: int) -> tuple[int, int]:
        if len(self._shards) == 1:
            return 0, global_id
        shard_idx = global_id % 100
        local_id = global_id // 100
        if shard_idx < len(self._shards) and local_id > 0:
            return shard_idx, local_id
        return 0, global_id

    def _tag_movie(self, shard_idx: int, movie: Movie) -> Movie:
        if len(self._shards) == 1:
            return movie
        return Movie(
            id=movie.id * 100 + shard_idx,
            title=movie.title,
            year=movie.year,
            genre=movie.genre,
            quality=movie.quality,
            file_id=movie.file_id,
            channel_message_id=movie.channel_message_id,
            duration_sec=movie.duration_sec,
            views_count=movie.views_count,
            created_at=movie.created_at,
            content_type=movie.content_type,
            series_name=movie.series_name,
            season=movie.season,
            episode=movie.episode,
            channel_id=movie.channel_id,
        )

    async def search_movies(
        self, query: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        fetch_n = offset + limit
        results = await asyncio.gather(
            *(s.search_movies(query, limit=fetch_n, offset=0) for s in self._shards)
        )
        merged: list[Movie] = []
        total = 0
        for idx, (items, cnt) in enumerate(results):
            total += cnt
            merged.extend(self._tag_movie(idx, m) for m in items)
        merged.sort(key=lambda m: m.created_at, reverse=True)
        return merged[offset : offset + limit], total

    async def list_recent_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        fetch_n = offset + limit
        results = await asyncio.gather(
            *(s.list_recent_movies(limit=fetch_n, offset=0) for s in self._shards)
        )
        merged: list[Movie] = []
        total = 0
        for idx, (items, cnt) in enumerate(results):
            total += cnt
            merged.extend(self._tag_movie(idx, m) for m in items)
        merged.sort(key=lambda m: m.created_at, reverse=True)
        return merged[offset : offset + limit], total

    async def list_popular_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        fetch_n = offset + limit
        results = await asyncio.gather(
            *(s.list_popular_movies(limit=fetch_n, offset=0) for s in self._shards)
        )
        merged: list[Movie] = []
        total = 0
        for idx, (items, cnt) in enumerate(results):
            total += cnt
            merged.extend(self._tag_movie(idx, m) for m in items)
        merged.sort(key=lambda m: (m.views_count, m.created_at), reverse=True)
        return merged[offset : offset + limit], total

    async def search_by_genre(
        self, genre: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        fetch_n = offset + limit
        results = await asyncio.gather(
            *(s.search_by_genre(genre, limit=fetch_n, offset=0) for s in self._shards)
        )
        merged: list[Movie] = []
        total = 0
        for idx, (items, cnt) in enumerate(results):
            total += cnt
            merged.extend(self._tag_movie(idx, m) for m in items)
        merged.sort(key=lambda m: m.created_at, reverse=True)
        return merged[offset : offset + limit], total

    async def list_genres(self, limit: int = 20) -> list[str]:
        results = await asyncio.gather(*(s.list_genres(limit=limit) for s in self._shards))
        seen: set[str] = set()
        genres: list[str] = []
        for g_list in results:
            for g in g_list:
                if g.lower() not in seen:
                    seen.add(g.lower())
                    genres.append(g)
                    if len(genres) >= limit:
                        return genres
        return genres

    async def get_movie(self, movie_id: int) -> Movie | None:
        shard_idx, local_id = self._decode_id(movie_id)
        movie = await self._shards[shard_idx].get_movie(local_id)
        return self._tag_movie(shard_idx, movie) if movie else None

    async def increment_movie_views(self, movie_id: int) -> None:
        shard_idx, local_id = self._decode_id(movie_id)
        await self._shards[shard_idx].increment_movie_views(local_id)

    async def movie_exists_by_title(self, title: str) -> bool:
        results = await asyncio.gather(*(s.movie_exists_by_title(title) for s in self._shards))
        return any(results)

    async def list_standalone_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        fetch_n = offset + limit
        results = await asyncio.gather(
            *(s.list_standalone_movies(limit=fetch_n, offset=0) for s in self._shards)
        )
        merged: list[Movie] = []
        total = 0
        for idx, (items, cnt) in enumerate(results):
            total += cnt
            merged.extend(self._tag_movie(idx, m) for m in items)
        merged.sort(key=lambda m: m.created_at, reverse=True)
        return merged[offset : offset + limit], total

    async def list_series(
        self, genre_filter: str | None = None, limit: int = 10, offset: int = 0
    ) -> tuple[list[SeriesSummary], int]:
        results = await asyncio.gather(
            *(s.list_series(genre_filter=genre_filter, limit=500, offset=0) for s in self._shards)
        )
        by_key: dict[str, SeriesSummary] = {}
        for items, _ in results:
            for item in items:
                key = item.series_name.strip().lower()
                existing = by_key.get(key)
                if existing is None:
                    by_key[key] = SeriesSummary(
                        series_name=item.series_name,
                        year=item.year,
                        genre=item.genre,
                        episode_count=item.episode_count,
                        latest_season=item.latest_season,
                        latest_episode=item.latest_episode,
                        latest_at=item.latest_at,
                    )
                else:
                    existing.episode_count += item.episode_count
                    if existing.year is None and item.year is not None:
                        existing.year = item.year
                    if not existing.genre and item.genre:
                        existing.genre = item.genre
                    if (item.latest_season, item.latest_episode) > (
                        existing.latest_season,
                        existing.latest_episode,
                    ):
                        existing.latest_season = item.latest_season
                        existing.latest_episode = item.latest_episode
                    existing.latest_at = max(existing.latest_at, item.latest_at)

        ordered = sorted(by_key.values(), key=lambda s: s.latest_at, reverse=True)
        return ordered[offset : offset + limit], len(ordered)

    async def list_series_episodes(self, series_name: str) -> list[Movie]:
        results = await asyncio.gather(
            *(s.list_series_episodes(series_name) for s in self._shards)
        )
        merged: list[Movie] = []
        for idx, items in enumerate(results):
            merged.extend(self._tag_movie(idx, m) for m in items)
        merged.sort(key=lambda m: (m.season or 1, m.episode or 1, m.id))
        return merged

    async def episode_exists(self, series_name: str, season: int, episode: int) -> bool:
        results = await asyncio.gather(
            *(s.episode_exists(series_name, season, episode) for s in self._shards)
        )
        return any(results)

    async def add_affiliate_product(
        self,
        affiliate_url: str,
        product_name: str,
        keywords: str = "",
        priority: int = 1,
        platform: str = "shopee",
    ) -> int:
        return await self._primary.add_affiliate_product(
            affiliate_url, product_name, keywords, priority=priority, platform=platform
        )

    async def list_affiliate_products(self, active_only: bool = True) -> list[AffiliateProduct]:
        return await self._primary.list_affiliate_products(active_only=active_only)

    async def delete_affiliate_product(self, product_id: int) -> bool:
        return await self._primary.delete_affiliate_product(product_id)

    async def get_random_affiliate_product(self) -> AffiliateProduct | None:
        return await self._primary.get_random_affiliate_product()

    async def get_affiliate_product(self, product_id: int) -> AffiliateProduct | None:
        return await self._primary.get_affiliate_product(product_id)

    async def increment_product_click(self, product_id: int) -> None:
        await self._primary.increment_product_click(product_id)

    async def increment_product_verified(self, product_id: int) -> None:
        await self._primary.increment_product_verified(product_id)

    async def has_active_access(
        self, user_id: int, movie_id: int, unlock_mode: str
    ) -> bool:
        return await self._primary.has_active_access(user_id, movie_id, unlock_mode)

    async def get_active_expiry(self, user_id: int) -> datetime | None:
        return await self._primary.get_active_expiry(user_id)

    async def grant_access(
        self,
        user_id: int,
        movie_id: int,
        product_id: int,
        duration_hours: int,
    ) -> None:
        await self._primary.grant_access(user_id, movie_id, product_id, duration_hours)

    async def get_stats(self) -> BotStats:
        shard_stats = await asyncio.gather(*(s.get_stats() for s in self._shards))
        primary = shard_stats[0]
        return BotStats(
            total_movies=sum(st.total_movies for st in shard_stats),
            total_users=primary.total_users,
            total_products=primary.total_products,
            total_unlocks=primary.total_unlocks,
            total_referrals=primary.total_referrals,
            pending_requests=primary.pending_requests,
        )

    async def record_referral(
        self, user_id: int, referrer_id: int, bonus_hours: int
    ) -> bool:
        return await self._primary.record_referral(user_id, referrer_id, bonus_hours)

    async def get_referral_count(self, user_id: int) -> int:
        return await self._primary.get_referral_count(user_id)

    async def add_movie_request(self, user_id: int, query: str) -> int:
        return await self._primary.add_movie_request(user_id, query)

    async def list_movie_requests(self, limit: int = 20) -> list[MovieRequest]:
        return await self._primary.list_movie_requests(limit=limit)

    async def list_all_user_ids(self) -> list[int]:
        return await self._primary.list_all_user_ids()
