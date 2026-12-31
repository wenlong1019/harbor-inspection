"""Deterministic, offline tests. All calls use invented tasks and a loopback gateway."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from harbor_inspect import create_run_dir, main
from inspection_config import PROJECT, load
from inspection_coverage import CONSIDER, coverage_review, coverage_stats
from inspection_packages import discover
from inspection_reader import read
from inspection_normalize import CitationErrors
from inspection_review import citation_feedback, process
from inspection_validator import schema, validate
from inspection_reporting import aggregate
from inspection_workspace import Workspace


def ref(name="instruction.md", quote="Produce total", line=1):
    return dict(source=name, quote=quote, start=line, end=line)


def reply(stage):
    r = dict(summary=f"reviewed stage {stage}", verdict="PASS", limitations=[], findings=[])
    judge = ref("tests/judge.py", "CHECK_TOTAL")
    env = ref("environment/Dockerfile", "FROM base")
    def checks(key, status, source):
        return [dict(category=c, status=status, reason="checked", evidence=[dict(source)] if source else [])
                for c in schema("task" if stage == 1 else "judgement")["properties"][key]["items"]["properties"]["category"]["enum"]]
    if stage == 1:
        req = checks("requirements", "COMPLETE", ref())
        for row in req:
            row["description"] = row.pop("reason")
        matrix = checks("environment", "SUPPORTED", env)
        for row in matrix:
            row.update(capability="runtime", configuration=row.pop("reason"))
        r.update(instruction_quality="PASS", environment_quality="PASS", requirements=req,
                 reasonableness=checks("reasonableness", "OK", ref()), environment=matrix)
    if stage == "design":
        return dict(summary="blind design", inputs="file", flow=["read", "compare"],
                    rules=[dict(id="J1", description="compare", calculation="equality", threshold="exact",
                                weight="100%", evidence=[judge])],
                    aggregation="sum", pass_condition="100", full_condition="100",
                    scale=dict(full_test="EQ", full_value="100", failure_value="0"),
                    exceptions="zero", outputs="reward", evidence=[judge], limitations=[])
    if stage == 2:
        r["requirements"] = [dict(id="R1", description="total", evidence=[ref()],
                                  rule_ids=["J1"], coverage="FULL", reason="direct")]
        r["rules"] = [dict(id="J1", basis="EXPLICIT", reason="direct", evidence=[judge])]
        r["mechanism"] = checks("mechanism", "OK", judge)
        r["design"] = reply("design")
    return r


def issue(source, kind):
    return dict(type=kind, description="example", evidence=[source], severity="Critical", confirmed=True,
                impact="impact", recommendation="recommendation")


def alignment(covered, total=5):
    r = reply(2)
    template = r["requirements"][0]
    r["requirements"] = [
        dict(template, id=f"R{i}", description=f"requirement {i}", rule_ids=["J1"],
             coverage="PARTIAL" if i <= covered else "MISSING",
             evidence=[ref(), ref("tests/judge.py", "CHECK_TOTAL")])
        for i in range(1, total + 1)]
    if covered < total:
        r["findings"] = [dict(issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT"), severity="Major")]
    return r


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))
        text = json.dumps(data, ensure_ascii=False)
        stage = 3 if "resolutions" in text else 2 if "instruction_quality" in text else 1
        self.server.logs.append((stage, text, self.path))
        self.send_response(200)
        output = json.dumps(self.server.respond(stage, text))
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        item = dict(id="msg_123", type="message", role="assistant", status="completed",
                    content=[dict(type="output_text", text=output, annotations=[])])
        if self.path.endswith("/responses"):
            if stage == 2 and not getattr(self.server, "asked_reader", False):
                self.server.asked_reader = True
                item = dict(id="fc_123", type="function_call", call_id="call_read",
                            name="read_material", namespace="mcp__inspection",
                            arguments=json.dumps({"source": "tests/other.py", "start": 2}))
                if getattr(self.server, "code_mode", False):
                    item = dict(id="ctc_123", type="custom_tool_call", call_id="call_read",
                                name="exec", namespace="functions",
                                input="text(await tools.mcp__inspection__read_material("
                                      "{source:'tests/other.py',start:2}))")
            response = dict(id="resp_123", model="gpt-test", created_at=1000000000, status="completed", output=[item])
            events = [dict(type="response.created", response=dict(response, output=[], status="in_progress"))]
            if item["type"] == "message":
                events.extend([
                    dict(type="response.output_item.added", output_index=0, item=dict(item, content=[])),
                    dict(type="response.output_text.delta", output_index=0, delta=output, content_index=0, item_id=item["id"])])
            else:
                events.append(dict(type="response.output_item.added", output_index=0, item=item))
            events.extend([dict(type="response.output_item.done", output_index=0, item=item),
                           dict(type="response.completed", response=response)])
        else:
            events = [
                dict(type="message_start", message=dict(item, content=[], model="claude-test",
                                                        usage=dict(input_tokens=10, output_tokens=0))),
                dict(type="content_block_start", index=0, content_block=dict(type="text", text="")),
                dict(type="content_block_delta", index=0, delta=dict(type="text_delta", text=output)),
                dict(type="content_block_stop", index=0),
                dict(type="message_delta", delta=dict(stop_reason="end_turn", stop_sequence=None),
                     usage=dict(output_tokens=1)), dict(type="message_stop")]
        for event in events:
            self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())


class Cases(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.pkg = self.base / "sample"
        self.task = self.pkg / "task"
        put(self.task / "task.toml", 'schema_version="1.4"')
        put(self.task / "instruction.md", "Produce total")
        put(self.task / "environment/Dockerfile", "FROM base")
        put(self.task / "tests/judge.py", "CHECK_TOTAL")
        put(self.task / "solution/key", "SOLUTION_SECRET")
        put(self.task / "tests/reference_data/key", "REFERENCE_SECRET")
        self.add_trial("alpha")
        self.add_trial("beta")
        self.result = self.base / "runs/demo"

    def add_trial(self, name):
        trial = self.pkg / "traj" / name / "001/execution-0001/h"
        put(trial / "trajectory.json", json.dumps({"steps": [dict(step_id=1, action=name + "_record")]}))
        put(trial / "agent/trajectory-compact.json", "{}")
        put(trial / "verifier/reward.json", '{"reward":0}')
        put(trial / "artifacts/output.txt", "missing data")

    def ws(self, stage):
        task, = discover([self.pkg], self.stack).values()
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        part = "task" if stage == 1 else "judgement"
        return Workspace(root, task.materials(), task, 2, output_type=part)

    def serve(self):
        from test_workflow import answer
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.logs, server.respond = [], answer
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.stack.callback(server.server_close)
        self.stack.callback(server.shutdown)
        self.url = "http://127.0.0.1:" + str(server.server_port)
        self.env = self.base / ".env"
        put(self.env, "".join(f"{k}={self.url}\n{v}=mock-SENSITIVE-key\n" for k, v in (
            ("CODEX_API_BASE_URL", "CODEX_API_KEY"),
            ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"))))
        return server

    def run_cli(self, *extra, harness="codex"):
        with redirect_stdout(io.StringIO()):
            return main(["run", str(self.pkg), "--model", "fake-id", "--harness", harness,
                         "--env-file", str(self.env), "--output", str(self.result.parent),
                         "--inspection-id", self.result.name, *extra])

    def test_static_runtime_settings(self):
        lines = ['schema_version = "1.4"', 'artifacts = ["result.dwg"]', ""]
        for section in ("agent", "environment", "verifier", "verifier.environment"):
            lines.extend([f"[{section}]", 'network_mode = "no-network"', "cpus = 4"])
        put(self.task / "task.toml", "\n".join(lines + [
            'secret = "hidden"', 'docker_image = "https://user:pass@host"',
            '[metadata]', 'network_mode = "hidden"']))
        ws = self.ws(2)
        data = (ws.root / ws.catalog["task.toml"]["file"]).read_text()
        self.assertEqual(data.splitlines()[:len(lines)], lines)
        self.assertNotIn("hidden", data)
        self.assertNotIn("user:pass", data)
        item = ref("task.toml", lines[1], 2)
        raw = dict(task=reply(1), judgement=reply(2))
        for part in raw.values():
            part["requirements"][0]["evidence"].append(item)
        process(raw, "static", ws=ws)
        raw["judgement"]["design"]["evidence"] = [item]
        with self.assertRaisesRegex(ValueError, "缺少对应来源 judgement"):
            process(raw, "static", ws=ws)

    def test_static_distinguishes_bad_references(self):
        ws = self.ws(1)
        ws.catalog["binary"] = dict(role="environment", unavailable="二进制")
        raw = dict(task=reply(1), judgement=reply(2))
        raw["task"]["requirements"][0]["evidence"].extend([
            ref("tests/judge.py", "CHECK_TOTAL"), ref("missing"), ref("binary"),
            ref() | dict(start=2, end=1), ref(line=0)])
        raw["judgement"]["requirements"][0]["evidence"].append(ref("environment/Dockerfile", "FROM base"))
        with self.assertRaises(CitationErrors) as caught:
            process(raw, "static", ws=ws)
        for reason in ("task 分区不允许", "不存在", "不可读", "行号倒置", "行号越界", "judgement 分区不允许"):
            self.assertIn(reason, str(caught.exception))
        self.assertEqual(len(caught.exception.errors), 6)

    def test_static_quote_integrity(self):
        put(self.task / "instruction.md", "Produce total\n\nKeep 123.45!")
        ws = self.ws(1)
        raw = dict(task=reply(1))
        item = ref(quote="Produce total\n\nKeep 123.45!") | dict(end=3)
        raw["task"]["requirements"][0]["evidence"].append(item)
        process(raw, "task_only", ws=ws)
        for quote in ("Produce total\nKeep 123.45!", "Keep 123.46!", "Keep 123.45?"):
            item["quote"] = quote
            with self.assertRaisesRegex(CitationErrors, "质检模型引文与所引材料不一致") as caught:
                process(raw, "task_only", ws=ws)
            feedback = citation_feedback(ws, caught.exception.errors)[0]
            self.assertIn("2|\n3|Keep 123.45!", feedback["original"])
            self.assertIn("空行" if "\n" in quote else "标点", feedback["hint"])

    def test_long_reader_is_confined_to_catalog(self):
        put(self.task / "tests/judge.py", "CHECK_TOTAL\n" + "x" * 90000)
        ws = self.ws(2)
        self.assertIn("offset=12", read(ws.root, ws.catalog, "tests/judge.py", start=2, limit=12))
        with self.assertRaises(ValueError):
            read(ws.root, ws.catalog, "../task/solution/key")

    def test_multiple_executions_and_unreadable_trace(self):
        source = self.pkg / "traj/alpha/001"
        put(source / "sample-result.json", '{"reward": 1}')
        put(source / "execution-0002/h/agent/trajectory.json", '{"steps": []}')
        put(self.pkg / "judgement.md", "rubric")
        task = next(iter(discover([self.pkg], self.stack).values()))
        self.assertEqual(len(task.trials), 3)
        self.assertIn("package/judgement.md", task.judgement)
        for t in task.trials[:2]:
            self.assertNotIn("trial/sample-result.json", t.files)

    def test_steps_isolate_instructions_from_tests(self):
        (self.task / "instruction.md").unlink()
        for step in ("2", "10"):
            root = self.task / "steps" / step
            put(root / "instruction.md", "step " + step)
            put(root / "tests/instruction.md", "JUDGE_ONLY")
            put(root / "tests/test.sh", "SCORE_CODE")
        ws = self.ws(1)
        self.assertEqual([n for n in ws.catalog if n.endswith("instruction.md")], ["steps/2/instruction.md", "steps/10/instruction.md"])
        self.assertNotIn("steps/2/tests/instruction.md", ws.catalog)
        self.assertIn("steps/2/tests/test.sh", self.ws(2).catalog)

    def test_execution_and_sample_scores_are_scoped(self):
        sample = self.pkg / "traj/alpha/001"
        put(sample / "sample-result.json", "aggregate")
        for i in (1, 2):
            execution = sample / f"execution-{i:04}"
            put(execution / "execution-result.json", str(i))
            put(execution / "h/artifacts/config.json", "deliverable")
        put(sample / "execution-0002/h/native-session.jsonl", "native")
        task = next(iter(discover([self.pkg], self.stack).values()))
        self.assertEqual(len(task.trials), 3)
        for i, t in enumerate(task.trials[:2], 1):
            self.assertEqual(t.files["trial/execution-result.json"].read_text(), str(i))
            self.assertNotIn("trial/sample-result.json", t.files)
            self.assertIn("trial/h/artifacts/config.json", t.files)
        self.assertEqual(task.trials[1].trace, "trial/h/native-session.jsonl")

    def test_nested_trials_do_not_share_evidence(self):
        execution = self.pkg / "traj/alpha/001/execution-0001"
        put(execution / "trajectory.json", "ROOT")
        put(execution / "other/trajectory.json", "OTHER")
        put(execution / "other/verifier/reward.json", "OTHER_SCORE")
        put(execution / "execution-result.json", "aggregate")
        task = next(iter(discover([self.pkg], self.stack).values()))
        alpha = [t for t in task.trials if t.model == "alpha"]
        self.assertEqual(len(alpha), 3)
        for t in alpha:
            self.assertNotIn("trial/execution-result.json", t.files)
            self.assertEqual("trial/other/verifier/reward.json" in t.files, t.trace == "trial/other/trajectory.json")
            self.assertEqual("trial/h/verifier/reward.json" in t.files, t.trace == "trial/h/trajectory.json")

    def test_incomplete_evidence_and_severity(self):
        self.assertEqual(aggregate(["UNCERTAIN", "FAIL"]), "FAIL")
        self.assertEqual(aggregate(["UNCERTAIN", "PASS"]), "UNCERTAIN")
        ws = self.ws(1)
        r = reply(1)
        r.update(findings=[issue(ref(), "INSTRUCTION_DEFECT")])
        with self.assertRaisesRegex(ValueError, "FAIL"):
            validate(r, ws)
        r["verdict"] = r["instruction_quality"] = "FAIL"
        validate(r, ws)
        r["findings"][0]["severity"] = "Minor"
        r["verdict"] = r["instruction_quality"] = "PASS"
        validate(r, ws)

    def test_default_task_root(self):
        with patch("harbor_inspect.discover", return_value={}) as discover_tasks:
            self.assertEqual(main(["list"]), 0)
        self.assertEqual(discover_tasks.call_args.args[0], [PROJECT / "tasks"])

    def test_readable_run_names_and_collisions(self):
        output = self.base / "runs"
        with patch("harbor_inspect.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 15, 4, 39, 0, 390686, tzinfo=timezone.utc)
            for suffix in ("", "-001", "-002"):
                path = create_run_dir(output, None)
                self.assertEqual(path.name, "2026-12-15_04-39-00" + suffix)
                self.assertTrue(path.is_dir())
            clock.now.assert_called_with(timezone.utc)
        self.assertEqual(create_run_dir(output, "custom-test").name, "custom-test")
        with self.assertRaises(FileExistsError):
            create_run_dir(output, "custom-test")

    def test_only_single_agent_allowed(self):
        with self.assertRaises(ValueError):
            main(["run", str(self.pkg), "--models", "api", "--dry-run"])
        with self.assertRaisesRegex(ValueError, "一个"):
            main(["run", str(self.pkg), "--models", "codex", "claude-code", "--dry-run"])
        with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
            main(["run", str(self.pkg), "--harness", "api"])

    def test_dry_run_does_not_call_or_create(self):
        capture = io.StringIO()
        with redirect_stdout(capture):
            code = main(["run", str(self.pkg), "--dry-run", "--output", str(self.result),
                         "--models", "codex", "--trajectory-models", "alpha"])
        self.assertEqual(code, 0)
        self.assertIn("计划审核 3 次", capture.getvalue())
        self.assertFalse(self.result.exists())

    def test_mapping_and_quote_checks(self):
        ws = self.ws(2)
        r = reply(2)
        validate(r, ws)
        r["requirements"][0]["rule_ids"] = ["phantom"]
        with self.assertRaisesRegex(ValueError, "不存在"):
            validate(r, ws)
        r = reply(2)
        r["requirements"][0]["evidence"][0]["quote"] = "not present"
        with self.assertRaisesRegex(ValueError, "质检模型引文与所引材料不一致"):
            validate(r, ws)

    def test_unsupported_rule_reported_separately_from_coverage(self):
        r = reply(2)
        r["rules"][0]["basis"] = "UNSUPPORTED"
        r["verdict"] = "FAIL"
        verified = validate(r, self.ws(2))
        self.assertEqual((verified["verdict"], verified["findings"]), ("PASS", []))
        self.assertEqual(coverage_review(verified)["manual_rule_ids"], ["J1"])
        r["findings"].append(dict(issue(ref(), "JUDGEMENT_DEFECT"), severity="Major"))
        with self.assertRaisesRegex(ValueError, "单列"):
            validate(r, self.ws(2))
        r["mechanism"][0]["status"] = "DEFECT"
        self.assertEqual(validate(r, self.ws(2))["findings"], r["findings"])

    def test_excluded_rows_and_extra_rules_do_not_move_the_boundary(self):
        r = alignment(3, 4)
        r["requirements"].append(dict(r["requirements"][0], id="R5", rule_ids=[], coverage="NOT_ASSESSED"))
        r["rules"][0]["basis"] = "UNSUPPORTED"
        review = coverage_review(validate(r, self.ws(2)))
        self.assertEqual(review["final"]["percent"], 75)
        self.assertEqual(review["final"]["verdict"], CONSIDER)
        self.assertEqual(review["final"]["missing"], 1)
        self.assertEqual(review["manual_rule_ids"], ["J1"])
        r["requirements"][3]["evidence"] = [ref()]
        with self.assertRaisesRegex(ValueError, "judgement"):
            validate(r, self.ws(2))

    def test_coverage_boundaries_and_aggregate(self):
        ws = self.ws(2)
        for covered, total, result in [(0,5,"FAIL"), (14,20,"FAIL"), (15,20,CONSIDER), (4,5,CONSIDER), (19,20,CONSIDER), (5,5,"PASS")]:
            with self.subTest(covered=covered, total=total):
                r = alignment(covered, total)
                self.assertEqual(validate(r, ws)["verdict"], result)
                if covered:
                    r["requirements"][0]["coverage"] = "FULL"
                    self.assertEqual(validate(r, ws)["verdict"], result)
        self.assertEqual(coverage_stats([{"coverage":"FULL"}] * 7499 + [{"coverage":"MISSING"}] * 2501)["verdict"], "FAIL")
        with self.assertRaises(ValueError):
            coverage_stats([])
        self.assertEqual(aggregate(["PASS",CONSIDER]), CONSIDER)
        self.assertEqual(aggregate([CONSIDER,"FAIL"]), "FAIL")
        self.assertEqual(aggregate([CONSIDER,"UNCERTAIN"]), "UNCERTAIN")

    def test_bounded_environment_materials(self):
        put(self.task / "task.toml", '[agent]\ntimeout_sec = 12\n[agent.env]\nTOKEN="NO_SHARE"')
        env = self.task / "environment"
        put(env / "Dockerfile", "FROM base\nCOPY init.sh /init.sh\nCOPY input.txt /task\nENV API_KEY=NO_SHARE")
        put(env / "init.sh", "pip install -r requirements.txt")
        put(env / "requirements.txt", "testpackage==2")
        for f in ("secrets/token", "unused.sh", "input.txt", "solution/key", "tests/judge", ".env"):
            put(env / f, "NO_SHARE")
        put(self.task / "tests/instruction.md", "NO_SHARE")
        ws = self.ws(2)
        ws.output_type = "static"
        text = ws.prompt(65000, schema("static"))
        self.assertNotIn("NO_SHARE", text)
        self.assertIn("testpackage==2", text)
        self.assertIn("timeout_sec = 12", text)
        self.assertIn("Produce total", text)
        self.assertNotIn("file", ws.catalog["environment/input.txt"])
        self.assertNotIn("environment/tests/judge", ws.catalog)

    def test_complete_categories_and_environment_proof(self):
        for stage, group in [(1, "requirements"), (1, "reasonableness"), (1, "environment"),
                             (2, "mechanism")]:
            r = reply(stage)
            r[group].pop()
            with self.assertRaisesRegex(ValueError, group):
                validate(r, self.ws(stage))
        (self.task / "environment/Dockerfile").unlink()
        r = reply(1)
        for row in r["environment"]:
            row.update(status="UNVERIFIED", evidence=[])
        with self.assertRaisesRegex(ValueError, "Dockerfile"):
            validate(r, self.ws(1))
        r.update(environment_quality="UNCERTAIN", verdict="UNCERTAIN", limitations=["no definition"])
        validate(r, self.ws(1))

    def test_judgement_validates_scale_and_rule_ids(self):
        r = reply(2)
        r["design"]["scale"]["full_value"] = "UNKNOWN"
        with self.assertRaisesRegex(ValueError, "full_value"):
            validate(r, self.ws(2))
        r = reply(2)
        r["rules"].append(dict(r["rules"][0], id="J2"))
        with self.assertRaisesRegex(ValueError, "评分设计"):
            validate(r, self.ws(2))

    def test_rejects_noncurrent_batch(self):
        put(self.result / "plan.json", '{"version":5}')
        for cmd in ("resume", "report"):
            with self.assertRaisesRegex(ValueError, "V7"):
                main([cmd, str(self.result)])
        self.assertFalse((self.result / "summary.json").exists())

    def test_archives_and_symlinks(self):
        (self.task / "tests/link").symlink_to(self.task / "solution/key")
        for ext in ["zip", "gztar"]:
            if ext == "zip":
                source = self.base / "demo.zip"
                with zipfile.ZipFile(source, "w") as z:
                    for p in self.pkg.rglob("*"):
                        if p.is_file() and not p.is_symlink():
                            z.write(p, p.relative_to(self.pkg))
            else:
                source = self.base / "demo.tar.gz"
                with tarfile.open(source, "w:gz") as t:
                    for p in self.pkg.rglob("*"):
                        if p.is_file() and not p.is_symlink():
                            t.add(p, p.relative_to(self.pkg))
            task = next(iter(discover([source], self.stack).values()))
            self.assertEqual(len(task.trials), 2)
            self.assertEqual(list(task.judgement), ["tests/judge.py"])
        self.assertNotIn("tests/link", self.ws(2).catalog)
        bad = self.base / "bad.zip"
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("../escape", "x")
        with self.assertRaises(ValueError):
            discover([bad], self.stack)

    @unittest.skipUnless(sys.platform == "linux", "Linux only")
    def test_cli_cannot_read_sibling(self):
        private = self.base / "private"
        put(private, "marker")
        p = subprocess.run([sys.executable, "-I", str(PROJECT / "inspection_sandbox.py"),
                            str(Path(sys.executable).resolve()), "-I", "-c", f"open({str(private)!r})"],
                           cwd=self.task, capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b"PermissionError", p.stderr)

    @unittest.skipUnless(os.getenv("TEST_CLI") == "1", "optional CLI loopback smoke test")
    def test_cli_loopback(self):
        server = self.serve()
        put(self.task / "tests/other.py", "abc" * 30000 + "\nREADER_MARKER")
        for harness in ("codex", "claude-code"):
            self.result = self.result.with_name(harness)
            self.assertEqual(self.run_cli("--trajectory-models", "alpha", harness=harness), 0)
            row = load(self.result / "summary.json")[0]
            self.assertEqual((row["task_quality"], row["stage3"]), ("PASS", "done"))
        self.assertEqual([s for s, _, _ in server.logs], [1, 2, 2, 3, 1, 2, 3])
        self.assertNotIn("READER_MARKER", server.logs[1][1])
        self.assertIn("2|READER_MARKER", server.logs[2][1])
        for s, text, _ in server.logs:
            self.assertIn("read_material", text)
            self.assertEqual(s == 3, "alpha_record" in text)
            self.assertNotIn("beta_record", text)


if __name__ == "__main__":
    unittest.main()
