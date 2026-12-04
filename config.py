from __future__ import annotations

import json
import os
import secrets
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


def _discover_executable(env_var: str, binary_name: str) -> str:
    from_env = os.environ.get(env_var, "").strip()
    if from_env:
        return from_env
    found = shutil.which(binary_name)
    return found or binary_name


@dataclass
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    gflow_port: int = 8766
    enable_gflow: bool = False
    secret_path: str = ""
    colab_exe: str = ""
    gflow_exe: str = ""
    default_colab_profile: str = ""
    workspace_dir: str = str(BASE_DIR / "workspace")
    max_output_chars: int = 24000
    auto_approve_hints: bool = True
    tunnel_provider: str = "auto"  # auto | cloudflared | localhost.run | none
    cf_tunnel_token: str = ""
    cf_public_url: str = ""

    @property
    def colab_mcp_path(self) -> str:
        return f"/{self.secret_path}/colab/mcp"

    @property
    def gflow_mcp_path(self) -> str:
        return f"/{self.secret_path}/gflow/mcp"


def load_or_create_config(path: Path = CONFIG_PATH) -> BridgeConfig:
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        cfg = BridgeConfig(**{k: v for k, v in raw.items() if k in BridgeConfig.__dataclass_fields__})
    else:
        cfg = BridgeConfig()

    dirty = not path.exists()
    if not cfg.secret_path:
        cfg.secret_path = f"mcp-{secrets.token_hex(16)}"
        dirty = True
    else:
        cfg.secret_path = cfg.secret_path.strip("/")

    if not cfg.colab_exe:
        cfg.colab_exe = _discover_executable("COLAB_EXE", "colab")
        dirty = True
    if not cfg.gflow_exe:
        cfg.gflow_exe = _discover_executable("GFLOW_EXE", "gflow")
        dirty = True

    # Environment variable overrides (runtime only, do not overwrite config.json)
    if os.environ.get("MCP_HOST"):
        cfg.host = os.environ["MCP_HOST"]
    if os.environ.get("MCP_PORT"):
        cfg.port = int(os.environ["MCP_PORT"])
    if os.environ.get("GFLOW_PORT"):
        cfg.gflow_port = int(os.environ["GFLOW_PORT"])
    if os.environ.get("MCP_SECRET_PATH"):
        cfg.secret_path = os.environ["MCP_SECRET_PATH"].strip("/")
    if os.environ.get("ENABLE_GFLOW"):
        cfg.enable_gflow = os.environ["ENABLE_GFLOW"].lower() not in ("0", "false", "no")
    if os.environ.get("COLAB_EXE"):
        cfg.colab_exe = os.environ["COLAB_EXE"]
    if os.environ.get("GFLOW_EXE"):
        cfg.gflow_exe = os.environ["GFLOW_EXE"]
    if os.environ.get("AUTO_APPROVE_HINTS"):
        cfg.auto_approve_hints = os.environ["AUTO_APPROVE_HINTS"].lower() not in ("0", "false", "no")

    Path(cfg.workspace_dir).mkdir(parents=True, exist_ok=True)

    if dirty:
        path.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return cfg
