import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from meeting_store import MeetingStore, SEGMENT_SECONDS, TrackUnavailableError


class MeetingStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_root = Path(__file__).resolve().parent / "tmp"
        cls.tmp_root.mkdir(exist_ok=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=self.tmp_root)
        self.store = MeetingStore(self.temp.name)
        self.session = self.store.begin({"microphone": {"mode": "default"}}, "Reunião teste")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def event(track="microphone", timestamp=0.0, sequence=0, frames=4, rate=4, channels=1):
        return {
            "type": "audio",
            "generation": 1,
            "track": track,
            "rate": rate,
            "channels": channels,
            "frames": frames,
            "timestamp": timestamp,
            "sequence": sequence,
        }

    def test_begin_has_versioned_metadata_and_separate_tracks(self):
        item = self.store.get(self.session)
        self.assertEqual(item["schema_version"], 1)
        self.assertEqual(item["status"], "recording")
        self.assertEqual(item["settings"]["microphone"]["mode"], "default")
        self.assertEqual(item["tracks"], {})
        self.assertEqual(item["events"], [])

    def test_audio_round_trip_and_bounded_segment_metadata(self):
        payload = struct.pack("<4f", 0.1, -0.2, 0.3, -0.4)
        self.store.append_audio(self.session, self.event(), payload)
        self.store.append_audio(self.session, self.event(sequence=1, timestamp=1.0), payload)
        values = list(self.store.iter_audio(self.session))
        self.assertEqual([entry[0]["sequence"] for entry in values], [0, 1])
        self.assertEqual([entry[1] for entry in values], [payload, payload])
        track = self.store.get(self.session)["tracks"]["microphone"]
        self.assertEqual(track["segments"][0]["bytes"], len(payload) * 2)
        self.assertEqual(track["segments"][0]["events"], 2)

    def test_audio_iteration_resolves_the_session_folder_once_and_closes_segments(self):
        payload = struct.pack("<4f", 0.1, -0.2, 0.3, -0.4)
        for sequence in range(200):
            self.store.append_audio(self.session, self.event(timestamp=sequence * 1.0, sequence=sequence), payload)
        self.store.finish(self.session)
        real = os.path.realpath
        with mock.patch("os.path.realpath", side_effect=real) as resolve:
            values = list(self.store.iter_audio(self.session))
        self.assertEqual(len(values), 200)
        self.assertTrue(all(entry[1] == payload for entry in values))
        # Long exports read tens of thousands of blocks; containment is
        # checked per iteration, not per block.
        self.assertLess(resolve.call_count, 20)
        segments = self.store.get(self.session)["tracks"]["microphone"]["segments"]
        self.assertGreater(len(segments), 1, "The fixture must cross a segment boundary")
        for segment in segments:
            # An open handle would block this rename on Windows.
            path = Path(self.temp.name, self.session, segment["path"])
            path.rename(path.with_suffix(".moved"))
            path.with_suffix(".moved").rename(path)

    def test_live_append_does_not_resolve_the_session_folder_per_block(self):
        payload = struct.pack("<4f", 0.1, -0.2, 0.3, -0.4)
        self.store.append_audio(self.session, self.event(), payload)
        real = os.path.realpath
        with mock.patch("os.path.realpath", side_effect=real) as resolve:
            for sequence in range(1, 101):
                self.store.append_audio(self.session, self.event(timestamp=sequence * 1.0, sequence=sequence), payload)
        self.assertEqual(resolve.call_count, 0)
        self.store.finish(self.session)
        with mock.patch("os.path.realpath", side_effect=real) as resolve:
            self.store.get(self.session)
            list(self.store.iter_audio(self.session))
        self.assertGreater(resolve.call_count, 0, "A finished session is validated again")
        self.assertEqual(len(list(self.store.iter_audio(self.session))), 101)

    def test_abandoned_audio_iteration_releases_its_segment(self):
        payload = struct.pack("<4f", 0.1, -0.2, 0.3, -0.4)
        self.store.append_audio(self.session, self.event(), payload)
        self.store.append_audio(self.session, self.event(sequence=1, timestamp=1.0), payload)
        self.store.finish(self.session)
        reader = self.store.iter_audio(self.session)
        next(reader)
        reader.close()
        segment = self.store.get(self.session)["tracks"]["microphone"]["segments"][0]
        path = Path(self.temp.name, self.session, segment["path"])
        path.rename(path.with_suffix(".moved"))

    def test_tracks_rotate_at_fixed_duration_and_format_change(self):
        payload = b"\0" * (4 * 4)
        self.store.append_audio(self.session, self.event(frames=120, rate=4), payload=b"\0" * 480)
        self.store.append_audio(self.session, self.event(timestamp=30.0, sequence=1, frames=4, rate=4), payload)
        self.store.append_audio(self.session, self.event(timestamp=31.0, sequence=2, rate=8, frames=8), b"\0" * 32)
        segments = self.store.get(self.session)["tracks"]["microphone"]["segments"]
        self.assertEqual(len(segments), 3)
        self.assertEqual(segments[0]["duration"], SEGMENT_SECONDS)
        self.assertEqual(segments[2]["rate"] if "rate" in segments[2] else 8, 8)

    def test_system_track_and_gap_event_are_preserved(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(track="system"), payload)
        self.store.add_event(self.session, {"type": "gap", "track": "microphone", "timestamp": 2.0, "duration": 0.5, "sequence": 1, "reason": "device lost"})
        item = self.store.get(self.session)
        self.assertIn("system", item["tracks"])
        self.assertEqual(item["events"][1]["type"], "gap")
        self.assertEqual(item["duration"], 2.5)

    def test_native_position_diagnostics_survive_journal_reopening(self):
        position = 2**63 + 480
        diagnostics = [
            {"type": "gap", "track": "system", "timestamp": 1.0,
             "reason": "native_discontinuity", "buffer_flags": 1,
             "packet_frames": 480, "sample_rate": 48000,
             "device_position": position, "expected_device_position": position - 480,
             "qpc_timestamp": 1.01, "sample_timestamp": 1.0},
            {"type": "gap", "track": "system", "timestamp": 2.0,
             "reason": "native_timestamp_error", "buffer_flags": 4,
             "packet_frames": 480, "sample_rate": 48000,
             "device_position": None, "expected_device_position": None},
        ]
        for event in diagnostics:
            self.store.add_event(self.session, event)
        self.store.finish(self.session)

        reopened = MeetingStore(self.temp.name)

        self.assertEqual(list(reopened.iter_events(self.session)), diagnostics)
        self.assertEqual(reopened.get(self.session)["events"], diagnostics)

    def test_start_offset_filters_audio_without_loading_everything(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(sequence=0, timestamp=0), payload)
        self.store.append_audio(self.session, self.event(sequence=1, timestamp=5), payload)
        self.assertEqual([e[0]["timestamp"] for e in self.store.iter_audio(self.session, start=1)], [5])

    def test_crash_recovery_rebuilds_from_valid_journal_prefix(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(), payload)
        metadata_path = Path(self.temp.name) / self.session / "metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["events"] = []
        metadata["tracks"] = {}
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        with open(Path(self.temp.name) / self.session / "events.journal", "ab") as handle:
            handle.write(b"SVJ1\x10\x00")
        recovered = MeetingStore(self.temp.name)
        item = recovered.get(self.session)
        self.assertEqual(len(item["events"]), 1)
        self.assertEqual(list(recovered.iter_audio(self.session))[0][1], payload)

    def test_legacy_text_only_events_do_not_require_an_audio_journal(self):
        self.store.finish(self.session)
        (Path(self.temp.name) / self.session / "events.journal").unlink()
        self.assertEqual(list(self.store.iter_events(self.session)), [])

    def test_missing_journal_for_saved_audio_is_not_legacy_event_fallback(self):
        self.store.append_audio(self.session, self.event(), b"\0" * 16)
        self.store.finish(self.session)
        (Path(self.temp.name) / self.session / "events.journal").unlink()
        with self.assertRaises(FileNotFoundError):
            list(self.store.iter_events(self.session))
        with self.assertRaises(FileNotFoundError):
            self.store.audio_payloads_complete(self.session)

    def test_journal_read_errors_are_not_treated_as_empty_audio(self):
        self.store.append_audio(self.session, self.event(), b"\0" * 16)
        journal = Path(self.temp.name) / self.session / "events.journal"
        original_open = open

        def denied(path, *args, **kwargs):
            if os.fspath(path) == str(journal):
                raise PermissionError("synthetic journal access failure")
            return original_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=denied):
            with self.assertRaises(PermissionError):
                list(self.store.iter_audio(self.session))
            with self.assertRaises(PermissionError):
                self.store.audio_payloads_complete(self.session)

    def test_transient_journal_error_defers_startup_recovery_without_replacing_metadata(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(), payload)
        journal = Path(self.temp.name) / self.session / "events.journal"
        metadata = journal.with_name("metadata.json")
        before = metadata.read_bytes()
        original_open = open

        def denied(path, *args, **kwargs):
            if os.fspath(path) == str(journal):
                raise PermissionError("synthetic journal access failure")
            return original_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=denied):
            MeetingStore(self.temp.name)
        self.assertEqual(metadata.read_bytes(), before)
        recovered = MeetingStore(self.temp.name)
        self.assertEqual(recovered.get(self.session)["status"], "interrupted")
        self.assertEqual(list(recovered.iter_audio(self.session))[0][1], payload)
        self.assertGreater(recovered.get(self.session)["duration"], 0)

    def test_transient_source_stat_error_also_defers_recovery(self):
        self.store.append_audio(self.session, self.event(), b"\0" * 16)
        metadata = Path(self.temp.name) / self.session / "metadata.json"
        before = metadata.read_bytes()
        with mock.patch("meeting_store.os.path.getsize", side_effect=PermissionError("synthetic source access failure")):
            MeetingStore(self.temp.name)
        self.assertEqual(metadata.read_bytes(), before)
        recovered = MeetingStore(self.temp.name)
        self.assertEqual(recovered.get(self.session)["status"], "interrupted")
        self.assertTrue(list(recovered.iter_audio(self.session)))

    def test_torn_journal_keeps_readable_prefix_but_cannot_certify_cleanup(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(), payload)
        with open(Path(self.temp.name) / self.session / "events.journal", "ab") as handle:
            handle.write(b"SVJ1\x10\x00")
        self.assertEqual(list(self.store.iter_audio(self.session))[0][1], payload)
        with self.assertRaises(ValueError):
            self.store.audio_payloads_complete(self.session)

    def test_cleanly_truncated_journal_cannot_certify_all_saved_audio(self):
        self.store.append_audio(self.session, self.event(), b"\0" * 16)
        journal = Path(self.temp.name) / self.session / "events.journal"
        first_size = journal.stat().st_size
        self.store.append_audio(self.session, self.event(sequence=1, timestamp=1), b"\0" * 16)
        self.store.finish(self.session)
        with open(journal, "r+b") as handle:
            handle.truncate(first_size)
        self.assertFalse(self.store.audio_payloads_complete(self.session))

    def test_unjournaled_audio_bytes_are_never_certified_for_cleanup(self):
        self.store.append_audio(self.session, self.event(), b"\0" * 16)
        with mock.patch.object(self.store, "_append_journal", side_effect=OSError("synthetic journal write failure")):
            with self.assertRaises(OSError):
                self.store.append_audio(self.session, self.event(sequence=1, timestamp=1), b"\1" * 16)
        self.store.finish(self.session, "failed", "synthetic journal write failure")
        self.assertFalse(self.store.audio_payloads_complete(self.session))

    def test_orphaned_segment_survives_recovery_cleanup_checks(self):
        self.store.append_audio(self.session, self.event(), b"\0" * 16)
        orphan = Path(self.temp.name) / self.session / "microphone" / "segment-000001.pcm"
        orphan.write_bytes(b"\1" * 16)
        recovered = MeetingStore(self.temp.name)
        self.assertFalse(recovered.audio_payloads_complete(self.session))
        self.assertEqual(orphan.read_bytes(), b"\1" * 16)

    def test_interrupted_recording_is_marked_without_truncating_audio(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(), payload)
        path = Path(self.temp.name) / self.session / "microphone" / "segment-000000.pcm"
        path.write_bytes(path.read_bytes() + b"orphan")
        recovered = MeetingStore(self.temp.name)
        self.assertEqual(recovered.get(self.session)["status"], "interrupted")
        self.assertTrue(path.read_bytes().endswith(b"orphan"))

    def test_short_write_and_disk_failure_leave_valid_prefix(self):
        payload = b"\0" * 16
        original = self.store._append_segment

        def short_write(path, data):
            with open(path, "ab", buffering=0) as handle:
                handle.write(data[:3])
            raise OSError("disk full")

        with mock.patch.object(self.store, "_append_segment", side_effect=short_write):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.store.append_audio(self.session, self.event(), payload)
        self.assertEqual(list(self.store.iter_audio(self.session)), [])
        self.assertEqual((Path(self.temp.name) / self.session / "microphone" / "segment-000000.pcm").stat().st_size, 3)
        self.assertIsNotNone(original)

    def test_listing_is_paginated_and_searchable(self):
        self.store.finish(self.session)
        other = self.store.begin({}, "Outra reunião")
        self.store.finish(other)
        self.assertEqual(len(self.store.list_sessions(limit=1)), 1)
        self.assertEqual(self.store.list_sessions(query="outra")[0]["id"], other)
        self.assertEqual(self.store.list_sessions(offset=10), [])

    def test_each_transcript_append_syncs_the_revision_and_persists_its_count(self):
        self.store.finish(self.session)
        revision = self.store.begin_revision(self.session, "balanced", "pt-BR")
        path = self.store._revision_path(self.session, revision)
        synced_sizes = []
        fsync = os.fsync

        def track_sync(fd):
            fsync(fd)
            if os.path.samefile(fd, path):
                synced_sizes.append(os.fstat(fd).st_size)

        with mock.patch.object(os, "fsync", side_effect=track_sync):
            for count in (1, 2):
                self.store.add_transcript(self.session, revision, {"text": f"Segment {count}"})
                self.assertEqual(len(synced_sizes), count)
                self.assertEqual(synced_sizes[-1], os.path.getsize(path))
                self.assertEqual(self.store.get(self.session)["revisions"][0]["segments"], count)
        self.store.finish_revision(self.session, revision)

    def test_update_and_transcript_revision_are_additive(self):
        self.store.update(self.session, title="Novo", notes="Pauta", bookmarks=[{"time": 1.0, "label": "início"}])
        revision = self.store.begin_revision(self.session, "balanced", "pt-BR")
        self.store.add_transcript(self.session, revision, {"id": "s1", "start": 0.0, "end": 1.0, "text": "Olá"})
        self.store.finish_revision(self.session, revision)
        item = self.store.get(self.session)
        self.assertEqual(item["title"], "Novo")
        self.assertEqual(list(self.store.get_transcript(self.session, revision))[0]["text"], "Olá")
        self.assertEqual(item["revisions"][0]["status"], "completed")

    def test_event_metadata_tail_is_bounded_and_journal_streams_all(self):
        for sequence in range(1005):
            self.store.add_event(
                self.session,
                {"type": "marker", "track": "microphone", "timestamp": sequence / 10, "sequence": sequence},
            )
        item = self.store.get(self.session)
        self.assertEqual(len(item["events"]), 1000)
        self.assertEqual(len(list(self.store.iter_events(self.session))), 1005)

    def test_summary_checkpoint_failure_keeps_previous_summary(self):
        self.store.save_summary(self.session, {"summary": "anterior", "revision": "r1"})
        with mock.patch("meeting_store.write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.save_summary(self.session, {"summary": "novo", "revision": "r2"})
        self.assertEqual(self.store.get(self.session)["summary"]["summary"], "anterior")

    def test_reviewed_summary_and_notes_survive_regeneration_and_failed_save(self):
        self.store.update(self.session, notes="notes", reviewed_summary="manual review")
        self.store.save_summary(self.session, {"summary": "generated"})
        self.assertEqual(self.store.get(self.session)["reviewed_summary"], "manual review")
        with mock.patch("meeting_store.write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.update(self.session, notes="unsaved")
        self.assertEqual(self.store.get(self.session)["notes"], "notes")

    def test_final_audio_metadata_requires_an_existing_file(self):
        self.store.finish(self.session)
        output = Path(self.temp.name) / "final.wav"
        output.write_bytes(b"RIFF")

        saved = self.store.save_final_audio(self.session, output, voice_boost=True)

        self.assertEqual(saved["path"], str(output.resolve()))
        self.assertTrue(saved["voice_boost"])
        self.assertEqual(self.store.get(self.session)["final_audio"], saved)
        with self.assertRaises(ValueError):
            self.store.save_final_audio(self.session, Path(self.temp.name) / "missing.wav")

    def test_delete_removes_finished_session_but_preserves_exported_audio(self):
        self.store.finish(self.session)
        exported = Path(self.temp.name).parent / f"{self.session}-exported.wav"
        exported.write_bytes(b"RIFF")
        self.addCleanup(exported.unlink, missing_ok=True)
        self.store.save_final_audio(self.session, exported)

        self.assertTrue(self.store.delete(self.session))

        self.assertFalse((Path(self.temp.name) / self.session).exists())
        self.assertTrue(exported.is_file())
        with self.assertRaises(FileNotFoundError):
            self.store.get(self.session)

    def test_delete_rejects_an_active_session(self):
        with self.assertRaisesRegex(ValueError, "andamento"):
            self.store.delete(self.session)
        self.assertTrue((Path(self.temp.name) / self.session).is_dir())

    def test_invalid_paths_and_unknown_schema_are_rejected_read_only(self):
        with self.assertRaises(ValueError):
            self.store.get("../outside")
        with self.assertRaises(ValueError):
            self.store.iter_audio(self.session, track="other")
        path = Path(self.temp.name) / self.session / "metadata.json"
        original = path.read_text(encoding="utf-8")
        metadata = json.loads(original)
        metadata["schema_version"] = 999
        path.write_text(json.dumps(metadata), encoding="utf-8")
        with self.assertRaises(ValueError):
            MeetingStore(self.temp.name).get(self.session)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["schema_version"], 999)

    def test_purged_track_fails_explicitly_without_silent_empty_audio(self):
        payload = b"\0" * 16
        self.store.append_audio(self.session, self.event(), payload)
        self.store.finish(self.session)
        path = Path(self.temp.name) / self.session / "metadata.json"
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata["tracks"]["microphone"].update(
            {"available": False, "raw_removed": True, "purged_at": "2026-09-17T00:00:00Z"}
        )
        path.write_text(json.dumps(metadata), encoding="utf-8")

        with self.assertRaises(TrackUnavailableError) as error:
            list(self.store.iter_audio(self.session, track="microphone"))
        self.assertEqual(error.exception.track, "microphone")
        self.assertIn("restaure", str(error.exception))

    def test_all_tracks_read_rejects_any_canonically_unavailable_track(self):
        self.store.finish(self.session)
        path = Path(self.temp.name) / self.session / "metadata.json"
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata["tracks"] = {"microphone": {"available": False, "segments": []}}
        path.write_text(json.dumps(metadata), encoding="utf-8")

        with self.assertRaises(TrackUnavailableError) as error:
            list(self.store.iter_audio(self.session))
        self.assertIsNone(error.exception.track)
        self.assertEqual(error.exception.unavailable_tracks, ("microphone",))

    def test_missing_track_keeps_legacy_empty_partial_behavior(self):
        self.store.finish(self.session)
        self.assertEqual(list(self.store.iter_audio(self.session, track="system")), [])


if __name__ == "__main__":
    unittest.main()
