"""
osprey.store — SQLite persistence for watches, sweeps, and the price ledger.
===========================================================================

Purpose
-------
The only module permitted to speak SQL.  Translates between the frozen
dataclasses of models.py and the STRICT schema in schema.sql, and owns the
lifecycle of a sweep (open -> record observations -> close).

Design
------
* One connection per Store instance; SQLite handles concurrent readers under
  WAL, and Osprey's write path is a single sequential sweep, so no pooling is
  warranted.
* JSON-encoded columns (query_terms, constraints, specs, sources) are decoded at
  the boundary so that no caller ever handles a raw JSON string.  The encoding
  is an implementation detail of storage, not of the domain.
* No UPDATE or DELETE against `observation` is offered, because the schema's
  triggers would abort it anyway.  Corrections are new rows.
* Timestamps are produced here, not by the caller, so that every row in a sweep
  shares one instant and sweeps are totally ordered.

Sources
-------
sqlite3 module, isolation and transaction semantics:
    https://docs.python.org/3/library/sqlite3.html
SQLite STRICT tables: https://www.sqlite.org/stricttables.html
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from .models import Availability, Candidate, Condition, Watch, WatchKind

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def utcnow() -> str:
    """
    Return the current instant as an ISO 8601 UTC string with a 'Z' suffix.

    Returns
    -------
    str
        e.g. "2026-08-06T14:32:07Z".  Second resolution is ample: sweeps are
        minutes apart, and sub-second precision would only invite the illusion
        that these readings are simultaneous.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """
    Owns the SQLite database and all statements issued against it.

    Usable as a context manager, which commits on clean exit and rolls back on
    exception — a sweep that dies halfway should not leave a half-written
    observation set that the percentile engine will later treat as fact.
    """

    def __init__(self, path: str | Path) -> None:
        """
        Open (creating if absent) the database at `path` and apply the schema.

        Parameters
        ----------
        path:
            Filesystem path, or ":memory:" for tests.

        Notes
        -----
        The schema is applied unconditionally on every open.  Every DDL
        statement in schema.sql is IF NOT EXISTS, so this is idempotent and
        removes any need for a migration ceremony at this size.
        """
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.conn.commit()

    # -- context manager ---------------------------------------------------- #

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        self.conn.close()

    def close(self) -> None:
        """Commit and close.  Safe to call twice."""
        try:
            self.conn.commit()
            self.conn.close()
        except sqlite3.ProgrammingError:
            pass  # already closed

    # -- watches ------------------------------------------------------------ #

    def add_watch(self, watch: Watch) -> int:
        """
        Persist a new watch and return its assigned id.

        Parameters
        ----------
        watch:
            A Watch with watch_id None.  Its `name` must be unique; the schema
            enforces this, and a duplicate raises sqlite3.IntegrityError rather
            than silently creating a second ledger for the same item.

        Returns
        -------
        int
            The new watch_id.
        """
        cur = self.conn.execute(
            """
            INSERT INTO watch (name, kind, query_terms, exclude_terms,
                               constraints, sources, category, unit_basis,
                               target_minor, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                watch.name,
                str(watch.kind),
                json.dumps(list(watch.query_terms)),
                json.dumps(list(watch.exclude_terms)),
                json.dumps(watch.constraints),
                json.dumps(list(watch.sources)),
                watch.category,
                watch.unit_basis,
                watch.target_minor,
                1 if watch.active else 0,
                utcnow(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def _row_to_watch(self, row: sqlite3.Row) -> Watch:
        """Rehydrate a Watch from a database row, decoding the JSON columns."""
        return Watch(
            watch_id=row["watch_id"],
            name=row["name"],
            kind=WatchKind(row["kind"]),
            query_terms=tuple(json.loads(row["query_terms"])),
            exclude_terms=tuple(json.loads(row["exclude_terms"])),
            constraints=json.loads(row["constraints"]),
            sources=tuple(json.loads(row["sources"])),
            category=row["category"],
            unit_basis=row["unit_basis"],
            target_minor=row["target_minor"],
            active=bool(row["active"]),
        )

    def get_watch(self, watch_id: int) -> Watch | None:
        """Return the watch with this id, or None if no such row exists."""
        row = self.conn.execute(
            "SELECT * FROM watch WHERE watch_id = ?", (watch_id,)
        ).fetchone()
        return self._row_to_watch(row) if row else None

    def find_watch(self, name: str) -> Watch | None:
        """Return the watch with this exact name, or None."""
        row = self.conn.execute(
            "SELECT * FROM watch WHERE name = ?", (name,)
        ).fetchone()
        return self._row_to_watch(row) if row else None

    def list_watches(self, include_inactive: bool = False) -> list[Watch]:
        """
        Return all watches, newest first.

        Parameters
        ----------
        include_inactive:
            When False (default) retired watches are omitted.  They are never
            deleted, so that the observations referencing them remain valid.
        """
        sql = "SELECT * FROM watch"
        if not include_inactive:
            sql += " WHERE active = 1"
        sql += " ORDER BY watch_id DESC"
        return [self._row_to_watch(r) for r in self.conn.execute(sql)]

    def retire_watch(self, watch_id: int) -> None:
        """Soft-delete: clear the active flag, preserving the ledger."""
        self.conn.execute(
            "UPDATE watch SET active = 0 WHERE watch_id = ?", (watch_id,)
        )
        self.conn.commit()

    # -- sweeps ------------------------------------------------------------- #

    def open_sweep(self, watch_id: int) -> int:
        """
        Record the start of a sweep and return its id.

        Opening before any network work means that a sweep which crashes
        outright still leaves a row with finished_at NULL — visible evidence of
        a failure, rather than a silent gap in the ledger.
        """
        cur = self.conn.execute(
            "INSERT INTO sweep (watch_id, started_at) VALUES (?, ?)",
            (watch_id, utcnow()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def close_sweep(
        self,
        sweep_id: int,
        *,
        sources_tried: int = 0,
        sources_failed: int = 0,
        offers_seen: int = 0,
        offers_matched: int = 0,
        error: str | None = None,
    ) -> None:
        """
        Stamp a sweep complete and record its yield counters.

        Parameters
        ----------
        sources_tried, sources_failed:
            Adapter counts.  A rising failure ratio is the earliest warning that
            a dealer has changed platforms or begun refusing the client.
        offers_seen, offers_matched:
            Funnel width before and after title/spec matching.  `seen` high with
            `matched` zero means the matcher is misconfigured, not that the
            market is empty — a distinction invisible from the report alone.
        """
        self.conn.execute(
            """
            UPDATE sweep
               SET finished_at = ?, sources_tried = ?, sources_failed = ?,
                   offers_seen = ?, offers_matched = ?, error = ?
             WHERE sweep_id = ?
            """,
            (
                utcnow(),
                sources_tried,
                sources_failed,
                offers_seen,
                offers_matched,
                error,
                sweep_id,
            ),
        )
        self.conn.commit()

    def last_sweep(self, watch_id: int) -> sqlite3.Row | None:
        """Return the most recently started sweep row for a watch, or None."""
        return self.conn.execute(
            "SELECT * FROM sweep WHERE watch_id = ? ORDER BY started_at DESC LIMIT 1",
            (watch_id,),
        ).fetchone()

    # -- observations ------------------------------------------------------- #

    def record(self, sweep_id: int, watch_id: int, candidates: list[Candidate]) -> int:
        """
        Append evaluated candidates to the ledger.

        Parameters
        ----------
        sweep_id, watch_id:
            Provenance keys.
        candidates:
            Ranked or unranked Candidates; ordering is irrelevant to storage.

        Returns
        -------
        int
            Number of rows written.

        Notes
        -----
        All rows in one call share a single timestamp.  Sweeps take minutes;
        stamping each row at its own extraction instant would imply a temporal
        resolution the data does not possess and would scatter one logical
        reading across several minutes of the ledger.
        """
        stamp = utcnow()
        rows = [
            (
                sweep_id,
                watch_id,
                stamp,
                c.offer.source_id,
                c.offer.url,
                c.offer.title,
                c.offer.price_minor,
                c.offer.shipping_minor,
                c.landed_minor,
                c.offer.currency,
                str(c.offer.availability),
                str(c.offer.condition),
                c.offer.seller,
                c.offer.sku,
                c.offer.mpn,
                json.dumps(c.specs),
                c.unit_minor,
                1 if c.shipping_estimated else 0,
            )
            for c in candidates
        ]
        self.conn.executemany(
            """
            INSERT INTO observation (
                sweep_id, watch_id, observed_at, source_id, url, title,
                price_minor, shipping_minor, landed_minor, currency,
                availability, condition, seller, sku, mpn,
                specs, unit_minor, shipping_est
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
        self.conn.commit()
        return len(rows)

    def history(
        self, watch_id: int, *, window_days: int = 365, in_stock_only: bool = True
    ) -> list[tuple[str, int]]:
        """
        Return priced observations for a watch within a trailing window.

        Parameters
        ----------
        watch_id:
            Which watch's ledger to read.
        window_days:
            Width of the trailing window, counted back from now.
        in_stock_only:
            When True (default) only in-stock rows are returned.  This matters
            more than it appears: out-of-stock pages routinely retain a stale
            or aspirational price, and admitting them inflates the distribution
            with numbers at which nothing was ever actually purchasable.

        Returns
        -------
        list[tuple[str, int]]
            (observed_at, landed_minor) pairs, oldest first.
        """
        sql = [
            "SELECT observed_at, landed_minor FROM observation",
            "WHERE watch_id = ? AND landed_minor IS NOT NULL",
            "AND observed_at >= datetime('now', ?)",
        ]
        params: list[Any] = [watch_id, f"-{int(window_days)} days"]
        if in_stock_only:
            sql.append("AND availability = ?")
            params.append(str(Availability.IN_STOCK))
        sql.append("ORDER BY observed_at ASC")
        return [
            (r["observed_at"], r["landed_minor"])
            for r in self.conn.execute(" ".join(sql), params)
        ]

    def latest_observations(self, watch_id: int) -> list[sqlite3.Row]:
        """
        Return every observation from the watch's most recent completed sweep.

        Used by `osprey report` to render current standings without re-fetching.
        """
        row = self.conn.execute(
            """
            SELECT sweep_id FROM sweep
             WHERE watch_id = ? AND finished_at IS NOT NULL
             ORDER BY started_at DESC LIMIT 1
            """,
            (watch_id,),
        ).fetchone()
        if row is None:
            return []
        return list(
            self.conn.execute(
                "SELECT * FROM observation WHERE sweep_id = ? ORDER BY landed_minor ASC",
                (row["sweep_id"],),
            )
        )

    # -- http cache --------------------------------------------------------- #

    def get_validators(self, url: str) -> tuple[str | None, str | None]:
        """
        Return (etag, last_modified) previously seen for a URL, or (None, None).

        Feeds conditional GET so that unchanged pages cost a 304 and no body.
        """
        row = self.conn.execute(
            "SELECT etag, last_modified FROM http_cache WHERE url = ?", (url,)
        ).fetchone()
        return (row["etag"], row["last_modified"]) if row else (None, None)

    def get_body(self, url: str) -> str | None:
        """Return the page text kept from the last full fetch, or None."""
        row = self.conn.execute(
            "SELECT body FROM http_body WHERE url = ?", (url,)
        ).fetchone()
        return row["body"] if row else None

    def put_page(
        self,
        url: str,
        etag: str | None,
        last_modified: str | None,
        status: int,
        body: str | None,
    ) -> None:
        """
        Upsert the validators from a full fetch, with the page they describe.

        Both are written in one transaction.  A None body removes any older
        copy, which the new validators would no longer describe.
        """
        self.conn.execute(
            """
            INSERT INTO http_cache (url, etag, last_modified, fetched_at, status)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                etag          = excluded.etag,
                last_modified = excluded.last_modified,
                fetched_at    = excluded.fetched_at,
                status        = excluded.status
            """,
            (url, etag, last_modified, utcnow(), status),
        )
        if body is None:
            self.conn.execute("DELETE FROM http_body WHERE url = ?", (url,))
        else:
            self.conn.execute(
                "INSERT INTO http_body (url, body) VALUES (?, ?) "
                "ON CONFLICT(url) DO UPDATE SET body = excluded.body",
                (url, body),
            )
        self.conn.commit()

    # -- misc --------------------------------------------------------------- #

    def counts(self) -> dict[str, int]:
        """Return row counts per table; used by `osprey status` and by tests."""
        out: dict[str, int] = {}
        for table in ("watch", "sweep", "observation", "http_cache"):
            out[table] = self.conn.execute(
                f"SELECT COUNT(*) AS n FROM {table}"  # noqa: S608 - fixed literals
            ).fetchone()["n"]
        return out
