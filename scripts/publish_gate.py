#!/usr/bin/env python3

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DATABASE = "mason.db"
SIGNATURE = "mason.db.sig"
FETCH_TIMEOUT = 30


@dataclass(frozen=True)
class Decision:
    deploy: bool
    reason: str


def package_set(manifest: dict) -> list[tuple[str, str, str, str, str, str]]:
    return sorted(
        (
            release["repository"],
            release["tag"],
            row["name"],
            row["version"],
            row["arch"],
            row["sha256"],
        )
        for release in manifest.get("releases", [])
        for row in release.get("packages", [])
    )


def architectures(manifest: dict) -> list[str]:
    arches = {row[4] for row in package_set(manifest)}
    result = {"x86_64"}
    if "aarch64" in arches or "any" in arches:
        result.add("aarch64")
    return sorted(result)


def default_base_url() -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repository:
        return ""
    owner, name = repository.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def join_url(base: str, *parts: str) -> str:
    return base.rstrip("/") + "/" + "/".join(parts)


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "arch-repo-publish-gate"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
        return response.read()


def signature_fingerprint(data: bytes, signature: bytes, key: Path) -> str:
    with tempfile.TemporaryDirectory() as home:
        os.chmod(home, 0o700)
        data_path = Path(home, "data")
        signature_path = Path(home, "data.sig")
        data_path.write_bytes(data)
        signature_path.write_bytes(signature)
        base = ["gpg", "--batch", "--no-tty", "--homedir", home]
        imported = subprocess.run(
            [*base, "--import", str(key)], capture_output=True, check=False
        )
        if imported.returncode:
            raise RuntimeError(f"cannot import {key}")
        verified = subprocess.run(
            [*base, "--status-fd", "1", "--verify", str(signature_path), str(data_path)],
            capture_output=True,
            text=True,
            check=False,
        )
    fingerprints = [
        line.split()[2]
        for line in verified.stdout.splitlines()
        if line.startswith("[GNUPG:] VALIDSIG ")
    ]
    if verified.returncode or len(fingerprints) != 1:
        return ""
    return fingerprints[0]


def live_database_coherent(
    base_url: str, architecture: str, key: Path, fingerprint: str, fetcher=fetch
) -> tuple[bool, str]:
    database = fetcher(join_url(base_url, architecture, DATABASE))
    signature = fetcher(join_url(base_url, architecture, SIGNATURE))
    signer = signature_fingerprint(database, signature, key)
    return signer == fingerprint, hashlib.sha256(database).hexdigest()


def decide(
    event: str,
    force: bool,
    current: dict,
    published: dict | None,
    live_coherent: bool,
) -> Decision:
    if event == "push":
        return Decision(True, "push to the default branch always deploys")
    if force:
        return Decision(True, "forced by workflow_dispatch input")
    if published is None:
        return Decision(True, "published manifest unavailable")
    if package_set(current) != package_set(published):
        return Decision(True, "package set changed")
    if not live_coherent:
        return Decision(True, "live database does not verify against its signature")
    return Decision(False, "package set unchanged and live database verifies")


def gate(
    manifest_path: Path,
    base_url: str,
    key: Path,
    fingerprint: str,
    event: str,
    force: bool,
    fetcher=fetch,
) -> Decision:
    try:
        current = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not base_url:
            return Decision(True, "no published site URL")
        try:
            published = json.loads(
                fetcher(join_url(base_url, f"manifest.json?gate={int(time.time())}"))
            )
        except Exception as error:
            return Decision(True, f"published manifest unavailable: {error}")
        coherent = all(
            live_database_coherent(base_url, architecture, key, fingerprint, fetcher)[0]
            for architecture in architectures(current)
        )
        return decide(event, force, current, published, coherent)
    except Exception as error:
        return Decision(True, f"gate error, deploying: {error}")


def database_digests(site: Path) -> dict[str, str]:
    return {
        directory.name: hashlib.sha256((directory / DATABASE).read_bytes()).hexdigest()
        for directory in sorted(site.iterdir())
        if (directory / DATABASE).is_file()
    }


def wait_until_coherent(
    base_url: str,
    expected: dict[str, str],
    key: Path,
    fingerprint: str,
    deadline: float,
    interval: float,
    fetcher=fetch,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict[str, float]:
    start = clock()
    pending = dict(expected)
    settled = {}
    while True:
        for architecture, digest in list(pending.items()):
            try:
                coherent, live_digest = live_database_coherent(
                    base_url, architecture, key, fingerprint, fetcher
                )
            except Exception as error:
                print(f"{architecture}: fetch failed: {error}", file=sys.stderr)
                continue
            if coherent and live_digest == digest:
                settled[architecture] = clock() - start
                del pending[architecture]
        if not pending:
            return settled
        if clock() - start >= deadline:
            raise RuntimeError(
                f"published database never matched this build within {deadline:.0f}s: "
                f"{sorted(pending)}"
            )
        sleep(interval)


def write_output(name: str, value: str) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    line = f"{name}={value}\n"
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line)
    else:
        sys.stdout.write(line)


def write_summary(text: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)


def read_fingerprint(path: Path) -> str:
    return "".join(path.read_text(encoding="utf-8").split()).upper()


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)

    gate_parser = commands.add_parser("gate")
    gate_parser.add_argument("--manifest", type=Path, default=Path("site/manifest.json"))
    gate_parser.add_argument("--base-url", default=default_base_url())
    gate_parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    gate_parser.add_argument("--force", default="false")

    digest_parser = commands.add_parser("digest")
    digest_parser.add_argument("--site", type=Path, default=Path("site"))

    verify_parser = commands.add_parser("verify")
    verify_parser.add_argument("--base-url", required=True)
    verify_parser.add_argument("--expected", required=True)
    verify_parser.add_argument("--deadline", type=float, default=900)
    verify_parser.add_argument("--interval", type=float, default=15)

    for sub in (gate_parser, verify_parser):
        sub.add_argument("--key", type=Path, default=Path("keys/mason-repo.asc"))
        sub.add_argument(
            "--fingerprint-file", type=Path, default=Path("signing-fingerprint.txt")
        )

    args = parser.parse_args()

    if args.command == "digest":
        write_output("db_sha256", json.dumps(database_digests(args.site), sort_keys=True))
        return 0

    fingerprint = read_fingerprint(args.fingerprint_file)

    if args.command == "gate":
        decision = gate(
            args.manifest,
            args.base_url,
            args.key,
            fingerprint,
            args.event,
            args.force.lower() == "true",
        )
        write_summary(
            f"publish gate: {'deploy' if decision.deploy else 'skip'} ({decision.reason})"
        )
        write_output("deploy", "true" if decision.deploy else "false")
        return 0

    settled = wait_until_coherent(
        args.base_url,
        json.loads(args.expected),
        args.key,
        fingerprint,
        args.deadline,
        args.interval,
    )
    for architecture, seconds in sorted(settled.items()):
        write_summary(f"{architecture}: live db and sig coherent after {seconds:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
