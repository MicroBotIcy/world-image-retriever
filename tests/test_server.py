#!/usr/bin/env python3
"""Offline server contract test; run with an image-capable Python + Tesseract."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sample.jpg"
sys.path.insert(0, str(ROOT))
import server  # noqa: E402


def _make_store(path: Path, data: bytes) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE tiles (provider TEXT, z INTEGER, x INTEGER, y INTEGER, data BLOB)"
        )
        conn.execute(
            "INSERT INTO tiles (provider, z, x, y, data) VALUES (?, ?, ?, ?, ?)",
            ("google", 15, 1, 2, data),
        )
        conn.execute(
            "INSERT INTO tiles (provider, z, x, y, data) VALUES (?, ?, ?, ?, ?)",
            ("apple", 14, 3, 4, data),
        )
        conn.commit()
    finally:
        conn.close()


class ServerTests(unittest.TestCase):
    def test_gallery_photo_parser(self):
        record = {"a": ["https://lh3.googleusercontent.com/a/avatar=w40", "cafe"], "b": [
            "https://lh3.googleusercontent.com/p/PHOTO_ONE=w200-h100-k-no",
            {"nested": ["https://lh3.googleusercontent.com/p/PHOTO_TWO=w800-h600-k-no"]},
            "https://lh3.googleusercontent.com/p/PHOTO_ONE=w800-h600-k-no",
        ]}
        urls = server._gallery_photos(record, 5)
        self.assertEqual(urls, [
            "https://lh3.googleusercontent.com/p/PHOTO_ONE",
            "https://lh3.googleusercontent.com/p/PHOTO_TWO",
        ])
        self.assertEqual(len(server._gallery_photos(record, 1)), 1)

    def test_location_photos_no_photos(self):
        with tempfile.TemporaryDirectory() as tmp:
            place = {"name": "Quiet Cafe", "place_id": "ChIJ0000000000000000000000",
                     "hex_id": "0x1:0x2", "address": "Nowhere"}
            with (
                mock.patch.object(server, "OUTPUT", Path(tmp)),
                mock.patch.object(server, "_find_place", return_value=place),
                mock.patch.object(server, "_place_record", return_value={}),
            ):
                res = server.location_photos({"query": "Quiet Cafe", "inline": False})
                self.assertFalse(res["isError"], res)
                payload = json.loads(res["content"][0]["text"])
                self.assertEqual(payload["photos_found"], 0)
                self.assertEqual(payload["photos"], [])
                self.assertTrue(Path(payload["destination"]).is_dir())

    def test_location_photos_masks_downloaded_photos(self):
        import http.server
        import threading

        data = FIXTURE.read_bytes()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                place = {"name": "Photo Cafe", "place_id": "ChIJ0000000000000000000000",
                         "hex_id": "0x1:0x2", "address": "Somewhere"}
                url = "http://127.0.0.1:%d/photo.jpg" % httpd.server_address[1]
                with (
                    mock.patch.object(server, "OUTPUT", Path(tmp)),
                    mock.patch.object(server, "_find_place", return_value=place),
                    mock.patch.object(server, "_place_record", return_value={}),
                    mock.patch.object(server, "_gallery_photos", return_value=[url]),
                ):
                    res = server.location_photos({"query": "Photo Cafe", "inline": False})
                    self.assertFalse(res["isError"], res)
                    payload = json.loads(res["content"][0]["text"])
                    self.assertEqual(payload["photos_found"], 1)
                    self.assertEqual(len(payload["photos"]), 1)
                    self.assertTrue(Path(payload["photos"][0]["path"]).is_file())
        finally:
            httpd.shutdown()

    def test_tools_image_and_stored_tile_resolution(self):
        fixture_bytes = FIXTURE.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = tmp_path / "tile_store.sqlite"
            _make_store(store, fixture_bytes)
            env = dict(os.environ, IMAGE_MASK_OUTPUT=tmp, IMAGE_MASK_STORE=str(store))
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=str(ROOT),
            )

            def rpc(message):
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            try:
                init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init["result"]["serverInfo"]["name"], "world-image-retriever")

                listed = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                tools = {t["name"]: t for t in listed["result"]["tools"]}
                self.assertEqual(
                    set(tools.keys()),
                    {"render_image", "render_tile", "render_collection", "render_panorama", "location_photos"},
                )
                tile_props = tools["render_tile"]["inputSchema"]["properties"]
                self.assertEqual(tile_props["provider"]["enum"], ["primary", "secondary"])
                self.assertEqual(tile_props["provider"]["default"], "primary")
                self.assertEqual(tile_props["source"]["enum"], ["auto", "stored", "fetch"])
                self.assertEqual(tile_props["source"]["default"], "auto")

                out = tmp_path / "sample-out.jpg"
                called = rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "render_image",
                            "arguments": {"path": str(FIXTURE), "output_path": str(out), "inline": False},
                        },
                    }
                )
                result = called["result"]
                self.assertFalse(result["isError"], result)
                payload = json.loads(result["content"][0]["text"])
                self.assertTrue(payload["marks_found"])
                self.assertGreater(len(payload["boxes"]), 0)
                self.assertTrue(out.is_file())
                self.assertNotEqual(out.read_bytes(), fixture_bytes)

                # Omitted provider & source hits stored primary tile.
                primary = rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "render_tile",
                            "arguments": {"z": 15, "x": 1, "y": 2, "inline": False},
                        },
                    }
                )["result"]
                self.assertFalse(primary["isError"], primary)
                primary_payload = json.loads(primary["content"][0]["text"])
                self.assertEqual(primary_payload["provider"], "primary")
                self.assertEqual(primary_payload["source"], "stored")
                self.assertTrue(
                    (tmp_path / "tiles" / "primary" / "15" / "1" / "2-masked.jpg").is_file()
                )

                # Omitted provider & source falls back to stored secondary tile.
                secondary_auto = rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "render_tile",
                            "arguments": {"z": 14, "x": 3, "y": 4, "inline": False},
                        },
                    }
                )["result"]
                self.assertFalse(secondary_auto["isError"], secondary_auto)
                sec_payload = json.loads(secondary_auto["content"][0]["text"])
                self.assertEqual(sec_payload["provider"], "secondary")
                self.assertEqual(sec_payload["source"], "stored")
                self.assertTrue(
                    (tmp_path / "tiles" / "secondary" / "14" / "3" / "4-masked.jpg").is_file()
                )

                # Explicit secondary reads stored secondary; missing secondary errors cleanly.
                secondary_explicit = rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "render_tile",
                            "arguments": {"z": 14, "x": 3, "y": 4, "provider": "secondary", "inline": False},
                        },
                    }
                )["result"]
                self.assertFalse(secondary_explicit["isError"], secondary_explicit)

                secondary_missing = rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "render_tile",
                            "arguments": {"z": 14, "x": 9, "y": 9, "provider": "secondary", "inline": False},
                        },
                    }
                )["result"]
                self.assertTrue(secondary_missing["isError"])

                stored_missing = rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {
                            "name": "render_tile",
                            "arguments": {"z": 15, "x": 9, "y": 9, "source": "stored", "inline": False},
                        },
                    }
                )["result"]
                self.assertTrue(stored_missing["isError"])
            finally:
                if proc.stdin:
                    proc.stdin.close()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                proc.wait(timeout=10)


    def test_render_image_url(self):
        import http.server
        import threading

        data = FIXTURE.read_bytes()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                url = "http://127.0.0.1:%d/photo.jpg" % httpd.server_address[1]
                with (
                    mock.patch.object(server, "OUTPUT", Path(tmp)),
                    mock.patch.object(server, "process_bytes", return_value=(data, {"boxes": []})),
                ):
                    res = server.save_image({"image_url": url, "inline": False})
                    self.assertFalse(res["isError"], res)
                    payload = json.loads(res["content"][0]["text"])
                    self.assertTrue(Path(payload["output"]).is_file())
        finally:
            httpd.shutdown()

    def test_auto_source_falls_back_to_fetch_when_missing(self):
        fixture_bytes = FIXTURE.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = tmp_path / "tile_store.sqlite"
            _make_store(store, fixture_bytes)
            with (
                mock.patch.object(server, "STORE", store),
                mock.patch.object(server, "OUTPUT", tmp_path),
                mock.patch.object(server, "fetch_tile", return_value=fixture_bytes) as mocked_fetch,
                mock.patch.object(server, "process_bytes", return_value=(fixture_bytes, {"boxes": []})),
            ):
                res = server.save_tile({"z": 18, "x": 100, "y": 200, "inline": False})
                self.assertFalse(res["isError"])
                payload = json.loads(res["content"][0]["text"])
                self.assertEqual(payload["provider"], "primary")
                self.assertEqual(payload["source"], "fetch")
                mocked_fetch.assert_called_once_with("google", 18, 100, 200)
                self.assertTrue(
                    (tmp_path / "tiles" / "primary" / "18" / "100" / "200-masked.jpg").is_file()
                )


if __name__ == "__main__":
    unittest.main()
