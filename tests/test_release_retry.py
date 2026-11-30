import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import collect_packages
from scripts.collect_packages import download_release, retry


class RetryTests(unittest.TestCase):
    def test_transient_failure_is_retried(self) -> None:
        outcomes = [RuntimeError("release not found"), "ok"]
        sleeps = []

        def action():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        self.assertEqual(retry(action, "lookup", sleep=sleeps.append), "ok")
        self.assertEqual(sleeps, [10])

    def test_persistent_failure_names_the_release(self) -> None:
        def action():
            raise RuntimeError("release not found")

        with self.assertRaisesRegex(
            RuntimeError, "downloading owner/repo v1 failed after 3 attempts: release not found"
        ):
            retry(action, "downloading owner/repo v1", attempts=3, sleep=lambda _: None)

    def test_other_errors_are_not_retried(self) -> None:
        calls = []

        def action():
            calls.append(1)
            raise KeyError("tag_name")

        with self.assertRaises(KeyError):
            retry(action, "lookup", sleep=lambda _: None)
        self.assertEqual(len(calls), 1)


class DownloadTests(unittest.TestCase):
    def fake_gh(self, names: list[str], fail_after: int | None = None):
        def run(arguments: list[str]) -> str:
            directory = Path(arguments[arguments.index("--dir") + 1])
            for index, name in enumerate(names):
                if fail_after is not None and index == fail_after:
                    raise RuntimeError("connection reset")
                (directory / name).write_bytes(name.encode())
            return ""

        return run

    def test_failed_attempt_leaves_no_partial_files(self) -> None:
        names = ["a-1-1-x86_64.pkg.tar.zst", "b-1-1-x86_64.pkg.tar.zst"]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with mock.patch.object(collect_packages, "run", self.fake_gh(names, fail_after=1)):
                with self.assertRaises(RuntimeError):
                    download_release("owner", "repo", "v1", output)
            self.assertEqual(list(output.iterdir()), [])
            with mock.patch.object(collect_packages, "run", self.fake_gh(names)):
                downloaded = download_release("owner", "repo", "v1", output)
            self.assertEqual([path.name for path in downloaded], names)
            self.assertEqual(sorted(path.name for path in output.iterdir()), names)

    def test_collision_with_another_release_moves_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "b-1-1-x86_64.pkg.tar.zst").write_bytes(b"other")
            names = ["a-1-1-x86_64.pkg.tar.zst", "b-1-1-x86_64.pkg.tar.zst"]
            with mock.patch.object(collect_packages, "run", self.fake_gh(names)):
                with self.assertRaisesRegex(RuntimeError, "already collected"):
                    download_release("owner", "repo", "v1", output)
            self.assertEqual([path.name for path in output.iterdir()], ["b-1-1-x86_64.pkg.tar.zst"])


if __name__ == "__main__":
    unittest.main()
