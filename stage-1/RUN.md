# Exposure Stage 1

Build and start the HTTP service with a persistent data volume:

```sh
docker build -t exposure-stage-1 .
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-data:/data exposure-stage-1
```

The service listens on `PORT` (default `8080`). The JSON state and its private
export-signing key are stored at `/data/exposure.json` and
`/data/exposure.json.key`; keep the mounted volume to preserve state and valid
export/import signatures across container restarts. The image uses only the
Python standard library at runtime and makes no outbound network calls.

Check readiness with:

```sh
curl -i http://localhost:8080/health
```
