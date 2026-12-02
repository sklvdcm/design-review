"""Small standard-library HTTP app. Pillow and Playwright are used by the worker."""

import json
import logging
import hashlib
import hmac
import math
import shutil
import mimetypes
import os
import queue
import secrets
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path

import access
import browser_capture
import storage
from browser_capture import CaptureFailure
from config_validation import validate_config as validate_review_config, validate_scenario

from review_core import (_ssl_context, TARGET_WIDTHS, auto_text_comparisons, check_host_address, compare_bound_geometry, compare_text_bindings,
                         figma_text_nodes, figma_measurement_nodes, measurement_pairs, mostly_covered, visual_duplicates_text,
                         compare_images, figma_get, find_node, parse_figma_url, reference_crop_without_chrome,
                         render_diff_overlay, resolve, text_error_region, text_style_errors, validate_rect,
                         validate_target_url)

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv("DATA_DIR", str(ROOT / "data"))).resolve()
DB = DATA / "review.sqlite3"
LOCK = threading.RLock()
AUTH_LOCK = threading.RLock()
AUTH_SESSIONS = {}
CACHE_LOCK = threading.RLock()
TARGET_SESSION_LIFETIME = 12 * 60 * 60


class AccessDenied(Exception):
    def __init__(self, message, status=403):
        super().__init__(message)
        self.status = status


def load_local_env():
    """Load local server settings without overwriting deployment environment."""
    path = ROOT / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in ("FIGMA_TOKEN", "CAPTURE_READY_CONSOLE",
                   "CAPTURE_READY_SELECTOR", "CAPTURE_LOADING_SELECTOR"):
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def setup():
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    DATA.chmod(0o700)
    with connect() as db:
        storage.migrate(db)
    DB.chmod(0o600)
    access.auth_key(DATA)


def connect():
    return storage.connect(DB)


def put(table, key_columns, values):
    with LOCK, connect() as db:
        storage.upsert(db, table, values, key_columns)


def get(table, where, args):
    with LOCK, connect() as db:
        row = db.execute("SELECT * FROM %s WHERE %s" % (table, where), args).fetchone()
    return dict(row) if row else None


def rows(table, where, args):
    with LOCK, connect() as db:
        found = db.execute("SELECT * FROM %s WHERE %s" % (table, where), args).fetchall()
    return [dict(row) for row in found]


def validate_config(payload):
    def project_exists(project_id):
        with connect() as db:
            return db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone() is not None

    return validate_review_config(payload, project_exists,
                                  lambda upload_id: get("review_uploads", "id=?", (upload_id,)))


def save_config(payload, config_id=None):
    with LOCK:
        clean = validate_config(payload)
        config_id = config_id or uuid.uuid4().hex
        existing = get("configs", "id=?", (config_id,))
        put("configs", None, {"id": config_id, "project_id": clean["projectId"],
                              "created_at": existing["created_at"] if existing else time.time(),
                              "payload": json.dumps(clean)})
    return {"id": config_id, **clean}


def create_run(config_id, created_by=None, selected_widths=None):
    row = get("configs", "id=?", (config_id,))
    if not row:
        raise ValueError("Конфигурация не найдена")
    config = json.loads(row["payload"])
    config["projectId"] = config.get("projectId") or row["project_id"] or "default"
    if selected_widths is not None:
        if not isinstance(selected_widths, list) or not selected_widths or any(
                type(width) is not int or width not in TARGET_WIDTHS or
                not config["variants"].get(str(width)) for width in selected_widths):
            raise ValueError("Выберите доступный размер для повторной проверки")
        config["variants"] = {key: value if int(key) in selected_widths else None
                              for key, value in config["variants"].items()}
    run_id = uuid.uuid4().hex
    payload = {"id": run_id, "configId": config_id, "createdAt": time.time(),
               "projectId": config["projectId"], "createdBy": created_by,
               "status": "running", "figmaVersion": None, "buildId": config["buildId"],
               "browserBuild": None, "algorithmVersion": "cell-diff-v2", "targetUrl": config["targetUrl"],
               "configSnapshot": config, "requestedWidths": selected_widths or
               [width for width in TARGET_WIDTHS if config["variants"].get(str(width))]}
    with LOCK, connect() as db:
        db.execute("INSERT INTO runs (id, config_id, project_id, created_at, payload) VALUES (?, ?, ?, ?, ?)",
                   (run_id, config_id, config["projectId"], payload["createdAt"], json.dumps(payload)))
        for width in TARGET_WIDTHS:
            status = "pending" if config["variants"][str(width)] else "not_found"
            db.execute("INSERT INTO variants (run_id, width, payload) VALUES (?, ?, ?)",
                       (run_id, width, json.dumps({"width": width, "status": status, "findingsCount": 0})))
        db.execute("INSERT INTO run_jobs (run_id, state) VALUES (?, 'queued')", (run_id,))
    return payload


def put_variant(run_id, width, payload):
    put("variants", None, {"run_id": run_id, "width": width, "payload": json.dumps(payload)})


def update_variant(run_id, width, **updates):
    with LOCK, connect() as db:
        row = db.execute("SELECT payload FROM variants WHERE run_id=? AND width=?", (run_id, width)).fetchone()
        if not row:
            raise ValueError("Размер не найден")
        value = json.loads(row["payload"])
        value.update(updates)
        db.execute("UPDATE variants SET payload=? WHERE run_id=? AND width=?",
                   (json.dumps(value), run_id, width))


def recover_interrupted_runs():
    """Put legacy running runs into the durable queue without changing ready sizes."""
    with LOCK, connect() as db:
        for row in db.execute("SELECT id, payload FROM runs").fetchall():
            run = json.loads(row["payload"])
            if run.get("status") != "running":
                continue
            db.execute("INSERT OR IGNORE INTO run_jobs (run_id, state) VALUES (?, 'queued')", (row["id"],))


def claim_run_job(worker_id, stale_after=300):
    with LOCK, connect() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("""SELECT run_id FROM run_jobs WHERE state='queued'
            OR (state='running' AND claimed_at < ?) ORDER BY rowid LIMIT 1""",
            (time.time() - stale_after,)).fetchone()
        if not job:
            return None
        db.execute("UPDATE run_jobs SET state='running', worker_id=?, claimed_at=?, attempts=attempts+1 WHERE run_id=?",
                   (worker_id, time.time(), job["run_id"]))
        return job["run_id"]


def prepare_run_job(run_id):
    """Retry only unfinished sizes; remove any findings written before a crash."""
    with LOCK, connect() as db:
        for row in db.execute("SELECT width, payload FROM variants WHERE run_id=?", (run_id,)).fetchall():
            variant = json.loads(row["payload"])
            if variant.get("status") not in ("pending", "reference", "capture", "compare"):
                continue
            db.execute("DELETE FROM findings WHERE run_id=? AND width=?", (run_id, row["width"]))
            variant = {"width": row["width"], "status": "pending", "findingsCount": 0}
            db.execute("UPDATE variants SET payload=? WHERE run_id=? AND width=?",
                       (json.dumps(variant), run_id, row["width"]))


def fail_run_job(run_id):
    with LOCK, connect() as db:
        for row in db.execute("SELECT width, payload FROM variants WHERE run_id=?", (run_id,)).fetchall():
            variant = json.loads(row["payload"])
            if variant.get("status") in ("pending", "reference", "capture", "compare"):
                variant.update(status="error", errorStage=variant["status"],
                               error="Внутренняя ошибка обработки. Повторите этот размер.")
                db.execute("UPDATE variants SET payload=? WHERE run_id=? AND width=?",
                           (json.dumps(variant), run_id, row["width"]))
        row = db.execute("SELECT payload FROM runs WHERE id=?", (run_id,)).fetchone()
        if row:
            run = json.loads(row["payload"])
            run["status"] = "complete"
            db.execute("UPDATE runs SET payload=? WHERE id=?", (json.dumps(run), run_id))


def worker_loop(stop=None, poll_seconds=1):
    worker_id = uuid.uuid4().hex
    while stop is None or not stop.is_set():
        run_id = claim_run_job(worker_id)
        if not run_id:
            if stop is None:
                time.sleep(poll_seconds)
            else:
                stop.wait(poll_seconds)
            continue
        heartbeat_stop = threading.Event()
        def heartbeat(job_id=run_id, finished=heartbeat_stop):
            while not finished.wait(10):
                with LOCK, connect() as db:
                    db.execute("UPDATE run_jobs SET claimed_at=? WHERE run_id=? AND worker_id=? AND state='running'",
                               (time.time(), job_id, worker_id))
        heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
        heartbeat_thread.start()
        try:
            prepare_run_job(run_id)
            run = run_view(run_id)
            process_run(run_id, run["configSnapshot"])
        except Exception:
            logging.exception("Run worker failed for %s", run_id)
            fail_run_job(run_id)
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=2)
        with LOCK, connect() as db:
            db.execute("UPDATE run_jobs SET state='complete', claimed_at=NULL, worker_id=NULL WHERE run_id=? AND worker_id=?",
                       (run_id, worker_id))


def run_view(run_id):
    row = get("runs", "id=?", (run_id,))
    if not row:
        raise ValueError("Прогон не найден")
    payload = json.loads(row["payload"])
    payload["variants"] = {str(row["width"]): json.loads(row["payload"])
                           for row in rows("variants", "run_id=?", (run_id,))}
    return payload


def variant_view(run_id, width):
    row = get("variants", "run_id=? AND width=?", (run_id, width))
    if not row:
        raise ValueError("Размер не найден")
    payload = json.loads(row["payload"])
    payload["findings"] = [json.loads(row["payload"]) for row in rows("findings", "run_id=? AND width=?", (run_id, width))]
    return payload


def cleanup_expired():
    now = time.time()
    with AUTH_LOCK:
        for session_id, session in list(AUTH_SESSIONS.items()):
            if session["status"] != "waiting" and now - session["createdAt"] > 3600:
                AUTH_SESSIONS.pop(session_id, None)
    with LOCK, connect() as db:
        db.execute("DELETE FROM sessions WHERE expires_at<?", (now,))
        expired = db.execute("""SELECT runs.id, runs.payload FROM runs JOIN projects
            ON projects.id=runs.project_id WHERE runs.created_at < ? - projects.retention_days * 86400""",
            (now,)).fetchall()
        for row in expired:
            run = json.loads(row["payload"])
            if run.get("status") != "complete" or run.get("artifactsExpired"):
                continue
            shutil.rmtree(DATA / "artifacts" / row["id"], ignore_errors=True)
            run["artifactsExpired"] = True
            db.execute("UPDATE runs SET payload=? WHERE id=?", (json.dumps(run), row["id"]))
            for variant_row in db.execute("SELECT width, payload FROM variants WHERE run_id=?", (row["id"],)).fetchall():
                variant = json.loads(variant_row["payload"])
                if variant.get("status") == "ready":
                    variant["status"] = "expired"
                    for key in ("referenceUrl", "actualUrl", "diffUrl"):
                        variant.pop(key, None)
                    db.execute("UPDATE variants SET payload=? WHERE run_id=? AND width=?",
                               (json.dumps(variant), row["id"], variant_row["width"]))
        referenced = set()
        for row in db.execute("SELECT payload FROM configs").fetchall():
            referenced.update(item.get("screenshotId") for item in
                              (json.loads(row["payload"]).get("variants") or {}).values() if isinstance(item, dict))
        for row in db.execute("SELECT payload FROM runs").fetchall():
            run = json.loads(row["payload"])
            if run.get("status") == "running":
                referenced.update(item.get("screenshotId") for item in
                                  (run.get("configSnapshot", {}).get("variants") or {}).values() if isinstance(item, dict))
        expired_uploads = db.execute("""SELECT review_uploads.id, review_uploads.path FROM review_uploads
            JOIN projects ON projects.id=review_uploads.project_id
            WHERE review_uploads.created_at < ? - projects.retention_days * 86400""", (now,)).fetchall()
        for upload in expired_uploads:
            if upload["id"] in referenced:
                continue
            path = Path(upload["path"])
            if path.parent == DATA / "uploads" and path.name == upload["id"] + ".png":
                path.unlink(missing_ok=True)
            db.execute("DELETE FROM review_uploads WHERE id=?", (upload["id"],))
    for directory in (DATA / "figma-cache", DATA / "capture-cache"):
        if directory.is_dir():
            for path in directory.glob("*.png"):
                if path.stat().st_mtime < now - 30 * 86400:
                    path.unlink(missing_ok=True)
                    if directory.name == "capture-cache":
                        path.with_suffix(".json").unlink(missing_ok=True)
    auth_dir = DATA / "browser-sessions"
    if auth_dir.is_dir():
        for path in auth_dir.glob("*.json"):
            if valid_auth_state(path) is None:
                path.unlink(missing_ok=True)


def cleanup_loop():
    while True:
        time.sleep(24 * 60 * 60)
        try:
            cleanup_expired()
        except Exception as exc:
            print("Ошибка очистки старых отчётов: %s" % exc, flush=True)


def download_image(url, destination):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Figma вернула недопустимый адрес изображения")
    check_host_address(parsed.hostname)
    request = urllib.request.Request(url, headers={"User-Agent": "DesignReview/0.1"})
    with urllib.request.urlopen(request, timeout=60, context=_ssl_context) as response:
        if not (response.headers.get("Content-Type") or "").startswith("image/"):
            raise ValueError("Figma не вернула изображение")
        limit = 30 * 1024 * 1024
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Изображение Figma слишком большое")
        destination.write_bytes(data)


def cached_figma_image(url, destination, file_key, node_id, version):
    if not version:
        return download_image(url, destination)
    key = hashlib.sha256(json.dumps([file_key, node_id, version, "png", 1]).encode()).hexdigest()
    cache_dir = DATA / "figma-cache"
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache_dir.chmod(0o700)
    cached = cache_dir / (key + ".png")
    with CACHE_LOCK:
        if not cached.is_file():
            temporary = cache_dir / (key + "." + uuid.uuid4().hex + ".tmp")
            try:
                download_image(url, temporary)
                os.chmod(temporary, 0o600)
                os.replace(temporary, cached)
            finally:
                temporary.unlink(missing_ok=True)
        shutil.copyfile(cached, destination)


PAGE_READY_SCRIPT = r"""() => {
    const visible = el => {
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return rect.width > 0 && rect.height > 0 && style.display !== 'none' &&
               style.visibility !== 'hidden' && Number(style.opacity) > 0;
    };
    const loadingSelector = window.__reviewLoadingSelector ||
        '[aria-busy="true"], [role="progressbar"], [class*="spinner" i], [class*="loader" i], [class*="loading" i]';
    const loading = [...document.querySelectorAll(loadingSelector)].some(visible);
    const overlay = [...document.querySelectorAll('body *')].some(el => {
        if (!visible(el)) return false;
        const rect = el.getBoundingClientRect();
        if (rect.width < innerWidth * .8 || rect.height < innerHeight * .8) return false;
        const style = getComputedStyle(el);
        if (style.position !== 'fixed' && style.position !== 'absolute') return false;
        const backgrounds = [style.backgroundColor, getComputedStyle(el, '::before').backgroundColor,
                             getComputedStyle(el, '::after').backgroundColor];
        return backgrounds.some(color => {
            const match = color.match(/rgba?\([^)]*[, /]([.\d]+)\)$/);
            return match && Number(match[1]) > .05 && Number(match[1]) < .95;
        });
    });
    const readySelector = window.__reviewReadySelector;
    const ready = !readySelector || [...document.querySelectorAll(readySelector)].some(visible);
    const flag = window.__DESIGN_REVIEW_READY__;
    const complete = document.readyState === 'complete' && ready && flag !== false && !loading && !overlay;
    window.__reviewStableSince = complete ? (window.__reviewStableSince || Date.now()) : 0;
    return complete && Date.now() - window.__reviewStableSince >= 800;
}"""


def wait_for_page_ready(page, requested_url, console_ready=None, timeout_ms=45000):
    """Wait for an app-ready signal and for visible loading UI to clear."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    deadline = time.monotonic() + timeout_ms / 1000
    if console_ready is not None:
        while not console_ready.is_set() and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        if not console_ready.is_set():
            raise ValueError("Не дождались сигнала готовности приложения в консоли")
    try:
        page.wait_for_function(PAGE_READY_SCRIPT, timeout=max(1, int((deadline - time.monotonic()) * 1000)))
    except PlaywrightTimeoutError as exc:
        raise ValueError("Страница не завершила загрузку: индикатор или затемнение всё ещё видны") from exc
    requested = urllib.parse.urlparse(requested_url)
    current = urllib.parse.urlparse(page.url)
    if current.hostname != requested.hostname or current.path.rstrip('/') != requested.path.rstrip('/'):
        raise ValueError("Вместо проверяемой страницы открылся другой адрес: %s. Возможно, требуется вход" % current.path)


def auth_state_path(url, user_id=None):
    host = urllib.parse.urlparse(url).hostname or ""
    scope = (user_id or "local") + ":" + host
    return DATA / "browser-sessions" / (hashlib.sha256(scope.encode()).hexdigest() + ".json")


def valid_auth_state(path):
    if not path.is_file():
        return None
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - saved.get("savedAt", 0) > TARGET_SESSION_LIFETIME:
            return None
        return saved
    except (ValueError, OSError, TypeError):
        return None


def authenticated_context(browser, url, saved=None, user_id=None, **options):
    if saved is None:
        state_path = auth_state_path(url, user_id)
        saved = valid_auth_state(state_path)
        if saved is None:
            return browser.new_context(**options)
    context = browser.new_context(storage_state=saved["storageState"], **options)
    origin = urllib.parse.urlparse(url)
    expected_origin = origin.scheme + "://" + origin.netloc
    script = """(() => {
        if (location.origin !== %s) return;
        for (const [key, value] of Object.entries(%s)) sessionStorage.setItem(key, value);
    })();""" % (json.dumps(expected_origin), json.dumps(saved["sessionStorage"]))
    context.add_init_script(script=script)
    return context


def start_browser_login(url, user_id=None):
    url = validate_target_url(url)
    with AUTH_LOCK:
        for session_id, session in AUTH_SESSIONS.items():
            if session["targetUrl"] == url and session["userId"] == user_id and session["status"] == "waiting":
                return {"id": session_id, "status": "waiting"}
        session_id = uuid.uuid4().hex
        AUTH_SESSIONS[session_id] = {"targetUrl": url, "userId": user_id, "status": "waiting",
                                     "createdAt": time.time(),
                                     "actions": queue.Queue(), "frame": None,
                                     "message": "Войдите в тестовую страницу через область удалённого браузера."}
    threading.Thread(target=browser_login_worker, args=(session_id, url, user_id), daemon=True).start()
    return {"id": session_id, "status": "waiting"}


def browser_login_worker(session_id, url, user_id=None):
    from playwright.sync_api import sync_playwright
    temp_path = None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="ru-RU")
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                deadline = time.monotonic() + 600
                last_frame = 0
                while time.monotonic() < deadline:
                    session = AUTH_SESSIONS[session_id]
                    for _ in range(5):
                        try:
                            action = session["actions"].get_nowait()
                        except queue.Empty:
                            break
                        try:
                            if action["action"] == "click":
                                page.mouse.click(action["x"], action["y"])
                            elif action["action"] == "type":
                                page.keyboard.type(action["text"], delay=15)
                            elif action["action"] == "key":
                                page.keyboard.press(action["key"])
                            elif action["action"] == "scroll":
                                page.mouse.wheel(0, action["deltaY"])
                            elif action["action"] == "navigate":
                                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        except Exception:
                            pass
                    if time.monotonic() - last_frame > 0.8:
                        try:
                            frame = page.screenshot(type="png", animations="disabled")
                            with AUTH_LOCK:
                                session["frame"] = frame
                        except Exception:
                            pass
                        last_frame = time.monotonic()
                    target = urllib.parse.urlparse(url)
                    current = urllib.parse.urlparse(page.url)
                    if current.hostname == target.hostname and current.path.rstrip("/") == target.path.rstrip("/"):
                        try:
                            if not page.evaluate(PAGE_READY_SCRIPT):
                                page.wait_for_timeout(200)
                                continue
                            state_path = auth_state_path(url, user_id)
                            state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                            state_path.parent.chmod(0o700)
                            temp_path = state_path.with_name(state_path.name + "." + session_id)
                            state = {"savedAt": time.time(), "storageState": context.storage_state(indexed_db=True),
                                     "sessionStorage": page.evaluate("() => Object.fromEntries(Object.entries(sessionStorage))")}
                            fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                            with os.fdopen(fd, "w", encoding="utf-8") as output:
                                json.dump(state, output)
                            verification = authenticated_context(browser, url, saved=state)
                            try:
                                check = verification.new_page()
                                check.goto(url, wait_until="domcontentloaded", timeout=30000)
                                wait_for_page_ready(check, url, timeout_ms=10000)
                            finally:
                                verification.close()
                            os.replace(temp_path, state_path)
                            temp_path = None
                            with AUTH_LOCK:
                                AUTH_SESSIONS[session_id].update(status="ready", frame=None,
                                                                 message="Вход сохранён. Запустите проверку ещё раз.")
                            return
                        except Exception:
                            if temp_path:
                                temp_path.unlink(missing_ok=True)
                                temp_path = None
                    page.wait_for_timeout(200)
                raise TimeoutError("Время ожидания входа истекло. Откройте вход ещё раз.")
            finally:
                browser.close()
    except Exception as exc:
        with AUTH_LOCK:
            AUTH_SESSIONS[session_id].update(status="error", frame=None, message=str(exc))
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)


def apply_scenario(page, scenario):
    for index, step in enumerate(scenario or [], 1):
        locator = page.locator(step["selector"]).first
        try:
            if step["action"] == "waitFor":
                locator.wait_for(state="visible", timeout=10000)
            elif step["action"] == "click":
                locator.click(timeout=10000)
            elif step["action"] == "focus":
                locator.focus(timeout=10000)
            elif step["action"] == "fill":
                if (locator.get_attribute("type", timeout=10000) or "").lower() == "password":
                    raise ValueError("Нельзя вводить пароль через сохранённый сценарий")
                locator.fill(step["value"], timeout=10000)
        except Exception as exc:
            raise ValueError("Сценарий остановился на шаге %s (%s): %s" %
                             (index, step["action"], str(exc).splitlines()[0])) from exc


def capture_page(url, destination, viewport_width, viewport_height, theme, locale,
                 scenario=None, build_id="", user_id=None, bindings=None, error_destination=None):
    return browser_capture.capture_page(
        url, destination, viewport_width, viewport_height, theme, locale,
        scenario, build_id, user_id, bindings, error_destination, data_dir=DATA,
        auth_state_path=auth_state_path, valid_auth_state=valid_auth_state,
        authenticated_context=authenticated_context, wait_for_page_ready=wait_for_page_ready,
        apply_scenario=apply_scenario)


def process_run(run_id, config):
    folder = DATA / "artifacts" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    try:
        chosen = {}
        roots, image_urls, versions = {}, {}, {}
        previous_run = run_view(run_id)
        file_versions = dict(previous_run.get("figmaVersionsByFile") or {})
        for width in TARGET_WIDTHS:
            previous_variant = previous_run["variants"].get(str(width), {})
            item = config["variants"].get(str(width))
            if item and previous_variant.get("figmaVersion"):
                file_versions.setdefault(item.get("fileKey") or config["fileKey"],
                                         previous_variant["figmaVersion"])
        container_roots = {}
        export_groups = {}
        for width in TARGET_WIDTHS:
            item = config["variants"][str(width)]
            if not item or previous_run["variants"][str(width)]["status"] not in (
                    "pending", "reference", "capture", "compare"):
                continue
            try:
                key = item.get("fileKey") or config["fileKey"]
                container_id = item.get("containerNodeId") or config["containerNodeId"]
                if key not in file_versions:
                    file_versions[key] = figma_get("/files/%s" % key, {"depth": 1}).get("version")
                version = file_versions[key]
                if not version:
                    raise ValueError("Figma не вернула версию файла для закрепления эталона")
                root_key = (key, container_id, version)
                if root_key not in container_roots:
                    nodes = figma_get("/files/%s/nodes" % key,
                                      {"ids": container_id, **({"version": version} if version else {})})
                    container_roots[root_key] = (nodes.get("nodes") or {}).get(container_id, {}).get("document")
                root = container_roots[root_key]
                frame = find_node(root, item["nodeId"]) if root else None
                box = (frame or {}).get("absoluteBoundingBox") or {}
                if not frame or frame.get("type") != "FRAME" or abs(box.get("width", -1000) - width) > 1:
                    raise ValueError("Сохранённый фрейм исчез или изменил ширину")
                roots[width], versions[width] = root, version
                export_groups.setdefault((key, version), []).append((width, item))
            except Exception as exc:
                update_variant(run_id, width, status="error", errorStage="reference", error=str(exc))
        for (key, version), group in export_groups.items():
            try:
                response = figma_get("/images/%s" % key,
                                     {"ids": ",".join(item["nodeId"] for _, item in group), "format": "png",
                                      **({"version": version} if version else {})})
                exported = response.get("images") or {}
                for width, item in group:
                    image_url = exported.get(item["nodeId"])
                    if not image_url:
                        update_variant(run_id, width, status="error", errorStage="reference",
                                       error="Figma не экспортировала выбранный фрейм")
                        continue
                    image_urls[width] = image_url
                    chosen[width] = item
            except Exception as exc:
                for width, _ in group:
                    update_variant(run_id, width, status="error", errorStage="reference", error=str(exc))
        run = run_view(run_id)
        run.pop("variants", None)
        run["figmaVersionsByFile"] = file_versions
        version_map = {str(width): versions[width] for width in chosen}
        for width in TARGET_WIDTHS:
            existing = previous_run["variants"].get(str(width), {})
            if existing.get("figmaVersion") and str(width) not in version_map:
                version_map[str(width)] = existing["figmaVersion"]
        source_keys = {item.get("fileKey") or config["fileKey"] for item in config["variants"].values() if item}
        run["figmaVersion"] = next(iter(file_versions.values())) if len(source_keys) == 1 and file_versions else version_map
        put("runs", None, {"id": run_id, "config_id": run["configId"], "project_id": run["projectId"],
                           "created_at": run["createdAt"], "payload": json.dumps(run)})
        for width, item in chosen.items():
            try:
                update_variant(run_id, width, status="reference")
                prefix = str(width)
                reference = folder / (prefix + "-figma.png")
                actual = folder / (prefix + "-actual.png")
                diff = folder / (prefix + "-diff.png")
                key = item.get("fileKey") or config["fileKey"]
                cached_figma_image(image_urls[width], reference, key, item["nodeId"], versions[width])
                from PIL import Image
                with Image.open(reference) as source:
                    image_width, image_height = source.size
                crop = reference_crop_without_chrome(width, image_width, image_height, item["crop"])
                comparison_height = crop["height"]
                if comparison_height > 12000:
                    raise ValueError("Высота сравнения превышает 12000 px")
                update_variant(run_id, width, status="capture")
                if item.get("screenshotId"):
                    upload = get("review_uploads", "id=?", (item["screenshotId"],))
                    if not upload or upload["project_id"] != config["projectId"]:
                        raise ValueError("Загруженный снимок больше не доступен")
                    shutil.copyfile(upload["path"], actual)
                    capture_info = {"source": "upload", "viewport": [item["viewportWidth"], comparison_height]}
                else:
                    capture_info = capture_page(item.get("targetUrl") or config["targetUrl"], actual,
                                                item["viewportWidth"], comparison_height,
                                                config["theme"], config["locale"],
                                                item.get("scenario", config.get("scenario")),
                                                config.get("buildId", ""), run.get("createdBy"),
                                                item.get("bindings"), error_destination=folder / (prefix + "-error.png"))
                if capture_info:
                    update_variant(run_id, width, captureParameters={key: value for key, value in capture_info.items()
                                                                  if key not in ("domText", "domGeometry", "domMeasurements", "domAutoTexts")})
                    if capture_info.get("browserBuild"):
                        run = run_view(run_id)
                        run.pop("variants", None)
                        run["browserBuild"] = capture_info["browserBuild"]
                        put("runs", None, {"id": run_id, "config_id": run["configId"], "project_id": run["projectId"],
                                           "created_at": run["createdAt"], "payload": json.dumps(run)})
                update_variant(run_id, width, status="compare")
                result = compare_images(reference, actual, diff, crop, item["exclusions"])
                display_reference = folder / (prefix + "-figma-crop.png")
                with Image.open(reference) as source:
                    source.crop((crop["x"], crop["y"], crop["x"] + crop["width"],
                                 crop["y"] + crop["height"])).save(display_reference)
                findings = []
                frame = find_node(roots[width], item["nodeId"])
                text_nodes = figma_text_nodes(frame, crop)
                collect_measurements = os.getenv("REVIEW_COLLECT_MEASUREMENTS") == "1"
                measurement_nodes = figma_measurement_nodes(frame, crop) if collect_measurements else {}
                manual_bindings = item.get("bindings") or []
                measurements = (measurement_pairs(measurement_nodes, manual_bindings,
                                                  (capture_info or {}).get("domMeasurements") or {})
                                if collect_measurements else [])
                text_comparisons = compare_text_bindings(text_nodes, manual_bindings,
                                                         (capture_info or {}).get("domText") or {})
                manually_bound = {binding["nodeId"] for binding in manual_bindings}
                text_comparisons += auto_text_comparisons(
                    {key: value for key, value in text_nodes.items() if key not in manually_bound},
                    (capture_info or {}).get("domAutoTexts") or [], result["size"])
                text_error_count = 0
                for index, comparison in enumerate(text_comparisons):
                    errors = text_style_errors(comparison)
                    region = text_error_region(comparison, result["size"]) if errors else None
                    if not region or mostly_covered(region, item["exclusions"]):
                        continue
                    finding = {"id": uuid.uuid4().hex, "runId": run_id, "width": width,
                               "type": "text", "title": "Ошибка текста: " + ", ".join(errors),
                               "basis": comparison["figma"]["text"], "status": "new",
                               "textComparisonIndex": index, "region": region}
                    put("findings", None, {"id": finding["id"], "run_id": run_id,
                                           "width": width, "payload": json.dumps(finding)})
                    findings.append(finding)
                    text_error_count += 1
                geometry, unmatched = compare_bound_geometry(frame, item.get("bindings") or [],
                                                             (capture_info or {}).get("domGeometry") or {}, crop)
                geometry = [measured for measured in geometry
                            if not mostly_covered(measured["region"], item["exclusions"])]
                for measured in geometry[:max(0, 100 - len(findings))]:
                    finding = {"id": uuid.uuid4().hex, "runId": run_id, "width": width,
                               "status": "new", **measured}
                    put("findings", None, {"id": finding["id"], "run_id": run_id,
                                           "width": width, "payload": json.dumps(finding)})
                    findings.append(finding)
                text_regions = [finding["region"] for finding in findings if finding["type"] == "text"]
                visual_regions = [region for region in result["regions"]
                                  if not mostly_covered(region, [measured["region"] for measured in geometry])
                                  and not visual_duplicates_text(region, text_regions)]
                for region in visual_regions[:max(0, 100 - len(findings))]:
                    large = region.get("largeMismatch", False)
                    finding = {"id": uuid.uuid4().hex, "runId": run_id, "width": width,
                               "type": "visual", "title": ("Масштабное визуальное расхождение — проверьте снимки"
                                                           if large else "Визуальное отличие — требует проверки"),
                               "basis": ("Изменено %s пикселей; проверьте состояние страницы и область сравнения"
                                         if large else "Изменено %s пикселей в области; причина не определена") % region["changedPixels"],
                               "status": "new", "region": region}
                    put("findings", None, {"id": finding["id"], "run_id": run_id,
                                           "width": width, "payload": json.dumps(finding)})
                    findings.append(finding)
                render_diff_overlay(diff, result["size"], [finding["region"] for finding in findings])
                path = "/artifacts/%s/%s" % (run_id, prefix)
                measurement_fields = ({"measurementNodes": measurement_nodes, "measurements": measurements}
                                      if collect_measurements else {})
                update_variant(run_id, width, status="ready", findingsCount=len(findings),
                               unmatchedBindings=unmatched,
                               figmaTextNodes=text_nodes,
                               **measurement_fields,
                               figmaVersion=versions[width],
                               textComparisons=text_comparisons,
                               omittedFindings=max(0, text_error_count + len(geometry) + len(visual_regions) - len(findings)),
                               referenceUrl=path + "-figma-crop.png", actualUrl=path + "-actual.png",
                               diffUrl=path + "-diff.png", crop=crop,
                               figmaOriginalSize=result["figmaOriginalSize"], size=result["size"])
            except Exception as exc:
                stage = variant_view(run_id, width)["status"]
                error_image = folder / (str(width) + "-error.png")
                update_variant(run_id, width, status="error", errorStage=stage, error=str(exc),
                               finalUrl=getattr(exc, "final_url", None),
                               errorScreenshotUrl=("/artifacts/%s/%s-error.png" % (run_id, width)) if error_image.is_file() else None)
    except Exception as exc:
        for width in TARGET_WIDTHS:
            variant = variant_view(run_id, width)
            if variant["status"] in ("pending", "reference", "capture", "compare"):
                update_variant(run_id, width, status="error", errorStage="reference" if variant["status"] == "pending" else variant["status"],
                               error=str(exc))
    finally:
        run = run_view(run_id)
        run.pop("variants", None)
        run["status"] = "complete"
        put("runs", None, {"id": run_id, "config_id": run["configId"], "project_id": run["projectId"],
                           "created_at": run["createdAt"], "payload": json.dumps(run)})


class Handler(BaseHTTPRequestHandler):
    def guest_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        return cookie["review_guest"].value if "review_guest" in cookie else None

    def current_user(self):
        token = self.guest_token() or ""
        guest_id, separator, signature = token.partition(".")
        key = access.auth_key(DATA)
        valid_id = separator and len(guest_id) == 32 and all(c in "0123456789abcdef" for c in guest_id)
        expected = hmac.new(key, guest_id.encode(), hashlib.sha256).hexdigest() if valid_id else ""
        if not (valid_id and hmac.compare_digest(signature, expected)):
            guest_id = secrets.token_hex(16)
            signature = hmac.new(key, guest_id.encode(), hashlib.sha256).hexdigest()
            secure = "; Secure" if os.getenv("REVIEW_COOKIE_SECURE") == "1" else ""
            self.pending_cookie = ("review_guest=%s.%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000%s" %
                                   (guest_id, signature, secure))
        return {"id": guest_id, "name": "Гость"}

    def require_project(self, project_id):
        with connect() as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise AccessDenied("Проект не найден", 404)

    def require_figma_file(self, project_id, figma_url):
        self.require_project(project_id)
        parse_figma_url(figma_url)

    def require_target_host(self, url):
        validate_target_url(url)

    def owned_browser_session(self, session_id):
        with AUTH_LOCK:
            session = AUTH_SESSIONS.get(session_id)
            if not session:
                raise ValueError("Сеанс входа не найден")
            if session["userId"] != self.user["id"]:
                raise AccessDenied("Нет доступа к сеансу входа")
            return session

    def respond(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if getattr(self, "pending_cookie", None):
            self.send_header("Set-Cookie", self.pending_cookie)
            self.pending_cookie = None
        self.end_headers()
        self.wfile.write(body)

    def input(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size > 1024 * 1024:
            raise ValueError("Запрос слишком большой")
        return json.loads(self.rfile.read(size) or b"{}")

    def serve_file(self, path):
        path = path.resolve()
        if not path.is_file():
            self.respond(404, {"error": "Файл не найден"})
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(str(path))[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store" if path.suffix in (".html", ".css", ".js") else "private, max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, method):
        path = urllib.parse.urlparse(self.path).path
        parts = path.strip("/").split("/")
        if method == "GET" and path == "/api/projects":
            with connect() as db:
                projects = [{**dict(row), "role": "open"} for row in db.execute(
                    "SELECT id, name FROM projects ORDER BY name")]
            return self.respond(200, {"projects": projects})
        if method == "GET" and path in ("/", "/index.html") or method == "GET" and len(parts) == 2 and parts[0] == "runs":
            return self.serve_file(ROOT / "web" / "index.html")
        if method == "GET" and path in ("/core.js", "/setup.js", "/report.js", "/measurements.js", "/app.js", "/style.css"):
            return self.serve_file(ROOT / "web" / path[1:])
        if method == "GET" and len(parts) == 2 and parts[0] == "assets":
            return self.serve_file(ROOT / "web" / "assets" / parts[1])
        if method == "GET" and len(parts) == 3 and parts[0] == "artifacts" and len(parts[1]) == 32:
            if not all(character in "0123456789abcdef" for character in parts[1]):
                raise ValueError("Недопустимый ID")
            row = get("runs", "id=?", (parts[1],))
            if not row:
                raise ValueError("Прогон не найден")
            self.require_project(row["project_id"])
            return self.serve_file(DATA / "artifacts" / parts[1] / parts[2])
        if method == "POST" and path == "/api/review-uploads":
            project_id = self.headers.get("X-Review-Project", "default")
            self.require_project(project_id)
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Content-Type") != "image/png" or not 0 < size <= 30 * 1024 * 1024:
                raise ValueError("Загрузите PNG размером до 30 МБ")
            upload_id = uuid.uuid4().hex
            directory = DATA / "uploads"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            destination = directory / (upload_id + ".png")
            try:
                destination.write_bytes(self.rfile.read(size))
                from PIL import Image
                with Image.open(destination) as image:
                    if image.format != "PNG" or not 200 <= image.width <= 4000 or not 1 <= image.height <= 12000:
                        raise ValueError("Нужен PNG снимок экрана шириной 200–4000 px")
                    image.verify()
                destination.chmod(0o600)
                put("review_uploads", None, {"id": upload_id, "project_id": project_id,
                                              "created_at": time.time(), "path": str(destination)})
                return self.respond(201, {"id": upload_id})
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        if method == "POST" and path == "/api/review-configs/resolve":
            payload = self.input()
            self.require_figma_file(payload.get("projectId") or "default", payload.get("figmaUrl", ""))
            return self.respond(200, resolve(payload.get("figmaUrl", "")))
        if method == "POST" and path == "/api/browser-sessions":
            url = self.input().get("targetUrl", "")
            self.require_target_host(url)
            return self.respond(202, start_browser_login(url, self.user["id"]))
        if len(parts) == 4 and parts[:2] == ["api", "browser-sessions"] and parts[3] == "frame" and method == "GET":
            session = self.owned_browser_session(parts[2])
            frame = session["frame"]
            if frame is None:
                return self.respond(202, {"status": session["status"]})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(frame)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(frame)
            return
        if len(parts) == 4 and parts[:2] == ["api", "browser-sessions"] and parts[3] == "actions" and method == "POST":
            session = self.owned_browser_session(parts[2])
            if session["status"] != "waiting":
                raise ValueError("Сеанс входа уже завершён")
            action = self.input()
            kind = action.get("action")
            if kind == "click":
                x, y = action.get("x"), action.get("y")
                if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y)) or not (0 <= x < 1440 and 0 <= y < 900):
                    raise ValueError("Некорректные координаты клика")
                action = {"action": kind, "x": x, "y": y}
            elif kind == "type":
                value = action.get("text")
                if not isinstance(value, str) or len(value) > 500:
                    raise ValueError("Некорректный ввод")
                action = {"action": kind, "text": value}
            elif kind == "key":
                if action.get("key") not in ("Tab", "Shift+Tab", "Enter", "Backspace", "Delete", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "ControlOrMeta+A"):
                    raise ValueError("Недопустимая клавиша")
                action = {"action": kind, "key": action["key"]}
            elif kind == "scroll":
                value = action.get("deltaY")
                if not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 1000:
                    raise ValueError("Некорректная прокрутка")
                action = {"action": kind, "deltaY": value}
            elif kind == "navigate":
                action = {"action": kind}
            else:
                raise ValueError("Недопустимое действие")
            if session["actions"].qsize() > 20:
                raise AccessDenied("Слишком много действий", 429)
            session["actions"].put(action)
            return self.respond(202, {"ok": True})
        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "browser-sessions"]:
            session = self.owned_browser_session(parts[2])
            return self.respond(200, {"status": session["status"], "message": session["message"]})
        if method == "POST" and path == "/api/review-configs":
            payload = self.input()
            self.require_project(payload.get("projectId") or "default")
            return self.respond(201, save_config(payload))
        if method == "GET" and path == "/api/review-runs":
            visible = []
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cursor = query.get("before", [None])[0]
            cursor_time = None
            if cursor:
                cursor_row = get("runs", "id=?", (cursor,))
                if not cursor_row:
                    raise ValueError("Некорректный курсор")
                self.require_project(cursor_row["project_id"])
                cursor_time = cursor_row["created_at"]
            with LOCK, connect() as db:
                recent = db.execute("""SELECT runs.id, runs.project_id, runs.created_at, runs.payload,
                    review_items.title, review_items.folder_id, review_items.deleted
                    FROM runs LEFT JOIN review_items ON review_items.run_id=runs.id
                    WHERE COALESCE(review_items.deleted, 0)=0
                      AND (? IS NULL OR runs.created_at < ? OR (runs.created_at=? AND runs.id < ?))
                    ORDER BY runs.created_at DESC, runs.id DESC LIMIT 101""",
                    (cursor_time, cursor_time, cursor_time, cursor)).fetchall()
            has_more = len(recent) > 100
            for row in recent[:100]:
                run = json.loads(row["payload"])
                snapshot = run.get("configSnapshot") or {}
                figma_url = snapshot.get("figmaUrl") or ""
                first_variant = next((item for item in (snapshot.get("variants") or {}).values() if item), {})
                source_node = snapshot.get("containerNodeId") or first_variant.get("containerNodeId") or first_variant.get("nodeId")
                visible.append({"id": row["id"], "projectId": row["project_id"],
                                "folderId": row["folder_id"], "createdAt": row["created_at"],
                                "title": row["title"] or snapshot.get("title") or
                                         ("Проверка " + (source_node or figma_url.split("node-id=")[-1]))})
            return self.respond(200, {"runs": visible, "nextCursor": visible[-1]["id"] if has_more else None})
        if method == "GET" and path == "/api/review-folders":
            with LOCK, connect() as db:
                folders = db.execute("SELECT * FROM review_folders ORDER BY created_at").fetchall()
            result = []
            for folder in folders:
                try:
                    self.require_project(folder["project_id"])
                except AccessDenied:
                    continue
                result.append({"id":folder["id"], "name":folder["name"], "projectId":folder["project_id"]})
            return self.respond(200, {"folders":result})
        if method == "POST" and path == "/api/review-folders":
            payload = self.input()
            project_id = payload.get("projectId") or "default"
            self.require_project(project_id)
            name = str(payload.get("name") or "").strip()
            if not name or len(name) > 100:
                raise ValueError("Укажите название папки до 100 символов")
            folder = {"id":uuid.uuid4().hex, "projectId":project_id, "name":name}
            put("review_folders", None, {"id":folder["id"], "project_id":project_id,
                                        "name":name, "created_at":time.time()})
            return self.respond(201, folder)
        if len(parts) == 3 and parts[:2] == ["api", "review-folders"]:
            folder = get("review_folders", "id=?", (parts[2],))
            if not folder:
                raise ValueError("Папка не найдена")
            self.require_project(folder["project_id"])
            if method == "PATCH":
                name = str(self.input().get("name") or "").strip()
                if not name or len(name) > 100:
                    raise ValueError("Укажите название папки до 100 символов")
                with LOCK, connect() as db:
                    db.execute("UPDATE review_folders SET name=? WHERE id=?", (name, folder["id"]))
                return self.respond(200, {"id":folder["id"], "name":name})
            if method == "DELETE":
                with LOCK, connect() as db:
                    db.execute("UPDATE review_items SET folder_id=NULL WHERE folder_id=?", (folder["id"],))
                    db.execute("DELETE FROM review_folders WHERE id=?", (folder["id"],))
                return self.respond(200, {"ok":True})
        if method == "PATCH" and len(parts) == 4 and parts[:2] == ["api", "review-runs"] and parts[3] == "metadata":
            run = get("runs", "id=?", (parts[2],))
            if not run:
                raise ValueError("Прогон не найден")
            self.require_project(run["project_id"])
            data = self.input()
            previous = get("review_items", "run_id=?", (parts[2],)) or {}
            title = previous.get("title")
            folder_id = previous.get("folder_id")
            deleted = previous.get("deleted", 0)
            if "title" in data:
                title = str(data["title"]).strip()
                if not title or len(title) > 100:
                    raise ValueError("Укажите название до 100 символов")
            if "folderId" in data:
                folder_id = data["folderId"]
                if folder_id is not None:
                    folder = get("review_folders", "id=?", (folder_id,))
                    if not folder or folder["project_id"] != run["project_id"]:
                        raise ValueError("Папка не найдена в проекте")
            if "deleted" in data:
                if data["deleted"] is not True:
                    raise ValueError("Некорректное действие")
                deleted = 1
            put("review_items", None, {"run_id":parts[2], "title":title,
                                        "folder_id":folder_id, "deleted":deleted})
            return self.respond(200, {"ok":True})
        if len(parts) == 3 and parts[:2] == ["api", "review-configs"]:
            if method == "GET":
                row = get("configs", "id=?", (parts[2],))
                if not row:
                    raise ValueError("Конфигурация не найдена")
                self.require_project(row["project_id"])
                return self.respond(200, {"id": parts[2], **json.loads(row["payload"])})
            if method == "PATCH":
                row = get("configs", "id=?", (parts[2],))
                if not row:
                    raise ValueError("Конфигурация не найдена")
                self.require_project(row["project_id"])
                payload = self.input()
                payload["projectId"] = row["project_id"]
                self.require_project(row["project_id"])
                return self.respond(200, save_config(payload, parts[2]))
        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "review-configs"] and parts[3] == "runs":
            row = get("configs", "id=?", (parts[2],))
            if not row:
                raise ValueError("Конфигурация не найдена")
            self.require_project(row["project_id"])
            return self.respond(201, create_run(parts[2], self.user["id"], self.input().get("widths")))
        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "review-runs"]:
            row = get("runs", "id=?", (parts[2],))
            if not row:
                raise ValueError("Прогон не найден")
            self.require_project(row["project_id"])
            return self.respond(200, run_view(parts[2]))
        if method == "GET" and len(parts) == 5 and parts[:2] == ["api", "review-runs"] and parts[3] == "variants":
            row = get("runs", "id=?", (parts[2],))
            if not row:
                raise ValueError("Прогон не найден")
            self.require_project(row["project_id"])
            return self.respond(200, variant_view(parts[2], int(parts[4])))
        if method == "PATCH" and len(parts) == 5 and parts[:2] == ["api", "review-runs"] and parts[3] == "findings":
            run_row = get("runs", "id=?", (parts[2],))
            if not run_row:
                raise ValueError("Прогон не найден")
            self.require_project(run_row["project_id"])
            row = get("findings", "id=? AND run_id=?", (parts[4], parts[2]))
            if not row:
                raise ValueError("Замечание не найдено")
            status = self.input().get("status")
            if status not in ("new", "defect", "accepted"):
                raise ValueError("Некорректный статус")
            finding = json.loads(row["payload"])
            finding["status"] = status
            put("findings", None, {"id": finding["id"], "run_id": finding["runId"],
                                   "width": finding["width"], "payload": json.dumps(finding)})
            return self.respond(200, finding)
        self.respond(404, {"error": "Маршрут не найден"})

    def do_GET(self):
        self.safe_dispatch("GET")

    def do_POST(self):
        self.safe_dispatch("POST")

    def do_PATCH(self):
        self.safe_dispatch("PATCH")

    def safe_dispatch(self, method):
        try:
            path = urllib.parse.urlparse(self.path).path
            if method in ("POST", "PATCH") and path.startswith("/api/"):
                content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                expected_type = "image/png" if method == "POST" and path == "/api/review-uploads" else "application/json"
                if content_type != expected_type:
                    raise ValueError("Нужен Content-Type: %s" % expected_type)
                origin = self.headers.get("Origin")
                if origin:
                    public_origin = os.getenv("REVIEW_PUBLIC_ORIGIN", "").rstrip("/")
                    if (public_origin and origin != public_origin) or (not public_origin and
                            urllib.parse.urlparse(origin).netloc != self.headers.get("Host")):
                        raise AccessDenied("Недопустимый источник запроса")
            if path.startswith("/api/") or path.startswith("/artifacts/"):
                self.user = self.current_user()
            self.dispatch(method)
        except AccessDenied as exc:
            self.respond(exc.status, {"error": str(exc)})
        except ValueError as exc:
            self.respond(400, {"error": str(exc)})
        except Exception:
            error_id = uuid.uuid4().hex[:12]
            logging.exception("Unhandled request error %s", error_id)
            self.respond(500, {"error": "Внутренняя ошибка сервера", "errorId": error_id})


if __name__ == "__main__":
    load_local_env()
    setup()
    recover_interrupted_runs()
    cleanup_expired()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    if os.getenv("REVIEW_WORKER_EXTERNAL") != "1":
        threading.Thread(target=worker_loop, daemon=True).start()
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8765"))
    print("Design Review: http://%s:%s" % (host, port), flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
