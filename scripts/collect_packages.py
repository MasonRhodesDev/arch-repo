#!/usr/bin/env python3

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path


def run(arguments: list[str]) -> str:
    process = subprocess.run(arguments, check=False, capture_output=True, text=True)
    if process.returncode:
        raise RuntimeError(process.stderr.strip() or "command failed")
    return process.stdout


def retry(action, description: str, attempts: int = 4, delay: float = 10, sleep=time.sleep):
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except RuntimeError as error:
            if attempt == attempts:
                raise RuntimeError(
                    f"{description} failed after {attempts} attempts: {error}"
                ) from error
            print(f"{description} failed (attempt {attempt}/{attempts}): {error}")
            sleep(delay * attempt)


def download_release(owner: str, repository: str, tag: str, output: Path) -> list[Path]:
    with tempfile.TemporaryDirectory() as staging:
        run(
            [
                "gh",
                "release",
                "download",
                tag,
                "--repo",
                f"{owner}/{repository}",
                "--pattern",
                "*.pkg.tar.zst",
                "--dir",
                staging,
            ]
        )
        staged = sorted(Path(staging).iterdir())
        collisions = sorted(path.name for path in staged if (output / path.name).exists())
        if collisions:
            raise RuntimeError(f"already collected from another release: {collisions}")
        for path in staged:
            shutil.move(path, output / path.name)
        return [output / path.name for path in staged]


def package_metadata(path: Path) -> tuple[str, str, str]:
    content = run(["bsdtar", "-xOf", str(path), ".PKGINFO"])
    values = {}
    for line in content.splitlines():
        if " = " in line:
            key, value = line.split(" = ", 1)
            values.setdefault(key, value)
    try:
        return values["pkgname"], values["pkgver"], values["arch"]
    except KeyError as error:
        raise RuntimeError(f"{path.name} has incomplete .PKGINFO") from error


def index_key(package: str, architecture: str) -> tuple[str, str]:
    return package, architecture


def release_version(package_version: str) -> str:
    value = package_version.rsplit("-", 1)[0]
    return value.split(":", 1)[-1]


def package_matches_tag(package_version: str, tag: str, versioning: str = "pkgver") -> bool:
    expected = tag[1:]
    if versioning == "pkgrel":
        return package_version.rsplit("-", 1)[-1] == expected
    return package_version == expected or release_version(package_version) == expected


def validate_registry(document: dict) -> None:
    if document.get("schema") != 1:
        raise RuntimeError("packages.toml must use schema = 1")
    repositories = set()
    packages = set()
    for release in document.get("release", []):
        repository = release.get("repository")
        expected = release.get("packages", [])
        if not repository or repository in repositories:
            raise RuntimeError(f"duplicate or empty repository: {repository!r}")
        repositories.add(repository)
        if not expected:
            raise RuntimeError(f"{repository} has no expected packages")
        if release.get("versioning", "pkgver") not in ("pkgver", "pkgrel"):
            raise RuntimeError(f"{repository} versioning must be pkgver or pkgrel")
        for package in expected:
            if package in packages:
                raise RuntimeError(f"package {package} has multiple owners")
            packages.add(package)


def collect(manifest: Path, output: Path) -> dict:
    with manifest.open("rb") as handle:
        document = tomllib.load(handle)
    validate_registry(document)

    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise RuntimeError(f"output directory is not empty: {output}")

    owner = document["owner"]
    collected = []
    for release in document["release"]:
        repository = release["repository"]
        expected_packages = set(release["packages"])
        release_document = json.loads(
            retry(
                lambda: run(["gh", "api", f"repos/{owner}/{repository}/releases/latest"]),
                f"looking up the latest {owner}/{repository} release",
            )
        )
        tag = release_document["tag_name"]
        if not tag.startswith("v") or len(tag) == 1:
            raise RuntimeError(f"{repository} latest tag is not v-prefixed: {tag}")
        package_assets = [
            asset["name"]
            for asset in release_document.get("assets", [])
            if asset["name"].endswith(".pkg.tar.zst")
        ]
        if not package_assets:
            raise RuntimeError(f"{repository} {tag} has no package assets")

        downloaded = retry(
            lambda: download_release(owner, repository, tag, output),
            f"downloading {owner}/{repository} {tag}",
        )
        actual_packages = {}
        package_rows = []
        for path in downloaded:
            package, package_version, architecture = package_metadata(path)
            key = index_key(package, architecture)
            if key in actual_packages:
                raise RuntimeError(
                    f"{repository} {tag} contains duplicate package {package} "
                    f"for {architecture}"
                )
            if not package_matches_tag(
                package_version, tag, release.get("versioning", "pkgver")
            ):
                raise RuntimeError(
                    f"{path.name} version {package_version} does not match {tag}"
                )
            actual_packages[key] = path.name
            package_rows.append(
                {
                    "name": package,
                    "version": package_version,
                    "arch": architecture,
                    "file": path.name,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )

        actual_names = {name for name, _ in actual_packages}
        if actual_names != expected_packages:
            missing = sorted(expected_packages - actual_names)
            unexpected = sorted(actual_names - expected_packages)
            raise RuntimeError(
                f"{repository} {tag} package mismatch; "
                f"missing={missing}, unexpected={unexpected}"
            )
        collected.append(
            {
                "repository": repository,
                "tag": tag,
                "packages": sorted(
                    package_rows, key=lambda row: (row["name"], row["arch"])
                ),
            }
        )

    result = {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
        f"{os.environ.get('GITHUB_REPOSITORY', 'MasonRhodesDev/arch-repo')}",
        "releases": collected,
    }
    (output.parent / "manifest.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=Path("packages.toml"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    result = collect(args.manifest, args.output)
    package_count = sum(
        len(release["packages"]) for release in result["releases"]
    )
    print(
        f"collected {package_count} packages from "
        f"{len(result['releases'])} releases"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
