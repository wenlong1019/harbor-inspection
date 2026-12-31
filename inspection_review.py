"""The three independent evidence boundaries for task-centred inspection."""
from copy import copy, deepcopy
import json
from pathlib import Path

from inspection_batch import BatchWorkspace
from inspection_coverage import grade_alignment
from inspection_normalize import CitationErrors, citations, normalize
from inspection_reader import read
from inspection_validator import check_shape, schema, validate
from inspection_workspace import Workspace, allowed, citation_problems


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
            if kind == "INSTRUCTION_DEFECT" and "instruction" not in task_roles:
                raise ValueError("判断题面与执行有出入必须同时引用题面和执行记录")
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


def missing_character(quote, nearby):
    """Diagnostic only. An exact one-character omission never authorizes an edit."""
    if len(quote) < 10 or "\n" in quote:
        return
    for line in nearby.splitlines():
        number, _, text = line.partition("|")
        offset = text.find(quote[:8])
        if not number.isdecimal() or offset < 0:
            continue
        candidate = text[offset:offset + len(quote) + 1]
        for index, (actual, submitted) in enumerate(zip(candidate, quote)):
            if actual != submitted:
                if candidate[index + 1:] == quote[index:]:
                    return f"L{number} 引文第 {index + 1} 字符前疑似漏掉 {actual!r}"
                break


def citation_feedback(ws, errors):
    details = []
    remaining = 12000
    for path, ref, reason in errors:
        name, a, b = ref["source"], ref["start"], ref["end"]
        part = path.split(".", 1)[0]
        doc = ws.catalog.get(name)
        problems = citation_problems(part, name, doc, a, b)
        readable = doc and doc.get("file")
        item = dict(path=path, source=name, start=a, end=b, reason=problems or [reason])
        if not readable or not allowed(part, name, doc):
            item["allowed_examples"] = [n for n, d in ws.catalog.items()
                                        if d.get("file") and allowed(part, n, d)][:20]
        if readable and remaining > 0:
            # Both ends matter for wide ranges. Do not include entire logs or traces.
            starts = [max(1, min(a, doc["lines"]) - 2)]
            if abs(b - a) > 2:
                starts.append(max(1, min(b, doc["lines"]) - 2))
            nearby = "\n".join(read(ws.root, ws.catalog, name, start=i, lines=5, width=400)
                               for i in starts)
            item["original"] = nearby[:remaining]
            remaining -= len(item["original"])
            if not problems:
                if hint := missing_character(ref["quote"], item["original"]):
                    item["difference"] = hint
                elif "\n" in ref["quote"]:
                    item["hint"] = "逐行核对换行、空行和缩进。可拆成多条独立的单行证据。"
                else:
                    item["hint"] = "从指定行复制能支持判断的短片段，核对数字、参数和标点。"
                    if "[行内节选]" in item["original"]:
                        item["hint"] += "长行请用 read_material 不设 width 读取，必要时按 offset 续读。"
        details.append(item)
    return details


def process(raw, kind, *, ws=None, recorded=None, retained=None):
    """Replay exactly the same normalization and coverage calculation offline."""
    if retained is None:
        check_shape(raw, schema(kind))
    else:
        if kind != "static" or retained not in (["task"], ["judgement"]):
            raise ValueError("无效的静态质检栏目")
        raw = {part: raw[part] for part in retained}
        for part in retained:
            check_shape(raw[part], schema(kind)["properties"][part])
    journal = {}
    if kind in ("static", "task_only"):
        result = {}
        errors = []
        views = {}
        for part in ("task", "judgement"):
            if part not in raw:
                continue
            view = copy(ws) if ws else None
            if view:
                view.output_type = part
                # Keep the full catalog so verify can distinguish forbidden and absent sources.
                views[part] = view
            notes = recorded.get(part, {}) if recorded is not None else None
            try:
                result[part], edits = normalize(raw[part], part, ws=view, recorded=notes)
            except CitationErrors as exc:
                errors.extend(exc.errors)
                continue
            if edits:
                journal[part] = edits
        if errors:
            raise CitationErrors(errors)
        for part, value in result.items():
            if view := views.get(part):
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


def without_supplementary(raw, kind, paths):
    """Only discard redundant references. Never edit a finding or a resolution."""
    value = deepcopy(raw)
    parts = value.items() if kind in ("static", "task_only") else [(kind, value)]
    removed = []
    for part, data in parts:
        for path, row, ref in list(citations(data)):
            key = part + path[6:]
            if key not in paths or path.startswith(("result.findings[", "result.resolutions[")):
                continue
            if len(row["evidence"]) > 1:
                row["evidence"].remove(ref)
                removed.append(key)
    if sorted(removed) != sorted(paths):
        raise ValueError("不能移除必要证据")
    return value


def recover_output(raw, ws, exc):
    """After model retries, keep only results passing the original business checks."""
    kind = ws.output_type
    if isinstance(exc, CitationErrors):
        paths = [path for path, _, _ in exc.errors]
        try:
            clean = without_supplementary(raw, kind, paths)
            result, notes = process(clean, kind, ws=ws)
        except ValueError:
            pass
        else:
            ws.normalizations = notes
            ws.excluded = paths
            return result
    if kind == "static" and isinstance(raw, dict):
        for part in ("task", "judgement"):
            if part not in raw:
                continue
            try:
                result, notes = process(raw, kind, ws=ws, retained=[part])
            except CitationErrors as part_error:
                paths = [path for path, _, _ in part_error.errors]
                try:
                    clean = without_supplementary({part: raw[part]}, kind, paths)
                    result, notes = process(clean, kind, ws=ws, retained=[part])
                except ValueError:
                    continue
                ws.excluded = paths
            except ValueError:
                continue
            ws.normalizations = notes
            ws.retained = [part]
            return result
    ws.retained = []
    return {}


class TaskReview:
    def prompt(self, budget, output_schema):
        prompt = super().prompt(budget, output_schema)
        if self.stage == 1:
            return prompt
        scope = ("task 仅引题面和环境（含 task.toml），不得引测试或评分源码。"
                 "judgement 仅引评分材料、题面和根目录 task.toml。后者只能佐证，不能替代题面或评分实现。"
                 if self.stage == 2 else
                 "复核仅引当前任务材料和本阶段 trial 路径。任务根因与执行证据分别列出，评分规则须引评分实现。")
        return ("提交前逐条核对真实行号，1 <= start <= end。quote 逐字符复制连续原文，"
                "保留空格、标点和末尾符号，禁止改写或拼接。" + scope + "\n" + prompt)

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
        if len(self.static) == 1:
            context["notice"] = "仅提供已核验的静态栏目。其余部分请独立检查，不得据此判断任务存在缺陷。"
        if not self.static:
            context["notice"] = "静态质检无有效结果。依据原始材料独立核查，新增问题用 NEW。"
        return super().prompt(budget, output_schema) + "\n\n阶段 2 记录（仅供定位）\n" + json.dumps(
            context, ensure_ascii=False, separators=(",", ":"))
