# SnipVoice

<p align="center">
  <img src="source/snipvoice-icon.png" width="128" alt="SnipVoice app icon">
</p>

<p align="center">
  A local-first voice dictation and meeting recorder for Windows and macOS,
  with separate microphone and system-audio tracks.
</p>

<p align="center">
  <a href="https://github.com/rteoo/snipvoice/actions/workflows/ci.yml"><img src="https://github.com/rteoo/snipvoice/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://github.com/rteoo/snipvoice/releases/tag/v1.3.0"><img src="https://img.shields.io/badge/stable-v1.3.0-blue.svg" alt="Stable v1.3.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT license"></a>
</p>

Hold a shortcut, speak, and release, or choose handsfree Start / Stop and press
the shortcut once to start and again to stop. SnipVoice transcribes with an installed
local model and inserts the result at the cursor target captured when recording
started. It can also record meetings from the microphone, speaker output, or
both, while keeping capture recoverable until the final MP3 is verified.

SnipVoice is the standalone voice companion extracted from
[Sniptype](https://github.com/rteoo/sniptype). It has separate settings, models,
recordings, shortcuts, process identity, and installers.

## Highlights

- Local dictation with Hold to talk or handsfree Start / Stop, configurable shortcuts, and languages.
- Brazilian Portuguese (default) or US English interface, switchable in **Configurações > Geral > Idioma** without restarting.
- System-aware light and dark appearance, with explicit Light/Dark overrides.
- Separate microphone and selected speaker-output recording on Windows and macOS.
- Independent microphone/system toggles, live two-track waveforms, and OS-default or manually pinned endpoints.
- Crash-recoverable segmented audio, explicit gaps, pause/resume, and partial-session preservation.
- Atomic final MP3 recording with local capture recovery until finalization.
- Meeting library with local search, final-MP3 playback, and transcription revisions.
- WAV, MP3, AAC/M4A, FLAC, OGG, and Opus import plus Markdown and text export.
- Configurable final-audio destination and summary regeneration.
- Readable full-text transcripts by default, with a timestamped view and complete copy/export after recording.
- Automatic local transcription and a choice of local or API-generated summaries.
- Cited summaries through a built-in llama.cpp runtime and downloadable local models.
- Deterministic term corrections and optional literal spoken commands.
- No telemetry, transcript logging, implicit cloud storage, or Sniptype data migration.

## Quick start

Download the package for your platform from the
[stable v1.3.0 release](https://github.com/rteoo/snipvoice/releases/tag/v1.3.0).
To run from source with Python installed:

```powershell
git clone https://github.com/rteoo/snipvoice.git
cd snipvoice\source
python -m pip install -r requirements.txt -r requirements-voice.txt
python ..\packaging\voice_activity_model.py
python snipvoice.pyw
```

The second command fetches the hash-pinned Silero speech detector into
`build/voice-vad`; transcription refuses to run without it.

Local summaries additionally require the
[approved custom llama.cpp wheel](packaging/README.md#local-summary-runtime).
Build/install that wheel with the selected source interpreter; an upstream
`llama-cpp-python` wheel is rejected by the release preflight.

Compressed audio import additionally requires SnipVoice's clean PyAV/FFmpeg
runtime. Build it using [`packaging/README.md`](packaging/README.md); official
release bundles already include it. Do not substitute PyAV's upstream binary
wheel when producing a SnipVoice release.

Use `pythonw snipvoice.pyw` on Windows after setup when you do not need console
output. A fresh profile prepares dictation in the background. Existing profiles
retain their dictation preference.

### Releases and installers

The current stable release is
[`v1.3.0`](https://github.com/rteoo/snipvoice/releases/tag/v1.3.0):

| Platform | Package |
| --- | --- |
| Windows x64 | Per-user installer and portable ZIP |
| macOS 14.4+ ARM64 | Ad-hoc-signed `.app` bundle in a ZIP |

The [`v1.4.0-beta.5`](https://github.com/rteoo/snipvoice/releases/tag/v1.4.0-beta.5)
prerelease transcribes each side of a recording with both sources from its own
track, so lines keep who said them and the call heard through loudspeakers is
not transcribed twice. It includes Whisper Large Turbo and deleted recording
cleanup from beta 4, and the refreshed Windows manager from beta 3. Set
`SNIPVOICE_MANAGER=tk` to return to the classic window; macOS keeps it in this
beta. See the [changelog](CHANGELOG.md#140-beta5---2026-12-07).

Releases before 1.0.0 were renumbered into the 0.x series when SnipVoice
reached its first stable release: 3.0.0–3.3.2 are now 0.3.0–0.6.2, 1.0.0 and
2.0.0 are 0.1.0 and 0.2.0, and the 3.4.0 betas are the 1.0.0 betas. See the
[changelog](CHANGELOG.md) for the full mapping.

The packages are not notarized or publisher-signed. Windows SmartScreen and
macOS Gatekeeper may therefore require the standard manual confirmation on first
launch. The Windows installer uses no administrator rights and installs under
`%LOCALAPPDATA%\Programs\Snipvoice`. Application data stays outside the package.

### What's new in v1.3.0

- The manager, dialogs, and floating controls use the operations-first design system, with clear readiness, progress, failure, and recovery states.
- Processing continues when the manager closes, with safer recording cancellation, library recovery, and deletion.
- Keyboard-first navigation and clearer, selectable transcript and chat content improve the main workflows.

### What's new in v1.2.1

- **Ditado** includes a Voice Commands editor and a choice between Hold to talk and handsfree Start / Stop for voice shortcuts.
- Rapid shortcuts, cancellation, delayed pause/stop commands, and stalled audio queues preserve their order and recover cleanly.
- Native recording transport batches audio packets and drains queued audio on stop; the floating indicator shows recording time, pause, and partial/interrupted state while the manager is hidden.
- Model selectors use descriptive names ordered by quality, and repeated valid summary citations are accepted without allowing unknown references.

### What's new in v1.2.0

- **Biblioteca > Arquivos** provides the verified final MP3 download and text exports. Capture recovery files remain internal.
- Transcription, retry, playback, and clips use the saved final MP3. A final MP3 is required before those actions become available.
- **Configurações > Privacidade** keeps whole-recording trash retention without exposing a separate capture-track deletion policy.
- The final audio is created in a bounded worker and verified before capture recovery files can be cleaned up.
- Recordings use the dictation model by default, and the dictation model leaves memory after 10 idle minutes.

### What's new in v1.1.0

- The manager navigates from a left sidebar, so every page gets the window's full height and most no longer scroll.
- **Gravação** shows setup on the left and the live waveform, meters, clock, and recording controls on the right.
- In **Biblioteca**, search sits above the recording list and the player sits above the transcript, replacing the separate **Ouvir** tab.

### What's new in v1.0.0

- The interface is available in Brazilian Portuguese (default) and US English; switch in **Configurações > Geral > Idioma** without restarting.
- The manager follows the Win Design System in light and dark appearance, with Ctrl+1 to Ctrl+4 to jump between Gravação, Biblioteca, Ditado, and Configurações.
- A three-second source check with live meters runs before recording, and saved recordings replay the final MP3 with seeking.
- Microphone and system selection remain available for capture setup; post-recording audio is presented as one final MP3.

## First use

1. Start SnipVoice and find its icon in the Windows tray or macOS menu bar.
2. Open **Ditado**. When it shows **Ditado pronto**, hold `Ctrl+Alt+Space`, speak, and release to insert the text. The first download requires an internet connection.
3. To record a meeting, open **Gravação** and choose **Iniciar gravação**. The recorder follows the system audio devices. Use **Título e fontes de áudio** in the desktop manager to name the recording or test a different device.
4. Choose **Parar e salvar**. SnipVoice keeps the audio, transcribes it locally and uses your selected summary provider. Open **Biblioteca** to read the result.
5. **Configurações** lets you customize shortcuts, language, appearance, and local models.

Escape cancels active dictation. A failed or interrupted utterance remains in
voice history and can be retried manually without a delayed blind paste.
The compact non-activating indicator stays dark in every theme so recording,
local transcription, and text insertion remain easy to spot without taking
focus from the target application.

## Dictation and commands

The default dictation shortcut is `ctrl+alt+space`. SnipVoice captures the target
before opening the microphone, keeps capture and inference off the keyboard
listener, and restores the target only after transcription completes.

In **Dictation**, choose **Hold to talk** (the default) or **Start / Stop
(Handsfree)**, then **Save and use**. Handsfree starts recording on one shortcut
press and transcribes on the next press; releasing the keys keeps recording.
The mode applies to both voice shortcuts. **Esc** cancels either mode.

Optional spoken commands use `ctrl+alt+shift+space`. Open **Dictation → Voice
Commands → Configure commands…** to add, edit, or remove spoken phrases and
their literal text, then **Save commands**. Commands apply immediately and are
stored privately in `commands.json` under the SnipVoice data directory, for example:

```json
{"hello": "Hello, how can I help?"}
```

Say the exact phrase using the command shortcut and the selected recording mode.
Values are inserted literally. If you edit the JSON file manually, use **More
options → Reload commands** in Dictation. Sniptype libraries and dynamic actions
are deliberately not imported.

## Meetings

The **Gravação**, **Biblioteca**, **Ditado**, and **Configurações** tabs keep meeting
capture independent from dictation inside the main SnipVoice window. Recording
works when dictation is disabled and before any model is installed.

When the main window is minimized or closed to the tray, the floating indicator
shows recording time, pause and saving states, and partial/interrupted capture.
It uses the dictation indicator's non-activating window and leaves keyboard focus
in the meeting application. Reopening the main window hides the recording overlay.

| Capability | Behavior |
| --- | --- |
| Sources | Independently toggle microphone and speaker output during capture |
| Devices | Follow the OS multimedia/communications default or pin a stable endpoint |
| Recovery | Append-only 30-second segments, CRC journal, atomic metadata, interrupted-session repair |
| Workspace | Live source waveforms, pause/resume, meters, title, local search, full-text and timestamped review |
| Playback | Seek by timestamp and play the saved final MP3 through the current OS output |
| Processing | Local transcription, optional API summaries, first-use local model preparation, and durable revisions |
| Files | Timestamp-aligned final MP3 recordings, bounded WAV/MP3/AAC/M4A/FLAC/OGG/Opus import, and text exports |

Selecting an output captures the mix already routed to that device; SnipVoice
does not move another application's audio.

A recording with both sources is transcribed one side at a time, each from its
own track, and the lines are saved in the order they were spoken: the
microphone is your side and the system audio is the call. Silence on either
side is skipped. Through loudspeakers the call also reaches the microphone;
those stretches are left out when the call is clearly the louder of the two,
and the words the microphone repeats from the call at that moment are dropped
from the transcript (the recognizer's original text stays in the revision as
`raw_text`). When the echo is as loud as your voice the recognizer can still
lose words you said over the call. This is a transcript filter, not acoustic echo
cancellation: the recorded audio is unchanged. Voices that share one side are
not told apart. Once the original tracks are removed, transcribing again reads
the mixed final audio and no longer separates the sides.

### Meeting memory: local data model and status

Meeting memory is built around a canonical bundle plus a disposable catalog.
The bundle remains authoritative; SQLite/FTS5 is a rebuildable projection used
for listing and search. Capture never depends on SQLite, the GUI, or a model.

```text
SNIPVOICE_HOME/
├── workspace.json          # profiles, collections, series, privacy defaults
├── library.sqlite          # disposable plaintext search/listing projection
├── retention-ops/          # recoverable retention journals and staging
├── trash/                  # recoverable whole-meeting trash
└── meetings/<session-id>/
    ├── metadata.json       # capture/recovery authority
    ├── annotations.json    # human-owned notes and revision-scoped edits
    ├── events.journal      # audio provenance and recovery journal
    ├── microphone/         # native PCM segments
    ├── system/             # native PCM segments
    ├── transcripts/        # immutable JSONL revisions
    └── reports/            # immutable generated report envelopes
```

The current implementation includes the complete local meeting-memory slice:
report profiles and immutable cited reports, reviewable post-meeting artifacts,
revision-scoped transcript labels/highlights and source clips, single- and
cross-meeting Q&A, collections/tags/people/series, SQLite/FTS5 search and
rebuild, exports, configurable recording consent/privacy, and recoverable
retention with trash and restore. The
controller, GUI, meeting hotkey, and tray routes are wired to these operations.
Physical Tk/tray interaction, native capture, packaged startup, and signing
remain unverified on this host.

The catalog contains sensitive plaintext copied from transcripts, notes, and
reports. Treat `library.sqlite`, its `-wal`/`-shm` sidecars, backups, logs, and
trash as private meeting data. Deleting the catalog loses only the projection;
rebuilding it must not be treated as a deletion mechanism for canonical data.

## Transcription and summary providers

By default, SnipVoice prepares the dictation model at first launch and a local summary model when
there is a transcript to summarize. Local processing reuses compatible models
already in the local cache and downloads missing models from the catalog. Audio
and transcripts stay on this computer. If setup fails offline, the recording
remains available to process again.

To use OpenAI, Anthropic, Google AI Studio (Gemini), or OpenRouter, open the recording settings, choose a provider, enter its model ID and save its API key in the masked field. Choosing that provider authorizes both automatic and manual summaries to send transcript text to it. Provider usage charges and data policies apply. OpenRouter can route the request to the host serving the chosen model. Audio, dictation, transcription, and meeting chat stay on the device. Choose Local to stop sending new summaries. Replace or remove saved keys in the same settings. The OS user credential store protects the keys separately from SnipVoice settings and backups.

Local summaries run inside SnipVoice through llama.cpp. Qwen3.5 2B
Q4_K_M is the recommended default and Qwen3.5 4B favors quality; Gemma 4
E2B/E4B are Google's current options.
Gemma E2B is 3.12 GiB; the higher-capacity E4B is 4.80 GiB and contains about 8B
total parameters. The **Configurações** tab shows the effective and total counts before download.
Downloads use a fixed catalog, stream to a resumable partial
file, and become usable only after their exact size and SHA-256 match.
After a local model is installed, local summary inference makes no network request. Review
cited decisions and action items before using them.

## Data safety and privacy

Settings, optional commands, logs, voice history, capture recovery data, and the default
final-recording folder live under
`~/.snipvoice` by default. **Configurações > Geral > Pasta de dados** moves
that whole folder to another location (for example `D:\snipvoice`): SnipVoice
restarts, copies and verifies every file when the new folder is on another
drive, and only then deletes the old copy. The chosen location is recorded in
`location.json` under `%LOCALAPPDATA%\Snipvoice` (macOS:
`~/Library/Application Support/Snipvoice`; Linux: `~/.config/snipvoice`).
`SNIPVOICE_HOME` overrides both and disables the move controls.

Downloaded models live apart from the data folder, under
`%LOCALAPPDATA%\Snipvoice` by default (macOS: `~/Library/Caches/Snipvoice`;
Linux: `~/.cache/snipvoice`), as plain GGUF files in `voice-models\<model>\`
and `summary-models\<model>\`, each beside a `manifest.json`. Other
compatible apps can open those files directly. **Configurações > Modelos >
Pasta dos modelos** moves them to another folder with the same restart and
verified copy; that folder may be shared with other apps, and only the two
SnipVoice subfolders are written there. A model already present at the
destination is kept and the old copy is left in place. `SNIPVOICE_VOICE_CACHE`
and `SNIPVOICE_SUMMARY_CACHE` override the location per model type and disable
the move controls.

Inactive dictation audio and transcripts expire after 30 days, checked when the
voice controller starts. Set `voice_history_retention_days` in `settings.json`
to an integer from 1 to 3650 to change this period. Active, malformed, and
unrecognized entries are preserved. This applies to existing dictation history;
export anything you want to keep before upgrading. Meeting recordings remain
until the user removes them. Meeting retention keeps whole meetings in
recoverable trash after an explicit preview; capture recovery data is cleaned
only after a verified final MP3. Permanent purge requires a separate
confirmation and cannot be undone. External exports are not deleted by
these operations. Files and the SQLite index are plaintext; use OS disk
encryption and protect the user account. Deleting files on an SSD is not
forensic erasure. There is no telemetry, transcript logging, implicit upload,
or cloud fallback. Initial setup downloads model files from catalog sources.
Summary inference runs on the device unless you explicitly select an API provider.
Do not commit or share live recordings, personal commands, settings, model
files, logs, backups, or the SQLite catalog. Playback is blocked during
recording so SnipVoice does not capture itself.

For the storage contract, backup/restore guidance, downgrade behavior, repair,
exports, and current validation limits, see
[`source/docs/local-meeting-memory-operations.md`](source/docs/local-meeting-memory-operations.md).

## Platform status and limitations

SnipVoice packages Windows x64 and Apple Silicon macOS 14.4+.

- **Windows:** speaker output uses WASAPI loopback. The installer and executable are currently unsigned.
- **macOS:** system audio uses Core Audio taps and requires macOS 14.4+. Microphone, System Audio Recording, Input Monitoring, and Accessibility permissions may be requested. The public bundle is ad-hoc signed and not notarized.
- **Linux:** CI covers portable Python behavior, but no Linux capture helper or desktop package is released.
- **Physical acceptance:** CI compiles both helpers and runs non-recording probes. Real-device capture, endpoint switching, permission recovery, two-hour drift, cross-application insertion, and packaged desktop behavior still need physical-host verification.

## Develop and build

Editable Python source and tests live under [`source/`](source). Run:

```powershell
cd source
python -m unittest discover -s tests -v
cd ..
python -m ruff check source
build_release.bat
build_installer.bat
```

On macOS, run `./build_release_macos.sh`. Build tools must already be installed;
the package workflow uses the pinned requirements in `source/requirements-build.txt`.
Both packagers compile the native helper, bundle the local ASR and llama.cpp runtimes, stage the
result, and run `--voice-runtime-probe`, `--summary-runtime-probe`, and `--meeting-capture-probe` before
promotion. See the [development guide](source/docs/development.md) and
[release validation](source/docs/offline-meeting-validation.md).

Release history is documented in [CHANGELOG.md](CHANGELOG.md).

## Release dependencies

Release Python dependencies are hash-locked in `requirements-release.lock` and
`packaging/requirements-build.lock`; bundle CI installs both with
`--require-hashes`. Regenerate them with `uv pip compile --universal
--python-version 3.12 --generate-hashes`, using the existing source requirements
and packaging requirements as inputs. Native OS packages and SDKs are separate
build inputs; a lockfile alone does not make the whole binary reproducible.

## Windows release preparation

See [RELEASE-WINDOWS.md](RELEASE-WINDOWS.md) for the compliance precondition,
dry run, native installer preparation, artifact verification, and remaining
cross-platform release gates.

## License

SnipVoice is released under the [MIT License](LICENSE). Packaged builds retain
the predecessor copyright notice and include the applicable dependency index in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
