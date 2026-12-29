#!/usr/bin/env python3
"""Offline server contract test; run with an image-capable Python + Tesseract."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sample.jpg"


class ServerTests(unittest.TestCase):
    def test_tools_and_image_masking(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, IMAGE_MASK_OUTPUT=tmp)
            proc = subprocess.Popen(
                ["/usr/bin/python3", str(ROOT / "server.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=env, cwd=str(ROOT),
            )

            def rpc(message):
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            try:
                init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init["result"]["serverInfo"]["name"], "image_mask")
                listed = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                names = {t["name"] for t in listed["result"]["tools"]}
                self.assertEqual(names, {"render_image", "render_tile", "render_collection", "render_panorama"})
                out = Path(tmp) / "sample-out.jpg"
                called = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "render_image",
                    "arguments": {"path": str(FIXTURE), "output_path": str(out), "inline": False},
                }})
                result = called["result"]
                self.assertFalse(result["isError"], result)
                payload = json.loads(result["content"][0]["text"])
                self.assertTrue(payload["marks_found"])
                self.assertGreater(len(payload["boxes"]), 0)
                self.assertTrue(out.is_file())
                self.assertNotEqual(out.read_bytes(), FIXTURE.read_bytes())
            finally:
                proc.stdin.close()
                proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
