"""Shared task discovery checks and lossless, per-execution facts for V7."""
from decimal import Decimal
import json
from pathlib import Path
import tomllib

from inspection_batch import describe_trials
from inspection_packages import is_build_definition, task_steps
from inspection_scoring import number
from inspection_workspace import MAX_TEXT

CONFIG = '补充 UTF-8 格式的 TOML 配置，例如 schema_version = "1.4"，并填写实际运行参数。'
INSTRUCTION = "补充非空的 UTF-8 Markdown 题面，写明目标、输入和交付要求。多步骤任务放在 steps/<步骤>/instruction.md。"
ENVIRONMENT = "提供非空的 environment/Dockerfile、Containerfile 或 Compose 文件，也可在 task.toml 的 [environment] 中填写 docker_image。"
JUDGEMENT = "提供可读的评分脚本（如 tests/test.sh、tests/judge.py）或评分说明（如 judgement.md），写明计分规则。"


def read_text(path):
    if not path or not path.is_file():
        raise ValueError("缺少文件")
    if path.stat().st_size > MAX_TEXT:
        raise ValueError("单文件超过 64 MiB，请精简")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("编码不是 UTF-8") from None
    if "\x00" in text:
        raise ValueError("文件含二进制数据")
    if not text.strip():
        raise ValueError("文件为空")
    return text


def check_trace(path):
    text = read_text(path)
    if path.suffix == ".jsonl":
        steps = 0
        for i, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                raise ValueError(f"第 {i} 行不是有效 JSON") from None
            if not isinstance(entry, dict) or not entry:
                raise ValueError(f"第 {i} 行缺少有效记录")
            if steps == 0 and not set(entry).intersection({"step_id", "action", "message", "role", "source", "tool_calls"}) and (
                    set(entry).intersection({"schema_version", "session_id", "agent", "metadata", "final_metrics"})
                    or entry.get("type") in ("metadata", "session_meta")):
                continue
            steps += 1
        if not steps:
            raise ValueError("未找到执行步骤")
        return steps if path.name == "trajectory.jsonl" else None
    elif path.suffix == ".json":
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            raise ValueError("JSON 格式错误") from None
        steps = value.get("steps") if isinstance(value, dict) else value
        if not isinstance(steps, list) or not steps or not all(isinstance(s, dict) and s for s in steps):
            raise ValueError("缺少非空的执行步骤数组")
        return len(steps)
    return None  # Native log records need not correspond to steps.


def static_issues(task):
    issues = []

    def issue(stage, path, reason, fix):
        issues.append(dict(stage=stage, path=path, reason=reason, fix=fix,
                           area="judgement" if fix == JUDGEMENT else "task"))

    def require_one(stage, files, default, fix):
        errors = []
        for name, path in files:
            try:
                read_text(path)
                return
            except ValueError as exc:
                errors.append((name, str(exc)))
        if errors:
            for name, reason in errors[:3]:
                issue(stage, name, reason, fix)
        else:
            issue(stage, default, "缺少材料", fix)

    config = task.environment.get("task.toml")
    has_image = False
    configs = {"task.toml": config}
    configs.update((n, p) for n, p in task.environment.items() if n.endswith("/task.toml"))
    for name, path in configs.items():
        try:
            contents = tomllib.loads(read_text(path))
            if not contents:
                raise ValueError("配置为空")
            env = contents.get("environment", {})
            if not isinstance(env, dict):
                raise ValueError("environment 应为 TOML 表")
            image = env.get("docker_image")
            if isinstance(image, str) and image.strip():
                has_image = True
        except (tomllib.TOMLDecodeError, RecursionError) as exc:
            issue(2, name, f"TOML 格式错误（{str(exc)[:120]}）", CONFIG)
        except ValueError as exc:
            issue(2, name, str(exc), CONFIG)

    expected = set(task.instructions)
    if config:
        expected.update(f"steps/{step.name}/instruction.md" for step in task_steps(config.parent))
    for name in sorted(expected or {"instruction.md"}):
        try:
            read_text(task.instructions.get(name))
        except ValueError as exc:
            issue(1, name, str(exc), INSTRUCTION)

    if not has_image:
        definitions = ((n, p) for n, p in task.environment.items() if is_build_definition(p))
        require_one(2, definitions, "environment/Dockerfile", ENVIRONMENT)
    require_one(2, task.judgement.items(), "tests/ 或 judgement.md", JUDGEMENT)
    return issues


def score_facts(trial):
    """Never assign a sample aggregate or use a submitted file as the verifier result."""
    values = {}
    model = None
    for name, path in trial.files.items():
        parts = Path(name).parts
        if {"artifacts", "workspace", "agent"} & set(parts):
            continue
        if path.name not in {"reward.json", "reward.txt", "result.json", "execution-result.json"}:
            continue
        if path.stat().st_size > MAX_TEXT:
            continue
        try:
            raw = read_text(path).strip()
            data = json.loads(raw, parse_float=Decimal) if path.suffix == ".json" else raw
            if path.name in ("result.json", "execution-result.json"):
                agent = data.get("agent_info")
                info = agent.get("model_info") if isinstance(agent, dict) else None
                if isinstance(info, dict):
                    label = info.get("name") or info.get("model_name")
                    if isinstance(label, str) and label.strip():
                        model = label
                value = data.get("verifier_result", {}).get("rewards", {}).get("reward")
                if value is None and path.name == "execution-result.json":
                    value = data.get("reward")
            else:
                value = data.get("reward") if isinstance(data, dict) else data
            if (n := number(value)) is not None:
                values[name] = str(n)
        except (AttributeError, OSError, ValueError, RecursionError):
            continue
    direct = {k: v for k, v in values.items() if "/verifier/" in k}
    scores = {**direct, **values}
    conflict = len({number(v) for v in scores.values()}) > 1
    return dict(model_name=model or trial.model, score=None if conflict else next(iter(scores.values()), None),
                score_conflict=conflict, score_sources=scores)


def inventory(task):
    rows = describe_trials(task.trials)
    for trial, row in zip(task.trials, rows, strict=True):
        row.update(steps=None, readable=False, warning=None, **score_facts(trial))
        if not trial.trace:
            row["warning"] = "无步骤记录"
            continue
        try:
            row["steps"] = check_trace(trial.files[trial.trace])
            row["readable"] = True
        except (OSError, ValueError) as exc:
            row["warning"] = str(exc)
    return rows


def check_task(task):
    issues = static_issues(task)
    rows = inventory(task)
    for trial, row in zip(task.trials, rows, strict=True):
        if not row["readable"] and (trial.trace or row["score"] is None):
            issues.append(dict(stage=3, path=f"traj/{trial.name}/" + Path(trial.trace or "trajectory.json").name,
                               reason=row["warning"], fix="此条仅展示可用信息，不影响任务质检。"))
    return dict(name=task.name, trials=sum(r["readable"] for r in rows),
                has_instruction=any(readable(p) for p in task.instructions.values()), issues=issues)


def readable(path):
    try:
        read_text(path)
        return True
    except (OSError, ValueError):
        return False
