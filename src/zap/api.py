"""FastAPI application. Endpoints are sync `def`: FastAPI runs them in a worker
thread, and the controller serializes hardware access with its FIFO lock.
Run with a single Uvicorn worker (cross-process locking is not implemented)."""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, webui
from .backends import create_backend
from .backends.base import Backend
from .config import Config
from .controller import SwitchController
from .errors import ZapError
from .security import bearer_matches

log = logging.getLogger("zap.api")
_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class AuthError(ZapError):
    status_code = 401
    code = "unauthorized"


def _error(status: int, code: str, message: str, request_id: str | None) -> JSONResponse:
    headers = {"X-Request-ID": request_id} if request_id else {}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "request_id": request_id}},
        headers=headers,
    )


def create_app(config: Config, token: str, backend: Backend | None = None) -> FastAPI:
    backend = backend or create_backend(config)
    controller = SwitchController(config, backend)

    app = FastAPI(title="ZAP", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.controller = controller

    @app.middleware("http")
    async def request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _REQ_ID_RE.match(incoming) else uuid.uuid4().hex[:12]
        request.state.request_id = rid
        t0 = time.monotonic()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        # Never log headers (Authorization) or bodies.
        log.info(
            "request_id=%s client=%s method=%s path=%s status=%d latency_ms=%d",
            rid,
            request.client.host if request.client else "-",
            request.method,
            request.url.path,
            response.status_code,
            int((time.monotonic() - t0) * 1000),
        )
        return response

    @app.exception_handler(ZapError)
    async def zap_error(request: Request, exc: ZapError) -> JSONResponse:
        return _error(
            exc.status_code, exc.code, exc.message, getattr(request.state, "request_id", None)
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error(
            exc.status_code, code, str(exc.detail), getattr(request.state, "request_id", None)
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(
            422, "invalid_request", "invalid request", getattr(request.state, "request_id", None)
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        rid = getattr(request.state, "request_id", None)
        log.error("request_id=%s unexpected error: %s", rid, type(exc).__name__)
        return _error(500, "internal_error", "internal error", rid)

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if not bearer_matches(authorization, token):
            raise AuthError("missing or invalid bearer token")

    auth = [Depends(require_token)]

    def rid(request: Request) -> str:
        return str(request.state.request_id)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "zap"}

    @app.get("/api/v1/status", dependencies=auth)
    def status(live: bool = True) -> dict[str, Any]:
        data = controller.status(live=live)
        data["pbp"] = (
            {
                "left": config.pbp.main,
                "right": config.pbp.secondary,
                "mode": config.pbp.mode,
                "mac_resolution": config.pbp.mac_resolution,
                "mac_resolution_off": config.pbp.mac_resolution_off,
                "mac_mode": controller.mac_mode() if live else None,
            }
            if config.pbp
            else None
        )
        return data

    @app.get("/api/v1/sources", dependencies=auth)
    def sources() -> dict[str, Any]:
        return {
            "sources": [
                {"name": s.name, "input": s.input, "label": s.label}
                for s in config.sources.values()
            ]
        }

    @app.post("/api/v1/sources/{source}/select", dependencies=auth)
    def select(source: str, request: Request) -> dict[str, Any]:
        return controller.select(source, rid(request)).to_dict()

    @app.get("/api/v1/pbp", dependencies=auth)
    def pbp_status() -> dict[str, Any]:
        hw = controller.read_hardware()
        return {
            "configured": config.pbp is not None,
            "pbp": hw.get("pbp"),
            "active": (hw.get("pbp") or 0) != 0 if hw.get("pbp") is not None else None,
            "verified": hw.get("verified") and hw.get("pbp") is not None,
            "last_pbp": controller.last_pbp,
            "mac_mode": controller.mac_mode(),
            "layout": (
                {
                    "left": config.pbp.main,
                    "right": config.pbp.secondary,
                    "mode": config.pbp.mode,
                    "mac_resolution": config.pbp.mac_resolution,
                }
                if config.pbp
                else None
            ),
        }

    @app.post("/api/v1/pbp/{action}", dependencies=auth)
    def pbp_action(action: str, request: Request) -> dict[str, Any]:
        return controller.pbp(action, rid(request))

    @app.post("/api/zap/pbp", dependencies=auth)
    def pbp_alias(request: Request) -> dict[str, Any]:
        return controller.pbp("toggle", rid(request))

    @app.post("/api/zap/{source}", dependencies=auth)
    def zap_alias(source: str, request: Request) -> dict[str, Any]:
        return controller.select(source, rid(request)).to_dict()

    webui.register(app, config, controller, auth)
    return app
