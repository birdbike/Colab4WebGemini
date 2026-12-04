from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

RUNTIME_FILE = Path(__file__).resolve().parent / "logs" / "runtime.json"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-03-26",
}


def parse_mcp_response(resp: httpx.Response) -> dict:
    ct = resp.headers.get("content-type", "").lower()
    if "application/json" in ct:
        return resp.json()
    if "text/event-stream" in ct:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    return json.loads(payload)
    raise RuntimeError(f"Unexpected response (status={resp.status_code}, ct={ct}): {resp.text[:300]}")


def post_with_dns_retry(client: httpx.Client, url: str, body: dict, headers: dict, retries: int = 10) -> httpx.Response:
    last_exc: Exception | None = None
    for i in range(retries):
        try:
            return client.post(url, json=body, headers=headers, timeout=60.0)
        except httpx.HTTPError as exc:
            last_exc = exc
            time.sleep(2.0)
    raise RuntimeError(f"POST {url} failed after {retries} retries: {last_exc}")


def verify_endpoint(name: str, url: str, call_tool_name: str | None = None) -> None:
    print(f"\n=== Verifying {name}: {url} ===")
    with httpx.Client() as client:
        # 1. initialize
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "colab4webgemini-verifier", "version": "1.0.0"},
            },
        }
        r1 = post_with_dns_retry(client, url, init_req, MCP_HEADERS)
        assert r1.status_code == 200, f"initialize HTTP {r1.status_code}: {r1.text[:300]}"
        init_data = parse_mcp_response(r1)
        server_info = init_data.get("result", {}).get("serverInfo", {})
        print(f"  [OK] initialize -> {server_info}")

        headers = dict(MCP_HEADERS)
        session_id = r1.headers.get("mcp-session-id")
        if session_id:
            headers["Mcp-Session-Id"] = session_id
            # Send notifications/initialized for stateful endpoints
            client.post(
                url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
                timeout=15.0,
            )

        # 2. tools/list
        list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        r2 = client.post(url, json=list_req, headers=headers, timeout=30.0)
        assert r2.status_code == 200, f"tools/list HTTP {r2.status_code}: {r2.text[:300]}"
        list_data = parse_mcp_response(r2)
        tools = list_data.get("result", {}).get("tools", [])
        tool_names = [t["name"] for t in tools]
        print(f"  [OK] tools/list -> {len(tools)} tools: {tool_names[:8]}{' ...' if len(tool_names) > 8 else ''}")
        assert len(tools) > 0, "Expected at least 1 tool"

        # 3. optional real tools/call
        if call_tool_name:
            call_req = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": call_tool_name, "arguments": {}},
            }
            r3 = client.post(url, json=call_req, headers=headers, timeout=60.0)
            assert r3.status_code == 200, f"tools/call HTTP {r3.status_code}: {r3.text[:300]}"
            call_data = parse_mcp_response(r3)
            result = call_data.get("result", {})
            assert not result.get("isError"), f"Tool returned error: {result}"
            content_items = result.get("content", [])
            preview = content_items[0].get("text", "") if content_items else str(result)
            print(f"  [OK] tools/call({call_tool_name}) ->\n    " + preview.replace("\n", "\n    "))


def main() -> int:
    if not RUNTIME_FILE.exists():
        print("runtime.json not found. Run start.ps1 first.", file=sys.stderr)
        return 1
    rt = json.loads(RUNTIME_FILE.read_text(encoding="utf-8-sig"))

    # Local health check
    health = httpx.get(f"{rt['local_origin']}/health", timeout=5.0).json()
    print(f"[OK] local /health -> {health}")

    # Public Colab MCP check + live colab_usage call
    colab_url = rt.get("colab_mcp_url") or rt["colab_mcp_local"]
    verify_endpoint("Colab GPU MCP", colab_url, call_tool_name="colab_usage")

    # Public gflow MCP check (read-only tools/list, zero spend)
    gflow_url = rt.get("gflow_mcp_url") or rt.get("gflow_mcp_local")
    if gflow_url:
        verify_endpoint("gflow MCP", gflow_url, call_tool_name=None)

    print("\nALL CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
