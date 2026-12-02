"""Local browser path through setup, partial failure, and rerun."""

import json
import tempfile
import threading
import unittest
from io import BytesIO
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server


class QuietHandler(server.Handler):
    def log_message(self, *args):
        pass


class BrowserFlowTests(unittest.TestCase):
    def test_manual_png_upload_from_interface(self):
        from PIL import Image
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            frame = {"id": "2:393", "type": "FRAME",
                     "absoluteBoundingBox": {"width": 393, "height": 120}}
            def fake_figma(path, params):
                if path.endswith("/nodes"):
                    return {"nodes": {"1:1": {"document": {"children": [frame]}}}}
                if path.startswith("/images/"):
                    return {"images": {frame["id"]: "https://example.com/393"}}
                return {"version": "test-version"}
            def fake_download(url, destination):
                Image.new("RGB", (393, 120), "white").save(destination, format="PNG")
            def fake_resolve(url):
                return {"variants": {str(width): {"status": "ambiguous" if width == 393 else "not_found",
                        "candidates": [{"nodeId": frame["id"], "name": "Mobile", "width": 393},
                                       {"nodeId": "2:other", "name": "Other", "width": 393}] if width == 393 else [],
                        "selectedNodeId": None}
                        for width in server.TARGET_WIDTHS}}

            screenshot = BytesIO()
            Image.new("RGB", (393, 66), "white").save(screenshot, format="PNG")
            stop = threading.Event()
            http = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            http_thread = threading.Thread(target=http.serve_forever, daemon=True)
            worker_thread = threading.Thread(target=server.worker_loop, args=(stop, 0.02), daemon=True)
            with patch.object(server, "figma_get", side_effect=fake_figma), \
                    patch.object(server, "download_image", side_effect=fake_download), \
                    patch.object(server, "resolve", side_effect=fake_resolve), \
                    patch.object(server, "capture_page", side_effect=AssertionError("Browser capture was called")):
                http_thread.start()
                worker_thread.start()
                try:
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        page = browser.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto("http://127.0.0.1:%s/" % http.server_port)
                        page.locator("#newReviewBtn").click()
                        page.locator("#sizeModeToggle").click()
                        page.locator('[data-size="1440"]').click()
                        page.locator('[data-size="1024"]').click()
                        page.locator('.review-figma').fill("https://www.figma.com/design/example/Mobile?node-id=1-1")
                        page.locator('.review-file').set_input_files({"name": "screen.png", "mimeType": "image/png",
                                                                     "buffer": screenshot.getvalue()})
                        page.locator("#resolveBtn").click()
                        page.get_by_text("Для одного из размеров найдено несколько фреймов").wait_for()
                        page.locator('.review-node').select_option(frame["id"])
                        page.locator("#resolveBtn").click()
                        page.wait_for_url("**/runs/*")
                        page.get_by_text("Замечаний нет.").wait_for(timeout=15000)
                        run_id = page.url.rsplit("/", 1)[-1]
                        self.assertEqual(server.run_view(run_id)["variants"]["393"]["status"], "ready")
                        self.assertEqual(server.variant_view(run_id, 393)["captureParameters"]["source"], "upload")
                        with server.connect() as db:
                            self.assertEqual(db.execute("SELECT count(*) FROM review_uploads").fetchone()[0], 1)
                        self.assertFalse(errors, errors)
                        browser.close()
                finally:
                    stop.set()
                    http.shutdown()
                    http.server_close()
                    worker_thread.join(timeout=3)
                    http_thread.join(timeout=3)

    def test_create_partial_failure_and_rerun(self):
        from PIL import Image
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DATA", Path(folder)), \
                patch.object(server, "DB", Path(folder) / "review.sqlite3"):
            server.setup()
            frames = {width: {"id": "2:%s" % width, "type": "FRAME",
                              "absoluteBoundingBox": {"width": width, "height": 120}}
                      for width in server.TARGET_WIDTHS}
            tree = {"children": list(frames.values())}

            def fake_figma(path, params):
                if path.endswith("/nodes"):
                    return {"nodes": {"1:1": {"document": tree}}}
                if path.startswith("/images/"):
                    return {"images": {frame["id"]: "https://example.com/%s" % width
                                       for width, frame in frames.items()}}
                return {"version": "test-version"}

            def fake_download(url, destination):
                width = int(url.rsplit("/", 1)[-1])
                Image.new("RGB", (width, 120), "white").save(destination, format="PNG")

            failures = {1024: 1}
            def fake_capture(url, destination, viewport_width, viewport_height, theme, locale,
                             scenario=None, build_id="", user_id=None, bindings=None, error_destination=None):
                if failures.get(viewport_width, 0):
                    failures[viewport_width] -= 1
                    raise server.CaptureFailure("Тестовый сбой захвата", url)
                image = Image.new("RGB", (viewport_width, viewport_height), "white")
                if viewport_width == 393:
                    for y in range(10, 30):
                        for x in range(10, 30):
                            image.putpixel((x, y), (0, 0, 0))
                image.save(destination)
                return {"browserBuild": "test", "viewport": [viewport_width, viewport_height]}

            def fake_resolve(url):
                return {"variants": {str(width): {"status": "found", "candidates": [{
                    "nodeId": frame["id"], "name": str(width), "width": width}],
                    "selectedNodeId": frame["id"]} for width, frame in frames.items()}}

            stop = threading.Event()
            http = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            http_thread = threading.Thread(target=http.serve_forever, daemon=True)
            worker_thread = threading.Thread(target=server.worker_loop, args=(stop, 0.02), daemon=True)
            with patch.object(server, "figma_get", side_effect=fake_figma), \
                    patch.object(server, "download_image", side_effect=fake_download), \
                    patch.object(server, "capture_page", side_effect=fake_capture), \
                    patch.object(server, "resolve", side_effect=fake_resolve):
                http_thread.start()
                worker_thread.start()
                try:
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        page = browser.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto("http://127.0.0.1:%s/" % http.server_port)
                        page.locator("#newReviewBtn").click()
                        page.locator("#sharedFigma").fill("https://www.figma.com/design/example/Test?node-id=1-1")
                        page.locator("#sharedTarget").fill("https://example.com/screen")
                        page.locator("#resolveBtn").click()
                        page.wait_for_url("**/runs/*")
                        page.locator("[data-tab='1024']").click()
                        page.get_by_text("Тестовый сбой захвата").wait_for(timeout=15000)
                        page.locator("[data-tab='1440']").click()
                        page.get_by_text("Замечаний нет.").wait_for(timeout=15000)
                        page.locator("[data-tab='393']").click()
                        finding_status = page.locator("[data-finding-status]").first
                        finding_status.wait_for(timeout=15000)
                        finding_status.select_option("accepted")
                        page.wait_for_function("""async () => {
                          const run = location.pathname.split('/').pop();
                          const response = await fetch(`/api/review-runs/${run}/variants/393`);
                          return (await response.json()).findings.some(item => item.status === 'accepted');
                        }""")
                        first_run = page.url.rsplit("/", 1)[-1]
                        page.locator("#editReviewBtn").click()
                        page.locator("#buildId").fill("revision-2")
                        page.locator("#saveSettingsBtn").click()
                        page.locator("#reviewDialog").wait_for(state="hidden")
                        config_id = server.get("runs", "id=?", (first_run,))["config_id"]
                        self.assertEqual(json.loads(server.get("configs", "id=?", (config_id,))["payload"])["buildId"],
                                         "revision-2")
                        self.assertNotEqual(server.run_view(first_run)["buildId"], "revision-2")
                        page.locator("#rerunReviewBtn").click()
                        page.wait_for_url("**/runs/*")
                        page.wait_for_function("id => location.pathname.split('/').pop() !== id", arg=first_run)
                        page.locator("[data-tab='1024']").click()
                        page.get_by_text("Замечаний нет.").wait_for(timeout=15000)
                        self.assertEqual(server.run_view(first_run)["variants"]["1024"]["status"], "error")
                        self.assertTrue(any(item["status"] == "accepted" for item in
                                            server.variant_view(first_run, 393)["findings"]))
                        second_run = page.url.rsplit("/", 1)[-1]
                        self.assertEqual(server.run_view(second_run)["buildId"], "revision-2")
                        fresh_page = browser.new_page()
                        fresh_page.goto("http://127.0.0.1:%s/" % http.server_port)
                        fresh_page.locator(f'.recent-run[href="/runs/{first_run}"]').wait_for(timeout=15000)
                        fresh_page.locator(f'.recent-run[href="/runs/{second_run}"]').wait_for(timeout=15000)
                        self.assertEqual(fresh_page.locator("#authForm").count(), 0)
                        self.assertEqual(fresh_page.locator(".account-avatar").evaluate("element => element.tagName"), "SPAN")
                        self.assertFalse(errors, errors)
                        browser.close()
                finally:
                    stop.set()
                    http.shutdown()
                    http.server_close()
                    worker_thread.join(timeout=3)
                    http_thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
