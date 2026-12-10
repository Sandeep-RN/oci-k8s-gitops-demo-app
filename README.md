# oci-k8s-gitops-demo-app

Application code and CI for the OCI Kubernetes GitOps demo: a small **link
shortener** with a FastAPI backend and PostgreSQL storage. The backend also
serves a static landing page (`backend/app/static/index.html`, wired in
`backend/app/landing.py`); there is no separate frontend.

> **Status (2026-12-10):** backend API on PostgreSQL with full CI and the
> GitOps tag bump, live at [demo.sandeeprn.in](https://demo.sandeeprn.in/) on
> a single-node k3s cluster (one Always Free Ampere A1 VM on Oracle Cloud),
> deployed by ArgoCD from the gitops repo. HTTPS; `/` is a landing page,
> `/api/docs` the API page; creating a link needs a token, see below. The OKE
> target served the site until 2026-11-12 and was torn down on 2026-11-15
> (issue [#13](https://github.com/Sandeep-RN/oci-k8s-gitops-demo/issues/13)).
> For the whole picture, see the
> [demo repo](https://github.com/Sandeep-RN/oci-k8s-gitops-demo).

## API

| Method and path | Result |
|---|---|
| `POST /api/links` `{"url": "https://..."}` with `Authorization: Bearer <token>` | `201 {code, url, created_at}`; `401` with `WWW-Authenticate: Bearer` if the token is missing or unknown; `422` unless the URL is http(s) and at most 2048 characters |
| `GET /` | The landing page: static HTML with one inline script (the live status strip), nothing loaded from elsewhere (a strict `Content-Security-Policy` allows exactly that script's hash and same-origin fetches), `Cache-Control: public, max-age=300`. Not part of the redirect SLO: its metric route is `/` |
| `GET /api/status` | Live platform data (below): `200` with rounded aggregates and `Cache-Control: public, max-age=15`, `200 {"available": false}` with `Cache-Control: no-store` until a first refresh succeeds (never a 5xx: public clients would trip the server-error alert), `404` when the feature is off. Takes no parameters |
| `GET /api/docs` | The API documentation: a Swagger UI page (dark theme under `prefers-color-scheme: dark`), always registered, not behind a setting. Swagger UI loads its script and CSS from a CDN, so this page has no `Content-Security-Policy`. `GET` only |
| `GET /status` (also `HEAD`) | History charts (below), only when `STATUS_HISTORY=on`; otherwise `404`. A server-rendered HTML page with inline SVG and no script at all (`Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`). `200` with `Cache-Control: public, max-age=60`, or `200` "charts are warming up" with `no-store` until a first refresh succeeds (never a 5xx). Takes no parameters |
| `GET /{code}` (also `HEAD`) | `302` to the stored URL with `Cache-Control: no-store`, or `404`. No token needed |
| `GET /api/links/{code}` | `200 {code, url, created_at}`, or `404`. No token needed |
| `GET /healthz` | Liveness: `200` whenever the process runs. Never checks the database |
| `GET /readyz` | Readiness: `200` once this pod can serve (its connection pool is open). Deliberately does **not** check Postgres (ADR 0016) |

- **Redirects are 302, not 301.** Browsers cache a 301 forever, which would
  hide repeat visits from the redirect SLO (ADR 0008) and make links impossible
  to change.
- **Creating a link needs a token** (ADR 0020). On a public domain, a link
  shortener anyone can use is an open redirector: spam and phishing links would
  get the domain blocklisted. Redirects, lookups, health checks and metrics
  stay public.
  - Tokens are named. They are files in `LINK_TOKENS_DIR` (default
    `/etc/link-shortener/tokens`), one per token: the file name is the token's
    name (`owner`, `k6`), the content its value. That is the layout a mounted
    Kubernetes Secret produces, so adding or revoking one token is one key in
    one SealedSecret. Mount the whole Secret as a volume, not with `subPath`
    (a `subPath` mount never sees Secret updates). Values under 32 characters
    are ignored; generate them
    with `openssl rand -hex 32`. Never put a token in the image, an
    environment variable or the repo.
  - The directory is read on each create, so a revoked token stops working
    once the kubelet refreshes the mounted Secret (about a minute), with no
    restart. With no tokens, the app still starts and serves redirects; every
    create answers `401`.
  - The comparison is constant-time (SHA-256 digests compared with
    `hmac.compare_digest`). Each link stores the creating token's
    **name** (`created_by`, not shown by the public lookup), and the log
    records it. Token values are never logged or returned.
  - `LINK_CREATE_MODE` is `token` (the default). `open` is reserved: the app
    refuses to start with it until a stricter rate limit, a destination
    allow/blocklist, link expiry and a way to disable reported links exist.
- **Live status (`/api/status`, ADR 0026, demo issue #230)** is OFF unless
  `STATUS_PROMETHEUS_URL` is set (for example `http://host:9090`, from the
  ConfigMap); unset, the route does not exist (`404`) and nothing runs.
  `STATUS_REFRESH_SECONDS` (default 30, from 5 to 300; anything else is
  warned about and replaced by 30) sets the refresh interval.
  A background thread asks Prometheus a fixed list of queries (constants in
  `backend/app/status.py`, each with a 2 s timeout (a server that dribbles bytes or
  headers is cut off at that point, by a read deadline and a socket watchdog), 5 s
  for a whole refresh with 3 daemon worker threads, answers capped at 64 KiB; a
  refresh is skipped and counted as a failure while workers of the previous one are
  stuck) and keeps ONE rounded snapshot in memory; the endpoint only
  reads it, so a Prometheus outage can make the data `stale` (after three refresh intervals, at least 90 s) but
  cannot slow or fail redirects. It keeps the last good snapshot, and a field whose
  query failed is `null` on its own. No labels, addresses or pod names are
  returned, only aggregates and the running image's git SHA. It is not part of
  `/healthz` or `/readyz` (ADR 0016). The landing page polls it every 30 s while
  the tab is visible and treats `available: false` like a failed fetch; with JavaScript off it shows "Live data unavailable".
  Two extra metrics on the app port's registry: `status_refresh_failures_total`
  and `status_snapshot_age_seconds` (-1 until the first success).
- **History charts (`/status`, ADR 0027, demo issue #235)** are OFF until
  `STATUS_HISTORY=on` AND `STATUS_PROMETHEUS_URL` is valid; otherwise the route
  does not exist (`404`) and nothing runs. `STATUS_HISTORY_REFRESH_SECONDS`
  (default 300, from 60 to 900; anything else, `nan` and `inf` included, is
  warned about and replaced by 300) sets the refresh interval. A second thread
  asks Prometheus a fixed list of nine range queries (constants in
  `RANGE_QUERIES` in `backend/app/history.py`: window and step are part of the
  constant, no request data reaches a query, and no ad hoc range selector is longer
  than `[5m]`) one after another, with the same client hardening as the strip
  (2 s per query, watchdog, no redirects or proxies, strict numbers) plus a 128 KiB
  answer cap, a cap on points per series and in total (more than the window and step
  allow is refused), and at most 64 series. It keeps ONE snapshot of numbers on a
  regular time grid (a gap is a gap, never zero) and renders the page once; a
  failed chart is `no data` on its own and keeps its last good data; a refresh is
  skipped and counted while the worker of the previous one is alive. The page
  prints its data time, window and step per chart, how much data a chart has when it
  is less than its window, and marks deploys (from the backend image tag, shown as
  7 hex characters after a 40-hex match) on every chart. It is not part of `/healthz`
  or `/readyz` (ADR 0016). The landing page shows a "Metrics" nav link and a "See the charts" link only when
  `/api/status` says `history: true`. Two extra metrics on the app port's registry:
  `status_history_refresh_failures_total` and
  `status_history_snapshot_age_seconds` (-1 until the first success).
- **The landing page's example link** is configuration, not code:
  `EXAMPLE_LINK_CODE` names an existing short link in that cluster's
  database, so each cluster sets its own. Unset, the page has no example
  line; an invalid code is logged and left out, never fatal.
- **Codes** are 7 random base62 characters, with a unique key and retry on
  collision.
- **A database outage** returns `503`, never `500`, and fails fast: requests
  answer within about 2 s (`PG_POOL_TIMEOUT`, default 2 s) and `/readyz` within
  about 1.5 s. Every store call also runs under a hard time limit, because a
  pooled connection to a frozen server can block the driver with no timeout of
  its own. Liveness and readiness both stay up: the database is shared by
  every replica, so taking pods out of the Service would only turn these fast
  503s into refused connections that no metric counts (ADR 0016, measured in
  issue #53 of the demo repo).
- **Configuration** comes from the standard libpq variables (`PGHOST`, `PGPORT`,
  `PGUSER`, `PGPASSWORD`, `PGDATABASE`). In the container, the app port is
  `UVICORN_PORT` (default 8000); any other uvicorn option can be set the same
  way, for example `UVICORN_LOG_LEVEL`. The table is created at startup, or by
  the first request if Postgres was down then, under an advisory lock, so
  replicas can start together safely. The same step adds the `created_by`
  column to a table created before the token gate.
- **Metrics** for the redirect SLO are served on a separate port
  (`METRICS_PORT`, default 9000) at `/metrics`, never on the app port. Only
  the app port is exposed through the public edge (Traefik); the metrics port
  is scraped by Prometheus inside the cluster. One histogram,
  `http_request_duration_seconds{method, route, status}`, labelled by route
  *template* (`/{code}`, not each code) so the number of series stays fixed;
  unmatched paths share one `<unmatched>` label. Its buckets include 0.2 s, the
  latency SLO threshold.

Part of a three-repo project. Architecture, ADRs and the issue tracker live in
[oci-k8s-gitops-demo](https://github.com/Sandeep-RN/oci-k8s-gitops-demo);
Kubernetes manifests live in
[oci-k8s-gitops-demo-gitops](https://github.com/Sandeep-RN/oci-k8s-gitops-demo-gitops).
No manifests belong in this repo.

## Layout

```
backend/                FastAPI service (landing page, /healthz, /readyz, link endpoints, token gate, metrics)
frontend/               Empty placeholder; the landing page is served by the backend
.github/workflows/      CI (ci.yml), secret scan (gitleaks.yml)
```

## CI (ADR 0009)

On every PR: lint (ruff), test, a Trivy scan of each platform and a multi-arch
(amd64 and arm64) build without pushing. arm64 is what runs today on the A1 node (ADR 0001,
0002, 0022); amd64 ran on the OKE target (ADR 0015). `test` and
`gitleaks` are required checks on `main`. A separate `gitleaks` workflow scans the full git history on
every PR and push. On `main` it also:

1. pushes the image to GHCR, tagged with the git commit SHA (one tag per
   commit; a tag is never reused), and
2. opens a PR in the gitops repo that sets that tag, with auto-merge on. The PR
   merges once the gitops `validate` check passes; ArgoCD then deploys it.
   Older open bump PRs are closed as superseded.

The image and tag bump run only when `backend/**` or `.github/workflows/ci.yml`
changed, so a docs-only merge does not rebuild the image or restart pods.
Lint and tests always run. If CI cannot work out the diff, it builds.

CI never talks to a cluster. The cross-repo step uses `GITOPS_TOKEN`, a
fine-grained token limited to the gitops repo (contents and pull requests:
write). Rotate it before it expires.

## Run locally

```
cd backend
python -m venv .venv && .venv/Scripts/activate   # Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest                     # unit tests; the Postgres integration tests skip without PGHOST
```

With a throwaway local Postgres (the integration tests then run too):

```
docker run -d --name ls-pg -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:55432:5432 postgres:18.6-alpine
export PGHOST=localhost PGPORT=55432 PGUSER=postgres PGDATABASE=postgres
pytest -rs

docker build -t link-shortener:dev .
docker network create ls-net && docker network connect ls-net ls-pg
mkdir -p /tmp/ls-tokens && openssl rand -hex 32 > /tmp/ls-tokens/dev   # a local token named "dev"
docker run --rm --network ls-net -p 8000:8000 -v /tmp/ls-tokens:/etc/link-shortener/tokens:ro \
  -e PGHOST=ls-pg -e PGUSER=postgres -e PGDATABASE=postgres link-shortener:dev
curl -s -X POST localhost:8000/api/links -H "authorization: Bearer $(cat /tmp/ls-tokens/dev)" \
  -H 'content-type: application/json' -d '{"url":"https://example.com"}'
```

CI runs the same integration tests against a Postgres service container and
fails if any test is skipped.

## Working here

- Build backend features test-first; keep `/healthz` and `/readyz` working.
- Pin third-party GitHub Actions by commit SHA.
- Changes go through a pull request (ADR 0011).
- Install hooks once: `pip install pre-commit && pre-commit install`
  (gitleaks with custom OCI rules). CI runs gitleaks too, since
  `--no-verify` skips hooks. Linting (ruff) runs in CI, not in the pre-commit
  hook; run `ruff check .` and `ruff format --check .` in `backend/` yourself
  before pushing.
- **This repo is public.** No secrets in code, images or workflow files; use
  GitHub secrets.
