"""Exercise SourceForge retention and interrupted transfers without credentials."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "publisher", Path(__file__).parents[1] / "publish-sourceforge.py"
)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class LocalSFTP:
    def __init__(self, root):
        self.root = root
        self.fail_upload = False
        self.fail_rename = False
        self.corrupt_upload = False
        self.max_isos = 0
        self.put_count = 0

    def path(self, remote):
        return self.root / remote.removeprefix(publisher.ROOT).lstrip("/")

    def stat(self, path):
        return self.path(path).stat()

    def mkdir(self, path):
        self.path(path).mkdir()

    def chmod(self, path, mode):
        self.path(path).chmod(mode)

    def listdir_attr(self, path):
        return [
            SimpleNamespace(filename=p.name, st_mode=p.lstat().st_mode)
            for p in sorted(self.path(path).iterdir())
        ]

    def open(self, path, mode):
        return (
            self.path(path).open(mode + "b")
            if mode == "r"
            else self.path(path).open(mode)
        )

    def remove(self, path):
        self.path(path).unlink()

    def rmdir(self, path):
        self.path(path).rmdir()

    def rename(self, source, target):
        if self.fail_rename and source.endswith("/pending"):
            raise OSError("simulated promotion failure")
        self.path(source).rename(self.path(target))

    def put(self, source, target, confirm):
        self.put_count += 1
        data = Path(source).read_bytes()
        if self.corrupt_upload:
            data = data[:-1]
        self.path(target).write_bytes(data)
        self.max_isos = max(self.max_isos, len(list(self.root.rglob("*.iso"))))
        if self.fail_upload:
            raise OSError("simulated upload failure")


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.live = root / "instantos-2026.11.17-x86_64.iso"
        self.offline = root / "instantos-2026.11.17-offline.iso"
        self.live.write_bytes(b"live ISO")
        self.offline.write_bytes(b"offline ISO")
        self.notes = root / "notes.md"
        self.metadata = root / "build.json"
        self.sftp = LocalSFTP(root / "remote")
        self.public = []
        public_patch = patch.object(
            publisher,
            "public_head",
            side_effect=lambda url, size: self.public.append((url, size)),
        )
        public_patch.start()
        self.addCleanup(public_patch.stop)
        sleep_patch = patch.object(publisher.time, "sleep")
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def publish(self, number, attempt=1):
        return publisher.publish(
            self.sftp,
            self.live,
            self.offline,
            f"build-{number}-{attempt}",
            "2026.11.17",
            "a" * 40,
            1794916800,
            self.notes,
            self.metadata,
        )

    def build_dir(self, build):
        return self.sftp.root / build

    def test_complete_release_links_checksums_and_direct_downloads(self):
        self.assertTrue(self.publish(1))
        self.assertEqual(
            {p.name for p in self.sftp.root.iterdir()}, {"build-1-1"}
        )
        build_dir = self.build_dir("build-1-1")
        self.assertEqual(
            {p.name for p in build_dir.iterdir()},
            {
                self.live.name,
                self.live.name + ".sha256",
                self.offline.name,
                self.offline.name + ".sha256",
                "build.txt",
            },
        )
        self.assertEqual((build_dir / "build.txt").read_text(), "build-1-1\n")
        self.assertEqual(
            (build_dir / (self.offline.name + ".sha256")).read_text(),
            f"{hashlib.sha256(b'offline ISO').hexdigest()}  {self.offline.name}\n",
        )
        manifest = json.loads(self.metadata.read_text())
        self.assertEqual(manifest["build"], "build-1-1")
        for key, path in (("live", self.live), ("offline", self.offline)):
            item = manifest[key]
            expected_url = (
                f"{publisher.DOWNLOAD_BASE}/build-1-1/{path.name}"
            )
            self.assertEqual(item["url"], expected_url)
            self.assertEqual(item["sha256Url"], expected_url + ".sha256")
            self.assertEqual(item["size"], path.stat().st_size)
            self.assertIn(expected_url, self.notes.read_text())
            self.assertIn(item["sha256Url"], self.notes.read_text())
        self.assertIn("Build metadata", self.notes.read_text())
        self.assertIn(hashlib.sha256(b"live ISO").hexdigest(), self.notes.read_text())
        self.assertIn(
            (f"{publisher.DOWNLOAD_BASE}/build-1-1/{self.offline.name}",
             self.offline.stat().st_size),
            self.public,
        )

    def test_retention_checksum_and_numeric_order(self):
        for number in range(1, 12):
            self.assertTrue(self.publish(number))
        self.assertEqual(
            {p.name for p in self.sftp.root.iterdir()},
            {"build-9-1", "build-10-1", "build-11-1"},
        )
        self.assertEqual(self.sftp.max_isos, publisher.KEEP_BUILDS * 2)
        self.assertFalse(self.publish(9))
        self.assertTrue(self.publish(11, 2))
        self.assertEqual(
            {p.name for p in self.sftp.root.iterdir()},
            {"build-10-1", "build-11-1", "build-11-2"},
        )

    def test_failed_upload_and_retry(self):
        for number in range(1, 5):
            self.assertTrue(self.publish(number))
        self.notes.unlink()
        self.metadata.unlink()
        self.sftp.fail_upload = True
        with self.assertRaisesRegex(OSError, "upload failure"):
            self.publish(5)
        self.assertFalse(self.build_dir("build-5-1").exists())
        self.assertFalse(self.notes.exists())
        self.assertFalse(self.metadata.exists())
        self.sftp.fail_upload = False
        self.assertTrue(self.publish(5))
        self.assertTrue(self.build_dir("build-5-1").is_dir())
        self.assertTrue(self.notes.exists())
        self.assertTrue(self.metadata.exists())
        self.assertLessEqual(self.sftp.max_isos, publisher.KEEP_BUILDS * 2)

    def test_failed_rename_and_retry(self):
        self.publish(1)
        self.sftp.fail_rename = True
        with self.assertRaisesRegex(OSError, "promotion failure"):
            self.publish(2)
        self.assertFalse(self.build_dir("build-2-1").exists())
        self.sftp.fail_rename = False
        self.assertTrue(self.publish(2))
        self.assertTrue(self.build_dir("build-2-1").is_dir())

    def test_size_mismatch_blocks_release(self):
        self.sftp.corrupt_upload = True
        with self.assertRaisesRegex(RuntimeError, "size mismatch"):
            self.publish(1)
        self.assertFalse(self.build_dir("build-1-1").exists())
        self.assertFalse(self.metadata.exists())
        self.assertFalse(self.notes.exists())

    def test_retry_after_announcement_failure_reuses_verified_build(self):
        self.assertTrue(self.publish(1))
        uploads = self.sftp.put_count
        public = list(self.public)
        self.metadata.unlink()
        self.notes.unlink()
        self.assertTrue(self.publish(1))
        self.assertEqual(self.sftp.put_count, uploads)
        self.assertTrue(set(public).issubset(set(self.public)))
        self.assertTrue(self.metadata.exists())
        self.assertTrue(self.notes.exists())

    def test_conflicting_existing_build_requires_new_attempt(self):
        self.publish(1)
        self.metadata.unlink()
        self.live.write_bytes(b"changed ISO")
        uploads = self.sftp.put_count
        with self.assertRaisesRegex(RuntimeError, "conflict.*new build attempt"):
            self.publish(1)
        self.assertEqual(self.sftp.put_count, uploads)
        self.assertFalse(self.metadata.exists())
        self.assertTrue(self.publish(1, 2))

    def test_unexpected_files_are_preserved(self):
        self.publish(1)
        pending = self.sftp.root / "pending"
        pending.mkdir()
        (pending / "unrelated.txt").write_text("preserve")
        with self.assertRaises(RuntimeError):
            self.publish(2)
        self.assertTrue((pending / "unrelated.txt").exists())
        self.assertFalse(self.build_dir("build-2-1").exists())
        self.assertTrue(self.build_dir("build-1-1").is_dir())

    def test_release_notes_and_metadata_require_version_and_commit(self):
        with self.assertRaisesRegex(ValueError, "Invalid build"):
            publisher.build_order("not-a-build")
        with self.assertRaisesRegex(ValueError, "version date"):
            publisher.publish(
                self.sftp,
                self.live,
                self.offline,
                "build-1-1",
                "v1",
                "a" * 40,
                1794916800,
                self.notes,
                self.metadata,
            )


if __name__ == "__main__":
    unittest.main()
