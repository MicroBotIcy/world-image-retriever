# Pull latest and redeploy

Repo: https://github.com/MicroBotIcy/world-image-retriever

The server changed after its first deployment. Pull the latest `main`, rebuild the
container on the target host, and reconnect the MCP client so its tool list refreshes.

## 1. Grab the latest

```sh
git clone https://github.com/MicroBotIcy/world-image-retriever.git
cd world-image-retriever
git checkout main
git pull --ff-only origin main
```

If you already have a checkout, just `git fetch origin && git checkout main && git pull --ff-only origin main` there.

## 2. Redeploy on homebeast

```sh
./deploy/remote.sh agent@homebeast
```

This copies the current server files to `/srv/image-mask` and rebuilds
`localhost/world-image-retriever` (it also refreshes the old
`localhost/image-mask-mcp` tag for compatibility). Keep any existing
`/srv/image-mask/data` and `/srv/image-mask/output`.

## 3. Reconnect the MCP client

Launch over SSH stdio with the rebuilt image, for example:

```sh
ssh -T agent@homebeast "podman run --rm -i --userns=keep-id \
  -v /srv/image-mask/data:/app/data:ro,Z \
  -v /srv/image-mask/output:/app/output:rw,Z \
  localhost/world-image-retriever"
```

If your config still uses `localhost/image-mask-mcp`, either switch it to
`localhost/world-image-retriever` or keep it — the old tag was refreshed too.
Restart/reconnect the MCP connection so `tools/list` is re-read.

## 4. Quick checks

`tools/list` should now include:

- `render_image` (local path, base64, or `image_url`)
- `render_tile`
- `render_collection`
- `render_panorama`
- `location_photos`

Try a location lookup:

```json
{"name":"location_photos","arguments":{"query":"Perth Town Hall Australia","limit":2,"inline":false}}
```

It should return the place and saved photo paths under
`/srv/image-mask/output/locations/<place>/`, or `photos_found: 0` when the
listing has no photos.

If `/srv/image-mask/data` has no `tile_store.sqlite` / `.map_catalog.sqlite`,
`render_tile` with `source: "auto"` still fetches a live tile; stored-tile and
collection tools need those files copied to `/srv/image-mask/data`.

All rendered copies go under `/srv/image-mask/output`; original images and the
source tile store are never modified.
