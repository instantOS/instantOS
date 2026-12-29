#!/usr/bin/env python3
"""Upload and verify an ISO pair on the Internet Archive."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DOWNLOAD_BASE = "https://archive.org/download"
DETAILS_BASE = "https://archive.org/details"
SOURCEFORGE_BASE = "https://sourceforge.net/projects/instantos/files/isos"
COLLECTION = "open_source_software"
IDENTIFIER_PREFIX = "instantos-iso-"
IDENTIFIER_PATTERN = re.compile(r"instantos-iso-(build-[0-9]+-[0-9]+)")
BUILD_PATTERN = re.compile(r"build-([0-9]+)-([0-9]+)")
ISO_NAME = re.compile(r"[A-Za-z0-9_.-]+\.iso")
KEEP_BUILDS = 3
REPO = "instantOS/instantOS"


def build_order(version):
    match = BUILD_PATTERN.fullmatch(version)
    if not match:
        raise ValueError(f"Invalid build identifier: {version}")
    return tuple(map(int, match.groups()))


def identifier_for(build):
    return f"{IDENTIFIER_PREFIX}{build}"


def mirror_url_for(build):
    return f"{SOURCEFORGE_BASE}/{build}/"


def file_info(path):
    if not path.is_file() or not ISO_NAME.fullmatch(path.name):
        raise ValueError(f"Expected an ISO with a simple filename: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"{path.name}: ISO is empty")
    sha256 = hashlib.sha256()
    md5 = hashlib.md5()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            sha256.update(chunk)
            md5.update(chunk)
    return {
        "name": path.name,
        "size": size,
        "sha256": sha256.hexdigest(),
        "md5": md5.hexdigest(),
    }


def public_head(url, size):
    # No credentials: verify that users can download straight from archive.org.
    with urlopen(Request(url, method="HEAD"), timeout=60) as response:
        if response.status != 200 or response.headers.get("Content-Length") != str(
            size
        ):
            raise RuntimeError(f"Public download unavailable: {url}")


def verify_public(url, size):
    for attempt in range(6):
        try:
            public_head(url, size)
            return
        except (HTTPError, URLError, RuntimeError):
            if attempt == 5:
                raise
            time.sleep(5)


def item_metadata(build, version, commit):
    run = BUILD_PATTERN.fullmatch(build)
    release_tag = f"v{version}-{run.group(1)}-{run.group(2)}"
    return {
        "title": f"instantOS {version} ({build})",
        "creator": "instantOS",
        "mediatype": "software",
        "collection": COLLECTION,
        "subject": "instantOS; Linux; operating system; ISO",
        "date": version.replace(".", "-"),
        "licenseurl": "https://www.gnu.org/licenses/gpl-2.0",
        "description": (
            f"instantOS {version} live and offline installation ISOs for x86_64 "
            f"({build}). Source: https://github.com/{REPO}/releases/tag/{release_tag}"
        ),
    }


def release_notes(manifest):
    lines = [
        f"# instantOS {manifest['version']}",
        "",
        (
            f"Built from [instantOS commit `{manifest['commit']}`]"
            f"(https://github.com/{REPO}/commit/{manifest['commit']})."
        ),
        "",
        (
            "ISO downloads are hosted on the Internet Archive. "
            f"[SourceForge]({manifest['mirrorUrl']}) is available as a mirror."
        ),
        "",
    ]
    for key, label in (("live", "Live ISO"), ("offline", "Offline ISO")):
        item = manifest[key]
        lines += [f"- [{label}]({item['url']}) ([SHA256]({item['sha256Url']}))"]
    lines += [
        "",
        f"SourceForge mirror: {manifest['mirrorUrl']}",
        "",
        f"[Build metadata](https://github.com/{REPO}/releases/latest/download/build.json)",
        "",
        "SHA256 checksums:",
        "",
        "```text",
    ]
    lines += [
        f"{manifest[key]['sha256']}  {manifest[key]['name']}"
        for key in ("live", "offline")
    ]
    return "\n".join(lines + ["```", ""])


def build_manifest(build, version, commit, epoch, identifier, infos):
    base = f"{DOWNLOAD_BASE}/{identifier}"
    manifest = {
        "build": build,
        "version": version,
        "commit": commit,
        "builtAt": datetime.fromtimestamp(epoch, UTC).isoformat(),
        "projectUrl": f"{DETAILS_BASE}/{identifier}",
        "archiveItem": identifier,
        "mirrorUrl": mirror_url_for(build),
    }
    for key in ("live", "offline"):
        manifest[key] = {
            "name": infos[key]["name"],
            "size": infos[key]["size"],
            "sha256": infos[key]["sha256"],
            "url": f"{base}/{infos[key]['name']}",
            "sha256Url": f"{base}/{infos[key]['name']}.sha256",
        }
    return manifest


class InternetArchive:
    def __init__(self, session):
        self.session = session

    def files(self, identifier):
        item = self.session.get_item(identifier)
        if not item.exists:
            return None
        # The metadata API can lag behind uploads while archive.org tasks run;
        # files.xml is updated as soon as the S3 uploads land.
        url = f"{DOWNLOAD_BASE}/{identifier}/{identifier}_files.xml"
        try:
            with urlopen(Request(url), timeout=60) as response:
                root = ET.fromstring(response.read())
            result = {}
            for file in root.findall("file"):
                name = file.attrib.get("name")
                size = file.findtext("size")
                md5 = file.findtext("md5")
                if name and size is not None and md5 is not None:
                    result[name] = {
                        "size": int(size),
                        "md5": md5.lower(),
                    }
            if result:
                return result
        except (HTTPError, URLError, ET.ParseError, ValueError):
            pass
        result = {}
        for file in item.get_files():
            result[file.name] = {
                "size": int(file.size or 0),
                "md5": (file.md5 or "").lower(),
            }
        return result or None

    def upload(self, identifier, metadata, files):
        item = self.session.get_item(identifier)
        item.upload(
            {name: str(path) for name, path in files.items()},
            metadata=metadata,
            queue_derive=False,
            verify=True,
            checksum=True,
            retries=5,
            retries_sleep=30,
            request_kwargs={"timeout": 7200},
        )

    def set_metadata(self, identifier, metadata):
        item = self.session.get_item(identifier)
        item.modify_metadata(metadata)

    def list_items(self):
        search = self.session.search_items(
            f"collection:{COLLECTION} AND identifier:{IDENTIFIER_PREFIX}*",
            fields=["identifier"],
            request_kwargs={"timeout": 60},
        )
        return [result["identifier"] for result in search]

    def delete_item(self, identifier):
        item = self.session.get_item(identifier)
        if not item.exists:
            return
        for file in list(item.get_files()):
            try:
                file.delete(cascade_delete=True, retries=3)
            except Exception as error:
                print(
                    f"Warning: could not delete {identifier}/{file.name}: {error}",
                    file=sys.stderr,
                )


def prune_old_items(archive, identifier, order):
    try:
        identifiers = archive.list_items()
    except Exception as error:
        print(
            f"Warning: could not list Internet Archive items for retention: {error}",
            file=sys.stderr,
        )
        return
    older = []
    for candidate in identifiers:
        match = IDENTIFIER_PATTERN.fullmatch(candidate)
        if not match:
            continue
        candidate_order = build_order(match.group(1))
        if candidate_order < order:
            older.append((candidate_order, candidate))
    older.sort()
    keep_older = max(0, KEEP_BUILDS - 1)
    for _, old_identifier in older[: max(0, len(older) - keep_older)]:
        print(f"Removing old Internet Archive item: {old_identifier}")
        try:
            archive.delete_item(old_identifier)
        except Exception as error:
            print(
                f"Warning: could not delete {old_identifier}: {error}",
                file=sys.stderr,
            )


def publish(archive, live, offline, build, version, commit, epoch, notes_path, metadata_path):
    order = build_order(build)
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not re.fullmatch(
        r"\d{4}\.\d{2}\.\d{2}", version
    ):
        raise ValueError("Expected an ISO version date and full source commit")
    infos = {"live": file_info(live), "offline": file_info(offline)}
    if (
        live.name == offline.name
        or live.name.endswith("-offline.iso")
        or not offline.name.endswith("-offline.iso")
    ):
        raise ValueError("Expected distinct live and offline ISO filenames")

    identifier = identifier_for(build)
    try:
        existing_ids = archive.list_items()
    except Exception as error:
        print(
            f"Warning: could not list Internet Archive items: {error}", file=sys.stderr
        )
        existing_ids = []
    for candidate in existing_ids:
        match = IDENTIFIER_PATTERN.fullmatch(candidate)
        if match and build_order(match.group(1)) > order:
            print("A newer build is already published; skipping")
            return False

    metadata = item_metadata(build, version, commit)
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        text_files = {
            f"{live.name}.sha256": f"{infos['live']['sha256']}  {live.name}\n",
            f"{offline.name}.sha256": (
                f"{infos['offline']['sha256']}  {offline.name}\n"
            ),
            "build.txt": f"{build}\n",
        }
        local_files = {live.name: live, offline.name: offline}
        expected = {}
        for name, content in text_files.items():
            path = temp / name
            path.write_text(content)
            local_files[name] = path
        for name, path in local_files.items():
            if name == live.name:
                info = infos["live"]
                expected[name] = {
                    "size": info["size"],
                    "md5": info["md5"],
                }
            elif name == offline.name:
                info = infos["offline"]
                expected[name] = {
                    "size": info["size"],
                    "md5": info["md5"],
                }
            else:
                data = path.read_bytes()
                expected[name] = {
                    "size": len(data),
                    "md5": hashlib.md5(data).hexdigest(),
                }

        existing = archive.files(identifier)
        if existing is not None:
            for name, info in expected.items():
                if name in existing and (
                    int(existing[name]["size"]) != info["size"]
                    or (existing[name].get("md5") or "").lower() != info["md5"]
                ):
                    raise RuntimeError(
                        "Existing Internet Archive item conflicts with this release; "
                        "use a new build attempt"
                    )
            missing = {name: path for name, path in local_files.items() if name not in existing}
        else:
            missing = local_files

        if missing:
            for name, path in missing.items():
                print(
                    f"Uploading {name} ({expected[name]['size']} bytes)", flush=True
                )
            archive.upload(identifier, metadata, missing)
        archive.set_metadata(identifier, metadata)

        for attempt in range(12):
            current = archive.files(identifier) or {}
            if all(
                name in current
                and int(current[name]["size"]) == info["size"]
                and (current[name].get("md5") or "").lower() == info["md5"]
                for name, info in expected.items()
            ):
                break
            if attempt == 11:
                raise RuntimeError(
                    "Internet Archive item is incomplete or its sizes/checksums do not match"
                )
            time.sleep(5)

    manifest = build_manifest(build, version, commit, epoch, identifier, infos)
    for name, info in expected.items():
        verify_public(f"{DOWNLOAD_BASE}/{identifier}/{name}", info["size"])

    prune_old_items(archive, identifier, order)
    notes_path.write_text(release_notes(manifest))
    metadata_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(
        f"Published {manifest['live']['url']} and {manifest['offline']['url']}",
        flush=True,
    )
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("live", type=Path)
    parser.add_argument("offline", type=Path)
    parser.add_argument("build")
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--epoch", required=True, type=int)
    parser.add_argument("--notes", type=Path, default=Path("release-notes.md"))
    parser.add_argument("--metadata", type=Path, default=Path("build.json"))
    args = parser.parse_args()
    access_key = os.environ.get("IA_ACCESS_KEY") or os.environ.get(
        "IA_ACCESS_KEY_ID", ""
    )
    secret_key = os.environ.get("IA_SECRET_KEY") or os.environ.get(
        "IA_SECRET_ACCESS_KEY", ""
    )
    if not access_key or not secret_key:
        sys.exit("Set IA_ACCESS_KEY and IA_SECRET_KEY before publishing")
    from internetarchive import get_session

    session = get_session({"s3": {"access": access_key, "secret": secret_key}})
    published = publish(
        InternetArchive(session),
        args.live,
        args.offline,
        args.build,
        args.version,
        args.commit,
        args.epoch,
        args.notes,
        args.metadata,
    )
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"published={str(published).lower()}\n")


if __name__ == "__main__":
    main()
