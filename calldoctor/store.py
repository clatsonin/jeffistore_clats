"""A small SQLite index of analysed calls (the full reports live as JSON files).

Design note: JSON files are the source of truth because they're easy to read
and diff. SQLite is just the index the dashboard lists and sorts, and (in v2)
where human right/wrong labels on flags will be stored.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .models import Report

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "calldoctor.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    call_id     TEXT PRIMARY KEY,
    campaign    TEXT NOT NULL,     -- campaigns/<id>
    folder      TEXT NOT NULL,     -- where the call's audio and transcript live
    report_path TEXT NOT NULL,
    score       REAL NOT NULL,
    n_flags     INTEGER NOT NULL,
    duration    REAL NOT NULL,
    created_at  TEXT NOT NULL,     -- last analysed
    first_seen  TEXT               -- first analysed (re-analysing keeps it): used to check fixes
);
CREATE TABLE IF NOT EXISTS issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign    TEXT NOT NULL DEFAULT 'website_proposal',
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    severity    TEXT NOT NULL DEFAULT 'medium',    -- high | medium | low
    status      TEXT NOT NULL DEFAULT 'open',      -- open | in_progress | fix_shipped | done | wont_fix
    stage       TEXT,                              -- stage id, or NULL for the whole call
    signatures  TEXT NOT NULL DEFAULT '[]',        -- JSON list of detection rules (see issues.py)
    tasks       TEXT NOT NULL DEFAULT '[]',        -- JSON list of {"text", "done"}
    fix         TEXT NOT NULL DEFAULT '',          -- the planned change to the agent
    source      TEXT NOT NULL DEFAULT 'manual',    -- manual | auto | ai
    verify_calls INTEGER NOT NULL DEFAULT 3,       -- clean calls needed after the fix ships
    shipped_at  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dismissed (     -- problems the team deleted: never auto-create them again
    campaign    TEXT NOT NULL,
    signature   TEXT NOT NULL,
    PRIMARY KEY (campaign, signature)
);
"""


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    cols = {r[1] for r in con.execute("PRAGMA table_info(calls)")}
    if "call_type" in cols:                             # before campaigns: call types became campaigns
        con.execute("ALTER TABLE calls RENAME COLUMN call_type TO campaign")
        con.execute("UPDATE calls SET campaign = 'website_proposal' WHERE campaign = 'first_call'")
    icols = {r[1] for r in con.execute("PRAGMA table_info(issues)")}
    if icols and "campaign" not in icols:
        con.execute("ALTER TABLE issues ADD COLUMN campaign TEXT NOT NULL DEFAULT 'website_proposal'")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(calls)")}
    if "first_seen" not in cols:                        # databases made before issues existed
        con.execute("ALTER TABLE calls ADD COLUMN first_seen TEXT")
        con.execute("UPDATE calls SET first_seen = created_at")
    return con


def upsert_call(report: Report, folder: Path, report_path: Path) -> None:
    with connect() as con:
        con.execute(
            "INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(call_id) DO UPDATE SET "
            "campaign=excluded.campaign, folder=excluded.folder, report_path=excluded.report_path, "
            "score=excluded.score, n_flags=excluded.n_flags, duration=excluded.duration, "
            "created_at=excluded.created_at",
            (report.call_id, report.campaign, str(folder), str(report_path), report.score,
             len(report.flags), report.audio.duration, report.created_at, _now()))


def list_calls(campaign: str | None = None) -> list[sqlite3.Row]:
    with connect() as con:
        if campaign:
            return con.execute("SELECT * FROM calls WHERE campaign = ? ORDER BY created_at DESC",
                               (campaign,)).fetchall()
        return con.execute("SELECT * FROM calls ORDER BY created_at DESC").fetchall()


def get_call(call_id: str) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute("SELECT * FROM calls WHERE call_id = ?", (call_id,)).fetchone()



# ---------------------------------------------------------------- issues

def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")   # ms: "after the fix" must be exact


ISSUE_FIELDS = ("campaign", "title", "description", "severity", "status", "stage", "signatures", "tasks",
                "fix", "source", "verify_calls", "shipped_at")


def create_issue(**f) -> int:
    f = {k: v for k, v in f.items() if k in ISSUE_FIELDS}
    f["created_at"] = f["updated_at"] = _now()
    with connect() as con:
        cur = con.execute(f"INSERT INTO issues ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})",
                          tuple(f.values()))
        return cur.lastrowid


def update_issue(issue_id: int, **f) -> None:
    f = {k: v for k, v in f.items() if k in ISSUE_FIELDS}
    if not f:
        return
    f["updated_at"] = _now()
    with connect() as con:
        con.execute(f"UPDATE issues SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?",
                    (*f.values(), issue_id))


def delete_issue(issue_id: int) -> None:
    with connect() as con:
        con.execute("DELETE FROM issues WHERE id = ?", (issue_id,))


def list_issues(campaign: str | None = None) -> list[sqlite3.Row]:
    with connect() as con:
        if campaign:
            return con.execute("SELECT * FROM issues WHERE campaign = ? ORDER BY id DESC", (campaign,)).fetchall()
        return con.execute("SELECT * FROM issues ORDER BY id DESC").fetchall()


def dismiss(campaign: str, signatures: list[str]) -> None:
    with connect() as con:
        con.executemany("INSERT OR IGNORE INTO dismissed VALUES (?, ?)", [(campaign, s) for s in signatures])


def dismissed(campaign: str) -> set[str]:
    with connect() as con:
        return {r[0] for r in con.execute("SELECT signature FROM dismissed WHERE campaign = ?", (campaign,))}


def get_issue(issue_id: int) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()


def first_seen() -> dict[str, str]:
    with connect() as con:
        return {r["call_id"]: r["first_seen"] or r["created_at"]
                for r in con.execute("SELECT call_id, first_seen, created_at FROM calls")}