"""Shared test fixtures for tms tests.

Provides a test_db fixture that monkeypatches _get_conn() to return a
sqlite3 in-memory connection — same pattern as test_review_eval.py.
All tests within a module share the same in-memory database.
"""

import os
import sqlite3

import pytest

# tms#137: git exports an absolute GIT_DIR (plus GIT_PREFIX etc.) into hook
# environments, and the pre-push hook runs this suite. Subprocesses inherit
# it, and a git call with GIT_DIR set operates on the REAL repo family no
# matter what cwd or -C path it is given — which is how the test fixtures
# (git init + 'test'-authored 'init' commits + pool branches) got planted
# onto the live repo on every hook run. Strip all GIT_* at import so the
# suite is hermetic regardless of how it is invoked.
for _k in [k for k in list(os.environ) if k.startswith("GIT_")]:
    os.environ.pop(_k, None)


# -- events table schema (sqlite3-compatible) --

_CREATE_REVIEWER_RUNS_TABLE = """
CREATE TABLE IF NOT EXISTS reviewer_runs (
    run_id               TEXT PRIMARY KEY,
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    repo                 TEXT NOT NULL,
    pr_number            INTEGER NOT NULL,
    review_round         INTEGER NOT NULL,
    reviewer_agent       TEXT NOT NULL,
    model                TEXT NOT NULL,
    provider_used        TEXT NOT NULL,
    diff_sha_reviewed    TEXT NOT NULL,
    p0                   INTEGER NOT NULL DEFAULT 0,
    p1                   INTEGER NOT NULL DEFAULT 0,
    p2                   INTEGER NOT NULL DEFAULT 0,
    wall_time_ms         INTEGER,
    findings             TEXT,
    input_tokens         INTEGER,
    output_tokens        INTEGER,
    specialist_composition TEXT NOT NULL DEFAULT '[]',
    verdict              TEXT,
    dispatch_session     TEXT,
    aoe_id_prefix        TEXT
);
"""

# Defect register, 008/009 shape (tms#156/#157). The 008 partial unique
# index and the four status-arm CHECKs are reproduced here because the intake
# upsert's ON CONFLICT target is that index — a shim table without it would
# let a broken conflict target pass the unit tests.
_CREATE_ESCAPED_DEFECTS_TABLE = """
CREATE TABLE IF NOT EXISTS escaped_defects (
    defect_id           TEXT PRIMARY KEY,
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    repo                TEXT NOT NULL,
    introducing_pr      INTEGER,
    introducing_commit  TEXT,
    defect_class        TEXT NOT NULL,
    severity            TEXT NOT NULL,
    discovered_at       TEXT NOT NULL,
    discovery_source    TEXT NOT NULL,
    description         TEXT NOT NULL,
    fix_pr              INTEGER,
    fingerprint         TEXT,
    recurrence_count    INTEGER NOT NULL DEFAULT 1,
    detector            TEXT,
    last_seen_at        TEXT,
    merged_at           TEXT,
    verified_at         TEXT,
    deployed_sha        TEXT,
    regressed_at        TEXT,
    regression_count    INTEGER NOT NULL DEFAULT 0,
    CHECK (regressed_at IS NULL OR detector IS NOT NULL),
    CHECK (regressed_at IS NULL OR merged_at IS NOT NULL),
    CHECK (verified_at IS NULL OR merged_at IS NOT NULL),
    CHECK (verified_at IS NULL OR detector IS NOT NULL),
    -- 011 (tms#158): a verification must carry the sha that proves it.
    CHECK (verified_at IS NULL OR deployed_sha IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_escaped_defects_repo_fingerprint
    ON escaped_defects (repo, fingerprint) WHERE fingerprint IS NOT NULL;
"""

_CREATE_EVENTS_TABLE = """
CREATE TABLE IF NOT EXISTS events (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    event_timestamp TEXT NOT NULL,
    repo            TEXT,
    issue           INTEGER,
    agent           TEXT,
    provider        TEXT,
    model           TEXT,
    dispatch_type   TEXT,
    worktree        TEXT,
    session         TEXT,
    aoe_id_prefix   TEXT,
    reason          TEXT,
    from_status     TEXT,
    to_status       TEXT,
    issue_labels    TEXT,
    point_estimate  TEXT,
    area            TEXT,
    blocked_class   TEXT,
    payload         TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_unique
    ON events (event_type, aoe_id_prefix, event_timestamp);
"""

_CREATE_OUTCOMES_TABLE = """
CREATE TABLE IF NOT EXISTS dispatch_outcomes (
    aoe_id_prefix   TEXT PRIMARY KEY,
    repo            TEXT NOT NULL,
    issue           INTEGER NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN (
                        'merged', 'closed_unmerged', 'open', 'unknown'
                    )),
    derived_via     TEXT,
    derived_at      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_repo_issue
    ON dispatch_outcomes (repo, issue);
"""

_CREATE_LLM_CALL_LOG_TABLE = """
CREATE TABLE IF NOT EXISTS llm_call_log (
    id              INTEGER PRIMARY KEY,
    caller          TEXT NOT NULL,
    caller_ref      TEXT,
    provider        TEXT NOT NULL,
    model           TEXT NOT NULL,
    billing         TEXT NOT NULL,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cache_read_tokens  INTEGER,
    cache_write_tokens INTEGER,
    cost_usd        REAL DEFAULT 0,
    cost_usd_api_equiv REAL,
    duration_ms     INTEGER,
    success         INTEGER DEFAULT 1,
    error           TEXT,
    meta            TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL
);
"""

@pytest.fixture
def test_db(monkeypatch):
    """Replace _get_conn() with sqlite3 in-memory, with events table.

    All connections within a single test share the same in-memory
    database, so data written by append_event() etc. is visible
    to the test's query.

    Usage:
        def test_something(test_db):
            from tms.events import append_event
            append_event({"event_type": "dispatch", ...})
            conn = test_db()
            rows = conn.cursor().execute("SELECT * FROM events").fetchall()
    """
    from tms import events as events_mod
    _orig_events = events_mod._get_conn

    try:
        from tms import dispatch_monitor as dm_mod
        _orig_dm = dm_mod._get_conn
    except ImportError:
        dm_mod = None
        _orig_dm = None

    _conn = sqlite3.connect(":memory:")
    for schema_sql in [_CREATE_EVENTS_TABLE, _CREATE_OUTCOMES_TABLE,
                       _CREATE_REVIEWER_RUNS_TABLE, _CREATE_LLM_CALL_LOG_TABLE,
                       _CREATE_ESCAPED_DEFECTS_TABLE]:
        for stmt in schema_sql.split(";"):
            stmt = stmt.strip()
            if stmt:
                _conn.execute(stmt)
    _conn.commit()

    class _SharedCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=None):
            import re
            sql = sql.replace("tms_review.", "")
            sql = sql.replace("bogocat.", "")
            # psycopg2 pyformat (%(name)s) → sqlite3 named (:name)
            sql = re.sub(r'%\(([^)]+)\)s', r':\1', sql)
            # psycopg2 format (%s) → sqlite3 positional (?)
            sql = sql.replace("%s", "?")
            if params is not None:
                return self._cur.execute(sql, params)
            return self._cur.execute(sql)

        def fetchall(self):
            return self._cur.fetchall()

        def fetchone(self):
            return self._cur.fetchone()

        @property
        def description(self):
            return self._cur.description

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class _SharedConnection:
        def cursor(self):
            return _SharedCursor(_conn.cursor())

        def commit(self):
            _conn.commit()

        def close(self):
            pass  # shared — don't close

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def _make_conn():
        return _SharedConnection()

    # Create reviewer_runs table for verdict-capture tests.
    for stmt in _CREATE_REVIEWER_RUNS_TABLE.split(";"):
        stmt = stmt.strip()
        if stmt:
            _conn.execute(stmt)
    _conn.commit()

    monkeypatch.setattr(events_mod, "_get_conn", _make_conn)
    if dm_mod is not None:
        monkeypatch.setattr(dm_mod, "_get_conn", _make_conn)

    # Also patch review_eval._get_conn (used by verdict capture via
    # log_reviewer_run) and review_poll._get_conn (used for dedup queries).
    try:
        from tms import review_eval as re_mod
        _orig_re = re_mod._get_conn
        monkeypatch.setattr(re_mod, "_get_conn", _make_conn)
    except ImportError:
        _orig_re = None
        re_mod = None
    try:
        from tms import review_poll as rp_mod
        _orig_rp = rp_mod._get_conn
        monkeypatch.setattr(rp_mod, "_get_conn", _make_conn)
    except ImportError:
        _orig_rp = None
        rp_mod = None

    yield _make_conn

    monkeypatch.setattr(events_mod, "_get_conn", _orig_events)
    if dm_mod is not None:
        monkeypatch.setattr(dm_mod, "_get_conn", _orig_dm)
    if re_mod is not None:
        monkeypatch.setattr(re_mod, "_get_conn", _orig_re)
    if rp_mod is not None:
        monkeypatch.setattr(rp_mod, "_get_conn", _orig_rp)
    _conn.close()
