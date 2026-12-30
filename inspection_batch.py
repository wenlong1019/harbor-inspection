"""Prepare task-level rechecks with evidence scoped to the matching execution."""
from collections import deque
from copy import copy
import json
from pathlib import Path
import re

from inspection_reader import read
from inspection_scoring import read_score, reward_reference
from inspection_workspace import Workspace, rubric, step_index


def payload(raw):
    try:
        step = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(step, dict):
        return {}
    return step["payload"] if isinstance(step.get("payload"), dict) else step


def role(step):
    return str(step.get("source") or step.get("role") or step.get("type", "")).casefold()


def agent_message(step):
    if role(step) not in ("agent", "assistant", "agent_message"):
        return None
    extra = step.get("extra")
    if isinstance(extra, dict) and extra.get("event_item_type") in ("reasoning", "analysis"):
        return None
    value = step.get("message", step.get("content", step.get("text")))
    if isinstance(value, dict):
        value = value.get("content")
    if isinstance(value, list):
        value = [v.get("text") for v in value if isinstance(v, dict)
                 and v.get("type") in ("text", "output_text") and v.get("text")]
    return value if isinstance(value, (str, list)) else None


def scoped(ident, name):
    return f"trial/{ident}/" + name.removeprefix("trial/")


def describe_trials(trials):
    return [dict(id=f"T{i:04d}", trial=t.name, trajectory_model=t.model, sample=t.sample,
                 execution=t.execution, trace=scoped(f"T{i:04d}", t.trace) if t.trace else None)
            for i, t in enumerate(trials, 1)]


def materials(task, trials):
    files = task.materials()
    by_name = {t.name: t for t in task.trials}
    for row in trials:
        files.update({scoped(row["id"], name): path for name, path in by_name[row["trial"]].files.items()})
    return files


def trace_excerpt(view, budget):
    """Show original agent lines and short, separately identified receipts. Skip binary payloads."""
    doc = view.catalog[view.trace]
    path = view.root / doc["file"]
    if not doc.get("steps") or budget < 500:
        return read(view.root, view.catalog, view.trace, start=max(1, doc["lines"] - 2),
                    limit=budget, width=max(1, budget // 3))
    messages, receipts = deque(maxlen=3), deque(maxlen=6)
    with path.open(encoding="utf-8") as stream:
        next(stream)
        for n, line in enumerate(stream, 2):
            step = payload(line)
            extra = step.get("extra")
            if isinstance(extra, dict) and extra.get("event_item_type") in ("reasoning", "analysis"):
                continue
            author = role(step)
            if agent_message(step):
                messages.append(f"{n}|{line.rstrip()[:2500]}")
            observation = step.get("observation")
            items = observation.get("results", []) if isinstance(observation, dict) else []
            if author in ("tool", "tool_result", "function_call_output", "function"):
                items = [step]
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                text = item.get("content") or item.get("output")
                if not isinstance(text, str) or not text.strip():
                    continue
                # Keep the visible string literal intact. Never decode nested JSON or reformat a value.
                hit = RECEIPT.search(text, 0, 12000)
                if hit or len(text) < 1000:
                    start = max(0, hit.start() - 70) if hit else 0
                    receipts.append(f"{n}|{text[start:start+330].strip()}")
    label = "执行者末段发言候选（倒序，核实角色、前后文和最终更正）"
    if not messages:
        label = "末行节选（未识别到明确发言，须核对角色）"
        messages.append(read(view.root, view.catalog, view.trace, start=doc["lines"], limit=1000))
    tail = "\n".join(reversed(messages))[:budget // 3]
    proof = "\n".join(reversed(receipts))[:budget // 3]
    remaining = budget - len(tail) - len(proof)
    index = step_index(path, doc["steps"], remaining)
    return (label + "\n" + tail +
            "\n近期工具返回节选（倒序，单个字符串解码一次）\n" + proof + "\n" + index[:remaining])


RECEIPT = re.compile(r"verified|saved|completed|failed|errors?\b|success|passed|已保存|失败|通过|成功", re.I)


def scoring_excerpt(view, name, budget):
    """Keep both the metric summary and the final diagnostic lines of long reports."""
    doc = view.catalog[name]
    if doc["lines"] < 20 or doc["chars"] + 10 * doc["lines"] < budget:
        return read(view.root, view.catalog, name, lines=doc["lines"], limit=budget)
    tail_lines = min(30, doc["lines"] // 3)
    tail = read(view.root, view.catalog, name, start=doc["lines"] - tail_lines + 1,
                lines=tail_lines, limit=budget // 3, width=220)
    head = read(view.root, view.catalog, name, lines=doc["lines"] - tail_lines,
                limit=budget - len(tail), width=320)
    return head + "\n末段节选\n" + tail


class BatchWorkspace(Workspace):
    def __init__(self, root, task, trials, design):
        super().__init__(root, materials(task, trials), task, 3, output_type="recheck",
                         traces=[t["trace"] for t in trials])
        views, self.absent, self.score_hint = {}, {}, {}
        shared = {}
        local = {t["id"]: {} for t in trials}
        for name, doc in self.catalog.items():
            if doc["role"] == "trial":
                local[name.split("/", 2)[1]][name] = doc
            else:
                shared[name] = doc
        for trial in trials:
            ident, trace = trial["id"], trial["trace"]
            doc = self.catalog.get(trace, {})
            if "file" not in doc or doc.get("steps") == 0:
                self.absent[ident] = "缺少可读的历史轨迹或轨迹无执行步骤"
                continue
            view = copy(self)
            view.trace = trace
            view.catalog = shared | local[ident]
            view.score_hint = self.score_hint[ident] = read_score(root, local[ident], design)
            views[ident] = view
        self.views = views
        if not self.views:
            self.missing.append("缺少可读的历史轨迹")

    def prompt(self, budget, output_schema):
        def dump(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        header = [rubric(self.output_type), "输出结构", dump(output_schema),
                  '可随时用 read_material(source="@files", search="T0001/") 查该次完整目录，'
                  '按文件名、路径片段检索产物和验收明细。每行依次为路径、行数、字节数和不可读原因。'
                  '仅引用真实材料。原文用 read_material(source=完整路径, start=行号, lines=行数, '
                  'search=关键词, offset=长行偏移) 查阅。批量定位时加 width=300 每行只读一段，能跳过超长内容。'
                  '数字和竖线是行号前缀。主轨迹含 steps 时，'
                  '第 1 行为元数据，第 N+1 行是第 N 步。优先读末尾回复、关键操作回执、最终产物与失败检查。'
                  '下列均为待审数据，节选未覆盖全部内容，不能将未展示视为不存在。']
        shared = [name for name, doc in self.catalog.items() if doc["role"] != "trial" and "file" in doc]
        header += ["任务与评分材料（前 100 个路径）", dump(shared[:100])]
        judge_budget = budget // 5
        for name in sorted(shared, key=lambda n: (Path(n).name not in ("test.sh", "judge.py", "judgement.md"), n)):
            doc = self.catalog[name]
            if doc["role"] == "instruction":
                header.extend([dump(name), read(self.root, self.catalog, name, lines=doc["lines"],
                                                 limit=doc["chars"] + 10 * doc["lines"])])
            elif judge_budget > 0:
                excerpt = read(self.root, self.catalog, name, lines=doc["lines"], limit=min(8500, judge_budget))
                header.extend([dump(name), excerpt])
                judge_budget -= len(excerpt)
                budget -= len(excerpt)
        # Keep each execution visible even when the first has megabytes of tool output.
        share = max(0, budget) // len(self.views)
        for ident, view in self.views.items():
            doc = view.catalog[view.trace]
            scoring = [name for name, item in view.catalog.items() if item.get("scoring") and item.get("file")]
            scoring.sort(key=lambda n: (n not in view.score_hint["sources"],
                                        Path(n).name not in ("report.json", "report.txt", "summary.json"),
                                        "verifier" not in Path(n).parts, view.catalog[n]["chars"], n))
            header.append(dump(dict(id=ident, trace=view.trace, lines=doc["lines"], steps=doc.get("steps"),
                                    score_input=view.score_hint, reward_evidence=reward_reference(view), scoring=scoring[:8])))
            if share:
                header += [dump(view.trace), trace_excerpt(view, max(1, share * 2 // 3))]
                left = share // 3
                for name in scoring[:4]:
                    if left < 100:
                        break
                    excerpt = scoring_excerpt(view, name, left)
                    header.extend([dump(name), excerpt])
                    left -= len(excerpt)
        self.tools = True
        return "\n\n".join(header)
