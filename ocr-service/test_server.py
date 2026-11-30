"""Unit tests for the local RapidOCR sidecar server."""

from __future__ import annotations

import base64
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server  # noqa: E402


class TestOcrServiceHelpers(unittest.TestCase):
    def test_detect_vertical_orientation(self) -> None:
        horiz_boxes = [
            [[10, 10], [210, 10], [210, 40], [10, 40]],
            [[10, 60], [220, 60], [220, 90], [10, 90]],
        ]
        vert_boxes = [
            [[10, 10], [40, 10], [40, 220], [10, 220]],
            [[60, 10], [90, 10], [90, 230], [60, 230]],
        ]
        self.assertFalse(server.detect_vertical_orientation(horiz_boxes))
        self.assertTrue(server.detect_vertical_orientation(vert_boxes))

    def test_sort_reading_order_groups_same_line_left_to_right(self) -> None:
        boxes = [
            [[220, 18], [340, 18], [340, 44], [220, 44]],
            [[10, 58], [180, 58], [180, 84], [10, 84]],
            [[15, 20], [160, 20], [160, 46], [15, 46]],
        ]
        txts = ["李勋", "课题：外泌体", "实验员"]
        scores = [0.95, 0.91, 0.93]
        lines = server.sort_reading_order(boxes, txts, scores)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["text"], "实验员 李勋")
        self.assertEqual(lines[1]["text"], "课题：外泌体")

    def test_decode_image_flattens_alpha_to_white(self) -> None:
        im = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        bgr = server.decode_image_bgr(buf.getvalue())
        self.assertEqual(bgr.shape, (32, 32, 3))
        self.assertTrue((bgr == 255).all())


class TestOcrHttpEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.OcrHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_health_endpoint(self) -> None:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["engine"], server.ENGINE_NAME)

    def test_ocr_rejects_invalid_base64(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/ocr",
            data=json.dumps({"image_base64": "%%%invalid%%%"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_ocr_endpoint_returns_recognized_payload(self) -> None:
        im = Image.new("RGB", (240, 80), (255, 255, 255))
        ImageDraw.Draw(im).text((12, 24), "PBS 200uL", fill=(0, 0, 0))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        fake_boxes = [[[10, 20], [180, 20], [180, 50], [10, 50]]]
        with mock.patch.object(
            server,
            "_run_rapidocr",
            return_value=(fake_boxes, ["PBS 200uL"], [0.96]),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/ocr",
                data=json.dumps({"image_base64": b64, "auto_rotate": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["text"], "PBS 200uL")
                self.assertEqual(payload["engine"], "rapidocr:pp-ocrv6")
                self.assertEqual(payload["rotated_degrees"], 0)
                self.assertAlmostEqual(payload["avg_confidence"], 0.96, places=4)


if __name__ == "__main__":
    unittest.main()
