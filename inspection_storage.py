"""One task directory, one writer per batch, synchronous commits on the event loop."""
from datetime import datetime, timezone
import hashlib
import json
import re

def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def task_folder(name):
    label = name.split("::")[-1].removesuffix("/task").split("/")[-1]
    label = re.sub(r"[^\w.-]+", "_", label).strip("_.-")[:48] or "task"
    return label + "-" + hashlib.sha256(name.encode()).hexdigest()[:12]


def records(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("检查记录格式错误")
    return data


def append_evidence(root, job, **fields):
    payload = dict(time=now(), unit=job["path"], digest=job["digest"], **fields)
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
    with (root / "evidence.jsonl").open("a+b") as stream:
        if stream.tell():
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        offset = stream.tell()
        stream.write(line)
    return dict(offset=offset, sha256=hashlib.sha256(line).hexdigest())


def response_record(root, job, pointer, *, allow_rejected=False):
    with (root / "evidence.jsonl").open("rb") as stream:
        stream.seek(pointer["offset"])
        line = stream.readline()
    data = json.loads(line)
    if (hashlib.sha256(line).hexdigest() != pointer["sha256"] or data["unit"] != job["path"]
            or data["digest"] != job["digest"] or (data["error"] is not None and not allow_rejected)
            or not isinstance(data["response"], str)):
        raise ValueError("原始回复与审核单元不匹配")
    return data


def progress(root, job, status):
    path = root / "state.json"
    try:
        states = records(path)
    except (FileNotFoundError, ValueError):
        states = {}
    states[job["path"]] = status
    write(path, states)
