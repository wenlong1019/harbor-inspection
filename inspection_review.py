"""The three independent evidence boundaries for task-centred inspection."""
from copy import copy
import json
from pathlib import Path

from inspection_batch import BatchWorkspace
from inspection_coverage import grade_alignment
from inspection_normalize import normalize
from inspection_validator import check_shape, schema, validate
from inspection_workspace import Workspace


def static_findings(result):
    return {f"{prefix}{i}": f for part, prefix in (("task", "A"), ("judgement", "B"))
            for i, f in enumerate(result.get(part, {}).get("findings", []), 1)}


def validate_recheck(result, ws):
    ws.verify(result["evidence"], "trial")
    known = static_findings(ws.static)
    updated = set()
    for key in ("resolutions", "findings"):
        for row in result[key]:
            ident = row["static_id"]
            if ident != "NEW":
                if ident not in known or ident in updated:
                    raise ValueError("复核引用未知或重复的静态问题编号 " + ident)
                updated.add(ident)
            if key == "resolutions":
                if ident == "NEW" or known[ident]["confirmed"]:
                    raise ValueError("仅可排除有直接反证的未确认静态问题")
                kind = known[ident]["type"]
            else:
                kind = row["type"]
                if ident != "NEW" and known[ident]["type"] != kind:
                    raise ValueError("复核问题类型与静态编号不符")
            refs = row["evidence"]
            ws.verify(refs, "trial")
            task_roles = {ws.catalog[r["source"]]["role"] for r in refs} - {"trial"}
            if not task_roles or (kind == "JUDGEMENT_DEFECT" and "judgement" not in task_roles):
                raise ValueError("任务问题必须同时引用任务侧根因，评分问题须引用评分规则")
            by_trial = {}
            for r in refs:
                name = r["source"]
                doc = ws.catalog[name]
                if doc["role"] != "trial":
                    continue
                trial_id = name.split("/", 2)[1]
                view = ws.views[trial_id]
                facts = by_trial.setdefault(trial_id, set())
                if doc.get("scoring"):
                    facts.add("score")
                if (view.cites_execution(r) or "artifacts" in Path(name).parts
                        or doc.get("scoring") and Path(name).name not in
                        {"reward.txt", "reward.json", "result.json", "execution-result.json", "sample-result.json"}):
                    facts.add("event")
            if not any("event" in facts for facts in by_trial.values()):
                raise ValueError("须引实际执行、产物或验收明细，不能仅依据分数或题面回显")
            if kind == "JUDGEMENT_DEFECT" and (key == "resolutions" or row["confirmed"]):
                if not any({"event", "score"} <= facts for facts in by_trial.values()):
                    raise ValueError("确认评分缺陷或排除疑点需有同次执行的交付与验收依据")


def process(raw, kind, *, ws=None, recorded=None):
    """Replay exactly the same normalization and coverage calculation offline."""
    check_shape(raw, schema(kind))
    journal = {}
    if kind in ("static", "task_only"):
        result = {}
        for part in ("task", "judgement"):
            if part not in raw:
                continue
            view = copy(ws) if ws else None
            if view:
                view.output_type = part
                roles = {"instruction", "environment" if part == "task" else "judgement"}
                view.catalog = {n: d for n, d in ws.catalog.items() if d["role"] in roles}
            notes = recorded.get(part, {}) if recorded is not None else None
            value, edits = normalize(raw[part], part, ws=view, recorded=notes)
            if edits:
                journal[part] = edits
            if view:
                value = validate(value, view)
                if part == "judgement":
                    for issue in value["findings"]:
                        view.verify(issue["evidence"], "judgement")
            elif part == "judgement":
                value = grade_alignment(value)
            result[part] = value
    else:
        result, edits = normalize(raw, kind, ws=ws, recorded=recorded.get(kind, {}) if recorded is not None else None)
        if edits:
            journal[kind] = edits
        if ws:
            if kind == "overview":
                ws.verify(result["evidence"], "instruction")
            else:
                validate_recheck(result, ws)
    if recorded is not None and journal != recorded:
        raise ValueError("本地校验记录与原始回复不一致")
    return result, journal


class TaskReview:
    def validate_response(self, raw):
        result, self.normalizations = process(raw, self.output_type, ws=self)
        return result


class TaskWorkspace(TaskReview, Workspace):
    def __init__(self, root, task, job, group):
        overview = job["stage"] == 1
        files = task.instructions if overview else task.materials()
        super().__init__(root, files, task, job["stage"], output_type=job["kind"])
        if overview:
            self.context = "本题执行统计（只读）\n" + json.dumps(
                [{k: r[k] for k in ("id", "trial", "model_name", "steps", "score", "score_conflict", "warning")}
                 for r in group["inventory"]], ensure_ascii=False)
        else:
            self.context = "静态材料预检线索（请核实原件）\n" + json.dumps(group["gaps"], ensure_ascii=False)

    def prompt(self, budget, output_schema):
        return super().prompt(budget, output_schema) + "\n\n" + self.context


class RecheckWorkspace(TaskReview, BatchWorkspace):
    def __init__(self, root, task, job, static):
        design = static.get("judgement", {}).get("design")
        super().__init__(root, task, job["trials"], design)
        self.static = static

    def prompt(self, budget, output_schema):
        context = dict(issues=static_findings(self.static))
        for part, data in self.static.items():
            context[part] = {k: data[k] for k in ("summary", "limitations", "verdict")}
        if judge := self.static.get("judgement"):
            context["judgement"].update(
                full_condition=judge["design"]["full_condition"],
                requirements=[{k: r[k] for k in ("id", "description", "coverage", "rule_ids")}
                              for r in judge["requirements"]],
                checks=[{k: j[k] for k in ("id", "description", "threshold", "weight")}
                        for j in judge["design"]["rules"]],
                concerns=[r for r in judge["mechanism"] if r["status"] in ("DEFECT", "UNVERIFIED")])
        if not self.static:
            context["notice"] = "静态质检无有效结果。依据原始材料独立核查，新增问题用 NEW。"
        return super().prompt(budget, output_schema) + "\n\n阶段 2 记录（仅供定位）\n" + json.dumps(
            context, ensure_ascii=False, separators=(",", ":"))
