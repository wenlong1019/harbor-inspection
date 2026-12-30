"""Human verdicts are scoped to the reviewed evidence of one task in one batch."""
import hashlib
import json

from inspection_storage import records

VERDICTS = ("PASS", "FAIL", "UNCERTAIN", "CONSIDER_ACCEPTANCE")
HISTORY = "manual_decisions.json"


def fingerprint(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def decision_state(root, group, jobs, automatic):
    path = root / HISTORY
    if path.is_symlink():
        raise ValueError("人工记录路径无效")
    history = records(path)["events"] if path.exists() else []
    # Rebuilding the same report preserves the decision. New reviews invalidate it.
    basis = fingerprint([group["task"], automatic, [
        [j["path"], j["digest"], j["status"], j.get("evidence", {}).get("sha256")] for j in jobs
    ]])
    last = history[-1] if history else {}
    active = last.get("basis") == basis and last.get("verdict") in VERDICTS
    fields = dict(automatic_quality=automatic, task_quality=last["verdict"] if active else automatic,
                  manual_verdict=last["verdict"] if active else None,
                  manual_reason=last["reason"] if active else None, manual_time=last["time"] if active else None,
                  decision_version=fingerprint([basis, len(history), last]))
    return fields, basis, history
