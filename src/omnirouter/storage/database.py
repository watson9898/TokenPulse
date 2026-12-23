from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite


class Database:
    """Gerenciador async SQLite WAL com pool de conexoes persistentes (read/write) e migracao idempotente."""

    def __init__(self, db_path: Path, persistent: bool | None = None):
        self.db_path = db_path
        self._persistent = (
            (not bool(os.environ.get("PYTEST_CURRENT_TEST")))
            if persistent is None
            else persistent
        )
        self._write_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._write_conn: aiosqlite.Connection | None = None
        self._read_conn: aiosqlite.Connection | None = None
        self._conn_loop: asyncio.AbstractEventLoop | None = None

    async def _open_write(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(
            str(self.db_path), timeout=10.0, isolation_level=None
        )
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    async def _open_read(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    async def _ensure_write_conn(self) -> aiosqlite.Connection:
        loop = asyncio.get_running_loop()
        if self._write_conn is not None and self._conn_loop is not loop:
            try:
                await self._write_conn.close()
            except Exception:
                pass
            self._write_conn = None
        if self._write_conn is None:
            self._write_conn = await self._open_write()
            self._conn_loop = loop
        return self._write_conn

    async def _ensure_read_conn(self) -> aiosqlite.Connection:
        loop = asyncio.get_running_loop()
        if self._read_conn is not None and self._conn_loop is not loop:
            try:
                await self._read_conn.close()
            except Exception:
                pass
            self._read_conn = None
        if self._read_conn is None:
            self._read_conn = await self._open_read()
            self._conn_loop = loop
        return self._read_conn

    async def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        schema_path = Path(__file__).parent / "schema.sql"
        schema_sql = schema_path.read_text(encoding="utf-8")
        async with self.write_connection() as conn:
            await conn.executescript(schema_sql)

            # Migracoes idempotentes em usage_ledger
            cur = await conn.execute("PRAGMA table_info(usage_ledger);")
            ledger_cols = {row["name"] for row in await cur.fetchall()}
            migrations_ledger = [
                ("cost_usd", "ALTER TABLE usage_ledger ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0.0;"),
                ("diet_tokens_saved", "ALTER TABLE usage_ledger ADD COLUMN diet_tokens_saved INTEGER NOT NULL DEFAULT 0;"),
                ("verifier_passed", "ALTER TABLE usage_ledger ADD COLUMN verifier_passed INTEGER;"),
                ("error_code", "ALTER TABLE usage_ledger ADD COLUMN error_code TEXT;"),
                ("error_message", "ALTER TABLE usage_ledger ADD COLUMN error_message TEXT;"),
            ]
            for col_name, ddl in migrations_ledger:
                if col_name not in ledger_cols:
                    await conn.execute(ddl)

            # Migracoes idempotentes em accounts
            cur_acc = await conn.execute("PRAGMA table_info(accounts);")
            acc_cols = {row["name"] for row in await cur_acc.fetchall()}
            if "consecutive_failures" not in acc_cols:
                await conn.execute(
                    "ALTER TABLE accounts ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;"
                )

            await conn.commit()

    async def close(self) -> None:
        async with self._write_lock:
            if self._write_conn is not None:
                try:
                    await self._write_conn.close()
                except Exception:
                    pass
                self._write_conn = None
        async with self._read_lock:
            if self._read_conn is not None:
                try:
                    await self._read_conn.close()
                except Exception:
                    pass
                self._read_conn = None

    @asynccontextmanager
    async def read_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        if not self._persistent:
            conn = await self._open_read()
            try:
                yield conn
            finally:
                await conn.close()
            return
        async with self._read_lock:
            conn = await self._ensure_read_conn()
            try:
                yield conn
            except Exception:
                try:
                    await conn.close()
                except Exception:
                    pass
                self._read_conn = None
                raise

    @asynccontextmanager
    async def write_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._write_lock:
            if not self._persistent:
                conn = await self._open_write()
                try:
                    yield conn
                finally:
                    await conn.close()
                return
            conn = await self._ensure_write_conn()
            try:
                yield conn
            except Exception:
                try:
                    await conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
