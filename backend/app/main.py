import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import REGISTRY, CollectorRegistry
from pydantic import AfterValidator, AnyHttpUrl, BaseModel

from app import docs_page, history_page, landing, links
from app.auth import DirectoryTokens, NoTokens, TokenSource, match_token
from app.history import HistoryService, history_from_env
from app.links import (
    CodeCollision,
    InMemoryLinkStore,
    LinkStore,
    StoreUnavailable,
    TimeBoundedStore,
)
from app.metrics import RequestMetricsMiddleware, make_request_histogram, start_metrics_server
from app.status import NOT_YET, StatusService, service_from_env

log = logging.getLogger("app")

# A readiness check returns True when its dependency is usable.
ReadinessCheck = Callable[[], bool]

MAX_URL_LENGTH = 2048
API_DOCS_URL = "/api/docs"
API_OPENAPI_URL = "/api/openapi.json"
API_STATUS_URL = "/api/status"
# Short and public: the page polls every 30 s; a CDN or browser may reuse it.
STATUS_CACHE_CONTROL = "public, max-age=15"
METRICS_PORT_DEFAULT = 9000
# Where the link-creation tokens are mounted (one file per token, ADR 0020).
LINK_TOKENS_DIR_DEFAULT = "/etc/link-shortener/tokens"


# Who may create links (ADR 0020). Only `token` is implemented. `open` is
# reserved for a future ADR and refuses to start until its safeguards exist.
CREATE_MODE_TOKEN = "token"
CREATE_MODE_OPEN = "open"
OPEN_MODE_SAFEGUARDS = (
    "a stricter rate limit, a destination allow/blocklist, link expiry "
    "and a way to disable a reported link"
)


class StartupError(RuntimeError):
    """The configuration is unsafe or invalid; the process must not start."""


def _check_create_mode(mode: str) -> None:
    if mode == CREATE_MODE_TOKEN:
        return
    if mode == CREATE_MODE_OPEN:
        raise StartupError(
            "LINK_CREATE_MODE=open is not available: anyone could create links, "
            "turning this domain into an open redirector. It needs these "
            f"safeguards first: {OPEN_MODE_SAFEGUARDS} (ADR 0020). "
            "Use LINK_CREATE_MODE=token."
        )
    raise StartupError(f"LINK_CREATE_MODE must be 'token' (or the reserved 'open'), got {mode!r}")


def _max_length(url: AnyHttpUrl) -> AnyHttpUrl:
    if len(str(url)) > MAX_URL_LENGTH:
        raise ValueError(f"URL longer than {MAX_URL_LENGTH} characters")
    return url


def _no_credentials(url: AnyHttpUrl) -> AnyHttpUrl:
    # user:pass@host would be stored and echoed back in a Location header, and
    # browsers show the host after the "@" as the destination: both are abuse
    # vectors for a public redirector. (FastAPI's 422 body echoes the rejected
    # input back to the sender only; nothing is stored or logged by this code.)
    if url.username is not None or url.password is not None:
        raise ValueError("URLs with embedded credentials are not accepted")
    return url


class LinkIn(BaseModel):
    # AnyHttpUrl accepts only http and https, which rules out javascript: and
    # other schemes that would turn a redirect into an attack.
    url: Annotated[AnyHttpUrl, AfterValidator(_max_length), AfterValidator(_no_credentials)]


class LinkOut(BaseModel):
    code: str
    url: str
    created_at: datetime


def _with_status_refresher(
    inner: Callable[[FastAPI], AsyncIterator[None]] | None,
    service: StatusService | HistoryService | Sequence[StatusService | HistoryService],
) -> Callable[[FastAPI], AsyncIterator[None]]:
    """Run the refresher thread(s) around the caller's lifespan (if any): the live
    status strip's and the history charts' (demo #230, #235)."""
    services = [service] if hasattr(service, "start") else list(service)  # type: ignore[arg-type]

    def stop_all() -> None:
        for s in services:
            s.stop()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            # Inside the try: if the second start() raises, the first thread is stopped.
            for s in services:
                s.start()
            if inner is None:
                yield
            else:
                async with inner(app):  # type: ignore[attr-defined]
                    yield
        finally:
            # join() can wait a moment for an in-flight refresh: not on the loop.
            await asyncio.to_thread(stop_all)

    return lifespan


def create_app(
    readiness_checks: Sequence[ReadinessCheck] = (),
    store: LinkStore | None = None,
    lifespan: Callable[[FastAPI], AsyncIterator[None]] | None = None,
    registry: CollectorRegistry | None = None,
    tokens: TokenSource | None = None,
    create_mode: str = CREATE_MODE_TOKEN,
    example_code: str | None = None,
    status_service: StatusService | None = None,
    history_service: HistoryService | None = None,
) -> FastAPI:
    _check_create_mode(create_mode)
    store = store if store is not None else InMemoryLinkStore()
    # No token source means no tokens: creation fails closed.
    token_source: TokenSource = tokens if tokens is not None else NoTokens()
    # The docs live under /api (issue #229): the default /docs, /redoc and
    # /openapi.json are switched off. Old /docs needs no redirect: it is not a
    # valid 7-character code, so the /{code} route already answers a plain 404.
    # ReDoc is dropped; one docs UI is enough.
    background = [s for s in (status_service, history_service) if s is not None]
    if background:
        lifespan = _with_status_refresher(lifespan, background)
    app = FastAPI(
        title="link-shortener",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=API_OPENAPI_URL,
    )
    # Read once: a missing file fails at startup, not on the first visit.
    landing_html = landing.render(example_code)
    # Fails here, at startup, if the page does not have exactly one inline script
    # to hash: a mismatch would silently break the live strip in every browser.
    landing_headers = landing.headers(landing_html)
    # A private registry by default: metrics can only be registered once per
    # registry, and tests build many apps. Production passes the global one.
    histogram = make_request_histogram(registry if registry is not None else CollectorRegistry())
    app.add_middleware(RequestMetricsMiddleware, histogram=histogram)

    @app.exception_handler(StoreUnavailable)
    async def store_unavailable(_: Request, exc: StoreUnavailable) -> JSONResponse:
        log.warning("store unavailable: %s", exc)
        return JSONResponse({"detail": "storage unavailable"}, status_code=503)

    # Health routes are registered before the redirect route: "healthz" and
    # "readyz" would otherwise also match a 7-character code path.
    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        # Liveness: the process is up. Deliberately checks no dependency, so a
        # database outage cannot make Kubernetes restart healthy pods.
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, str]:
        # Readiness: should THIS pod get traffic? Only pod-local checks count.
        # The database is shared by every replica, so failing readiness on it
        # would take all of them out of the Service at once: clients would get
        # refused connections instead of fast 503s, and the SLI would not see
        # them (ADR 0016, measured in issue #53).
        for check in readiness_checks:
            try:
                ok = check()
            except Exception:
                log.exception("readiness check raised")
                ok = False
            if not ok:
                response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
                return {"status": "not ready"}
        return {"status": "ready"}

    bearer = HTTPBearer(auto_error=False)

    def require_token(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        if credentials is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="a bearer token is required to create links",
                headers={"WWW-Authenticate": "Bearer"},
            )
        name = match_token(credentials.credentials, token_source.read())
        if name is None:
            log.info("link creation refused: unknown token")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid token",
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        return name

    @app.post("/api/links", status_code=status.HTTP_201_CREATED, response_model=LinkOut)
    def create_link(
        body: LinkIn, response: Response, token_name: Annotated[str, Depends(require_token)]
    ) -> LinkOut:
        url = str(body.url)
        for _ in range(links.MAX_CREATE_ATTEMPTS):
            try:
                link = store.create(links.generate_code(), url, created_by=token_name)
            except CodeCollision:
                continue
            # The token's name only, never its value: an audit trail for abuse.
            log.info("link %s created by token %s", link.code, token_name)
            response.headers["Location"] = f"/api/links/{link.code}"
            return LinkOut(code=link.code, url=link.url, created_at=link.created_at)
        raise RuntimeError(f"no free code after {links.MAX_CREATE_ATTEMPTS} attempts")

    @app.get("/api/links/{code}", response_model=LinkOut)
    def get_link(code: str) -> LinkOut:
        # Validated here, not with Path(pattern=...), for the same reason as the
        # redirect route: a malformed code is a plain 404, not a 422 that
        # describes the code format.
        if not links.is_valid_code(code):
            raise HTTPException(status_code=404, detail="not found")
        link = store.get(code)
        if link is None:
            raise HTTPException(status_code=404, detail="not found")
        return LinkOut(code=link.code, url=link.url, created_at=link.created_at)

    # Registered before /{code}. "/api/docs" has two segments, so it can never
    # be a code (one segment, exactly 7 characters). It has no CSP: Swagger UI
    # loads its script and CSS from a CDN (the same as FastAPI's default page).
    @app.get(API_DOCS_URL, include_in_schema=False)
    def api_docs() -> HTMLResponse:
        return docs_page.swagger_page(openapi_url=API_OPENAPI_URL, title=f"{app.title} API docs")

    # Live platform data (demo #230, ADR 0026). Registered only when a Prometheus
    # URL is configured; without it the path is a plain 404 and nothing runs.
    # Two segments, so it can never be a code. It takes no parameters at all: the
    # snapshot is global, and nothing from the request can reach a query. It reads
    # memory only (the refresher thread talks to Prometheus), and it is not part
    # of /healthz or /readyz (ADR 0016).
    if status_service is not None:

        @app.get(API_STATUS_URL, summary="Live platform data (rounded aggregates)")
        async def live_status() -> JSONResponse:
            snapshot = status_service.read()
            if snapshot is None:
                # 200, not 5xx: see NOT_YET. The page treats available=false as no data yet.
                return JSONResponse(NOT_YET, headers={"Cache-Control": "no-store"})
            # `history` tells the landing strip whether /status exists, so the link
            # to it never points at a 404 (demo #235).
            payload = {**snapshot, "history": history_service is not None}
            return JSONResponse(payload, headers={"Cache-Control": STATUS_CACHE_CONTROL})

    # History charts (demo #235, ADR 0027). Registered only when STATUS_HISTORY=on and
    # the Prometheus URL is valid; otherwise "/status" falls through to /{code}, which
    # answers a plain 404 (6 characters can never be a 7-character code). Registered
    # BEFORE /{code} so it wins. It reads a string from memory: no Prometheus call, no
    # parameters, and not part of /healthz or /readyz (ADR 0016). Before the first
    # refresh it answers 200 "warming up", never a 5xx (a public 5xx feeds the Traefik
    # error alert).
    if history_service is not None:
        warming_html = history_page.render_warming()

        @app.api_route("/status", methods=["GET", "HEAD"], include_in_schema=False)
        async def history_charts() -> HTMLResponse:
            page = history_service.page()
            if page is None:
                return HTMLResponse(warming_html, headers=history_page.headers(ready=False))
            return HTMLResponse(page, headers=history_page.headers(ready=True))

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def landing_page() -> HTMLResponse:
        return HTMLResponse(landing_html, headers=landing_headers)

    # HEAD too: link checkers and `curl -I` use it. Starlette sends no body.
    # The route template stays "/{code}", which the SLO queries select on.
    @app.api_route("/{code}", methods=["GET", "HEAD"])
    def redirect(code: str) -> RedirectResponse:
        # Validated here, not with Path(pattern=...), so a malformed code is a
        # plain 404 rather than a 422 that describes the code format.
        if not links.is_valid_code(code):
            raise HTTPException(status_code=404, detail="not found")
        link = store.get(code)
        if link is None:
            raise HTTPException(status_code=404, detail="not found")
        # 302 and no-store: every visit reaches the server (the redirect SLO,
        # ADR 0008, measures it) and the target can change later.
        return RedirectResponse(
            link.url,
            status_code=status.HTTP_302_FOUND,
            headers={"Cache-Control": "no-store"},
        )

    return app


def _configure_logging() -> None:
    # uvicorn configures only its own loggers. Without a handler here, the
    # app's INFO lines (the token audit trail) would be dropped by Python's
    # last-resort handler, which prints warnings and above only.
    app_log = logging.getLogger("app")
    if not app_log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        app_log.addHandler(handler)
        app_log.setLevel(logging.INFO)


def _log_tokens(tokens: DirectoryTokens) -> None:
    # Names only. A missing token directory does not stop the app: redirects,
    # which the SLO measures, must keep working; creation answers 401.
    names = sorted(tokens.read())
    if names:
        log.info("link creation: %d token(s) loaded: %s", len(names), ", ".join(names))
    else:
        log.warning("link creation: no tokens in %s; POST /api/links will answer 401", tokens.path)


def create_production_app() -> FastAPI:
    # Checked first, so an unsafe mode fails before any resource is built.
    create_mode = os.environ.get("LINK_CREATE_MODE", CREATE_MODE_TOKEN)
    _check_create_mode(create_mode)
    _configure_logging()
    # Imported here so tests that never touch Postgres do not need psycopg.
    from app.postgres import READY_TIMEOUT, PostgresLinkStore, make_pool

    pool = make_pool()
    pg_store = PostgresLinkStore(pool)
    # Backstop for driver calls that can block with no timeout of their own.
    # The pool's own timeout usually fires first with a clean error.
    store = TimeBoundedStore(pg_store, timeout=pool.timeout, ready_timeout=READY_TIMEOUT + 0.5)
    metrics_port = int(os.environ.get("METRICS_PORT", METRICS_PORT_DEFAULT))
    tokens = DirectoryTokens(os.environ.get("LINK_TOKENS_DIR", LINK_TOKENS_DIR_DEFAULT))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Started here, not at import, so importing the module binds no port.
        _, stop_metrics = start_metrics_server(metrics_port, registry=REGISTRY)
        _log_tokens(tokens)
        # wait=False: the process starts and becomes ready even if Postgres is
        # down; requests answer 503 until it is back. This first check only
        # gives the schema a head start; the first request creates it otherwise.
        pool.open(wait=False)
        if not store.ready():
            log.warning("postgres not reachable at startup; requests will return 503 until it is")
        yield
        pool.close()
        stop_metrics()

    # Pod-local readiness: the pool is open. Readiness does not protect shutdown:
    # on SIGTERM uvicorn stops accepting first and closes the pool afterwards. The
    # Deployment's preStop sleep covers that moment (demo #279).
    # The global registry also carries process metrics (memory, CPU, open fds).
    return create_app(
        readiness_checks=[lambda: not pool.closed],
        store=store,
        lifespan=lifespan,
        registry=REGISTRY,
        tokens=tokens,
        create_mode=create_mode,
        # Stripped: a ConfigMap value written as a YAML block keeps a trailing newline.
        example_code=os.environ.get("EXAMPLE_LINK_CODE", "").strip(),
        # None (feature off) unless STATUS_PROMETHEUS_URL is set and valid.
        status_service=service_from_env(os.environ, REGISTRY),
        # None (off) unless STATUS_HISTORY=on and the same Prometheus URL is valid.
        history_service=history_from_env(os.environ, REGISTRY),
    )


app = create_production_app()
