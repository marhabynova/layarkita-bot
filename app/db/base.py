"""Database models and abstract repository interface."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime


@dataclass(slots=True)
class Movie:
    """Indexed movie or series episode metadata stored in the database."""

    id: int
    title: str
    year: int | None
    genre: str | None
    quality: str | None
    file_id: str
    channel_message_id: int
    duration_sec: int
    views_count: int
    created_at: datetime
    content_type: str = "movie"
    series_name: str | None = None
    season: int | None = None
    episode: int | None = None
    channel_id: int = 0


@dataclass(slots=True)
class SeriesSummary:
    """Grouped series summary with total episodes and latest episode info."""

    series_name: str
    year: int | None
    genre: str | None
    episode_count: int
    latest_season: int
    latest_episode: int
    latest_at: datetime


@dataclass(slots=True)
class AffiliateProduct:
    """Affiliate product used for the verification gate and promo footer."""

    id: int
    affiliate_url: str
    product_name: str
    keywords: str
    is_active: bool
    clicks_count: int
    verified_count: int
    priority: int = 1
    platform: str = "shopee"


@dataclass(slots=True)
class MovieRequest:
    """User-submitted request for a missing movie."""

    id: int
    user_id: int
    query: str
    created_at: datetime


@dataclass(slots=True)
class BotStats:
    """Aggregated bot metrics for admin reporting."""

    total_movies: int
    total_users: int
    total_products: int
    total_unlocks: int
    total_referrals: int = 0
    pending_requests: int = 0


class Database(ABC):
    """Abstract async database interface for movie catalog and affiliate gate."""

    @abstractmethod
    async def init(self) -> None:
        """Initialize connection pool and create tables/indexes if missing."""

    @abstractmethod
    async def close(self) -> None:
        """Close database connections."""

    @abstractmethod
    async def upsert_user(self, user_id: int, username: str | None) -> None:
        """Insert or update a Telegram user record."""

    @abstractmethod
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
        """Insert or update a movie or series episode and return its ID."""

    @abstractmethod
    async def search_movies(
        self, query: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        """Search movies by title/genre/year and return (items, total_count)."""

    @abstractmethod
    async def list_recent_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        """Return newest indexed movies with pagination."""

    @abstractmethod
    async def list_popular_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        """Return most-viewed movies with pagination."""

    @abstractmethod
    async def search_by_genre(
        self, genre: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        """Return movies matching a genre with pagination."""

    @abstractmethod
    async def list_genres(self, limit: int = 20) -> list[str]:
        """Return distinct non-empty genre strings."""

    @abstractmethod
    async def get_movie(self, movie_id: int) -> Movie | None:
        """Fetch a single movie by ID."""

    @abstractmethod
    async def increment_movie_views(self, movie_id: int) -> None:
        """Increment the view counter for a movie."""

    @abstractmethod
    async def movie_exists_by_title(self, title: str) -> bool:
        """Return True if a movie with matching title is already indexed."""

    @abstractmethod
    async def list_standalone_movies(
        self, limit: int = 10, offset: int = 0
    ) -> tuple[list[Movie], int]:
        """Return standalone movies only (excluding series episodes)."""

    @abstractmethod
    async def list_series(
        self, genre_filter: str | None = None, limit: int = 10, offset: int = 0
    ) -> tuple[list[SeriesSummary], int]:
        """Return grouped series summaries with episode counts."""

    @abstractmethod
    async def list_series_episodes(self, series_name: str) -> list[Movie]:
        """Return all episodes of a given series sorted by season and episode number."""

    @abstractmethod
    async def episode_exists(self, series_name: str, season: int, episode: int) -> bool:
        """Return True if a specific series season+episode is already indexed."""

    @abstractmethod
    async def add_affiliate_product(
        self,
        affiliate_url: str,
        product_name: str,
        keywords: str = "",
        priority: int = 1,
        platform: str = "shopee",
    ) -> int:
        """Add a multi-platform affiliate product for gate rotation."""

    @abstractmethod
    async def list_affiliate_products(self, active_only: bool = True) -> list[AffiliateProduct]:
        """List configured affiliate products."""

    @abstractmethod
    async def delete_affiliate_product(self, product_id: int) -> bool:
        """Delete an affiliate product by ID."""

    @abstractmethod
    async def get_random_affiliate_product(self) -> AffiliateProduct | None:
        """Return a random active affiliate product."""

    @abstractmethod
    async def get_affiliate_product(self, product_id: int) -> AffiliateProduct | None:
        """Fetch a single affiliate product by ID."""

    @abstractmethod
    async def increment_product_click(self, product_id: int) -> None:
        """Track when a product gate is presented to a user."""

    @abstractmethod
    async def increment_product_verified(self, product_id: int) -> None:
        """Track when a user successfully verifies a product name."""

    @abstractmethod
    async def has_active_access(
        self, user_id: int, movie_id: int, unlock_mode: str
    ) -> bool:
        """Check whether the user currently has valid access for the movie."""

    @abstractmethod
    async def get_active_expiry(self, user_id: int) -> datetime | None:
        """Return the latest active access expiration timestamp for the user, if any."""

    @abstractmethod
    async def grant_access(
        self,
        user_id: int,
        movie_id: int,
        product_id: int,
        duration_hours: int,
    ) -> None:
        """Record an affiliate verification pass for the user."""

    @abstractmethod
    async def get_stats(self) -> BotStats:
        """Return overall bot statistics."""

    @abstractmethod
    async def record_referral(
        self, user_id: int, referrer_id: int, bonus_hours: int
    ) -> bool:
        """Link a new user to referrer_id (once) and extend referrer's active pass."""

    @abstractmethod
    async def get_referral_count(self, user_id: int) -> int:
        """Return total successful referrals made by user_id."""

    @abstractmethod
    async def add_movie_request(self, user_id: int, query: str) -> int:
        """Record a user request for a missing movie."""

    @abstractmethod
    async def list_movie_requests(self, limit: int = 20) -> list[MovieRequest]:
        """Return latest user movie requests."""

    @abstractmethod
    async def list_all_user_ids(self) -> list[int]:
        """Return all registered user IDs for admin broadcasts."""
