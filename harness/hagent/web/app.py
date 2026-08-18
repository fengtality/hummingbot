from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from hagent.web.routes import agents, chat_ws, lifecycle, notifications, reports, routines, settings, ws


def _build_cors_origins() -> list[str]:
    """Build CORS allowed origins from env, including WEB_URL for Tailscale/VPS deployments."""
    web_url = os.environ.get("WEB_URL", "").strip().rstrip("/")
    web_port = int(os.environ.get("WEB_PORT", "8088") or "8088")
    origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        f"http://localhost:{web_port}",
    ]
    if web_url:
        parsed = urlparse(web_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in origins:
            origins.append(origin)
    return origins


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Control socket FIRST: the surface a harness-spawned MCP subprocess
    # drives (the headless/serverless path). Same process as the engines, so
    # the web host and the standalone `hagent.daemon` expose the identical
    # surface.
    from hagent.control.handlers import build_all_handlers
    from hagent.control.server import ControlServer

    control = ControlServer(build_all_handlers())
    await control.start()

    # Job-store housekeeping (§3.8): expire past-TTL results and mark jobs
    # that were `working` when the last backend died as interrupted — the
    # process that ran them is gone, and their callers must re-submit.
    from hagent.jobs import JobStore

    JobStore().sweep()

    # §12 ordering: scheduled fires enable LAST — a fire that came due
    # during a slow startup is skipped (no backfill), never launched
    # against half-started state.
    from hagent.agents.scheduler import get_scheduler

    get_scheduler().start()
    try:
        yield
    finally:
        await get_scheduler().stop()
        await control.stop()


def create_app() -> FastAPI:
    app = FastAPI(title="Hagent Dashboard API", version="0.1.0", lifespan=_lifespan)

    # CORS – allow Vite dev server, local origins, and WEB_URL origin (e.g. Tailscale hostname)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_build_cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Loopback-only posture (§5.5): Host validation on every request, and
    # unsafe methods need a loopback Origin/Referer or the per-process
    # X-Hagent-Token. Outermost so it runs before anything else.
    from hagent.web.security import CSRF_TOKEN, LoopbackPostureMiddleware

    app.add_middleware(LoopbackPostureMiddleware)

    @app.get("/api/v1/security/token")
    async def security_token():
        # Same-origin GET (cross-origin reads are blocked by CORS): the
        # dashboard attaches this as X-Hagent-Token on every unsafe request.
        # This is the CSRF token ONLY — it never bootstraps execution
        # authority (that is store/.direct-token over the control socket).
        return {"token": CSRF_TOKEN}

    # ── API routes ──
    app.include_router(ws.router, prefix="/api/v1")
    app.include_router(agents.router, prefix="/api/v1")
    app.include_router(routines.router, prefix="/api/v1")
    app.include_router(reports.router, prefix="/api/v1")
    app.include_router(settings.router, prefix="/api/v1")
    app.include_router(chat_ws.router, prefix="/api/v1")
    app.include_router(lifecycle.router, prefix="/api/v1")
    app.include_router(notifications.router, prefix="/api/v1")

    # ── Serve report HTML files ──
    reports_dir = Path(__file__).resolve().parent.parent.parent / "reports"
    reports_dir.mkdir(exist_ok=True)
    app.mount("/reports", StaticFiles(directory=str(reports_dir)), name="reports")

    # ── Serve built frontend (production) ──
    # `hagent serve --headless` disables the HTTP assets (§9.3): API + control
    # socket only, no dashboard shell.
    headless = os.environ.get("HAGENT_HEADLESS", "").strip() in ("1", "true", "yes")
    dist = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
    if dist.is_dir() and not headless:
        index_html = dist / "index.html"
        dist_root = dist.resolve()
        app.mount(
            "/assets", StaticFiles(directory=str(dist / "assets")), name="static-assets"
        )

        @app.get("/{full_path:path}")
        async def serve_spa(request: Request, full_path: str):
            """SPA fallback: serve index.html for all non-API routes."""
            if full_path:
                try:
                    candidate = (dist / full_path).resolve()
                except (OSError, ValueError):
                    candidate = None
                # SEC-044: confine to dist — encoded traversal (%2e%2e, ..%2f)
                # reaches here decoded, and FileResponse applies no guard.
                if (
                    candidate is not None
                    and candidate.is_relative_to(dist_root)
                    and candidate.is_file()
                ):
                    return FileResponse(candidate)
            return FileResponse(index_html)

    return app
