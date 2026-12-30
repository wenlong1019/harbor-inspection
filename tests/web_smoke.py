"""Run only in a disposable web image, with no real data, credentials or network."""
import http.client
from contextlib import ExitStack
import csv
import io
import json
from pathlib import Path
import sys
import threading
import time
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import uvicorn
from test_inspection import Cases
import inspection_web as web


def smoke():
    if web.DATA.exists() or web.RESULTS.exists() or (web.PROJECT / ".env").exists():
        raise RuntimeError("Run in an empty disposable container")
    fixture = Cases()
    fixture.setUp()
    (fixture.task / "task.toml").write_text('schema_version = "1.4"')
    gateway = fixture.serve()
    (fixture.task / "tests/other.py").write_text("abc\nREADER_MARKER")
    web.PACKAGES.mkdir(parents=True)
    (web.PROJECT / ".env").write_text(f"CODEX_MODEL=test\nCODEX_API_BASE_URL={fixture.url}\nCODEX_API_KEY=mock\n")
    server = uvicorn.Server(uvicorn.Config(web.app, host="127.0.0.1", port=8443, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(.05)

    def request(path, status=200, body=None, *, with_header=True):
        headers = {"X-Harbor": "1"} if body is not None and with_header else {}
        client = http.client.HTTPConnection("127.0.0.1", 8443, timeout=10)
        client.request("GET" if body is None else "POST", "/api/" + path, body, headers)
        response = client.getresponse()
        raw = response.read()
        if path == "reports/download" and status == 200:
            assert response.getheader("Content-Type") == "application/zip"
            assert response.getheader("Content-Disposition").startswith("attachment;")
            assert int(response.getheader("Content-Length")) == len(raw)
        client.close()
        assert response.status == status, (response.status, raw[:300])
        assert response.getheader("set-cookie") is None
        return raw if "download" in path else json.loads(raw)

    request("login", 404, b"")
    request("logout", 404, b"")
    request("packages?name=bad.zip", 403, b"bad", with_header=False)
    assert request("dashboard")["reports"] == []
    buf = io.BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("../bad", "x")
    request("packages?name=bad.zip", 422, buf.getvalue())
    request("packages?name=../bad.zip", 400, b"bad")
    assert not list(web.PACKAGES.iterdir())
    buf = io.BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("incomplete/task/instruction.md", "")
    incomplete = request("packages?name=incomplete.zip", 201, buf.getvalue())
    issues = incomplete["tasks"][0]["issues"]
    assert {i["stage"] for i in issues} == {1, 2}
    assert all(i["fix"] and i["path"] and i["reason"] for i in issues)
    endpoint = f"packages/{incomplete['id']}"
    assert request(endpoint+"/check", 200, b"")["tasks"] == incomplete["tasks"]
    request(endpoint+"/start?stage=4", 400, b"")
    assert not gateway.logs and not web.RESULTS.exists()
    buf = io.BytesIO()
    with ZipFile(buf, "w") as archive:
        for task in ("task-1", "task-2", "task-3"):
            for file in fixture.pkg.rglob("*"):
                if file.is_file() and not (task == "task-3" and "traj" in file.parts):
                    archive.write(file, Path(task) / file.relative_to(fixture.pkg))
        archive.writestr("missing-judge/task/task.toml", 'schema_version = "1.4"')
        archive.writestr("missing-judge/task/instruction.md", "Produce total")
        archive.writestr("missing-judge/task/environment/Dockerfile", "FROM base")
    item = request("packages?name=tasks.zip", 201, buf.getvalue())
    assert len(item["tasks"]) == 4 and not gateway.logs
    assert [i["stage"] for i in item["tasks"][0]["issues"]] == [2]
    start = f"packages/{item['id']}/start?stage=3"
    # A stale or forged manifest cannot enable a task with missing materials.
    meta = web.PACKAGES / item["id"] / "package.json"
    item["tasks"][0]["issues"] = []
    meta.write_text(json.dumps(item))
    assert request(start, 409, b"")["package"]["tasks"][0]["issues"]
    assert not gateway.logs and not web.RESULTS.exists()
    local = request(start.replace("stage=3", "stage=1"), 202, b"")
    def wait():
        for _ in range(1200):
            data = request("dashboard")
            job = next(p for p in data["packages"] if p["id"] == item["id"])
            if job["state"] != "running":
                return job, data
            time.sleep(.1)
        raise TimeoutError("Web test timed out")
    job, data = wait()
    assert job["state"] == "done" and len(gateway.logs) == 4 and len(data["reports"]) == 4, (web.PACKAGES/item["id"]/"evaluation.log").read_text()
    assert data["effort"] == "xhigh" and data["concurrency"] == 2
    root = web.RESULTS / local["batch"]
    previous = {f:f.stat().st_mtime_ns for f in root.glob("*/stage1.json")}
    assert len(previous) == 4
    resume = f"packages/{item['id']}/resume?stage=3&batch={local['batch']}"
    request(resume+"x", 409, b"")
    started = request(resume, 202, b"")
    assert started["batch"] == local["batch"]
    assert len(started["selected"]) == 4 and "missing-judge" in str(started["selected"])
    request(start, 409, b"")
    current, result = wait()
    assert current["state"] == "done", (web.PACKAGES/item['id']/'evaluation.log').read_text()
    assert len(result["reports"]) == 4 and len(gateway.logs) == 11, len(gateway.logs)
    assert all(path.endswith("/responses") and json.loads(msg)["reasoning"]["effort"]=="xhigh"
               for _,msg,path in gateway.logs)
    assert len([d for d in root.rglob("*") if d.is_dir()]) == 4
    assert all(f.stat().st_mtime_ns==t for f,t in previous.items())
    assert len(list(web.RESULTS.iterdir())) == 1
    assert "read_material" in request("logs/"+local["batch"])["text"]
    request(resume, 202, b"")
    current, result = wait()
    assert current["state"] == "done" and len(gateway.logs) == 11
    for row in result["reports"]:
        if "missing-judge" in row["task"]:
            assert row["task_quality"] == "UNCERTAIN" and row["task_design_quality"] == "PASS"
            continue
        assert row["harness"] == "codex"
        assert row["task_quality"] == "PASS"
        if "task-3" in row["task"]:
            assert row["trace_count"] == 0 and row["stage3"] == "skipped"
        else:
            assert row["trace_count"] == 2 and row["stage3"] == "done"
        path = "reports/" + row["id"]
        report = request(path)
        assert len(report["pages"]) == 5 and "<table>" in report["html"]
        assert row["display_name"] in {"task-1", "task-2", "task-3"}
        assert report["brief"]["name"] == row["display_name"]
        assert report["brief"]["findings"] == []
        assert report["brief"]["verdict"].startswith("任务通过质检")
        assert len(report["executions"]) == row["executions"]
        for i in range(1, 5):
            assert "<h1>" in request(f"{path}?page={i}")["html"]
        assert "#report/" in request(path+"?page=1")["html"]
        assert request(path+"?download=batch").decode().startswith("# 全库任务质检报告")
        assert json.loads(request(path + "?download=json"))["task"] == row["task"]
        assert "任务质检报告" in request(path + "?download=md").decode()
    row = next(r for r in result["reports"] if "missing-judge" in r["task"])
    path = "reports/" + row["id"]
    decision = path + "/decision"
    before = json.loads(request(path + "?download=json"))
    state = request(decision)
    assert state["history"] == [] and state["automatic_quality"] == "UNCERTAIN"
    note = "人工核对通过 <b>保留原记录</b>"
    def edit(verdict, reason=""):
        return json.dumps(dict(version=state["decision_version"], verdict=verdict, reason=reason)).encode()
    mark = edit("PASS", note)
    request("reports/not-found/decision", 404)
    request(decision, 403, mark, with_header=False)
    request(decision, 400, edit("INVALID"))
    request(decision, 400, edit("PASS", "长"*501))
    request(decision, 413, b"x"*8193)
    with ExitStack() as stack:
        web.lock_run(stack, root)
        request(decision, 409, mark)
    assert request(decision, body=mark)["manual_verdict"] == "PASS"
    request(decision, 409, mark)
    state = request(decision)
    assert state["task_quality"] == "PASS" and state["manual_reason"] == note
    assert request(decision, body=edit("PASS", note))["decision_version"] == state["decision_version"]
    assert len(request(decision)["history"]) == 1
    for other, original in zip(request("dashboard")["reports"], result["reports"], strict=True):
        if original == row:
            assert other["task_quality"] == "PASS" and other["automatic_quality"] == "UNCERTAIN"
        else:
            assert other == original
    export = json.loads(request(path + "?download=json"))
    assert export["manual_history"] == state["history"]
    bulk = "reports/download"
    first = row["id"]
    another = next(r for r in result["reports"] if "task-2" in r["task"])
    selected = json.dumps({"ids": [first, another["id"]]}).encode()
    request(bulk, 403, selected, with_header=False)
    for value in (None, [], ["../plan.json"], [first, first], [{}], [first, 1]):
        request(bulk, 400, json.dumps({"ids":value}).encode())
    request(bulk, 400, b"not json")
    request(bulk, 413, b"x" * (128*1024+1))
    request(bulk, 404, json.dumps({"ids":[first, "0"*24]}).encode())
    with ZipFile(io.BytesIO(request(bulk, body=selected))) as archive:
        assert archive.testzip() is None
        assert len(archive.namelist()) == 13
        index = archive.read("index.html").decode()
        assert "task-1" not in index and "task-3" not in index and "人工 · 通过" in index
        for number, item_row in enumerate((row, another), 1):
            prefix = f"{number:03d}-{Path(item_row['report']).parent.name}/"
            assert prefix+"report.html" in index
            html = archive.read(prefix+"report.html").decode()
            assert 'href="stage2.md"' in html and "<script" not in html
            assert "<b>保留原记录</b>" not in html
            for name in ("report.md", "report.json", "stage1.md", "stage2.md", "stage3.md"):
                assert archive.read(prefix+name) == (root/item_row["report"]).with_name(name).read_bytes()
    stage = (root/another["report"]).with_name("stage2.md")
    saved = stage.with_suffix(".saved")
    stage.rename(saved)
    try:
        request(bulk, 404, selected)
        stage.symlink_to(root/"plan.json")
        request(bulk, 404, selected)
    finally:
        saved.replace(stage)
    assert all(export[k] == before[k] for k in ("reviews", "issues", "judgement_quality", "inventory"))
    assert "人工结论为通过" in request(path)["brief"]["verdict"]
    assert "人工通过" in request(path+"?download=batch").decode()
    assert "&lt;b&gt;" in request(path+"?download=md").decode()
    with (root / "summary.csv").open(encoding="utf-8-sig") as f:
        assert next(r for r in csv.DictReader(f) if r["task"] == row["task"])["manual_reason"] == note
    assert request(decision, body=edit("AUTO"))["task_quality"] == "UNCERTAIN"
    assert request(path)["row"]["manual_verdict"] is None
    assert [h["verdict"] for h in request(decision)["history"]] == ["PASS", "AUTO"]
    assert "人工说明" not in request(path+"?download=md").decode() and len(gateway.logs) == 11
    first_only = request(endpoint+"/start?stage=1", 202, b"")
    for _ in range(100):
        result = request("dashboard")
        current = next(p for p in result["packages"] if p["id"] == incomplete["id"])
        if current["state"] != "running":
            break
        time.sleep(.1)
    assert current["state"] == "done" and len(gateway.logs) == 11
    row = next(r for r in result["reports"] if r["batch"] == first_only["batch"])
    assert row["task_quality"] == "SKIPPED" and row["stage1"] == "unavailable"
    assert request("reports/" + row["id"])["pages"] == ["完整报告", "全库任务概览", "1 · 任务概览"]
    with ZipFile(io.BytesIO(request(bulk, body=json.dumps({"ids": [row["id"], first]}).encode()))) as archive:
        assert len(archive.namelist()) == 11
        assert sum(name.endswith("/stage2.md") for name in archive.namelist()) == 1
    assert not (web.DATA / "password").exists()
    server.should_exit = True
    thread.join(timeout=5)
    # This CLI model routes the reader through the bundled code-mode host.
    # The loopback gateway must receive a result outside the initial inline material.
    (fixture.task / "tests/other.py").write_text("abc" * 30000 + "\nREADER_MARKER")
    gateway.asked_reader = False
    gateway.code_mode = True
    gateway.logs.clear()
    assert fixture.run_cli("--model", "gpt-6.2-sol", "--stages", "1", "2") == 0
    assert len(gateway.logs) == 3
    assert "READER_MARKER" not in gateway.logs[1][1]
    assert "2|READER_MARKER" in gateway.logs[2][1]
    fixture.doCleanups()
    print("Web smoke test passed")


if __name__ == "__main__":
    smoke()
