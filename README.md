# world-image-retriever

Local stdio MCP server (`world-image-retriever`) that retrieves and renders images, map tiles, collections, and street panoramas. It checks the local tile store first and downloads missing tiles from the primary provider on demand. Existing source files are read-only; every rendered copy is written to the separate `output/` directory.

## Tools

- `render_image` — process a local path, base64 image, or image URL into `output/images/`.
- `render_tile` — retrieve and render one map tile (`z`, `x`, `y`). Optional `provider` (`"primary"` or `"secondary"`, default `"primary"`) and `source` (`"auto"`, `"stored"`, or `"fetch"`, default `"auto"` — reads the local tile store if present, otherwise downloads from the primary provider).
- `render_collection` — render a stored tile collection by catalog id into `output/collections/<id>/`.
- `render_panorama` — download, stitch, and render a street panorama by `pano_id` into `output/views/`.
- `location_photos` — find a place or business by `query` (name) or `lat` + `lon`, fetch its public photos if any exist (up to `limit`, default 4), mask each, and save them under `output/locations/<place>/`. Returns `found: false`/`photos_found: 0` when the listing has no photos. Most listings are businesses; no API key is needed.

## Remote deploy (Linux + Podman)

See [HANDOFF.md](HANDOFF.md) for the pull-latest, rebuild, and reconnect checklist.

```sh
./deploy/remote.sh homebeast
```

It copies the server, builds the container, and prints the SSH stdio command. From any MCP client:

```json
{
  "command": "ssh",
  "args": ["-T", "user@server", "podman run --rm -i --userns=keep-id -v /srv/image-mask/data:/app/data:ro,Z -v /srv/image-mask/output:/app/output:rw,Z localhost/world-image-retriever"]
}
```

Set `IMAGE_MASK_STORE` (default `/app/data/tile_store.sqlite`) and `IMAGE_MASK_CATALOG` (default `/app/data/.map_catalog.sqlite`) if your data lives elsewhere. Put rendered copies in a writable host directory; the container never writes to the source data.

## Local test

```sh
python3 tests/test_server.py
```

The tests use the bundled fixtures and do not need network access.
