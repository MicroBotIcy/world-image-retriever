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
import urllib.parse
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
OUTPUT = Path(os.environ.get("IMAGE_MASK_OUTPUT", str(ROOT / "output"))).resolve()
STORE = Path(os.environ.get("IMAGE_MASK_STORE", str(ROOT / "data" / "tile_store.sqlite"))).resolve()
CATALOG = Path(os.environ.get("IMAGE_MASK_CATALOG", str(ROOT / "data" / ".map_catalog.sqlite"))).resolve()
WORKER = Path(os.environ.get("IMAGE_MASK_WORKER", str(ROOT / "worker.py"))).resolve()
PROTOCOL = "2025-06-18"
NAME = "world-image-retriever"
LABEL = "UNRENDERED"
MAX_BYTES = 40 * 1024 * 1024
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140 Safari/537.36"

PROVIDER_TO_DB = {
    "primary": "google",
    "secondary": "apple",
    "google": "google",
    "apple": "apple",
}
DB_TO_PROVIDER = {
    "google": "primary",
    "apple": "secondary",
}

LABEL_PROP = {"type": "string", "default": LABEL}
INLINE_PROP = {"type": "boolean", "default": True}

TOOLS = [
    {
        "name": "render_image",
        "description": "Process a local, base64 or URL image, save a separate rendered copy under output/, and return metadata plus an image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "image_base64": {"type": "string"},
                "mime_type": {"type": "string"},
                "image_url": {"type": "string"},
                "output_path": {"type": "string"},
                "label": LABEL_PROP,
                "inline": INLINE_PROP,
            },
        },
    },
    {
        "name": "render_tile",
        "description": "Retrieve and render one map tile. Defaults to the local tile store if present (source=auto), otherwise downloads from the primary provider.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "z": {"type": "integer", "minimum": 0},
                "x": {"type": "integer", "minimum": 0},
                "y": {"type": "integer", "minimum": 0},
                "provider": {"type": "string", "enum": ["primary", "secondary"], "default": "primary"},
                "source": {"type": "string", "enum": ["auto", "stored", "fetch"], "default": "auto"},
                "label": LABEL_PROP,
                "inline": INLINE_PROP,
            },
            "required": ["z", "x", "y"],
        },
    },
    {
        "name": "render_collection",
        "description": "Render a stored tile collection by catalog id into a separate output directory (z/x/y.jpg + metadata.json).",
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
        "description": "Download, stitch, and render a street panorama by pano_id into a separate image under output/views/.",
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
    {
        "name": "location_photos",
        "description": (
            "Find a place or business by name or coordinates, fetch its public photos if any exist, "
            "mask each photo, and save separate rendered copies under output/locations/. "
            "Most listings are businesses; places with no photos return an empty list. "
            "Provide query, or both lat and lon. No API key required."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Place or business name to search for"},
                "lat": {"type": "number", "description": "Latitude for a coordinate lookup"},
                "lon": {"type": "number", "description": "Longitude for a coordinate lookup"},
                "limit": {
                    "type": "integer", "minimum": 1, "maximum": 10, "default": 4,
                    "description": "Maximum photos to fetch and render",
                },
                "label": LABEL_PROP,
                "inline": INLINE_PROP,
            },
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


def resolve_provider(raw):
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    db = PROVIDER_TO_DB.get(text)
    if not db:
        raise ValueError("Unknown provider: %s" % raw)
    return DB_TO_PROVIDER[db], db


def try_read_tile(db_provider, z, x, y):
    if not STORE.is_file():
        return None
    conn = sqlite3.connect("file:%s?mode=ro" % STORE, uri=True, timeout=30)
    try:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            "SELECT data FROM tiles WHERE provider=? AND z=? AND x=? AND y=?",
            (db_provider, z, x, y),
        ).fetchone()
    finally:
        conn.close()
    return bytes(row[0]) if row else None


def read_tile(provider, z, x, y):
    _, db = resolve_provider(provider) or ("primary", "google")
    if not STORE.is_file():
        raise ValueError("Tile store not found: %s" % STORE)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    data = try_read_tile(db, z, x, y)
    if data is None:
        raise ValueError("No stored tile at z=%d x=%d y=%d" % (z, x, y))
    return data


def fetch_tile(provider, z, x, y):
    _, db = resolve_provider(provider) or ("primary", "google")
    if db == "google":
        url = "https://mt0.google.com/vt?lyrs=s&x=%d&s=&y=%d&z=%d&scale=2" % (x, y, z)
    else:
        raise ValueError("Live fetch is only supported for primary provider")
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
    sources = [name for name in ("path", "image_base64", "image_url") if args.get(name)]
    if len(sources) > 1:
        raise ValueError("Provide only one of path, image_base64 or image_url")
    if args.get("image_base64") or args.get("image_url"):
        if args.get("image_base64"):
            data = base64.b64decode(args["image_base64"], validate=True)
        else:
            url = str(args["image_url"])
            if not url.lower().startswith(("https://", "http://")):
                raise ValueError("image_url must be an http(s) URL")
            req = Request(url, headers={"User-Agent": UA, "Accept": "image/jpeg,image/png,image/*"})
            with urlopen(req, timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("Downloaded image is too large")
        out, meta = process_bytes(data, label)
        dest = Path(args["output_path"]).resolve() if args.get("output_path") else OUTPUT / "images" / (hashlib.sha256(data).hexdigest()[:12] + "-masked.jpg")
        atomic(dest, out)
        meta["output"] = str(dest)
    else:
        if not args.get("path"):
            raise ValueError("Provide path, image_base64 or image_url")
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
    explicit = resolve_provider(args.get("provider"))
    requested_source = (args.get("source") or "auto").strip().lower()
    if requested_source not in ("auto", "stored", "fetch"):
        raise ValueError("Unknown source: %s" % requested_source)
    candidates = [explicit] if explicit else [("primary", "google"), ("secondary", "apple")]
    data = None
    used_provider = None
    used_source = None

    if requested_source == "stored":
        if not STORE.is_file():
            raise ValueError("Tile store not found: %s" % STORE)
        for pub, db in candidates:
            found = try_read_tile(db, z, x, y)
            if found is not None:
                data, used_provider, used_source = found, pub, "stored"
                break
        if data is None:
            raise ValueError("No stored tile at z=%d x=%d y=%d" % (z, x, y))
    elif requested_source == "fetch":
        used_provider, db = explicit or ("primary", "google")
        data = fetch_tile(db, z, x, y)
        used_source = "fetch"
    else:
        for pub, db in candidates:
            found = try_read_tile(db, z, x, y)
            if found is not None:
                data, used_provider, used_source = found, pub, "stored"
                break
        if data is None:
            if explicit and explicit[0] == "secondary":
                raise ValueError("No stored secondary tile at z=%d x=%d y=%d" % (z, x, y))
            data = fetch_tile("google", z, x, y)
            used_provider, used_source = "primary", "fetch"

    label = args.get("label", LABEL)
    out, meta = process_bytes(data, label)
    dest = OUTPUT / "tiles" / used_provider / str(z) / str(x) / ("%d-masked.jpg" % y)
    atomic(dest, out)
    meta.update({"provider": used_provider, "source": used_source, "z": z, "x": x, "y": y, "output": str(dest)})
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
    db_provider = row["provider"]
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
            (db_provider, z, min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)),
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
        "id": dataset_id, "provider": DB_TO_PROVIDER.get(db_provider, db_provider), "zoom": z,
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


def _maps_request(url, payload, timeout=30):
    headers = {
        "User-Agent": UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.google.com/maps/",
    }
    if payload is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
    request = Request(url, data=payload, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        raw = response.read(2_000_000 + 1).decode("utf-8", "replace")
    if len(raw) > 2_000_000:
        raise ValueError("Lookup response too large")
    if raw.startswith(")]}'"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw[4:]
    return json.loads(raw)


def _find_place(query, lat, lon, limit=5, has_coordinates=True):
    """Resolve a place name or coordinate to a business record (no key, no account)."""
    encoded_query = urllib.parse.quote(str(query).replace("*", "*2A").replace("!", "*21"), safe="")
    viewport = 6634.902757720493 if has_coordinates else 20_000_000.0
    pb = (
        "!1s%s!4m8!1m3!1d%s!2d%s!3d%s!3m2!1i1024!2i768!4f13.1!7i%d!10b1"
        % (encoded_query, viewport, lon, lat, max(1, min(int(limit), 20)))
    )
    url = (
        "https://www.google.com/search?tbm=map&authuser=0&hl=en&gl=us&q="
        + urllib.parse.quote_plus(str(query))
        + "&pb=" + pb
    )
    data = _maps_request(url, None)
    for entry in (data[0][1] if data and len(data[0]) > 1 else []):
        if not isinstance(entry, list) or len(entry) <= 14 or not isinstance(entry[14], list):
            continue
        place = entry[14]
        hex_id = place[10] if len(place) > 10 else None
        place_id = place[78] if len(place) > 78 else None
        name = place[11] if len(place) > 11 else None
        if isinstance(hex_id, str) and isinstance(place_id, str) and isinstance(name, str):
            return {"name": name, "place_id": place_id, "hex_id": hex_id,
                    "address": place[18] if len(place) > 18 else None}
    return None


def _place_record(place, lat, lon):
    """Fetch the public business record that carries the photo gallery."""
    name = place["name"]
    hex_id = place["hex_id"]
    place_id = place["place_id"]
    encoded_name = urllib.parse.quote(name.replace("*", "*2A").replace("!", "*21"), safe="")
    pb = (
        "!1m22!1s%s!3m12!1m3!1d898976.2597!2d%s!3d%s!2m3!1f0.0!2f0.0!3f0.0"
        "!3m2!1i1024!2i768!4f13.1!4m2!3d%s!4d%s!15m4!1m3!1s%s!4s!5s%s!6s%s"
        "!12m4!2m3!1i360!2i120!4i8!13m57!2m2!1i203!2i100!3m2!2i4!5b1"
        "!6m6!1m2!1i86!2i86!1m2!1i408!2i240!7m33!1m3!1e1!2b0!3e3!1m3!1e2!2b1!3e2"
        "!1m3!1e2!2b0!3e3!1m3!1e8!2b0!3e3!1m3!1e10!2b0!3e3!1m3!1e10!2b1!3e2"
        "!1m3!1e10!2b0!3e4!1m3!1e9!2b1!3e2!2b1!9b0!15m8!1m7!1m2!1m1!1e2!2m2!1i195!2i195!3i20"
        "!14m2!1s!7e81!15m111!1m29!4e2!13m9!2b1!3b1!4b1!6i1!8b1!9b1!14b1!20b1!25b1"
        "!18m17!3b1!4b1!5b1!6b1!9b1!13b1!14b1!17b1!20b1!21b1!22b1!30b1!32b1!33m1!1b1!34b1!36e2"
        "!10m1!8e3!11m1!3e1!17b1!20m2!1e3!1e6!24b1!25b1!26b1!27b1!29b1!30m1!2b1!36b1!37b1"
        "!39m3!2m2!2i1!3i1!43b1!52b1!54m1!1b1!55b1!56m1!1b1!61m2!1m1!1e1!65m5!3m4!1m3!1m2!1i224!2i298"
        "!72m22!1m8!2b1!5b1!7b1!12m4!1b1!2b1!4m1!1e1!4b1!8m10!1m6!4m1!1e1!4m1!1e3!4m1!1e4"
        "!3sother_user_google_review_posts__and__hotel_and_vr_partner_review_posts!6m1!1e1!9b1!89b1"
        "!90m2!1m1!1e2!98m3!1b1!2b1!3b1!103b1!113b1!114m3!1b1!2m1!1b1!117b1!122m1!1b1!126b1!127b1!128m1!1b0"
        "!21m0!22m2!1e81!8e4!29m0!30m6!3b1!6m1!2b1!7m1!2b1!9b1!34m5!7b1!10b1!14b1!15m1!1b0!37i785"
        "!39s%s!40b1!41b1"
        % (hex_id, lon, lat, lat, lon, hex_id, place_id, encoded_name, encoded_name)
    )
    url = (
        "https://www.google.com/maps/preview/place?authuser=0&hl=en&gl=us&pb="
        + pb + "&q=" + urllib.parse.quote(name, safe="")
    )
    return _maps_request(url, None)


def _gallery_photos(record, limit):
    """Extract distinct public business-gallery photo URLs from the record."""
    urls = []

    def walk(value):
        if len(urls) >= limit:
            return
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str) and "googleusercontent.com/" in value:
            url = value.split(" ", 1)[0]
            if "/a/" in url or "/a-/" in url or "/photo.jpg" in url or "ogw/default-user" in url:
                return
            base = url.split("=", 1)[0]
            if base and base not in urls:
                urls.append(base)

    walk(record)
    return urls[:limit]


def location_photos(args):
    query = (args.get("query") or "").strip()
    lat, lon = args.get("lat"), args.get("lon")
    if not query and (lat is None or lon is None):
        raise ValueError("Provide query or both lat and lon")
    has_coordinates = lat is not None and lon is not None
    lat = float(lat) if lat is not None else 0.0
    lon = float(lon) if lon is not None else 0.0
    limit = max(1, min(int(args.get("limit", 4)), 10))
    label = args.get("label", LABEL)
    inline = args.get("inline", True)
    place = _find_place(query, lat, lon, limit=min(limit, 5), has_coordinates=has_coordinates)
    if not place:
        return result({"found": False, "photos_found": 0, "photos": []})
    record = _place_record(place, lat, lon)
    urls = _gallery_photos(record, limit)
    slug = re.sub(r"[^A-Za-z0-9_-]", "-", place["name"]).strip("-").lower()[:48] or "place"
    destination = OUTPUT / "locations" / slug
    destination.mkdir(parents=True, exist_ok=True)
    photos = []
    for index, url in enumerate(urls):
        req = Request(url + "=w1600-h1200-k-no", headers={
            "User-Agent": UA, "Referer": "https://www.google.com/maps/",
        })
        try:
            with urlopen(req, timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES or not (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG")):
                continue
            out, meta = process_bytes(data, label)
            path = destination / ("%02d-masked.jpg" % index)
            atomic(path, out)
            photos.append({"path": str(path), "url": url, "boxes": len(meta.get("boxes") or []),
                           "marks_found": meta.get("marks_found", False)})
        except Exception:
            continue
    metadata = {"place": place, "photos_found": len(urls), "photos": photos,
                "destination": str(destination)}
    (destination / "metadata.json").write_text(json.dumps(metadata, indent=2))
    if inline and photos:
        metadata["_images"] = [(Path(p["path"]).read_bytes(), "image/jpeg") for p in photos]
    images = metadata.pop("_images", None)
    return result(metadata, images=images)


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
    if name == "location_photos":
        return location_photos(args)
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
