"""Harbor-style model aliases. Plans contain environment variable names, never their values."""
import json
import os
from pathlib import Path
import re
import shutil
import tomllib
from urllib.parse import urlsplit

PROJECT = Path(__file__).resolve().parent
DEFAULT = PROJECT / "configs/inspection.json"
HARNESSES = {
    "codex": ("responses", "CODEX_API_BASE_URL", "CODEX_API_KEY", "CODEX_MODEL"),
    "claude-code": ("anthropic", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_MODEL_ID"),
}


def load(path):
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else tomllib.loads(text)


def environment(env_file):
    env = os.environ.copy()
    if env_file is None and (PROJECT / ".env").is_file():
        env_file = PROJECT / ".env"
    if env_file:
        for i, raw in enumerate(Path(env_file).read_text(encoding="utf-8-sig").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.removeprefix("export ").partition("=")
            if not sep or not re.fullmatch(r"[A-Za-z_]\w*", key.strip()):
                raise ValueError(f"环境文件第 {i} 行无效")
            value = value.strip()
            if value.startswith(("'", '"')):
                value = value[1:value.rfind(value[0])] if value.count(value[0]) >= 2 else value
            else:
                value = value.split(" #", 1)[0].strip()
            env[key.strip()] = value
    return env


def count(value, minimum=1):
    if type(value) != int or value < minimum:
        raise ValueError(f"配置需要不小于 {minimum} 的整数，收到 {value!r}")
    return value


def settings(args, config, env):
    cfg = config
    if not isinstance(config.get("models"), dict):
        path = args.config.parent / config.get("models_file", "models.toml")
        if not path.exists() and "models_file" not in config:
            path = DEFAULT.parent / "models.toml"
        cfg = load(path)
    registry, gateways = cfg.get("models", {}), cfg.get("gateways", {})
    defaults = config.get("default_models") or config.get("models") or registry
    aliases = args.models or ([args.harness] if args.harness else list(defaults))
    if args.model:
        fallback = aliases[0] if aliases else "codex"
        aliases = [args.harness or next((k for k, v in registry.items() if v.get("id") == args.model), fallback)]
    if not aliases:
        raise ValueError("请用 --models 指定审核模型")
    limit = count(args.concurrency if args.concurrency is not None else config.get("max_concurrent_trials", 4))
    models = {}
    for alias in dict.fromkeys(aliases):
        if not re.fullmatch(r"[a-zA-Z0-9][\w.-]*", alias):
            raise ValueError("模型别名无效")
        if alias not in registry and alias not in HARNESSES:
            raise ValueError(f"未定义审核模型 {alias}")
        spec = registry.get(alias, {})
        inferred = {"anthropic": "claude-code", "chat": "api"}.get(spec.get("gateway"), "codex")
        configured_agent = spec.get("agent") or (alias if alias in HARNESSES else inferred)
        if configured_agent not in HARNESSES or alias == "api":
            raise ValueError("只支持 Agent Judge")
        agent = args.harness or configured_agent
        if agent not in HARNESSES:
            raise ValueError(f"未知 harness {agent}")
        default_gateway, _, _, model_env = HARNESSES[agent]
        override = agent != configured_agent
        gateway = args.gateway or (None if override else spec.get("gateway")) or default_gateway
        if args.gateway and gateway not in gateways:
            raise ValueError(f"未定义网关 {gateway}")
        gw = gateways.get(gateway, {})
        refs = gw.get("agent_env", {}) | ({} if override else spec.get("agent_env", {}))
        if any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z_]\w*", v) for v in refs.values()):
            raise ValueError("agent_env 只能引用环境变量名")
        model_env = spec.get("id_env", model_env)
        model_id = args.model or spec.get("id") or env.get(model_env, "")
        models[alias] = dict(agent=agent, id=model_id, id_env=model_env, gateway=gateway, refs=refs,
                             reasoning_effort=args.reasoning_effort or spec.get("reasoning_effort"),
                             limit=count(spec.get("max_concurrent_trials", limit)),
                             gateway_limit=count(gw.get("max_concurrent_trials", limit)))
    retry = config.get("network_retry", {})
    if type(retry) is int:
        retry = {"max_retries": retry}
    return dict(models=models, concurrency=limit,
                stages=args.stages, timeout=count(config.get("review_timeout_sec", 1800)),
                api_wait_timeout_ms=count(config.get("api_wait_timeout_ms", 300000)),
                retries=count(retry.get("max_retries", 2), 0), backoff=count(retry.get("backoff_sec", 3), 0),
                inline_chars=count(config.get("inline_chars", 65000)))


def credentials(model, env):
    agent = model["agent"]
    if agent not in HARNESSES:
        raise ValueError("仅支持 Agent Judge")
    _, url_name, key_name, _ = HARNESSES[agent]
    if not model["id"]:
        raise ValueError(f"缺少模型 ID，请配置 {model['id_env']} 或 --model")
    if not shutil.which("claude" if agent == "claude-code" else "codex"):
        raise ValueError(f"找不到 {agent} CLI")
    url_ref = model["refs"].get(url_name, url_name)
    key_ref = model["refs"].get(key_name, key_name)
    url, key = env.get(url_ref, "").rstrip("/"), env.get(key_ref, "")
    if not url or not key:
        raise ValueError(f"请在环境变量或 --env-file 提供 {url_ref} 和 {key_ref}")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise ValueError(f"{url_ref} 需要不含凭据、查询或锚点的 HTTP(S) 地址")
    return url, key
