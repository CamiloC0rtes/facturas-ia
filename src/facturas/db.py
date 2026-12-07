"""PostgreSQL migrations. Run explicitly before enabling durable admission."""
from __future__ import annotations

import asyncio
import hashlib
import os
from importlib.resources import files


def connection_kwargs() -> dict:
    """Server-side safety limits for service pools (not for migrations).

    statement_timeout bounds any query, lock_timeout bounds waiting for row or
    advisory locks, idle_in_transaction_session_timeout kills a connection left
    inside a transaction (e.g. a stuck process). All in milliseconds.
    """
    values = {
        "statement_timeout": int(os.getenv("FACTURAS_DB_STATEMENT_TIMEOUT_MS", "15000")),
        "lock_timeout": int(os.getenv("FACTURAS_DB_LOCK_TIMEOUT_MS", "5000")),
        "idle_in_transaction_session_timeout":
            int(os.getenv("FACTURAS_DB_IDLE_TX_TIMEOUT_MS", "30000")),
    }
    if min(values.values()) < 1:
        raise ValueError("database timeouts must be positive")
    return {"options": " ".join(f"-c {k}={v}" for k, v in values.items())}


async def migrate(dsn: str) -> None:
    import psycopg

    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(734620031)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS facturas_schema_migrations (
                    version text PRIMARY KEY,
                    checksum text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            cur = await conn.execute("SELECT version, checksum FROM facturas_schema_migrations")
            applied = dict(await cur.fetchall())
            migrations = sorted(
                (p for p in files("facturas").joinpath("migrations").iterdir()
                 if p.name.endswith(".sql")), key=lambda p: p.name
            )
            if not migrations:
                raise RuntimeError("No migrations packaged")
            known = {p.name for p in migrations}
            if set(applied) - known:
                raise RuntimeError("Database contains unknown migrations")
            for migration in migrations:
                sql = migration.read_text(encoding="utf-8")
                checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
                if migration.name in applied:
                    if applied[migration.name] != checksum:
                        raise RuntimeError(f"Migration checksum mismatch: {migration.name}")
                    continue
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO facturas_schema_migrations(version, checksum) VALUES (%s, %s)",
                    (migration.name, checksum)
                )


if __name__ == "__main__":
    asyncio.run(migrate(os.environ["FACTURAS_DATABASE_URL"]))
