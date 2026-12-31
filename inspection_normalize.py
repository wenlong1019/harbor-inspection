"""Deterministic, auditable handling of reviewer output. Never call a reviewer here."""
from copy import deepcopy
from itertools import islice
import json
from pathlib import Path
import re

from inspection_validator import check_shape, evidence_groups, schema
from inspection_workspace import citation_problems, quoted_in_step


class CitationErrors(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("\n".join(f"{path}: {reason}" for path, ref, reason in errors))


def citations(result):
    groups = list(evidence_groups(result))
    if "design" in result:
        groups.extend(("result.design" + path[6:], row)
                      for path, row in evidence_groups(result["design"]) if path != "result")
    for path, row in groups:
        for i, ref in enumerate(row.get("evidence", [])):
            yield f"{path}.evidence[{i}]", row, ref


def escaped(text):
    return json.dumps(text, ensure_ascii=False)[1:-1]


def literal_lines(name, raw):
    """Recognize complete lines whose presentation was omitted, never join fragments."""
    if Path(name).name == "instruction.md":
        line = raw.removeprefix("- ")
        plain = re.sub(r"\*\*([^*]+)\*\*|\x60([^\x60]+)\x60", lambda m: m[1] or m[2], line)
        return {raw, line, plain}
    if Path(name).name in {"Dockerfile", "Containerfile"}:
        # A sequence of quoted numeric config assignments, with no code or comments.
        match = re.fullmatch(r"""[ \t]*(['"])([A-Za-z_]\w* = [0-9]+)\1,""", raw)
        if match:
            return {raw, match[2]}
    return {raw}


def displayed(name, text):
    """Return displayed characters and their offsets in the source line."""
    offsets = range(len(text))
    if Path(name).name == "instruction.md":
        if text.startswith("- "):
            offsets = offsets[2:]
        for pattern in (r"\*\*([^*]+)\*\*", r"\x60([^\x60]+)\x60"):
            visible = "".join(text[i] for i in offsets)
            keep = []
            start = 0
            for m in re.finditer(pattern, visible):
                keep.extend(offsets[start:m.start()])
                keep.extend(offsets[m.start(1):m.end(1)])
                start = m.end()
            keep.extend(offsets[start:])
            offsets = keep
    return "".join(text[i] for i in offsets), offsets


def restored_fragment(ref, fixed):
    quote = ref["quote"]
    if ("\n" in quote or "\n" in fixed["quote"] or len(quote.strip()) < 10
            or not ref["start"] <= fixed["start"] == fixed["end"] <= ref["end"]):
        return False
    original = displayed(ref["source"], fixed["quote"])[0].strip(" \t")
    return len(original) >= 10 and original == displayed(ref["source"], quote)[0].strip(" \t")


def restore_fragment(path, ref):
    """Recover one continuous span, ignoring outer whitespace or paired Markdown marks."""
    name = ref["source"]
    if "\n" in ref["quote"] or len(ref["quote"]) > 32000:
        return
    needle = displayed(name, ref["quote"])[0].strip(" \t")
    if len(needle) < 10:
        return
    hit = None
    with path.open(encoding="utf-8") as stream:
        for n, raw in enumerate(islice(stream, ref["start"] - 1, ref["end"]), ref["start"]):
            if len(raw) > 32000:
                return
            line = raw.rstrip("\n")
            plain, offsets = displayed(name, line)
            pos = plain.find(needle)
            if pos < 0:
                continue
            if hit or plain.find(needle, pos + 1) >= 0:
                return
            left = offsets[pos - 1] + 1 if pos else 0
            right = offsets[pos + len(needle)] if pos + len(needle) < len(offsets) else len(line)
            span = line[left:right]
            if needle == plain.strip(" \t"):
                span = line
            hit = ref | dict(start=n, end=n, quote=span)
            if not restored_fragment(ref, hit):
                return
    return hit


def restored_lines(ref, fixed):
    if not ref["start"] <= fixed["start"] <= fixed["end"] <= ref["end"]:
        return False
    lines = fixed["quote"].split("\n")
    quotes = ref["quote"].split("\n")
    return (len(lines) == len(quotes) == fixed["end"] - fixed["start"] + 1
            and fixed["quote"] != ref["quote"]
            and all(b in literal_lines(ref["source"], a) for a, b in zip(lines, quotes)))


def restore_range(path, ref):
    """Accept only a unique, contiguous sequence of complete lines inside the cited range."""
    count = ref["quote"].count("\n") + 1
    if count > ref["end"] - ref["start"] + 1:
        return
    with path.open(encoding="utf-8") as stream:
        lines = [line.removesuffix("\n") for line in islice(stream, ref["start"] - 1, ref["end"])]
    first = ref["quote"].split("\n", 1)[0]
    hit = None
    for offset in range(len(lines) - count + 1):
        if first not in literal_lines(ref["source"], lines[offset]):
            continue
        start = ref["start"] + offset
        candidate = ref | dict(start=start, end=start + count - 1, quote="\n".join(lines[offset:offset + count]))
        if restored_lines(ref, candidate):
            if hit is not None:
                return
            hit = candidate
    return hit


def adjacent_metric(path, ref):
    """Only adjacent, complete numeric fields of a verifier JSON object may disambiguate a citation."""
    line = ref["start"]
    if ref["end"] != line or not re.fullmatch(r'"[^"\\]+":\s*-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?,?', ref["quote"]):
        return
    with path.open(encoding="utf-8") as stream:
        nearby = dict(enumerate(islice(stream, max(0, line - 2), line + 1), max(1, line - 1)))
    current = nearby[line].rstrip()
    if not re.fullmatch(r'\s*"[^"\\]+":\s*-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?,?', current):
        return
    indent = current[:len(current) - len(current.lstrip())]
    matches = [n for n, text in nearby.items() if text.rstrip() == indent + ref["quote"]]
    if len(matches) == 1:
        return ref | dict(start=matches[0], end=matches[0])


def locate(ws, ref, allow_move):
    """Only exact text in this source. No whitespace folding, joins or approximate search."""
    name, quote = ref["source"], ref["quote"]
    doc = ws.catalog.get(name, {})
    if citation_problems(ws.output_type, name, doc, ref["start"], ref["end"]):
        return
    if name in ws.trace_names and escaped(quote) != quote and ref["start"] == ref["end"]:
        candidate = ref | dict(quote=escaped(quote))
        try:
            ws.verify([candidate])
            return candidate
        except ValueError:
            pass
    if not allow_move or len(quote.strip()) < 10 or not re.search(r'[^\W\d_]', quote):
        return
    path = ws.root / doc["file"]
    if doc.get("scoring") and name.endswith(".json") and "verifier" in Path(name).parts:
        if fixed := adjacent_metric(path, ref):
            return fixed
    if ((doc["role"] == "instruction" and Path(name).name == "instruction.md") or
            (doc["role"] == "environment" and Path(name).name in {"Dockerfile", "Containerfile"})):
        if fixed := restore_range(path, ref):
            return fixed
    if doc["role"] in ("instruction", "environment", "judgement") and not name.endswith(".toml"):
        if fixed := restore_fragment(path, ref):
            return fixed
    if "\n" in quote:
        if name in ws.trace_names:
            return
        text = path.read_text(encoding="utf-8")
        pos = text.find(quote)
        if pos < 0 or text.find(quote, pos + 1) >= 0:
            return
        line = text.count("\n", 0, pos) + 1
        return ref | dict(start=line, end=line + quote.count("\n"))
    hit = None
    with path.open(encoding="utf-8") as stream:
        for line, raw in enumerate(stream, 1):
            if quote in raw or (name in ws.trace_names and quoted_in_step(quote, raw)):
                if hit is not None or raw.count(quote) > 1:
                    return
                hit = line
    if hit is not None:
        return ref | dict(start=hit, end=hit)


def sort_ids(result):
    if "design" not in result:
        return []
    sorted_fields = []
    for key, rows, prefix in (("design.rules", result["design"]["rules"], "J"),
                              ("rules", result["rules"], "J"), ("requirements", result["requirements"], "R")):
        ids = [v["id"] for v in rows]
        target = [f"{prefix}{i+1}" for i in range(len(rows))]
        if ids != target and set(ids) == set(target):
            rows.sort(key=lambda v: int(v["id"][1:]))
            sorted_fields.append(key)
    return sorted_fields


def link_rule_evidence(result, ws, recorded):
    """Reuse citations from the same J number when its mapping only cited the instruction."""
    linked = []
    design = {r["id"]: r["evidence"] for r in result["design"]["rules"]}
    for rule in result["rules"]:
        refs, ident = rule["evidence"], rule["id"]
        if not refs or not design.get(ident):
            continue
        if ws is None:
            if ident not in recorded.get("linked_rules", []):
                continue
        elif not all(ws.catalog[r["source"]]["role"] == "instruction" for r in refs):
            continue
        refs.extend(deepcopy(r) for r in design[ident] if r not in refs)
        linked.append(ident)
    return linked


def normalize(raw, kind, *, ws=None, recorded=None):
    """Generate a journal during review, or replay that same hash-bound journal offline."""
    check_shape(raw, schema(kind))
    result, journal = deepcopy(raw), {}
    edits = {}
    errors = []
    for path, row, ref in citations(result):
        if ws is None:
            if path not in recorded.get("citations", {}):
                continue
            fixed = recorded["citations"][path]["after"]
            same_lines = (fixed["start"], fixed["end"]) == (ref["start"], ref["end"])
            if (fixed["source"] != ref["source"] or
                    not (fixed["quote"] == ref["quote"] or
                         same_lines and fixed["quote"] == escaped(ref["quote"]) or
                         restored_lines(ref, fixed) or restored_fragment(ref, fixed))):
                raise ValueError("引文修正更换了原文或来源")
        else:
            try:
                ws.verify([ref])
                continue
            except ValueError as exc:
                movable = ref["source"] not in ws.trace_names
                fixed = locate(ws, ref, movable)
                if not fixed:
                    errors.append((kind + path[6:], ref, str(exc)))
                    continue
                try:
                    ws.verify([fixed])
                except ValueError:
                    errors.append((kind + path[6:], ref, str(exc)))
                    continue
        edits[path] = dict(before=ref.copy(), after=fixed)
        ref.update(fixed)
    if errors:
        raise CitationErrors(errors)
    if edits:
        journal["citations"] = edits
    if ordered := sort_ids(result):
        journal["ordered"] = ordered
    if kind == "judgement" and (linked := link_rule_evidence(result, ws, recorded)):
        journal["linked_rules"] = linked
    if recorded is not None and journal != recorded:
        raise ValueError("本地校验记录与原始回复不一致")
    return result, journal
