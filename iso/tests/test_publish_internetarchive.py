"""Exercise Internet Archive publishing without credentials or large files."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "publisher", Path(__file__).parents[1] / "publish-internetarchive.py"
)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class FakeArchive:
    def __init__(self):
        self.items = {}
        self.put_count = 0
        self.fail_after = None
        self.corrupt_upload = False
        self.fail_delete = False
        self.deleted = []
        self.max_items = 0

    def files(self, identifier):
        item = self.items.get(identifier)
        if item is None:
            return None
        return {
            name: {
                "size": len(data),
                "md5": hashlib.md5(data).hexdigest(),
            }
            for name, data in item["files"].items()
        }

    def upload(self, identifier, metadata, files):
        item = self.items.setdefault(
            identifier, {"files": {}, "metadata": {}}
        )
        item["metadata"] = dict(metadata)
        for index, (name, path) in enumerate(files.items()):
            if self.fail_after is not None and index >= self.fail_after:
                raise OSError("upload failure")
            self.put_count += 1
            data = path.read_bytes()
            if self.corrupt_upload:
                data = data[:-1]
            item["files"][name] = data
        self.max_items = max(self.max_items, len(self.items))

    def set_metadata(self, identifier, metadata):
        self.items.setdefault(identifier, {"files": {}, "metadata": {}})[
            "metadata"
        ] = dict(metadata)

    def list_items(self):
        return list(self.items)

    def delete_item(self, identifier):
        if self.fail_delete:
            raise OSError("delete failure")
        self.deleted.append(identifier)
        self.items.pop(identifier, None)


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
        self.archive = FakeArchive()
        self.public = []
        self.public_patch = patch.object(
            publisher,
            "public_head",
            side_effect=lambda url, size: self.public.append((url, size)),
        )
        self.public_patch.start()
        self.addCleanup(self.public_patch.stop)
        self.sleep_patch = patch.object(publisher.time, "sleep")
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def publish(self, number, attempt=1):
        return publisher.publish(
            self.archive,
            self.live,
            self.offline,
            f"build-{number}-{attempt}",
            "2026.11.17",
            "a" * 40,
            1794916800,
            self.notes,
            self.metadata,
        )

    def identifier(self, number, attempt=1):
        return f"instantos-iso-build-{number}-{attempt}"

    def test_complete_release_links_checksums_mirror_and_metadata(self):
        self.assertTrue(self.publish(1))
        identifier = self.identifier(1)
        self.assertIn(identifier, self.archive.items)
        item = self.archive.items[identifier]
        self.assertEqual(
            set(item["files"]),
            {
                self.live.name,
                self.live.name + ".sha256",
                self.offline.name,
                self.offline.name + ".sha256",
                "build.txt",
            },
        )
        self.assertEqual(item["metadata"]["collection"], "open_source_software")
        self.assertEqual((item["files"]["build.txt"]).decode(), "build-1-1\n")
        manifest = json.loads(self.metadata.read_text())
        self.assertEqual(manifest["archiveItem"], identifier)
        self.assertEqual(
            manifest["mirrorUrl"],
            "https://sourceforge.net/projects/instantos/files/isos/build-1-1/",
        )
        self.assertEqual(
            manifest["projectUrl"], f"https://archive.org/details/{identifier}"
        )
        for key, iso in (("live", self.live), ("offline", self.offline)):
            item_info = manifest[key]
            expected_url = f"{publisher.DOWNLOAD_BASE}/{identifier}/{iso.name}"
            self.assertEqual(item_info["url"], expected_url)
            self.assertEqual(item_info["sha256Url"], expected_url + ".sha256")
            self.assertEqual(item_info["size"], iso.stat().st_size)
            self.assertIn(expected_url, self.notes.read_text())
            self.assertIn(item_info["sha256Url"], self.notes.read_text())
        self.assertIn(manifest["mirrorUrl"], self.notes.read_text())
        self.assertIn(hashlib.sha256(b"live ISO").hexdigest(), self.notes.read_text())
        self.assertIn(
            (
                f"{publisher.DOWNLOAD_BASE}/{identifier}/{self.offline.name}",
                self.offline.stat().st_size,
            ),
            self.public,
        )

    def test_retention_checksum_and_numeric_order(self):
        for number in range(1, 12):
            self.assertTrue(self.publish(number))
        self.assertEqual(
            set(self.archive.items),
            {
                self.identifier(9),
                self.identifier(10),
                self.identifier(11),
            },
        )
        self.assertLessEqual(self.archive.max_items, publisher.KEEP_BUILDS + 1)
        self.assertFalse(self.publish(9))
        items = set(self.archive.items)
        self.assertTrue(self.publish(11, 2))
        self.assertEqual(
            set(self.archive.items),
            {
                self.identifier(10),
                self.identifier(11, 1),
                self.identifier(11, 2),
            },
        )
        self.assertEqual(
            self.archive.deleted,
            [self.identifier(number) for number in range(1, 9)]
            + [self.identifier(9)],
        )
        self.assertEqual(len(self.archive.deleted), 9)

    def test_partial_upload_resumes_and_retries(self):
        self.archive.fail_after = 1
        with self.assertRaisesRegex(OSError, "upload failure"):
            self.publish(1)
        self.assertFalse(self.notes.exists())
        self.assertFalse(self.metadata.exists())
        self.assertEqual(
            set(self.archive.items[self.identifier(1)]["files"]), {self.live.name}
        )
        self.archive.fail_after = None
        self.assertTrue(self.publish(1))
        self.assertEqual(self.archive.put_count, 5)
        self.assertTrue(self.notes.exists())
        self.assertTrue(self.metadata.exists())

    def test_checksum_mismatch_blocks_release(self):
        self.archive.corrupt_upload = True
        with self.assertRaisesRegex(RuntimeError, "sizes/checksums"):
            self.publish(1)
        self.assertFalse(self.metadata.exists())
        self.assertFalse(self.notes.exists())

    def test_retry_after_announcement_failure_reuses_verified_item(self):
        self.assertTrue(self.publish(1))
        uploads = self.archive.put_count
        self.metadata.unlink()
        self.notes.unlink()
        self.assertTrue(self.publish(1))
        self.assertEqual(self.archive.put_count, uploads)
        self.assertTrue(self.metadata.exists())
        self.assertTrue(self.notes.exists())

    def test_conflicting_existing_item_requires_new_attempt(self):
        self.publish(1)
        self.metadata.unlink()
        self.live.write_bytes(b"changed ISO")
        uploads = self.archive.put_count
        with self.assertRaisesRegex(RuntimeError, "conflict.*new build attempt"):
            self.publish(1)
        self.assertEqual(self.archive.put_count, uploads)
        self.assertFalse(self.metadata.exists())
        self.assertTrue(self.publish(1, 2))

    def test_extra_derivative_files_are_ignored(self):
        self.publish(1)
        self.archive.items[self.identifier(1)]["files"]["__ia_thumb.jpg"] = b"thumb"
        self.metadata.unlink()
        self.notes.unlink()
        uploads = self.archive.put_count
        self.assertTrue(self.publish(1))
        self.assertEqual(self.archive.put_count, uploads)
        self.assertTrue(self.metadata.exists())

    def test_public_download_verification_failure_blocks_metadata(self):
        def fail_public(url, size):
            if url.endswith(self.offline.name):
                raise RuntimeError("public unavailable")

        with patch.object(publisher, "public_head", side_effect=fail_public):
            with self.assertRaisesRegex(RuntimeError, "public unavailable"):
                self.publish(1)
        self.assertFalse(self.metadata.exists())
        self.assertFalse(self.notes.exists())
        self.assertTrue(self.publish(1))

    def test_deletion_failure_is_nonfatal(self):
        for number in range(1, 4):
            self.publish(number)
        self.archive.fail_delete = True
        self.metadata.unlink()
        self.notes.unlink()
        self.assertTrue(self.publish(4))
        self.assertTrue(self.metadata.exists())
        self.assertTrue(self.notes.exists())
        self.assertIn(self.identifier(1), self.archive.items)

    def test_bad_inputs_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid build"):
            publisher.build_order("not-a-build")
        with self.assertRaisesRegex(ValueError, "version date"):
            publisher.publish(
                self.archive,
                self.live,
                self.offline,
                "build-1-1",
                "v1",
                "a" * 40,
                1794916800,
                self.notes,
                self.metadata,
            )
        with self.assertRaisesRegex(ValueError, "distinct"):
            publisher.publish(
                self.archive,
                self.live,
                self.live,
                "build-1-1",
                "2026.11.17",
                "a" * 40,
                1794916800,
                self.notes,
                self.metadata,
            )


if __name__ == "__main__":
    unittest.main()
