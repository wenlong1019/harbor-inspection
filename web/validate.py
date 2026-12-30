"""Inspect uploaded materials locally, without importing or running package code."""
from contextlib import ExitStack
import json
from pathlib import Path
import resource
import sys
import tarfile
import zipfile

from inspection_packages import discover
from inspection_inventory import check_task


def scan(source):
    with ExitStack() as stack:
        tasks = discover([source], stack, include_incomplete=True, archive_limits={
            "max_bytes": 4 * 1024**3, "max_entries": 50000,
        })
        if len(tasks) > 500:
            raise ValueError("单个压缩包最多支持 500 个任务")
        return [check_task(t) for t in tasks.values()]


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    try:
        print(json.dumps(scan(Path(sys.argv[1])), ensure_ascii=False))
    except ValueError as exc:
        message = str(exc)[:250]
        if message.startswith("未发现 Harbor 任务"):
            message = "未识别到 Harbor 任务。请在 <任务名>/task/ 中放入 task.toml（TOML）、instruction.md（UTF-8 Markdown）和 environment/Dockerfile，再压缩上传。"
        print(json.dumps({"error": message}))
        sys.exit(1)
    except (tarfile.TarError, zipfile.BadZipFile, RuntimeError, OSError, EOFError):
        print(json.dumps({"error": "无法读取压缩包，请检查格式、文件完整性及是否加密"}))
        sys.exit(1)
