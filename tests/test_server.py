import json
import os
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server


class RunTests(unittest.TestCase):
    def test_resumed_run_uses_version_from_ready_size(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            config = server.save_config({
                "figmaUrl": "https://www.figma.com/design/example/Screen?node-id=1-1",
                "targetUrl": "https://example.com", "variants": {
                    "1440": {"nodeId": "2:1440"}, "393": {"nodeId": "2:393"}}})
            run = server.create_run(config["id"])
            server.update_variant(run["id"], 1440, status="ready", figmaVersion="v1")
            calls = []
            def fake_figma(path, params):
                calls.append((path, params))
                if path.endswith("/nodes"):
                    return {"nodes": {"1:1": {"document": {"children": [{
                        "id": "2:393", "type": "FRAME", "absoluteBoundingBox": {"width": 393}}]}}}}
                if path.startswith("/images/"):
                    return {"images": {"2:393": "https://example.com/image.png"}}
                return {"version": "v2"}
            with patch.object(server, "figma_get", side_effect=fake_figma), \
                    patch.object(server, "download_image", side_effect=ValueError("offline")):
                server.process_run(run["id"], config)
            self.assertFalse(any(path == "/files/example" for path, _ in calls))
            self.assertTrue(all(params.get("version") == "v1" for _, params in calls))
            result = server.run_view(run["id"])
            self.assertEqual(result["variants"]["1440"]["status"], "ready")
            self.assertEqual(result["figmaVersion"], "v1")

    def test_parallel_workers_claim_each_run_once(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            config = server.save_config({"variants": {"1440": {
                "figmaUrl": "https://www.figma.com/design/example/Screen?node-id=1-1",
                "nodeId": "1:1", "targetUrl": "https://example.com"}}})
            ids = {server.create_run(config["id"])["id"] for _ in range(24)}
            def claim(worker):
                claimed = []
                while True:
                    run_id = server.claim_run_job(str(worker))
                    if not run_id:
                        return claimed
                    claimed.append(run_id)
            with ThreadPoolExecutor(max_workers=4) as pool:
                found = [run_id for batch in pool.map(claim, range(4)) for run_id in batch]
            self.assertEqual(len(found), 24)
            self.assertEqual(set(found), ids)

    def test_legacy_schema_migration_preserves_existing_run(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            with sqlite3.connect(str(server.DB)) as db:
                db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, config_id TEXT NOT NULL, created_at REAL NOT NULL, payload TEXT NOT NULL)")
                db.execute("INSERT INTO runs VALUES (?, ?, ?, ?)",
                           ("a" * 32, "old", 1, json.dumps({"status": "complete"})))
            server.setup()
            with server.connect() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(server.get("runs", "id=?", ("a" * 32,))["project_id"], "default")
            self.assertIsNotNone(server.get("runs", "id=?", ("a" * 32,)))

    def test_worker_reclaims_stale_job_and_preserves_ready_result(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            config = server.save_config({"variants": {"1440": {
                "figmaUrl": "https://www.figma.com/design/example/Screen?node-id=1-1",
                "nodeId": "1:1", "targetUrl": "https://example.com"}}})
            run = server.create_run(config["id"])
            run_id = run["id"]
            server.update_variant(run_id, 1440, status="capture")
            server.update_variant(run_id, 393, status="ready", findingsCount=1)
            with server.connect() as db:
                db.execute("UPDATE run_jobs SET state='running', worker_id='dead', claimed_at=? WHERE run_id=?",
                           (time.time() - 600, run_id))
            stop = threading.Event()
            def finish(run_id_arg, snapshot):
                self.assertEqual(run_id_arg, run_id)
                self.assertEqual(server.variant_view(run_id, 1440)["status"], "pending")
                self.assertEqual(server.variant_view(run_id, 393)["status"], "ready")
                server.update_variant(run_id, 1440, status="ready")
                stop.set()
            with patch.object(server, "process_run", side_effect=finish):
                server.worker_loop(stop, poll_seconds=0.01)
            self.assertEqual(server.get("run_jobs", "run_id=?", (run_id,))["state"], "complete")
            self.assertEqual(server.variant_view(run_id, 1440)["status"], "ready")
            self.assertEqual(server.variant_view(run_id, 393)["findingsCount"], 1)

    def test_interrupted_run_requeues_only_unfinished_size(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            run_id = "a" * 32
            server.put("runs", None, {"id": run_id, "config_id": "config", "project_id": "default",
                                      "created_at": 1, "payload": json.dumps({"status": "running"})})
            server.put_variant(run_id, 1440, {"width": 1440, "status": "ready", "findingsCount": 1})
            server.put_variant(run_id, 393, {"width": 393, "status": "capture"})
            server.recover_interrupted_runs()
            self.assertEqual(server.get("run_jobs", "run_id=?", (run_id,))["state"], "queued")
            self.assertEqual(server.claim_run_job("worker"), run_id)
            server.prepare_run_job(run_id)
            result = server.run_view(run_id)
            self.assertEqual(result["status"], "running")
            self.assertEqual(result["variants"]["1440"]["status"], "ready")
            self.assertEqual(result["variants"]["393"]["status"], "pending")

    def test_cleanup_keeps_referenced_upload_and_removes_unused_upload(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            upload_dir = Path(folder) / "uploads"
            upload_dir.mkdir()
            for upload_id in ("a" * 32, "b" * 32):
                path = upload_dir / (upload_id + ".png")
                path.write_bytes(b"png")
                server.put("review_uploads", None, {"id": upload_id, "project_id": "default",
                                                    "created_at": time.time() - 32 * 86400, "path": str(path)})
            config = server.save_config({"variants": {"1440": {
                "figmaUrl": "https://www.figma.com/design/example/Screen?node-id=1-1",
                "nodeId": "1:1", "screenshotId": "a" * 32}}})
            server.cleanup_expired()
            self.assertIsNotNone(server.get("review_uploads", "id=?", ("a" * 32,)))
            self.assertIsNone(server.get("review_uploads", "id=?", ("b" * 32,)))
            self.assertTrue((upload_dir / ("a" * 32 + ".png")).exists())
            self.assertFalse((upload_dir / ("b" * 32 + ".png")).exists())
            rerun = server.create_run(config["id"])
            self.assertEqual(rerun["configSnapshot"]["variants"]["1440"]["screenshotId"], "a" * 32)

    def test_malformed_variant_returns_validation_error(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            for variant in ("invalid", {"nodeId": "1:2", "viewportWidth": True}):
                with self.assertRaises(ValueError):
                    server.validate_config({"variants": {"1440": variant}})

    def test_recent_runs_include_all_projects_without_login(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            for index, project in enumerate(("default", "private")):
                server.put("runs", None, {"id": str(index) * 32, "config_id": "config",
                           "project_id": project, "created_at": index,
                           "payload": json.dumps({"configSnapshot": {"containerNodeId": "1:2"}})})
            handler = object.__new__(server.Handler)
            handler.path = "/api/review-runs"
            handler.user = {"id": "tester"}
            handler.respond = lambda status, body: (status, body)
            status, body = handler.dispatch("GET")
            self.assertEqual(status, 200)
            self.assertEqual([run["id"] for run in body["runs"]], ["1" * 32, "0" * 32])

    def test_run_list_filters_before_limit_and_pages(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            with server.connect() as db:
                db.execute("INSERT INTO projects (id, name, created_at, retention_days) VALUES (?, ?, ?, ?)",
                           ("private", "Another project", 0, 30))
            for index in range(205):
                project = "default" if index < 105 else "private"
                server.put("runs", None, {"id": "%032x" % index, "config_id": "config",
                                          "project_id": project, "created_at": index,
                                          "payload": json.dumps({"configSnapshot": {"title": str(index)}})})
            handler = object.__new__(server.Handler)
            handler.user = {"id": "tester"}
            handler.respond = lambda status, body: (status, body)
            handler.path = "/api/review-runs"
            _, first = handler.dispatch("GET")
            self.assertEqual(len(first["runs"]), 100)
            self.assertIsNotNone(first["nextCursor"])
            handler.path = "/api/review-runs?before=" + first["nextCursor"]
            _, second = handler.dispatch("GET")
            self.assertEqual(len(second["runs"]), 100)
            self.assertIsNotNone(second["nextCursor"])
            self.assertFalse(set(run["id"] for run in first["runs"]) &
                             set(run["id"] for run in second["runs"]))
            handler.path = "/api/review-runs?before=" + second["nextCursor"]
            _, third = handler.dispatch("GET")
            self.assertEqual(len(third["runs"]), 5)
            self.assertIsNone(third["nextCursor"])

    def test_folder_and_run_metadata_are_project_scoped(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            server.put("runs", None, {"id": "a" * 32, "config_id": "config", "project_id": "default",
                                      "created_at": 1, "payload": json.dumps({})})
            server.put("review_folders", None, {"id": "b" * 32, "project_id": "private",
                                                "name": "Чужая папка", "created_at": 1})
            handler = object.__new__(server.Handler)
            handler.path = "/api/review-runs/" + "a" * 32 + "/metadata"
            handler.user = {"id": "tester"}
            handler.require_project = lambda project: None
            handler.respond = lambda status, body: (status, body)
            handler.input = lambda: {"folderId": "b" * 32}
            with self.assertRaisesRegex(ValueError, "Папка не найдена"):
                handler.dispatch("PATCH")
            handler.input = lambda: {"title": "Новый заголовок"}
            self.assertEqual(handler.dispatch("PATCH")[0], 200)
            self.assertEqual(server.get("review_items", "run_id=?", ("a" * 32,))["title"], "Новый заголовок")

    def test_figma_cache_uses_version_and_node(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)):
            calls = []
            def fake_download(url, destination):
                calls.append(url)
                destination.write_bytes(b"png")
            with patch.object(server, "download_image", side_effect=fake_download):
                server.cached_figma_image("https://example.com/one", Path(folder) / "one.png", "file", "1:2", "v1")
                server.cached_figma_image("https://example.com/two", Path(folder) / "two.png", "file", "1:2", "v1")
                server.cached_figma_image("https://example.com/three", Path(folder) / "three.png", "file", "1:2", "v2")
            self.assertEqual(len(calls), 2)
            self.assertEqual((Path(folder) / "two.png").read_bytes(), b"png")

    def test_expired_artifacts_are_removed_but_history_remains(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            run_id = "a" * 32
            created = time.time() - 32 * 86400
            folder_path = Path(folder) / "artifacts" / run_id
            folder_path.mkdir(parents=True)
            (folder_path / "1440-actual.png").write_bytes(b"test")
            server.put("runs", None, {"id": run_id, "config_id": "config", "project_id": "default",
                                      "created_at": created, "payload": json.dumps({"id": run_id, "status": "complete"})})
            server.put_variant(run_id, 1440, {"width": 1440, "status": "ready",
                                              "actualUrl": "/artifacts/%s/1440-actual.png" % run_id})
            server.cleanup_expired()
            self.assertFalse(folder_path.exists())
            self.assertTrue(server.run_view(run_id)["artifactsExpired"])
            self.assertEqual(server.run_view(run_id)["variants"]["1440"]["status"], "expired")

    def test_run_keeps_ready_sizes_when_one_capture_fails(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"), \
                patch.object(server, "validate_target_url", side_effect=lambda url: url):
            server.setup()
            config = server.save_config({
                "figmaUrl": "https://www.figma.com/design/abc123/Test?node-id=1-1",
                "targetUrl": "http://localhost:8877/", "buildId": "test-build",
                "variants": {str(width): {"nodeId": "2:%s" % width, "viewportWidth": 200}
                             for width in (1440, 1024, 393)},
            })
            tree = {"children": [{"id": "2:%s" % width, "type": "FRAME",
                                  "absoluteBoundingBox": {"width": width, "height": 100}}
                                 for width in (1440, 1024, 393)]}

            figma_calls = []
            def fake_figma(path, params):
                figma_calls.append((path, params))
                if path.endswith("/nodes"):
                    return {"nodes": {"1:1": {"document": tree}}}
                if "/images/" in path:
                    return {"images": {"2:%s" % width: "https://example.com/%s" % width
                                       for width in (1440, 1024, 393)}}
                return {"version": "v1"}

            def fake_download(url, destination):
                Image.new("RGB", (200, 100), "white").save(destination, format="PNG")

            def fake_capture(url, destination, viewport_width, viewport_height, theme, locale,
                             scenario=None, build_id="", user_id=None, bindings=None, error_destination=None):
                if "1024" in str(destination):
                    Image.new("RGB", (200, 100), "white").save(error_destination)
                    raise server.CaptureFailure("Capture failed", "https://example.com/login")
                image = Image.new("RGB", (200, viewport_height), "white")
                if "393" in str(destination):
                    for y in range(20, 30):
                        for x in range(20, 30):
                            image.putpixel((x, y), (0, 0, 0))
                image.save(destination)
                return {"browserBuild": "test-chromium", "viewport": [viewport_width, viewport_height],
                        "deviceScaleFactor": 1, "theme": theme, "locale": locale}

            run = server.create_run(config["id"])
            self.assertEqual(server.get("run_jobs", "run_id=?", (run["id"],))["state"], "queued")
            with patch.object(server, "figma_get", side_effect=fake_figma), \
                    patch.object(server, "download_image", side_effect=fake_download), \
                    patch.object(server, "capture_page", side_effect=fake_capture):
                server.process_run(run["id"], config)
            result = server.run_view(run["id"])
            self.assertEqual(len([path for path, _ in figma_calls if path.startswith("/images/")]), 1)
            self.assertEqual(len([path for path, _ in figma_calls if path.endswith("/nodes")]), 1)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["figmaVersion"], "v1")
            self.assertEqual(result["browserBuild"], "test-chromium", result["variants"])
            self.assertEqual(result["variants"]["1440"]["status"], "ready")
            self.assertNotIn("measurementNodes", result["variants"]["1440"])
            self.assertEqual(result["variants"]["1440"]["captureParameters"]["viewport"], [200, 20])
            self.assertEqual(result["variants"]["1024"]["status"], "error")
            self.assertEqual(result["variants"]["1024"]["errorStage"], "capture")
            self.assertEqual(result["variants"]["1024"]["finalUrl"], "https://example.com/login")
            self.assertTrue(result["variants"]["1024"]["errorScreenshotUrl"].endswith("1024-error.png"))
            self.assertEqual(result["variants"]["393"]["status"], "ready")
            self.assertEqual(result["variants"]["1440"]["size"], [200, 20])
            self.assertEqual(result["variants"]["393"]["size"], [200, 46])
            self.assertTrue(server.variant_view(run["id"], 393)["findings"])

    def test_selected_size_reuses_saved_configuration(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            config = server.save_config({"variants": {
                "1440": {"figmaUrl": "https://www.figma.com/design/first/Screen?node-id=1-1",
                         "nodeId": "1:1", "targetUrl": "https://example.com/desktop"},
                "393": {"figmaUrl": "https://www.figma.com/design/second/Screen?node-id=2-2",
                        "nodeId": "2:2", "targetUrl": "https://example.com/mobile",
                        "scenario": [{"action": "click", "selector": "#open"}]},
            }})
            run = server.create_run(config["id"], selected_widths=[393])
            self.assertEqual(run["requestedWidths"], [393])
            self.assertIsNone(run["configSnapshot"]["variants"]["1440"])
            self.assertEqual(run["configSnapshot"]["variants"]["393"]["targetUrl"], "https://example.com/mobile")
            self.assertEqual(server.run_view(run["id"])["variants"]["1440"]["status"], "not_found")
            self.assertEqual(server.run_view(run["id"])["variants"]["393"]["status"], "pending")
            self.assertIsNotNone(server.get("configs", "id=?", (config["id"],)))

    def test_uploaded_screenshot_is_scoped_to_project(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            screenshot = Path(folder) / "upload.png"
            Image.new("RGB", (393, 746), "white").save(screenshot)
            server.put("review_uploads", None, {"id": "a" * 32, "project_id": "default",
                                                "path": str(screenshot), "created_at": time.time()})
            payload = {"variants": {"393": {
                "figmaUrl": "https://www.figma.com/design/example/Screen?node-id=2-2",
                "nodeId": "2:2", "screenshotId": "a" * 32}}}
            config = server.save_config(payload)
            self.assertIsNone(config["variants"]["393"]["targetUrl"])
            server.put("projects", None, {"id": "private", "name": "Private", "created_at": time.time()})
            with self.assertRaisesRegex(ValueError, "Снимок.*не найден"):
                server.save_config({**payload, "projectId": "private"})

    def test_uploaded_screenshot_completes_without_browser_capture(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            screenshot = Path(folder) / "upload.png"
            Image.new("RGB", (393, 746), "white").save(screenshot)
            server.put("review_uploads", None, {"id": "b" * 32, "project_id": "default",
                                                "path": str(screenshot), "created_at": time.time()})
            config = server.save_config({"variants": {"393": {
                "figmaUrl": "https://www.figma.com/design/example/Screen?node-id=2-2",
                "nodeId": "2:2", "screenshotId": "b" * 32, "crop": {"x": 0, "y": 54, "width": 393, "height": 746}}}})
            run = server.create_run(config["id"])
            frame = {"id": "2:2", "type": "FRAME", "absoluteBoundingBox": {"width": 393, "height": 800}}
            def fake_figma(path, params):
                if path.endswith("/nodes"):
                    return {"nodes": {"2:2": {"document": frame}}}
                if "/images/" in path:
                    return {"images": {"2:2": "https://example.com/image.png"}}
                return {"version": "v1"}
            def fake_download(url, destination):
                Image.new("RGB", (393, 800), "white").save(destination, format="PNG")
            with patch.object(server, "figma_get", side_effect=fake_figma), \
                    patch.object(server, "download_image", side_effect=fake_download), \
                    patch.object(server, "capture_page") as capture:
                server.process_run(run["id"], config)
            capture.assert_not_called()
            result = server.run_view(run["id"])["variants"]["393"]
            self.assertEqual(result["status"], "ready", result)
            self.assertEqual(result["captureParameters"]["source"], "upload")


class CaptureReadinessTests(unittest.TestCase):
    def test_capture_cache_requires_build_id(self):
        class StaticSite(BaseHTTPRequestHandler):
            visits = 0
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path == "/": StaticSite.visits += 1
                body = b"<main>Stable page</main>"
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
        http = ThreadingHTTPServer(("127.0.0.1", 0), StaticSite)
        thread = __import__("threading").Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                    patch.object(server, "validate_target_url", side_effect=lambda url: url), \
                    patch.object(server, "check_host_address", return_value=None):
                url = "http://localhost:%s/" % http.server_port
                first = server.capture_page(url, Path(folder) / "first.png", 200, 100, "light", "ru-RU", build_id="v1")
                second = server.capture_page(url, Path(folder) / "second.png", 200, 100, "light", "ru-RU", build_id="v1")
                self.assertNotIn("cacheHit", first)
                self.assertTrue(second["cacheHit"])
                self.assertEqual(StaticSite.visits, 1)
                server.capture_page(url, Path(folder) / "third.png", 200, 100, "light", "ru-RU")
                self.assertEqual(StaticSite.visits, 2)
        finally:
            http.shutdown(); http.server_close(); thread.join(timeout=3)

    def test_remote_browser_login_saves_user_scoped_session(self):
        class LoginSite(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path == "/protected" and "auth=1" not in self.headers.get("Cookie", ""):
                    self.send_response(302); self.send_header("Location", "/login"); self.end_headers(); return
                body = (b'<button style="position:absolute;left:0;top:0;width:100px;height:100px" '
                        b'onclick="document.cookie=\'auth=1;path=/\';location.href=\'/protected\'">Login</button>'
                        if self.path == "/login" else b"<main>Ready</main>")
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
        http = ThreadingHTTPServer(("127.0.0.1", 0), LoginSite)
        thread = __import__("threading").Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                    patch.object(server, "validate_target_url", side_effect=lambda url: url), \
                    patch.object(server, "check_host_address", return_value=None):
                url = "http://localhost:%s/protected" % http.server_port
                session = server.start_browser_login(url, "user-1")
                session_id = session["id"]
                deadline = time.monotonic() + 15
                while server.AUTH_SESSIONS[session_id]["frame"] is None and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertIsNotNone(server.AUTH_SESSIONS[session_id]["frame"])
                server.AUTH_SESSIONS[session_id]["actions"].put({"action": "click", "x": 50, "y": 50})
                while server.AUTH_SESSIONS[session_id]["status"] == "waiting" and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(server.AUTH_SESSIONS[session_id]["status"], "ready",
                                 server.AUTH_SESSIONS[session_id]["message"])
                self.assertTrue(server.auth_state_path(url, "user-1").is_file())
                self.assertFalse(server.auth_state_path(url, "user-2").is_file())
        finally:
            http.shutdown(); http.server_close(); thread.join(timeout=3)

    def test_scenario_sets_test_state_without_passwords(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('<input id="query"><button id="go" onclick="document.body.dataset.done=\'yes\'">OK</button>')
                server.apply_scenario(page, [{"action": "fill", "selector": "#query", "value": "test"},
                                             {"action": "click", "selector": "#go"}])
                self.assertEqual(page.locator("#query").input_value(), "test")
                self.assertEqual(page.locator("body").get_attribute("data-done"), "yes")
                page.set_content('<input type="password" id="field">')
                with self.assertRaisesRegex(ValueError, "пароль"):
                    server.apply_scenario(page, [{"action": "fill", "selector": "#field", "value": "secret"}])
            finally:
                browser.close()

    def test_authenticated_context_restores_session_storage(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        saved = {"storageState": {"cookies": [], "origins": []},
                 "sessionStorage": {"review-test": "signed-in"}}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = server.authenticated_context(browser, "https://example.com/protected", saved=saved)
                page = context.new_page()
                page.route("**/*", lambda route: route.fulfill(status=200, body="<html><body>OK</body></html>"))
                page.goto("https://example.com/protected")
                self.assertEqual(page.evaluate("sessionStorage.getItem('review-test')"), "signed-in")
                context.close()
            finally:
                browser.close()

    def test_waits_for_loading_overlay_to_disappear(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''<div id="overlay" class="loading" style="position:fixed;inset:0;background:rgba(0,0,0,.45)">
                    <span class="spinner">Загрузка</span></div>
                    <main>Готово</main><script>setTimeout(() => document.querySelector('#overlay').remove(), 350)</script>''')
                started = time.monotonic()
                server.wait_for_page_ready(page, page.url, timeout_ms=3000)
                self.assertGreaterEqual(time.monotonic() - started, 1.0)
            finally:
                browser.close()

    def test_never_captures_stuck_loading_screen(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('<div class="spinner">Загрузка</div>')
                with self.assertRaisesRegex(ValueError, "не завершила загрузку"):
                    server.wait_for_page_ready(page, page.url, timeout_ms=300)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
