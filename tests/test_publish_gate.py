import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.publish_gate import (
    architectures,
    database_digests,
    decide,
    gate,
    package_set,
    signature_fingerprint,
    wait_until_coherent,
)


def manifest(sha: str = "a" * 64, generated_at: str = "2026-11-30T00:00:00+00:00") -> dict:
    return {
        "schema": 1,
        "generated_at": generated_at,
        "releases": [
            {
                "repository": "hyprstate",
                "tag": "v2.12.1",
                "packages": [
                    {
                        "name": "hyprstate",
                        "version": "2.12.1-1",
                        "arch": "x86_64",
                        "file": "hyprstate-2.12.1-1-x86_64.pkg.tar.zst",
                        "sha256": sha,
                    }
                ],
            }
        ],
    }


class ThrowawayKey:
    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.home = self.directory.name
        os.chmod(self.home, 0o700)
        self.gpg = ["gpg", "--batch", "--no-tty", "--homedir", self.home]
        subprocess.run(
            [*self.gpg, "--passphrase", "", "--quick-gen-key", "gate-test", "ed25519", "sign", "never"],
            check=True,
            capture_output=True,
        )
        listing = subprocess.run(
            [*self.gpg, "--with-colons", "--list-keys"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.fingerprint = next(
            line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:")
        )
        self.public = Path(self.home, "public.asc")
        self.public.write_bytes(
            subprocess.run([*self.gpg, "--armor", "--export"], check=True, capture_output=True).stdout
        )

    def sign(self, data: bytes) -> bytes:
        path = Path(self.home, "payload")
        path.write_bytes(data)
        subprocess.run(
            [*self.gpg, "--yes", "--detach-sign", "--output", f"{path}.sig", str(path)],
            check=True,
            capture_output=True,
        )
        return Path(f"{path}.sig").read_bytes()

    def close(self) -> None:
        subprocess.run(["gpgconf", "--homedir", self.home, "--kill", "all"], capture_output=True)
        self.directory.cleanup()


class SiteFetcher:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.requests = []

    def __call__(self, url: str) -> bytes:
        self.requests.append(url)
        path = url.split("://", 1)[1].split("/", 1)[1].split("?", 1)[0]
        if path not in self.files:
            raise OSError(f"404 {path}")
        return self.files[path]


class DecideTests(unittest.TestCase):
    def test_unchanged_and_coherent_skips(self) -> None:
        decision = decide("schedule", False, manifest(), manifest(generated_at="later"), True)
        self.assertFalse(decision.deploy)

    def test_generated_at_does_not_count_as_change(self) -> None:
        self.assertEqual(package_set(manifest()), package_set(manifest(generated_at="x")))

    def test_changed_package_deploys(self) -> None:
        self.assertTrue(decide("schedule", False, manifest("b" * 64), manifest(), True).deploy)

    def test_incoherent_live_site_deploys(self) -> None:
        self.assertTrue(decide("schedule", False, manifest(), manifest(), False).deploy)

    def test_push_and_force_always_deploy(self) -> None:
        self.assertTrue(decide("push", False, manifest(), manifest(), True).deploy)
        self.assertTrue(decide("workflow_dispatch", True, manifest(), manifest(), True).deploy)

    def test_missing_published_manifest_deploys(self) -> None:
        self.assertTrue(decide("schedule", False, manifest(), None, True).deploy)

    def test_architectures_follow_publish_partitioning(self) -> None:
        self.assertEqual(architectures(manifest()), ["x86_64"])
        document = manifest()
        document["releases"][0]["packages"][0]["arch"] = "any"
        self.assertEqual(architectures(document), ["aarch64", "x86_64"])


class SignatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.key = ThrowawayKey()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.key.close()

    def site(self, database: bytes, signature: bytes, published: dict) -> SiteFetcher:
        return SiteFetcher(
            {
                "arch-repo/manifest.json": json.dumps(published).encode(),
                "arch-repo/x86_64/mason.db": database,
                "arch-repo/x86_64/mason.db.sig": signature,
            }
        )

    def run_gate(self, fetcher: SiteFetcher, current: dict) -> bool:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "manifest.json")
            path.write_text(json.dumps(current), encoding="utf-8")
            return gate(
                path,
                "https://example.test/arch-repo/",
                self.key.public,
                self.key.fingerprint,
                "schedule",
                False,
                fetcher,
            ).deploy

    def test_matching_signature_reports_signer(self) -> None:
        data = b"database generation one"
        self.assertEqual(
            signature_fingerprint(data, self.key.sign(data), self.key.public),
            self.key.fingerprint,
        )

    def test_signature_from_other_generation_is_rejected(self) -> None:
        signature = self.key.sign(b"database generation one")
        self.assertEqual(
            signature_fingerprint(b"database generation two", signature, self.key.public), ""
        )

    def test_gate_skips_when_live_site_is_coherent(self) -> None:
        data = b"db"
        self.assertFalse(self.run_gate(self.site(data, self.key.sign(data), manifest()), manifest()))

    def test_gate_deploys_when_live_db_and_sig_disagree(self) -> None:
        fetcher = self.site(b"db two", self.key.sign(b"db one"), manifest())
        self.assertTrue(self.run_gate(fetcher, manifest()))

    def test_gate_deploys_on_fetch_failure(self) -> None:
        self.assertTrue(self.run_gate(SiteFetcher({}), manifest()))

    def test_gate_busts_cache_for_manifest_only(self) -> None:
        data = b"db"
        fetcher = self.site(data, self.key.sign(data), manifest())
        self.run_gate(fetcher, manifest())
        self.assertIn("?gate=", fetcher.requests[0])
        self.assertTrue(all("?" not in url for url in fetcher.requests[1:]))

    def test_verify_waits_for_this_build_then_reports_time(self) -> None:
        old, new = b"old db", b"new db"
        generations = [
            {"arch-repo/x86_64/mason.db": old, "arch-repo/x86_64/mason.db.sig": self.key.sign(old)},
            {"arch-repo/x86_64/mason.db": new, "arch-repo/x86_64/mason.db.sig": self.key.sign(old)},
            {"arch-repo/x86_64/mason.db": new, "arch-repo/x86_64/mason.db.sig": self.key.sign(new)},
        ]
        fetcher = SiteFetcher(generations[0])
        ticks = iter(range(100))

        def advance(_: float) -> None:
            fetcher.files = generations[min(len(generations) - 1, generations.index(fetcher.files) + 1)]

        settled = wait_until_coherent(
            "https://example.test/arch-repo/",
            {"x86_64": hashlib.sha256(new).hexdigest()},
            self.key.public,
            self.key.fingerprint,
            deadline=60,
            interval=1,
            fetcher=fetcher,
            clock=lambda: next(ticks),
            sleep=advance,
        )
        self.assertIn("x86_64", settled)

    def test_verify_fails_when_never_coherent(self) -> None:
        old = b"old db"
        fetcher = SiteFetcher(
            {"arch-repo/x86_64/mason.db": old, "arch-repo/x86_64/mason.db.sig": self.key.sign(old)}
        )
        ticks = iter(range(100))
        with self.assertRaisesRegex(RuntimeError, "never matched"):
            wait_until_coherent(
                "https://example.test/arch-repo/",
                {"x86_64": hashlib.sha256(b"new db").hexdigest()},
                self.key.public,
                self.key.fingerprint,
                deadline=5,
                interval=1,
                fetcher=fetcher,
                clock=lambda: next(ticks),
                sleep=lambda _: None,
            )


class DigestTests(unittest.TestCase):
    def test_digests_cover_each_architecture_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory)
            for architecture in ("x86_64", "aarch64"):
                (site / architecture).mkdir()
                (site / architecture / "mason.db").write_bytes(architecture.encode())
            (site / "manifest.json").write_text("{}")
            self.assertEqual(
                database_digests(site),
                {
                    "aarch64": hashlib.sha256(b"aarch64").hexdigest(),
                    "x86_64": hashlib.sha256(b"x86_64").hexdigest(),
                },
            )


if __name__ == "__main__":
    unittest.main()
