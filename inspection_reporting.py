"""V7 task and library reports rendered from verified stage records."""
from collections import Counter
import csv
import html
import json
import re
from urllib.parse import quote

from inspection_coverage import CONSIDER, coverage_line, coverage_review
from inspection_decisions import decision_state
from inspection_review import static_findings
from inspection_scoring import number
from inspection_software import report_software
from inspection_storage import now, write
from inspection_workflow import TITLES, VERSION, reviews

LABELS = dict(TIME="时限", OBJECTIVE="目标", INPUT="输入", SCOPE="范围", TOOLS="工具",
              DELIVERY="交付", ACCEPTANCE="验收", UTILITY="用途", NECESSITY="必要性",
              ALIGNMENT="目标与交付", COMPATIBILITY="目标相容性", RESTRICTIONS="限制",
              BASE="基础镜像", SERVICES="服务", ACCESS="权限与路径", EXTERNAL="外部条件", BUILD="构建",
              IMPLEMENTATION="实现", METRIC="指标", WEIGHTS="权重与阈值", FALSE_ACCEPT="误收",
              FALSE_REJECT="误拒", EXCEPTIONS="异常", STABILITY="稳定性")
STATUS = dict(COMPLETE="完整", PARTIAL="部分", MISSING="缺失", CONFLICT="冲突", NOT_APPLICABLE="不适用",
              OK="通过", DEFECT="有缺陷", UNVERIFIED="未核实", SUPPORTED="支持", PARTIALLY_SUPPORTED="部分支持",
              UNSUPPORTED="不支持", FULL="完整", EXPLICIT="明示", INFERRED="必要推论",
              NOT_ASSESSED="仅题面（不计入）")
SEVERITIES = ("Critical", "Major", "Minor")


def escape(value):
    text = html.escape(str(value))
    for special in ("\\", "|", "*", "_", "[", "]", "\x60", "#"):
        text = text.replace(special, "\\" + special)
    return text.replace("\n", "<br>")


def export_csv(path, columns, rows):
    def cell(v):
        if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + v
        return v

    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: cell(row.get(k, "")) for k in columns})


def aggregate(values):
    if not values:
        return "UNCERTAIN"
    return next((v for v in ("FAIL", "UNCERTAIN", CONSIDER) if v in values), "PASS")


def location(ref):
    end = "" if ref["start"] == ref["end"] else f"-{ref['end']}"
    return f"{ref['source']}:L{ref['start']}{end}"


def evidence(refs):
    return " / ".join((r["trial"] + " " if r.get("trial") else "") +
                      f"{location(r)}「{r['quote']}」" for r in refs)


def markdown_evidence(refs):
    snippets = []
    for ref in refs:
        label = (ref["trial"] + " " if ref.get("trial") else "") + location(ref)
        raw = ref["quote"]
        fence = "`" * (1 + max((len(x) for x in re.findall(r"`+", raw)), default=0))
        snippets.append(f"{escape(label)} {fence} {raw} {fence}")
    return " / ".join(snippets)


def positions(row):
    return "、".join(dict.fromkeys(location(ref) for ref in row["evidence"])) or "—"


def table(columns, rows):
    return ["| " + " | ".join(escape(STATUS.get(v, v)) for v in row) + " |" for row in
            [columns.split(), ["---"] * len(columns.split()), *rows]] + [""]


def audit(rows):
    return table("检查 判定 依据 位置", [(LABELS[r["category"]], r["status"], r["reason"], positions(r))
                                       for r in rows])


def task_documents(r):
    return dict(task_specification=dict(instruction_quality=r["instruction_quality"], requirements=r["requirements"]),
                reasonableness=r["reasonableness"],
                environment_matrix=dict(environment_quality=r["environment_quality"], environment=r["environment"]))


def judgement_documents(r, review):
    design = r["design"]
    rules = {j["id"]: j for j in design["rules"]}
    pending = set(review["manual_rule_ids"])
    basis = [j | dict(description=rules[j["id"]]["description"],
                      review_status="pending_manual" if j["id"] in pending else "not_required",
                      requirement_ids=[a["id"] for a in r["requirements"] if j["id"] in a["rule_ids"]])
             for j in r["rules"]]
    return dict(requirements=r["requirements"], scoring_analysis=dict(rules=basis, mechanism=r["mechanism"]),
                judgement_design=design, coverage_summary=review,
                manual_review=[j for j in basis if j["id"] in pending])


def spec_view(d):
    spec, env = d["task_specification"], d["environment_matrix"]
    lines = [f"**题面 {spec['instruction_quality']} · 环境 {env['environment_quality']}**", ""]
    lines += table("约束 状态 事实或缺口 位置", [(LABELS[v["category"]], v["status"], v["description"], positions(v))
                                                for v in spec["requirements"]])
    lines += ["## 合理性", ""] + audit(d["reasonableness"])
    lines += ["## 环境配置", ""] + table("类别 所需能力 实际配置 判断 位置", [
        (LABELS[v["category"]], v["capability"], v["configuration"], v["status"], positions(v))
        for v in env["environment"]])
    return lines


def design_view(r):
    return ["- 输入　" + escape(r["inputs"]), "- 流程　" + escape(" → ".join(r["flow"])), "",
            *table("ID 评分项 判据 阈值 权重 位置", [
                (j["id"], j["description"], j["calculation"], j["threshold"], j["weight"], positions(j))
                for j in r["rules"]]),
            "- 汇总　" + escape(r["aggregation"]), "- 通过　" + escape(r["pass_condition"]),
            "- 满分　" + escape(r["full_condition"]), "- 异常　" + escape(r["exceptions"]),
            "- 输出　" + escape(r["outputs"]), "- 位置　" + escape(positions(r)), ""]


def coverage(rows):
    return [(a["id"], a["description"], ", ".join(a["rule_ids"]) or "—", a["coverage"], a["reason"], positions(a))
            for a in rows]


def coverage_table(d):
    return [(i, text, ids, "未覆盖（检查未生效）" if state == "MISSING" else state, reason, pos)
            for i, text, ids, state, reason, pos in coverage(d["requirements"])]


def rule_basis(j):
    if j["review_status"] == "pending_manual":
        label = "必要推论" if j["basis"] == "INFERRED" else "额外条件"
        return label + " · 待人工复查"
    return j["basis"]


def coverage_view(d):
    review = d["coverage_summary"]
    lines = ["**" + coverage_line(review["final"]) + "**", ""]
    if review["excluded_ids"]:
        lines += ["仅题面，不计入覆盖率　" + "、".join(review["excluded_ids"]), ""]
    if review["final"]["missing"]:
        missing = "、".join(row["id"] for row in d["requirements"] if row["coverage"] == "MISSING")
        lines += [f"检查未生效，计为未覆盖　{missing}。可人工复查。", ""]
    elif not review["final"]["total"]:
        lines += ["评分器未涉及任何题面要求，可人工复查。", ""]
    if review["manual_rule_ids"]:
        lines += ["**待人工复查（不影响覆盖率）**　" + escape("、".join(review["manual_rule_ids"])), ""]
    return lines


def alignment_view(d):
    analysis = d["scoring_analysis"]
    return [*coverage_view(d), *table("ID 题面要求 评分项 覆盖 理由 位置", coverage_table(d)),
            "## 评分依据", "", *table("ID 评分项 对应要求 依据 理由 位置", [
                (j["id"], j["description"], ", ".join(j["requirement_ids"]) or "—", rule_basis(j),
                 j["reason"], positions(j)) for j in analysis["rules"]]),
            "## 机制核对", "", *audit(analysis["mechanism"])]


LABEL = dict(PASS="通过", FAIL="不通过", UNCERTAIN="待核实", CONSIDER_ACCEPTANCE="考虑接受",
             UNRATED="未评定", incomplete="质检输出未全部采纳", SKIPPED="未评审", done="已完成", skipped="无需复核", unavailable="材料不足",
             pending="待执行", error="审核出错")


def score_text(r):
    if r["score_conflict"]:
        return "冲突 · " + " / ".join(dict.fromkeys(r["score_sources"].values()))
    return r["score"] if r["score"] is not None else "—"


def execution_table(rows, task=False):
    cells = []
    for r in rows:
        note = r["warning"] or ("分数来源不一致" if r["score_conflict"] else
                                "仅运行记录" if r["score"] is not None and
                                not any("/verifier/" in k for k in r["score_sources"]) else "—")
        cells.append(([r["task"]] if task else []) + [r["id"], r["model_name"],
                     r["sample"] + "/" + r["execution"], r["steps"] or "—", score_text(r), note])
    columns = ("任务 " if task else "") + "编号 模型 样本/执行 Step数 原始得分 备注"
    visible = [cell for row, cell in zip(rows, cells) if row["readable"]]
    other = [cell for row, cell in zip(rows, cells) if not row["readable"]]
    lines = table(columns, visible) if visible else []
    if other:
        lines += ["### 其他执行记录（不计入可读轨迹）", ""] + table(columns, other)
    return lines


def merged_issues(static, runtime):
    issues = {key: dict(f, id=key, stages=[2]) for key, f in static_findings(static).items()}
    for row in runtime.get("resolutions", []):
        issues.pop(row["static_id"], None)
    new = 0
    for f in runtime.get("findings", []):
        ident = f["static_id"]
        if ident == "NEW":
            anchor = next(ref for ref in f["evidence"] if not ref["source"].startswith("trial/"))
            ident = next((k for k, old in issues.items()
                          if old["type"] == f["type"] and anchor == old["evidence"][0]), None)
        if ident is None:
            new += 1
            issues[f"C{new}"] = dict(f, id=f"C{new}", stages=[3])
            continue
        old = issues[ident]
        # Keep stronger confirmed evidence. A failed run alone cannot retract a static defect.
        update = f["confirmed"] and (not old["confirmed"] or
                                     SEVERITIES.index(f["severity"]) <= SEVERITIES.index(old["severity"]))
        merged = dict(old, **f) if update else old.copy()
        merged["evidence"] = old["evidence"] + [ref for ref in f["evidence"] if ref not in old["evidence"]]
        merged["stages"] = sorted(set([*old["stages"], 3]))
        issues[ident] = merged
    for f in issues.values():
        f["trials"] = sorted({ref["source"].split("/")[1] for ref in f["evidence"]
                              if ref["source"].startswith("trial/")})
    return sorted(issues.values(), key=lambda f: (not f["confirmed"], SEVERITIES.index(f["severity"])))


def issue_verdict(items):
    if any(f["confirmed"] and f["severity"] != "Minor" for f in items):
        return "FAIL"
    if any(not f["confirmed"] for f in items):
        return "UNCERTAIN"
    return "PASS"


def ratings(static, gaps, findings):
    task, judge = static.get("task", {}), static.get("judgement", {})
    task_grade = task.get("verdict", "UNCERTAIN")
    judge_grade = judge.get("verdict", "UNCERTAIN")
    if any(g["area"] == "task" for g in gaps):
        task_grade = aggregate([task_grade, "UNCERTAIN"])
    task_grade = aggregate([task_grade, issue_verdict([f for f in findings if f["type"] != "JUDGEMENT_DEFECT"])])
    judge_grade = aggregate([judge_grade, issue_verdict([f for f in findings if f["type"] == "JUDGEMENT_DEFECT"])])
    return task_grade, judge_grade, aggregate([task_grade, judge_grade])


def static_details(root, result, review, *, task_only=False):
    lines, docs = [], {}
    if task := result.get("task"):
        docs.update(task_documents(task))
        lines += ["## 任务本身", "", escape(task["summary"]), "", *spec_view(docs)]
        lines += ["- " + escape(s) for s in task["limitations"]] + [""]
    if judge := result.get("judgement"):
        docs.update(judgement_documents(judge, review))
        lines += ["## Judgement 质检", "", escape(judge["summary"]), "",
                  *design_view(judge["design"]), "## 题面要求与评分对照", "",
                  *alignment_view(docs)]
        lines += ["- " + escape(s) for s in judge["limitations"] + judge["design"]["limitations"]] + [""]
        columns = "requirement description rules coverage reason source".split()
        export_csv(root / "coverage_matrix.csv", columns,
                   [dict(zip(columns, row)) for row in coverage(judge["requirements"])])
    elif result and task_only:
        lines += ["## Judgement 质检", "", "缺少可读的评分材料，无法确认评分质量。", ""]
    for name, data in docs.items():
        write(root / (name + ".json"), data)
    return lines


def render_issues(issues):
    lines = ["## 任务问题及修改建议", ""]
    if not issues:
        return lines + ["当前没有已记录的任务问题。", ""]
    for item in issues:
        where = "、".join("阶段 " + str(i) for i in item["stages"])
        state = "已确认" if item["confirmed"] else "待核实"
        lines += [f"### {item['id']} · {item['severity']} · {state}", "",
                  escape(item["description"]), "", f"- 来源　{where}　{'、'.join(item['trials'])}",
                  "- 影响　" + escape(item["impact"]), "- 建议　" + escape(item["recommendation"]),
                  "- 证据　" + markdown_evidence(item["evidence"]), ""]
    return lines


ISSUE_TYPES = {"INSTRUCTION_DEFECT": "题面", "INPUT_DEFECT": "输入材料", "ENVIRONMENT_DEFECT": "运行环境",
               "TOOL_DEFECT": "工具", "RESOURCE_LIMIT": "资源限制", "JUDGEMENT_DEFECT": "评分规则"}
LEVELS = {"Critical": "严重", "Major": "主要", "Minor": "次要"}


def task_name(task_id):
    """Show the original task folder, without the archive prefix or Harbor's /task suffix."""
    return task_id.rsplit("::", 1)[-1].removesuffix("/task").rsplit("/", 1)[-1]


def report_notes(root, jobs):
    """Optional wording and offline observations bound to these exact review records."""
    path = root / "report_notes.json"
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        notes = json.loads(path.read_text(encoding="utf-8"))
        hashes = {j["path"]: j["evidence"]["sha256"] for j in jobs if j["status"] == "done"}
        if not hashes or notes["reviews"] != hashes or not isinstance(notes["issues"], dict):
            return {}
        fields = [notes.get(k, "") for k in ("intro", "task_note", "scope", "takeaway")]
        if not isinstance(notes.get("execution_labels", {}), dict):
            return {}
        fields.extend(notes.get("execution_labels", {}).values())
        for note in notes["issues"].values():
            if not isinstance(note, dict):
                return {}
            fields.extend(note.values())
        return notes if all(isinstance(v, str) for v in fields) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def make_brief(root, jobs, row, issues, gaps):
    notes = report_notes(root, jobs)
    findings = []
    for issue in issues:
        note = notes.get("issues", {}).get(issue["id"], {})
        refs = issue["evidence"]
        source = next((r for r in refs if not r["source"].startswith("trial/")), refs[0])
        description = issue["description"]
        first, _, rest = description.partition("。")
        title = note.get("title") or first.strip() or description
        impact = note.get("impact") or issue["impact"]
        cause = rest.strip() if not note.get("impact") else ""
        if cause == impact:
            cause = ""
        # A trial citation alone cannot establish how many points were lost.
        group = note.get("group", "")
        if not note and issue["confirmed"]:
            group = "有历史提交记录佐证的问题" if issue["trials"] else "从任务材料中发现的问题"
        findings.append(dict(id=issue["id"], area=ISSUE_TYPES.get(issue["type"], "任务"),
                             level=LEVELS[issue["severity"]], confirmed=issue["confirmed"],
                             title=title, impact=impact, fix=note.get("fix") or issue["recommendation"],
                             group=group, cause=cause,
                             check=note.get("check", ""), observed=note.get("observed", ""), where=location(source),
                             trials=issue["trials"], refs=refs))
    # Within each severity, show findings supported by concrete examples first.
    findings.sort(key=lambda item: (not item["confirmed"], list(LEVELS.values()).index(item["level"]),
                                   not (item["trials"] or item["observed"])))
    by_stage = {j["stage"]: j for j in jobs}
    spec = by_stage.get(2, {}).get("result", {}).get("task", {})
    remarks = [g["reason"] + "。" + g["fix"] for g in gaps]
    if row["task_design_quality"] == "UNCERTAIN" and spec:
        remarks.append(notes.get("task_note") or spec["summary"])
    process_notes = []
    for j in jobs:
        if j["status"] in ("error", "incomplete"):
            process_notes.append(TITLES[j["stage"]] + " · " + j["reason"] + "。不计入任务问题。")
        elif j.get("corrections") or j.get("excluded_count"):
            process_notes.append(f"阶段 {j['stage']} 自动纠错 {j['corrections']} 次，"
                                 f"剔除无效补充引用 {j['excluded_count']} 条，已通过校验。")
        elif j["status"] in ("unavailable", "skipped"):
            remarks.append(TITLES[j["stage"]] + " · " + j.get("reason", LABEL[j["status"]]))
    third = by_stage.get(3, {})
    if third.get("independent_recheck"):
        process_notes.append("第三阶段独立核查了任务和历史执行，当时尚未取得静态结论。")
    if notes.get("scope"):
        remarks.append(notes["scope"])
    elif third.get("result", {}).get("limitations"):
        remarks.extend(third["result"]["limitations"])
    if row["manual_verdict"]:
        verdict = (f"人工结论为{LABEL[row['manual_verdict']]}，"
                   f"自动质检结论为{LABEL[row['automatic_quality']]}。")
    elif row["task_quality"] == "UNRATED":
        verdict = "质检过程未取得完整的有效结论，暂不评定任务质量。"
    elif row["task_quality"] == "SKIPPED":
        verdict = "本次尚未评定任务质量。"
    elif row["judgement_quality"] == "FAIL" and row["task_design_quality"] != "FAIL":
        verdict = "评分规则未通过质检。"
    elif row["task_design_quality"] == "FAIL" and row["judgement_quality"] != "FAIL":
        verdict = "任务设计未通过质检。"
    elif row["task_quality"] == "FAIL":
        verdict = "任务设计和评分规则均未通过质检。"
    elif row["task_quality"] == "UNCERTAIN":
        verdict = "现有证据不足以确认任务通过。"
    elif row["task_quality"] == CONSIDER:
        verdict = "建议先复查未覆盖的要求，再决定是否接受。"
    else:
        verdict = "任务通过质检。" if findings else "任务通过质检，未发现已确认的问题。"
    takeaway = notes.get("takeaway", "")
    if not takeaway and findings and findings[0]["confirmed"]:
        main = findings[0]
        title = main["title"].rstrip("。")
        takeaway = title + ("" if title.endswith(("？", "！", "?", "!")) else "。") + main["fix"]
    scale = by_stage.get(2, {}).get("result", {}).get("judgement", {}).get("design", {}).get("scale", {})
    unit_scores = (scale.get("full_test") == "EQ" and number(scale.get("full_value")) == 1
                   and number(scale.get("failure_value")) == 0)
    return dict(name=row["display_name"], intro=notes.get("intro") or row["description"],
                verdict=verdict, takeaway=takeaway, findings=findings,
                unit_scores=unit_scores, execution_labels=notes.get("execution_labels", {}),
                process_notes=process_notes, remarks=list(dict.fromkeys(remarks)))


def brief_markdown(row, brief):
    lines = ["## 综合质检结论", "", "**" + brief["verdict"] + "**", "",
             f"任务设计 {LABEL[row['task_design_quality']]}　·　评分规则 {LABEL[row['judgement_quality']]}", ""]
    if row["manual_verdict"]:
        lines += [f"人工标记时间　{row['manual_time']}", ""]
        if row["manual_reason"]:
            lines += ["**人工说明**　" + escape(row["manual_reason"]), ""]
        lines += ["以下为自动质检记录，人工标记只调整本题的综合结论。", ""]
    if brief.get("takeaway"):
        lines += [escape(brief["takeaway"]), ""]
    for i, f in enumerate(brief["findings"], 1):
        level = f["level"] + "问题" if f["confirmed"] else "待核实"
        lines += [f"### {i}. {escape(f['title'])} · {level}", ""]
        if f.get("cause"):
            lines += ["**原因**　" + escape(f["cause"]), ""]
        paired = f["group"] and f["check"]
        lines += [("**原因**　" if paired else "**影响**　") + escape(f["impact"]), ""]
        if f["check"]:
            lines += [("**影响**　" if paired else "**补充核对**　") + escape(f["check"]), ""]
        lines += ["**怎么改**　" + escape(f["fix"]), ""]
    if row["coverage_total"] is not None:
        counts = [("完整检查", row["coverage_full"]), ("部分检查", row["coverage_partial"]),
                  ("检查未生效", row["coverage_missing"]), ("未纳入评分", row["coverage_excluded"])]
        lines += ["## 评分覆盖情况", "", "　·　".join(f"{name} {n} 项" for name, n in counts if n), ""]
    if brief["process_notes"]:
        lines += ["## 质检过程记录", ""] + ["- " + escape(t) for t in brief["process_notes"]] + [""]
    if brief["remarks"]:
        lines += ["## 核查范围与限制", ""] + ["- " + escape(t) for t in brief["remarks"]] + [""]
    return lines + ["## 查看详细依据", ""]


def task_report(root, group, created, interim):
    jobs = list(reviews(root, group))
    by_stage = {j["stage"]: j for j in jobs}
    overview, static, runtime = [by_stage.get(i, {}).get("result", {}) for i in (1, 2, 3)]
    rows = group["inventory"]
    summary = overview.get("summary", "暂无简介" if by_stage[1]["status"] in ("error", "incomplete")
                           else by_stage[1].get("reason", "暂无简介"))
    issues = merged_issues(static, runtime)
    first_grade = ratings(static, group["gaps"], list(static_findings(static).values()))[2]
    task_grade, judge_grade, quality = ratings(static, group["gaps"], issues)
    if 2 not in by_stage or by_stage[2]["status"] == "pending":
        task_grade = judge_grade = quality = first_grade = "SKIPPED"
    elif by_stage[2]["status"] in ("error", "incomplete"):
        # Missing reviewer output carries no task verdict. Independently proven defects still count.
        if "task" not in static and task_grade != "FAIL":
            task_grade = "UNRATED"
        if "judgement" not in static and judge_grade != "FAIL":
            judge_grade = "UNRATED"
        if first_grade != "FAIL":
            first_grade = "UNRATED"
        if quality != "FAIL":
            quality = "UNRATED"
    judge = static.get("judgement")
    review = coverage_review(judge) if judge else {}
    stats = review.get("final", {})
    counts = Counter(f["severity"] for f in issues if f["confirmed"])
    row = {k: group[k] for k in ("task", "reviewer", "model_id", "harness", "reasoning_effort")}
    row.update(review_process="incomplete" if any(j["status"] in ("error", "incomplete") for j in jobs)
               else "corrected" if any(j.get("corrections") or j.get("excluded_count") for j in jobs) else "normal",
               workflow_version=VERSION, created=created, description=summary, display_name=task_name(group["task"]),
               deliverable=overview.get("deliverable"), executions=len(rows),
               trace_count=sum(r["readable"] for r in rows), task_quality=quality, static_quality=first_grade,
               task_design_quality=task_grade, judgement_quality=judge_grade,
               instruction_quality=static.get("task", {}).get("instruction_quality"),
               environment_quality=static.get("task", {}).get("environment_quality"),
               unconfirmed=sum(not f["confirmed"] for f in issues),
               report=group["path"] + "/report.md",
               recheck_status="manual" if judge_grade not in ("PASS", "SKIPPED", "UNRATED") else
                              review.get("recheck_status", "not_evaluated"),
               pending_rule_count=len(review.get("manual_rule_ids", [])))
    row["software"] = report_software(row | {"software": group.get("software")})
    row.update({k: counts[k] for k in SEVERITIES})
    row.update({"coverage_" + k: stats.get(k) for k in ("full", "partial", "missing", "total", "covered", "percent", "excluded")})
    row.update({f"stage{i}": by_stage.get(i, {}).get("status", "SKIPPED") for i in TITLES})
    decision, _, changes = decision_state(root, group, jobs, quality)
    row.update(decision)
    if interim:
        return row, issues, jobs

    brief = make_brief(root, jobs, row, issues, group["gaps"])
    row["primary_issue"] = next((f["title"] for f in brief["findings"] if f["confirmed"]), "")
    title = ["# 任务质检报告", "", "## 任务概览", "", "**" + escape(row["display_name"]) + "**", "",
             escape(brief["intro"]), ""]
    history = execution_table(rows) if rows else ["未提供历史执行。", ""]
    title += history
    headline = brief_markdown(row, brief)
    parts = {1: [escape(summary), ""], 2: [], 3: []}
    if overview:
        parts[1] += ["**交付**　" + escape(overview["deliverable"]), "",
                     "题面依据　" + markdown_evidence(overview["evidence"]), ""]
    parts[1] += history
    if 2 in by_stage:
        parts[2] = static_details(root, static, review, task_only=by_stage[2]["kind"] == "task_only")
        for part, names in (("task", ("task_specification", "reasonableness", "environment_matrix")),
                            ("judgement", ("judgement_design", "requirements", "scoring_analysis",
                                           "coverage_summary", "manual_review"))):
            if part in static:
                continue
            for name in names:
                if (root / (name + ".json")).exists():
                    write(root / (name + ".json"), dict(status=by_stage[2]["status"]))
            if part == "judgement" and (root / "coverage_matrix.csv").exists():
                export_csv(root / "coverage_matrix.csv", ["status"], [dict(status=by_stage[2]["status"])])
    if 3 in by_stage:
        third = by_stage[3]
        msg = third.get("reason", "")
        if third["status"] == "skipped":
            msg += "。采用静态质检结论。" if static else "。"
        elif third["status"] in ("error", "incomplete") and static:
            msg += "。保留已核验的静态结论。"
        parts[3] = ["## 结合历史执行复核任务", "", escape(runtime.get("summary", msg)), ""]
        if runtime:
            if third.get("independent_recheck"):
                parts[3] += ["复核时静态结论尚未通过校验。Agent 根据任务原件和历史执行独立核查，未逐项复核静态结论。", ""]
            parts[3] += [f"静态结论 {LABEL[first_grade]} → 自动复核结论 {LABEL[quality]}。"
                         f"本次纳入 {len(third['trials'])} 条执行。", "",
                         "执行依据　" + markdown_evidence(runtime["evidence"]), ""]
            for item in runtime["resolutions"]:
                parts[3] += [f"- 已排除 {item['static_id']}　" + escape(item["reason"]) +
                              "　" + markdown_evidence(item["evidence"])]
            parts[3] += ["- 复核范围　" + escape(v) for v in runtime["limitations"]] + [""]
    for job in jobs:
        s = job["stage"]
        job["report"] = job["path"] + ".md"
        status = LABEL[job["status"]]
        reason = job.get("reason")
        headline += [f"- [阶段 {s} · {TITLES[s]}]({job['report']})　{status}" +
                     ("　" + escape(reason) if reason else "")]
        if not parts[s]:
            parts[s] = [escape(reason or status), ""]
        detail = ["# " + TITLES[s], ""]
        if job["status"] in ("incomplete", "error") and parts[s][0] != escape(reason or status):
            detail += ["**质检过程**　" + escape(reason or status) + "。不计入任务问题。", ""]
        detail += parts[s]
        if s != 1:
            if s == 2:
                detail += render_issues(merged_issues(static, {}))
            else:
                detail += render_issues([f for f in issues if s in f["stages"]])
        (root / job["report"]).write_text("\n".join(detail), encoding="utf-8")
    front = title + headline + [""]
    full = front + ["## 证据附录", "", f"质检模型　{escape(row['model_id'])}　·　{escape(row['created'])}", ""]
    if any(j.get("revalidated_from") for j in jobs):
        full += ["本批次使用原始 Agent 回复和原始材料离线重新校验。原始引用及校正记录保存在 evidence.jsonl。", ""]
    full += parts[2] + parts[3] + render_issues(issues)
    if overview:
        full += ["**交付**　" + escape(overview["deliverable"]), "",
                 "题面依据　" + markdown_evidence(overview["evidence"]), ""]
    for r in rows:
        sources = "、".join(f"{k} = {v}" for k, v in r["score_sources"].items())
        full += ["- " + escape(f"{r['id']}　{r['trial']}　{r['trace'] or '无轨迹'}　{sources or '未提供得分'}")]
    (root / "overview.md").write_text("\n".join(front), encoding="utf-8")
    (root / "report.md").write_text("\n".join(full) + "\n", encoding="utf-8")
    write(root / "report.json", row | dict(reviews=jobs, issues=issues, inventory=rows, gaps=group["gaps"], brief=brief,
                                          manual_history=changes))
    return row, issues, jobs


def publish(run, plan, interim=False):
    summary, issues, trials = [], [], []
    states = Counter()
    for group in plan["groups"]:
        root = run / group["path"]
        root.mkdir(exist_ok=True)
        row, items, jobs = task_report(root, group, plan["created"], interim)
        summary.append(row)
        statuses = {j["path"]: j["status"] for j in jobs}
        write(root / "state.json", statuses)
        states.update(statuses.values())
        trials.extend(dict(r, task=row["task"]) for r in group["inventory"])
        issues.extend(dict(f, task=row["task"], evidence=evidence(f["evidence"]),
                           trials=" / ".join(f["trials"])) for f in items)
    index = ["# 全库任务质检报告", "", "## 任务与历史执行概览", "",
             "| 任务 | 简介 | 可读轨迹 | 任务本身 | Judgement | 综合结论 |",
             "| --- | --- | --- | --- | --- | --- |"]
    names = Counter(row["display_name"] for row in summary)
    labels = {r["task"]: r["display_name"] if names[r["display_name"]] == 1 else r["task"] for r in summary}
    for row in summary:
        verdict = LABEL[row["task_quality"]]
        if row["manual_verdict"]:
            verdict = f"人工{verdict}（自动{LABEL[row['automatic_quality']]}）"
        index.append(f"| [{escape(labels[row['task']])}]({quote(row['report'])}) | {escape(row['description'])} | "
                     f"{row['trace_count']} | {LABEL[row['task_design_quality']]} | {LABEL[row['judgement_quality']]} | "
                     f"{verdict} |")
    index += ["", "## 历史执行步数与得分", ""]
    display_trials = [t | dict(task=labels[t["task"]]) for t in trials]
    index += execution_table(display_trials, task=len(summary) > 1) if trials else ["未提供历史执行。", ""]
    (run / "overview.md").write_text("\n".join(index), encoding="utf-8")
    if interim:
        return
    full = run / "report.md"
    with full.open("w", encoding="utf-8") as out:
        out.write("\n".join(index))
        for row in summary:
            text = (run / row["report"]).read_text(encoding="utf-8")
            # The batch overview already includes every task description and execution.
            body = text.split("\n## 综合质检结论\n", 1)[1]
            text = "## " + escape(labels[row["task"]]) + " · 综合质检结论\n" + body
            for i in TITLES:
                text = text.replace(f"](stage{i}.md)", f"]({row['report'].rsplit('/', 1)[0]}/stage{i}.md)")
            out.write("\n---\n\n" + text)
    (run / "README.md").write_text("\n".join(index + ["[全库完整报告](report.md) · [任务汇总](summary.csv) · "
                                                       "[问题清单](issues.csv) · [历史执行](trajectories.csv)", ""]), encoding="utf-8")
    write(run / "manifest.json", dict(updated_at=now(), states=states))
    export_csv(run / "summary.csv", list(summary[0]), summary)
    export_csv(run / "issues.csv", "task id type severity confirmed description trials evidence impact recommendation".split(), issues)
    export_csv(run / "trajectories.csv", "task id trajectory_model model_name sample execution trace steps score score_conflict warning".split(), trials)
    write(run / "summary.json", summary)
    print(f"报告 {full}")
