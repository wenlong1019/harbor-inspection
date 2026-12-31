"""V7 end-to-end exercises with deterministic answers, no external gateway."""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from harbor_inspect import main
from inspection_config import load
from inspection_decisions import HISTORY, decision_state
from inspection_inventory import inventory
from inspection_packages import discover
from inspection_software import report_software
from test_inspection import issue, put, ref, reply


def answer(stage, prompt):
    if stage == 1:
        return dict(summary="计算并交付总数。", deliverable="总数文件", evidence=[ref()])
    if stage == 2:
        data = dict(task=reply(1))
        if "CHECK_TOTAL" in prompt:
            data["judgement"] = reply(2)
        return data
    return dict(summary="核实工具已运行，未见任务缺陷。", resolutions=[], findings=[], limitations=[],
                evidence=[ref("trial/T0001/h/trajectory.json", "alpha_record", 2)])


class Workflow(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.pkg = self.base / "library"
        self.task = self.pkg / "one/task"
        put(self.task / "task.toml", 'schema_version="1.4"')
        put(self.task / "instruction.md", "Produce total")
        put(self.task / "environment/Dockerfile", "FROM base")
        put(self.task / "tests/judge.py", "CHECK_TOTAL")
        put(self.task / "solution/key", "SOLUTION_SECRET")
        self.env = self.base / ".env"
        put(self.env, "CODEX_API_BASE_URL=http://127.0.0.1:1\nCODEX_API_KEY=mock-SENSITIVE-key\n")
        self.run = self.base / "runs/test"
        self.log = []
        self.answer = answer

        async def agent(ws, model, creds, cfg, prompt, log):
            self.log.append((ws.stage, prompt, ws.output_type))
            return json.dumps(self.answer(ws.stage, prompt))
        self.stack.enter_context(patch("inspection_harness.cli", new=agent))
        self.stack.enter_context(patch("inspection_config.shutil.which", return_value="/mock/codex"))

    def add(self, model="alpha", reward=0, name="one"):
        folder = self.pkg / name / "traj" / model / "001/execution-0001/h"
        put(folder / "trajectory.json", json.dumps({"steps": [{"step_id": 1, "action": model + "_record"}]}))
        if reward is not None:
            put(folder / "verifier/reward.json", json.dumps(dict(reward=reward)))
        put(folder / "artifacts/output.txt", "missing data")
        return folder

    def start(self, *args, code=0):
        with redirect_stdout(StringIO()):
            actual = main(["run", str(self.pkg), "--model", "fake", "--env-file", str(self.env),
                           "--output", str(self.run.parent), "--inspection-id", self.run.name, *args])
        if actual != code:
            self.fail(" ".join(p.read_text() for p in self.run.glob("*/agent.log")))
        return load(self.run / "summary.json")[0]

    def resume(self, *args):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["resume", str(self.run), "--env-file", str(self.env), *args]), 0)

    def test_software_metadata_and_legacy_resume(self):
        put(self.task / "task.toml", 'schema_version="1.4"\n[metadata]\ntags=["godot", "gdscript"]')
        row = self.start()
        self.assertEqual(row["software"], "Godot")
        self.assertEqual(load((self.run / row["report"]).with_suffix(".json"))["software"], "Godot")
        self.resume()
        plan = load(self.run / "plan.json")
        del plan["groups"][0]["software"]
        put(self.run / "plan.json", json.dumps(plan))
        self.resume()
        self.assertEqual(len(self.log), 2)
        self.assertEqual(report_software({"task":"lpy/godot/my-game/task"}), "Godot")
        self.assertEqual(report_software({"description":"用 OpenCAD Studio 绘图"}), "OpenCAD Studio")
        self.assertEqual(report_software({"description":"从 Blender 导入 Godot"}), "未分类")
        self.assertEqual(report_software({"task":"notgodot-tools/task"}), "未分类")

    def test_declared_software_wins_over_tags(self):
        put(self.task / "task.toml", '[metadata]\nsoftware="My Editor"\ntags=["godot"]')
        self.assertEqual(self.start()["software"], "My Editor")

    def test_no_traces_pass_and_stable_offline_rebuild(self):
        row = self.start()
        self.assertEqual([k for k, *_ in self.log], [1, 2])
        self.assertEqual((row["task_quality"], row["stage3"]), ("PASS", "skipped"))
        self.assertNotIn("trajectory_check", row)
        self.assertNotIn("VALID", row)
        full = (self.run / "report.md").read_text()
        self.assertIn("未提供历史执行", full)
        self.assertNotIn("待补证", full)
        self.assertEqual(load(self.run / "manifest.json")["states"], {"done": 2, "skipped": 1})
        self.resume()
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["report", str(self.run)]), 0)
        self.assertEqual((self.run / "report.md").read_text(), full)
        self.assertEqual(len(self.log), 2)

    def test_manual_verdict_survives_rebuild_until_evidence_changes(self):
        row = self.start()
        root = (self.run / row["report"]).parent
        group = load(self.run / "plan.json")["groups"][0]
        original = load(root / "report.json")
        _, basis, _ = decision_state(root, group, original["reviews"], row["automatic_quality"])
        change = dict(time=row["created"], basis=basis, previous="PASS", automatic="PASS",
                      verdict="FAIL", reason="题面仍有歧义")
        put(root / HISTORY, json.dumps(dict(events=[change])))
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["report", str(self.run)]), 0)
        self.resume()
        marked = load(root / "report.json")
        self.assertEqual((marked["task_quality"], marked["automatic_quality"]), ("FAIL", "PASS"))
        self.assertEqual(marked["reviews"], original["reviews"])
        self.assertIn(change["reason"], (self.run / "report.md").read_text())
        self.assertEqual(len(self.log), 2)
        self.add()
        self.resume("--refresh-trajectories")
        fresh = load(root / "report.json")
        self.assertEqual(fresh["task_quality"], "PASS")
        self.assertIsNone(fresh["manual_verdict"])
        self.assertNotEqual(marked["decision_version"], fresh["decision_version"])
        self.assertEqual(fresh["manual_history"], [change])

    def test_markdown_bullets_restored_from_original_lines_and_replayed(self):
        source = "- **Output** Produce total\n- **Units** whole dollars\n\nFinal answer."
        put(self.task / "instruction.md", source)
        quote = source.replace("- **", "**")
        self.answer = lambda stage, p: answer(stage, p) | dict(evidence=[ref(quote=quote) | {"end": 4}])
        row = self.start("--stages", "1")
        root = (self.run / row["report"]).parent
        record = json.loads((root / "evidence.jsonl").read_text().splitlines()[-1])
        change, = record["normalizations"]["overview"]["citations"].values()
        self.assertEqual(change["before"]["quote"], quote)
        self.assertEqual(change["after"]["quote"], source)
        self.assertEqual(load(root / "stage1.json")["result"]["evidence"][0]["quote"], source)
        self.resume()
        self.assertEqual(len(self.log), 1)

    def test_markdown_correction_rejects_changed_or_omitted_content(self):
        put(self.task / "instruction.md", "- Produce total\n- Whole dollars")
        self.answer = lambda stage, p: answer(stage, p) | dict(
            evidence=[ref(quote="Produce total\nWhole euros") | {"end": 2}])
        row = self.start("--stages", "1")
        self.assertEqual(row["stage1"], "incomplete")

    def test_citations_retain_original_markdown_and_config_and_exact_rule_id(self):
        text = "- **Output** Produce `total`"
        config = '    "startup_timeout_sec = 60",\n    "tool_timeout_sec = 180",'
        put(self.task / "instruction.md", "Produce total\n" + text)
        put(self.task / "environment/Dockerfile", "FROM base\n" + config + "\n# end")
        def reviewer(s, prompt):
            result = answer(s, prompt)
            if s == 2:
                result["task"]["environment"][0]["evidence"] = [
                    ref("environment/Dockerfile", "startup_timeout_sec = 60\ntool_timeout_sec = 180", 2) | {"end": 4}]
                result["judgement"]["rules"][0]["evidence"] = [ref(quote="Output Produce total") | {"end": 2}]
            return result
        self.answer = reviewer
        row = self.start()
        root = (self.run / row["report"]).parent
        result = load(root / "stage2.json")["result"]
        self.assertEqual(result["task"]["environment"][0]["evidence"],
                         [ref("environment/Dockerfile", config, 2) | {"end": 3}])
        j = result["judgement"]
        self.assertEqual(j["rules"][0]["evidence"], [ref(quote=text, line=2), *j["design"]["rules"][0]["evidence"]])
        self.resume()
        self.assertEqual(len(self.log), 2)

    def test_ambiguous_markdown_is_not_restored(self):
        put(self.task / "instruction.md", "- **Produce** total\n- **Produce** total")
        self.answer = lambda stage, p: answer(stage, p) | dict(
            evidence=[ref(quote="Produce total") | {"end": 2}])
        row = self.start("--stages", "1")
        self.assertEqual(row["stage1"], "incomplete")

    def test_changed_config_number_is_rejected(self):
        put(self.task / "environment/Dockerfile", 'FROM base\n    "tool_timeout_sec = 180",')
        def reviewer(s, prompt):
            result = answer(s, prompt)
            if s == 2:
                result["task"]["environment"][0]["evidence"] = [
                    ref("environment/Dockerfile", "tool_timeout_sec = 18", 2)]
            return result
        self.answer = reviewer
        row = self.start()
        self.assertEqual((row["stage2"], row["task_quality"]), ("incomplete", "UNRATED"))
        self.assertEqual((row["task_design_quality"], row["judgement_quality"]), ("UNRATED", "PASS"))

    def test_many_executions_three_calls_isolation_and_report(self):
        for i, model in enumerate(["alpha", "beta", "c", "d", "e", "f", "g"]):
            self.add(model, i)
        row = self.start()
        self.assertEqual([k for k, *_ in self.log], [1, 2, 3])
        first, second, last = [s for _, s, _ in self.log]
        for prompt in (first, second, last):
            self.assertIn("用大白话", prompt)
        self.assertIn('"steps": 1', first)
        self.assertNotIn("CHECK_TOTAL", first)
        self.assertNotIn("FROM base", first)
        self.assertNotIn("alpha", second)
        self.assertNotIn("alpha_record", first)
        for phrase in ("CHECK_TOTAL", "FROM base"):
            self.assertIn(phrase, second)
            self.assertIn(phrase, last)
        for phrase in ("T0007", "g_record", "reviewed stage 1", "reviewed stage 2"):
            self.assertIn(phrase, last)
        for phrase in ("credibility", "failure_analysis", "model-groups.json", "SOLUTION_SECRET"):
            self.assertNotIn(phrase, first + second + last)
        self.assertEqual(row["trace_count"], 7)
        self.assertEqual(row["task_quality"], "PASS")
        path = self.run / row["report"]
        self.assertFalse(path.with_name("stage4.json").exists())
        report = path.read_text()
        self.assertLess(report.index("T0007"), report.index("综合质检结论"))
        self.assertIn("计算并交付总数", report)
        self.assertEqual(load(path.with_suffix(".json"))["inventory"][0]["score"], "0")
        self.assertEqual(len((self.run / "trajectories.csv").read_text().splitlines()), 8)
        self.resume()
        self.assertEqual(len(self.log), 3)

    def test_repeated_metric_in_separate_sections_stays_within_its_object(self):
        folder = self.add()
        scores = {"recall": 0.0, "f1": 0.0, "n": 1}
        put(folder / "verifier/report.json", json.dumps({"text": scores, "geometry": scores}, indent=2))
        def reviewer(s, prompt):
            result = answer(s, prompt)
            if s == 3:
                result["evidence"].append(ref("trial/T0001/h/verifier/report.json", '"f1": 0.0,', 3))
            return result
        self.answer = reviewer
        row = self.start()
        result = load((self.run / row["report"]).with_name("stage3.json"))["result"]
        self.assertEqual(result["evidence"][1]["start"], 4)
        self.resume()
        self.assertEqual(len(self.log), 3)

    def test_stage_selection_extension_and_incremental_traces(self):
        self.start("--stages", "1")
        self.resume("--through", "2")
        self.add()
        with self.assertRaises(ValueError):
            self.resume("--through", "3")
        self.resume("--refresh-trajectories", "--through", "3")
        self.assertEqual([s for s, *_ in self.log], [1, 2, 1, 3])
        self.assertEqual(load(self.run / "summary.json")[0]["trace_count"], 1)
        put(self.task / "tests/judge.py", "CHECK_TOTAL_CHANGED")
        with self.assertRaises(ValueError):
            self.resume("--refresh-trajectories")

    def test_real_zero_missing_conflict_jsonl_and_bad_records(self):
        a = self.add()
        b = self.add("b", None)
        c = self.add("c", 0.1)
        d = self.add("d", None)
        (b / "trajectory.json").rename(b / "trajectory.jsonl")
        put(b / "trajectory.jsonl", '{"session_id":"id"}\n{"action":"a"}\n{"action":"b"}')
        put(c / "result.json", '{"verifier_result":{"rewards":{"reward":0.2}}}')
        put(d / "trajectory.json", "{")
        put(d / "result.json", '{"verifier_result":{"rewards":{"reward":0.0001234567890123456789}}}')
        put(a / "artifacts/reward.txt", "1")
        task, = discover([self.pkg], self.stack).values()
        rows = inventory(task)
        self.assertEqual([r["steps"] for r in rows], [1, 2, 1, None])
        self.assertEqual([r["score"] for r in rows], ["0", None, None, "0.0001234567890123456789"])
        self.assertTrue(rows[2]["score_conflict"])
        self.assertEqual(self.start()["task_quality"], "PASS")
        self.assertNotIn("T0004", self.log[-1][1])
        self.assertIn("冲突", (self.run / "report.md").read_text())

    def test_missing_judge_still_assess_task(self):
        (self.task / "tests/judge.py").unlink()
        row = self.start()
        self.assertEqual(self.log[1][2], "task_only")
        self.assertEqual(row["task_design_quality"], "PASS")
        self.assertEqual(row["judgement_quality"], "UNCERTAIN")

    def test_mixed_library_and_broken_trace_unchanged_static(self):
        shutil.copytree(self.task, self.pkg / "two/task")
        self.add()
        put(self.add("broken", name="two") / "trajectory.json", "broken")
        put(self.pkg / "three/task/task.toml", 'schema_version="1.4"')
        self.start()
        rows = load(self.run / "summary.json")
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(self.log), 5)
        self.assertEqual([k for k, *_ in self.log][:2], [1, 1])
        self.assertEqual({r["task"]: r["task_quality"] for r in rows},
                         {"one/task": "PASS", "two/task": "PASS", "three/task": "UNCERTAIN"})
        self.assertIn("[two](", (self.run / "report.md").read_text().split("综合质检结论")[0])

    def test_major_judge_bug_overrides_full_coverage_with_no_traces(self):
        def bug(s, text):
            data = answer(s, text)
            if s == 2:
                j = data["judgement"]
                j["mechanism"][0]["status"] = "DEFECT"
                j["findings"] = [issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT")]
            return data
        self.answer = bug
        row = self.start()
        self.assertEqual((row["coverage_percent"], row["task_quality"]), (100, "FAIL"))
        report = (self.run / row["report"]).with_suffix(".json")
        original = load(report)
        first, = original["brief"]["findings"]
        self.assertEqual(first["where"], "tests/judge.py:L1")
        self.assertEqual((first["area"], first["level"]), ("评分规则", "严重"))
        self.assertEqual(row["primary_issue"], "example")
        self.assertIn("评分规则未通过", original["brief"]["verdict"])
        # Optional wording must never change the findings or survive a different review.
        hashes = {j["path"]: j["evidence"]["sha256"] for j in original["reviews"] if j["status"] == "done"}
        notes = dict(reviews=hashes, name="示例题面标题", takeaway="请先核对空文件的得分。",
                     issues={"B1": {"title": "文件为空也能得分", "group": "评分错误"}})
        path = report.with_name("report_notes.json")
        put(path, json.dumps(notes))
        main(["report", str(self.run)])
        updated = load(report)
        self.assertEqual(updated["primary_issue"], "文件为空也能得分")
        self.assertEqual(updated["display_name"], "one")
        self.assertEqual(updated["task"], "one/task")
        self.assertEqual(updated["brief"]["name"], "one")
        self.assertFalse(updated["brief"]["unit_scores"])
        self.assertEqual(updated["brief"]["takeaway"], notes["takeaway"])
        self.assertEqual(updated["brief"]["findings"][0]["group"], "评分错误")
        self.assertEqual(updated["issues"], original["issues"])
        self.assertEqual(updated["reviews"], original["reviews"])
        text = report.with_suffix(".md").read_text()
        self.assertLess(text.index("文件为空也能得分"), text.index("评分依据"))
        hashes["stage2"] = "stale"
        put(path, json.dumps(notes))
        main(["report", str(self.run)])
        self.assertEqual(load(report), original)
        self.assertEqual(len(self.log), 2)

    def test_plain_explanation_without_handwritten_notes(self):
        def bug(stage, prompt):
            data = answer(stage, prompt)
            if stage == 2:
                j = data["judgement"]
                j["mechanism"][0]["status"] = "DEFECT"
                finding = issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT")
                finding.update(description="文件为空也可能得分。评分程序只看文件是否存在。",
                               impact="没算出总数的提交也可能通过。",
                               recommendation="核对文件中的总数，再用空文件试一次。")
                j["findings"] = [finding]
            return data
        self.answer = bug
        row = self.start()
        path = self.run / row["report"]
        brief = load(path.with_suffix(".json"))["brief"]
        first, = brief["findings"]
        self.assertEqual(first["title"], "文件为空也可能得分")
        self.assertEqual(first["cause"], "评分程序只看文件是否存在。")
        self.assertEqual(first["impact"], "没算出总数的提交也可能通过。")
        self.assertEqual(brief["takeaway"], first["title"] + "。" + first["fix"])
        body, appendix = path.read_text().split("## 证据附录")
        for label in ("原因", "影响", "怎么改"):
            self.assertIn("**" + label + "**", body)
        self.assertNotIn("tests/judge.py", body)
        self.assertIn("tests/judge.py", appendix)
        self.assertEqual(len(self.log), 2)

    def test_unit_score_display_preserves_raw_execution(self):
        def normalized(stage, prompt):
            data = answer(stage, prompt)
            if stage == 2:
                data["judgement"]["design"]["scale"]["full_value"] = "1.0"
            return data
        self.answer = normalized
        self.add(reward=0.46)
        row = self.start()
        report = (self.run / row["report"]).with_suffix(".json")
        original = load(report)
        self.assertTrue(original["brief"]["unit_scores"])
        hashes = {j["path"]: j["evidence"]["sha256"] for j in original["reviews"] if j["status"] == "done"}
        notes = dict(reviews=hashes, issues={}, execution_labels={"T0001": "示例提交"})
        path = report.with_name("report_notes.json")
        put(path, json.dumps(notes))
        main(["report", str(self.run)])
        updated = load(report)
        self.assertEqual(updated["brief"]["execution_labels"], notes["execution_labels"])
        self.assertEqual(updated["inventory"], original["inventory"])
        self.assertEqual(updated["inventory"][0]["score"], "0.46")
        notes["execution_labels"]["T0001"] = []
        put(path, json.dumps(notes))
        main(["report", str(self.run)])
        self.assertEqual(load(report), original)

    def test_merge_runtime_and_static_evidence_across_trials(self):
        self.add()
        self.add("beta", 1)
        def defect(s, text):
            data = answer(s, text)
            if s == 2:
                j = data["judgement"]
                j["mechanism"][0]["status"] = "DEFECT"
                j["findings"] = [dict(issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT"),
                                      confirmed=False)]
            if s == 3:
                for i, value in enumerate((0, 1), 1):
                    f = dict(issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT"),
                             static_id="B1" if i == 1 else "NEW")
                    f["evidence"] += [ref(f"trial/T{i:04}/h/verifier/reward.json", f'"reward": {value}'),
                                      ref(f"trial/T{i:04}/h/artifacts/output.txt", "missing data")]
                    data["findings"].append(f)
            return data
        self.answer = defect
        row = self.start()
        self.assertEqual((row["static_quality"], row["task_quality"], row["Critical"]), ("UNCERTAIN", "FAIL", 1))
        f, = load((self.run / row["report"]).with_suffix(".json"))["issues"]
        self.assertEqual(f["trials"], ["T0001", "T0002"])

    def test_recheck_repairs_are_audited_and_resume_uses_valid_answer(self):
        self.add()

        def reviewer(stage, prompt):
            data = answer(stage, prompt)
            if stage == 3 and "纠错审核" not in prompt:
                data["evidence"][0]["end"] = 500
                data["evidence"].append(ref("unknown", "bad"))
            return data

        self.answer = reviewer
        row = self.start()
        root = (self.run / row["report"]).parent
        records = [r for r in map(json.loads, (root / "evidence.jsonl").read_text().splitlines())
                   if r["unit"] == "stage3" and "response" in r]
        self.assertEqual([r["attempt"] for r in records], [1, 2])
        first, second = records
        self.assertIn("行号越界", first["feedback"]["citations"][0]["reason"][0])
        self.assertIn("文件不存在", first["feedback"]["citations"][1]["reason"][0])
        self.assertIsNone(second["error"])
        self.assertEqual(row["stage3"], "done")
        self.assertIn("输出纠错 1 校验通过", (root / "agent.log").read_text())
        self.resume()
        self.assertEqual([s for s, *_ in self.log], [1, 2, 3, 3])

    def test_mixed_trial_score_rejected_and_resume_only_recheck(self):
        self.add()
        self.add("beta", 1)
        def invalid(s, text):
            data = answer(s, text)
            if s == 3:
                f = dict(issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT"), static_id="NEW")
                f["evidence"] += [ref("trial/T0001/h/artifacts/output.txt", "missing data"),
                                  ref("trial/T0002/h/verifier/reward.json", '"reward": 1')]
                data["findings"].append(f)
            return data
        self.answer = invalid
        row = self.start()
        self.assertEqual((row["task_quality"], row["stage3"]), ("PASS", "incomplete"))
        self.answer = answer
        self.resume()
        self.assertEqual([s for s, *_ in self.log], [1, 2, 3, 3, 3, 3])

    def test_invalid_static_does_not_kill_recheck_and_rebinds(self):
        self.add()
        self.answer = lambda s, text: {} if s == 2 else answer(s, text)
        row = self.start()
        self.assertEqual(row["task_quality"], "UNRATED")
        self.assertEqual(row["stage3"], "done")
        self.assertIn("独立核查", (self.run / "report.md").read_text())
        self.answer = answer
        self.resume()
        self.assertEqual([s for s, *_ in self.log], [1, 2, 2, 2, 3, 2, 3])
        row, = load(self.run / "summary.json")
        self.assertEqual(row["task_quality"], "PASS")
        self.assertNotIn("独立核查", (self.run / "report.md").read_text())

    def test_bad_reviewer_finding_is_isolated_and_recheck_continues(self):
        self.add()
        def reviewer(stage, prompt):
            data = answer(stage, prompt)
            if stage == 2:
                data["task"].update(verdict="FAIL", instruction_quality="FAIL",
                                    findings=[issue(ref(quote="fabricated"), "INSTRUCTION_DEFECT")])
            return data
        self.answer = reviewer
        row = self.start()
        self.assertEqual((row["stage2"], row["stage3"]), ("incomplete", "done"))
        self.assertEqual((row["task_quality"], row["judgement_quality"]), ("UNRATED", "PASS"))
        self.assertEqual((row["review_process"], row["Critical"], row["unconfirmed"]), ("incomplete", 0, 0))
        report = (self.run / row["report"]).with_suffix(".json")
        before = load(report)
        self.assertEqual(before["issues"], [])
        self.assertEqual(before["brief"]["findings"], [])
        self.assertNotIn("fabricated", (self.run / "report.md").read_text())
        self.assertIn("质检过程记录", (self.run / "report.md").read_text())
        self.assertEqual(len((self.run / "issues.csv").read_text().splitlines()), 1)
        self.assertEqual(main(["report", str(self.run)]), 0)
        self.assertEqual(load(report), before)

    def test_invalid_supplement_is_excluded_without_losing_verified_result(self):
        self.add()
        def reviewer(stage, prompt):
            data = answer(stage, prompt)
            if stage == 2:
                data["judgement"]["rules"][0]["evidence"].append(ref("missing", "invented"))
            return data
        self.answer = reviewer
        row = self.start()
        self.assertEqual((row["review_process"], row["stage2"], row["stage3"], row["task_quality"]),
                         ("corrected", "done", "done", "PASS"))
        root = (self.run / row["report"]).parent
        data = load(root / "report.json")
        self.assertEqual(data["reviews"][1]["excluded_count"], 1)
        self.assertNotIn("invented", (root / "report.json").read_text())
        self.assertIn("invented", (root / "evidence.jsonl").read_text())
        self.resume()
        self.assertEqual([s for s, *_ in self.log], [1, 2, 2, 2, 3])

    def test_markdown_fragments_and_indentation_replay(self):
        put(self.task / "instruction.md", "Produce total\n交付 **`/workspace/output/result.dwg`**，确认。")
        put(self.task / "tests/judge.py", "CHECK_TOTAL\n    if d>limit:")
        def reviewer(stage, prompt):
            data = answer(stage, prompt)
            if stage == 2:
                data["task"]["requirements"][0]["evidence"] = [ref(quote="交付 `/workspace/output/result.dwg`", line=2)]
                data["judgement"]["rules"][0]["evidence"] = [ref("tests/judge.py", "        if d>limit:", 2)]
            return data
        self.answer = reviewer
        row = self.start()
        self.assertEqual(row["stage2"], "done")
        data = load((self.run / row["report"]).with_name("stage2.json"))["result"]
        self.assertEqual(data["task"]["requirements"][0]["evidence"][0]["quote"], "交付 **`/workspace/output/result.dwg`**")
        self.assertEqual(data["judgement"]["rules"][0]["evidence"][0]["quote"], "    if d>limit:")
        self.resume()
        self.assertEqual(len(self.log), 2)

    def test_real_recheck_defect_survives_invalid_static(self):
        self.add()
        def reviewer(stage, prompt):
            data = answer(stage, prompt)
            if stage == 2:
                return {}
            if stage == 3:
                finding = issue(ref(), "INSTRUCTION_DEFECT")
                finding["evidence"] += data["evidence"]
                data["findings"] = [dict(finding, static_id="NEW")]
            return data
        self.answer = reviewer
        row = self.start()
        self.assertEqual((row["static_quality"], row["task_quality"], row["Critical"]), ("UNRATED", "FAIL", 1))

    def test_tamper_detection_and_resume(self):
        self.add()
        row = self.start()
        path = (self.run / row["report"]).with_name("stage2.json")
        data = load(path)
        data["result"]["task"]["summary"] = "tamper"
        put(path, json.dumps(data))
        with redirect_stdout(StringIO()):
            main(["report", str(self.run)])
        row, = load(self.run / "summary.json")
        self.assertEqual(row["stage2"], "error")
        self.resume()
        self.assertEqual([s for s, *_ in self.log], [1, 2, 3, 2])

    def test_native_harbor_jobs_oracle_and_foreign_trials(self):
        jobs = self.task.parent / "jobs"
        run = jobs / "run-1/one__abc"
        put(run / "agent/trajectory.json", '{"steps":[{"action":"write"}]}')
        put(run / "verifier/reward.json", '{"reward":0.6}')
        put(run / "verifier/reward.txt", '0.600000')
        put(run / "result.json", '{"task_name":"library/one","agent_info":{"model_info":{"name":"demo"}}}')
        put(jobs / "run-1/two__xyz/agent/trajectory.json", '{"steps":[{"action":"write"}]}')
        put(jobs / "oracle/one__smoke/verifier/reward.txt", '1')
        put(self.task.parent / "images/ignored.tar", 'not a job')
        row = self.start("--stages", "1", "2")
        self.assertEqual((row["trace_count"], row["executions"]), (1, 2))
        report = load((self.run / row["report"]).with_suffix(".json"))
        self.assertEqual(report["inventory"][1]["model_name"], "demo")
        self.assertEqual(report["inventory"][1]["score"], "0.6")
        self.assertNotIn("two__xyz", (self.run / "report.md").read_text())

    def test_multiroot_does_not_overwrite_identically_named_tasks(self):
        other = self.base / "other"
        shutil.copytree(self.pkg, other)
        tasks = discover([self.pkg, other], self.stack)
        self.assertEqual(set(tasks), {"library::one/task", "other::one/task"})

    def test_truncated_native_trials_require_full_task_identity(self):
        for name in ("shared_prefix", "shared_prefix_alpha", "shared_prefix_beta"):
            put(self.pkg / name / "task.toml", "")
        jobs = self.pkg / "jobs" / "run"
        for suffix, name in (("correct", "shared_prefix_alpha"), ("foreign", "shared_prefix_beta"),
                             ("unknown", None)):
            trial = jobs / f"shared_prefix__{suffix}"
            put(trial / "agent/trajectory.json", '{"steps":[{"action":"write"}]}')
            if name:
                put(trial / "result.json", json.dumps({"task_id": {"path": f"tasks/{name}"}}))
        tasks = discover([self.pkg], self.stack)
        self.assertEqual(len(tasks["shared_prefix_alpha"].trials), 1)
        self.assertEqual(len(tasks["shared_prefix_beta"].trials), 1)
        alpha, = tasks["shared_prefix_alpha"].trials
        beta, = tasks["shared_prefix_beta"].trials
        legacy, = tasks["shared_prefix"].trials
        self.assertIn("shared_prefix__unknown", legacy.files[legacy.trace].parts)
        self.assertIn("shared_prefix__correct", alpha.files[alpha.trace].parts)
        self.assertIn("shared_prefix__foreign", beta.files[beta.trace].parts)

    def test_recheck_dismisses_unconfirmed_judgement_doubt(self):
        self.add()
        def changed(s, text):
            data = answer(s, text)
            if s == 2:
                j = data["judgement"]
                j["requirements"][0]["coverage"] = "PARTIAL"
                j["findings"] = [dict(issue(ref("tests/judge.py", "CHECK_TOTAL"), "JUDGEMENT_DEFECT"),
                                      confirmed=False)]
            if s == 3:
                data["resolutions"] = [dict(static_id="B1", reason="该分支已正确拒绝",
                    evidence=[ref("tests/judge.py", "CHECK_TOTAL"), ref("trial/T0001/h/artifacts/output.txt", "missing data"),
                              ref("trial/T0001/h/verifier/reward.json", '"reward": 0')])]
            return data
        self.answer = changed
        row = self.start()
        self.assertEqual((row["static_quality"], row["task_quality"], row["unconfirmed"]), ("UNCERTAIN", "PASS", 0))
