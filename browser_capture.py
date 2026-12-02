"""Playwright capture isolated from HTTP and database handling."""

import hashlib
import json
import os
import shutil
import threading
import urllib.parse
import uuid


class CaptureFailure(Exception):
    def __init__(self, message, final_url=None):
        super().__init__(message)
        self.final_url = final_url


def capture_page(url, destination, viewport_width, viewport_height, theme, locale,
                 scenario=None, build_id="", user_id=None, bindings=None, error_destination=None, *,
                 data_dir, auth_state_path, valid_auth_state, authenticated_context,
                 wait_for_page_ready, apply_scenario):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = None
        try:
            mobile = viewport_width <= 600
            capture_info = {"browserBuild": browser.version, "viewport": [viewport_width, viewport_height],
                            "deviceScaleFactor": 1, "theme": theme, "locale": locale,
                            "isMobile": mobile, "hasTouch": mobile}
            cached = None
            if build_id and not bindings:
                auth_path = auth_state_path(url, user_id)
                auth_digest = hashlib.sha256(auth_path.read_bytes()).hexdigest() if valid_auth_state(auth_path) else ""
                key_data = [url, build_id, browser.version, viewport_width, viewport_height, theme, locale,
                            scenario or [], auth_digest]
                key = hashlib.sha256(json.dumps(key_data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                cache_dir = data_dir / "capture-cache"
                cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                cache_dir.chmod(0o700)
                cached = cache_dir / (key + ".png")
                metadata = cached.with_suffix(".json")
                if cached.is_file() and metadata.is_file():
                    shutil.copyfile(cached, destination)
                    return {**capture_info, **json.loads(metadata.read_text()), "cacheHit": True}
            context = authenticated_context(browser, url, user_id=user_id,
                                            viewport={"width": viewport_width, "height": viewport_height},
                                            device_scale_factor=1, color_scheme=theme, locale=locale,
                                            reduced_motion="reduce", is_mobile=mobile, has_touch=mobile)
            page = context.new_page()
            ready_message = os.getenv("CAPTURE_READY_CONSOLE", "").strip()
            console_ready = threading.Event() if ready_message else None
            if console_ready is not None:
                page.on("console", lambda message: console_ready.set() if ready_message in message.text else None)
            for attempt in range(2):
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.evaluate("([ready, loading]) => { window.__reviewReadySelector = ready; window.__reviewLoadingSelector = loading; }",
                              [os.getenv("CAPTURE_READY_SELECTOR", ""), os.getenv("CAPTURE_LOADING_SELECTOR", "")])
                try:
                    wait_for_page_ready(page, url, console_ready)
                    break
                except ValueError:
                    current = urllib.parse.urlparse(page.url)
                    requested = urllib.parse.urlparse(url)
                    if (attempt or current.hostname != requested.hostname or "/auth/" in current.path or
                            current.path.rstrip("/") == requested.path.rstrip("/")):
                        raise
            if scenario:
                apply_scenario(page, scenario)
                page.evaluate("window.__reviewStableSince = 0")
                wait_for_page_ready(page, url, timeout_ms=45000)
            page.evaluate("document.fonts.ready")
            page.evaluate("Promise.all(Array.from(document.images).map(i => i.complete ? null : new Promise(r => { i.onload=r; i.onerror=r; })))")
            page.add_style_tag(content="*,*::before,*::after{animation:none!important;transition:none!important;caret-color:transparent!important}")
            dom_auto_texts = page.evaluate("""() => {
              const results = [];
              const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
              let node;
              while ((node = walker.nextNode()) && results.length < 1500) {
                const text = node.textContent.replace(/\\s+/g, ' ').trim();
                if (!text || text.length > 300) continue;
                const parent = node.parentElement;
                if (!parent || parent.closest('script,style,noscript,template,[aria-hidden="true"]')) continue;
                const css = getComputedStyle(parent);
                if (css.display === 'none' || css.visibility !== 'visible' || Number(css.opacity) === 0) continue;
                const range = document.createRange(); range.selectNodeContents(node);
                const box = range.getBoundingClientRect();
                if (!box.width || !box.height || box.right <= 0 || box.bottom <= 0 ||
                    box.left >= innerWidth || box.top >= innerHeight) continue;
                const lineHeight = css.lineHeight === 'normal' ? null : parseFloat(css.lineHeight);
                const spacing = css.letterSpacing === 'normal' ? 0 : parseFloat(css.letterSpacing);
                results.push({status:'matched', text, rect:box.toJSON(), runs:[{text,
                  style:{fontSize:parseFloat(css.fontSize), fontFamily:css.fontFamily,
                    fontWeight:Number(css.fontWeight) || css.fontWeight,
                    lineHeight:Number.isFinite(lineHeight) ? lineHeight : null,
                    letterSpacing:Number.isFinite(spacing) ? spacing : null}}]});
              }
              return results;
            }""")
            dom_geometry = {}
            dom_text = {}
            dom_measurements = {}
            for binding in bindings or []:
                selector = binding["selector"]
                try:
                    locator = page.locator(selector)
                    count = locator.count()
                    if count == 1:
                        box = locator.bounding_box()
                        if not locator.is_visible() or not locator.evaluate("e => { const s = getComputedStyle(e); return s.visibility === 'visible' && Number(s.opacity) > 0; }") or not box or box["x"] + box["width"] <= 0 or box["y"] + box["height"] <= 0 or box["x"] >= viewport_width or box["y"] >= viewport_height:
                            dom_text[selector] = {"status": "unmatched", "reason": "Элемент не виден на снимке"}
                            continue
                        dom_geometry[selector] = box
                        dom_measurements[selector] = locator.evaluate("""element => {
                          const css = getComputedStyle(element);
                          const rect = element.getBoundingClientRect();
                          const number = value => { const n = parseFloat(value); return Number.isFinite(n) ? n : null; };
                          return {status:'matched', rect:{x:rect.x,y:rect.y,width:rect.width,height:rect.height},
                            style:{paddingTop:number(css.paddingTop),paddingRight:number(css.paddingRight),
                              paddingBottom:number(css.paddingBottom),paddingLeft:number(css.paddingLeft),
                              rowGap:number(css.rowGap),columnGap:number(css.columnGap)}};
                        }""")
                        dom_text[selector] = locator.evaluate("""element => {
                          const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
                          const runs = [];
                          let node;
                          while ((node = walker.nextNode())) {
                            if (!node.textContent) continue;
                            const parent = node.parentElement;
                            if (!parent || !element.contains(parent) && parent !== element) continue;
                            const css = getComputedStyle(parent);
                            const size = parseFloat(css.fontSize);
                            const lineHeight = css.lineHeight === 'normal' ? null : parseFloat(css.lineHeight);
                            const spacing = css.letterSpacing === 'normal' ? 0 : parseFloat(css.letterSpacing);
                            const style = {fontSize:size, fontFamily:css.fontFamily,
                              fontWeight:Number(css.fontWeight) || css.fontWeight,
                              lineHeight:Number.isFinite(lineHeight) ? lineHeight : null,
                              letterSpacing:Number.isFinite(spacing) ? spacing : null};
                            const previous = runs[runs.length - 1];
                            if (previous && JSON.stringify(previous.style) === JSON.stringify(style)) previous.text += node.textContent;
                            else runs.push({text:node.textContent, style});
                          }
                          return {status:'matched', runs, rect:element.getBoundingClientRect().toJSON()};
                        }""")
                    else:
                        dom_text[selector] = {"status": "unmatched", "reason":
                                              "CSS-селектор не нашёл элемент" if count == 0 else
                                              "CSS-селектор нашёл %s элементов" % count}
                    if selector not in dom_measurements:
                        dom_measurements[selector] = {"status": "unmatched", "reason": dom_text[selector]["reason"]}
                except Exception:
                    dom_text[selector] = {"status": "unmatched", "reason": "Некорректный CSS-селектор"}
                    dom_measurements[selector] = {"status": "unmatched", "reason": "Некорректный CSS-селектор"}
            page.screenshot(path=str(destination), full_page=False, animations="disabled")
            capture_info["domAutoTexts"] = dom_auto_texts
            capture_info["autoTextCollected"] = True
            if bindings:
                capture_info["domGeometry"] = dom_geometry
                capture_info["domText"] = dom_text
                capture_info["domMeasurements"] = dom_measurements
            if cached:
                temporary = cached.with_name(cached.name + "." + uuid.uuid4().hex)
                try:
                    shutil.copyfile(destination, temporary)
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, cached)
                    metadata.write_text(json.dumps({"domAutoTexts": dom_auto_texts, "autoTextCollected": True,
                                                    "finalUrl": page.url}, ensure_ascii=False))
                    os.chmod(metadata, 0o600)
                finally:
                    temporary.unlink(missing_ok=True)
            capture_info["finalUrl"] = page.url
            return capture_info
        except Exception as exc:
            if page is not None and error_destination is not None:
                try:
                    page.screenshot(path=str(error_destination), full_page=False, timeout=5000,
                                    animations="disabled")
                except Exception:
                    pass
            raise CaptureFailure(str(exc), page.url if page is not None else url) from exc
        finally:
            browser.close()

