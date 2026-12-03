"""Fast content hashing and SQLite state/cache database."""

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB chunks for high throughput on SSD/HDD


def compute_file_hash(path: Path) -> str:
    """Compute SHA-256 content hash of a local file using large streaming chunks."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass
class SyncedRecord:
    content_hash: str
    last_name: str
    last_ext: str
    last_icloud_relpath: Optional[str]
    last_eagle_id: Optional[str]
    last_synced_at: float


class StateDB:
    """
    SQLite database storing:
    1. hash_cache: (side, key, size, mtime_ns) -> content_hash
       Avoids re-hashing unchanged files across syncs.
    2. synced_items: content_hash -> last known synced state on both sides
       Enables 3-way rename & deletion detection across infrequent syncs.
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS hash_cache (
                side TEXT NOT NULL,
                item_key TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (side, item_key)
            );

            CREATE TABLE IF NOT EXISTS synced_items (
                content_hash TEXT PRIMARY KEY,
                last_name TEXT NOT NULL,
                last_ext TEXT NOT NULL,
                last_icloud_relpath TEXT,
                last_eagle_id TEXT,
                last_synced_at REAL NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_cached_hash(self, side: str, item_key: str, size: int, mtime_ns: int) -> Optional[str]:
        row = self.conn.execute(
            """
            SELECT content_hash FROM hash_cache
            WHERE side = ? AND item_key = ? AND size = ? AND mtime_ns = ?
            """,
            (side, item_key, size, mtime_ns),
        ).fetchone()
        return row["content_hash"] if row else None

    def set_cached_hash(self, side: str, item_key: str, size: int, mtime_ns: int, content_hash: str) -> None:
        self.conn.execute(
            """
            INSERT INTO hash_cache (side, item_key, size, mtime_ns, content_hash, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(side, item_key) DO UPDATE SET
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                content_hash = excluded.content_hash,
                updated_at = excluded.updated_at
            """,
            (side, item_key, size, mtime_ns, content_hash, time.time()),
        )

    def load_synced_items(self) -> Dict[str, SyncedRecord]:
        rows = self.conn.execute("SELECT * FROM synced_items").fetchall()
        result: Dict[str, SyncedRecord] = {}
        for r in rows:
            result[r["content_hash"]] = SyncedRecord(
                content_hash=r["content_hash"],
                last_name=r["last_name"],
                last_ext=r["last_ext"],
                last_icloud_relpath=r["last_icloud_relpath"],
                last_eagle_id=r["last_eagle_id"],
                last_synced_at=r["last_synced_at"],
            )
        return result

    def upsert_synced_item(
        self,
        content_hash: str,
        last_name: str,
        last_ext: str,
        last_icloud_relpath: Optional[str],
        last_eagle_id: Optional[str],
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO synced_items (
                content_hash, last_name, last_ext,
                last_icloud_relpath, last_eagle_id, last_synced_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(content_hash) DO UPDATE SET
                last_name = excluded.last_name,
                last_ext = excluded.last_ext,
                last_icloud_relpath = excluded.last_icloud_relpath,
                last_eagle_id = excluded.last_eagle_id,
                last_synced_at = excluded.last_synced_at
            """,
            (content_hash, last_name, last_ext, last_icloud_relpath, last_eagle_id, time.time()),
        )

    def delete_synced_item(self, content_hash: str) -> None:
        self.conn.execute("DELETE FROM synced_items WHERE content_hash = ?", (content_hash,))

    def commit(self) -> None:
        self.conn.commit()
