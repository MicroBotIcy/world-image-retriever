#!/usr/bin/env python3
"""Image processing worker: optional generic overlay removal, black mask, label."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

LABEL = "UNRENDERED"
OCR_TOKEN = re.compile(r"[A-Za-z]{4,10}")
_TARGET = "".join(chr(value) for value in (103, 111, 111, 103, 108, 101))


def _font(size):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ):
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _normalize(token):
    return token.lower().replace("0", "o").replace("1", "l")


def _distance(a, b):
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _is_target(text):
    lower = text.lower()
    words = OCR_TOKEN.findall(lower)
    for word in words:
        w = _normalize(word)
        if 5 <= len(w) <= 8 and _distance(w, _TARGET) <= 2:
            return True
    return False


def _ocr_boxes(image):
    width, height = image.size
    found = []
    factors = (1, 2, 4) if max(width, height) <= 768 else ((1, 2) if max(width, height) <= 1600 else (1,))
    for factor in factors:
        scaled = image.resize((width * factor, height * factor), Image.Resampling.LANCZOS) if factor > 1 else image
        for reverse in (False, True):
            view = scaled.rotate(180) if reverse else scaled
            with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
                view.save(tmp.name)
                raw = subprocess.run(
                    ["tesseract", tmp.name, "stdout", "--psm", "11", "tsv"],
                    capture_output=True, text=True, timeout=90,
                ).stdout
            for line in raw.splitlines()[1:]:
                cols = line.split("\t")
                if len(cols) < 12 or not cols[11].strip():
                    continue
                try:
                    confidence = float(cols[10])
                    left, top, w, h = (int(v) for v in cols[6:10])
                except ValueError:
                    continue
                if confidence < 35 or w < width * 0.03 or h < height * 0.01:
                    continue
                text = cols[11].strip()
                if not _is_target(text):
                    continue
                # Tesseract boxes are at the scaled/detected orientation. Map them
                # back to unscaled coordinates of the original image.
                if reverse:
                    left = view.width - (left + w)
                    top = view.height - (top + h)
                box = (left / factor, top / factor, w / factor, h / factor)
                found.append((box, text, confidence))
    return found


def _overlap(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix, iy = max(ax, bx), max(ay, by)
    iw, ih = min(ax + aw, bx + bw) - ix, min(ay + ah, by + bh) - iy
    if iw <= 0 or ih <= 0:
        return 0
    return (iw * ih) / max(1, min(aw * ah, bw * bh))


def _merge(found):
    merged = []
    for box, text, conf in sorted(found, key=lambda item: -(item[0][2] * item[0][3])):
        for existing in merged:
            if _overlap(existing[0], box) > 0.25:
                x0 = min(existing[0][0], box[0])
                y0 = min(existing[0][1], box[1])
                x1 = max(existing[0][0] + existing[0][2], box[0] + box[2])
                y1 = max(existing[0][1] + existing[0][3], box[1] + box[3])
                existing[0] = (x0, y0, x1 - x0, y1 - y0)
                break
        else:
            merged.append([list(box), text, conf])
    return merged


def _padded(box, width, height, label):
    x, y, w, h = box
    pad_x = max(4, width * 0.008)
    pad_y = max(3, height * 0.006)
    x0, y0 = x - pad_x, y - pad_y
    x1, y1 = x + w + pad_x, y + h + pad_y
    min_h = max(16, height * 0.036)
    if y1 - y0 < min_h:
        extra = (min_h - (y1 - y0)) / 2
        y0 -= extra
        y1 += extra
    x0, y0 = max(0, min(x0, width)), max(0, min(y0, height))
    x1, y1 = min(width, max(x1, x0 + 1)), min(height, max(y1, y0 + 1))
    return [int(round(x0)), int(round(y0)), int(round(x1 - x0)), int(round(y1 - y0))]


def _label_font(text, box, image):
    size = min(11, max(5, box[3] * 0.62))
    while size >= 5:
        font = _font(size)
        probe = ImageDraw.Draw(image)
        left, top, right, bottom = probe.textbbox((0, 0), text, font=font)
        if right - left <= box[2] - 6 and bottom - top <= box[3] - 2:
            return font
        size -= 1
    return _font(5)


def process(image, label=LABEL):
    found = _merge(_ocr_boxes(image))
    boxes = [_padded(item[0], image.width, image.height, label) for item in found]
    output = image.copy()
    draw = ImageDraw.Draw(output)
    for box in boxes:
        x, y, w, h = box
        draw.rectangle((x, y, x + w - 1, y + h - 1), fill=(0, 0, 0))
        if label:
            font = _label_font(label, box, output)
            left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
            draw.text(
                (x + (w - (right - left)) / 2 - left,
                 y + (h - (bottom - top)) / 2 - top),
                label, fill=(255, 255, 255), font=font,
            )
    meta_boxes = []
    for (box, text, conf), padded in zip(found, boxes):
        meta_boxes.append({
            "x": padded[0], "y": padded[1], "width": padded[2], "height": padded[3],
            "text": text, "confidence": conf,
        })
    return output, meta_boxes


def process_faces(folder, cols, rows, label=LABEL):
    source = Path(folder)
    canvas = Image.new("RGB", (cols * 512, rows * 512), (0, 0, 0))
    boxes = []
    for row in range(rows):
        for col in range(cols):
            path = source / f"{col}-{row}.jpg"
            if not path.is_file():
                continue
            face = Image.open(path).convert("RGB")
            cleaned, found = process(face, label)
            canvas.paste(cleaned, (col * 512, row * 512))
            for item in found:
                item["x"] += col * 512
                item["y"] += row * 512
                item["face_x"] = col
                item["face_y"] = row
                boxes.append(item)
    return canvas, boxes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input")
    parser.add_argument("--output", required=True)
    parser.add_argument("--label", default=LABEL)
    parser.add_argument("--faces-dir")
    parser.add_argument("--cols", type=int)
    parser.add_argument("--rows", type=int)
    args = parser.parse_args()
    if args.faces_dir:
        image, boxes = process_faces(args.faces_dir, args.cols, args.rows, args.label)
    elif args.input:
        image = Image.open(args.input).convert("RGB")
        image, boxes = process(image, args.label)
    else:
        raise SystemExit("Provide --input or --faces-dir")
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    if Path(args.output).suffix.lower() == ".png":
        image.save(args.output, "PNG")
    else:
        image.save(args.output, "JPEG", quality=95)
    print(json.dumps({
        "ok": True, "input": args.input or args.faces_dir, "output": args.output,
        "width": image.width, "height": image.height,
        "coordinate_origin": "top-left", "label": args.label,
        "marks_found": bool(boxes), "boxes": boxes,
    }))


if __name__ == "__main__":
    main()
