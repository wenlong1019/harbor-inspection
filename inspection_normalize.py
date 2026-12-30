"""Deterministic, auditable handling of reviewer output. Never call a reviewer here."""
from copy import deepcopy
from itertools import islice
import json
from pathlib import Path
import re

from inspection_validator import check_shape, evidence_groups, schema
from inspection_workspace import quoted_in_step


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
    if not doc.get("file") or not 1 <= ref["start"] <= ref["end"] <= doc["lines"]:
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
    for path, row, ref in citations(result):
        if ws is None:
            if path not in recorded.get("citations", {}):
                continue
            fixed = recorded["citations"][path]["after"]
            same_lines = (fixed["start"], fixed["end"]) == (ref["start"], ref["end"])
            if (fixed["source"] != ref["source"] or
                    not (fixed["quote"] == ref["quote"] or
                         same_lines and fixed["quote"] == escaped(ref["quote"]) or
                         restored_lines(ref, fixed))):
                raise ValueError("引文修正更换了原文或来源")
        else:
            try:
                ws.verify([ref])
                continue
            except ValueError:
                movable = ref["source"] not in ws.trace_names
                fixed = locate(ws, ref, movable)
                if not fixed:
                    raise
                ws.verify([fixed])
        edits[path] = dict(before=ref.copy(), after=fixed)
        ref.update(fixed)
    if edits:
        journal["citations"] = edits
    if ordered := sort_ids(result):
        journal["ordered"] = ordered
    if kind == "judgement" and (linked := link_rule_evidence(result, ws, recorded)):
        journal["linked_rules"] = linked
    if recorded is not None and journal != recorded:
        raise ValueError("本地校验记录与原始回复不一致")
    return result, journal
