"""Code-phrase authentication and project membership for the review service."""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
import uuid
from pathlib import Path

WORDS = """absent accept access across action active actual admire advice affect afford agency almost always amount animal answer anyone appeal appear around arrive artist aspect assert assign assist assume attack attend author backup ballet banana banner battle beauty become before behalf behave behind belief belong better beyond border bottle bottom branch bridge bright broken budget button camera cancel canvas carbon career carpet castle casual center chance change charge choice choose circle client closed coffee column combat coming common comply cookie corner create credit custom damage danger debate decide degree demand depend design detail device dinner direct doctor dollar domain double driven during effect effort either emerge employ enable energy engine enough ensure entire escape estate exceed expand expect expert export family famous father figure filter finger finish flight flower follow forest forget format former friend future garden gather gentle global golden ground handle happen health height hidden honest impact income indeed inform inside island itself jacket junior keeper laptop latter launch lawyer leader league legend length lesson letter likely listen little living locate lovely manual margin market master matter member memory mental method middle minute mirror mobile modern moment mother motion museum mutual native nature nearly nobody normal notice object obtain office online option orange origin output parent people period person phrase planet player plenty pocket police policy prefer pretty prince profit proper public pursue random rarely reason record reduce reform region relate remain remote remove render repeat report rescue result return reveal review reward rhythm rising robust router salary sample saving scheme school screen search secret secure select seller senior series server settle shadow should signal simple sister smooth social source speech sphere spirit spread spring square stable status street studio submit sudden summer supply switch system talent target temple tenant theory thirty thread ticket timber timely tissue toward travel treaty tunnel twelve unique update useful valley vanish vendor verify victim vision visual volume wallet wealth weekly window winner winter wisdom wonder worker writer yellow""".split()
assert len(WORDS) == len(set(WORDS)) and all(re.fullmatch(r"[a-z]{6}", word) for word in WORDS)

CODE_PATTERN = re.compile(r"[a-z]{6}(?: [a-z]{6}){4} [0-9]{6}\Z")
SESSION_LIFETIME = 12 * 60 * 60


def setup_schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL,
        retention_days INTEGER NOT NULL DEFAULT 30);
    CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT NOT NULL, code_lookup TEXT NOT NULL UNIQUE,
        code_hash BLOB NOT NULL, salt BLOB NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS memberships (project_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
        PRIMARY KEY (project_id, user_id));
    CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL,
        expires_at REAL NOT NULL, created_at REAL NOT NULL);
    """)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(projects)")}
    if "retention_days" not in columns:
        db.execute("ALTER TABLE projects ADD COLUMN retention_days INTEGER NOT NULL DEFAULT 30")
    db.execute("INSERT OR IGNORE INTO projects (id, name, created_at, retention_days) VALUES (?, ?, ?, ?)",
               ("default", "Основной проект", time.time(), 30))


def auth_key(data_dir):
    folder = Path(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "auth-key.bin"
    if not path.exists():
        temporary = folder / ("auth-key." + secrets.token_hex(16) + ".tmp")
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(secrets.token_bytes(32))
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    key = path.read_bytes()
    if len(key) != 32:
        raise RuntimeError("Некорректный ключ доступа к кодам")
    return key


def normalize_code(value):
    code = " ".join(str(value).lower().split())
    if not CODE_PATTERN.fullmatch(code):
        raise ValueError("Код состоит из пяти английских слов по шесть букв и шести цифр")
    return code


def generate_code():
    return " ".join([secrets.choice(WORDS) for _ in range(5)] + [f"{secrets.randbelow(1000000):06d}"])


def lookup_digest(code, key):
    return hmac.new(key, code.encode(), hashlib.sha256).hexdigest()


def issue_code(db, key, name, project_id="default"):
    if not name or len(name) > 100:
        raise ValueError("Укажите имя разработчика")
    if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
        raise ValueError("Проект не найден")
    code = generate_code()
    salt = secrets.token_bytes(16)
    user_id = uuid.uuid4().hex
    db.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?, 1, ?)",
               (user_id, name, lookup_digest(code, key),
                hashlib.pbkdf2_hmac("sha256", code.encode(), salt, 600000), salt, time.time()))
    db.execute("INSERT INTO memberships VALUES (?, ?, ?)", (project_id, user_id, "member"))
    return user_id, code


def authenticate(db, key, raw_code):
    try:
        code = normalize_code(raw_code)
    except ValueError:
        return None
    row = db.execute("SELECT * FROM users WHERE code_lookup=? AND active=1",
                     (lookup_digest(code, key),)).fetchone()
    if row is None:
        return None
    candidate = hashlib.pbkdf2_hmac("sha256", code.encode(), row["salt"], 600000)
    return dict(row) if hmac.compare_digest(candidate, row["code_hash"]) else None


def create_session(db, user_id):
    token = secrets.token_urlsafe(32)
    now = time.time()
    db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
               (hashlib.sha256(token.encode()).hexdigest(), user_id, now + SESSION_LIFETIME, now))
    return token


def session_user(db, token):
    if not token:
        return None
    row = db.execute("""SELECT users.id, users.name FROM sessions JOIN users ON users.id=sessions.user_id
        WHERE sessions.token_hash=? AND sessions.expires_at>? AND users.active=1""",
        (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
    return dict(row) if row else None


def can_access(db, user_id, project_id):
    return bool(db.execute("SELECT 1 FROM memberships WHERE user_id=? AND project_id=?",
                           (user_id, project_id)).fetchone())
