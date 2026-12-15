"""Database factory and exports (single-node and multi-shard)."""

from pathlib import Path

from app.config import Settings
from app.db.base import AffiliateProduct, BotStats, Database, Movie, MovieRequest, SeriesSummary
from app.db.postgres import PostgresDatabase
from app.db.sharded import ShardedDatabase
from app.db.sqlite import SQLiteDatabase


def _build_single_db(url: str) -> Database:
    cleaned = url.strip()
    lower = cleaned.lower()
    if lower.startswith(("postgres://", "postgresql://")):
        return PostgresDatabase(cleaned)
    if lower.startswith("sqlite:///"):
        path = cleaned[len("sqlite:///") :]
    elif lower.startswith("sqlite://"):
        path = cleaned[len("sqlite://") :]
    else:
        path = cleaned
    if path and path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    return SQLiteDatabase(path or "movies.db")


def create_database(settings: Settings) -> Database:
    """Instantiate single or sharded database backend based on settings."""
    if settings.database_urls:
        shards = [_build_single_db(u) for u in settings.database_urls]
        if len(shards) == 1:
            return shards[0]
        return ShardedDatabase(shards)
    if settings.is_postgres:
        return PostgresDatabase(settings.database_url)
    Path(settings.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
    return SQLiteDatabase(settings.sqlite_path)


__all__ = [
    "AffiliateProduct",
    "BotStats",
    "Database",
    "Movie",
    "MovieRequest",
    "PostgresDatabase",
    "SQLiteDatabase",
    "SeriesSummary",
    "ShardedDatabase",
    "create_database",
]
