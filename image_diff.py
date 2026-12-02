"""Image comparison and visual region grouping."""

REGION_MERGE_GAP = 6

def validate_rect(rect, width, height, name="Область"):
    if not isinstance(rect, dict):
        raise ValueError(name + " не задана")
    values = [rect.get(key) for key in ("x", "y", "width", "height")]
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in values):
        raise ValueError(name + ": координаты должны быть числами")
    x, y, w, h = values
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > width + 1 or y + h > height + 1:
        raise ValueError(name + ": прямоугольник выходит за изображение")
    return {key: int(round(value)) for key, value in zip(("x", "y", "width", "height"), values)}



def rect_overlap_area(first, second):
    left = max(first["x"], second["x"])
    top = max(first["y"], second["y"])
    right = min(first["x"] + first["width"], second["x"] + second["width"])
    bottom = min(first["y"] + first["height"], second["y"] + second["height"])
    return max(0, right - left) * max(0, bottom - top)


def mostly_covered(region, covers, fraction=0.8):
    area = region["width"] * region["height"]
    return bool(area and any(rect_overlap_area(region, cover) >= area * fraction for cover in covers))


def visual_duplicates_text(region, text_regions, padding=8):
    """Hide a visual fragment when its changed pixels trace an existing text error."""
    area = region["width"] * region["height"]
    if not area:
        return False
    for text in text_regions:
        expanded = {"x": text["x"] - padding, "y": text["y"] - padding,
                    "width": text["width"] + 2 * padding,
                    "height": text["height"] + 2 * padding}
        if area <= text["width"] * text["height"] * 3 and \
                rect_overlap_area(region, expanded) >= area * .8:
            return True
    return False


def _nearby_regions(first, second, gap=REGION_MERGE_GAP):
    horizontal_overlap = max(0, min(first["x"] + first["width"], second["x"] + second["width"]) -
                             max(first["x"], second["x"]))
    vertical_overlap = max(0, min(first["y"] + first["height"], second["y"] + second["height"]) -
                           max(first["y"], second["y"]))
    horizontal_distance = (second["x"] - first["x"] - first["width"] if first["x"] <= second["x"] else
                           first["x"] - second["x"] - second["width"])
    vertical_distance = (second["y"] - first["y"] - first["height"] if first["y"] <= second["y"] else
                         first["y"] - second["y"] - second["height"])
    # Zero means the boxes touch. Negative means they overlap, which alone is
    # insufficient evidence that separate components belong to one element.
    return ((0 <= horizontal_distance <= gap and
             vertical_overlap >= min(first["height"], second["height"]) / 2) or
            (0 <= vertical_distance <= gap and
             horizontal_overlap >= min(first["width"], second["width"]) / 2))


def _merge_regions(regions):
    # A short gap in a line or one control should not create multiple cards.
    # Require substantial overlap in the other axis to avoid joining unrelated controls.
    while len(regions) > 1:
        regions.sort(key=lambda region: region["y"])
        parent = list(range(len(regions)))

        def find(index):
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        joined = False
        for index, first in enumerate(regions):
            for other in range(index + 1, len(regions)):
                second = regions[other]
                if second["y"] > first["y"] + first["height"] + REGION_MERGE_GAP:
                    break
                if (second["x"] > first["x"] + first["width"] + REGION_MERGE_GAP or
                        first["x"] > second["x"] + second["width"] + REGION_MERGE_GAP):
                    continue
                if _nearby_regions(first, second):
                    parent[find(other)] = find(index)
                    joined = True
        if not joined:
            break
        groups = {}
        for index, region in enumerate(regions):
            root = find(index)
            if root not in groups:
                groups[root] = dict(region)
                continue
            merged = groups[root]
            left = min(merged["x"], region["x"])
            top = min(merged["y"], region["y"])
            right = max(merged["x"] + merged["width"], region["x"] + region["width"])
            bottom = max(merged["y"] + merged["height"], region["y"] + region["height"])
            merged.update(x=left, y=top, width=right - left, height=bottom - top,
                          changedPixels=merged["changedPixels"] + region["changedPixels"],
                          changedCells=merged["changedCells"] + region["changedCells"])
        regions = list(groups.values())
    for region in regions:
        region["density"] = round(region["changedPixels"] / (region["width"] * region["height"]), 3)
    return regions


def render_diff_overlay(output_path, size, regions):
    from PIL import Image, ImageDraw
    overlay = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for rect in regions:
        draw.rounded_rectangle((rect["x"], rect["y"], rect["x"] + rect["width"] - 1,
                                rect["y"] + rect["height"] - 1),
                               radius=min(6, rect["width"] // 2, rect["height"] // 2),
                               fill=(240, 67, 67, 18), outline=(240, 67, 67, 255), width=1)
    overlay.save(output_path)


def compare_images(reference_path, actual_path, output_path, crop=None, exclusions=None,
                   color_tolerance=28, min_pixels=24):
    from PIL import Image
    reference = Image.open(reference_path).convert("RGB")
    actual = Image.open(actual_path).convert("RGB")
    original_size = reference.size
    if crop:
        crop = validate_rect(crop, *reference.size)
        reference = reference.crop((crop["x"], crop["y"], crop["x"] + crop["width"], crop["y"] + crop["height"]))
    if reference.size != actual.size:
        raise ValueError("Размеры не совпадают: Figma %s×%s, реализация %s×%s" % (*reference.size, *actual.size))
    width, height = reference.size
    mask = bytearray(width * height)
    for rect in exclusions or []:
        # Exclusions are relative to the comparison crop.
        rect = validate_rect(rect, width, height, "Исключение")
        for y in range(rect["y"], rect["y"] + rect["height"]):
            start = y * width + rect["x"]
            mask[start:start + rect["width"]] = b"\x01" * rect["width"]
    ref_pixels = reference.load()
    actual_pixels = actual.load()
    # Compare in 4×4 cells. This suppresses isolated antialiasing noise and
    # bounds component analysis for long pages.
    cell = 4
    cols, rows = (width + cell - 1) // cell, (height + cell - 1) // cell
    active = bytearray(cols * rows)
    changed_pixels = bytearray(width * height)
    changed_counts = [0] * (cols * rows)
    for cy in range(rows):
        for cx in range(cols):
            changed = 0
            for y in range(cy * cell, min((cy + 1) * cell, height)):
                for x in range(cx * cell, min((cx + 1) * cell, width)):
                    if mask[y * width + x]:
                        continue
                    a, b = ref_pixels[x, y], actual_pixels[x, y]
                    if max(abs(a[i] - b[i]) for i in range(3)) > color_tolerance:
                        changed += 1
                        changed_pixels[y * width + x] = 1
            if changed >= 3:
                index = cy * cols + cx
                active[index] = 1
                changed_counts[index] = changed
    findings = []
    for cy in range(rows):
        for cx in range(cols):
            index = cy * cols + cx
            if not active[index]:
                continue
            active[index] = 0
            pending = [(cx, cy)]
            component = []
            while pending:
                px, py = pending.pop()
                component.append((px, py))
                for ny in range(max(0, py - 1), min(rows, py + 2)):
                    for nx in range(max(0, px - 1), min(cols, px + 2)):
                        ni = ny * cols + nx
                        if active[ni]:
                            active[ni] = 0
                            pending.append((nx, ny))
            pixel_count = sum(changed_counts[py * cols + px] for px, py in component)
            if pixel_count < min_pixels:
                continue
            left, top = width, height
            right = bottom = 0
            for px, py in component:
                for y in range(py * cell, min((py + 1) * cell, height)):
                    for x in range(px * cell, min((px + 1) * cell, width)):
                        if changed_pixels[y * width + x]:
                            left, top = min(left, x), min(top, y)
                            right, bottom = max(right, x + 1), max(bottom, y + 1)
            findings.append({"x": left, "y": top, "width": right - left,
                             "height": bottom - top, "changedPixels": pixel_count,
                             "changedCells": len(component)})
    findings = _merge_regions(findings)
    findings.sort(key=lambda f: f["changedPixels"], reverse=True)
    comparable_pixels = width * height - sum(mask)
    for region in findings:
        region["largeMismatch"] = bool(
            comparable_pixels and region["changedPixels"] >= comparable_pixels * 0.3 and
            region["width"] >= width * 0.8 and region["height"] >= height * 0.8)
    render_diff_overlay(output_path, (width, height), findings)
    return {"figmaOriginalSize": list(original_size), "size": [width, height], "regions": findings}
