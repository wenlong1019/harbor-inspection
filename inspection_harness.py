"""Run one isolated Agent Judge process per review attempt."""
import asyncio
import json
import os
import re
from pathlib import Path
import shutil
import signal
import sys

from inspection_validator import schema

LAUNCHER = Path(__file__).with_name("inspection_sandbox.py").resolve()


def parse_output(text):
    text = text.strip()
    if "\n" in text and text.startswith(("\x60\x60\x60json", "\x60\x60\x60")) and text.endswith("\x60\x60\x60"):
        text = text.split("\n", 1)[1][:-3].strip()
    return json.loads(text)


def cli_spec(ws, model, credentials, config):
    url, key = credentials
    root = ws.root
    tmp = root / "tmp"
    tmp.mkdir(exist_ok=True)
    env = {"HOME": str(root), "TMPDIR": str(tmp), "PATH": os.environ["PATH"], "LANG": "C.UTF-8",
           "NO_COLOR": "1", "TERM": "dumb", "PWD": str(root)}
    effort = model["reasoning_effort"]
    reader = {"command": str(Path(sys.executable).resolve()), "args": ["-I", str(root / "reader.py")]}
    if model["agent"] == "codex":
        home = root / ".codex"
        home.mkdir(exist_ok=True)
        env.update(CODEX_HOME=str(home), INSPECTION_GATEWAY_KEY=key)
        (root / "output.json").write_text(json.dumps(schema(ws.output_type)))
        cmd = [shutil.which("codex"), "exec", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
               "--ignore-rules", "--sandbox", "read-only", "--color", "never", "--model", model["id"],
               "--json", "--output-schema", "output.json", "--output-last-message", "answer.json"]
        opts = {"model_provider": "inspection", "model_providers.inspection.name": "Inspection",
                "model_providers.inspection.base_url": url, "model_providers.inspection.wire_api": "responses",
                "model_providers.inspection.env_key": "INSPECTION_GATEWAY_KEY",
                "model_providers.inspection.stream_idle_timeout_ms": config["api_wait_timeout_ms"],
                "model_providers.inspection.request_max_retries": config["retries"],
                "approval_policy": "never", "analytics.enabled": False, "web_search": "disabled", "features.shell_tool": False, "features.unified_exec": False,
                "features.apps": False, "features.plugins": False, "features.multi_agent": False,
                "features.shell_snapshot": False, "features.skip_host_skill_discovery": True}
        if effort:
            opts["model_reasoning_effort"] = effort
        if ws.tools:
            reader["required"] = True
            opts.update({"mcp_servers.inspection." + k: v for k, v in reader.items()})
        for k, v in opts.items():
            cmd.extend(["-c", k + "=" + json.dumps(v)])
        cmd.append("-")
    elif model["agent"] == "claude-code":
        env.update(ANTHROPIC_API_KEY=key, ANTHROPIC_BASE_URL=url, API_TIMEOUT_MS=str(config["api_wait_timeout_ms"]),
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1")
        cmd = [shutil.which("claude"), "-p", "--bare", "--no-session-persistence", "--disable-slash-commands",
               "--strict-mcp-config", "--model", model["id"], "--output-format", "json", "--tools", "",
               "--permission-mode", "dontAsk"]
        if ws.tools:
            cmd.extend(["--mcp-config", json.dumps({"mcpServers": {"inspection": reader}}),
                        "--allowedTools", "mcp__inspection__read_material"])
        if effort:
            cmd.extend(["--effort", effort])
    else:
        raise ValueError("只支持 Agent Judge")
    return [sys.executable, "-I", str(LAUNCHER), *cmd], env


async def cli(ws, model, creds, cfg, prompt, log):
    cmd, env = cli_spec(ws, model, creds, cfg)
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=ws.root, env=env, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                start_new_session=True, limit=16 * 1024**2)

    async def events():
        # Only expose lifecycle and known tool names. Never forward prompts or raw events.
        async for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") in ("turn.failed", "error"):
                message = str(event.get("error") or event.get("message") or "")
                code = re.search(r"\b[45]\d\d\b", message)
                reason = next((word for word in ("timeout", "timed out", "schema", "rate limit", "reconnect",
                                                  "connection", "unauthorized") if word in message.lower()), "")
                log(f"Agent 通信异常 {code[0] if code else ''} {reason}".rstrip())
            item = event.get("item") or {}
            if event.get("type") == "turn.started":
                log("Agent 开始审核")
            if event.get("type") == "turn.completed":
                log("Agent 完成审核，校验输出")
            if item.get("type") == "mcp_tool_call" and item.get("tool") == "read_material":
                if event.get("type") == "item.completed":
                    log("read_material " + ("失败" if item.get("error") else "完成"))

    try:
        if model["agent"] == "codex":
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
            _, err, _ = await asyncio.gather(events(), proc.stderr.read(), proc.wait())
            out = b""
        else:
            out, err = await proc.communicate(prompt.encode())
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    log(f"CLI exit={proc.returncode} stderr={len(err)}")
    if proc.returncode:
        error = err.decode(errors="replace").replace(creds[1], "[REDACTED]").replace(creds[0], "[URL]")
        raise ValueError(f"{model['agent']} 退出 {proc.returncode} {error[-650:]}")
    if model["agent"] == "codex":
        return (ws.root / "answer.json").read_text(encoding="utf-8")
    data = json.loads(out)
    if data.get("is_error"):
        raise ValueError("Claude Code 返回错误")
    return data["result"]


async def review(ws, model, creds, cfg, log, save_response):
    prompt = ws.prompt(cfg["inline_chars"], schema(ws.output_type))
    log(f"review agent={model['agent']} model={model['id']} effort={model['reasoning_effort']} chars={len(prompt)}")
    async with asyncio.timeout(cfg["timeout"]):
        raw = await cli(ws, model, creds, cfg, prompt, log)
        if not isinstance(raw, str) or (len(creds[1]) >= 8 and creds[1] in raw):
            raise ValueError("Agent 返回无效或含网关密钥，已丢弃")
        try:
            parsed = parse_output(raw)
            result = ws.validate_response(parsed)
        except ValueError as exc:
            save_response(raw, str(exc))
            raise
        save_response(raw, None)
        return result
