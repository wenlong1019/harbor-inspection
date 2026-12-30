"""Compile the compact field definitions to strict JSON Schema and check reviewer output."""
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
from inspection_coverage import grade_alignment
from inspection_scoring import TASK_CAUSES, check_scale

ROOT = Path(__file__).resolve().parent / "schemas"


def compile_field(field):
    if isinstance(field, dict):
        return dict(type="object", properties={k: compile_field(v) for k, v in field.items()},
                    required=list(field), additionalProperties=False)
    if isinstance(field, list):
        return dict(type="array", items=compile_field(field[0]))
    if field == "evidence":
        return compile_field(dict(source="text", start="int", end="int", quote="text"))
    if "|" in field:
        return dict(type="string", enum=field.split("|"))
    return dict(type={"text": "string", "int": "integer", "bool": "boolean"}[field])


@lru_cache
def schema(stage):
    if stage in ("overview", "recheck"):
        return compile_field(json.loads((ROOT / f"{stage}.json").read_text(encoding="utf-8")))
    if stage in ("static", "task_only"):
        parts = {"task": deepcopy(schema("task"))}
        parts["task"]["properties"]["findings"]["items"]["properties"]["type"] = compile_field(
            "|".join(sorted(TASK_CAUSES - {"JUDGEMENT_DEFECT"})))
        if stage == "static":
            parts["judgement"] = deepcopy(schema("judgement"))
            parts["judgement"]["properties"]["findings"]["items"]["properties"]["type"] = dict(
                type="string", enum=["JUDGEMENT_DEFECT"])
        return dict(type="object", required=list(parts), properties=parts, additionalProperties=False)
    if stage not in ("task", "judgement"):
        raise ValueError(f"未知审核结构 {stage}")
    fields = json.loads((ROOT / "common.json").read_text(encoding="utf-8"))
    if stage == "judgement":
        fields["design"] = json.loads((ROOT / "design.json").read_text(encoding="utf-8"))
    fields.update(json.loads((ROOT / f"{stage}.json").read_text(encoding="utf-8")))
    return compile_field(fields)


def check_shape(value, spec, name="result"):
    kind = spec["type"]
    if type(value) is not {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}[kind]:
        raise ValueError(f"{name} 应为 {kind}")
    if kind == "object":
        missing = spec["properties"].keys() - value.keys()
        extra = value.keys() - spec["properties"].keys()
        if missing or extra:
            raise ValueError(f"{name} 字段不匹配，缺少 {sorted(missing)}，多余 {sorted(extra)}")
        for k, sub in spec["properties"].items():
            check_shape(value[k], sub, name + "." + k)
    if kind == "array":
        for i, v in enumerate(value):
            check_shape(v, spec["items"], f"{name}[{i}]")
    if kind == "string" and (not value.strip() or ("enum" in spec and value not in spec["enum"])):
        raise ValueError(f"{name} 取值无效")


def mapping_error(result):
    known = {row["id"] for row in result["rules"]}
    errors = []
    for row in result["requirements"]:
        ids = row["rule_ids"]
        if (row["coverage"] == "NOT_ASSESSED") != (not ids):
            errors.append(f"{row['id']} 只有 NOT_ASSESSED 时 rule_ids 为空，检查未生效的 MISSING 须关联 J")
        if len(ids) != len(set(ids)) or not set(ids) <= known:
            errors.append(f"{row['id']} 评分 ID 重复或不存在 {ids}，可用编号 {sorted(known)}")
    return "。".join(errors)


def evidence_groups(result):
    yield "result", result
    for key, value in result.items():
        if isinstance(value, list):
            for i, row in enumerate(value):
                if isinstance(row, dict) and "evidence" in row:
                    yield f"result.{key}[{i}]", row
        elif isinstance(value, dict) and "evidence" in value:
            yield f"result.{key}", value


def categories(result, stage, key):
    expected = set(schema(stage)["properties"][key]["items"]["properties"]["category"]["enum"])
    actual = [r["category"] for r in result[key]]
    if set(actual) != expected or (key != "environment" and len(actual) != len(expected)):
        raise ValueError(f"{key} 类别重复或缺失 {sorted(expected - set(actual))}")


def validate_design(r, ws):
    if not r["flow"] or (not r["rules"] and not r["limitations"]):
        raise ValueError("须写明流程和实际规则，确实无规则时说明缺口")
    check_scale(r["scale"])
    ws.verify(r["evidence"], "judgement")
    for i, row in enumerate(r["rules"], 1):
        if row["id"] != f"J{i}":
            raise ValueError("评分规则须按 J1、J2…连续编号")
        ws.verify(row["evidence"], "judgement")


def validate_spec(r, ws):
    for key in ("requirements", "reasonableness", "environment"):
        categories(r, "task", key)
    quality = [r["instruction_quality"], r["environment_quality"]]
    if r["verdict"] != next(x for x in ("FAIL", "UNCERTAIN", "PASS") if x in quality):
        raise ValueError("verdict 须取题面与环境中较差的结论")
    if any(f["type"] not in TASK_CAUSES - {"JUDGEMENT_DEFECT"} for f in r["findings"]):
        raise ValueError("题面或环境问题须用阶段列出的原因代码")
    for row in r["requirements"]:
        if row["status"] in {"COMPLETE", "CONFLICT"}:
            ws.verify(row["evidence"], "instruction")
    for row in r["reasonableness"]:
        if row["status"] in ("OK", "DEFECT"):
            ws.verify(row["evidence"], "instruction")
    for row in r["environment"]:
        if row["status"] in ("SUPPORTED", "PARTIALLY_SUPPORTED"):
            ws.verify(row["evidence"], "environment")
    has_build = any(
        (Path(name).name.lower() in ("dockerfile", "containerfile", "compose.yaml", "compose.yml",
                                    "docker-compose.yml", "docker-compose.yaml")
         or Path(name).name.startswith("Dockerfile.")) and doc.get("file")
        for name, doc in ws.catalog.items() if doc["role"] == "environment")
    if not has_build and r["environment_quality"] == "PASS":
        external = any(Path(ref["source"]).name == "task.toml" and "docker_image" in ref["quote"]
                       for row in r["environment"] for ref in row["evidence"])
        if not external:
            raise ValueError("缺少可读的 Dockerfile 或等价镜像定义，环境不能通过")
    if r["environment_quality"] == "PASS" and not any(
            row["status"] in ("SUPPORTED", "PARTIALLY_SUPPORTED") for row in r["environment"]):
        raise ValueError("环境通过须有可核验的配置证据")
    defects = {"CONFLICT", "MISSING", "DEFECT", "UNSUPPORTED"}
    if any(row["status"] in defects for k in ("requirements", "reasonableness", "environment")
           for row in r[k]) and not r["findings"]:
        raise ValueError("须在 findings 中列出缺项或冲突")


def validate_alignment(r, ws):
    categories(r, "judgement", "mechanism")
    for row in r["requirements"]:
        ws.verify(row["evidence"], "instruction")
        if row["coverage"] == "MISSING":
            ws.verify(row["evidence"], "judgement")
    for row in r["rules"]:
        ws.verify(row["evidence"], "judgement")
    ids = [row["id"] for row in r["rules"]]
    if not ws.design or sorted(ids) != sorted(j["id"] for j in ws.design["rules"]):
        raise ValueError(f"rules 必须逐项且仅复用评分设计中的 J 编号，收到 {ids}")
    if not r["requirements"] or any(row["id"] != f"R{i}" for i, row in enumerate(r["requirements"], 1)):
        raise ValueError("题面要求须从 R1 开始连续编号")
    if mismatch := mapping_error(r):
        raise ValueError(mismatch)
    links = {j for row in r["requirements"] for j in row["rule_ids"]}
    if any(row["basis"] == "EXPLICIT" and row["id"] not in links for row in r["rules"]):
        raise ValueError("EXPLICIT 规则需要映射到题面")
    for row in r["mechanism"]:
        if row["status"] in ("OK", "DEFECT"):
            ws.verify(row["evidence"], "judgement")
    if any(f["type"] != "JUDGEMENT_DEFECT" for f in r["findings"]):
        raise ValueError("评分偏差用 JUDGEMENT_DEFECT")
    statuses = {row["coverage"] for row in r["requirements"]}
    defect = any(row["status"] == "DEFECT" for row in r["mechanism"])
    if ("MISSING" in statuses or defect) and not r["findings"]:
        raise ValueError("检查未生效或明确的机制缺陷须报告问题")
    if r["findings"] and not defect and not statuses.intersection({"MISSING", "PARTIAL"}):
        raise ValueError("仅题面要求和题面未明示的评分条件单列，独立的评分缺陷须在机制核对中标明")


def validate(result, ws):
    check_shape(result, schema(ws.output_type))
    if ws.output_type == "judgement":
        design = result["design"]
        validate_design(design, ws)
        ws.design = design
    for _, row in evidence_groups(result):
        if row.get("evidence"):
            ws.verify(row["evidence"])
    verdict, issues = result["verdict"], result["findings"]
    for issue in issues:
        ws.verify(issue["evidence"])
    if ws.output_type == "judgement":
        validate_alignment(result, ws)
        return grade_alignment(result)
    severe = any(f["confirmed"] and f["severity"] != "Minor" for f in issues)
    if (verdict == "FAIL") != severe:
        raise ValueError("FAIL 须与已确认的 Critical 或 Major 一致")
    if verdict == "UNCERTAIN" and not result["limitations"]:
        raise ValueError("UNCERTAIN 必须指出无法核验的内容")
    if verdict == "PASS" and any(not f["confirmed"] for f in issues):
        raise ValueError("尚有未决疑点，不能判定 PASS")
    validate_spec(result, ws)
    return result
