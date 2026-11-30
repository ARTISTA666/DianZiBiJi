"""Lightweight local offline RapidOCR (PP-OCRv6 ONNX) HTTP sidecar."""

from __future__ import annotations

import base64
import binascii
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import statistics
import threading
from typing import Any

import numpy as np
from PIL import Image, ImageOps
from rapidocr import RapidOCR


MAX_IMAGE_BYTES = 64 * 1024 * 1024
ENGINE_NAME = "rapidocr:pp-ocrv6"

_ENGINE_LOCK = threading.Lock()
_OCR_ENGINE: RapidOCR | None = None


def get_ocr_engine() -> RapidOCR:
    """Lazily initialize and cache the shared RapidOCR ONNX instance."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        with _ENGINE_LOCK:
            if _OCR_ENGINE is None:
                _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def decode_image_bgr(raw_bytes: bytes) -> np.ndarray:
    """Decode raw image bytes with EXIF orientation applied and alpha flattened onto white."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            img = Image.alpha_composite(white, rgba).convert("RGB")
        else:
            img = img.convert("RGB")
        rgb = np.array(img, dtype=np.uint8)
    # Convert RGB -> BGR for OpenCV/RapidOCR
    return rgb[:, :, ::-1].copy()


def _box_bounds(box: Any) -> tuple[float, float, float, float]:
    xs = [float(pt[0]) for pt in box]
    ys = [float(pt[1]) for pt in box]
    return min(xs), min(ys), max(xs), max(ys)


def detect_vertical_orientation(boxes: list[Any] | None) -> bool:
    """Return True when detected text boxes are predominantly vertically oriented (90/270 deg)."""
    if not boxes or len(boxes) < 2:
        return False
    vertical = 0
    horizontal = 0
    for box in boxes:
        x0, y0, x1, y1 = _box_bounds(box)
        w = max(x1 - x0, 1.0)
        h = max(y1 - y0, 1.0)
        if h > w * 1.35:
            vertical += 1
        elif w > h * 1.15:
            horizontal += 1
    return vertical > horizontal and vertical >= max(2, len(boxes) // 2)


def _orientation_score(boxes: list[Any] | None, scores: list[float] | None) -> float:
    if not boxes or not scores:
        return -1.0
    horiz = 0
    for box in boxes:
        x0, y0, x1, y1 = _box_bounds(box)
        if (x1 - x0) > (y1 - y0) * 1.1:
            horiz += 1
    horiz_ratio = horiz / max(len(boxes), 1)
    avg_conf = sum(float(s) for s in scores) / max(len(scores), 1)
    return horiz_ratio * 10.0 + avg_conf


def sort_reading_order(
    boxes: list[Any] | None, txts: list[str] | None, scores: list[float] | None
) -> list[dict[str, Any]]:
    """Group detected segments into reading lines (top-to-bottom, left-to-right)."""
    if not txts:
        return []
    safe_boxes = list(boxes) if boxes is not None and len(boxes) == len(txts) else [None] * len(txts)
    safe_scores = (
        [float(s) for s in scores] if scores is not None and len(scores) == len(txts) else [1.0] * len(txts)
    )
    items = []
    heights = []
    for box, txt, sc in zip(safe_boxes, txts, safe_scores):
        cleaned = str(txt).strip()
        if not cleaned:
            continue
        if box is not None:
            x0, y0, x1, y1 = _box_bounds(box)
            cy = 0.5 * (y0 + y1)
            h = max(y1 - y0, 1.0)
            heights.append(h)
        else:
            x0, cy = 0.0, float(len(items) * 20)
        items.append({"text": cleaned, "confidence": round(sc, 4), "x0": x0, "cy": cy})

    if not items:
        return []

    line_tol = (statistics.median(heights) * 0.5) if heights else 10.0
    items.sort(key=lambda item: (item["cy"], item["x0"]))

    grouped_lines: list[list[dict[str, Any]]] = []
    for item in items:
        if not grouped_lines:
            grouped_lines.append([item])
            continue
        last_line = grouped_lines[-1]
        mean_cy = sum(it["cy"] for it in last_line) / len(last_line)
        if abs(item["cy"] - mean_cy) <= line_tol:
            last_line.append(item)
        else:
            grouped_lines.append([item])

    ordered: list[dict[str, Any]] = []
    for line in grouped_lines:
        line.sort(key=lambda it: it["x0"])
        if len(line) == 1:
            ordered.append({"text": line[0]["text"], "confidence": line[0]["confidence"]})
        else:
            joined = " ".join(it["text"] for it in line)
            avg_c = sum(it["confidence"] for it in line) / len(line)
            ordered.append({"text": joined, "confidence": round(avg_c, 4)})
    return ordered


def _run_rapidocr(img_bgr: np.ndarray):
    engine = get_ocr_engine()
    with _ENGINE_LOCK:
        res = engine(img_bgr)
    boxes = list(res.boxes) if getattr(res, "boxes", None) is not None else []
    txts = list(res.txts) if getattr(res, "txts", None) is not None else []
    scores = [float(s) for s in (getattr(res, "scores", None) or [])]
    return boxes, txts, scores


def recognize_image_bytes(raw_bytes: bytes, auto_rotate: bool = True) -> dict[str, Any]:
    """Run local RapidOCR on raw image bytes with optional 90/270 auto-rotation."""
    img_bgr = decode_image_bgr(raw_bytes)
    best_deg = 0
    best_boxes, best_txts, best_scores = _run_rapidocr(img_bgr)
    best_rank = _orientation_score(best_boxes, best_scores)

    if auto_rotate and detect_vertical_orientation(best_boxes):
        # Try 90 deg CCW (PIL/np k=1) and 270 deg CCW / 90 deg CW (np k=3)
        for deg, k in ((90, 1), (270, 3)):
            rotated = np.ascontiguousarray(np.rot90(img_bgr, k=k))
            cand_boxes, cand_txts, cand_scores = _run_rapidocr(rotated)
            cand_rank = _orientation_score(cand_boxes, cand_scores)
            if cand_rank > best_rank:
                best_deg = deg
                best_boxes, best_txts, best_scores = cand_boxes, cand_txts, cand_scores
                best_rank = cand_rank

    lines = sort_reading_order(best_boxes, best_txts, best_scores)
    text = "\n".join(line["text"] for line in lines)
    avg_conf = (
        round(sum(line["confidence"] for line in lines) / len(lines), 4) if lines else 0.0
    )
    return {
        "text": text,
        "engine": ENGINE_NAME,
        "rotated_degrees": best_deg,
        "avg_confidence": avg_conf,
        "line_count": len(lines),
        "lines": lines,
    }


class OcrHandler(BaseHTTPRequestHandler):
    """HTTP handler serving /health and /ocr endpoints."""

    server_version = "ElnOcrService/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "engine": ENGINE_NAME})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"detail": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/ocr":
            self._send_json(HTTPStatus.NOT_FOUND, {"detail": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": "Invalid Content-Length"})
            return
        if length <= 0 or length > MAX_IMAGE_BYTES * 2:
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": "Request body size out of bounds"})
            return
        raw_body = self.rfile.read(length)
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": "Invalid JSON body"})
            return

        image_b64 = data.get("image_base64")
        if not isinstance(image_b64, str) or not image_b64.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": "Missing image_base64"})
            return
        try:
            raw_bytes = base64.b64decode(image_b64, validate=True)
        except (binascii.Error, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"detail": "Invalid base64 image payload"})
            return
        if len(raw_bytes) > MAX_IMAGE_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"detail": "Image too large"})
            return

        auto_rotate = bool(data.get("auto_rotate", True))
        try:
            result = recognize_image_bytes(raw_bytes, auto_rotate=auto_rotate)
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"detail": f"OCR failed: {exc}"})
            return
        self._send_json(HTTPStatus.OK, result)


def main() -> None:
    host = os.environ.get("OCR_BIND_HOST", "0.0.0.0")
    port = int(os.environ.get("OCR_BIND_PORT", "8090"))
    # Warm up ONNX models before accepting requests so healthcheck reflects readiness.
    get_ocr_engine()
    server = ThreadingHTTPServer((host, port), OcrHandler)
    print(f"OCR service listening on {host}:{port} ({ENGINE_NAME})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
