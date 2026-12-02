import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
import review_core

from review_core import (auto_text_comparisons, compare_bound_geometry, compare_text_bindings, figma_text_nodes,
                         figma_measurement_nodes, measurement_pairs,
                         find_candidates, mostly_covered, parse_figma_url, reference_crop_without_chrome,
                         render_diff_overlay, text_error_region, text_style_errors, validate_rect, validate_target_url,
                         visual_duplicates_text)


class DiscoveryTests(unittest.TestCase):
    def test_figma_retries_rate_limit_then_returns_response(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return b'{"version":"v1"}'
        error = urllib.error.HTTPError("https://api.figma.com", 429, "rate limit", {}, None)
        with patch.dict(os.environ, {"FIGMA_TOKEN": "test"}), \
                patch.object(review_core.urllib.request, "urlopen", side_effect=[error, Response()]) as urlopen, \
                patch.object(review_core.time, "sleep") as sleep:
            self.assertEqual(review_core.figma_get("/files/test"), {"version": "v1"})
            self.assertEqual(urlopen.call_count, 2)
            sleep.assert_called_once()

    def test_measurement_snapshot_accounts_for_crop_and_unmatched_selector(self):
        frame = {"absoluteBoundingBox": {"x": 100, "y": 200}, "children": [
            {"id": "1:1", "name": "Card", "type": "FRAME", "layoutMode": "VERTICAL",
             "paddingTop": 12, "itemSpacing": 8,
             "absoluteBoundingBox": {"x": 120, "y": 290, "width": 320, "height": 180}},
            {"id": "1:2", "name": "Hidden", "type": "FRAME", "visible": False,
             "absoluteBoundingBox": {"x": 130, "y": 300, "width": 10, "height": 10}}]}
        nodes = figma_measurement_nodes(frame, {"x": 0, "y": 80, "width": 500, "height": 500})
        self.assertEqual(nodes["1:1"]["rect"], {"x": 20, "y": 10, "width": 320, "height": 180})
        self.assertEqual(nodes["1:1"]["autoLayout"]["itemSpacing"], 8)
        self.assertNotIn("1:2", nodes)
        pairs = measurement_pairs(nodes, [{"nodeId": "1:1", "selector": ".card"}],
                                  {".card": {"status": "unmatched", "reason": "CSS-селектор нашёл 2 элементов"}})
        self.assertEqual(pairs[0]["status"], "unmatched")
        self.assertIsNone(pairs[0]["actual"])
        self.assertEqual(pairs[0]["figma"]["rect"]["y"], 10)

    def test_text_error_requires_measured_style_difference(self):
        comparison = {"status": "matched", "figma": {"runs": [{"text": "Title", "style": {
            "fontSize": 20, "fontFamily": "Inter", "fontWeight": 700, "lineHeight": 24}}]},
            "actual": {"rect": {"x": 12.2, "y": 5, "width": 50, "height": 22}, "runs": [{
                "text": "Title", "style": {"fontSize": 18, "fontFamily": "Inter, sans-serif",
                                          "fontWeight": 700, "lineHeight": 22}}]}}
        self.assertEqual(text_style_errors(comparison), ["размер шрифта", "высота строки"])
        self.assertEqual(text_error_region(comparison, (60, 30)),
                         {"x": 12, "y": 5, "width": 48, "height": 22})
        comparison["status"] = "unmatched"
        self.assertEqual(text_style_errors(comparison), [])

    def test_auto_text_matches_unique_strings_and_skips_ambiguous_duplicates(self):
        nodes = {
            "1:1": {"nodeId": "1:1", "text": "Заголовок", "runs": [{"text": "Заголовок", "style": {"fontSize": 24}}],
                    "rect": {"x": 30, "y": 20, "width": 170, "height": 30}},
            "1:2": {"nodeId": "1:2", "text": "Далее", "runs": [{"text": "Далее", "style": {"fontSize": 14}}],
                    "rect": {"x": 100, "y": 150, "width": 50, "height": 20}},
        }
        actual = [
            {"status": "matched", "text": "Заголовок", "runs": [{"text": "Заголовок", "style": {"fontSize": 22}}],
             "rect": {"x": 31, "y": 21, "width": 160, "height": 28}},
            {"status": "matched", "text": "Далее", "runs": [{"text": "Далее", "style": {}}],
             "rect": {"x": 96, "y": 149, "width": 50, "height": 20}},
            {"status": "matched", "text": "Далее", "runs": [{"text": "Далее", "style": {}}],
             "rect": {"x": 104, "y": 151, "width": 50, "height": 20}},
        ]
        matched = auto_text_comparisons(nodes, actual)
        self.assertEqual([item["binding"]["nodeId"] for item in matched], ["1:1"])
        self.assertEqual(matched[0]["actual"]["runs"][0]["style"]["fontSize"], 22)

    def test_text_runs_and_explicit_matching(self):
        frame = {"absoluteBoundingBox": {"x": 10, "y": 20}, "children": [{
            "id": "2:3", "type": "TEXT", "name": "Title", "characters": "Ab",
            "absoluteBoundingBox": {"x": 15, "y": 50, "width": 40, "height": 30},
            "style": {"fontSize": 24, "fontFamily": "Inter", "fontWeight": 500,
                      "lineHeightPx": 32, "letterSpacing": {"unit": "PIXELS", "value": 1}},
            "characterStyleOverrides": [0, 1], "styleOverrideTable": {"1": {"fontWeight": 600}}}]}
        nodes = figma_text_nodes(frame, {"x": 0, "y": 4})
        self.assertEqual([run["style"]["fontWeight"] for run in nodes["2:3"]["runs"]], [500, 600])
        self.assertEqual(nodes["2:3"]["rect"]["y"], 26)
        binding = [{"nodeId": "2:3", "selector": "[data-review-id=title]"}]
        actual = {binding[0]["selector"]: {"status": "matched", "runs": [
            {"text": "A", "style": {}}, {"text": "b", "style": {}}]}}
        self.assertEqual(compare_text_bindings(nodes, binding, actual)[0]["status"], "matched")
        actual[binding[0]["selector"]]["runs"][1]["text"] = "c"
        self.assertEqual(compare_text_bindings(nodes, binding, actual)[0]["status"], "unmatched")
        self.assertIn("не совпадают", compare_text_bindings(nodes, binding, actual)[0]["reason"])
        missing = compare_text_bindings(nodes, binding, {})[0]
        self.assertEqual(missing["status"], "unmatched")
        self.assertIsNone(missing["actual"])

    def test_finds_by_width_and_prefers_shallow_frames(self):
        tree = {"children": [
            {"id": "1:1", "type": "FRAME", "name": "whatever", "absoluteBoundingBox": {"width": 1440.4, "height": 800},
             "children": [{"id": "1:9", "type": "FRAME", "absoluteBoundingBox": {"width": 393, "height": 800}}]},
            {"id": "1:2", "type": "GROUP", "children": [
                {"id": "1:3", "type": "FRAME", "absoluteBoundingBox": {"width": 1024, "height": 700}},
                {"id": "1:4", "type": "FRAME", "absoluteBoundingBox": {"width": 393, "height": 700}},
                {"id": "1:5", "type": "FRAME", "absoluteBoundingBox": {"width": 393, "height": 700}},
            ]},
            {"id": "1:6", "type": "FRAME", "visible": False, "absoluteBoundingBox": {"width": 1024}},
        ]}
        found = find_candidates(tree)
        self.assertEqual(found["1440"]["selectedNodeId"], "1:1")
        self.assertEqual(found["1024"]["selectedNodeId"], "1:3")
        self.assertEqual(found["393"]["status"], "ambiguous")
        self.assertEqual({item["nodeId"] for item in found["393"]["candidates"]}, {"1:4", "1:5", "1:9"})

    def test_parse_and_validate(self):
        self.assertEqual(parse_figma_url("https://www.figma.com/design/abc123/Screen?node-id=1-3"), ("abc123", "1:3"))
        with self.assertRaises(ValueError):
            parse_figma_url("https://example.com/design/abc123/Screen?node-id=1-3")
        with self.assertRaises(ValueError):
            validate_rect({"x": 90, "y": 0, "width": 20, "height": 20}, 100, 100)

    def test_target_accepts_any_http_domain(self):
        for url in ("https://example.com/page", "https://preview.example.com/new/other",
                    "http://localhost:3000/", "http://10.20.30.40/"):
            self.assertEqual(validate_target_url(url), url)
        for url in ("file:///etc/passwd", "https://user:password@example.com/"):
            with self.assertRaises(ValueError):
                validate_target_url(url)

    def test_private_host_is_rejected(self):
        with patch.object(review_core.socket, "getaddrinfo",
                          return_value=[(None, None, None, None, ("10.20.30.40", 0))]):
            with self.assertRaisesRegex(ValueError, "внутренним адресам"):
                review_core.check_host_address("internal.example.com")


class ImageTests(unittest.TestCase):
    def test_visual_duplicate_of_text_is_suppressed_without_hiding_nearby_ui(self):
        text = {"x": 680, "y": 307, "width": 126, "height": 21}
        self.assertTrue(visual_duplicates_text({"x": 681, "y": 311, "width": 124, "height": 20}, [text]))
        self.assertFalse(visual_duplicates_text({"x": 681, "y": 280, "width": 126, "height": 47}, [text]))

    def test_diff_outline_uses_design_color_and_translucent_fill(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "overlay.png"
            render_diff_overlay(output, (40, 30), [{"x": 2, "y": 2, "width": 30, "height": 20}])
            with Image.open(output) as image:
                self.assertEqual(image.getpixel((17, 2)), (240, 67, 67, 255))
                self.assertEqual(image.getpixel((17, 12)), (240, 67, 67, 18))

    def test_geometry_requires_explicit_unique_binding(self):
        frame = {"absoluteBoundingBox": {"x": 100, "y": 200}, "children": [
            {"id": "2:1", "absoluteBoundingBox": {"x": 130, "y": 310, "width": 100, "height": 40}}]}
        crop = {"x": 0, "y": 80, "width": 300, "height": 300}
        measured, unmatched = compare_bound_geometry(frame, [{"nodeId": "2:1", "selector": "#button"}],
            {"#button": {"x": 30, "y": 48, "width": 100, "height": 40}}, crop)
        self.assertEqual(unmatched, 0)
        self.assertEqual(measured[0]["title"], "Элемент ниже на 18 px")
        self.assertEqual(measured[0]["figmaRect"]["y"], 30)
        empty, unmatched = compare_bound_geometry(frame, [{"nodeId": "2:1", "selector": "#missing"}], {}, crop)
        self.assertEqual((empty, unmatched), ([], 1))

    def test_reference_crop_removes_device_header_and_respects_selection(self):
        self.assertEqual(reference_crop_without_chrome(1440, 1440, 863),
                         {"x": 0, "y": 80, "width": 1440, "height": 783})
        self.assertEqual(reference_crop_without_chrome(1024, 1024, 835),
                         {"x": 0, "y": 80, "width": 1024, "height": 755})
        self.assertEqual(reference_crop_without_chrome(393, 393, 852),
                         {"x": 0, "y": 54, "width": 393, "height": 798})
        self.assertEqual(reference_crop_without_chrome(1440, 1440, 863,
                         {"x": 20, "y": 100, "width": 400, "height": 300}),
                         {"x": 20, "y": 100, "width": 400, "height": 300})

    def test_diff_and_exclusion(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        from review_core import compare_images
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            reference, actual, diff = (folder / name for name in ("reference.png", "actual.png", "diff.png"))
            Image.new("RGB", (20, 20), "white").save(reference)
            image = Image.new("RGB", (20, 20), "white")
            for y in range(4, 12):
                for x in range(4, 12):
                    image.putpixel((x, y), (0, 0, 0))
            image.save(actual)
            found = compare_images(reference, actual, diff)
            self.assertTrue(found["regions"])
            hidden = compare_images(reference, actual, diff, exclusions=[{"x": 4, "y": 4, "width": 8, "height": 8}])
            self.assertEqual(hidden["regions"], [])

    def test_regions_merge_diagonal_cells_and_short_gaps(self):
        from PIL import Image, ImageDraw
        from review_core import compare_images
        with tempfile.TemporaryDirectory() as folder:
            reference, actual, diff = (Path(folder) / name for name in ("reference.png", "actual.png", "diff.png"))
            Image.new("RGB", (40, 20), "white").save(reference)
            image = Image.new("RGB", (40, 20), "white")
            draw = ImageDraw.Draw(image)
            draw.rectangle((0, 0, 7, 3), fill="black")
            draw.rectangle((8, 4, 15, 7), fill="black")
            draw.rectangle((20, 4, 27, 7), fill="black")
            image.save(actual)
            regions = compare_images(reference, actual, diff)["regions"]
            self.assertEqual(len(regions), 1)
            self.assertEqual(regions[0]["changedPixels"], 96)
            self.assertEqual((regions[0]["x"], regions[0]["width"]), (0, 28))

    def test_separate_controls_keep_their_own_regions(self):
        from PIL import Image, ImageDraw
        from review_core import compare_images
        with tempfile.TemporaryDirectory() as folder:
            reference, actual, diff = (Path(folder) / name for name in ("reference.png", "actual.png", "diff.png"))
            Image.new("RGB", (32, 12), "white").save(reference)
            image = Image.new("RGB", (32, 12), "white")
            draw = ImageDraw.Draw(image)
            draw.rectangle((0, 0, 7, 3), fill="black")
            draw.rectangle((16, 0, 23, 3), fill="black")
            image.save(actual)
            self.assertEqual(len(compare_images(reference, actual, diff)["regions"]), 2)

    def test_touching_icon_fragments_merge_without_joining_nested_boxes(self):
        from review_core import _merge_regions
        top = {"x": 696, "y": 220, "width": 32, "height": 8,
               "changedPixels": 48, "changedCells": 2}
        body = {"x": 696, "y": 228, "width": 32, "height": 25,
                "changedPixels": 162, "changedCells": 12}
        merged = _merge_regions([top.copy(), body.copy()])
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["x"], merged[0]["y"], merged[0]["width"], merged[0]["height"]),
                         (696, 220, 32, 33))
        nested = {"x": 700, "y": 230, "width": 12, "height": 12,
                  "changedPixels": 30, "changedCells": 2}
        self.assertEqual(len(_merge_regions([body.copy(), nested])), 2)

    def test_exclusion_preserves_exact_bounds_and_pixel_threshold(self):
        from PIL import Image, ImageDraw
        from review_core import compare_images
        with tempfile.TemporaryDirectory() as folder:
            reference, actual, diff = (Path(folder) / name for name in ("reference.png", "actual.png", "diff.png"))
            Image.new("RGB", (16, 16), "white").save(reference)
            image = Image.new("RGB", (16, 16), "white")
            ImageDraw.Draw(image).rectangle((0, 0, 3, 7), fill="black")
            image.save(actual)
            region = compare_images(reference, actual, diff,
                                    exclusions=[{"x": 0, "y": 0, "width": 1, "height": 8}])["regions"][0]
            self.assertEqual((region["x"], region["width"], region["changedPixels"]), (1, 3, 24))
            self.assertFalse(mostly_covered(region, [{"x": 0, "y": 0, "width": 1, "height": 8}]))
            self.assertTrue(mostly_covered(region, [{"x": 1, "y": 0, "width": 3, "height": 8}]))
            self.assertEqual(compare_images(reference, actual, diff, min_pixels=25,
                                            exclusions=[{"x": 0, "y": 0, "width": 1, "height": 8}])["regions"], [])

    def test_full_screen_difference_is_labelled_as_large(self):
        from PIL import Image
        from review_core import compare_images
        with tempfile.TemporaryDirectory() as folder:
            reference, actual, diff = (Path(folder) / name for name in ("reference.png", "actual.png", "diff.png"))
            Image.new("RGB", (20, 20), "white").save(reference)
            Image.new("RGB", (20, 20), "black").save(actual)
            region = compare_images(reference, actual, diff)["regions"][0]
            self.assertTrue(region["largeMismatch"])
            self.assertEqual(region["changedPixels"], 400)


if __name__ == "__main__":
    unittest.main()
