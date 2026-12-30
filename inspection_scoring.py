"""Read only the current verifier's score and compare the design's explicit scale."""
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

TASK_CAUSES = {"INSTRUCTION_DEFECT", "INPUT_DEFECT", "ENVIRONMENT_DEFECT", "TOOL_DEFECT",
               "RESOURCE_LIMIT", "JUDGEMENT_DEFECT"}


def number(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def check_scale(scale):
    full, zero = number(scale["full_value"]), number(scale["failure_value"])
    op = scale["full_test"]
    if ((op in ("EQ", "GE", "LE")) != (full is not None) or
            any(number(scale[k]) is None and scale[k] != "UNKNOWN" for k in ("full_value", "failure_value"))):
        raise ValueError("数值满分条件须给出有效 full_value，其余未知数值用 UNKNOWN")
    if full is not None and zero is not None and (
            full == zero or op == "GE" and zero > full or op == "LE" and zero < full):
        raise ValueError("满分与失败分值冲突")


def read_score(root, catalog, design):
    """Prefer a unique verifier output. Leave composite and conflicting scores for review."""
    candidates = {}
    for name, doc in catalog.items():
        path = Path(name)
        if not (doc.get("scoring") and doc.get("file") and path.name in ("reward.json", "reward.txt")):
            continue
        if doc["bytes"] > 1024**2:
            continue
        raw = (root / doc["file"]).read_text(encoding="utf-8").strip()
        try:
            data = json.loads(raw, parse_float=Decimal) if path.suffix == ".json" else raw
        except ValueError:
            continue
        value = number(data.get("reward") if isinstance(data, dict) else data)
        if value is not None:
            candidates[name] = value
    direct = {k: v for k, v in candidates.items() if "verifier" in Path(k).parts}
    scores = direct or candidates
    hint = dict(sources={k: str(v) for k, v in scores.items()}, branch="REVIEW")
    if not design or len(set(scores.values())) != 1:
        return hint
    value = next(iter(scores.values()))
    scale = design["scale"]
    full, zero = number(scale["full_value"]), number(scale["failure_value"])
    op = scale["full_test"]
    if full is not None and op in ("EQ", "GE", "LE"):
        passed = {"EQ": value == full, "GE": value >= full, "LE": value <= full}[op]
        hint["branch"] = "FULL_PASS" if passed else "NON_FULL"
        if not passed and zero is not None:
            if value == zero:
                hint["branch"] = "FAILED"
            elif min(zero, full) < value < max(zero, full):
                hint["branch"] = "PARTIAL_PASS"
    return hint


def reward_reference(ws):
    """Return an exact line only for one unambiguous, directly readable reward."""
    sources = ws.score_hint["sources"]
    if len(sources) != 1:
        return None
    name, value = next(iter(sources.items()))
    matches = []
    with (ws.root / ws.catalog[name]["file"]).open(encoding="utf-8") as stream:
        for n, line in enumerate(stream, 1):
            quote = line.strip()
            if (quote == value or quote.replace(" ", "") == '"reward":' + value
                    or quote.replace(" ", "") == '{"reward":' + value + '}'):
                matches.append(dict(source=name, quote=quote, start=n, end=n))
    return matches[0] if len(matches) == 1 else None
