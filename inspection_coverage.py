"""Stage 2B. Derive a verdict from the validated requirement table, never a rounded ratio."""
from collections import Counter
import re

CONSIDER = "CONSIDER_ACCEPTANCE"


def coverage_stats(rows):
    if not rows:
        raise ValueError("2B 缺少可核验要求，不能计算覆盖率")
    counts = Counter(r["coverage"] for r in rows)
    total = len(rows) - counts["NOT_ASSESSED"]
    covered = counts["FULL"] + counts["PARTIAL"]
    if not total:
        verdict = "UNCERTAIN"
    elif covered == total:
        verdict = "PASS"
    elif 100 * covered >= 75 * total:
        verdict = CONSIDER
    else:
        verdict = "FAIL"
    return dict(total=total, full=counts["FULL"], partial=counts["PARTIAL"], missing=counts["MISSING"],
                covered=covered, percent=100 * covered / total if total else None, verdict=verdict,
                requirement_total=len(rows), excluded=counts["NOT_ASSESSED"])


def coverage_review(result):
    rows = result["requirements"]
    stats = coverage_stats(rows)
    manual = [j["id"] for j in result["rules"] if j["basis"] != "EXPLICIT"]
    return dict(final=stats, manual_rule_ids=manual,
                excluded_ids=[r["id"] for r in rows if r["coverage"] == "NOT_ASSESSED"],
                recheck_status="manual" if stats["verdict"] != "PASS" or manual else "not_required")


def grade_alignment(result):
    stats = coverage_stats(result["requirements"])
    summary = re.sub(r"^\s*(?:PASS|FAIL|UNCERTAIN|CONSIDER_ACCEPTANCE)\s*[:：]\s*", "", result["summary"])
    return result | dict(verdict=stats["verdict"], summary=summary or coverage_line(stats))


def coverage_rate(stats):
    if not stats["total"]:
        return "无可统计要求"
    percent = f"{stats['percent']:.4f}".rstrip("0").rstrip(".")
    return f"{stats['covered']}/{stats['total']}（{percent}%）"


def coverage_line(stats):
    if not stats["total"]:
        return "无可统计要求，覆盖率不适用 · 待核实"
    label = {"PASS": "通过", CONSIDER: "考虑接受", "FAIL": "不通过"}[stats["verdict"]]
    return (f"至少部分覆盖 {coverage_rate(stats)} · 完整 {stats['full']} · "
            f"部分 {stats['partial']} · 未覆盖 {stats['missing']} · {label}")
