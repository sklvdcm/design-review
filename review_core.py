"""Figma discovery and image comparison primitives."""

import ipaddress
import json
import os
import socket
import ssl
import time
import urllib.parse
import urllib.error
import urllib.request
from collections import deque

_ssl_context = ssl._create_unverified_context()

from image_diff import (_merge_regions, compare_images, mostly_covered, rect_overlap_area, render_diff_overlay,
                        validate_rect, visual_duplicates_text)

TARGET_WIDTHS = (1440, 1024, 393)
WIDTH_TOLERANCE = float(os.getenv("WIDTH_TOLERANCE", "1"))
FIGMA_API = "https://api.figma.com/v1"


def parse_figma_url(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ("figma.com", "www.figma.com"):
        raise ValueError("Нужна ссылка https://figma.com на файл Figma")
    parts = parsed.path.strip("/").split("/")
    if len(parts) < 2 or parts[0] not in ("file", "design") or not parts[1] or not parts[1].isalnum():
        raise ValueError("Не удалось найти ключ файла Figma")
    node_id = urllib.parse.parse_qs(parsed.query).get("node-id", [None])[0]
    if not node_id:
        raise ValueError("В ссылке нет node-id контейнера")
    node_id = node_id.replace("-", ":")
    if not all(part.isdigit() for part in node_id.split(":")):
        raise ValueError("Некорректный node-id")
    return parts[1], node_id


def figma_get(path, params=None):
    token = os.getenv("FIGMA_TOKEN")
    if not token:
        raise RuntimeError("FIGMA_TOKEN не настроен на сервере")
    query = "?" + urllib.parse.urlencode(params) if params else ""
    request = urllib.request.Request(FIGMA_API + path + query, headers={"X-Figma-Token": token})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30, context=_ssl_context) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if attempt < 2 and (exc.code == 429 or 500 <= exc.code <= 504):
                retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                delay = float(retry_after) if retry_after.isdigit() else 0.5 * (2 ** attempt)
                time.sleep(min(delay, 5))
                continue
            raise RuntimeError("Figma API вернул HTTP %s" % exc.code) from exc
        except urllib.error.URLError as exc:
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise RuntimeError("Не удалось подключиться к Figma API. Проверьте сеть и прокси сервера.") from exc


def find_candidates(container, widths=TARGET_WIDTHS, tolerance=WIDTH_TOLERANCE):
    """Find matching visible frames at the shallowest depth for each width."""
    buckets = {str(width): [] for width in widths}
    queue = deque((child, 1) for child in container.get("children", []))
    while queue:
        node, depth = queue.popleft()
        if node.get("visible", True) is False:
            continue
        if node.get("type") == "FRAME":
            box = node.get("absoluteBoundingBox") or {}
            actual = box.get("width")
            if isinstance(actual, (int, float)):
                for width in widths:
                    if abs(actual - width) <= tolerance:
                        buckets[str(width)].append({
                            "nodeId": node["id"], "name": node.get("name", ""),
                            "width": actual, "height": box.get("height"), "depth": depth,
                        })
        queue.extend((child, depth + 1) for child in node.get("children", []))
    result = {}
    for width, matches in buckets.items():
        if matches:
            shallowest = min(item["depth"] for item in matches)
            matches = [item for item in matches if item["depth"] == shallowest]
        result[width] = {"status": "not_found" if not matches else "ambiguous" if len(matches) > 1 else "found",
                         "candidates": matches, "selectedNodeId": matches[0]["nodeId"] if len(matches) == 1 else None}
    return result


def find_node(root, node_id):
    pending = [root]
    while pending:
        node = pending.pop()
        if node.get("id") == node_id:
            return node
        pending.extend(node.get("children", []))
    return None


def text_style(style):
    """Normalize Figma's text style to CSS-like pixel values."""
    if not isinstance(style, dict):
        style = {}
    size = style.get("fontSize")
    height = style.get("lineHeightPx")
    if height is None and style.get("lineHeightUnit") == "PIXELS":
        height = style.get("lineHeight")
    if height is None and style.get("lineHeightUnit") == "FONT_SIZE_%" and size is not None:
        height = size * style.get("lineHeight", 100) / 100
    spacing = style.get("letterSpacing") or {}
    tracking = spacing.get("value") if isinstance(spacing, dict) else None
    if isinstance(spacing, dict) and spacing.get("unit") == "PERCENT" and size is not None and tracking is not None:
        tracking = size * tracking / 100
    return {"fontSize": size, "fontFamily": style.get("fontFamily"),
            "fontWeight": style.get("fontWeight"), "lineHeight": height,
            "letterSpacing": tracking}


def figma_text_nodes(frame, crop):
    """Snapshot visible text nodes and their contiguous style runs."""
    origin = frame.get("absoluteBoundingBox") or {}
    result = {}
    pending = list(frame.get("children", []))
    while pending:
        node = pending.pop()
        if node.get("visible", True) is False:
            continue
        pending.extend(node.get("children", []))
        if node.get("type") != "TEXT":
            continue
        content = node.get("characters") or ""
        base = node.get("style") or {}
        table = node.get("styleOverrideTable") or {}
        overrides = node.get("characterStyleOverrides") or []
        runs = []
        utf16_offsets = len(overrides) == len(content.encode("utf-16-le")) // 2 and len(overrides) != len(content)
        offset = 0
        for index, character in enumerate(content):
            style_index = offset if utf16_offsets else index
            override = table.get(str(overrides[style_index]), {}) if style_index < len(overrides) else {}
            style = text_style({**base, **override})
            if runs and runs[-1]["style"] == style:
                runs[-1]["text"] += character
            else:
                runs.append({"text": character, "style": style})
            offset += 2 if ord(character) > 0xFFFF else 1
        box = node.get("absoluteBoundingBox") or {}
        rect = None
        if all(key in box for key in ("x", "y", "width", "height")) and "x" in origin and "y" in origin:
            rect = {"x": round(box["x"] - origin["x"] - crop["x"], 2),
                    "y": round(box["y"] - origin["y"] - crop["y"], 2),
                    "width": round(box["width"], 2), "height": round(box["height"], 2)}
        result[node["id"]] = {"nodeId": node["id"], "name": node.get("name", ""),
                               "text": content, "runs": runs, "rect": rect}
    return result


def figma_measurement_nodes(frame, crop):
    """Snapshot visible node geometry in cropped image coordinates."""
    origin = frame.get("absoluteBoundingBox") or {}
    result = {}
    if not all(key in origin for key in ("x", "y")):
        return result
    pending = list(frame.get("children", []))
    while pending:
        node = pending.pop()
        if node.get("visible", True) is False:
            continue
        pending.extend(node.get("children", []))
        box = node.get("absoluteBoundingBox") or {}
        if not all(isinstance(box.get(key), (int, float)) for key in ("x", "y", "width", "height")):
            continue
        rect = {"x": round(box["x"] - origin["x"] - crop["x"], 2),
                "y": round(box["y"] - origin["y"] - crop["y"], 2),
                "width": round(box["width"], 2), "height": round(box["height"], 2)}
        if rect["x"] + rect["width"] <= 0 or rect["y"] + rect["height"] <= 0 or \
                rect["x"] >= crop["width"] or rect["y"] >= crop["height"]:
            continue
        auto = None
        if node.get("layoutMode") in ("HORIZONTAL", "VERTICAL"):
            auto = {key: node.get(key) for key in ("layoutMode", "paddingTop", "paddingRight",
                    "paddingBottom", "paddingLeft", "itemSpacing") if node.get(key) is not None}
        result[node["id"]] = {"nodeId": node["id"], "name": node.get("name", ""),
                              "type": node.get("type", ""), "rect": rect, "autoLayout": auto,
                              "children": [child["id"] for child in node.get("children", [])
                                           if child.get("visible", True) is not False and "id" in child]}
    return result


def measurement_pairs(nodes, bindings, dom_measurements):
    """Preserve Figma measurements when a DOM selector is missing or ambiguous."""
    pairs = []
    for binding in bindings:
        figma = nodes.get(binding["nodeId"])
        dom = dom_measurements.get(binding["selector"]) or {"status": "unmatched", "reason": "Нет данных DOM"}
        reason = ("Узел Figma не найден или не виден" if figma is None else
                  None if dom.get("status") == "matched" else dom.get("reason", "Элемент реализации недоступен"))
        pairs.append({"binding": binding, "figma": figma,
                      "actual": dom if reason is None else None,
                      "status": "matched" if reason is None else "unmatched", "reason": reason})
    return pairs


def compare_text_bindings(figma_nodes, bindings, dom_text):
    """Keep uncertainty explicit; never infer a font mismatch from an unmatched pair."""
    results = []
    for binding in bindings:
        node = figma_nodes.get(binding["nodeId"])
        dom = dom_text.get(binding["selector"]) or {"status": "unavailable"}
        reason = None
        if not node:
            reason = "Узел Figma не найден или не является видимым текстом"
        elif dom["status"] != "matched":
            reason = dom.get("reason") or "Элемент реализации недоступен"
        elif not node["runs"]:
            reason = "Текстовый узел Figma пуст"
        elif not dom.get("runs"):
            reason = "У элемента реализации нет текстовых участков"
        elif len(node["runs"]) != len(dom["runs"]) or (len(node["runs"]) > 1 and any(
                a["text"] != b["text"] for a, b in zip(node["runs"], dom["runs"]))):
            reason = "Участки текста Figma и реализации не совпадают; точное сравнение стилей недоступно"
        results.append({"binding": binding, "status": "matched" if reason is None else "unmatched",
                        "reason": reason, "figma": node, "actual": dom if dom["status"] == "matched" else None})
    return results


def text_style_errors(comparison):
    """Return measured typography differences only for reliably paired style runs."""
    if comparison.get("status") != "matched":
        return []
    errors = []
    names = {"fontSize": "размер шрифта", "fontFamily": "семейство шрифта",
             "fontWeight": "начертание", "lineHeight": "высота строки",
             "letterSpacing": "межбуквенный интервал"}
    for expected, actual in zip(comparison["figma"]["runs"], comparison["actual"]["runs"]):
        for key, name in names.items():
            left, right = expected["style"].get(key), actual["style"].get(key)
            if left is None or right is None:
                continue
            if key == "fontFamily":
                same = str(left).replace('"', '').replace("'", "").split(",")[0].strip().lower() == \
                       str(right).replace('"', '').replace("'", "").split(",")[0].strip().lower()
            elif isinstance(left, (int, float)) and isinstance(right, (int, float)):
                same = abs(left - right) < .01
            else:
                same = str(left) == str(right)
            if not same and name not in errors:
                errors.append(name)
    return errors


def text_error_region(comparison, size):
    """Clip the actual text rectangle to the comparison image."""
    rect = (comparison.get("actual") or {}).get("rect")
    if not rect:
        return None
    left = max(0, round(rect["x"]))
    top = max(0, round(rect["y"]))
    right = min(size[0], round(rect["x"] + rect["width"]))
    bottom = min(size[1], round(rect["y"] + rect["height"]))
    if right <= left or bottom <= top:
        return None
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def auto_text_comparisons(figma_nodes, dom_texts, bounds=None, limit=120):
    """Match exact visible strings, resolving repeated labels only by clear spatial proximity."""
    import re
    import unicodedata

    def normalized(value):
        return re.sub(r"\s+", " ", unicodedata.normalize("NFC", value or "")).strip()

    by_text = {}
    for index, item in enumerate(dom_texts):
        content = normalized(item.get("text"))
        if content and item.get("rect") and item.get("runs"):
            by_text.setdefault(content, []).append((index, item))

    candidates = []
    for node in figma_nodes.values():
        content = normalized(node.get("text"))
        rect = node.get("rect")
        if not content or not rect or not node.get("runs"):
            continue
        if bounds and (rect["x"] + rect["width"] <= 0 or rect["y"] + rect["height"] <= 0 or
                       rect["x"] >= bounds[0] or rect["y"] >= bounds[1]):
            continue
        choices = by_text.get(content, [])
        for index, item in choices:
            actual = item["rect"]
            distance = ((rect["x"] + rect["width"] / 2 - actual["x"] - actual["width"] / 2) ** 2 +
                        (rect["y"] + rect["height"] / 2 - actual["y"] - actual["height"] / 2) ** 2) ** .5
            candidates.append((distance, node["nodeId"], index, len(choices)))

    used_figma, used_dom, results = set(), set(), []
    candidates.sort()
    for distance, node_id, index, same_text_count in candidates:
        if node_id in used_figma or index in used_dom:
            continue
        node, actual = figma_nodes[node_id], dom_texts[index]
        if same_text_count > 1:
            alternatives = sorted(d for d, key, i, _ in candidates if key == node_id and i != index)
            if distance > 80 or (alternatives and alternatives[0] - distance < 24):
                continue
        used_figma.add(node_id)
        used_dom.add(index)
        binding = {"nodeId": node_id, "selector": "auto", "method": "automatic"}
        results.extend(compare_text_bindings({node_id: node}, [binding], {"auto": actual}))
        if len(results) >= limit:
            break
    return results


def resolve(figma_url):
    file_key, node_id = parse_figma_url(figma_url)
    result = figma_get("/files/%s/nodes" % file_key, {"ids": node_id})
    selected = (result.get("nodes") or {}).get(node_id)
    if not selected or not selected.get("document"):
        raise ValueError("Контейнер не найден в Figma или нет доступа")
    container = selected["document"]
    if container.get("type") not in ("SECTION", "GROUP", "FRAME"):
        if container.get("type") == "CANVAS":
            raise ValueError("Ссылка ведёт на страницу Figma. Выберите внутри неё секцию, группу или фрейм с экранами.")
        raise ValueError("Выбранный узел должен быть секцией, группой или фреймом")
    variants = find_candidates(container)
    if container.get("type") == "FRAME":
        box = container.get("absoluteBoundingBox") or {}
        for width in TARGET_WIDTHS:
            if isinstance(box.get("width"), (int, float)) and abs(box["width"] - width) <= WIDTH_TOLERANCE:
                candidate = {"nodeId": node_id, "name": container.get("name", ""),
                             "width": box["width"], "height": box.get("height"), "depth": 0}
                variants[str(width)] = {"status": "found", "candidates": [candidate], "selectedNodeId": node_id}
    ids = [item["nodeId"] for variant in variants.values() for item in variant["candidates"]]
    if ids:
        images = figma_get("/images/%s" % file_key, {"ids": ",".join(ids), "format": "png"}).get("images") or {}
        for variant in variants.values():
            for item in variant["candidates"]:
                item["previewUrl"] = images.get(item["nodeId"])
    return {"fileKey": file_key, "containerNodeId": node_id,
            "figmaVersion": result.get("version"), "variants": variants}


def validate_target_url(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Нужен URL реализации с http или https без учетных данных")
    return url


def check_host_address(host):
    try:
        addresses = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError("Не удалось определить адрес домена") from exc
    for entry in addresses:
        address = ipaddress.ip_address(entry[4][0])
        if not address.is_global:
            raise ValueError("Доступ к локальным и внутренним адресам запрещен")


FIGMA_TOP_INSETS = {1440: 80, 1024: 80, 393: 54}


def reference_crop_without_chrome(width, image_width, image_height, crop=None):
    """Crop Figma's browser/phone header while preserving an existing selection."""
    selected = validate_rect(crop, image_width, image_height) if crop else {
        "x": 0, "y": 0, "width": image_width, "height": image_height}
    top = max(selected["y"], FIGMA_TOP_INSETS.get(width, 0))
    bottom = selected["y"] + selected["height"]
    if bottom <= top:
        raise ValueError("Область сравнения целиком попала в верхнюю панель макета Figma")
    return {"x": selected["x"], "y": top, "width": selected["width"], "height": bottom - top}


def compare_bound_geometry(frame, bindings, dom_geometry, crop, tolerance=2):
    """Report measurements only for explicit, uniquely matched Figma/DOM pairs."""
    frame_box = frame.get("absoluteBoundingBox") or {}
    if not all(key in frame_box for key in ("x", "y")):
        return [], len(bindings)
    nodes = {}
    pending = list(frame.get("children", []))
    while pending:
        node = pending.pop()
        nodes[node.get("id")] = node
        pending.extend(node.get("children", []))
    findings = []
    unmatched = 0
    for binding in bindings:
        box = (nodes.get(binding["nodeId"]) or {}).get("absoluteBoundingBox") or {}
        actual = dom_geometry.get(binding["selector"])
        if not actual or not all(key in box for key in ("x", "y", "width", "height")):
            unmatched += 1
            continue
        expected = {"x": round(box["x"] - frame_box["x"] - crop["x"]),
                    "y": round(box["y"] - frame_box["y"] - crop["y"]),
                    "width": round(box["width"]), "height": round(box["height"])}
        measured = {key: round(actual[key]) for key in ("x", "y", "width", "height")}
        deltas = {key: measured[key] - expected[key] for key in expected}
        if all(abs(delta) <= tolerance for delta in deltas.values()):
            continue
        if abs(deltas["y"]) > tolerance:
            title = "Элемент %s на %s px" % ("ниже" if deltas["y"] > 0 else "выше", abs(deltas["y"]))
        elif abs(deltas["x"]) > tolerance:
            title = "Элемент %s на %s px" % ("правее" if deltas["x"] > 0 else "левее", abs(deltas["x"]))
        else:
            title = "Размер элемента отличается"
        left = max(0, min(expected["x"], measured["x"]))
        top = max(0, min(expected["y"], measured["y"]))
        right = min(crop["width"], max(expected["x"] + expected["width"], measured["x"] + measured["width"]))
        bottom = min(crop["height"], max(expected["y"] + expected["height"], measured["y"] + measured["height"]))
        if right <= left or bottom <= top:
            unmatched += 1
            continue
        findings.append({"type": "geometry", "title": title,
                         "basis": "Figma: x={x}, y={y}, {width}×{height} px; реализация: x={mx}, y={my}, {mw}×{mh} px".format(
                             **expected, mx=measured["x"], my=measured["y"],
                             mw=measured["width"], mh=measured["height"]),
                         "figmaRect": expected, "actualRect": measured,
                         "region": {"x": left, "y": top, "width": right - left, "height": bottom - top},
                         "binding": binding})
    return findings, unmatched


