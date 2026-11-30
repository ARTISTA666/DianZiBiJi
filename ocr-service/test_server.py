"""Unit tests for the local RapidOCR sidecar server."""

from __future__ import annotations

import base64
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request

import cv2
import numpy as np
from PIL import Image, ImageDraw

# Ensure ocr-service/server.py can be imported without requiring rapidocr on host python
sys.path.insert(0, str(Path(__file__).resolve().parent))
if "rapidocr" not in sys.modules:
    sys.modules["rapidocr"] = SimpleNamespace(RapidOCR=object)

import server  # noqa: E402


def _rect_box(x0: float, y0: float, x1: float, y1: float) -> list[list[float]]:
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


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

    def test_sort_reading_order_detaches_hanging_margin_label(self) -> None:
        boxes = [
            _rect_box(303, 720, 777, 775),  # previous section indented last line (large gap below)
            _rect_box(89, 964, 287, 1018),
            _rect_box(297, 964, 1247, 1035),
            _rect_box(301, 1040, 1244, 1100),
            _rect_box(285, 1110, 1267, 1190),
            _rect_box(72, 1135, 270, 1185),  # left-margin section title overlapping tail of paragraph
            _rect_box(421, 1200, 1278, 1260),
            _rect_box(89, 1300, 970, 1360),  # new paragraph starts back at left margin
        ]
        txts = [
            "2.了解PCR技术的诊断应用",
            "【实验原理】",
            "第一行正文内容",
            "第二行正文内容",
            "第三行延伸步骤正文",
            "【实验试剂】",
            "最后一行补全句子。",
            "1.PCR反应混合物",
        ]
        scores = [0.99] * len(txts)

        lines = server.sort_reading_order(boxes, txts, scores)
        texts = [ln["text"] for ln in lines]

        self.assertEqual(
            texts,
            [
                "2.了解PCR技术的诊断应用",
                "【实验原理】 第一行正文内容",
                "第二行正文内容",
                "第三行延伸步骤正文",
                "最后一行补全句子。",
                "【实验试剂】",
                "1.PCR反应混合物",
            ],
        )

    def test_sort_reading_order_splits_two_column_list_without_bleeding(self) -> None:
        boxes = [
            _rect_box(82, 100, 251, 158),
            _rect_box(576, 105, 781, 162),
            _rect_box(84, 175, 251, 232),
            _rect_box(571, 180, 791, 238),
            _rect_box(89, 250, 381, 308),
        ]
        txts = ["3.双蒸水", "6.阳性对照", "4.琼脂糖", "7.阴性对照", "5.TBE电泳缓冲液"]
        scores = [0.95] * len(txts)

        lines = server.sort_reading_order(boxes, txts, scores)
        texts = [ln["text"] for ln in lines]
        self.assertEqual(
            texts,
            ["3.双蒸水", "4.琼脂糖", "5.TBE电泳缓冲液", "6.阳性对照", "7.阴性对照"],
        )

    def test_detect_wired_tables_finds_grid_and_skips_plain_text(self) -> None:
        canvas = np.full((600, 800, 3), 255, dtype=np.uint8)
        for y in (80, 160, 240, 320):
            cv2.line(canvas, (100, y), (700, y), (20, 20, 20), 2)
        for x in (100, 400, 700):
            cv2.line(canvas, (x, 80), (x, 320), (20, 20, 20), 2)

        tables = server.detect_wired_tables(canvas)
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0]["row_ys"]), 4)
        self.assertEqual(len(tables[0]["col_xs"]), 3)

        blank = np.full((600, 800, 3), 255, dtype=np.uint8)
        self.assertEqual(server.detect_wired_tables(blank), [])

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
                self.assertEqual(payload["engine"], server.ENGINE_NAME)
                self.assertEqual(payload["rotated_degrees"], 0)
                self.assertAlmostEqual(payload["avg_confidence"], 0.96, places=4)


if __name__ == "__main__":
    unittest.main()
