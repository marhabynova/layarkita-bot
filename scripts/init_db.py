"""Initialize and verify the configured database (SQLite or Neon PostgreSQL)."""

import asyncio

from app.config import get_settings
from app.db import create_database


async def main() -> None:
    settings = get_settings()
    db = create_database(settings)
    await db.init()
    try:
        stats = await db.get_stats()
        if hasattr(db, "shards"):
            backend = f"Sharded ({len(db.shards)} DB shards)"
        elif settings.is_postgres:
            backend = "PostgreSQL"
        else:
            backend = f"SQLite ({settings.sqlite_path})"
        print(f"Database initialized [{backend}]")
        print(
            f"Movies: {stats.total_movies} | Users: {stats.total_users} | "
            f"Products: {stats.total_products} | Unlocks: {stats.total_unlocks}"
        )
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
