"""The upload preflight uses the same discovery rules as a real web run."""
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from zipfile import ZipFile

from web.validate import scan


class PackageCheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.files = {
            "demo/task/task.toml": b'schema_version = "1.4"',
            "demo/task/instruction.md": b"Produce a file",
            "demo/task/environment/Dockerfile": b"FROM base",
            "demo/task/tests/test.sh": b"check_file",
            "demo/traj/model/001/execution-0001/h/trajectory.json": b'{"steps":[{"action":"write"}]}',
        }

    def check(self):
        archive = self.root / "sample.zip"
        with ZipFile(archive, "w") as z:
            for name, value in self.files.items():
                z.writestr(name, value)
        return scan(archive)

    def test_missing_by_stage_and_mixed_tasks(self):
        self.files["another/task/instruction.md"] = b"task"
        incomplete, valid = self.check()
        self.assertEqual(valid["issues"], [])
        self.assertEqual(valid["trials"], 1)
        self.assertEqual([i["stage"] for i in incomplete["issues"]], [2, 2, 2])
        self.assertIn("task.toml", [i["path"] for i in incomplete["issues"]])

    def test_bad_files_collected_together(self):
        for name, content in zip(self.files, [b"[broken", b"\xff", b" ", b"\0", b'{"steps":[]}']):
            self.files[name] = content
        row, = self.check()
        self.assertEqual([i["stage"] for i in row["issues"]], [2, 1, 2, 2, 3])
        self.assertEqual(row["trials"], 0)
        self.assertIn("TOML", row["issues"][0]["reason"])
        self.assertIn("UTF-8", row["issues"][1]["reason"])

    def test_check_every_trial(self):
        name = "demo/traj/model/002/trajectory.jsonl"
        self.files[name] = b'{"action":"run"}\nnot-json'
        self.files["demo/traj/model/003/result.json"] = b"{}"
        row, = self.check()
        self.assertEqual(row["trials"], 1)
        self.assertEqual(len(row["issues"]), 2)
        self.assertIn("第 2 行", row["issues"][0]["reason"])
        self.assertIn("003", row["issues"][1]["path"])

    def test_alternative_inputs_and_steps(self):
        del self.files["demo/task/environment/Dockerfile"]
        del self.files["demo/task/tests/test.sh"]
        del self.files["demo/task/instruction.md"]
        self.files["demo/judgement.md"] = b"Score output"
        self.files["demo/task/task.toml"] = b'[environment]\ndocker_image = "base"'
        self.files["demo/task/steps/1/instruction.md"] = b"step one"
        self.files["demo/task/steps/2/tests/test.sh"] = b"step two"
        row, = self.check()
        self.assertEqual([i["path"] for i in row["issues"]], ["steps/2/instruction.md"])
        self.files["demo/task/steps/2/instruction.md"] = b"step two"
        self.assertEqual(self.check()[0]["issues"], [])

    def test_tar_jsonl_without_separate_score(self):
        archive = self.root / "test.tar.gz"
        with tarfile.open(archive, "w:gz") as f:
            for name, content in self.files.items():
                if name.endswith("trajectory.json"):
                    name += "l"
                    content = b'{"action":"write"}\n{"action":"save"}'
                info = tarfile.TarInfo(name)
                info.size = len(content)
                f.addfile(info, io.BytesIO(content))
        row, = scan(archive)
        self.assertEqual(row["issues"], [])

    def test_shared_image_archives_are_not_opened_as_task_packages(self):
        for name, content in self.files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        images = self.root / "images"
        (images / "solve").mkdir(parents=True)
        (images / "judge").mkdir()
        (images / "SHA256SUMS").write_text("", encoding="utf-8")
        for role in ("solve", "judge"):
            (images / role / "base.tar").write_bytes(b"Docker archive outside the task")
        row, = scan(self.root)
        self.assertEqual(row["issues"], [])

    def test_oci_images_are_skipped_but_task_archives_are_discovered(self):
        from unittest.mock import patch
        from inspection_packages import unpack

        images = self.root / "images"
        (images / "solve").mkdir(parents=True)
        for image in (images / "root.tar", images / "solve" / "nested.tar"):
            with tarfile.open(image, "w") as archive:
                for name in ("oci-layout", "index.json", "blobs/sha256/layer"):
                    archive.addfile(tarfile.TarInfo(name))
        package = images / "task.zip"
        with ZipFile(package, "w") as archive:
            for name, content in self.files.items():
                archive.writestr(name, content)
        with patch("inspection_packages.unpack", wraps=unpack) as extract:
            row, = scan(self.root)
        self.assertEqual(row["trials"], 1)
        self.assertEqual([call.args[0] for call in extract.call_args_list], [package])
