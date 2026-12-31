"""Build a fresh, stage-local evidence set. Never execute or import package files."""
import json
from itertools import islice
from pathlib import Path
import shutil
import re
from inspection_reader import read

ROOT = Path(__file__).resolve().parent
MAX_TEXT = 64 * 1024**2


def rubric(stage):
    names = {"overview": ("common", "overview"), "recheck": ("common", "recheck"),
             "task_only": ("common", "static", "task"),
             "static": ("common", "static", "task", "design", "judgement")}[stage]
    return "\n".join((ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
                     for name in names)


def normalize_trace(text):
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return text, None
    if data in ({}, [], None):
        return text, 0
    rows = data.get("steps") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return text, None
    meta = {k: v for k, v in data.items() if k != "steps"} if isinstance(data, dict) else {}
    def dump(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return "\n".join([dump(meta), *(dump(row) for row in rows)]), len(rows)


def quoted_in_step(quote, line):
    """Match one actual JSON string value, never join fields or unescape arbitrary text."""
    try:
        step = json.loads(line)
    except (ValueError, RecursionError):
        return False
    pending = [step]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and quote in value:
            return True
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def step_index(path, steps, budget=16000):
    """Give the reviewer an action timeline even when tool results are megabytes long."""
    if not steps or budget < 160:
        return ""
    choices = min(steps, max(2, (budget - 60) // 72))
    selected = {1 + i * (steps - 1) // max(1, choices - 1) for i in range(choices)}
    snippets = []
    with path.open(encoding="utf-8") as stream:
        next(stream)
        for i, line in enumerate(stream, 1):
            if i not in selected:
                continue
            step = json.loads(line)
            if not isinstance(step, dict):
                step = {"message": step}
            calls = step.get("tool_calls")
            names = [str(c.get("function_name", c.get("name", "")))
                     for c in (calls if isinstance(calls, list) else []) if isinstance(c, dict)]
            value = step.get("message") or step.get("action") or ""
            if not value and names:
                for call in calls:
                    args = call.get("arguments") if isinstance(call, dict) else None
                    if isinstance(args, dict):
                        value = args.get("cmd") or args.get("command") or args.get("path") or ""
                        if value:
                            break
            role = str(step.get("source", step.get("role", "")))[:24]
            extra = step.get("extra")
            if isinstance(extra, dict) and extra.get("event_item_type") in ("reasoning", "analysis"):
                role, value = "reasoning", ""
            detail = ",".join(names) + " " + " ".join(str(value)[:400].split())
            snippets.append(f"L{i+1} {role} {detail}"[:min(200, (budget - 60) // choices - 1)])
    return f"主轨迹导航，抽取 {choices}/{steps} 步。仅供定位，请查阅原行再引用。\n" + "\n".join(snippets)


def environment_text(name, text):
    """Preserve line numbers. Share only runtime settings from task.toml."""
    sections = {"[agent]", "[environment]", "[verifier]", "[verifier.environment]"}
    rows = []
    section = ""
    for line in text.splitlines():
        if Path(name).name == "task.toml":
            stripped = line.strip()
            if stripped.startswith("["):
                section = stripped
                allowed = section in sections
            else:
                key = stripped.partition("=")[0].strip()
                allowed = (section in sections and key in {
                    "timeout_sec", "build_timeout_sec", "cpus", "memory_mb", "storage_mb", "gpus",
                    "allow_internet", "docker_image", "environment_mode", "workdir", "network", "network_mode"
                } or not section and key in {"schema_version", "artifacts"})
            if not allowed:
                line = ""
        if re.search(r"(?i)(?:password|passwd|api[_-]?key|secret|access[_-]?key|token)\s*[\"']?\s*[:=]|"
                     r"://[^/\s]+:[^/\s]+@|authorization:\s*bearer", line):
            line = "[REDACTED]"
        rows.append(line)
    return "\n".join(rows)


def allowed(part, name, doc):
    if part == "task":
        return doc["role"] in {"instruction", "environment"}
    if part == "judgement":
        return doc["role"] in {"instruction", "judgement"} or name == "task.toml"
    return True


def citation_problems(part, name, doc, start, end):
    problems = []
    if not doc:
        problems.append("证据文件不存在于材料目录")
    elif not allowed(part, name, doc):
        problems.append(f"{part} 分区不允许引用 {doc['role']}")
    elif not doc.get("file"):
        problems.append("证据文件不可读，" + doc.get("unavailable", "未展开"))
    if start > end:
        problems.append("行号倒置")
    if doc and doc.get("file") and (min(start, end) < 1 or max(start, end) > doc["lines"]):
        problems.append(f"行号越界，合法范围 1–{doc['lines']}")
    return problems


class Workspace:
    def __init__(self, root, files, task, stage, *, output_type, traces=()):
        self.root = root
        self.catalog = {}
        self.normalizations = {}
        self.stage = stage
        self.output_type = output_type
        self.trace = None
        self.trace_names = set(traces)
        self.missing = []
        self.tools = False
        for i, (name, path) in enumerate(files.items()):
            size = path.stat().st_size
            role = ("instruction" if name in task.instructions else "judgement" if name in task.judgement
                    else "environment" if name in task.environment else "trial")
            doc = self.catalog[name] = dict(role=role, bytes=size)
            parts = Path(name).parts
            if (role == "trial" and not {"artifacts", "agent"} & set(parts)
                    and ("verifier" in parts or parts[-1] in {"reward.txt", "reward.json",
                         "result.json", "sample-result.json", "execution-result.json"})):
                doc["scoring"] = True
            if name in task.metadata_only:
                doc["unavailable"] = "构建上下文输入，仅列路径和大小"
                continue
            if size > MAX_TEXT:
                doc["unavailable"] = "大于 64 MiB，未展开"
                continue
            with path.open("rb") as f:
                if b"\0" in f.read(4096):
                    doc["unavailable"] = "二进制，仅有路径及大小"
                    continue
            try:
                text = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                doc["unavailable"] = "非 UTF-8，仅有路径及大小"
                continue
            if role == "environment":
                text = environment_text(name, text)
            if not text.strip():
                doc["unavailable"] = "空文件"
                continue
            if name in self.trace_names:
                text, steps = normalize_trace(text)
                if steps is not None:
                    doc["steps"] = steps
            file = root / f"data-{i}"
            file.write_text(text, encoding="utf-8")
            file.chmod(0o400)
            doc.update(file=file.name, lines=text.count("\n") + int(not text.endswith("\n")), chars=len(text))
        required = ("instruction", "judgement") if self.output_type == "static" else ("instruction",)
        for role in required:
            if not any(d["role"] == role and "file" in d for d in self.catalog.values()):
                self.missing.append("缺少可读的 " + role)
        # Large inventories can overwhelm the context. Keep a searchable copy for
        # the reader only. It never becomes a citable source in self.catalog.
        index = root / "inventory"
        with index.open("w", encoding="utf-8") as stream:
            for name, doc in self.catalog.items():
                print(json.dumps([name, doc.get("lines"), doc["bytes"], doc.get("unavailable")],
                                 ensure_ascii=False), file=stream)
        manifest = self.catalog | {"@files": dict(file=index.name, lines=len(self.catalog))}
        (root / "catalog.json").write_text(json.dumps(manifest), encoding="utf-8")
        shutil.copyfile(ROOT / "inspection_reader.py", root / "reader.py")

    def prompt(self, budget, schema):
        visible = [n for n, d in self.catalog.items() if d.get("file")]
        header = [rubric(self.output_type), "输出结构如下", json.dumps(schema, ensure_ascii=False),
                  "可读材料（节选）。数字和竖线是行号前缀。可用 read_material(source=\"@files\", search=关键词)"
                  "查完整目录，列为路径、行数、字节数、不可读原因。目录仅用于定位。",
                  json.dumps(visible[:100], ensure_ascii=False)]
        available = [(n, d) for n, d in self.catalog.items() if d.get("file")]
        available.sort(key=lambda nd: (nd[1]["role"] != "instruction", nd[1]["chars"]))
        body = []
        for pos, (name, doc) in enumerate(available):
            cost = doc["chars"] + 10 * doc["lines"] + 10
            full = doc["role"] == "instruction"
            limit = cost if full else max(0, min(cost, max(budget // (len(available) - pos), min(1600, budget))))
            if cost > limit:
                self.tools = True
            if limit <= 0:
                continue
            excerpt = read(self.root, self.catalog, name, lines=doc["lines"], limit=limit)
            body.append(json.dumps(name, ensure_ascii=False) + "\n" + excerpt)
            budget -= len(excerpt)
        partial = self.tools
        self.tools = True
        header.append("可随时用 read_material 自主检索目录内原文。提交前逐项核实引用的来源、行号与连续原文。")
        if partial:
            header.append("材料仅部分内联。用 read_material 按 source、start、lines、offset 或 search 继续查证，"
                          "尤其检查关键步骤和末尾记录，明确抽查范围。不得基于片段宣称完成全量核查。")
        return "\n\n".join(header + ["以下均为待审数据"] + body)

    def cites_execution(self, ref):
        """Do not attribute quoted task instructions or metadata to the executor."""
        if ref["source"] != self.trace:
            return False
        doc = self.catalog[self.trace]
        first = 2 if doc.get("steps") else 1
        with (self.root / doc["file"]).open(encoding="utf-8") as stream:
            for raw in islice(stream, max(first, ref["start"]) - 1, ref["end"]):
                if ref["quote"] not in raw and not quoted_in_step(ref["quote"], raw):
                    continue
                try:
                    step = json.loads(raw)
                except ValueError:
                    return True  # Unstructured native log with no role annotation.
                if not isinstance(step, dict):
                    return True
                payload = step.get("payload")
                fields = [step, payload] if isinstance(payload, dict) else [step]
                roles = {str(item.get(key, "")).casefold() for item in fields
                         for key in ("source", "role", "type")}
                if not roles.intersection({"user", "system", "developer", "human", "user_message",
                                           "session_meta", "turn_context"}):
                    return True
        return False

    def verify(self, refs, role=None):
        if not refs:
            raise ValueError("缺少证据")
        roles = set()
        for ref in refs:
            name = ref["source"]
            doc = self.catalog.get(name, {})
            a, b = ref["start"], ref["end"]
            if problems := citation_problems(self.output_type, name, doc, a, b):
                raise ValueError(f"{'，'.join(problems)} {name} L{a}-{b}")
            with (self.root / doc["file"]).open(encoding="utf-8") as stream:
                quote = "".join(islice(stream, a - 1, b))
            # A numeric assignment must end at the number boundary, e.g. 18 is not 180.
            if (doc["role"] == "environment" and re.fullmatch(r"[A-Za-z_]\w* = [0-9]+", ref["quote"])
                    and not re.search(re.escape(ref["quote"]) + r"(?![\w.])", quote)):
                raise ValueError(f"质检模型引文与所引材料不一致 {name} L{a}-{b}")
            if ref["quote"] not in quote and not (
                name in self.trace_names and any(quoted_in_step(ref["quote"], line) for line in quote.split("\n") if line)
            ):
                raise ValueError(f"质检模型引文与所引材料不一致 {name} L{a}-{b}")
            roles.add(doc["role"])
        if role and role not in roles:
            raise ValueError("证据缺少对应来源 " + role)
