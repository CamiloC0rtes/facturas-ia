"""PostgreSQL migrations. Run explicitly before enabling durable admission."""
from __future__ import annotations

import asyncio
import hashlib
import os
from importlib.resources import files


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
