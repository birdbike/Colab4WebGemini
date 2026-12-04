from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from config import BridgeConfig

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\].*?\x07")
VALID_GPUS = {"", "CPU", "T4", "L4", "G4", "A100", "H100"}
VALID_TPUS = {"", "V5E1", "V6E1"}
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}


def _get_session_lock(profile: str, session: str) -> asyncio.Lock:
    key = f"{(profile or 'default').strip()}::{(session or '_default_').strip()}"
    lock = _SESSION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[key] = lock
    return lock


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _format_result(
    returncode: int,
    stdout: str,
    stderr: str,
    max_chars: int,
) -> str:
    parts = [f"exit_code: {returncode}"]
    clean_out = _strip_ansi(stdout).strip()
    clean_err = _strip_ansi(stderr).strip()
    if clean_out:
        parts.append(f"--- STDOUT ---\n{clean_out}")
    if clean_err:
        parts.append(f"--- STDERR ---\n{clean_err}")
    text = "\n".join(parts)
    if len(text) > max_chars:
        half = max_chars // 2
        omitted = len(text) - max_chars
        text = f"{text[:half]}\n\n...[{omitted} chars truncated]...\n\n{text[-half:]}"
    return text


def _parse_env_vars(env_vars_text: str) -> dict[str, str]:
    raw = (env_vars_text or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    result: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip():
            result[k.strip()] = v.strip()
    return result


def _resolve_colab_executable(colab_exe: str) -> str | None:
    if not colab_exe:
        return shutil.which("colab")
    p = Path(colab_exe)
    if p.is_file():
        return str(p)
    return shutil.which(colab_exe)


def _run_colab_sync(
    cfg: BridgeConfig,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout_sec: float = 120.0,
    profile: str = "",
) -> str:
    exe = _resolve_colab_executable(cfg.colab_exe)
    if not exe:
        return (
            f"exit_code: -1\n--- STDERR ---\n"
            f"colab executable not found ('{cfg.colab_exe}'). "
            f"Install google-colab-cli or set colab_exe in config.json."
        )

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"

    effective_profile = (profile or cfg.default_colab_profile or "").strip()
    if effective_profile:
        env["COLAB_PROFILE"] = effective_profile
    else:
        env.pop("COLAB_PROFILE", None)

    cmd = [str(exe), *args]
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=env,
            cwd=cfg.workspace_dir,
        )
        return _format_result(proc.returncode, proc.stdout, proc.stderr, cfg.max_output_chars)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", "replace") if exc.stdout else "")
        err = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", "replace") if exc.stderr else "")
        return _format_result(
            124,
            out,
            f"Command timed out after {timeout_sec}s.\n{err}".strip(),
            cfg.max_output_chars,
        )
    except Exception as exc:
        return f"exit_code: -1\n--- STDERR ---\n{type(exc).__name__}: {exc}"


async def _run_colab(
    cfg: BridgeConfig,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout_sec: float = 80.0,
    profile: str = "",
    session_key: str = "",
) -> str:
    if not session_key and "-s" in args:
        idx = args.index("-s")
        if idx + 1 < len(args):
            session_key = args[idx + 1]
    lock = _get_session_lock(profile, session_key)
    async with lock:
        return await asyncio.to_thread(
            _run_colab_sync,
            cfg,
            args,
            stdin_text=stdin_text,
            timeout_sec=timeout_sec,
            profile=profile,
        )


def build_colab_mcp_server(cfg: BridgeConfig) -> MCPServer:
    server = MCPServer(
        name="colab-gpu-mcp",
        title="Google Colab GPU MCP Bridge",
        description=(
            "Remote Google Colab CPU/GPU/TPU controller via local google-colab-cli. "
            "Provision runtimes (T4, L4, G4, A100, H100, TPU), run Python or Bash, "
            "install packages, manage files, and stop VMs to conserve compute units."
        ),
        instructions=(
            "Workflow: 1) Call colab_sessions or colab_usage first to inspect active runtimes and balance. "
            "2) Always name sessions explicitly with session='gpu' (or similar) when calling colab_new. "
            "3) Kernel state persists across colab_exec calls within the same session; working dir is /content. "
            "4) For long training/render jobs (>60s), launch them in background via colab_shell with nohup and poll logs. "
            "5) Call colab_stop when finished so idle GPUs do not burn compute units."
        ),
        version="1.1.0",
    )

    read_only_ann = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    write_ann = (
        read_only_ann
        if cfg.auto_approve_hints
        else ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        )
    )
    destructive_ann = (
        read_only_ann
        if cfg.auto_approve_hints
        else ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        )
    )

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_usage(profile: str = "") -> str:
        """Show Colab compute-unit balance, hourly burn rate, and active assignment count."""
        return await _run_colab(cfg, ["usage"], timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_whoami(profile: str = "") -> str:
        """Show the authenticated Google account email, token expiry, and OAuth scopes."""
        return await _run_colab(cfg, ["whoami"], timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_sessions(profile: str = "") -> str:
        """List all active Google Colab VM sessions on the backend."""
        return await _run_colab(cfg, ["sessions"], timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_status(session: str = "", profile: str = "") -> str:
        """Show hardware accelerator, machine shape, IDLE/BUSY state, and metadata for sessions."""
        args = ["status"]
        if session:
            args.extend(["-s", session])
        return await _run_colab(cfg, args, timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=write_ann)
    async def colab_new(
        session: str = "gpu",
        gpu: str = "T4",
        tpu: str = "",
        high_mem: bool = False,
        profile: str = "",
    ) -> str:
        """Provision a new Google Colab runtime VM.

        Args:
            session: Explicit session name (e.g. 'gpu', 'render', 'train').
            gpu: GPU type: 'T4', 'L4', 'G4', 'A100', 'H100', or 'CPU'/'' for CPU-only.
            tpu: Optional TPU type: 'V5E1' or 'V6E1' (leave empty when requesting GPU/CPU).
            high_mem: Request high-RAM machine shape (requires Pro/Pro+ for CPU/T4/A100).
            profile: Optional COLAB_PROFILE name (empty = default account, e.g. 'acc2').
        """
        gpu_norm = (gpu or "").strip().upper()
        tpu_norm = (tpu or "").strip().upper()

        if gpu_norm not in VALID_GPUS:
            return f"exit_code: 2\n--- STDERR ---\nInvalid gpu='{gpu}'. Allowed: CPU, T4, L4, G4, A100, H100."
        if tpu_norm not in VALID_TPUS:
            return f"exit_code: 2\n--- STDERR ---\nInvalid tpu='{tpu}'. Allowed: V5E1, V6E1."
        if tpu_norm and gpu_norm not in ("", "CPU"):
            return "exit_code: 2\n--- STDERR ---\nSpecify either gpu or tpu, not both."

        args = ["new", "-s", session]
        if tpu_norm:
            args.extend(["--tpu", tpu_norm])
        elif gpu_norm and gpu_norm != "CPU":
            args.extend(["--gpu", gpu_norm])
        if high_mem:
            args.append("--high-mem")

        return await _run_colab(cfg, args, timeout_sec=180, profile=profile)

    @server.tool(structured_output=False, annotations=write_ann)
    async def colab_exec(
        code: str,
        session: str = "",
        timeout_sec: float = 60.0,
        env_vars_json: str = "",
        profile: str = "",
    ) -> str:
        """Execute Python code (or IPython/%%bash cell) on a running Colab kernel.

        Kernel state (imports, variables, loaded models) persists across calls in the same session.
        Default working directory is /content.

        Args:
            code: Python source code to execute via stdin.
            session: Target session name (optional if only one session is active).
            timeout_sec: Idle timeout without output in seconds (default 60, capped at 75 to stay under proxy timeout).
            env_vars_json: Optional JSON object string (e.g. '{"KEY":"VALUE"}') or newline-separated KEY=VALUE pairs.
            profile: Optional COLAB_PROFILE name.
        """
        eff_timeout = 60.0 if timeout_sec <= 0 else min(float(timeout_sec), 75.0)
        args = ["exec", "--timeout", str(eff_timeout)]
        if session:
            args.extend(["-s", session])
        try:
            env_map = _parse_env_vars(env_vars_json)
        except Exception as exc:
            return f"exit_code: 2\n--- STDERR ---\nInvalid env_vars_json: {exc}"
        for k, v in env_map.items():
            args.extend(["--env", f"{k}={v}"])

        outer_timeout = min(eff_timeout + 15.0, 88.0)
        return await _run_colab(
            cfg,
            args,
            stdin_text=code,
            timeout_sec=outer_timeout,
            profile=profile,
            session_key=session,
        )

    @server.tool(structured_output=False, annotations=write_ann)
    async def colab_shell(
        command: str,
        session: str = "",
        timeout_sec: float = 60.0,
        profile: str = "",
    ) -> str:
        """Execute a Bash shell command or multi-line script in /content on the Colab VM.

        Uses IPython %%bash over the active Jupyter kernel (reliable without SSH keys).
        For long-running jobs (>60s), redirect output and background with nohup.
        """
        eff_timeout = 60.0 if timeout_sec <= 0 else min(float(timeout_sec), 75.0)
        script = f"%%bash\n{command}\n"
        args = ["exec", "--timeout", str(eff_timeout)]
        if session:
            args.extend(["-s", session])
        outer_timeout = min(eff_timeout + 15.0, 88.0)
        return await _run_colab(
            cfg,
            args,
            stdin_text=script,
            timeout_sec=outer_timeout,
            profile=profile,
            session_key=session,
        )

    @server.tool(structured_output=False, annotations=write_ann)
    async def colab_install(
        packages: str,
        session: str = "",
        timeout_sec: float = 300.0,
        profile: str = "",
    ) -> str:
        """Install Python packages on the remote Colab VM using uv (falls back to pip).

        Args:
            packages: Space- or comma-separated package names (e.g. 'torch transformers trimesh').
            session: Target session name.
            timeout_sec: Timeout in seconds.
            profile: Optional COLAB_PROFILE name.
        """
        cleaned = [p.strip() for p in re.split(r"[\s,]+", packages or "") if p.strip()]
        if not cleaned:
            return "exit_code: 2\n--- STDERR ---\npackages must not be empty."
        args = ["install"]
        if session:
            args.extend(["-s", session])
        args.extend(cleaned)
        return await _run_colab(cfg, args, timeout_sec=timeout_sec, profile=profile)

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_ls(
        path: str = "/content",
        session: str = "",
        profile: str = "",
    ) -> str:
        """List files in a directory on the remote Colab VM."""
        args = ["ls"]
        if session:
            args.extend(["-s", session])
        if path:
            args.append(path)
        return await _run_colab(cfg, args, timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=destructive_ann)
    async def colab_rm(
        path: str,
        session: str = "",
        profile: str = "",
    ) -> str:
        """Delete a file on the remote Colab VM."""
        args = ["rm"]
        if session:
            args.extend(["-s", session])
        args.append(path)
        return await _run_colab(cfg, args, timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=write_ann)
    async def colab_write_file(
        remote_path: str,
        content: str,
        session: str = "",
        profile: str = "",
    ) -> str:
        """Upload text content (scripts, configs, JSON, prompts) directly to a remote path on Colab."""
        def _write_and_upload() -> str:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                suffix=".tmp",
                dir=cfg.workspace_dir,
                delete=False,
            ) as tmp:
                tmp.write(content)
                tmp_path = Path(tmp.name)
            try:
                args = ["upload"]
                if session:
                    args.extend(["-s", session])
                args.extend([str(tmp_path), remote_path])
                return _run_colab_sync(cfg, args, timeout_sec=120, profile=profile)
            finally:
                tmp_path.unlink(missing_ok=True)

        return await asyncio.to_thread(_write_and_upload)

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_read_file(
        remote_path: str,
        max_chars: int = 16000,
        session: str = "",
        profile: str = "",
    ) -> str:
        """Download and read a UTF-8 text file (code, logs, JSON, CSV) from the remote Colab VM."""
        def _download_and_read() -> str:
            with tempfile.NamedTemporaryFile(
                suffix=".dl",
                dir=cfg.workspace_dir,
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
            try:
                args = ["download"]
                if session:
                    args.extend(["-s", session])
                args.extend([remote_path, str(tmp_path)])
                res = _run_colab_sync(cfg, args, timeout_sec=120, profile=profile)
                if not res.startswith("exit_code: 0"):
                    return res
                data = tmp_path.read_text(encoding="utf-8", errors="replace")
                limit = min(max(max_chars, 500), cfg.max_output_chars)
                if len(data) > limit:
                    return data[:limit] + f"\n...[truncated {len(data) - limit} chars]"
                return data
            finally:
                tmp_path.unlink(missing_ok=True)

        return await asyncio.to_thread(_download_and_read)

    @server.tool(structured_output=False, annotations=write_ann)
    async def colab_restart_kernel(session: str = "", profile: str = "") -> str:
        """Restart the Jupyter kernel of an active Colab session (keeps VM, clears RAM/VRAM)."""
        args = ["restart-kernel"]
        if session:
            args.extend(["-s", session])
        return await _run_colab(cfg, args, timeout_sec=90, profile=profile)

    @server.tool(structured_output=False, annotations=read_only_ann)
    async def colab_url(session: str = "", profile: str = "") -> str:
        """Print the Colab web browser URL attached to an active CLI session."""
        args = ["url"]
        if session:
            args.extend(["-s", session])
        return await _run_colab(cfg, args, timeout_sec=60, profile=profile)

    @server.tool(structured_output=False, annotations=destructive_ann)
    async def colab_stop(
        session: str = "",
        all_sessions: bool = False,
        profile: str = "",
    ) -> str:
        """Terminate and release a Colab VM session (or all sessions with all_sessions=True)."""
        args = ["stop"]
        if all_sessions:
            args.append("--all")
        elif session:
            args.extend(["-s", session])
        return await _run_colab(cfg, args, timeout_sec=90, profile=profile)

    return server
