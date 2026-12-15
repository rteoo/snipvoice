import importlib.util
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import zipfile

from PIL import Image


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class PackagingExcludeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Path(ROOT, "source", "tests", "tmp").mkdir(exist_ok=True)

    def test_ffmpeg_orchestration_uses_shared_lame_prefix(self):
        path = os.path.join(ROOT, "packaging", "clean_audio_runtime.py")
        spec = importlib.util.spec_from_file_location("clean_audio_runtime_orchestration", path)
        recipe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(recipe)
        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            root = Path(temporary_directory)
            source = root / "ffmpeg-source"
            source.mkdir()
            prefix = root / "prefix"
            with mock.patch.object(recipe.platform, "system", return_value="Linux"):
                command = recipe.ffmpeg_configure_command(source, prefix, prefix, os.environ.copy())
        cflags = next(value for value in command if value.startswith("--extra-cflags="))
        ldflags = next(value for value in command if value.startswith("--extra-ldflags="))
        self.assertTrue(cflags.endswith("/prefix/include") or cflags.endswith("\\prefix\\include"))
        self.assertTrue(ldflags.endswith("/prefix/lib") or ldflags.endswith("\\prefix\\lib"))
        self.assertIn("--enable-libmp3lame", command)
        self.assertIn("--enable-encoder=libmp3lame", command)
        self.assertIn("--enable-muxer=mp3", command)

    def test_repaired_wheel_must_contain_lame_runtime(self):
        path = os.path.join(ROOT, "packaging", "clean_audio_runtime.py")
        spec = importlib.util.spec_from_file_location("clean_audio_runtime_wheel", path)
        recipe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(recipe)
        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            wheel = Path(temporary_directory) / "av.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                for name in (
                    "av.libs/avcodec.dll", "av.libs/avdevice.dll", "av.libs/avfilter.dll",
                    "av.libs/avformat.dll", "av.libs/avutil.dll", "av.libs/swresample.dll",
                    "av.libs/swscale.dll", "av.libs/libmp3lame-0.dll",
                ):
                    archive.writestr(name, b"synthetic")
            recipe.verify_wheel(wheel)

    def test_lame_architecture_flags_cover_darwin_arm64_and_x64(self):
        path = os.path.join(ROOT, "packaging", "clean_audio_runtime.py")
        spec = importlib.util.spec_from_file_location("clean_audio_runtime_arch", path)
        recipe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(recipe)
        self.assertEqual(
            recipe.lame_architecture_flags("Darwin", "arm64"),
            ("--build=aarch64-apple-darwin", "--host=aarch64-apple-darwin"),
        )
        self.assertEqual(
            recipe.lame_architecture_flags("Darwin", "x86_64"),
            ("--build=x86_64-apple-darwin", "--host=x86_64-apple-darwin"),
        )
        self.assertEqual(recipe.lame_architecture_flags("Windows", "AMD64"), ())

    def test_lame_export_adjustment_only_removes_static_deprecated_symbol(self):
        path = os.path.join(ROOT, "packaging", "clean_audio_runtime.py")
        spec = importlib.util.spec_from_file_location("clean_audio_runtime_symbols", path)
        recipe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(recipe)
        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            root = Path(temporary_directory)
            source = root / "source"
            (source / "include").mkdir(parents=True)
            (source / "include" / "libmp3lame.sym").write_text(
                "lame_init\nlame_init_old\nlame_encode_buffer\n", encoding="ascii",
            )
            build = root / "build"
            build.mkdir()
            filtered = recipe.prepare_lame_export_adjustment(source, build)
            self.assertEqual(
                filtered.read_text(encoding="ascii"),
                "lame_init\nlame_encode_buffer\n",
            )

    def test_windows_clean_audio_recipe_bootstraps_msys2_from_powershell(self):
        path = os.path.join(ROOT, "packaging", "clean_audio_runtime.py")
        spec = importlib.util.spec_from_file_location("clean_audio_runtime", path)
        recipe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(recipe)

        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            msys_root = Path(temporary_directory)
            for relative_path in (
                "usr/bin/sh.exe",
                "usr/bin/make.exe",
                "usr/bin/cygpath.exe",
                "mingw64/bin/gcc.exe",
                "mingw64/bin/nasm.exe",
                "mingw64/bin/pkg-config.exe",
            ):
                executable = msys_root / relative_path
                executable.parent.mkdir(parents=True, exist_ok=True)
                executable.touch()

            with mock.patch.object(recipe.platform, "system", return_value="Windows"):
                with mock.patch.dict(
                    recipe.os.environ,
                    {
                        "PATH": r"C:\Program Files\Git\usr\bin",
                        "SNIPVOICE_MSYS2_ROOT": str(msys_root),
                    },
                    clear=False,
                ):
                    environment = recipe.build_runtime_environment()

        self.assertEqual(environment["MSYSTEM"], "MINGW64")
        path_entries = environment["PATH"].split(os.pathsep)
        self.assertEqual(path_entries[0], str(msys_root / "mingw64" / "bin"))
        self.assertEqual(path_entries[1], str(msys_root / "usr" / "bin"))

    def test_ci_consolidates_platform_native_and_lint_coverage(self):
        path = os.path.join(ROOT, ".github", "workflows", "ci.yml")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()

        matrix = re.findall(
            r'^\s+- os: (ubuntu-latest|windows-latest|macos-latest)$',
            text,
            re.M,
        )
        self.assertEqual(matrix, ["ubuntu-latest", "windows-latest", "macos-latest"])
        self.assertNotIn("\n  lint:", text)
        self.assertNotIn("\n  voice-native:", text)
        self.assertIn("requirements.txt -r requirements-voice.txt", text)
        self.assertIn("python -m ruff check source", text)
        self.assertIn(
            "import sounddevice, soxr, transcribe_cpp, transcribe_cpp_native",
            text,
        )
        self.assertNotIn("transcribe_cpp_native, llama_cpp", text)
        self.assertIn("Run native voice tests without skips", text)
        self.assertEqual(text.count("python -m unittest discover -s tests -q"), 2)
        self.assertLess(
            text.index("Run focused lint"),
            text.index("Install application and native voice dependencies"),
        )

    def test_bundle_prs_are_path_scoped_and_do_not_upload_artifacts(self):
        path = os.path.join(ROOT, ".github", "workflows", "bundles.yml")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()

        self.assertIn("pull_request:\n    paths:", text)
        for required_path in (
            '".github/workflows/bundles.yml"',
            '"packaging/**"',
            '"requirements-release.lock"',
            '"source/native/**"',
        ):
            self.assertIn(required_path, text)
        uploads = text.count("uses: actions/upload-artifact@")
        self.assertEqual(uploads, 3)
        self.assertEqual(text.count("if: github.event_name != 'pull_request'"), uploads)
        self.assertEqual(text.count("retention-days: 14"), uploads)
        # The Windows job also compiles the portable llama.cpp backends.
        self.assertEqual(text.count("timeout-minutes: 60"), 1)
        self.assertEqual(text.count("timeout-minutes: 30"), 1)
        self.assertLess(text.index("timeout-minutes: 60"), text.index("macOS ARM64 bundle"))

    def test_windows_and_macos_scripts_exclude_the_dead_ml_stack(self):
        expected = (
            "torch",
            "torchvision",
            "torchaudio",
            "cv2",
            "transformers",
            "onnxruntime",
            "scipy",
        )
        windows = os.path.join(ROOT, "build_release.bat")
        macos = os.path.join(ROOT, "build_release_macos.sh")
        with open(windows, encoding="utf-8") as handle:
            win_text = handle.read()
        with open(macos, encoding="utf-8") as handle:
            mac_text = handle.read()
        for name in expected:
            self.assertIn(name, win_text, name)
            self.assertIn(name, mac_text, name)
        self.assertNotIn("--exclude-module onnxruntime", win_text)
        self.assertNotIn("--exclude-module onnxruntime", mac_text)
        self.assertIn("--collect-all onnxruntime", win_text)
        self.assertIn("--collect-all onnxruntime", mac_text)
        self.assertIn("build\\voice-vad;voice-vad", win_text)
        self.assertIn("build/voice-vad:voice-vad", mac_text)

    def test_vad_fetch_helper_is_pinned_and_atomic(self):
        path = os.path.join(ROOT, "packaging", "voice_activity_model.py")
        spec = importlib.util.spec_from_file_location("voice_activity_model_fetch", path)
        fetcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fetcher)
        self.assertEqual(fetcher.MODEL_VERSION, "6.2.2")
        self.assertEqual(len(fetcher.MODEL_SHA256), 64)
        self.assertEqual(fetcher.MODEL_COMMIT, "60b7ffa243625ebdc1070275a29f18c87843786a")
        self.assertIn(f"{fetcher.MODEL_COMMIT}/src/silero_vad/data/silero_vad.onnx", fetcher.MODEL_URL)
        self.assertIn(f"{fetcher.MODEL_COMMIT}/LICENSE", fetcher.LICENSE_URL)
        self.assertEqual(len(fetcher.LICENSE_SHA256), 64)

    def test_vad_resolver_checks_hash_before_returning(self):
        path = os.path.join(ROOT, "source", "voice_activity_model.py")
        spec = importlib.util.spec_from_file_location("voice_activity_model_resolver", path)
        resolver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(resolver)
        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            temporary_root = Path(temporary_directory)
            candidate = temporary_root / "build" / "voice-vad" / "silero-vad.onnx"
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b"synthetic-vad")
            with mock.patch.object(resolver, "MODEL_SHA256", resolver._sha256(candidate)):
                source_file = temporary_root / "source" / "voice_activity_model.py"
                source_file.parent.mkdir()
                with mock.patch.object(resolver, "__file__", str(source_file)):
                    self.assertEqual(resolver.verified_model_path(), candidate)

    def test_vad_resolver_frozen_path_fails_closed_for_missing_or_tampered_asset(self):
        path = os.path.join(ROOT, "source", "voice_activity_model.py")
        spec = importlib.util.spec_from_file_location("voice_activity_model_frozen", path)
        resolver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(resolver)
        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            meipass = Path(temporary_directory)
            with mock.patch.object(resolver.sys, "frozen", True, create=True), \
                    mock.patch.object(resolver.sys, "_MEIPASS", str(meipass), create=True):
                with self.assertRaisesRegex(FileNotFoundError, "missing"):
                    resolver.verified_model_path()
                frozen_model = meipass / "voice-vad" / "silero-vad.onnx"
                frozen_model.parent.mkdir()
                frozen_model.write_bytes(b"tampered")
                with self.assertRaisesRegex(ValueError, "hash"):
                    resolver.verified_model_path()

    def test_vad_fetch_hash_failure_preserves_existing_destination(self):
        path = os.path.join(ROOT, "packaging", "voice_activity_model.py")
        spec = importlib.util.spec_from_file_location("voice_activity_model_fetch_failure", path)
        fetcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fetcher)

        class Response:
            headers = {"Content-Length": "8"}

            def __init__(self):
                self._read = False

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size):
                if self._read:
                    return b""
                self._read = True
                return b"tampered"

        with tempfile.TemporaryDirectory(dir=os.path.join(ROOT, "source", "tests", "tmp")) as temporary_directory:
            destination = Path(temporary_directory) / "model.onnx"
            destination.write_bytes(b"original")
            with mock.patch.object(fetcher, "urlopen", return_value=Response()):
                with self.assertRaisesRegex(RuntimeError, "hash"):
                    fetcher.fetch_asset("https://example.invalid/model", destination, sha256="0" * 64)
            self.assertEqual(destination.read_bytes(), b"original")
            self.assertEqual(list(destination.parent.glob(".model.onnx.*")), [])

    def test_macos_declares_microphone_usage(self):
        path = os.path.join(ROOT, "build_release_macos.sh")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.count("plutil -replace NSMicrophoneUsageDescription"), 1)

    def test_release_requires_and_collects_the_complete_voice_runtime(self):
        windows = os.path.join(ROOT, "build_release.bat")
        macos = os.path.join(ROOT, "build_release_macos.sh")
        with open(windows, encoding="utf-8") as handle:
            win_text = handle.read()
        with open(macos, encoding="utf-8") as handle:
            mac_text = handle.read()
        for text in (win_text, mac_text):
            self.assertIn("VOICE_COLLECT_ARGS", text)
            for package in ("av", "onnxruntime", "sounddevice", "soxr", "transcribe_cpp", "transcribe_cpp_native"):
                self.assertIn(package, text)
            self.assertIn("--collect-all av", text)
            self.assertIn("--collect-all sounddevice", text)
            self.assertIn("--collect-all soxr", text)
            self.assertIn("--copy-metadata soxr", text)
            self.assertIn("THIRD_PARTY_NOTICES.md", text)
            self.assertIn("--collect-all transcribe_cpp", text)
            self.assertIn("--collect-all transcribe_cpp_native", text)
            self.assertIn("--voice-runtime-probe", text)
            self.assertIn("--collect-all llama_cpp", text)
            self.assertIn("--summary-runtime-probe", text)

    def test_release_bundles_the_application_license(self):
        windows = os.path.join(ROOT, "build_release.bat")
        macos = os.path.join(ROOT, "build_release_macos.sh")
        with open(windows, encoding="utf-8") as handle:
            win_text = handle.read()
        with open(macos, encoding="utf-8") as handle:
            mac_text = handle.read()
        self.assertIn('--add-data "%REPO_DIR%\\LICENSE;."', win_text)
        self.assertIn('--add-data "$REPO_DIR/LICENSE:."', mac_text)

    def test_windows_build_fails_early_when_tcl_tk_cannot_initialize(self):
        path = os.path.join(ROOT, "build_release.bat")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()

        tcl_preflight = 'python -c "import tkinter; tkinter.Tcl()"'
        self.assertIn(tcl_preflight, text)
        self.assertLess(text.index(tcl_preflight), text.index("python -m PyInstaller"))

    def test_runtime_probe_covers_the_desktop_and_voice_imports(self):
        path = os.path.join(ROOT, "source", "voice_runtime_probe.py")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        for package in ("tkinter", "av", "sounddevice", "soxr", "transcribe_cpp_native"):
            self.assertIn(f"import {package}", text)
        self.assertIn("probe_summary_isolation()", text)

    def test_summary_runtime_probe_requires_packaged_llama_cpp(self):
        path = os.path.join(ROOT, "source", "summary_runtime_probe.py")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("from llama_cpp import Llama", text)

    def test_windows_preflight_isolates_the_two_ggml_runtimes(self):
        path = os.path.join(ROOT, "build_release.bat")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn('python -c "import llama_cpp"', text)
        self.assertNotIn("transcribe_cpp_native, llama_cpp", text)

    def test_entrypoint_runs_the_probe_before_desktop_imports(self):
        path = os.path.join(ROOT, "source", "snipvoice.pyw")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        probe_call = "\nrun_voice_runtime_probe_if_requested()\n"
        self.assertLess(text.index(probe_call), text.index("import platform_support"))
        summary_probe = "\nrun_summary_runtime_probe_if_requested()\n"
        self.assertLess(text.index(summary_probe), text.index("import platform_support"))
        worker = "\nrun_summary_worker_if_requested()\n"
        self.assertLess(text.index(worker), text.index("import platform_support"))

    def test_voice_build_dependencies_are_version_pinned(self):
        path = os.path.join(ROOT, "source", "requirements-voice.txt")
        with open(path, encoding="utf-8") as handle:
            requirements = {
                line.strip()
                for line in handle
                if line.strip() and not line.lstrip().startswith("#")
            }
        self.assertEqual(
            requirements,
            {
                "sounddevice==0.5.5",
                "onnxruntime==1.31.0",
                "soxr==1.1.0",
                "transcribe-cpp==0.1.3",
                "transcribe-cpp-native==0.1.3",
                "numpy==2.5.3",
                "diskcache==5.6.3",
                "jinja2==3.1.6",
                "typing-extensions==4.16.0",
            },
        )

    def test_release_tags_build_native_runtimes_without_the_cache(self):
        with open(os.path.join(ROOT, ".github", "workflows", "bundles.yml"), encoding="utf-8") as handle:
            workflow = handle.read()
        restores = re.findall(r"- name: Restore [^\n]+\n\s+id: (\S+)\n\s+if: (.+)\n\s+uses: actions/cache@", workflow)
        self.assertEqual(sorted(step for step, _ in restores),
                         ["audio-cache", "audio-cache", "llama-cache", "llama-cache"])
        self.assertEqual({condition for _, condition in restores}, {"github.ref_type != 'tag'"})
        for step in ("audio-cache", "llama-cache"):
            self.assertEqual(workflow.count(f"if: steps.{step}.outputs.cache-hit != 'true'"),
                             3 if step == "llama-cache" else 2)

    def test_release_builds_pyav_from_the_clean_audio_recipe(self):
        workflow = os.path.join(ROOT, ".github", "workflows", "bundles.yml")
        recipe = os.path.join(ROOT, "packaging", "clean_audio_runtime.py")
        with open(workflow, encoding="utf-8") as handle:
            workflow_text = handle.read()
        with open(recipe, encoding="utf-8") as handle:
            recipe_text = handle.read()

        self.assertEqual(workflow_text.count("python packaging/clean_audio_runtime.py"), 2)
        with open(
            os.path.join(ROOT, "source", "requirements-voice.txt"), encoding="utf-8"
        ) as handle:
            voice_requirements = handle.read()
        self.assertNotIn("av==18.1.0", voice_requirements)
        for flag in (
            "--disable-static",
            "--enable-shared",
            "--disable-gpl",
            "--disable-nonfree",
            "--disable-version3",
            "--disable-autodetect",
            "--disable-everything",
            "--disable-network",
            "--enable-protocol=file",
            "--enable-libmp3lame",
            "--enable-encoder=libmp3lame",
            "--enable-muxer=mp3",
            "--enable-filter=abuffer,abuffersink,aformat,anull,aresample",
        ):
            self.assertIn(flag, recipe_text)
        self.assertIn('LAME_VERSION = "3.100"', recipe_text)
        self.assertIn("LAME_SHA256 =", recipe_text)
        self.assertIn("LAME-configure.txt", recipe_text)
        for forbidden_library in ("libx264", "libx265", "libfdk-aac"):
            self.assertNotIn(f'"--enable-{forbidden_library}"', recipe_text)

        with open(
            os.path.join(ROOT, ".github", "workflows", "ci.yml"), encoding="utf-8"
        ) as handle:
            quality_workflow = handle.read()
        self.assertNotIn('python -c "import av,', quality_workflow)

    def test_packaged_probe_rejects_non_clean_ffmpeg(self):
        probe = os.path.join(ROOT, "source", "voice_runtime_probe.py")
        validator = os.path.join(ROOT, "source", "clean_ffmpeg_runtime.py")
        with open(probe, encoding="utf-8") as handle:
            probe_text = handle.read()
        with open(validator, encoding="utf-8") as handle:
            validator_text = handle.read()
        self.assertIn("verify_clean_ffmpeg_runtime(av)", probe_text)
        self.assertIn('"--disable-everything"', validator_text)
        self.assertIn('"--enable-gpl"', validator_text)

    def test_release_bundles_clean_ffmpeg_compliance_materials(self):
        for filename in ("build_release.bat", "build_release_macos.sh"):
            with open(os.path.join(ROOT, filename), encoding="utf-8") as handle:
                text = handle.read()
            self.assertIn("SNIPVOICE_FFMPEG_COMPLIANCE_DIR", text)
            self.assertIn("THIRD_PARTY_LICENSES/FFmpeg", text.replace("\\", "/"))

    def test_bundle_tool_is_pinned_separately(self):
        path = os.path.join(ROOT, "source", "requirements-build.txt")
        with open(path, encoding="utf-8") as handle:
            requirements = [
                line.strip()
                for line in handle
                if line.strip() and not line.lstrip().startswith("#")
            ]
        self.assertEqual(requirements, ["pyinstaller==6.22.3"])

    def test_clean_audio_build_toolchain_is_pinned(self):
        path = os.path.join(ROOT, "packaging", "requirements-build.txt")
        with open(path, encoding="utf-8") as handle:
            requirements = {
                line.strip()
                for line in handle
                if line.strip() and not line.lstrip().startswith("#")
            }
        self.assertEqual(
            requirements,
            {
                "setuptools==84.1.0", "Cython==3.3.0", "wheel==0.48.0",
                "scikit-build-core==1.1.1",
                'delvewheel==1.13.0; sys_platform == "win32"',
                'delocate==0.13.0; sys_platform == "darwin"',
            },
        )

    def test_release_metadata_is_synchronized(self):
        paths = {
            "source": os.path.join(ROOT, "source", "snipvoice.pyw"),
            "installer": os.path.join(ROOT, "installer", "snipvoice.iss"),
            "workflow": os.path.join(ROOT, ".github", "workflows", "bundles.yml"),
        }
        texts = {}
        for name, path in paths.items():
            with open(path, encoding="utf-8") as handle:
                texts[name] = handle.read()

        source_version = re.search(r'^APP_VERSION = "([^"]+)"$', texts["source"], re.M)
        installer_version = re.search(r'^#define MyAppVersion "([^"]+)"$', texts["installer"], re.M)
        workflow_version = re.search(r'^  SNIPVOICE_VERSION: "([^"]+)"$', texts["workflow"], re.M)
        version = "1.6.0"
        for declared in (source_version, installer_version, workflow_version):
            self.assertEqual(declared.group(1), version)
        self.assertIn(f'Version: {version}\nChannel: stable', texts["source"])
        self.assertIn('RELEASE_CHANNEL = "stable"', texts["source"])
        self.assertIn('#define MyAppChannel "stable"', texts["installer"])
        self.assertIn('SNIPVOICE_CHANNEL: "stable"', texts["workflow"])
        self.assertIn(f'SNIPVOICE_RELEASE_LABEL: "{version}"', texts["workflow"])
        self.assertIn('#else\n  #define MyAppDisplayVersion MyAppVersion\n'
                      '  #define MyInstallerVersion MyAppVersion\n#endif', texts["installer"])
        # The manager window carries the same version in its file properties.
        for parts in (("desktop", "package.json"), ("desktop", "src-tauri", "tauri.conf.json")):
            with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
                self.assertIn(f'"version": "{version}"', handle.read(), parts)
        with open(os.path.join(ROOT, "desktop", "src-tauri", "Cargo.toml"), encoding="utf-8") as handle:
            self.assertIn(f'version = "{version}"', handle.read())
        self.assertIn('installer/Output/SnipvoiceSetup-${{ env.SNIPVOICE_RELEASE_LABEL }}.exe',
                      texts["workflow"])
        self.assertIn("env.SNIPVOICE_CHANNEL == 'stable'", texts["workflow"])

    def test_windows_icon_badge_fills_every_frame(self):
        # Tray, Start and taskbar slots are 16-32 px. A transparent margin
        # there (it was ~9% per side) makes the dark badge read visibly
        # smaller than neighbouring icons.
        ico_path = os.path.join(ROOT, "source", "snipvoice.ico")
        with Image.open(ico_path) as ico:
            for size in sorted(ico.info["sizes"]):
                ico.size = size
                alpha = ico.convert("RGBA").getchannel("A")
                left, top, right, bottom = alpha.point(lambda a: 255 if a > 24 else 0).getbbox()
                self.assertGreaterEqual((right - left) / size[0], 0.95, size)
                self.assertGreaterEqual((bottom - top) / size[1], 0.95, size)

    def test_light_tray_icon_ships_with_windows_builds(self):
        with Image.open(os.path.join(ROOT, "source", "snipvoice-tray-light.ico")) as ico:
            self.assertEqual(set(ico.info["sizes"]), {(16, 16), (20, 20), (24, 24), (32, 32)})
        with open(os.path.join(ROOT, "build_release.bat"), encoding="utf-8") as handle:
            self.assertIn('--add-data "%REPO_DIR%\\source\\snipvoice-tray-light.ico;."', handle.read())

    def test_release_icons_cover_desktop_sizes(self):
        png_path = os.path.join(ROOT, "source", "snipvoice-icon.png")
        ico_path = os.path.join(ROOT, "source", "snipvoice.ico")
        icns_path = os.path.join(ROOT, "source", "snipvoice.icns")

        with Image.open(png_path) as png:
            self.assertEqual(png.size, (1024, 1024))
            self.assertEqual(png.mode, "RGBA")
            self.assertEqual(png.getchannel("A").getextrema(), (0, 255))
        with Image.open(ico_path) as ico:
            self.assertTrue({(16, 16), (32, 32), (48, 48), (256, 256)} <= ico.ico.sizes())
        with Image.open(icns_path) as icns:
            sizes = set(icns.info["sizes"])
            self.assertIn((16, 16, 2), sizes)
            self.assertIn((256, 256, 2), sizes)
            self.assertIn((512, 512, 2), sizes)

        with open(os.path.join(ROOT, "build_release_macos.sh"), encoding="utf-8") as handle:
            mac_text = handle.read()
        self.assertIn('ICNS="$REPO_DIR/source/snipvoice.icns"', mac_text)
        self.assertIn("plutil -extract CFBundleIconFile raw", mac_text)
        self.assertIn(
            'BUNDLE_ICON="$STAGED_APP/Contents/Resources/$BUNDLE_ICON_NAME"',
            mac_text,
        )


if __name__ == "__main__":
    unittest.main()
