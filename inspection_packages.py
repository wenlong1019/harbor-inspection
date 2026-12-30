"""Read-only discovery of Harbor packages. No package code is imported."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass, field

ARCHIVES = (".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")
SKIP = {".git", "__pycache__", "__MACOSX", ".venv", "node_modules"}
PROTECTED = {"solution", "solutions", "reference", "reference_data", "ground_truth", "references"}
JUDGE_DIRS = {"tests", "judgement", "judgment", "verifier", "rubric", "grader", "scoring", "judge"}
TRAJECTORIES = ("trajectory.json", "trajectory.jsonl", "trajectory-compact.json", "native-session.jsonl",
                "codex.jsonl", "claude-code.jsonl", "claude.jsonl", "codex.txt", "claude-code.txt")


def unpack(source, root, *, max_bytes=32 * 1024**3, max_entries=None):
    # Never call extractall. Only create new regular files inside the temp dir.
    remaining = min(shutil.disk_usage(root).free * 3 // 4, max_bytes)

    def checked(entries):
        for index, item in enumerate(entries, 1):
            if max_entries is not None and index > max_entries:
                raise ValueError("压缩包内文件数量超过限制")
            yield item

    def copy(name, size, stream):
        nonlocal remaining
        path = PurePosixPath(name.replace("\\", "/"))
        if path.is_absolute() or ".." in path.parts or not path.name or size < 0:
            raise ValueError(f"压缩包路径异常 {name!r}")
        if max_entries is not None and (len(path.parts) > 50 or len(name) > 1024):
            raise ValueError("压缩包路径过长")
        remaining -= size
        if remaining < 0:
            raise ValueError(f"解压空间不足或超过 {max_bytes // 1024**3} GiB")
        out = root / path
        out.parent.mkdir(parents=True, exist_ok=True)
        with stream, out.open("xb") as dest:
            shutil.copyfileobj(stream, dest)

    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as archive:
            for entry in checked(archive.infolist()):
                if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError(f"压缩包中包含符号链接 {entry.filename}")
                if not entry.is_dir():
                    copy(entry.filename, entry.file_size, archive.open(entry))
    else:
        with tarfile.open(source) as archive:
            for item in checked(archive):
                if item.isfile():
                    copy(item.name, item.size, archive.extractfile(item))
                elif not item.isdir():
                    raise ValueError(f"压缩包中包含非普通文件 {item.name}")


def walk(root, exclude=()):
    if root.is_symlink():
        return
    def fail(error):
        raise error
    for directory, dirs, files in os.walk(root, onerror=fail):
        path = Path(directory)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP
                         and d.lower() not in exclude and not (path / d).is_symlink())
        yield path, dirs, sorted(f for f in files if not f.startswith(".") and
                                 not (path / f).is_symlink() and (path / f).is_file())


def tree(path, exclude=PROTECTED):
    for folder, _, files in walk(path, exclude):
        for file in files:
            if Path(file).stem.lower() in PROTECTED or file.lower().endswith((".pem", ".key", ".pyc", ".env")):
                continue
            yield folder / file


def natural(path):
    return [int(s) if s.isdigit() else s for s in re.split(r"(\d+)", str(path))]


@dataclass
class Trial:
    model: str
    sample: str
    execution: str
    files: dict
    trace: str | None

    @property
    def name(self):
        return "/".join((self.model, self.sample, self.execution))


def native_trial_matches(sample, task_names):
    stem, separator, _ = sample.name.rpartition("__")
    if not separator or not stem:
        return False
    exact = stem in task_names

    # Harbor can shorten the directory prefix. A prefix alone cannot distinguish
    # tasks in shared jobs, so recover the full identity from the trial result.
    result = sample / "result.json"
    if result.is_symlink() or not result.is_file() or result.stat().st_size > 2**20:
        return exact
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return exact
    if not isinstance(data, dict):
        return exact
    task_id = data.get("task_id")
    if isinstance(task_id, dict) and isinstance(task_id.get("path"), str):
        name = PurePosixPath(task_id["path"]).name
        return name in task_names if name.startswith(stem) else exact
    name = data.get("task_name")
    return exact or (isinstance(name, str) and name in task_names and any(
        candidate.startswith(stem) for candidate in task_names
    ))


def find_trials(root, *, task_names=None):
    """One evidence set per actual execution. Prefer full ATIF over compact/native mirrors."""
    if not root.is_dir() or root.is_symlink():
        return
    for model in sorted(root.iterdir()):
        if model.is_symlink() or not model.is_dir() or model.name.startswith(".") or model.name == "live":
            continue
        for sample in sorted(model.iterdir(), key=natural):
            if sample.is_symlink() or not sample.is_dir() or sample.name.startswith("."):
                continue
            if task_names is not None and not native_trial_matches(sample, task_names):
                continue
            executions = sorted((d for d in sample.glob("execution-*") if d.is_dir() and not d.is_symlink()), key=natural)
            for execution in executions or [sample]:
                groups = {}
                files = list(tree(execution, PROTECTED | {"resume-history", "workspace-checkpoints"}))
                for p in files:
                    relative = p.relative_to(execution)
                    if set(relative.parts) & {"artifacts", "verifier", "workspace"} or p.name not in TRAJECTORIES:
                        continue
                    trial = p.parent.parent if p.parent.name == "agent" else p.parent
                    groups.setdefault(trial, []).append(p)
                # Only collapse a lone native mirror. Two distinct trial directories
                # must never share the execution's aggregate results.
                if execution in groups and len(groups) == 2:
                    child = next(p for p in groups if p != execution)
                    if not any(p.name in TRAJECTORIES[:2] for p in groups[child]):
                        groups[execution].extend(groups.pop(child))
                    elif not any(p.name in TRAJECTORIES[:2] for p in groups[execution]):
                        groups[child].extend(groups.pop(execution))
                multiple = len(groups) > 1
                owners = {}
                if multiple:
                    for f in files:
                        owners[f] = next((p for p in f.parents if p in groups), None)
                for trial, traces in (groups or {execution: []}).items():
                    trace = min(traces, key=lambda p: TRAJECTORIES.index(p.name), default=None)
                    code = execution.name if execution != sample else "execution-0001"
                    if multiple and trial != execution:
                        code += "/" + trial.relative_to(execution).as_posix()
                    materials = {}
                    for f in files:
                        if multiple and owners[f] != trial:
                            continue
                        rel = f.relative_to(execution)
                        if "artifacts" in rel.parts:
                            materials["trial/" + rel.as_posix()] = f
                            continue
                        if f.name in {"sample-result.json", "execution-result.json", "config.json"}:
                            continue
                        if multiple and f.parent == execution and f != trace:
                            continue
                        if "workspace" in rel.parts:
                            continue
                        if f == trace or f.name in {"result.json", "reward.txt", "reward.json", "agent-live.log", "trial.log"} or (
                            {"verifier", "agent"} & set(rel.parts)
                            and f.name != "trajectory-compact.json"
                        ):
                            materials["trial/" + rel.as_posix()] = f
                    # Aggregate sample reward can belong to a different execution.
                    if not multiple:
                        summaries = [execution / "execution-result.json"]
                        if len(executions) <= 1:
                            summaries.append(sample / "sample-result.json")
                        for p in summaries:
                            if p.is_file() and not p.is_symlink():
                                materials["trial/" + p.name] = p
                    key = "trial/" + trace.relative_to(execution).as_posix() if trace else None
                    if task_names is not None:
                        run = materials.get("trial/result.json")
                        if run and run.stat().st_size < 2**20:
                            try:
                                data = json.loads(run.read_text(encoding="utf-8-sig"))
                                recorded = data.get("task_name") if isinstance(data, dict) else None
                                if recorded and str(recorded).split("/")[-1] not in task_names:
                                    continue
                            except (ValueError, OSError, RecursionError):
                                pass
                    yield Trial(model.name, sample.name, code, materials, key)


@dataclass
class Task:
    name: str
    instructions: dict
    judgement: dict
    trials: list

    environment: dict = field(default_factory=dict)
    metadata_only: set = field(default_factory=set)

    def materials(self):
        return self.instructions | self.environment | self.judgement


def is_build_definition(path):
    return (path.name.lower() in {"dockerfile", "compose.yaml", "compose.yml", "docker-compose.yml",
                                  "docker-compose.yaml", "containerfile"} or path.name.startswith("Dockerfile."))


def build_context(directory, base, files, metadata_only):
    """Include build definitions, referenced dependencies and an inventory of input paths."""
    sources = []
    for path in tree(directory, PROTECTED | JUDGE_DIRS | {"traj", "evaluation", "artifacts", "secrets"}):
        if (path.name.lower() == "instruction.md" or
                re.search(r"(?i)(secret|credential|password|token|private.key|id_rsa|api.key|\.env\.)", path.name)):
            continue
        name = path.relative_to(base).as_posix()
        files[name] = path
        if is_build_definition(path):
            sources.append(path)
        else:
            metadata_only.add(name)
    # Do not inline arbitrary text inputs just because COPY includes a directory.
    while sources:
        source = sources.pop()
        with source.open("rb") as stream:
            content = stream.read(1024**2).decode("utf-8", errors="ignore")
        for name in list(metadata_only):
            path = files[name]
            if (directory not in path.parents or path.name not in content or
                    not (path.suffix.lower() in {".sh", ".bash", ".py", ".toml", ".lock", ".yml", ".yaml", ".cfg", ".ini"}
                         or path.name in {"package.json", "package-lock.json", "Pipfile", "Makefile"}
                         or path.name.startswith(("requirements", "constraints")))):
                continue
            metadata_only.remove(name)
            sources.append(path)


def task_steps(path):
    steps = path / "steps"
    if steps.is_dir() and not steps.is_symlink():
        yield from (p for p in sorted(steps.iterdir(), key=natural)
                    if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
                    and p.name.lower() not in PROTECTED | JUDGE_DIRS)


def load_task(path, name):
    instructions, judgement, environment, metadata_only = {}, {}, {}, set()
    for root in (path, *task_steps(path)):
        config = root / "task.toml"
        if config.is_file() and not config.is_symlink():
            environment[config.relative_to(path).as_posix()] = config
        directory = root / "environment"
        if directory.is_dir() and not directory.is_symlink():
            build_context(directory, path, environment, metadata_only)
    for f in sorted(tree(path, PROTECTED | {"traj", "environment", "evaluation", "artifacts"}), key=natural):
        rel = f.relative_to(path)
        # Multi-step tasks have a separate task root at steps/<step>/.
        local = rel
        if rel.parts[0] == "steps" and len(rel.parts) >= 3:
            local = Path(*rel.parts[1:]) if rel.parts[1].lower() in JUDGE_DIRS else Path(*rel.parts[2:])
        if local.as_posix() == "instruction.md":
            instructions[rel.as_posix()] = f
        elif (local.parts[0].lower() in JUDGE_DIRS or
              (len(local.parts) == 1 and f.stem.lower() in JUDGE_DIRS | {"test", "verify", "score"})):
            judgement[rel.as_posix()] = f
    # Exporters may store the human rubric next to task/ and traj/.
    if path.name == "task":
        for sibling in sorted(path.parent.iterdir()):
            if sibling.is_symlink() or sibling.stem.lower() not in JUDGE_DIRS:
                continue
            if sibling.is_file():
                judgement["package/" + sibling.name] = sibling
            elif sibling.is_dir():
                for f in tree(sibling):
                    judgement["package/" + f.relative_to(path.parent).as_posix()] = f
    trajectory_dir = path / "traj"
    if not trajectory_dir.is_dir() and path.name == "task":
        trajectory_dir = path.parent / "traj"
    judgement = {n: f for n, f in judgement.items() if f.name.lower() != "instruction.md"}
    trials = list(find_trials(trajectory_dir))
    jobs = path / "jobs"
    if not jobs.is_dir():
        jobs = path.parent / "jobs"
    if jobs.is_dir() and not jobs.is_symlink():
        names = {path.name} if path.name != "task" else {path.parent.name}
        config = environment.get("task.toml")
        if config and config.stat().st_size < 2**20:
            try:
                meta = tomllib.loads(config.read_text(encoding="utf-8-sig")).get("task")
                if isinstance(meta, dict) and isinstance(meta.get("name"), str):
                    names.add(meta["name"])
                    names.add(meta["name"].split("/")[-1])
            except (OSError, ValueError, RecursionError):
                pass
        known = {t.name for t in trials}
        native = find_trials(jobs, task_names=names)
        trials.extend(t for t in native if t.name not in known)
    return Task(name, instructions, judgement, trials, environment, metadata_only)


def is_container_archive(path):
    """Recognize OCI and Docker save archives without extracting image layers."""
    try:
        with tarfile.open(path) as archive:
            members = {member.name.removeprefix("./"): member for member in archive}
            if {"oci-layout", "index.json"} <= members.keys():
                return any(name.startswith("blobs/") for name in members)
            manifest = members.get("manifest.json")
            if manifest is None or not manifest.isfile() or manifest.size > 2**20:
                return False
            with archive.extractfile(manifest) as stream:
                images = json.load(stream)
            return isinstance(images, list) and bool(images) and all(
                isinstance(image, dict) and isinstance(image.get("Config"), str)
                and image["Config"] in members and isinstance(image.get("Layers"), list)
                for image in images
            )
    except (tarfile.TarError, OSError, ValueError, RecursionError):
        return False


def discover(roots, stack, *, archive_limits=None, include_incomplete=False):
    tasks = {}

    def scan(root, prefix="", archives=True):
        for path, dirs, files in walk(root, {"traj", "evaluation", "artifacts"}):
            # Job artifacts and Docker image layers are evidence, never nested task packages.
            if "jobs" in dirs and any((path / d / "task.toml").is_file() for d in dirs):
                dirs[:] = [d for d in dirs if d not in {"jobs", "images"}]
            candidate = "task.toml" in files or (path.name == "task" and "instruction.md" in files)
            if include_incomplete and not candidate:
                # Report incomplete siblings in uploads without making them runnable CLI tasks.
                markers = {"environment", "steps"} | JUDGE_DIRS
                candidate = ("instruction.md" in files or
                             (path.name == "task" and (not dirs or bool(markers.intersection(dirs)))) or
                             ("traj" in dirs and "task" not in dirs) or
                             ("environment" in dirs and bool(JUDGE_DIRS.intersection(dirs))))
            if candidate:
                dirs.clear()
                rel = path.relative_to(root).as_posix()
                name = (prefix if rel == "." else prefix + "::" + rel) if prefix else (
                    (path.parent.name + "/task" if path.name == "task" else path.name) if rel == "." else rel)
                if name in tasks:
                    raise ValueError(f"任务 ID 重复 {name}，请指定共同父目录")
                tasks[name] = load_task(path, name)
                continue
            is_image_archive_dir = (
                path.name in {"solve", "judge"} and path.parent.name == "images"
                and (path.parent / "SHA256SUMS").is_file()
            )
            if archives and not is_image_archive_dir:
                for f in files:
                    if f.lower().endswith(ARCHIVES):
                        if "images" in path.parts and is_container_archive(path / f):
                            continue
                        rel_archive = (path / f).relative_to(root).as_posix()
                        archive(path / f, f"{prefix}::{rel_archive}" if prefix else rel_archive)

    def archive(source, name):
        dest = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="inspection-")))
        unpack(source, dest, **(archive_limits or {}))
        scan(dest, name, False)

    unique = list(dict.fromkeys(Path(r).resolve() for r in roots))
    for index, root in enumerate(unique, 1):
        prefix = root.name if len(unique) > 1 else ""
        if sum(other.name == root.name for other in unique) > 1:
            prefix = f"{index}-{root.name}"
        if root.is_file():
            archive(root, prefix or root.name)
        elif root.is_dir():
            scan(root, prefix)
        else:
            raise ValueError(f"找不到输入 {root}")
    if not tasks:
        raise ValueError("未发现 Harbor 任务，请指定包含 task.toml 的任务目录或压缩包")
    return tasks


def fingerprint(files, cache):
    hashes = {}
    for name, path in files.items():
        if path not in cache:
            with path.open("rb") as fh:
                cache[path] = hashlib.file_digest(fh, "sha256").hexdigest()
        hashes[name] = cache[path]
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
