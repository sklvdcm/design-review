import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from io import BytesIO
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server


class QuietHandler(server.Handler):
    def log_message(self, *args):
        pass


class HttpAccessTests(unittest.TestCase):
    def test_history_survives_server_restart_without_login(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            run_id = "a" * 32
            server.put("runs", None, {"id": run_id, "config_id": "saved", "project_id": "default",
                                      "created_at": 1, "payload": json.dumps({"configSnapshot": {"title": "Сохранённая проверка"}})})

            def read_history(cookie=None):
                http = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    headers = {"Cookie": cookie} if cookie else {}
                    request = urllib.request.Request("http://127.0.0.1:%s/api/review-runs" % http.server_port,
                                                     headers=headers)
                    with urllib.request.urlopen(request) as response:
                        return json.load(response), response.headers.get("Set-Cookie")
                finally:
                    http.shutdown()
                    http.server_close()
                    thread.join(timeout=3)

            before, guest_cookie = read_history()
            self.assertEqual(before["runs"][0]["id"], run_id)
            server.setup()
            after, renewed = read_history(guest_cookie.split(";", 1)[0])
            self.assertEqual(after["runs"][0]["id"], run_id)
            self.assertIsNone(renewed)
            new_browser, _ = read_history()
            self.assertEqual(new_browser["runs"][0]["id"], run_id)

    def test_png_upload_passes_content_type_gate(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/review-uploads"
        handler.headers = {"Content-Type": "image/png"}
        handler.current_user = lambda: {"id": "tester"}
        calls = []
        handler.dispatch = lambda method: calls.append(method)
        handler.respond = lambda status, body: calls.append((status, body))

        handler.safe_dispatch("POST")
        self.assertEqual(calls, ["POST"])

        handler.headers = {"Content-Type": "application/json"}
        handler.safe_dispatch("POST")
        self.assertEqual(calls[-1][0], 400)

    def test_open_projects_and_guest_session_without_login(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            with server.connect() as db:
                db.execute("INSERT INTO projects (id, name, created_at, retention_days) VALUES (?, ?, ?, ?)",
                           ("other", "Other", 0, 30))
            http = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            base = "http://127.0.0.1:%s" % http.server_port
            def request(path, payload=None, cookie=None):
                body = json.dumps(payload).encode() if payload is not None else None
                headers = {"Content-Type": "application/json"}
                if cookie:
                    headers["Cookie"] = cookie
                return urllib.request.urlopen(urllib.request.Request(base + path, data=body, headers=headers))
            try:
                with request("/api/projects") as response:
                    cookie = response.headers["Set-Cookie"].split(";", 1)[0]
                    self.assertEqual({project["id"] for project in json.load(response)["projects"]},
                                     {"default", "other"})
                self.assertTrue(cookie.startswith("review_guest="))
                with request("/api/projects", cookie=cookie) as response:
                    self.assertIsNone(response.headers.get("Set-Cookie"))
                    self.assertEqual(len(json.load(response)["projects"]), 2)
                figma_url = "https://www.figma.com/design/AnotherFile123/Test?node-id=1-2"
                with patch.object(server, "resolve", return_value={"fileKey": "AnotherFile123", "variants": {}}) as resolve:
                    with request("/api/review-configs/resolve", {"projectId": "other", "figmaUrl": figma_url}) as response:
                        self.assertEqual(response.status, 200)
                    resolve.assert_called_once_with(figma_url)
                with request("/api/review-folders", {"projectId": "other", "name": "История"}) as response:
                    self.assertEqual(response.status, 201)
                    new_folder = json.load(response)
                with request("/api/review-folders") as response:
                    self.assertIn(new_folder["id"], [folder["id"] for folder in json.load(response)["folders"]])
                from PIL import Image
                image_bytes = BytesIO()
                Image.new("RGB", (200, 100), "white").save(image_bytes, format="PNG")
                upload_request = urllib.request.Request(base + "/api/review-uploads", data=image_bytes.getvalue(),
                    headers={"Content-Type": "image/png"})
                with urllib.request.urlopen(upload_request) as response:
                    self.assertEqual(response.status, 201)
                    self.assertTrue(json.load(response)["id"])
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    request("/api/auth/login", {"code": "unused"})
                self.assertEqual(denied.exception.code, 404)
                with request("/api/projects", cookie="review_guest=forged") as response:
                    self.assertTrue(response.headers["Set-Cookie"].startswith("review_guest="))
            finally:
                http.shutdown()
                http.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
