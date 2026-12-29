# image mask MCP

Local stdio MCP server that processes images, map tiles and street panoramas. It detects small repeating marks with Tesseract OCR, covers each detected area with a black box, and draws `UNRENDERED` on top. Existing images are read-only; every processed copy is written to the separate `output/` directory.

## Tools

- `render_image` — process a local path or base64 image.
- `render_tile` — process one tile (`source: "stored"` reads SQLite; `source: "fetch"` downloads it).
- `render_collection` — process a tile collection by catalog id into `output/collections/<id>/`.
- `render_panorama` — fetch and stitch a street panorama by `pano_id` into `output/views/`.

## Remote deploy (Linux + Podman)

```sh
./deploy/remote.sh homebeast
```

It copies the server, builds the container, and prints the SSH stdio command. From any MCP client:

```json
{
  "command": "ssh",
  "args": ["-T", "user@server", "podman run --rm -i --userns=keep-id -v /srv/image-mask/data:/app/data:ro,Z -v /srv/image-mask/output:/app/output:rw,Z localhost/image-mask-mcp"]
}
```

Set `IMAGE_MASK_STORE` (default `/app/data/tile_store.sqlite`) and `IMAGE_MASK_CATALOG` (default `/app/data/.map_catalog.sqlite`) if your data lives elsewhere. Put processed copies in a writable host directory; the container never writes to the source data.

## Local test

```sh
python3 tests/test_server.py
```

The tests use the bundled fixtures and do not need network access.
