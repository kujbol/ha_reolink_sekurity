"""Local SQLite event index for Reolink HA Sekurity.

Stored inside Home Assistant's local .storage directory (never on the NAS),
so listing/filtering events is instantaneous (<5 ms) and survives manual NAS
retention cleanups.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .metadata import load_event_metadata, load_events_index
from .storage import get_camera_dir, get_event_dir

_LOGGER = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    camera TEXT NOT NULL,
    camera_entity TEXT,
    trigger_entity TEXT,
    event_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    snapshot TEXT,
    thumbnail TEXT,
    segment_count INTEGER DEFAULT 0,
    alarm_active INTEGER DEFAULT 0,
    pinned INTEGER DEFAULT 0,
    media_missing INTEGER DEFAULT 0,
    type_upgraded_at TEXT,
    lookback INTEGER DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_started_at
    ON events (started_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_camera_started
    ON events (camera, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_type_started
    ON events (event_type, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_pinned
    ON events (pinned, started_at DESC);
"""


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a SQLite Row into a plain dict with Python booleans."""
    d = dict(row)
    d["alarm_active"] = bool(d.get("alarm_active", 0))
    d["pinned"] = bool(d.get("pinned", 0))
    d["media_missing"] = bool(d.get("media_missing", 0))
    return d


class EventDatabase:
    """Thread-safe local SQLite index for security events."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.init_db()
        assert self._conn is not None
        return self._conn

    def init_db(self) -> None:
        """Create parent directories, open SQLite connection in WAL mode, and create tables."""
        with self._lock:
            if self._conn is not None:
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            self._conn = conn
            _LOGGER.debug("[SEKURITY] Initialized local SQLite event index at %s", self._db_path)

    def upsert_event(self, metadata: dict[str, Any]) -> None:
        """Insert or update an event row, preserving pinned and media_missing flags on conflict."""
        seg_count = metadata.get("segment_count")
        if seg_count is None:
            seg_count = len(metadata.get("segments") or [])

        params = (
            metadata["event_id"],
            metadata["camera"],
            metadata.get("camera_entity"),
            metadata.get("trigger_entity"),
            metadata.get("event_type", "motion"),
            metadata["started_at"],
            metadata.get("ended_at"),
            metadata.get("status", "in_progress"),
            metadata.get("snapshot"),
            metadata.get("thumbnail"),
            int(seg_count),
            1 if metadata.get("alarm_active") else 0,
            1 if metadata.get("pinned") else 0,
            1 if metadata.get("media_missing") else 0,
            metadata.get("type_upgraded_at"),
            int(metadata.get("lookback") or 0),
            metadata.get("error"),
        )

        sql = """
        INSERT INTO events (
            event_id, camera, camera_entity, trigger_entity, event_type,
            started_at, ended_at, status, snapshot, thumbnail,
            segment_count, alarm_active, pinned, media_missing,
            type_upgraded_at, lookback, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_id) DO UPDATE SET
            camera = excluded.camera,
            camera_entity = COALESCE(excluded.camera_entity, events.camera_entity),
            trigger_entity = COALESCE(excluded.trigger_entity, events.trigger_entity),
            event_type = excluded.event_type,
            started_at = excluded.started_at,
            ended_at = excluded.ended_at,
            status = excluded.status,
            snapshot = COALESCE(excluded.snapshot, events.snapshot),
            thumbnail = COALESCE(excluded.thumbnail, events.thumbnail),
            segment_count = excluded.segment_count,
            alarm_active = excluded.alarm_active,
            type_upgraded_at = COALESCE(excluded.type_upgraded_at, events.type_upgraded_at),
            lookback = excluded.lookback,
            error = excluded.error
        """
        with self._lock:
            conn = self._get_conn()
            conn.execute(sql, params)
            conn.commit()

    def get_events(
        self,
        camera: str | None = None,
        event_types: list[str] | None = None,
        exclude_types: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        pinned_only: bool = False,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Query events with filters and pagination; returns (rows, total_count)."""
        clauses: list[str] = []
        args: list[Any] = []

        if camera and camera != "all":
            clauses.append("camera = ?")
            args.append(camera)

        if pinned_only:
            clauses.append("pinned = 1")

        if event_types:
            placeholders = ",".join("?" for _ in event_types)
            clauses.append(f"event_type IN ({placeholders})")
            args.extend(event_types)

        if exclude_types:
            placeholders = ",".join("?" for _ in exclude_types)
            clauses.append(f"event_type NOT IN ({placeholders})")
            args.extend(exclude_types)

        if date_from:
            # Compare against ISO-8601 prefix/timestamp
            clauses.append("started_at >= ?")
            args.append(date_from)

        if date_to:
            # Include the entire end day when YYYY-MM-DD is provided
            bound = f"{date_to}T23:59:59.999999+99:99" if len(date_to) == 10 else date_to
            clauses.append("started_at <= ?")
            args.append(bound)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock:
            conn = self._get_conn()
            count_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM events {where_sql}", args
            ).fetchone()
            total = int(count_row["cnt"]) if count_row else 0

            rows = conn.execute(
                f"SELECT * FROM events {where_sql} ORDER BY started_at DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()

        return [_row_to_dict(r) for r in rows], total

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        """Fetch a single event row by event_id."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT * FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def get_last_event_for_camera(self, camera: str) -> dict[str, Any] | None:
        """Return the most recent event for a camera."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT * FROM events WHERE camera = ? ORDER BY started_at DESC LIMIT 1",
                (camera,),
            ).fetchone()
        return _row_to_dict(row) if row else None

    def get_total_count(self) -> int:
        """Return total number of indexed events."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()
        return int(row["cnt"]) if row else 0

    def set_pinned(self, event_id: str, pinned: bool) -> bool:
        """Set or clear pinned flag for an event. Returns True if row existed."""
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                "UPDATE events SET pinned = ? WHERE event_id = ?",
                (1 if pinned else 0, event_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def mark_media_missing(self, event_id: str, missing: bool = True) -> None:
        """Mark whether the event's NAS media directory is missing."""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "UPDATE events SET media_missing = ? WHERE event_id = ?",
                (1 if missing else 0, event_id),
            )
            conn.commit()

    def get_oldest_unpinned_events(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return oldest completed/errored unpinned events still on NAS."""
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT event_id, camera, started_at FROM events
                WHERE pinned = 0 AND media_missing = 0 AND status != 'in_progress'
                ORDER BY started_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_event(self, event_id: str) -> bool:
        """Delete an event from the SQLite index. Returns True if a row was removed."""
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                "DELETE FROM events WHERE event_id = ?", (event_id,)
            )
            conn.commit()
            return cur.rowcount > 0

    def get_meta(self, key: str) -> str | None:
        """Read a metadata value from the local meta table."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        """Persist a metadata key/value pair in the local meta table."""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            conn.commit()

    def has_pending_migrations(self, camera_names: list[str]) -> bool:
        """Return True if any configured camera has not yet completed NAS migration."""
        if not camera_names:
            return False
        with self._lock:
            for camera_name in camera_names:
                if self.get_meta(f"migrated:{camera_name}") != "1":
                    return True
        return False

    def migrate_from_nas_indexes(
        self, media_path: str, camera_names: list[str], force: bool = False
    ) -> int:
        """Import existing events from NAS events.json and unindexed metadata.json folders.

        Pass 1 imports <camera>/events.json (fast, 1 read per camera) and uses a single
        os.scandir(camera_dir) to determine media_missing in O(1) without per-event stat().
        Pass 2 only reads metadata.json for directories not already in events.json/SQLite.
        """
        imported = 0
        sql = """
        INSERT OR IGNORE INTO events (
            event_id, camera, camera_entity, trigger_entity, event_type,
            started_at, ended_at, status, snapshot, thumbnail,
            segment_count, alarm_active, media_missing,
            type_upgraded_at, lookback, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        def _insert_rows(conn: sqlite3.Connection, camera_name: str, rows: list[dict[str, Any]], existing_dirs: set[str]) -> int:
            added = 0
            for ev in rows:
                eid = ev["event_id"]
                media_missing = 0 if eid in existing_dirs else 1
                seg_count = ev.get("segment_count")
                if seg_count is None:
                    seg_count = len(ev.get("segments") or [])
                cur = conn.execute(
                    sql,
                    (
                        eid,
                        ev.get("camera", camera_name),
                        ev.get("camera_entity"),
                        ev.get("trigger_entity"),
                        ev.get("event_type", "motion"),
                        ev.get("started_at", ""),
                        ev.get("ended_at"),
                        ev.get("status", "complete"),
                        ev.get("snapshot"),
                        ev.get("thumbnail"),
                        int(seg_count),
                        1 if ev.get("alarm_active") else 0,
                        media_missing,
                        ev.get("type_upgraded_at"),
                        int(ev.get("lookback") or 0),
                        ev.get("error"),
                    ),
                )
                if cur.rowcount > 0:
                    added += 1
            return added

        for camera_name in camera_names:
            meta_key = f"migrated:{camera_name}"
            if not force and self.get_meta(meta_key) == "1":
                continue

            camera_dir = get_camera_dir(media_path, camera_name)
            if not camera_dir.exists() or not camera_dir.is_dir():
                _LOGGER.debug(
                    "[SEKURITY] Camera dir %s unavailable — deferring migration for %s",
                    camera_dir,
                    camera_name,
                )
                continue

            t0 = time.monotonic()
            cam_imported = 0

            # Single scandir pass to collect all event folders on NAS
            existing_dirs: set[str] = set()
            try:
                with os.scandir(camera_dir) as it:
                    for entry in it:
                        if entry.is_dir():
                            existing_dirs.add(entry.name)
            except OSError as exc:
                _LOGGER.warning(
                    "[SEKURITY] Error scanning camera dir %s during migration: %s",
                    camera_dir,
                    exc,
                )
                continue

            with self._lock:
                conn = self._get_conn()
                already_in_db = {
                    str(r["event_id"])
                    for r in conn.execute(
                        "SELECT event_id FROM events WHERE camera = ?", (camera_name,)
                    ).fetchall()
                }

            # Pass 1 (fast): load events.json (1 file per camera) and commit immediately
            indexed_rows: list[dict[str, Any]] = []
            indexed_ids: set[str] = set()
            try:
                entries = load_events_index(media_path, camera_name)
                if isinstance(entries, list):
                    for ev in entries:
                        if isinstance(ev, dict) and ev.get("event_id"):
                            eid = ev["event_id"]
                            indexed_ids.add(eid)
                            if eid not in already_in_db:
                                indexed_rows.append(ev)
            except Exception as exc:
                _LOGGER.warning(
                    "[SEKURITY] Error reading events.json during migration for %s: %s",
                    camera_name,
                    exc,
                )

            if indexed_rows:
                with self._lock:
                    conn = self._get_conn()
                    cam_imported += _insert_rows(conn, camera_name, indexed_rows, existing_dirs)
                    conn.commit()

            # Pass 2 (unindexed folders only): read metadata.json only for folders not yet seen
            seen_ids = already_in_db | indexed_ids
            unindexed_dirs = sorted(existing_dirs - seen_ids)
            unindexed_rows: list[dict[str, Any]] = []
            for dir_name in unindexed_dirs:
                try:
                    meta = load_event_metadata(media_path, camera_name, dir_name)
                except Exception as exc:
                    _LOGGER.debug(
                        "[SEKURITY] Skipping corrupt metadata in %s/%s: %s",
                        camera_name,
                        dir_name,
                        exc,
                    )
                    continue
                if isinstance(meta, dict) and meta.get("event_id"):
                    unindexed_rows.append(meta)

            with self._lock:
                conn = self._get_conn()
                if unindexed_rows:
                    cam_imported += _insert_rows(conn, camera_name, unindexed_rows, existing_dirs)
                self.set_meta(meta_key, "1")
                conn.commit()

            imported += cam_imported
            _LOGGER.warning(
                "[SEKURITY] Migrated camera %s: %d events (%.1fs)",
                camera_name,
                cam_imported,
                time.monotonic() - t0,
            )

        return imported

    def close(self) -> None:
        """Close the SQLite connection."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
