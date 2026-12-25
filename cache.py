"""Thread-safe SQLite cache for on-demand housing market lookups."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import config

logger = logging.getLogger(__name__)


class MarketCache:
    """Persistent TTL key-value cache backed by SQLite."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else config.CACHE_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path), timeout=15)

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    namespace TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    label TEXT,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (namespace, cache_key)
                )
                """
            )
            conn.commit()

    def get(
        self,
        namespace: str,
        cache_key: str,
        ttl_seconds: Optional[float] = None,
    ) -> Optional[Any]:
        """Return cached JSON value if present and not expired."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload, updated_at FROM cache_entries WHERE namespace = ? AND cache_key = ?",
                (namespace, cache_key),
            ).fetchone()

        if row is None:
            return None
        payload_text, updated_at = row
        if ttl_seconds is not None and (time.time() - float(updated_at)) > ttl_seconds:
            return None
        try:
            return json.loads(payload_text)
        except json.JSONDecodeError:
            logger.warning("Corrupted cache entry %s:%s; ignoring.", namespace, cache_key)
            return None

    def set(
        self,
        namespace: str,
        cache_key: str,
        payload: Any,
        *,
        label: str = "",
        updated_at: Optional[float] = None,
    ) -> None:
        """Upsert a JSON-serializable payload into SQLite."""
        ts = float(updated_at) if updated_at is not None else time.time()
        serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cache_entries (namespace, cache_key, label, payload, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(namespace, cache_key) DO UPDATE SET
                    label = excluded.label,
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (namespace, cache_key, label, serialized, ts),
            )
            conn.commit()

    def delete(self, namespace: str, cache_key: str) -> None:
        """Delete a cached entry if it exists."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM cache_entries WHERE namespace = ? AND cache_key = ?",
                (namespace, cache_key),
            )
            conn.commit()

    def list_recent(
        self,
        namespaces: Iterable[str] = ("county", "zip", "school_district"),
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Return recently cached regions ordered newest first."""
        ns_list = list(namespaces)
        if not ns_list:
            return []
        placeholders = ",".join("?" for _ in ns_list)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT namespace, cache_key, label, updated_at
                FROM cache_entries
                WHERE namespace IN ({placeholders})
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (*ns_list, limit),
            ).fetchall()

        return [
            {
                "kind": ns,
                "key": key,
                "label": label or key,
                "updated_at": updated_at,
            }
            for ns, key, label, updated_at in rows
        ]

    def seed_from_history_json(
        self,
        history_path: Optional[Path] = None,
    ) -> int:
        """Pre-populate cache from docs/data/history.json if entries are absent."""
        path = Path(history_path) if history_path is not None else config.HISTORY_JSON_PATH
        if not path.exists():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to seed cache from %s: %s", path, exc)
            return 0
        if not isinstance(data, dict):
            return 0

        seeded = 0
        m_rows = data.get("mortgage_history")
        if isinstance(m_rows, list) and m_rows:
            if self.get("fred", "MORTGAGE30US", config.CACHE_TTL_FRED_SECONDS) is None:
                self.set("fred", "MORTGAGE30US", m_rows, label="FRED MORTGAGE30US")
                seeded += 1

        region = str(data.get("region") or "").strip()
        h_rows = data.get("housing_history")
        if region and isinstance(h_rows, list) and h_rows:
            c_key = region.lower()
            if self.get("county", c_key, config.CACHE_TTL_REDFIN_SECONDS) is None:
                self.set("county", c_key, h_rows, label=region)
                seeded += 1

        zip_codes = data.get("zip_codes")
        if isinstance(zip_codes, dict):
            for zc, z_entry in zip_codes.items():
                if not isinstance(z_entry, dict):
                    continue
                z_rows = z_entry.get("housing_history")
                if not isinstance(z_rows, list) or not z_rows:
                    continue
                if self.get("zip", str(zc), config.CACHE_TTL_REDFIN_SECONDS) is None:
                    z_label = z_entry.get("name") or f"ZIP {zc}"
                    self.set("zip", str(zc), z_rows, label=z_label)
                    seeded += 1

        if seeded:
            logger.info("Seeded %d cache entries from %s", seeded, path)
        return seeded
