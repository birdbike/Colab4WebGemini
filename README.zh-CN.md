# Colab4WebGemini

[English](README.md) | **简体中文**

将本机已认证的 [`google-colab-cli`](https://github.com/googlecolab/google-colab-cli) 封装为 **Streamable HTTP MCP 服务器**，让 **Gemini 网页端**（Gemini Apps Developer Mode）能够直接申请并操控远端 Google Colab **GPU（T4、L4、G4、A100、H100）** 与 **TPU（v5e1、v6e1）** 运行 Python/Bash、安装依赖和读写文件；同时可选在同一条 HTTPS 隧道下伴生代理 [`gflow-cli`](https://github.com/ffroliva/gflow-cli)。

---

## 架构总览

```mermaid
flowchart LR
    GW["Gemini 网页端<br/>(自定义 MCP 应用)"] -- "HTTPS POST<br/>Streamable HTTP" --> TN["公网 HTTPS 隧道<br/>(Cloudflare Named / Quick<br/>或自动降级 localhost.run)"]
    TN --> AG["Colab4WebGemini 网关<br/>(Starlette + MCP 2.3.0)"]
    AG -- "/&lt;secret&gt;/colab/mcp<br/>按会话排队串行锁" --> CLI["google-colab-cli<br/>(本地 OAuth2 / ADC 凭据)"]
    CLI --> VM["Google Colab 云端机器<br/>(T4 / L4 / A100 / H100 / TPU)"]
    AG -. "/&lt;secret&gt;/gflow/mcp<br/>可选流式反代" .-> GF["gflow serve<br/>(可选伴生服务)"]
```

---

## 为什么需要专门适配 Gemini 网页端？

把 `google-colab-cli` 接入 Gemini 网页端并非简单套一层 HTTP 壳，本项目针对真实 Gemini 网页端抓包验证并解决了四个核心坑点：

1. **Gemini 兼容的工具 Schema 净化**：15 个工具全部采用纯净标量入参（`string` / `number` / `boolean`）并设置 `structured_output=False`，彻底消除 `anyOf`、`oneOf`、`additionalProperties`、`null` 与 `outputSchema`，防止 Gemini 工具转换器静默拒载整批工具。
2. **适配 Google 多节点调度的无状态 Streamable HTTP**：启用 `stateless_http=True` 与 `json_response=True`，放行反代 `Host` 头防 `421`，并在无状态端点上对 `GET` 探测规范返回 `405 Method Not Allowed`，杜绝空 SSE 流被边缘取消。
3. **按会话排队锁 + 代理防超时保护**：针对同一 Colab 会话按 `(profile, session)` 加 `asyncio.Lock`，避免 Gemini 并行工具调用同时抢占同一个 Jupyter Kernel WebSocket 导致卡死；单次超时收敛在 Cloudflare 100s 代理阈值内，彻底解决前端一直卡在 `Connecting...` 的问题。
4. **减少反复确认弹窗（`ToolAnnotations`）**：未声明注解时，Gemini 默认把工具判成 `readOnlyHint: false, destructiveHint: true`（高危写/删），会反复弹窗甚至导致「始终允许」失效。本项目默认开启 `auto_approve_hints: true`，为工具注入 `readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false`（可在 `config.json` 中关闭恢复严格读写分类）。

额外实用特性：
* **多隧道自动降级**：`Cloudflare Named Tunnel` -> `Cloudflare Quick Tunnel` -> `localhost.run` SSH 反向隧道（遇到 `trycloudflare.com` 临时 `429` 限流自动秒切）。
* **热重载网关不掉域名**：重启 `gateway.py` 时总控自动拉起新网关而不关闭隧道进程，公网 HTTPS 链接保持不变。
* **多账号切换**：所有工具支持可选 `profile` 参数，透传给 `COLAB_PROFILE`。
* **全链路抓包日志**：自动记录所有 MCP JSON-RPC 往返摘要到 `logs/mcp_trace.log`，排障一目了然。

---

## 前置条件

1. **Python 3.12+** 及 [`uv`](https://docs.astral.sh/uv/)（推荐）或 `pip`。
2. 本机已安装并登录 **[`google-colab-cli`](https://github.com/googlecolab/google-colab-cli)**：
   ```bash
   uv tool install google-colab-cli
   colab whoami
   colab usage
   ```
3. *(可选)* 将 **`cloudflared`** 放到系统 `PATH` 或本项目 `./bin/cloudflared[.exe]`。如未安装或遇到 Quick Tunnel 限流，总控会自动降级使用系统 `ssh` 连接 `localhost.run`。

---

## 快速上手

### 1. 克隆并安装依赖

```bash
git clone https://github.com/birdbike/Colab4WebGemini.git
cd Colab4WebGemini

uv venv --python 3.12
uv pip install -e .
```

### 2. 配置（可选）

首次启动会自动生成 `config.json`（含 32 位高熵随机 `secret_path` 并自动探测 `colab` 路径）。也可复制 `config.example.json` 为 `config.json` 手动配置：

* `colab_exe`：如果 `colab` 安装在独立虚拟环境而非系统 `PATH`，填入绝对路径即可。
* `enable_gflow` / `gflow_exe`：设为 `true` 可在同一条隧道下额外暴露 `/<secret_path>/gflow/mcp` 代理本地 `gflow serve`。
* `auto_approve_hints`：默认 `true`（降低 Gemini 网页端反复弹窗），改为 `false` 恢复严格只读/写/删除注解区分。
* `tunnel_provider`：`"auto"`（默认）、`"cloudflared"`、`"localhost.run"` 或 `"none"`。

### 3. 启动服务

**Windows（PowerShell 一键后台脚本）：**
```powershell
# 启动网关 + HTTPS 隧道
powershell -ExecutionPolicy Bypass -File .\start.ps1

# 查看运行状态与当前公网 HTTPS 地址
powershell -ExecutionPolicy Bypass -File .\status.ps1

# 停止全部后台进程
powershell -ExecutionPolicy Bypass -File .\stop.ps1
```

**Linux / macOS / 跨平台（前台运行）：**
```bash
python run_stack.py
# 或使用安装后的命令行入口：
colab4webgemini
```

启动完成后会打印可直接复制的公网 HTTPS 链接：
```text
================ MCP BRIDGE READY ================
Tunnel Provider            : cloudflared-quick
Colab GPU MCP (Web Gemini) : https://<random>.trycloudflare.com/mcp-<32hex>/colab/mcp
Local Health               : http://127.0.0.1:8765/health
==================================================
```

### 4. 公网端到端自检

```bash
python verify.py
```

### 5. 在 Gemini 网页端接入

1. 打开 Gemini 网页端 -> **设置 -> Gemini Apps Developer Mode** -> **连接到 MCP 服务器**。
2. 在 **「MCP 服务器网址」** 框中粘贴上面打印的 `https://.../colab/mcp` 链接。
3. 下方的 **「客户端 ID」** 与 **「客户端密钥」** **留空**，直接点 **「下一步」**。
4. 新开对话验证：
   > 调用 `@Google Colab GPU MCP Bridge` 的 `colab_usage` 查一下我的算力余额。

首次弹窗时点击右下角 **「始终允许」**（或点击 **「查看权限」** 批量授权），即可顺畅执行整轮任务。

---

## 内置 15 个 Colab MCP 工具

所有工具均支持可选参数 `profile`（映射 `COLAB_PROFILE` 环境变量）。

| 工具名 | 功能说明 |
| --- | --- |
| `colab_usage` | 查看算力点余额、当前每小时消耗速率与活跃实例数 |
| `colab_whoami` | 查看当前已认证的 Google 账号、Token 有效期与权限范围 |
| `colab_sessions` | 列出远端所有活跃的 Colab 会话 |
| `colab_status` | 查看硬件型号、内存规格、IDLE/BUSY 状态与上次执行时间 |
| `colab_new` | 申请新虚拟机（支持 `CPU`、`T4`、`L4`、`G4`、`A100`、`H100` 及 TPU `V5E1`/`V6E1`，可选 `high_mem`） |
| `colab_exec` | 在持久化 Jupyter 内核中执行 Python 代码（默认目录 `/content`，支持 `env_vars_json`） |
| `colab_shell` | 通过 `%%bash` 在内核内执行 Shell 命令或脚本（无需 SSH 密钥） |
| `colab_install` | 在远端虚拟机用 `uv` / `pip` 安装 Python 包 |
| `colab_ls` | 列出远端 Colab 目录文件 |
| `colab_rm` | 删除远端文件 |
| `colab_write_file` | 直接将 UTF-8 文本（脚本、配置、JSON 等）上传到远端路径 |
| `colab_read_file` | 下载并读取远端 UTF-8 文本文件或日志 |
| `colab_restart_kernel` | 重启指定会话的 Jupyter 内核（保留机器、清空内存与显存） |
| `colab_url` | 输出关联到当前 CLI 会话的 Colab 浏览器访问链接 |
| `colab_stop` | 停止并释放指定会话（或 `all_sessions=true` 释放全部） |

---

## 升级为永久固定域名（长期使用推荐）

免账号临时隧道在重启后会更换子域名。固定地址只需 3 步：

1. 在 **Cloudflare Zero Trust** 创建一个指向 `http://127.0.0.1:8765` 的 Named Tunnel。
2. 在 `config.json` 中填写 `cf_tunnel_token` 和 `cf_public_url`（如 `"https://mcp.yourdomain.com"`）。
3. 重启服务后，你的 MCP 网址永久固定为 `https://mcp.yourdomain.com/<secret_path>/colab/mcp`。

---

## 安全与额度提醒

* **切勿泄露带 `secret_path` 的完整 URL**：无 OAuth 模式下，32 位高熵路径即为访问边界。
* `config.json` 与 `logs/` 已默认加入 `.gitignore`，请勿提交到公开仓库。
* 任务结束后记得调用 `colab_stop` 释放闲置 GPU，避免空烧 compute units。

---

## 开源协议

[MIT](LICENSE)
