import asyncio
from pathlib import Path

import certifi
import psycopg
import structlog
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

log = structlog.get_logger()

# Any constant works; it just has to be the same for every instance running migrations.
_MIGRATION_LOCK_ID = 727_001

Conn = psycopg.AsyncConnection[DictRow]
Pool = AsyncConnectionPool[Conn]


def with_ca_bundle(url: str) -> str:
    """sslmode=verify-full needs a CA bundle; the bundled libpq can't always find the OS store, so use
    certifi's unless the URL names one."""
    params = conninfo_to_dict(url)
    if params.get("sslmode") in ("verify-ca", "verify-full") and not params.get("sslrootcert"):
        return make_conninfo(url, sslrootcert=certifi.where())
    return url


def create_pool(url: str, *, min_size: int = 1, max_size: int = 10) -> Pool:
    """Pool for app traffic. prepare_threshold=None keeps it safe behind Neon's transaction pooler."""
    return AsyncConnectionPool(
        with_ca_bundle(url),
        connection_class=Conn,
        min_size=min_size,
        max_size=max_size,
        open=False,
        kwargs={"row_factory": dict_row, "prepare_threshold": None, "autocommit": True},
        check=AsyncConnectionPool.check_connection,
    )


async def run_migrations(url: str, directory: Path) -> list[str]:
    """Applies unapplied .sql files in name order. Use a direct (non-pooled) connection."""
    applied_now: list[str] = []
    files = await asyncio.to_thread(
        lambda: [(f.name, f.read_text()) for f in sorted(directory.glob("*.sql"))]
    )
    async with await psycopg.AsyncConnection.connect(with_ca_bundle(url), autocommit=True) as conn:
        await conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK_ID,))
        try:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            cur = await conn.execute("SELECT name FROM schema_migrations")
            done = {row[0] for row in await cur.fetchall()}
            for name, sql in files:
                if name in done:
                    continue
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (name,))
                applied_now.append(name)
                log.info("migration applied", migration=name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK_ID,))
    return applied_now
