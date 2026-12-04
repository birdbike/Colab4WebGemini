from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator

import httpx
import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from colab_mcp import build_colab_mcp_server
from config import BASE_DIR, BridgeConfig, load_or_create_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("colab4webgemini")

TRACE_LOG = BASE_DIR / "logs" / "mcp_trace.log"

FORWARD_REQ_HEADERS = (
    "accept",
    "content-type",
    "mcp-session-id",
    "mcp-protocol-version",
    "last-event-id",
    "x-request-id",
)
FORWARD_RESP_HEADERS = (
    "content-type",
    "mcp-session-id",
    "mcp-protocol-version",
    "cache-control",
)


def _append_trace(entry: dict[str, Any]) -> None:
    try:
        TRACE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with TRACE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


class StatelessMcpGuardAndTraceMiddleware:
    """Rejects GET/HEAD on stateless /colab/mcp with spec-compliant 405 and logs MCP JSON-RPC traffic."""

    def __init__(self, app: ASGIApp, colab_path: str, gflow_path: str):
        self.app = app
        self.colab_path = colab_path
        self.gflow_path = gflow_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "")
        is_mcp = path in (self.colab_path, self.gflow_path)

        if path == self.colab_path and method in ("GET", "HEAD"):
            _append_trace(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "path": path,
                    "method": method,
                    "status": 405,
                    "note": "stateless streamable-http does not serve GET SSE",
                }
            )
            resp = Response(status_code=405, headers={"Allow": "POST, OPTIONS"})
            await resp(scope, receive, send)
            return

        if not is_mcp:
            await self.app(scope, receive, send)
            return

        req_chunks: list[bytes] = []
        more_body = True
        while more_body:
            msg = await receive()
            req_chunks.append(msg.get("body", b""))
            more_body = msg.get("more_body", False)
        raw_req = b"".join(req_chunks)

        req_summary: Any = None
        if raw_req:
            try:
                parsed = json.loads(raw_req)
                req_summary = {
                    "jsonrpc_method": parsed.get("method"),
                    "id": parsed.get("id"),
                    "params": parsed.get("params"),
                }
            except Exception:
                req_summary = raw_req[:300].decode("utf-8", "replace")

        hdrs = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        interesting_hdrs = {
            k: hdrs[k]
            for k in ("accept", "content-type", "mcp-protocol-version", "mcp-session-id", "user-agent", "x-forwarded-for")
            if k in hdrs
        }

        sent = False

        async def replay_receive() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw_req, "more_body": False}
            return await receive()

        resp_status = 0
        resp_body_preview = bytearray()

        async def traced_send(message: Message) -> None:
            nonlocal resp_status
            if message["type"] == "http.response.start":
                resp_status = message["status"]
            elif message["type"] == "http.response.body" and len(resp_body_preview) < 800:
                chunk = message.get("body", b"")
                resp_body_preview.extend(chunk[: 800 - len(resp_body_preview)])
            await send(message)

        try:
            await self.app(scope, replay_receive, traced_send)
        finally:
            _append_trace(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "path": path,
                    "method": method,
                    "headers": interesting_hdrs,
                    "request": req_summary,
                    "status": resp_status,
                    "response_preview": bytes(resp_body_preview).decode("utf-8", "replace"),
                }
            )


def create_app(cfg: BridgeConfig | None = None) -> Starlette:
    cfg = cfg or load_or_create_config()
    colab_server = build_colab_mcp_server(cfg)

    app = colab_server.streamable_http_app(
        streamable_http_path=cfg.colab_mcp_path,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
        host="0.0.0.0",
    )

    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Starlette) -> AsyncGenerator[Any, None]:
        timeout = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)
        a.state.http_client = httpx.AsyncClient(timeout=timeout)
        try:
            async with inner_lifespan(a) as state:
                yield state
        finally:
            await a.state.http_client.aclose()

    app.router.lifespan_context = lifespan

    async def health(_request: Request) -> JSONResponse:
        gflow_ok = False
        if cfg.enable_gflow:
            try:
                client: httpx.AsyncClient = _request.app.state.http_client
                r = await client.options(f"http://127.0.0.1:{cfg.gflow_port}/mcp", timeout=2.0)
                gflow_ok = r.status_code < 500
            except Exception:
                gflow_ok = False
        return JSONResponse(
            {
                "status": "ok",
                "colab_mcp": "ready",
                "gflow_proxy_enabled": cfg.enable_gflow,
                "gflow_upstream_reachable": gflow_ok,
            }
        )

    async def gflow_proxy(request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204)

        client: httpx.AsyncClient = request.app.state.http_client
        upstream_url = f"http://127.0.0.1:{cfg.gflow_port}/mcp"
        if request.url.query:
            upstream_url = f"{upstream_url}?{request.url.query}"

        headers: dict[str, str] = {
            "host": f"127.0.0.1:{cfg.gflow_port}",
        }
        for name in FORWARD_REQ_HEADERS:
            val = request.headers.get(name)
            if val is not None:
                headers[name] = val

        body = await request.body()
        req = client.build_request(
            method=request.method,
            url=upstream_url,
            headers=headers,
            content=body if body else None,
        )

        try:
            upstream_resp = await client.send(req, stream=True)
        except httpx.HTTPError as exc:
            return JSONResponse(
                {
                    "error": "gflow_upstream_unavailable",
                    "detail": str(exc),
                },
                status_code=503,
            )

        resp_headers = {
            k: v
            for k, v in upstream_resp.headers.items()
            if k.lower() in FORWARD_RESP_HEADERS
        }
        content_type = upstream_resp.headers.get("content-type", "")

        if "text/event-stream" in content_type.lower():
            async def _stream_body() -> AsyncGenerator[bytes, None]:
                try:
                    async for chunk in upstream_resp.aiter_raw():
                        yield chunk
                finally:
                    await upstream_resp.aclose()

            return StreamingResponse(
                _stream_body(),
                status_code=upstream_resp.status_code,
                headers=resp_headers,
                media_type=content_type,
            )

        try:
            raw = await upstream_resp.aread()
        finally:
            await upstream_resp.aclose()

        return Response(
            content=raw,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
        )

    app.router.routes.append(Route("/health", health, methods=["GET"]))
    if cfg.enable_gflow:
        app.router.routes.append(
            Route(
                cfg.gflow_mcp_path,
                gflow_proxy,
                methods=["GET", "POST", "DELETE", "OPTIONS"],
            )
        )

    app.add_middleware(
        StatelessMcpGuardAndTraceMiddleware,
        colab_path=cfg.colab_mcp_path,
        gflow_path=cfg.gflow_mcp_path,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
    )
    return app


def main() -> None:
    cfg = load_or_create_config()
    logger.info("Starting Colab/gflow MCP gateway on http://%s:%d", cfg.host, cfg.port)
    logger.info("Colab MCP local path: %s", cfg.colab_mcp_path)
    if cfg.enable_gflow:
        logger.info("gflow MCP local path: %s -> 127.0.0.1:%d/mcp", cfg.gflow_mcp_path, cfg.gflow_port)

    uvicorn.run(
        create_app(cfg),
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
