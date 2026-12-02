"""SQLite schema and small, explicit persistence helpers."""

import sqlite3

import access


PRIMARY_KEYS = {
    "projects": ("id",), "configs": ("id",), "runs": ("id",),
    "variants": ("run_id", "width"), "findings": ("id",),
    "review_folders": ("id",), "review_items": ("run_id",),
    "review_uploads": ("id",),
}


def connect(path):
    db = sqlite3.connect(str(path), timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def migrate(db):
    """Idempotent baseline migration for both new and pre-versioned databases."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > 1:
        raise RuntimeError("База данных создана более новой версией сервиса")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS configs (id TEXT PRIMARY KEY, created_at REAL NOT NULL, payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, config_id TEXT NOT NULL, created_at REAL NOT NULL, payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS variants (run_id TEXT NOT NULL, width INTEGER NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY (run_id, width));
    CREATE TABLE IF NOT EXISTS findings (id TEXT PRIMARY KEY, run_id TEXT NOT NULL, width INTEGER NOT NULL,
        payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_folders (id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
        name TEXT NOT NULL, created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS review_items (run_id TEXT PRIMARY KEY, title TEXT, folder_id TEXT,
        deleted INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS review_uploads (id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
        created_at REAL NOT NULL, path TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS run_jobs (run_id TEXT PRIMARY KEY REFERENCES runs(id),
        state TEXT NOT NULL, claimed_at REAL, worker_id TEXT, attempts INTEGER NOT NULL DEFAULT 0);
    """)
    for table in ("configs", "runs"):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(%s)" % table)}
        if "project_id" not in columns:
            db.execute("ALTER TABLE %s ADD COLUMN project_id TEXT" % table)
        db.execute("UPDATE %s SET project_id='default' WHERE project_id IS NULL" % table)
    access.setup_schema(db)
    db.execute("CREATE INDEX IF NOT EXISTS idx_runs_project_created ON runs(project_id, created_at DESC)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_findings_run_width ON findings(run_id, width)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_uploads_project_created ON review_uploads(project_id, created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_run_jobs_state_claimed ON run_jobs(state, claimed_at)")
    if version == 0:
        db.execute("PRAGMA user_version=1")


def upsert(db, table, values, key_columns=None):
    keys = key_columns or PRIMARY_KEYS[table]
    columns = list(values)
    placeholders = ",".join("?" for _ in columns)
    assignments = ",".join("%s=excluded.%s" % (column, column) for column in columns if column not in keys)
    conflict = "DO UPDATE SET " + assignments if assignments else "DO NOTHING"
    db.execute("INSERT INTO %s (%s) VALUES (%s) ON CONFLICT (%s) %s" %
               (table, ",".join(columns), placeholders, ",".join(keys), conflict),
               [values[column] for column in columns])
