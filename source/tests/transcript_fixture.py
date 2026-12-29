"""Large on-disk transcripts for reader tests in completed sessions."""

import json


def seed_transcript(store, session, profile, language, segments):
    # Active sessions cache metadata and would overwrite the on-disk segment count.
    if store.get(session, include_events=False)["status"] == "recording":
        raise ValueError("Cannot seed a transcript while recording")
    # Reader fixtures write in one pass. Store tests cover add_transcript appends.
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
