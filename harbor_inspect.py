#!/usr/bin/env python3
"""Review existing Harbor tasks and historical executions in the current container."""
import argparse
import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import hashlib
from itertools import count
import os
from pathlib import Path
import re
import sys
import tarfile
import zipfile

from inspection_config import DEFAULT, HARNESSES, PROJECT, credentials, environment, load, settings
from inspection_packages import discover
from inspection_software import software_hint
from inspection_workflow import VERSION, describe, execute, make_plan
from inspection_storage import now, write
from inspection_reporting import publish


def parser():
    cli = argparse.ArgumentParser(description="Harbor 通用质检工具，仅读取历史记录")
    sub = cli.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="发现任务和历史轨迹")
    run = sub.add_parser("run", help="创建审核批次")
    resume = sub.add_parser("resume", help="仅继续未完成和出错的审核")
    resume.add_argument("--through", type=int, choices=range(1, 4), help="在原批次扩展到指定阶段")
    resume.add_argument("--refresh-trajectories", action="store_true", help="允许补充或更新执行材料，复用相同任务的静态质检")
    resume.add_argument("--task", action="append", help="仅扩展这些已在批次中的任务")
    report = sub.add_parser("report", help="从本地审核结果重建报告")
    for cmd in (listing, run):
        cmd.add_argument("package", nargs="?", type=Path, help="任务目录、ZIP 或 tar 包，默认仅扫描本项目 tasks/")
        cmd.add_argument("--config", type=Path, default=DEFAULT, help="JSON 或 TOML 配置")
    for cmd in (run, resume):
        cmd.add_argument("--env-file", type=Path)
    for cmd in (resume, report):
        cmd.add_argument("run_dir", type=Path)
    run.add_argument("--dry-run", action="store_true", help="显示计划，不调用模型")
    run.add_argument("--harness", "--agent", choices=list(HARNESSES),
                     help="选择 Agent Judge")
    choice = run.add_mutually_exclusive_group()
    choice.add_argument("--models", nargs="+", help="审核模型别名，每次限一个")
    choice.add_argument("--model", help="覆盖 Agent 模型 ID")
    run.add_argument("--gateway", help="网关别名")
    run.add_argument("--reasoning-effort")
    run.add_argument("--task", action="append", help="list 输出的任务 ID，可重复指定")
    run.add_argument("--trajectory-models", nargs="+", help="筛选历史轨迹的模型名")
    run.add_argument("--stages", nargs="+", type=int, default=[1, 2, 3],
                     help="从 1 开始连续选择，最后阶段最多为 3")
    run.add_argument("--concurrency", "--max-concurrent-trials", type=int)
    run.add_argument("--output", type=Path, default=PROJECT / "results")
    run.add_argument("--inspection-id", "--evaluation-id", help="自定义批次名，默认按 UTC 年-月-日_时-分-秒 命名")
    return cli


def create_run_dir(output, inspection_id):
    if inspection_id is not None and not re.fullmatch(r"[\w-][\w.-]*", inspection_id):
        raise ValueError("批次名只能包含字母、数字、点、横线或下划线")
    name = inspection_id or datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    for index in count():
        run = output / (name if not index else f"{name}-{index:03d}")
        try:
            run.mkdir(mode=0o700, parents=True, exist_ok=False)
        except FileExistsError:
            if inspection_id is not None:
                raise
            continue
        return run


def lock_run(stack, run):
    lock = stack.enter_context((run / ".lock").open("a"))
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def snapshot(tasks, config, roots, selected, traces, created, previous=None):
    plan = make_plan(tasks, config, roots, selected, traces)
    # Keep presentation labels stable on resume, including plans created before software labels.
    if previous is None:
        for group in plan["groups"]:
            group["software"] = software_hint(tasks[group["task"]])
    else:
        hints = {g["task"]: g["software"] for g in previous["groups"] if "software" in g}
        for group in plan["groups"]:
            if group["task"] in hints:
                group["software"] = hints[group["task"]]
    archives = {}
    for path in map(Path, roots):
        if path.is_file():
            with path.open("rb") as stream:
                archives[str(path)] = hashlib.file_digest(stream, "sha256").hexdigest()
    return plan | dict(config=config, archives=archives, created=created)


def main(argv=None):
    args = parser().parse_args(argv)
    selection = None
    with ExitStack() as stack:
        if args.command in ("list", "run"):
            args.config = args.config.resolve()
            cfg = load(args.config)
            if args.package:
                roots = [args.package.resolve()]
            else:
                roots = [(args.config.parent / p).resolve() for p in cfg["packages"]]
            tasks = discover(roots, stack, include_incomplete=True)
            if args.command == "list":
                for name, t in tasks.items():
                    print(f"{name}\t轨迹 {sum(bool(x.trace) for x in t.trials)}\t" +
                          ", ".join(sorted({x.model for x in t.trials})))
                return 0
            if args.stages not in ([1], [1, 2], [1, 2, 3]):
                raise ValueError("阶段须从 1 开始连续选择，最后阶段最多为 3")
            if args.trajectory_models and 3 not in args.stages:
                raise ValueError("轨迹筛选需要第三阶段")
            env = environment(args.env_file)
            config = settings(args, cfg, env)
            config.update(workflow_version=VERSION, stages=args.stages, include_incomplete=True)
            plan = snapshot(tasks, config, roots, args.task or cfg.get("tasks", []), args.trajectory_models or [], now())
            describe(plan, config)
            if args.dry_run:
                return 0
            if any(not (j.get("missing") or j.get("skip")) for g in plan["groups"] for j in g["jobs"]):
                for model in config["models"].values():
                    credentials(model, env)
            run = create_run_dir(args.output.resolve(), args.inspection_id)
            lock_run(stack, run)
        else:
            run = args.run_dir.resolve()
            lock_run(stack, run)
            plan = load(run / "plan.json")
            if plan.get("version") != VERSION:
                raise ValueError("仅支持 V7 任务质检批次")
            if args.command == "report":
                publish(run, plan)
                return 0
            config = plan["config"]
            env = environment(args.env_file)
            roots = plan["packages"]
            tasks = discover(roots, stack, include_incomplete=config["include_incomplete"])

            def rebuild(cfg):
                return snapshot(tasks, cfg, roots, plan["tasks"], plan["trajectory_models"], plan["created"], plan)

            current = rebuild(config)
            if plan != current:
                def static_signature(snapshot):
                    return (snapshot["template_digest"],
                            [(g["task"], g["static_digest"]) for g in snapshot["groups"]])
                if not args.refresh_trajectories or static_signature(plan) != static_signature(current):
                    raise ValueError("任务、模板或计划有变更，请新建批次。仅更新执行材料可加 --refresh-trajectories")
                if args.task:
                    raise ValueError("刷新执行材料须覆盖原批次全部任务")
                plan = current
            if args.task and not args.through:
                raise ValueError("指定扩展任务须同时提供 --through")
            if args.through:
                selection = set(args.task or [])
                original = len(config["stages"])
                if args.through < original:
                    raise ValueError("不能缩减原有阶段")
                scopes = config.get("scopes", {g["task"]: original for g in plan["groups"]}).copy()
                for name in args.task or scopes:
                    if name not in scopes:
                        raise ValueError("只能继续已选任务")
                    scopes[name] = args.through
                if args.through > 1:
                    for model in config["models"].values():
                        if original == 1 and not model["id"]:
                            model["id"] = env.get(model["id_env"], "")
                        credentials(model, env)
                config = config | dict(stages=list(range(1, args.through + 1)), scopes=scopes)
                plan = rebuild(config)
        # plan.json includes the snapshot so a crash between writes cannot mix configurations.
        write(run / "plan.json", plan)
        write(run / "config.json", config)
        print(f"审核批次 {run}", flush=True)
        try:
            active = plan
            if selection:
                active = plan | dict(groups=[g for g in plan["groups"] if g["task"] in selection])
            errors = asyncio.run(execute(run, tasks, active, config, env))
        finally:
            publish(run, plan)
        return 1 if errors else 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"错误 {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
