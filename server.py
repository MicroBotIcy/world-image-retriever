#!/usr/bin/env python3
"""MCP endpoint for masking detected overlay marks with black boxes and a label."""

import base64
import concurrent.futures as cf
import hashlib
import json
import mimetypes
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
OUTPUT = Path(os.environ.get("IMAGE_MASK_OUTPUT", str(ROOT / "output"))).resolve()
STORE = Path(os.environ.get("IMAGE_MASK_STORE", str(ROOT / "data" / "tile_store.sqlite"))).resolve()
CATALOG = Path(os.environ.get("IMAGE_MASK_CATALOG", str(ROOT / "data" / ".map_catalog.sqlite"))).resolve()
WORKER = Path(os.environ.get("IMAGE_MASK_WORKER", str(ROOT / "worker.py"))).resolve()
PROTOCOL = "2025-06-18"
NAME = "image_mask"
LABEL = "UNRENDERED"
MAX_BYTES = 40 * 1024 * 1024
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140 Safari/537.36"

LABEL_PROP = {"type": "string", "default": LABEL}
INLINE_PROP = {"type": "boolean", "default": True}

TOOLS = [
    {
        "name": "render_image",
        "description": "Mask marks in a local image or base64 image. Saves a separate cleaned copy and returns boxes plus an image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "image_base64": {"type": "string"},
                "mime_type": {"type": "string"},
                "output_path": {"type": "string"},
                "label": LABEL_PROP,
                "inline": INLINE_PROP,
            },
        },
    },
    {
        "name": "render_tile",
        "description": "Mask marks on one map tile. source=stored reads a stored tile; source=fetch downloads a fresh tile.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "z": {"type": "integer", "minimum": 0},
                "x": {"type": "integer", "minimum": 0},
                "y": {"type": "integer", "minimum": 0},
                "provider": {"type": "string", "default": "google"},
                "source": {"type": "string", "enum": ["stored", "fetch"], "default": "stored"},
                "label": LABEL_PROP,
                "inline": INLINE_PROP,
            },
            "required": ["z", "x", "y"],
        },
    },
    {
        "name": "render_collection",
        "description": "Process a stored tile collection into a separate output directory (z/x/y.jpg + metadata.json).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "destination": {"type": "string"},
                "label": LABEL_PROP,
                "limit": {"type": "integer", "minimum": 1},
                "workers": {"type": "integer", "minimum": 1, "maximum": 8, "default": 4},
            },
            "required": ["id"],
        },
    },
    {
        "name": "render_panorama",
        "description": "Fetch and stitch a panorama by pano_id, mask detected marks, and save a separate image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pano_id": {"type": "string"},
                "zoom": {"type": "integer", "minimum": 1, "maximum": 4, "default": 2},
                "label": LABEL_PROP,
                "inline": INLINE_PROP,
            },
            "required": ["pano_id"],
        },
    },
]


def result(obj, images=None, error=False):
    content = [{"type": "text", "text": json.dumps(obj, indent=2)}]
    for data, mime in images or []:
        content.append({"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime})
    return {"content": content, "isError": bool(error)}


def worker(input_path=None, output_path=None, label=LABEL, faces_dir=None, cols=0, rows=0):
    cmd = [sys.executable, str(WORKER)]
    if faces_dir:
        cmd += ["--faces-dir", str(faces_dir), "--cols", str(cols), "--rows", str(rows)]
    else:
        cmd += ["--input", str(input_path)]
    cmd += ["--output", str(output_path), "--label", label or ""]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "worker failed")
    return json.loads(proc.stdout)


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def read_tile(provider, z, x, y):
    if not STORE.is_file():
        raise ValueError("Tile store not found: %s" % STORE)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect("file:%s?mode=ro" % STORE, uri=True, timeout=30)
    try:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            "SELECT data FROM tiles WHERE provider=? AND z=? AND x=? AND y=?",
            (provider, z, x, y),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise ValueError("No stored tile at z=%d x=%d y=%d" % (z, x, y))
    return bytes(row[0])


def fetch_tile(provider, z, x, y):
    if provider == "google":
        url = "https://mt0.google.com/vt?lyrs=s&x=%d&s=&y=%d&z=%d&scale=2" % (x, y, z)
    else:
        raise ValueError("Unknown provider: %s" % provider)
    req = Request(url, headers={"User-Agent": UA, "Referer": "https://www.google.com/maps/"})
    with urlopen(req, timeout=30) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or not data.startswith(b"\xff\xd8\xff"):
        raise ValueError("Tile provider did not return a JPEG")
    return data


def process_bytes(data, label, suffix=".jpg"):
    if len(data) > MAX_BYTES:
        raise ValueError("Image too large")
    with tempfile.TemporaryDirectory(prefix="image-mask-") as tmp:
        source = Path(tmp) / ("input" + suffix)
        target = Path(tmp) / ("output" + suffix)
        source.write_bytes(data)
        meta = worker(source, target, label)
        out = target.read_bytes()
    meta["marks_found"] = bool(meta.get("boxes"))
    return out, meta


def save_image(args):
    label = args.get("label", LABEL)
    inline = args.get("inline", True)
    if args.get("image_base64"):
        data = base64.b64decode(args["image_base64"], validate=True)
        out, meta = process_bytes(data, label)
        dest = Path(args["output_path"]).resolve() if args.get("output_path") else OUTPUT / "images" / (hashlib.sha256(data).hexdigest()[:12] + "-masked.jpg")
        atomic(dest, out)
        meta["output"] = str(dest)
    else:
        source = Path(args["path"]).expanduser().resolve()
        dest = Path(args["output_path"]).resolve() if args.get("output_path") else OUTPUT / "images" / (source.stem + "-masked" + source.suffix.lower())
        if source == dest:
            raise ValueError("Output path must differ from input")
        data = source.read_bytes()
        out, meta = process_bytes(data, label, source.suffix.lower())
        atomic(dest, out)
        meta["output"] = str(dest)
    images = [(Path(meta["output"]).read_bytes(), mimetypes.guess_type(meta["output"])[0] or "image/jpeg")] if inline else None
    return result(meta, images=images)


def save_tile(args):
    z, x, y = int(args["z"]), int(args["x"]), int(args["y"])
    provider = (args.get("provider") or "google").lower()
    source = args.get("source", "stored")
    data = read_tile(provider, z, x, y) if source == "stored" else fetch_tile(provider, z, x, y)
    label = args.get("label", LABEL)
    out, meta = process_bytes(data, label)
    dest = OUTPUT / "tiles" / provider / str(z) / str(x) / ("%d-masked.jpg" % y)
    atomic(dest, out)
    meta.update({"provider": provider, "source": source, "z": z, "x": x, "y": y, "output": str(dest)})
    images = [(out, "image/jpeg")] if args.get("inline", True) else None
    return result(meta, images=images)


def save_collection(args):
    dataset_id = str(args["id"])
    conn = sqlite3.connect("file:%s?mode=ro" % CATALOG, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM downloads WHERE id=?", (dataset_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise ValueError("Unknown collection id: %s" % dataset_id)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    destination = Path(args["destination"]).resolve() if args.get("destination") else OUTPUT / "collections" / dataset_id
    destination.mkdir(parents=True, exist_ok=True)
    z = int(row["zoom"])
    provider = row["provider"]
    n = 2 ** z

    def tile_x(lon):
        return int(math.floor((float(lon) + 180.0) / 360.0 * n))

    def tile_y(lat):
        lat = math.radians(float(lat))
        return int(math.floor((1.0 - math.asinh(math.tan(lat)) / math.pi) / 2.0 * n))

    x0, x1 = tile_x(row["west"]), tile_x(row["east"])
    y0, y1 = tile_y(row["north"]), tile_y(row["south"])
    store = sqlite3.connect("file:%s?mode=ro" % STORE, uri=True, timeout=60)
    try:
        rows = store.execute(
            "SELECT x, y, data FROM tiles WHERE provider=? AND z=? "
            "AND x BETWEEN ? AND ? AND y BETWEEN ? AND ?",
            (provider, z, min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)),
        ).fetchall()
    finally:
        store.close()
    limit = args.get("limit")
    rows = [r for r in rows if not (destination / str(z) / str(r[0]) / ("%d.jpg" % r[1])).is_file()]
    if limit:
        rows = rows[:int(limit)]

    def one(item):
        tx, ty, data = item
        out, meta = process_bytes(bytes(data), args.get("label", LABEL))
        path = destination / str(z) / str(tx) / ("%d.jpg" % ty)
        atomic(path, out)
        return {"x": tx, "y": ty, "path": str(path), "boxes": len(meta.get("boxes") or [])}

    with cf.ThreadPoolExecutor(max_workers=max(1, min(int(args.get("workers", 4)), 8))) as pool:
        processed = list(pool.map(one, rows))
    meta_path = destination / "metadata.json"
    meta_path.write_text(json.dumps({
        "id": dataset_id, "provider": provider, "zoom": z,
        "tile_layout": "{z}/{x}/{y}.jpg", "processed": len(processed),
    }, indent=2))
    return result({"id": dataset_id, "destination": str(destination), "processed": len(processed), "samples": processed[:10]})


def panorama(args):
    pano_id = str(args["pano_id"])
    zoom = int(args.get("zoom", 2))
    grids = {1: (2, 1), 2: (4, 2), 3: (8, 4), 4: (16, 8)}
    cols, rows = grids[zoom]
    label = args.get("label", LABEL)

    def face(x, y):
        url = ("https://streetviewpixels-pa.googleapis.com/v1/tile"
               "?cb_client=maps_sv.tactile&panoid=%s&x=%d&y=%d&zoom=%d&nbt=1&fover=2"
               % (pano_id, x, y, zoom))
        try:
            with urlopen(Request(url, headers={"User-Agent": UA, "Referer": "https://www.google.com/maps/"}), timeout=30) as r:
                data = r.read(MAX_BYTES + 1)
            return data if data.startswith(b"\xff\xd8\xff") else None
        except Exception:
            return None

    with tempfile.TemporaryDirectory(prefix="image-mask-view-") as tmp:
        folder = Path(tmp) / "faces"
        folder.mkdir()
        with cf.ThreadPoolExecutor(max_workers=8) as pool:
            jobs = {(x, y): pool.submit(face, x, y) for y in range(rows) for x in range(cols)}
            for (x, y), job in jobs.items():
                data = job.result()
                if data:
                    (folder / ("%d-%d.jpg" % (x, y))).write_bytes(data)
        if not any(folder.iterdir()):
            raise ValueError("No panorama faces returned")
        target = Path(tmp) / "view.jpg"
        meta = worker(output_path=target, label=label, faces_dir=folder, cols=cols, rows=rows)
        out = target.read_bytes()
    dest = OUTPUT / "views" / ("%s-z%d-masked.jpg" % (re.sub(r"[^A-Za-z0-9_-]", "", pano_id)[:64], zoom))
    atomic(dest, out)
    meta.update({"output": str(dest), "pano_id": pano_id, "zoom": zoom})
    images = [(out, "image/jpeg")] if args.get("inline", True) else None
    return result(meta, images=images)


def call(name, args):
    args = args or {}
    if name == "render_image":
        return save_image(args)
    if name == "render_tile":
        return save_tile(args)
    if name == "render_collection":
        return save_collection(args)
    if name == "render_panorama":
        return panorama(args)
    return result({"error": "Unknown tool"}, error=True)


def handle(message):
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    req_id, method, params = message.get("id"), message.get("method"), message.get("params") or {}
    if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": NAME, "version": "1.0.0"},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            value = call(params.get("name"), params.get("arguments") or {})
        except Exception as exc:
            value = result({"error": "%s: %s" % (type(exc).__name__, exc)}, error=True)
        return {"jsonrpc": "2.0", "id": req_id, "result": value}
    if req_id is None:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            response = handle(json.loads(line))
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
