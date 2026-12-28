#!/usr/bin/env python3
"""Upload and verify an ISO pair in the SourceForge file release system."""

import argparse
import base64
import errno
import hashlib
import io
import json
import os
import re
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import paramiko

ROOT = "/home/frs/project/instantos/isos"
DOWNLOAD_BASE = "https://downloads.sourceforge.net/project/instantos/isos"
PROJECT_URL = "https://sourceforge.net/projects/instantos/files/isos/"
BUILD_PATTERN = re.compile(r"build-([0-9]+)-([0-9]+)")
ISO_NAME = re.compile(r"[A-Za-z0-9_.-]+\.iso")
RELEASE_FILE = re.compile(r"(?:build\.txt|[A-Za-z0-9_.-]+\.iso(?:\.sha256)?)")
# Keep the latest build plus two previous builds on SourceForge.
KEEP_BUILDS = 3
REPO = "instantOS/instantOS"
# https://sourceforge.net/p/forge/documentation/SSH%20Key%20Fingerprints/
HOST_FINGERPRINTS = {
    "QAAxYkf0iI/tc9oGa0xSsVOAzJBZstcO8HqGKfjpxcY",
    "209BDmH3jsRyO9UeGPPgLWPSegKmYCBIya0nR/AWWCY",
    "xB2rnn0NUjZ/E0IXQp4gyPqc7U7gjcw7G26RhkDyk90",
}


class SourceForgeHostKey(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        fingerprint = base64.b64encode(hashlib.sha256(key.asbytes()).digest())
        if fingerprint.decode().rstrip("=") not in HOST_FINGERPRINTS:
            raise paramiko.SSHException("SourceForge host key fingerprint mismatch")


def build_order(version):
    match = BUILD_PATTERN.fullmatch(version)
    if not match:
        raise ValueError(f"Invalid build identifier: {version}")
    return tuple(map(int, match.groups()))


def exists(sftp, path):
    try:
        sftp.stat(path)
        return True
    except OSError as error:
        if error.errno != errno.ENOENT:
            raise
        return False


def read_remote(sftp, path):
    with sftp.open(path, "r") as source:
        return source.read()


def remove_build(sftp, path):
    # Refuse to recursively delete unexpected content or follow symlinks.
    files = sftp.listdir_attr(path)
    if any(
        not stat.S_ISREG(f.st_mode) or not RELEASE_FILE.fullmatch(f.filename)
        for f in files
    ):
        raise RuntimeError(f"Unexpected content in managed directory: {path}")
    for file in files:
        sftp.remove(f"{path}/{file.filename}")
    sftp.rmdir(path)


def file_info(path):
    if not path.is_file() or not ISO_NAME.fullmatch(path.name):
        raise ValueError(f"Expected an ISO with a simple filename: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"{path.name}: ISO is empty")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return {"name": path.name, "size": size, "sha256": digest.hexdigest()}


def public_head(url, size):
    # No credentials: verify that users can download directly from SourceForge.
    with urlopen(Request(url, method="HEAD"), timeout=60) as response:
        if response.status != 200 or response.headers.get("Content-Length") != str(
            size
        ):
            raise RuntimeError(f"Public download unavailable: {url}")


def verify_public(url, size):
    for attempt in range(3):
        try:
            public_head(url, size)
            return
        except (HTTPError, URLError, RuntimeError):
            if attempt == 2:
                raise
            time.sleep(2)


def release_notes(manifest):
    lines = [
        f"# instantOS {manifest['version']}",
        "",
        (
            f"Built from [instantOS commit `{manifest['commit']}`]"
            f"(https://github.com/{REPO}/commit/{manifest['commit']})."
        ),
        "",
        "ISO downloads are hosted on SourceForge. Previous builds are kept available.",
        "",
    ]
    for key, label in (("live", "Live ISO"), ("offline", "Offline ISO")):
        item = manifest[key]
        lines += [f"- [{label}]({item['url']}) ([SHA256]({item['sha256Url']}))"]
    lines += [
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


def verify_existing_build(sftp, path, expected_iso_sizes, expected_text):
    entries = sftp.listdir_attr(path)
    names = {entry.filename for entry in entries}
    expected_names = set(expected_iso_sizes) | set(expected_text)
    if (
        names != expected_names
        or any(
            not stat.S_ISREG(entry.st_mode) or not RELEASE_FILE.fullmatch(entry.filename)
            for entry in entries
        )
    ):
        raise RuntimeError(
            "Existing build files conflict with this release; use a new build attempt"
        )
    for name, size in expected_iso_sizes.items():
        if sftp.stat(f"{path}/{name}").st_size != size:
            raise RuntimeError(
                "Existing build files conflict with this release; use a new build attempt"
            )
    for name, content in expected_text.items():
        if read_remote(sftp, f"{path}/{name}") != content:
            raise RuntimeError(
                "Existing build files conflict with this release; use a new build attempt"
            )


def build_manifest(build, version, commit, epoch, infos):
    base = f"{DOWNLOAD_BASE}/{build}"
    manifest = {
        "build": build,
        "version": version,
        "commit": commit,
        "projectUrl": PROJECT_URL,
        "builtAt": datetime.fromtimestamp(epoch, UTC).isoformat(),
    }
    for key in ("live", "offline"):
        item = dict(infos[key])
        item.update(
            url=f"{base}/{item['name']}",
            sha256Url=f"{base}/{item['name']}.sha256",
        )
        manifest[key] = item
    return manifest


def publish(
    sftp, live, offline, build, version, commit, epoch, notes_path, metadata_path
):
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

    if not exists(sftp, ROOT):
        sftp.mkdir(ROOT)
        sftp.chmod(ROOT, 0o755)
    pending = f"{ROOT}/pending"
    target = f"{ROOT}/{build}"
    # Discard an interrupted upload before counting slots.
    if exists(sftp, pending):
        remove_build(sftp, pending)

    expected_iso_sizes = {
        infos["live"]["name"]: infos["live"]["size"],
        infos["offline"]["name"]: infos["offline"]["size"],
    }
    expected_text = {
        f"{infos['live']['name']}.sha256": (
            f"{infos['live']['sha256']}  {infos['live']['name']}\n"
        ).encode(),
        f"{infos['offline']['name']}.sha256": (
            f"{infos['offline']['sha256']}  {infos['offline']['name']}\n"
        ).encode(),
        "build.txt": (build + "\n").encode(),
    }
    expected_files = {
        **{name: size for name, size in expected_iso_sizes.items()},
        **{name: len(content) for name, content in expected_text.items()},
    }

    builds = sorted(
        (
            entry.filename
            for entry in sftp.listdir_attr(ROOT)
            if BUILD_PATTERN.fullmatch(entry.filename)
            and stat.S_ISDIR(entry.st_mode)
        ),
        key=build_order,
    )
    if any(build_order(existing) > order for existing in builds):
        print("A newer build is already published; skipping")
        return False

    if exists(sftp, target):
        verify_existing_build(sftp, target, expected_iso_sizes, expected_text)
        keep = builds[-KEEP_BUILDS:]
        for old in builds:
            if old not in keep:
                print(f"Removing old ISO build: {old}")
                remove_build(sftp, f"{ROOT}/{old}")
    else:
        # Leave room for the incoming build so at most KEEP_BUILDS remain.
        keep = builds[-(KEEP_BUILDS - 1) :] if KEEP_BUILDS > 1 else []
        for old in builds:
            if old not in keep:
                print(f"Removing old ISO build: {old}")
                remove_build(sftp, f"{ROOT}/{old}")
        sftp.mkdir(pending)
        sftp.chmod(pending, 0o755)
        try:
            for key, path in (("live", live), ("offline", offline)):
                item = infos[key]
                print(f"Uploading {path.name} ({item['size']} bytes)", flush=True)
                sftp.put(str(path), f"{pending}/{path.name}", confirm=True)
                if sftp.stat(f"{pending}/{path.name}").st_size != item["size"]:
                    raise RuntimeError(f"Uploaded size mismatch: {path.name}")
            for name, content in expected_text.items():
                with sftp.open(f"{pending}/{name}", "w") as target_file:
                    target_file.write(content.decode())
            for name in expected_files:
                sftp.chmod(f"{pending}/{name}", 0o644)
            # Directory rename publishes the ISO pair, checksums, and build id together.
            sftp.rename(pending, target)
        except Exception:
            if exists(sftp, pending):
                try:
                    remove_build(sftp, pending)
                except Exception:
                    pass
            raise

    manifest = build_manifest(build, version, commit, epoch, infos)
    for name, size in expected_files.items():
        verify_public(f"{DOWNLOAD_BASE}/{build}/{name}", size)

    # Only expose metadata for GitHub publication after verification succeeds.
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
    username = os.environ.get("SOURCEFORGE_USERNAME", "")
    private_key = os.environ.get("SOURCEFORGE_SSH_KEY", "")
    if not username or not private_key:
        sys.exit("Set SOURCEFORGE_USERNAME and SOURCEFORGE_SSH_KEY before publishing")
    key = None
    for key_type in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            key = key_type.from_private_key(io.StringIO(private_key))
            break
        except paramiko.SSHException:
            continue
    if key is None:
        sys.exit("SOURCEFORGE_SSH_KEY must contain an unencrypted SSH private key")
    with paramiko.SSHClient() as client:
        client.set_missing_host_key_policy(SourceForgeHostKey())
        client.connect(
            "frs.sourceforge.net",
            username=username,
            pkey=key,
            allow_agent=False,
            look_for_keys=False,
            timeout=60,
            auth_timeout=60,
            banner_timeout=60,
        )
        client.get_transport().set_keepalive(30)
        with client.open_sftp() as sftp:
            published = publish(
                sftp,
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
