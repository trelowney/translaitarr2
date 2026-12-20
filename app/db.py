"""SQLite job queue + daily Gemini usage counters (stored in the config volume).

Kept deliberately small: a single jobs table plus two counter tables. Every
helper opens its own short-lived connection so the worker thread and the request
threads never share one (sqlite connections are not thread-safe).
"""
import logging
import sqlite3
import time
from datetime import datetime, timedelta

import config as cfgmod

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

log = logging.getLogger("translaitarr2")


def get_db():
    conn = sqlite3.connect(cfgmod.DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path   TEXT NOT NULL,
            title       TEXT DEFAULT '',
            source      TEXT DEFAULT 'manual',
            status      TEXT DEFAULT 'pending',
            force       INTEGER DEFAULT 0,
            action      TEXT DEFAULT 'translate',
            provider    TEXT DEFAULT '',
            added_at    TEXT DEFAULT (datetime('now')),
            started_at  TEXT,
            finished_at TEXT,
            result      TEXT,
            error       TEXT,
            verify_note TEXT
        );
        CREATE TABLE IF NOT EXISTS daily_count (
            day   TEXT PRIMARY KEY,
            count INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS model_daily_calls (
            day   TEXT NOT NULL,
            model TEXT NOT NULL,
            count INTEGER DEFAULT 0,
            fails INTEGER DEFAULT 0,
            PRIMARY KEY (day, model)
        );
        CREATE TABLE IF NOT EXISTS our_sidecars (
            path       TEXT PRIMARY KEY,
            created_at TEXT DEFAULT (datetime('now'))
        );
        """
    )
    # Migrate DBs created before the 'force' column existed.
    for ddl in ("ALTER TABLE jobs ADD COLUMN force INTEGER DEFAULT 0",
                "ALTER TABLE jobs ADD COLUMN action TEXT DEFAULT 'translate'",
                "ALTER TABLE jobs ADD COLUMN provider TEXT DEFAULT ''",
                "ALTER TABLE jobs ADD COLUMN verify_note TEXT",
                "ALTER TABLE jobs ADD COLUMN log TEXT",
                "ALTER TABLE jobs ADD COLUMN wait_until REAL DEFAULT 0",
                "ALTER TABLE model_daily_calls ADD COLUMN fails INTEGER DEFAULT 0"):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass
    conn.commit()
    conn.close()


# ── Jobs ──────────────────────────────────────────────────────────────────────

def add_job(file_path, title="", source="manual", force=False, action="translate", provider=""):
    """Queue a file. Returns (added, id). Skips if already pending/processing
    for the same action."""
    conn = get_db()
    existing = conn.execute(
        "SELECT id FROM jobs WHERE file_path=? AND action=? AND status IN ('pending','processing')",
        (file_path, action),
    ).fetchone()
    if existing:
        conn.close()
        return False, existing["id"]
    cur = conn.execute(
        "INSERT INTO jobs (file_path, title, source, force, action, provider) VALUES (?, ?, ?, ?, ?, ?)",
        (file_path, title, source, 1 if force else 0, action, provider or ""),
    )
    conn.commit()
    jid = cur.lastrowid
    conn.close()
    return True, jid


def reset_stuck_jobs():
    """On startup, return jobs left 'processing' (e.g. killed mid-run) to 'pending'."""
    conn = get_db()
    conn.execute("UPDATE jobs SET status='pending', started_at=NULL WHERE status='processing'")
    n = conn.total_changes
    conn.commit()
    conn.close()
    if n:
        log.info("Reset %s stuck job(s) to pending", n)
    return n


def prune_jobs(keep=20):
    """Keep only the newest `keep` finished (done/error) jobs; drop older ones."""
    conn = get_db()
    conn.execute(
        """DELETE FROM jobs WHERE status IN ('done','error') AND id NOT IN
           (SELECT id FROM jobs WHERE status IN ('done','error') ORDER BY id DESC LIMIT ?)""",
        (keep,),
    )
    conn.commit()
    conn.close()


def get_next_pending():
    conn = get_db()
    row = conn.execute(
        "SELECT id, file_path, title, force, action, provider FROM jobs "
        "WHERE status='pending' AND COALESCE(wait_until, 0) <= ? ORDER BY id LIMIT 1", (time.time(),)
    ).fetchone()
    conn.close()
    return (row["id"], row["file_path"], row["title"], bool(row["force"]), row["action"],
            row["provider"] or "") if row else None


def set_status(job_id, status, result=None, error=None, verify_note=None):
    conn = get_db()
    if status == "processing":
        conn.execute("UPDATE jobs SET status=?, started_at=datetime('now'), result=NULL WHERE id=?", (status, job_id))
    else:
        conn.execute(
            "UPDATE jobs SET status=?, finished_at=datetime('now'), result=?, error=?, verify_note=? WHERE id=?",
            (status, result, error, verify_note, job_id),
        )
    conn.commit()
    conn.close()


def defer(job_id, seconds, note):
    """Put a job back in the queue, not to be picked up for `seconds`. Other jobs run
    meanwhile; `note` is shown in the Queue."""
    conn = get_db()
    conn.execute(
        "UPDATE jobs SET status='pending', started_at=NULL, finished_at=NULL, result=?, wait_until=? WHERE id=?",
        (note, time.time() + seconds, job_id),
    )
    conn.commit()
    conn.close()


def list_jobs(limit=50):
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()]
    conn.close()
    return rows


def set_job_log(job_id, text):
    """Store the log lines captured while a job ran (shown per-job in the Queue)."""
    conn = get_db()
    conn.execute("UPDATE jobs SET log=? WHERE id=?", (text, job_id))
    conn.commit()
    conn.close()


def delete_job(job_id):
    conn = get_db()
    conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    conn.commit()
    conn.close()


def clear_finished():
    """Remove all done/error/skipped jobs. Returns how many were removed."""
    conn = get_db()
    conn.execute("DELETE FROM jobs WHERE status IN ('done', 'error')")
    n = conn.total_changes
    conn.commit()
    conn.close()
    return n


def has_errored_job(path):
    """True if this file has a job in the 'error' state (so automation skips it
    and leaves it for a manual retry instead of looping)."""
    conn = get_db()
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE file_path=? AND status='error' LIMIT 1", (path,)
    ).fetchone()
    conn.close()
    return row is not None


def retry(job_id):
    conn = get_db()
    conn.execute(
        "UPDATE jobs SET status='pending', error=NULL, started_at=NULL, finished_at=NULL, wait_until=0 WHERE id=?",
        (job_id,),
    )
    conn.commit()
    conn.close()


# ── Sidecars we wrote ─────────────────────────────────────────────────────────
# Tracked persistently (survives job pruning) so the superseded-sidecar cleanup
# only ever removes subtitles translAItarr2 created — never user-provided ones.

def record_sidecar(path):
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO our_sidecars (path) VALUES (?)", (path,))
    conn.commit()
    conn.close()


def is_our_sidecar(path):
    conn = get_db()
    row = conn.execute("SELECT 1 FROM our_sidecars WHERE path=? LIMIT 1", (path,)).fetchone()
    conn.close()
    return row is not None


def forget_sidecar(path):
    conn = get_db()
    conn.execute("DELETE FROM our_sidecars WHERE path=?", (path,))
    conn.commit()
    conn.close()


def our_sidecar_paths():
    conn = get_db()
    rows = [r["path"] for r in conn.execute("SELECT path FROM our_sidecars").fetchall()]
    conn.close()
    return rows


# ── Read-only summary for GET /api/stats ─────────────────────────────────────

def queue_summary():
    """Job counts by state, the running job and the most recently finished one."""
    conn = get_db()
    counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()}
    running = conn.execute(
        "SELECT title, file_path FROM jobs WHERE status='processing' ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    last = conn.execute(
        """SELECT title, file_path, status, result, finished_at FROM jobs
           WHERE status IN ('done','error') AND finished_at IS NOT NULL
           ORDER BY finished_at DESC, id DESC LIMIT 1"""
    ).fetchone()
    conn.close()
    return {
        "queued": counts.get("pending", 0),
        "running": counts.get("processing", 0),
        "failed": counts.get("error", 0),
        "current": dict(running) if running else None,
        "last": dict(last) if last else None,
    }


# ── Daily usage counters ──────────────────────────────────────────────────────

def _today():
    return datetime.now().date().isoformat()


def record_calls(model_calls):
    conn = get_db()
    total = 0
    for model, n in model_calls.items():
        conn.execute(
            """INSERT INTO model_daily_calls (day, model, count) VALUES (?, ?, ?)
               ON CONFLICT(day, model) DO UPDATE SET count = count + excluded.count""",
            (_today(), model, n),
        )
        total += n
    conn.execute(
        """INSERT INTO daily_count (day, count) VALUES (?, ?)
           ON CONFLICT(day) DO UPDATE SET count = count + excluded.count""",
        (_today(), total),
    )
    conn.commit()
    conn.close()
    return total


def today_total():
    conn = get_db()
    row = conn.execute("SELECT count FROM daily_count WHERE day=?", (_today(),)).fetchone()
    conn.close()
    return row["count"] if row else 0


def outcome_counts():
    """Lifetime job outcome tally: translated / skipped / failed."""
    conn = get_db()
    rows = conn.execute("SELECT status, result FROM jobs").fetchall()
    conn.close()
    out = {"translated": 0, "skipped": 0, "errors": 0}
    for r in rows:
        if r["status"] == "error":
            out["errors"] += 1
        elif (r["result"] or "").startswith("skipped"):
            out["skipped"] += 1
        elif (r["result"] or "").startswith("translated"):  # "translated · verify …"
            out["translated"] += 1
    return out


def record_fails(model_fails):
    """Per-model count of failed batch attempts (429/5xx/network) for today."""
    conn = get_db()
    for model, n in model_fails.items():
        if not n:
            continue
        conn.execute(
            """INSERT INTO model_daily_calls (day, model, count, fails) VALUES (?, ?, 0, ?)
               ON CONFLICT(day, model) DO UPDATE SET fails = fails + excluded.fails""",
            (_today(), model, n),
        )
    conn.commit()
    conn.close()


def today_per_model():
    """Successful call count per model today (used for the per-model daily limit)."""
    conn = get_db()
    rows = conn.execute("SELECT model, count FROM model_daily_calls WHERE day=?", (_today(),)).fetchall()
    conn.close()
    return {r["model"]: r["count"] for r in rows}


def today_model_stats():
    """Per-model {ok, fail} batch counts today, for display."""
    conn = get_db()
    rows = conn.execute("SELECT model, count, fails FROM model_daily_calls WHERE day=?", (_today(),)).fetchall()
    conn.close()
    return {r["model"]: {"ok": r["count"], "fail": r["fails"]} for r in rows}


def seconds_until_reset(tz_name="UTC"):
    """Seconds until the next local midnight in tz_name (Gemini RPD reset)."""
    tz = ZoneInfo(tz_name) if ZoneInfo else None
    try:
        now = datetime.now(tz)
    except Exception:
        now = datetime.now()
    nxt = now.replace(hour=0, minute=0, second=10, microsecond=0)
    if now >= nxt:
        nxt += timedelta(days=1)
    return max(60, int((nxt - now).total_seconds()))
