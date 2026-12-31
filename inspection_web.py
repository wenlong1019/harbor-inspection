"""Single-worker web console for the existing file-based inspection pipeline."""
import asyncio
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from inspection_config import DEFAULT, PROJECT, credentials, environment, load, settings
from inspection_packages import ARCHIVES
from inspection_workflow import TITLES, VERSION
from inspection_storage import now, task_folder, write
from harbor_inspect import lock_run, parser
from inspection_decisions import HISTORY, VERDICTS, decision_state
from inspection_reporting import publish, task_report
from inspection_software import report_software
from web.report_export import render_markdown, write_archive

WEB = PROJECT / "web" / "static"
DATA = PROJECT / ".inspection-web"
PACKAGES = DATA / "packages"
RESULTS = PROJECT / "results"
MAX_UPLOAD = 1024**3
workers = set()
upload_lock = asyncio.Lock()
scan_lock = asyncio.Lock()
export_slots = asyncio.Semaphore(2)
log = logging.getLogger("uvicorn.error")


def agent_settings():
    args = parser().parse_args(["run", "--harness", "codex"])
    env = environment(None)
    config = settings(args, load(DEFAULT), env)
    model = config["models"]["codex"]
    credentials(model, env)
    return dict(model=model["id"], harness="codex", effort=model["reasoning_effort"],
                concurrency=min(config["concurrency"], model["limit"], model["gateway_limit"]))


def existing_plan(item):
    if not re.fullmatch(r"[\w-][\w.-]*", item.get("batch", "")):
        return
    path = RESULTS / item["batch"] / "plan.json"
    if path.is_file() and not path.is_symlink():
        plan = load(path)
        if (plan.get("version") == VERSION and plan["packages"] == [str(PACKAGES / item["id"] / item["name"])]
                and all(g["harness"] == "codex" for g in plan["groups"])):
            return plan


def read_reports():
    """Use public summary rows as an allowlist. Never serve user-provided paths."""
    for batch in sorted(RESULTS.glob("*/summary.json"), reverse=True):
        root = batch.parent
        if root.is_symlink() or batch.is_symlink():
            continue
        try:
            for row in load(batch):
                if row.get("workflow_version") != VERSION:
                    continue
                stamp = datetime.fromisoformat(row["created"])
                report = (root / row["report"]).resolve()
                if (report.name != "report.md" or report.parent.parent != root
                        or report.parent.name != task_folder(row["task"])):
                    continue
                key = hashlib.sha256(str(report.relative_to(RESULTS)).encode()).hexdigest()[:24]
                yield row | dict(id=key, batch=root.name, created=stamp.isoformat(), software=report_software(row)), report
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("Cannot read batch %s", root.name)


def find_report(key):
    for row, path in read_reports():
        if row["id"] == key:
            return row, path
    raise HTTPException(404, "未找到报告")


def edit_decision(key, edit):
    row, path = find_report(key)
    root, run = path.parent, path.parent.parent
    with ExitStack() as stack:
        try:
            lock_run(stack, run)
        except BlockingIOError:
            raise HTTPException(409, "批次正在运行或更新，请稍后再试")
        if any(p.get("batch") == run.name and p["state"] == "running" for p in packages()):
            raise HTTPException(409, "请等待当前批次结束后再修改结论")
        if not (run / "plan.json").is_file() or (run / "plan.json").is_symlink():
            raise HTTPException(409, "批次计划不可用")
        plan = load(run / "plan.json")
        if plan.get("version") != VERSION or any(
                g["path"] != task_folder(g["task"]) or (run / g["path"]).is_symlink()
                for g in plan["groups"]):
            raise HTTPException(409, "批次计划与报告不一致")
        group = next((g for g in plan["groups"] if g["task"] == row["task"] and g["path"] == root.name), None)
        if group is None:
            raise HTTPException(409, "本题已不在当前批次中")
        current, _, jobs = task_report(root, group, plan["created"], interim=True)
        state, basis, events = decision_state(root, group, jobs, current["automatic_quality"])
        if not edit:
            return dict(task=row["task"], batch=row["batch"], history=events, **state)
        if edit["version"] != state["decision_version"]:
            raise HTTPException(409, "这份报告已有更新，请关闭窗口后重新打开")
        verdict, reason = edit["verdict"], edit["reason"]
        if verdict == "AUTO" and not state["manual_verdict"]:
            raise HTTPException(409, "当前已采用自动结论")
        if verdict == state["manual_verdict"] and reason == state["manual_reason"]:
            return state
        event = dict(time=now(), basis=basis, automatic=state["automatic_quality"],
                     previous=state["task_quality"], verdict=verdict, reason=reason)
        target = root / HISTORY
        write(target, {"events": [*events, event]})
        try:
            publish(run, plan)
        except Exception:
            # Keep the audit trail and displayed reports consistent if an export fails.
            if events:
                write(target, {"events": events})
            else:
                target.unlink(missing_ok=True)
            publish(run, plan)
            raise
        return decision_state(root, group, jobs, state["automatic_quality"])[0]


async def decision(request):
    edit = None
    if request.method == "POST":
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 8192:
                raise HTTPException(413, "人工说明过长")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or set(body) - {"verdict", "reason", "version"}:
                raise ValueError()
            verdict, reason, version = body["verdict"], body.get("reason", ""), body["version"]
            if verdict not in (*VERDICTS, "AUTO") or not isinstance(reason, str) or not isinstance(version, str):
                raise ValueError()
            reason.encode("utf-8")
            if len(reason) > 500 or "\x00" in reason:
                raise HTTPException(400, "人工说明不得超过 500 字或包含空字符")
            edit = dict(verdict=verdict, reason=reason.strip(), version=version)
        except (ValueError, KeyError, RecursionError):
            raise HTTPException(400, "请选择有效的人工结论")
    try:
        result = await run_in_threadpool(edit_decision, request.path_params["key"], edit)
        return JSONResponse(result)
    except (OSError, ValueError, KeyError, TypeError):
        log.exception("Could not read or write a manual decision")
        raise HTTPException(500, "无法更新人工记录，请刷新报告后重试")


def prepare_download(output, ids):
    wanted = set(ids)
    reports = {r["id"]: (r, path) for r, path in read_reports() if r["id"] in wanted}
    if len(reports) != len(ids):
        raise HTTPException(404, "部分报告已不可用，请刷新列表后重新选择")
    write_archive(output, [reports[key] for key in ids], (WEB / "site.css").read_text(encoding="utf-8"))
    return output.tell()


async def download_reports(request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 128 * 1024:
            raise HTTPException(413, "所选报告过多，请分批下载")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
        if not isinstance(body, dict) or set(body) != {"ids"}:
            raise ValueError()
        ids = body["ids"]
        if (not isinstance(ids, list) or not ids
                or not all(isinstance(k, str) and re.fullmatch("[0-9a-f]{24}", k) for k in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError()
    except (ValueError, RecursionError):
        raise HTTPException(400, "请选择有效且不重复的报告")

    # Finish validation and packaging before sending any bytes to the browser.
    output = tempfile.TemporaryFile()
    try:
        async with export_slots:
            size = await run_in_threadpool(prepare_download, output, ids)
        output.seek(0)
    except BaseException:
        output.close()
        raise

    def chunks():
        with output:
            yield from iter(lambda: output.read(256 * 1024), b"")

    return StreamingResponse(chunks(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="harbor-reports-{len(ids)}.zip"',
        "Content-Length": str(size),
    })


def document(request):
    key = request.path_params["key"]
    row, path = find_report(key)
    folder = path.parent
    fmt = request.query_params.get("download")
    if fmt == "batch":
        file = folder.parent / "report.md"
        if file.is_file() and not file.is_symlink():
            return FileResponse(file, filename=f"report-{row['batch']}.md")
        raise HTTPException(404, "全库报告尚未生成")
    if fmt in ("json", "md"):
        file = path.with_suffix("." + fmt)
        if file.is_file() and not file.is_symlink():
            return FileResponse(file, filename=f"report-{row['batch']}-{key[:6]}.{fmt}")
        raise HTTPException(404, "报告文件缺失")

    links, pages = {}, [("完整报告", path)]
    pages.append(("全库任务概览", folder.parent / "overview.md"))
    structured = path.with_suffix(".json")
    report = {}
    if structured.is_file() and not structured.is_symlink():
        report = load(structured)
        for job in report.get("reviews", []):
            if not job.get("report"):
                continue
            file = (folder / job["report"]).resolve()
            if not file.is_relative_to(folder) or file.suffix != ".md" or not file.is_file():
                continue
            stage = job["stage"]
            name = f"{stage} · {TITLES[stage]}"
            links[job["report"]] = f"#report/{key}/{len(pages)}"
            pages.append((name, file))
    page = request.query_params.get("page", "0")
    if not re.fullmatch(r"[0-9]{1,6}", page) or int(page) >= len(pages):
        raise HTTPException(404, "未找到阶段报告")
    file = pages[int(page)][1]
    if not file.is_file():
        raise HTTPException(404, "报告尚未生成")
    source = file.read_text(encoding="utf-8")
    if int(page) == 1:
        links = {other["report"]: "#report/" + other["id"] for other, _ in read_reports()
                 if other["batch"] == row["batch"]}
    html = render_markdown(source, links)
    response = dict(row=row, pages=[name for name, _ in pages], html=html)
    if page == "0" and report.get("brief"):
        response["brief"] = report["brief"]
        response["executions"] = [
            {k: t[k] for k in ("id", "model_name", "trial", "steps", "score", "score_conflict", "warning")}
            for t in report["inventory"]]
    return JSONResponse(response)


def packages():
    for path in PACKAGES.glob("*/package.json"):
        yield load(path)


def dashboard(request):
    rows = sorted((row for row, _ in read_reports()), key=lambda row: row["created"], reverse=True)
    items = sorted(packages(), key=lambda p: p["created"], reverse=True)
    for item in items:
        plan = existing_plan(item)
        if not plan:
            continue
        item.update(resumable=True)
        if item["state"] != "running":
            item.update(stage=len(plan["config"]["stages"]))
        if item["state"] == "running":
            total = done = 0
            for group in plan["groups"]:
                path = RESULTS / item["batch"] / group["path"] / "state.json"
                states = load(path) if path.is_file() else {}
                total += len(group["jobs"])
                done += sum(states.get(j["path"]) in ("done", "unavailable", "skipped", "error", "incomplete") for j in group["jobs"])
            item.update(total=total, done=done)
    try:
        agent = agent_settings()
    except (OSError, ValueError, KeyError):
        agent = dict(model=None)
    return JSONResponse(dict(reports=rows, packages=items, **agent))


def agent_log(request):
    batch = request.path_params["batch"]
    if not re.fullmatch(r"[\w-][\w.-]*", batch):
        raise HTTPException(404, "未找到批次")
    root = RESULTS / batch
    path = root / "agent-live.log"
    if (root.is_symlink() or not (root / "plan.json").is_file() or
            load(root / "plan.json").get("version") != VERSION or path.is_symlink()):
        raise HTTPException(404, "未找到 Agent 日志")
    if not path.is_file():
        return JSONResponse(dict(text="尚无 Agent 运行记录"))
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 32768))
        return JSONResponse(dict(text=stream.read(32768).decode(errors="replace")))


async def validate(path):
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "web.validate", str(path),
                                                stdout=asyncio.subprocess.PIPE, cwd=PROJECT)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), 180)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise HTTPException(422, "校验超时，请拆分任务包")
    if proc.returncode:
        if output:
            raise HTTPException(422, json.loads(output)["error"])
        raise HTTPException(422, "无法读取任务包，请检查文件格式、大小或是否加密")
    return json.loads(output)


async def upload(request):
    name = request.query_params.get("name", "")
    if (not name.lower().endswith(ARCHIVES) or name.startswith(".") or re.search(r"[\\/\x00-\x1f]", name)
            or len(name.encode()) > 200):
        raise HTTPException(400, "请上传 ZIP 或 TAR 压缩包，并检查文件名和长度")
    size = request.headers.get("content-length", "")
    if not size.isdecimal() or not 0 < int(size) <= MAX_UPLOAD:
        raise HTTPException(413, "任务包大小须在 1 字节至 1 GiB 之间")
    if upload_lock.locked():
        raise HTTPException(409, "正在校验其他任务包，请稍后再试")
    async with upload_lock:
        if shutil.disk_usage(DATA).free < int(size) + 6 * 1024**3:
            raise HTTPException(507, "服务器存储空间不足")
        ident = secrets.token_hex(12)
        folder = PACKAGES / ident
        folder.mkdir(mode=0o700)
        try:
            path = folder / name
            received = 0
            with path.open("xb") as stream:
                async with asyncio.timeout(1800):
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > int(size):
                            raise HTTPException(413, "文件超过声明大小")
                        await run_in_threadpool(stream.write, chunk)
            if received != int(size):
                raise HTTPException(400, "文件上传不完整")
            tasks = await validate(path)
            info = dict(id=ident, name=name, size=received, created=now(), tasks=tasks, state="ready")
            write(folder / "package.json", info)
            return JSONResponse(info, status_code=201)
        except TimeoutError:
            raise HTTPException(408, "上传超过 30 分钟，请重试")
        finally:
            if not (folder / "package.json").exists():
                shutil.rmtree(folder, ignore_errors=True)


async def evaluate(folder, info, selected, resume):
    args = [sys.executable, "harbor_inspect.py"]
    if resume:
        args += ["resume", str(RESULTS / info["batch"]), "--through", str(info["stage"])]
    else:
        args += ["run", str(folder / info["name"]), "--harness", "codex", "--inspection-id", info["batch"],
                 "--stages", *map(str, range(1, info["stage"] + 1))]
    args += [f"--task={name}" for name in selected]
    state = "failed"
    try:
        with (folder / "evaluation.log").open("ab") as output:
            proc = await asyncio.create_subprocess_exec(*args, cwd=PROJECT, stdout=output, stderr=output)
            code = await proc.wait()
            state = "done" if code == 0 else "failed"
            if code in (0, 1) and (RESULTS / info["batch"] / "manifest.json").is_file():
                states = load(RESULTS / info["batch"] / "manifest.json")["states"]
                if states.get("error"):
                    state = "partial"
                elif states.get("incomplete"):
                    state = "incomplete"
            if not (RESULTS / info["batch"] / "summary.json").is_file():
                state = "failed"
    finally:
        write(folder / "package.json", info | dict(state=state, finished=now()))


async def preflight(request):
    ident = request.path_params["key"]
    resume = request.url.path.endswith("/resume")
    launching = resume or request.url.path.endswith("/start")
    stage = request.query_params.get("stage")
    if launching and stage not in ("1", "2", "3"):
        raise HTTPException(400, "请选择评测阶段")
    folder = PACKAGES / ident
    if not re.fullmatch("[a-f0-9]{24}", ident) or not (folder / "package.json").is_file():
        raise HTTPException(404, "未找到任务包")
    if scan_lock.locked():
        raise HTTPException(409, "正在预检任务包，请稍后重试")
    async with scan_lock:
        info = load(folder / "package.json")
        if info["state"] == "running" or (launching and workers):
            raise HTTPException(409, "已有评测运行中，请完成后再启动")
        # Read the archive again. Never trust the browser or a stale upload record.
        tasks = await validate(folder / info["name"])
        changed = info["tasks"] != tasks
        if changed:
            info["tasks"] = tasks
            write(folder / "package.json", info)
        if not launching:
            plan = existing_plan(info)
            if plan and info["state"] != "running":
                info.update(stage=len(plan["config"]["stages"]))
            return JSONResponse(info)
        # Keep every discovered task in the overview. Missing materials limit only that module.
        selected = [t["name"] for t in tasks]
        if changed:
            return JSONResponse({"error": "预检结果已更新，请核对本次评测范围后再次确认。",
                                 "package": info}, status_code=409)
        agent = dict(model=None, harness="codex", effort=None)
        if any(t["has_instruction"] for t in tasks):
            try:
                agent = agent_settings()
            except (ValueError, KeyError, OSError):
                raise HTTPException(409, "请检查 Codex CLI 及 CODEX 模型、网关和密钥配置")
        if resume:
            plan = existing_plan(info)
            if not plan or request.query_params.get("batch") != info["batch"]:
                raise HTTPException(409, "原批次不可继续，请刷新页面核对")
            if int(stage) < len(plan["config"]["stages"]):
                raise HTTPException(409, "不能缩减评测范围")
            names = {g["task"] for g in plan["groups"]}
            if set(selected) - names:
                raise HTTPException(409, "任务范围发生变化，请重新评测")
            if agent["model"] and any((g["model_id"] and g["model_id"] != agent["model"]) or g["reasoning_effort"] != agent["effort"]
                                    for g in plan["groups"]):
                raise HTTPException(409, "Agent 配置已变更，请重新评测")
            batch = info["batch"]
        else:
            batch = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S") + "-" + secrets.token_hex(3)
        info.pop("finished", None)
        info.update(batch=batch, state="running", stage=int(stage), selected=selected, **agent)
        write(folder / "package.json", info)
        job = asyncio.create_task(evaluate(folder, info, selected, resume))
        workers.add(job)
        job.add_done_callback(workers.discard)
        return JSONResponse(info, status_code=202)


@asynccontextmanager
async def lifespan(app):
    for item in packages():
        if item["state"] == "running":
            write(PACKAGES / item["id"] / "package.json", item | {"state": "interrupted"})
    yield


def problem(request, exc):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


app = Starlette(routes=[
    Route("/", lambda request: FileResponse(WEB / "index.html")),
    Mount("/static", StaticFiles(directory=WEB)),
    Route("/api/dashboard", dashboard),
    Route("/api/logs/{batch}", agent_log),
    Route("/api/packages/{key}/resume", preflight, methods=["POST"]),
    Route("/api/reports/download", download_reports, methods=["POST"]),
    Route("/api/reports/{key}", document),
    Route("/api/reports/{key}/decision", decision, methods=["GET", "POST"]),
    Route("/api/packages", upload, methods=["POST"]),
    Route("/api/packages/{key}/check", preflight, methods=["POST"]),
    Route("/api/packages/{key}/start", preflight, methods=["POST"]),
], lifespan=lifespan, exception_handlers={HTTPException: problem})


async def protect(request, call_next):
    if request.method == "POST" and request.headers.get("X-Harbor") != "1":
        return JSONResponse({"error": "请求来源无效"}, status_code=403)
    response = await call_next(request)
    response.headers.update({
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                   "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    })
    return response


app.add_middleware(BaseHTTPMiddleware, dispatch=protect)

if __name__ == "__main__":
    import uvicorn
    os.umask(0o077)
    uvicorn.run(app, host="0.0.0.0", port=8443, ssl_certfile=str(DATA / "server.crt"),
                ssl_keyfile=str(DATA / "server.key"), proxy_headers=False, access_log=False)
