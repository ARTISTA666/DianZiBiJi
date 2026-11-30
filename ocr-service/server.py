"""Lightweight local offline RapidOCR (PP-OCRv6 ONNX) HTTP sidecar.

Supports:
- EXIF orientation normalization & automatic 90/270 deg vertical photo rotation
- OpenCV wired-table detection with border-cleaned single-pass stitched cell OCR
  and Markdown table reconstruction
- Layout-aware reading order for non-table blocks (margin section labels and
  multi-column list separation without cross-column line bleeding)
"""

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

import cv2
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


def detect_wired_tables(img_bgr: np.ndarray) -> list[dict[str, Any]]:
    """Detect closed wired grid tables using morphological horizontal & vertical line extraction."""
    img_h, img_w = img_bgr.shape[:2]
    if img_h < 120 or img_w < 120:
        return []

    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    bw = cv2.adaptiveThreshold(
        255 - gray,
        255,
        cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY,
        25,
        -10,
    )
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, img_w // 16), 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(25, img_h // 26)))
    h_lines = cv2.dilate(cv2.erode(bw, h_kernel, iterations=1), h_kernel, iterations=1)
    v_lines = cv2.dilate(cv2.erode(bw, v_kernel, iterations=1), v_kernel, iterations=1)
    grid = cv2.bitwise_or(h_lines, v_lines)
    joints = cv2.bitwise_and(h_lines, v_lines)

    contours, _ = cv2.findContours(grid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    tables: list[dict[str, Any]] = []

    def _projection_peaks(proj: np.ndarray, thresh: float, offset: int) -> list[int]:
        idx = np.where(proj >= thresh)[0]
        if len(idx) == 0:
            return []
        groups = np.split(idx, np.where(np.diff(idx) > 10)[0] + 1)
        return [int(offset + float(g.mean())) for g in groups]

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < img_w * 0.28 or h < 55:
            continue
        # Reject full-page outer decorative borders that contain no internal grid
        n_joints, _ = cv2.connectedComponents(joints[y : y + h, x : x + w])
        if n_joints < 6:
            continue

        row_ys = _projection_peaks((h_lines[y : y + h, x : x + w] > 0).sum(axis=1), w * 0.25, y)
        col_xs = _projection_peaks((v_lines[y : y + h, x : x + w] > 0).sum(axis=0), h * 0.25, x)
        if len(row_ys) < 2 or len(col_xs) < 2:
            continue

        if row_ys[0] - y > 14:
            row_ys = [int(y)] + row_ys
        if (y + h) - row_ys[-1] > 14:
            row_ys = row_ys + [int(y + h)]
        if col_xs[0] - x > 14:
            col_xs = [int(x)] + col_xs
        if (x + w) - col_xs[-1] > 14:
            col_xs = col_xs + [int(x + w)]

        nrows = len(row_ys) - 1
        ncols = len(col_xs) - 1
        if nrows < 2 or ncols < 2 or nrows > 30 or ncols > 16:
            continue
        # Guard against large page-frame boxes spanning >85% of page height with only 1-2 giant cells
        if h > img_h * 0.85 and nrows <= 3 and ncols <= 2:
            continue

        tables.append(
            {
                "bbox": [int(x), int(y), int(x + w), int(y + h)],
                "row_ys": row_ys,
                "col_xs": col_xs,
            }
        )

    tables.sort(key=lambda t: t["bbox"][1])
    return tables


def _run_rapidocr(img_bgr: np.ndarray):
    engine = get_ocr_engine()
    with _ENGINE_LOCK:
        res = engine(img_bgr)
    boxes = list(res.boxes) if getattr(res, "boxes", None) is not None else []
    txts = list(res.txts) if getattr(res, "txts", None) is not None else []
    scores = [float(s) for s in (getattr(res, "scores", None) or [])]
    return boxes, txts, scores


def recognize_wired_table(img_bgr: np.ndarray, table: dict[str, Any]) -> tuple[list[dict[str, Any]], float]:
    """Recognize a detected wired table via border-trimmed single-pass stitched cell canvas.

    Cropping inside cell borders and spacing cells onto one clean white canvas removes black
    gridline interference and prevents cross-column text bleeding while keeping inference fast.
    """
    rys: list[int] = table["row_ys"]
    cxs: list[int] = table["col_xs"]
    nrows = len(rys) - 1
    ncols = len(cxs) - 1

    stitched_cells: dict[tuple[int, int], np.ndarray] = {}
    for ri in range(nrows):
        for ci in range(ncols):
            crop = img_bgr[rys[ri] : rys[ri + 1], cxs[ci] : cxs[ci + 1]]
            ch, cw = crop.shape[:2]
            if ch < 8 or cw < 8:
                stitched_cells[(ri, ci)] = np.full((24, 24, 3), 255, dtype=np.uint8)
                continue
            margin = max(2, min(6, min(ch, cw) // 10))
            inner = crop[margin : max(margin + 1, ch - margin), margin : max(margin + 1, cw - margin)]
            scale = 1.6 if min(inner.shape[:2]) < 70 else 1.2
            stitched_cells[(ri, ci)] = cv2.resize(
                inner, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
            )

    pad_x, pad_y = 44, 34
    col_ws = [max(stitched_cells[(ri, ci)].shape[1] for ri in range(nrows)) for ci in range(ncols)]
    row_hs = [max(stitched_cells[(ri, ci)].shape[0] for ci in range(ncols)) for ri in range(nrows)]
    canvas_w = sum(col_ws) + pad_x * (ncols + 1)
    canvas_h = sum(row_hs) + pad_y * (nrows + 1)
    canvas = np.full((canvas_h, canvas_w, 3), 255, dtype=np.uint8)

    cell_rects: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    y_cur = pad_y
    for ri in range(nrows):
        x_cur = pad_x
        for ci in range(ncols):
            cell_im = stitched_cells[(ri, ci)]
            uh, uw = cell_im.shape[:2]
            canvas[y_cur : y_cur + uh, x_cur : x_cur + uw] = cell_im
            cell_rects[(ri, ci)] = (x_cur - 12, y_cur - 12, x_cur + uw + 12, y_cur + uh + 12)
            x_cur += col_ws[ci] + pad_x
        y_cur += row_hs[ri] + pad_y

    boxes, txts, scores = _run_rapidocr(canvas)
    grid: list[list[list[tuple[float, float, str, float]]]] = [
        [[] for _ in range(ncols)] for _ in range(nrows)
    ]
    used_scores: list[float] = []
    for box, txt, sc in zip(boxes, txts, scores):
        cleaned = str(txt).strip()
        if not cleaned:
            continue
        x0, y0, x1, y1 = _box_bounds(box)
        cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        for (ri, ci), (rx0, ry0, rx1, ry1) in cell_rects.items():
            if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
                grid[ri][ci].append((cy, x0, cleaned, float(sc)))
                used_scores.append(float(sc))
                break

    md_rows: list[tuple[list[str], float]] = []
    for ri in range(nrows):
        row_cells: list[str] = []
        row_scores: list[float] = []
        for ci in range(ncols):
            entries = sorted(grid[ri][ci], key=lambda e: (e[0], e[1]))
            cell_txt = " ".join(e[2] for e in entries).replace("|", "/").strip()
            row_cells.append(cell_txt)
            row_scores.extend(e[3] for e in entries)
        if any(row_cells):
            row_conf = round(sum(row_scores) / len(row_scores), 4) if row_scores else 1.0
            md_rows.append((row_cells, row_conf))

    if not md_rows:
        return [], 0.0

    lines: list[dict[str, Any]] = []
    lines.append({"text": "| " + " | ".join(md_rows[0][0]) + " |", "confidence": md_rows[0][1]})
    lines.append({"text": "| " + " | ".join(["---"] * ncols) + " |", "confidence": md_rows[0][1]})
    for cells, rconf in md_rows[1:]:
        lines.append({"text": "| " + " | ".join(cells) + " |", "confidence": rconf})

    avg_c = round(sum(used_scores) / len(used_scores), 4) if used_scores else 1.0
    return lines, avg_c


def _find_two_column_split(line_group: list[dict[str, Any]], med_h: float) -> tuple[float, list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Detect a clear horizontal whitespace gutter splitting a line into left & right columns."""
    if len(line_group) < 2:
        return None
    ordered = sorted(line_group, key=lambda it: it["x0"])
    best_gap = -1.0
    best_idx = -1
    for i in range(len(ordered) - 1):
        gap = ordered[i + 1]["x0"] - ordered[i]["x1"]
        if gap > best_gap:
            best_gap = gap
            best_idx = i
    if best_gap < med_h * 2.4:
        return None
    left_part = ordered[: best_idx + 1]
    right_part = ordered[best_idx + 1 :]
    split_x = 0.5 * (left_part[-1]["x1"] + right_part[0]["x0"])
    return split_x, left_part, right_part


def _join_segments(segs: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(segs, key=lambda it: it["x0"])
    text = " ".join(it["text"] for it in ordered)
    avg_c = round(sum(it["confidence"] for it in ordered) / len(ordered), 4)
    return {
        "text": text,
        "confidence": avg_c,
        "y0": min(it["y0"] for it in ordered),
        "x0": min(it["x0"] for it in ordered),
        "x1": max(it["x1"] for it in ordered),
    }


def sort_reading_order(
    boxes: list[Any] | None, txts: list[str] | None, scores: list[float] | None
) -> list[dict[str, Any]]:
    """Group detected segments into layout-aware reading lines (margin labels & 2-column aware)."""
    if not txts:
        return []
    safe_boxes = list(boxes) if boxes is not None and len(boxes) == len(txts) else [None] * len(txts)
    safe_scores = (
        [float(s) for s in scores] if scores is not None and len(scores) == len(txts) else [1.0] * len(txts)
    )
    items: list[dict[str, Any]] = []
    heights: list[float] = []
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
            x0, y0, x1, y1 = 0.0, float(len(items) * 20), 100.0, float(len(items) * 20 + 18)
            cy = 0.5 * (y0 + y1)
        items.append(
            {
                "text": cleaned,
                "confidence": round(sc, 4),
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "cy": cy,
            }
        )

    if not items:
        return []

    med_h = statistics.median(heights) if heights else 20.0
    line_tol = med_h * 0.52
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

    for lg in grouped_lines:
        lg.sort(key=lambda it: it["x0"])

    # Step 1: Detach hanging left-margin section labels that overlap the tail of an indented body paragraph.
    # Purely geometric: if a line has [L, R] where R continues the immediately preceding indented line
    # (small vertical gap and aligned x0) while L sits in the far-left margin, defer L until the indented
    # paragraph finishes (next line returns toward the left margin or starts after a vertical break).
    min_x0 = min(it["x0"] for it in items)
    normalized_lines: list[list[dict[str, Any]]] = []
    deferred_margin_labels: list[list[dict[str, Any]]] = []
    prev_indent_x0: float | None = None
    prev_y1: float | None = None

    for lg in grouped_lines:
        cur_first_x0 = lg[0]["x0"]
        cur_y0 = min(it["y0"] for it in lg)
        cur_y1 = max(it["y1"] for it in lg)
        vertical_break = prev_y1 is not None and (cur_y0 - prev_y1) > med_h * 1.1

        if vertical_break:
            if deferred_margin_labels:
                normalized_lines.extend(deferred_margin_labels)
                deferred_margin_labels.clear()
            prev_indent_x0 = None

        # Flush deferred margin labels once the indented paragraph ends (x0 returns near left margin)
        if deferred_margin_labels and prev_indent_x0 is not None:
            if cur_first_x0 < prev_indent_x0 - med_h * 1.5:
                normalized_lines.extend(deferred_margin_labels)
                deferred_margin_labels.clear()
                prev_indent_x0 = None

        if len(lg) == 2 and prev_indent_x0 is not None and not vertical_break:
            left_blk, right_blk = lg[0], lg[1]
            left_is_margin = (left_blk["x0"] <= min_x0 + med_h * 1.2) and (
                (left_blk["x1"] - left_blk["x0"]) < (right_blk["x1"] - right_blk["x0"]) * 0.55
            )
            right_continues_indent = abs(right_blk["x0"] - prev_indent_x0) <= med_h * 1.25
            if left_is_margin and right_continues_indent:
                normalized_lines.append([right_blk])
                deferred_margin_labels.append([left_blk])
                prev_y1 = cur_y1
                continue

        normalized_lines.append(lg)
        prev_y1 = cur_y1
        # Track active right-indented paragraph column (e.g. body indented to the right of a left label)
        if len(lg) == 1 and cur_first_x0 > min_x0 + med_h * 2.0:
            prev_indent_x0 = cur_first_x0 if prev_indent_x0 is None else 0.5 * (prev_indent_x0 + cur_first_x0)
        elif len(lg) == 2 and lg[0]["x0"] <= min_x0 + med_h * 1.2 and lg[1]["x0"] > min_x0 + med_h * 2.0:
            # First line of a labeled paragraph (e.g. "[Label]  indented body...")
            prev_indent_x0 = lg[1]["x0"]
        else:
            prev_indent_x0 = None

    if deferred_margin_labels:
        normalized_lines.extend(deferred_margin_labels)

    # Step 2: Detect consecutive two-column blocks separated by a consistent vertical gutter
    # and read all left-column items top-to-bottom before right-column items.
    ordered: list[dict[str, Any]] = []
    i = 0
    n_lines = len(normalized_lines)
    while i < n_lines:
        split0 = _find_two_column_split(normalized_lines[i], med_h)
        if split0 is not None:
            split_x0, l0, r0 = split0
            left_col = [l0]
            right_col = [r0]
            j = i + 1
            while j < n_lines:
                sp = _find_two_column_split(normalized_lines[j], med_h)
                if sp is not None:
                    sx, lj, rj = sp
                    if lj[-1]["x1"] < split_x0 + med_h and rj[0]["x0"] > split_x0 - med_h:
                        left_col.append(lj)
                        right_col.append(rj)
                        split_x0 = 0.5 * (split_x0 + sx)
                        j += 1
                        continue
                break
            if len(left_col) >= 2:
                # Include trailing single-item rows that stay strictly inside the left column
                while j < n_lines and len(normalized_lines[j]) == 1 and normalized_lines[j][0]["x1"] < split_x0:
                    left_col.append(normalized_lines[j])
                    j += 1
                for segs in left_col:
                    joined = _join_segments(segs)
                    ordered.append({"text": joined["text"], "confidence": joined["confidence"], "y0": joined["y0"]})
                for segs in right_col:
                    joined = _join_segments(segs)
                    ordered.append({"text": joined["text"], "confidence": joined["confidence"], "y0": joined["y0"]})
                i = j
                continue

        joined = _join_segments(normalized_lines[i])
        ordered.append({"text": joined["text"], "confidence": joined["confidence"], "y0": joined["y0"]})
        i += 1

    return ordered


def recognize_image_bytes(raw_bytes: bytes, auto_rotate: bool = True) -> dict[str, Any]:
    """Run local RapidOCR with optional auto-rotation, wired-table Markdown reconstruction,
    and layout-aware reading order."""
    img_bgr = decode_image_bgr(raw_bytes)
    best_deg = 0
    best_img = img_bgr
    best_boxes, best_txts, best_scores = _run_rapidocr(img_bgr)
    best_rank = _orientation_score(best_boxes, best_scores)

    if auto_rotate and detect_vertical_orientation(best_boxes):
        for deg, k in ((90, 1), (270, 3)):
            rotated = np.ascontiguousarray(np.rot90(img_bgr, k=k))
            cand_boxes, cand_txts, cand_scores = _run_rapidocr(rotated)
            cand_rank = _orientation_score(cand_boxes, cand_scores)
            if cand_rank > best_rank:
                best_deg = deg
                best_img = rotated
                best_boxes, best_txts, best_scores = cand_boxes, cand_txts, cand_scores
                best_rank = cand_rank

    tables = detect_wired_tables(best_img)
    recognized_tables: list[tuple[float, float, list[dict[str, Any]]]] = []
    consumed_indices: set[int] = set()

    for tb in tables:
        tx0, ty0, tx1, ty1 = tb["bbox"]
        table_lines, _ = recognize_wired_table(best_img, tb)
        if not table_lines:
            continue
        recognized_tables.append((float(ty0), float(ty1), table_lines))
        for idx, box in enumerate(best_boxes):
            bx0, by0, bx1, by1 = _box_bounds(box)
            cx, cy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
            if (tx0 - 8) <= cx <= (tx1 + 8) and (ty0 - 8) <= cy <= (ty1 + 8):
                consumed_indices.add(idx)

    # Partition remaining non-table boxes into vertical zones separated by tables so
    # layout-aware ordering (deferred margin labels & two-column reading order) is preserved intact.
    recognized_tables.sort(key=lambda t: t[0])
    ordered_lines: list[dict[str, Any]] = []
    zone_top = -1e9

    def _emit_zone(y_min: float, y_max: float) -> None:
        z_boxes, z_txts, z_scores = [], [], []
        for idx, (b, t, s) in enumerate(zip(best_boxes, best_txts, best_scores)):
            if idx in consumed_indices:
                continue
            _, by0, _, by1 = _box_bounds(b)
            cy = 0.5 * (by0 + by1)
            if y_min <= cy < y_max:
                z_boxes.append(b)
                z_txts.append(t)
                z_scores.append(s)
        for ln in sort_reading_order(z_boxes, z_txts, z_scores):
            ordered_lines.append({"text": ln["text"], "confidence": ln["confidence"]})

    for ty0, ty1, t_lines in recognized_tables:
        _emit_zone(zone_top, ty0)
        ordered_lines.extend(t_lines)
        zone_top = ty1
    _emit_zone(zone_top, 1e9)

    text = "\n".join(line["text"] for line in ordered_lines)
    avg_conf = (
        round(sum(line["confidence"] for line in ordered_lines) / len(ordered_lines), 4)
        if ordered_lines
        else 0.0
    )
    return {
        "text": text,
        "engine": ENGINE_NAME,
        "rotated_degrees": best_deg,
        "avg_confidence": avg_conf,
        "line_count": len(ordered_lines),
        "table_count": len(tables),
        "lines": ordered_lines,
    }


class OcrHandler(BaseHTTPRequestHandler):
    """HTTP handler serving /health and /ocr endpoints."""

    server_version = "ElnOcrService/1.1"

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
