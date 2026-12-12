from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite


class Database:
    """Gerenciador async SQLite em modo WAL com lock de escrita para seguranca de concorrencia."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        schema_path = Path(__file__).parent / "schema.sql"
        schema_sql = schema_path.read_text(encoding="utf-8")
        async with self.write_connection() as conn:
            await conn.executescript(schema_sql)
            # Migracao idempotente v2.0 -> v2.1 para coluna cost_usd
            cur = await conn.execute("PRAGMA table_info(usage_ledger);")
            cols = {row["name"] for row in await cur.fetchall()}
            if "cost_usd" not in cols:
                await conn.execute(
                    "ALTER TABLE usage_ledger ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0.0;"
                )
            await conn.commit()

    @asynccontextmanager
    async def read_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = await aiosqlite.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
        finally:
            await conn.close()

    @asynccontextmanager
    async def write_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._write_lock:
            conn = await aiosqlite.connect(
                str(self.db_path), timeout=10.0, isolation_level=None
            )
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode = WAL;")
            await conn.execute("PRAGMA foreign_keys = ON;")
            await conn.execute("PRAGMA busy_timeout = 5000;")
            try:
                yield conn
            finally:
                await conn.close()
