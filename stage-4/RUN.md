# Stage 4 exposure service

The service uses only the Python standard library.

## Build and run

From `stage-4/`:

```sh
docker build -t exposure-stage4-check .
docker run --rm -e PORT=8080 -p 8080:8080 \
  -v exposure-stage4-state:/data exposure-stage4-check
```

The container listens on port `8080`. Verify it is ready with:

```sh
curl -i http://localhost:8080/health
```

The response is HTTP 200 with `{"status":"ok"}`.

## State and configuration

The container stores state at `/data/state.json`. Mounting the named volume
`exposure-stage4-state` keeps state across container restarts and replacements.
Without a mounted volume, state remains only in that container's writable layer.

`PORT` defaults to `8080`; set it to another port and publish the same container
port, for example `-e PORT=9000 -p 9000:9000`. `STATE_FILE` defaults to
`/data/state.json`; it can be set to another writable path, for example
`-e STATE_FILE=/data/custom-state.json`. The service creates the parent
directory when saving state.

For local development without Docker, run `python3 app.py` from this directory.
The default state file is `stage-4/state.json`; override it with `STATE_FILE`
and change the listening port with `PORT`.
