"""Large on-disk transcripts for reader tests in completed sessions."""

import json


def seed_transcript(store, session, profile, language, segments):
    # Write the fixture in one pass. Recording tests exercise per-segment durability.
    revision = store.begin_revision(session, profile, language)
    count = 0
    with open(store._revision_path(session, revision), "a", encoding="utf-8", newline="\n") as stream:
        for count, segment in enumerate(segments, 1):
            stream.write(json.dumps(segment, ensure_ascii=False, separators=(",", ":")) + "\n")
    metadata = store._load_metadata(session)
    store._revision(metadata, revision)["segments"] = count
    store._checkpoint_session(session, metadata)
    store.finish_revision(session, revision)
    return revision
