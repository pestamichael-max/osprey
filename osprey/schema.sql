-- ===========================================================================
-- osprey/schema.sql — Persistence schema for the acquisition-watch engine.
--
-- Purpose
--   Holds standing watches, a provenance record of every network sweep, and an
--   append-only ledger of price observations.  The ledger is the entire reason
--   the package exists: an EXACT watch cannot answer "is $130 a good price?"
--   until it owns a distribution to compare against, and no third party will
--   hand that distribution over.
--
-- Design
--   * STRICT tables throughout.  SQLite's default type affinity will happily
--     store the string 'oops' in an INTEGER column; STRICT refuses, which is
--     the correct behaviour for a ledger whose arithmetic must be trustworthy.
--   * Money is INTEGER minor units (cents).  No REAL columns anywhere near a
--     price.
--   * observation is append-only by convention and by trigger.  Prices are
--     historical facts; a corrected reading is a new row, never an UPDATE.
--   * Timestamps are TEXT in ISO 8601 UTC with a 'Z' suffix, which sorts
--     lexicographically in the same order it sorts chronologically.
--
-- Sources
--   SQLite STRICT tables:      https://www.sqlite.org/stricttables.html
--   HTTP conditional requests: RFC 9110 §13 (If-None-Match, If-Modified-Since)
-- ===========================================================================

PRAGMA journal_mode = WAL;      -- readers do not block the sweep writer
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

-- --------------------------------------------------------------------------
-- watch — standing instructions.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS watch (
    watch_id       INTEGER PRIMARY KEY,
    name           TEXT    NOT NULL UNIQUE,
    kind           TEXT    NOT NULL CHECK (kind IN ('exact', 'spec')),

    -- JSON-encoded tuples/objects.  SQLite has no array type and introducing a
    -- child table for four string tokens would be ceremony without benefit;
    -- these fields are never joined or filtered on in SQL.
    query_terms    TEXT    NOT NULL DEFAULT '[]',
    exclude_terms  TEXT    NOT NULL DEFAULT '[]',
    constraints    TEXT    NOT NULL DEFAULT '{}',
    sources        TEXT    NOT NULL DEFAULT '[]',

    category       TEXT,
    unit_basis     TEXT,
    target_minor   INTEGER CHECK (target_minor IS NULL OR target_minor > 0),
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at     TEXT    NOT NULL,

    -- A spec watch without a category cannot extract attributes, so its
    -- constraints could never be evaluated.  Refuse the incoherent state at
    -- the storage layer rather than discovering it at rank time.
    CHECK (kind <> 'spec' OR category IS NOT NULL)
) STRICT;

-- --------------------------------------------------------------------------
-- sweep — one execution of `osprey refresh` against one watch.
--
-- Retained even when it yields nothing.  A watch that has returned zero
-- candidates for three weeks is usually a broken selector or a dead dealer
-- URL, and that failure is only visible if the empty sweeps were recorded.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sweep (
    sweep_id       INTEGER PRIMARY KEY,
    watch_id       INTEGER NOT NULL REFERENCES watch(watch_id),
    started_at     TEXT    NOT NULL,
    finished_at    TEXT,
    sources_tried  INTEGER NOT NULL DEFAULT 0,
    sources_failed INTEGER NOT NULL DEFAULT 0,
    offers_seen    INTEGER NOT NULL DEFAULT 0,
    offers_matched INTEGER NOT NULL DEFAULT 0,
    error          TEXT
) STRICT;

CREATE INDEX IF NOT EXISTS idx_sweep_watch ON sweep(watch_id, started_at DESC);

-- --------------------------------------------------------------------------
-- observation — the append-only price ledger.
--
-- One row per (sweep, offer).  Deliberately denormalised: vendor title and URL
-- are copied in rather than referenced, because the point of an audit ledger is
-- that a row from eighteen months ago still means what it meant then, even if
-- the product page has since been rewritten or deleted.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS observation (
    observation_id   INTEGER PRIMARY KEY,
    sweep_id         INTEGER NOT NULL REFERENCES sweep(sweep_id),
    watch_id         INTEGER NOT NULL REFERENCES watch(watch_id),
    observed_at      TEXT    NOT NULL,

    source_id        TEXT    NOT NULL,
    url              TEXT    NOT NULL,
    title            TEXT    NOT NULL,

    price_minor      INTEGER CHECK (price_minor IS NULL OR price_minor >= 0),
    shipping_minor   INTEGER CHECK (shipping_minor IS NULL OR shipping_minor >= 0),
    landed_minor     INTEGER CHECK (landed_minor IS NULL OR landed_minor >= 0),
    currency         TEXT    NOT NULL DEFAULT 'USD',

    availability     TEXT    NOT NULL DEFAULT 'unknown',
    condition        TEXT    NOT NULL DEFAULT 'unknown',
    seller           TEXT,
    sku              TEXT,
    mpn              TEXT,

    specs            TEXT    NOT NULL DEFAULT '{}',   -- JSON, extracted attrs
    unit_minor       REAL,                            -- cost per unit_basis
    shipping_est     INTEGER NOT NULL DEFAULT 0 CHECK (shipping_est IN (0, 1))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_obs_watch_time
    ON observation(watch_id, observed_at DESC);

-- Percentile queries filter to priced, in-stock rows over a trailing window;
-- this partial index keeps that path off a full table scan as the ledger grows.
CREATE INDEX IF NOT EXISTS idx_obs_priced
    ON observation(watch_id, observed_at DESC, landed_minor)
    WHERE landed_minor IS NOT NULL AND availability = 'in_stock';

-- Enforce the append-only discipline at the engine rather than trusting every
-- future caller to remember it.
CREATE TRIGGER IF NOT EXISTS observation_is_immutable
BEFORE UPDATE ON observation
BEGIN
    SELECT RAISE(ABORT, 'observation ledger is append-only');
END;

CREATE TRIGGER IF NOT EXISTS observation_is_indelible
BEFORE DELETE ON observation
BEGIN
    SELECT RAISE(ABORT, 'observation ledger is append-only');
END;

-- --------------------------------------------------------------------------
-- http_cache — validators for conditional GET.
--
-- Politeness is not merely courtesy here.  Under hiQ v. LinkedIn (9th Cir.
-- 2022) the CFAA does not reach retrieval of public pages, but that holding was
-- expressly confined to the CFAA and left trespass-to-chattels theories intact.
-- Honouring ETag/Last-Modified and returning 304s keeps the imposed load
-- negligible, which is the fact that makes such a theory implausible.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS http_cache (
    url            TEXT PRIMARY KEY,
    etag           TEXT,
    last_modified  TEXT,
    fetched_at     TEXT NOT NULL,
    status         INTEGER NOT NULL
) STRICT;

-- --------------------------------------------------------------------------
-- http_body — the page each set of validators describes.
--
-- A 304 carries no page.  Without this copy an unchanged price would be lost
-- instead of recorded again.  A separate table, so that databases made before
-- version 0.2.1 gain it on opening with no migration.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS http_body (
    url   TEXT PRIMARY KEY,
    body  TEXT NOT NULL
) STRICT;
