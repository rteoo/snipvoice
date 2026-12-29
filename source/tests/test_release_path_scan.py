"""Release scan that keeps build-machine profile paths out of shipped files."""

import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock


TMP_ROOT = Path(__file__).parent / "tmp"
REPO = Path(__file__).resolve().parents[2]
specification = importlib.util.spec_from_file_location("release_path_scan", REPO / "packaging/release_path_scan.py")
scanner = importlib.util.module_from_spec(specification)
specification.loader.exec_module(scanner)
PROFILE = "C:\\Users\\Synthetic User"


class ReleasePathScanTests(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=TMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def run_main(self, *arguments, environment=None):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(scanner.os.environ, environment or {}, clear=True), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = scanner.main([str(self.root), *arguments])
        return code, output.getvalue(), errors.getvalue()

    def test_finds_every_stored_form_of_the_profile_path(self):
        self.write("lib/a.dll", b"\x00C:/users/synthetic user/build/src/a.c\x00")
        self.write("lib/b.exe", b"\x00c:\\USERS\\Synthetic User\\.cargo\\registry\x00")
        self.write("c.json", "C:\\Users\\Synthetic User\\x".encode("utf-16-le"))
        self.write("clean.dll", b"C:\\Users\\Other\\build ~\\.cargo\\registry")
        self.assertEqual(scanner.scan(self.root, PROFILE + "\\"), {"c.json": 1, "lib/a.dll": 1, "lib/b.exe": 1})

    def test_cli_fails_without_printing_the_profile_path(self):
        self.write("_internal/llama.dll", b"C:/Users/Synthetic User/w/vendor/ggml.c")
        code, output, errors = self.run_main(environment={"USERPROFILE": PROFILE})
        self.assertEqual(code, 1)
        self.assertIn("_internal/llama.dll", errors)
        self.assertNotIn("Synthetic", output + errors)

    def test_scans_across_reads_without_loading_the_file(self):
        raw = PROFILE.upper().encode() + PROFILE.replace("\\", "/").encode("utf-16-le")
        self.write("binary", raw * 3)
        with mock.patch.object(scanner, "BLOCK_SIZE", 7, create=True), \
             mock.patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")):
            self.assertEqual(scanner.scan(self.root, PROFILE), {"binary": 6})

    def test_overlapping_prefixes_match_nonoverlapping_byte_counts(self):
        raw = b"ababababa" * 3
        self.write("binary", raw)
        expected = sum(raw.count(pattern) for pattern in scanner.needles("aba"))
        for size in range(1, 12):
            with mock.patch.object(scanner, "BLOCK_SIZE", size, create=True):
                self.assertEqual(scanner.scan(self.root, "aba"), {"binary": expected})

    def test_cli_passes_a_clean_tree(self):
        self.write("Snipvoice.exe", b"/rustc/0123/library/core/src/panic.rs ~\\.cargo\\registry")
        code, output, _ = self.run_main("--profile", PROFILE)
        self.assertEqual(code, 0)
        self.assertIn("passed", output)

    def test_hosted_ci_skips_its_public_runner_profile_but_not_an_explicit_one(self):
        self.write("config.log", b"C:\\Users\\Synthetic User\\a")
        code, output, _ = self.run_main(environment={"GITHUB_ACTIONS": "true", "USERPROFILE": PROFILE})
        self.assertEqual((code, "skipped" in output), (0, True))
        code, _, _ = self.run_main("--profile", PROFILE, environment={"GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 1)

    def test_release_build_strips_pip_paths_and_scans_before_any_probe(self):
        release = (REPO / "build_release.bat").read_text("utf-8")
        scan = release.index("packaging\\release_path_scan.py")
        self.assertLess(release.index("direct_url.json"), scan)
        self.assertLess(release.index("-m PyInstaller"), scan)
        self.assertLess(scan, release.index("--voice-runtime-probe"))
        manager = (REPO / "desktop/build_manager.bat").read_text("utf-8")
        self.assertLess(manager.index("CARGO_ENCODED_RUSTFLAGS=--remap-path-prefix=%USERPROFILE%=~"),
                        manager.index("tauri build"))


if __name__ == "__main__":
    unittest.main()
