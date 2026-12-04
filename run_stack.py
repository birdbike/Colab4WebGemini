from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from config import BASE_DIR, BridgeConfig, load_or_create_config

LOGS_DIR = BASE_DIR / "logs"
RUNTIME_FILE = LOGS_DIR / "runtime.json"
CF_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _python_exe() -> str:
    return sys.executable


def _find_cloudflared() -> str | None:
    candidates = [
        BASE_DIR / "bin" / ("cloudflared.exe" if os.name == "nt" else "cloudflared"),
        BASE_DIR / "bin" / "cloudflared",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("cloudflared")


def _resolve_executable(configured: str, fallback_name: str) -> str | None:
    if configured:
        p = Path(configured)
        if p.is_file():
            return str(p)
        found = shutil.which(configured)
        if found:
            return found
    return shutil.which(fallback_name)


def _write_runtime(
    cfg: BridgeConfig,
    public_origin: str,
    tunnel_provider: str,
    pids: dict[str, int | None],
) -> dict:
    colab_path = cfg.colab_mcp_path
    gflow_path = cfg.gflow_mcp_path
    rt = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "local_origin": f"http://{cfg.host}:{cfg.port}",
        "public_origin": public_origin,
        "tunnel_provider": tunnel_provider,
        "secret_path": cfg.secret_path,
        "colab_mcp_local": f"http://{cfg.host}:{cfg.port}{colab_path}",
        "colab_mcp_url": f"{public_origin}{colab_path}" if public_origin else "",
        "gflow_mcp_local": f"http://{cfg.host}:{cfg.port}{gflow_path}" if cfg.enable_gflow else "",
        "gflow_mcp_url": f"{public_origin}{gflow_path}" if (public_origin and cfg.enable_gflow) else "",
        "pids": pids,
    }
    RUNTIME_FILE.write_text(json.dumps(rt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return rt


def _wait_health(url: str, proc: subprocess.Popen, err_log: Path, timeout_sec: float = 20.0) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if proc.poll() is not None:
            err = err_log.read_text(encoding="utf-8", errors="replace") if err_log.exists() else ""
            raise RuntimeError(f"Gateway exited early ({proc.returncode}):\n{err}")
        try:
            r = httpx.get(url, timeout=2.0)
            if r.status_code == 200 and r.json().get("status") == "ok":
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"Gateway did not become healthy at {url} within {timeout_sec}s")


def _start_cloudflared(cfg: BridgeConfig) -> tuple[subprocess.Popen, str, str]:
    cf_bin = _find_cloudflared()
    if not cf_bin:
        raise RuntimeError("cloudflared binary not found in ./bin or PATH")
    cf_out = LOGS_DIR / "cloudflared.out.log"
    cf_err = LOGS_DIR / "cloudflared.err.log"
    for p in (cf_out, cf_err):
        p.unlink(missing_ok=True)

    if cfg.cf_tunnel_token:
        cmd = [cf_bin, "tunnel", "--no-autoupdate", "run", "--token", cfg.cf_tunnel_token]
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=cf_out.open("wb"),
            stderr=cf_err.open("wb"),
        )
        time.sleep(2.0)
        if proc.poll() is not None:
            err = cf_err.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"cloudflared named tunnel failed: {err}")
        return proc, cfg.cf_public_url.rstrip("/"), "cloudflared-named"

    cmd = [cf_bin, "tunnel", "--no-autoupdate", "--url", f"http://{cfg.host}:{cfg.port}"]
    proc = subprocess.Popen(
        cmd,
        cwd=str(BASE_DIR),
        stdout=cf_out.open("wb"),
        stderr=cf_err.open("wb"),
    )
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if proc.poll() is not None:
            err = cf_err.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"cloudflared quick tunnel exited ({proc.returncode}): {err.strip()}")
        text = ""
        if cf_err.exists():
            text += cf_err.read_text(encoding="utf-8", errors="replace")
        if cf_out.exists():
            text += cf_out.read_text(encoding="utf-8", errors="replace")
        m = CF_URL_RE.search(text)
        if m:
            return proc, m.group(0), "cloudflared-quick"
        time.sleep(0.5)
    proc.terminate()
    raise RuntimeError("cloudflared quick tunnel timed out waiting for trycloudflare.com URL")


def _start_localhost_run(cfg: BridgeConfig) -> tuple[subprocess.Popen, str, str]:
    lhr_out = LOGS_DIR / "localhost_run.out.log"
    lhr_err = LOGS_DIR / "localhost_run.err.log"
    for p in (lhr_out, lhr_err):
        p.unlink(missing_ok=True)

    null_known_hosts = "NUL" if os.name == "nt" else "/dev/null"
    cmd = [
        "ssh",
        "-T",
        "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={null_known_hosts}",
        "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-R", f"80:{cfg.host}:{cfg.port}",
        "nokey@localhost.run",
        "--",
        "--output", "json",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(BASE_DIR),
        stdout=lhr_out.open("wb"),
        stderr=lhr_err.open("wb"),
    )
    deadline = time.time() + 25.0
    while time.time() < deadline:
        if proc.poll() is not None:
            err = lhr_err.read_text(encoding="utf-8", errors="replace") if lhr_err.exists() else ""
            raise RuntimeError(f"localhost.run ssh exited ({proc.returncode}): {err.strip()}")
        if lhr_out.exists():
            for line in lhr_out.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                addr = (event.get("data") or {}).get("address") or event.get("subject") or ""
                if addr and "." in addr:
                    origin = addr if addr.startswith("https://") else f"https://{addr}"
                    return proc, origin.rstrip("/"), "localhost.run"
        time.sleep(0.5)
    proc.terminate()
    err = lhr_err.read_text(encoding="utf-8", errors="replace") if lhr_err.exists() else ""
    raise RuntimeError(f"localhost.run timed out waiting for tunnel URL. stderr:\n{err}")


def _start_tunnel(cfg: BridgeConfig) -> tuple[subprocess.Popen | None, str, str]:
    provider = (os.environ.get("TUNNEL_PROVIDER") or cfg.tunnel_provider or "auto").strip().lower()
    if provider == "none":
        return None, "", "none"
    if provider == "cloudflared":
        return _start_cloudflared(cfg)
    if provider == "localhost.run":
        return _start_localhost_run(cfg)

    # auto: Named CF -> Quick CF -> localhost.run
    if cfg.cf_tunnel_token:
        return _start_cloudflared(cfg)
    try:
        return _start_cloudflared(cfg)
    except Exception as exc:
        print(f"[tunnel] cloudflared unavailable ({exc.__class__.__name__}), falling back to localhost.run...", flush=True)
        return _start_localhost_run(cfg)


def main() -> int:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    cfg = load_or_create_config()
    procs: list[subprocess.Popen] = []

    def _cleanup(*_args) -> None:
        for p in reversed(procs):
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        time.sleep(0.5)
        for p in reversed(procs):
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass

    signal.signal(signal.SIGINT, lambda *_: (_cleanup(), sys.exit(0)))
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: (_cleanup(), sys.exit(0)))

    try:
        gflow_proc: subprocess.Popen | None = None
        gflow_bin = _resolve_executable(cfg.gflow_exe, "gflow") if cfg.enable_gflow else None
        if cfg.enable_gflow and gflow_bin:
            g_out = LOGS_DIR / "gflow.out.log"
            g_err = LOGS_DIR / "gflow.err.log"
            g_path = Path(gflow_bin).resolve()
            gflow_cwd = str(g_path.parents[2]) if len(g_path.parents) >= 3 and g_path.parents[1].name == ".venv" else str(BASE_DIR)
            gflow_proc = subprocess.Popen(
                [gflow_bin, "serve", "--host", "127.0.0.1", "--port", str(cfg.gflow_port)],
                cwd=gflow_cwd,
                stdout=g_out.open("wb"),
                stderr=g_err.open("wb"),
            )
            procs.append(gflow_proc)
            print(f"[stack] gflow serve started (PID {gflow_proc.pid}) on 127.0.0.1:{cfg.gflow_port}", flush=True)

        gw_out = LOGS_DIR / "gateway.out.log"
        gw_err = LOGS_DIR / "gateway.err.log"
        gw_proc = subprocess.Popen(
            [_python_exe(), str(BASE_DIR / "gateway.py")],
            cwd=str(BASE_DIR),
            stdout=gw_out.open("wb"),
            stderr=gw_err.open("wb"),
        )
        procs.append(gw_proc)
        print(f"[stack] gateway started (PID {gw_proc.pid}) on {cfg.host}:{cfg.port}", flush=True)

        _wait_health(f"http://{cfg.host}:{cfg.port}/health", gw_proc, gw_err, timeout_sec=20.0)

        tunnel_proc, public_origin, tunnel_name = _start_tunnel(cfg)
        if tunnel_proc is not None:
            procs.append(tunnel_proc)

        pids = {
            "supervisor": os.getpid(),
            "gateway": gw_proc.pid,
            "gflow": gflow_proc.pid if gflow_proc else None,
            "tunnel": tunnel_proc.pid if tunnel_proc else None,
        }
        rt = _write_runtime(cfg, public_origin, tunnel_name, pids)

        print("\n================ MCP BRIDGE READY ================", flush=True)
        print(f"Tunnel Provider            : {tunnel_name}", flush=True)
        print(f"Colab GPU MCP (Web Gemini) : {rt['colab_mcp_url']}", flush=True)
        if rt["gflow_mcp_url"]:
            print(f"gflow MCP     (Web Gemini) : {rt['gflow_mcp_url']}", flush=True)
        print(f"Local Health               : {rt['local_origin']}/health", flush=True)
        print("==================================================\n", flush=True)

        # Keep alive & auto-heal gateway or tunnel independently (preserving tunnel URL on gateway reload)
        while True:
            time.sleep(2.0)
            if gw_proc.poll() is not None:
                print(f"[stack] gateway exited ({gw_proc.returncode}), restarting gateway only...", flush=True)
                try:
                    gw_proc = subprocess.Popen(
                        [_python_exe(), str(BASE_DIR / "gateway.py")],
                        cwd=str(BASE_DIR),
                        stdout=gw_out.open("ab"),
                        stderr=gw_err.open("ab"),
                    )
                    procs.append(gw_proc)
                    _wait_health(f"http://{cfg.host}:{cfg.port}/health", gw_proc, gw_err, timeout_sec=15.0)
                    pids["gateway"] = gw_proc.pid
                    _write_runtime(cfg, public_origin, tunnel_name, pids)
                    print(f"[stack] gateway reloaded (PID {gw_proc.pid}); tunnel URL preserved.", flush=True)
                except Exception as exc:
                    print(f"[stack] gateway restart failed: {exc}", flush=True)
                    time.sleep(3.0)
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                print(f"[stack] tunnel ({tunnel_name}) exited ({tunnel_proc.returncode}), restarting...", flush=True)
                try:
                    tunnel_proc, public_origin, tunnel_name = _start_tunnel(cfg)
                    if tunnel_proc is not None:
                        procs.append(tunnel_proc)
                        pids["tunnel"] = tunnel_proc.pid
                        rt = _write_runtime(cfg, public_origin, tunnel_name, pids)
                        print(f"[stack] tunnel recovered -> {rt['colab_mcp_url']}", flush=True)
                except Exception as exc:
                    print(f"[stack] tunnel restart failed: {exc}", flush=True)
                    time.sleep(5.0)
    except Exception as exc:
        print(f"[stack] fatal error: {exc}", file=sys.stderr, flush=True)
        _cleanup()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
