"""V7 schedules one overview, one static review and at most one task recheck per task."""
import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import tempfile

from inspection_batch import materials
from inspection_config import PROJECT, credentials
from inspection_harness import parse_output, review
from inspection_inventory import inventory, readable, static_issues
from inspection_packages import fingerprint
from inspection_review import RecheckWorkspace, TaskWorkspace, process, without_supplementary
from inspection_storage import append_evidence, now, progress, records, response_record, task_folder, write
from inspection_validator import schema
from inspection_workspace import rubric

VERSION = 7
TITLES = {1: "任务概览", 2: "任务与 Judgement 静态质检", 3: "结合历史执行复核任务"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def make_plan(tasks, config, roots, selected, trace_models):
    if unknown := set(selected) - tasks.keys():
        raise ValueError("未发现指定任务 " + str(unknown))
    if len(config["models"]) != 1:
        raise ValueError("每个批次只允许一个 Agent Judge")
    alias, model = next(iter(config["models"].items()))
    if model["agent"] not in ("codex", "claude-code"):
        raise ValueError("仅支持 Agent Judge")
    groups, found, cache = [], set(), {}
    for task_id in dict.fromkeys(selected or tasks):
        task = tasks[task_id]
        rows = inventory(task)
        found.update(name for r in rows for name in (r["trajectory_model"], r["model_name"]))
        trials = [r for r in rows if r["readable"] and (
            not trace_models or {r["trajectory_model"], r["model_name"]}.intersection(trace_models))]
        gaps = static_issues(task)
        available = any(readable(p) for p in task.instructions.values())
        has_judge = any(readable(p) for p in task.judgement.values())
        limit = config.get("scopes", {}).get(task_id, 3)
        static_digest = fingerprint(task.materials(), cache)
        jobs = []
        for stage in config["stages"]:
            if stage > limit:
                continue
            job = dict(stage=stage, path=f"stage{stage}")
            if stage == 1:
                job.update(kind="overview", digest=digest([fingerprint(task.instructions, cache), rows]))
            elif stage == 2:
                job.update(kind="static" if has_judge else "task_only", digest=digest([static_digest, gaps]))
            else:
                files = materials(task, trials)
                job.update(kind="recheck", trials=trials, digest=digest([fingerprint(files, cache), trials]))
                if not trials:
                    job["skip"] = ("未提供历史执行" if not rows else
                                   "筛选范围内没有可读轨迹" if trace_models else "没有可读轨迹")
            if not available:
                job["missing"] = "缺少可读题面，保留任务清单和执行统计"
            jobs.append(job)
        groups.append(dict(task=task_id, reviewer=alias, model_id=model["id"], harness=model["agent"],
                           reasoning_effort=model["reasoning_effort"], path=task_folder(task_id),
                           inventory=rows, gaps=gaps, static_digest=static_digest, jobs=jobs))
    if len({g["path"] for g in groups}) != len(groups):
        raise ValueError("任务检查目录重名")
    if set(trace_models) - found:
        raise ValueError("未发现指定轨迹模型 " + str(set(trace_models) - found))
    templates = [(rubric(k), schema(k)) for k in ("overview", "static", "task_only", "recheck")]
    modules = ("workflow", "inventory", "review", "reader", "workspace", "normalize", "validator",
               "batch", "harness", "packages", "scoring", "coverage", "storage")
    templates.extend((PROJECT / f"inspection_{k}.py").read_text(encoding="utf-8") for k in modules)
    return dict(version=VERSION, packages=[str(p) for p in roots], tasks=selected, trajectory_models=trace_models,
                template_digest=digest(templates), groups=groups)


def describe(plan, config):
    counts = Counter()
    for group in plan["groups"]:
        for job in group["jobs"]:
            s = job["stage"]
            reason = job.get("missing") or job.get("skip")
            if not reason:
                counts[s] += 1
            detail = reason or (f"合并 {len(job['trials'])} 条执行" if s == 3 else "")
            print(group["task"], f"阶段 {s} · {TITLES[s]}", detail)
    print("，".join(f"阶段 {s} × {counts[s]}" for s in config["stages"]) +
          f"，计划审核 {sum(counts.values())} 次 Agent 调用")


def bind(job, static):
    if job["stage"] == 3:
        return job | dict(digest=digest([job["digest"], static]))
    return job


def read_unit(root, job):
    """Only a verified record bound to its raw answer can be reused or published."""
    if reason := job.get("missing") or job.get("skip"):
        return dict(status="unavailable" if job.get("missing") else "skipped", result={}, reason=reason)
    try:
        entry = records(root / (job["path"] + ".json"))
    except FileNotFoundError:
        return dict(status="pending", result={}, reason="尚未执行")
    except (OSError, ValueError):
        return dict(status="error", result={}, reason="阶段记录无法读取")
    try:
        if entry["digest"] == job["digest"] and entry["status"] == "error" and entry.get("evidence"):
            # Older runs stored rejected reviewer answers as execution errors.
            old = response_record(root, job, entry["evidence"], allow_rejected=True)
            if old.get("error") and "retained" not in old and not entry["result"]:
                return dict(status="incomplete", result={}, evidence=entry["evidence"],
                            reason="历史质检模型输出未通过校验，未采用该次回复")
        if entry["digest"] != job["digest"] or entry["status"] not in ("done", "incomplete"):
            raise ValueError("未通过校验或审核依据已变化")
        record = response_record(root, job, entry["evidence"], allow_rejected=entry["status"] == "incomplete")
        retained = record.get("retained")
        status = "done" if retained is None else "incomplete"
        if status != entry["status"] or (retained == []) != (record["error"] is not None):
            raise ValueError("质检记录状态不符")
        if retained == []:
            value, notes = {}, {}
        else:
            raw = parse_output(record["response"])
            if excluded := record.get("excluded"):
                subset = {part: raw[part] for part in retained} if retained else raw
                raw = without_supplementary(subset, job["kind"], excluded)
            value, notes = process(raw, job["kind"], recorded=record.get("normalizations", {}), retained=retained)
        if value != entry["result"]:
            raise ValueError("结果与原始回复不符")
        unit = dict(status=status, result=value, normalization=notes, evidence=entry["evidence"])
        unit["corrections"] = record.get("attempt", 1) - 1
        unit["excluded_count"] = len(record.get("excluded", []))
        if status == "incomplete":
            unit["reason"] = "质检模型输出未通过校验，未采纳无效内容"
            if retained:
                unit["reason"] += "，仅保留" + ("任务设计" if retained == ["task"] else "评分规则") + "结论"
        if record.get("revalidated_from"):
            unit["revalidated_from"] = record["revalidated_from"]
        if value and record.get("independent_recheck"):
            if (job["stage"] != 3 or value["resolutions"]
                    or any(f["static_id"] != "NEW" for f in value["findings"])):
                raise ValueError("独立复核不能引用或排除静态问题")
            unit["independent_recheck"] = True
        return unit
    except (ValueError, KeyError, TypeError, OSError, IndexError, OverflowError, AttributeError, RecursionError):
        return dict(status="error", result={}, reason="审核未完成或依据不一致，详见 Agent 日志")


def reviews(root, group):
    static = {}
    for job in group["jobs"]:
        bound = bind(job, static)
        entry = read_unit(root, bound)
        if job["stage"] == 2:
            static = entry["result"]
        yield bound | entry


async def execute(run, tasks, plan, config, env):
    model = next(iter(config["models"].values()))
    limit = asyncio.Semaphore(min(config["concurrency"], model["limit"], model["gateway_limit"]))
    errors, creds = [], None

    async def one(group, job, static):
        nonlocal creds
        task = tasks[group["task"]]
        root = run / group["path"]
        root.mkdir(mode=0o700, exist_ok=True)
        job = bind(job, static)
        label = f"[{task.name} S{job['stage']}]"
        entry = read_unit(root, job)
        if entry["status"] in ("done", "unavailable", "skipped"):
            progress(root, job, entry["status"])
            return entry["result"]
        if creds is None:
            creds = credentials(model, env)

        def log(text):
            for secret in creds:
                text = text.replace(secret, "[REDACTED]")
            line = f"{now()} {label} {text}"
            for path in (root / "agent.log", run / "agent-live.log"):
                with path.open("a", encoding="utf-8") as stream:
                    print(line, file=stream)
            print(line, flush=True)

        async with limit:
            progress(root, job, "running")
            info = dict(digest=job["digest"], started_at=now())

            def save_response(raw, error, attempt, feedback):
                info["evidence"] = append_evidence(root, job, response=raw, error=error,
                                                    attempt=attempt, feedback=feedback,
                                                    retained=getattr(ws, "retained", None),
                                                    excluded=getattr(ws, "excluded", []),
                                                    independent_recheck=job["stage"] == 3 and not static,
                                                    normalizations=ws.normalizations)

            try:
                log("开始 " + TITLES[job["stage"]])
                with tempfile.TemporaryDirectory(dir=PROJECT / "workspaces") as temp:
                    cls, extra = (RecheckWorkspace, static) if job["stage"] == 3 else (TaskWorkspace, group)
                    ws = await asyncio.to_thread(cls, Path(temp), task, job, extra)
                    append_evidence(root, job, materials={k: {x: v for x, v in d.items() if x != "file"}
                                                          for k, d in ws.catalog.items()})
                    if ws.missing:
                        raise ValueError("，".join(ws.missing))
                    result = await review(ws, model, creds, config, log, save_response)
                    status = "incomplete" if hasattr(ws, "retained") else "done"
            except Exception as exc:
                status, result = "error", {}
                errors.append(label)
                log(f"审核出错 {type(exc).__name__} {exc}".splitlines()[0][:1000])
            write(root / (job["path"] + ".json"),
                  info | dict(status=status, result=result, finished_at=now()))
            progress(root, job, status)
            log(status)
            return result

    (PROJECT / "workspaces").mkdir(exist_ok=True)
    groups = plan["groups"]
    await asyncio.gather(*(one(g, g["jobs"][0], {}) for g in groups))
    if len(config["stages"]) > 1:
        from inspection_reporting import publish
        publish(run, plan, interim=True)

    async def assess(group):
        static = {}
        for job in group["jobs"][1:]:
            result = await one(group, job, static)
            if job["stage"] == 2:
                static = result
    await asyncio.gather(*(assess(g) for g in groups))
    return len(errors)
