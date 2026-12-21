# Exposure Stage 2

Build and start the HTTP service with a persistent data volume:

```sh
docker build -t exposure-stage-2 .
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-data:/data exposure-stage-2
```

The service listens on `PORT` (default `8080`). The JSON state file is stored at
`/data/exposure.json`; keep the mounted volume to preserve state across container
restarts. The image uses only the Python standard library at runtime and makes no
outbound network calls.

Check readiness with:

```sh
curl -i http://localhost:8080/health
```

Open `http://localhost:8080/dashboard` for the self-hosted operations dashboard. Enter
the operations token to load the fleet summary and filter exposures by ecosystem.
