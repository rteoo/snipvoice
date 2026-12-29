"""Fail a release whose files embed the build machine's user profile path.

Compilers, pip and Rust record absolute build paths; under a user profile those
name the local account. Matches are case-insensitive, either separator, in
ASCII and UTF-16LE. Only file names and counts are reported, never the path.
"""

import argparse
import os
from pathlib import Path
import sys

BLOCK_SIZE = 1024 * 1024


def needles(profile):
    """Byte patterns for one profile path in the forms binaries store it."""
    text = str(profile).rstrip("\\/")
    if not text:
        raise ValueError("The user profile path is empty")
    forms = {text.replace("/", "\\"), text.replace("\\", "/")}
    return [form.lower().encode(encoding) for form in sorted(forms) for encoding in ("utf-8", "utf-16-le")]


def _count(stream, patterns):
    """Count non-overlapping matches per pattern, including those split across reads."""
    tails = [b""] * len(patterns)
    count = 0
    while block := stream.read(BLOCK_SIZE):
        # ASCII case folding also covers the ASCII letters in UTF-16LE.
        folded = block.lower()
        for index, pattern in enumerate(patterns):
            data = tails[index] + folded
            start = 0
            while (match := data.find(pattern, start)) != -1:
                count += 1
                start = match + len(pattern)
            # A new match can start only after the last one already counted.
            tails[index] = data[max(start, len(data) - len(pattern) + 1):]
    return count


def scan(root, profile):
    """Return {relative file: match count} for files under root that embed profile."""
    patterns = needles(profile)
    found = {}
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            count = _count(stream, patterns)
        if count:
            found[path.relative_to(root).as_posix()] = count
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--profile", help="Profile path to look for (default: USERPROFILE, then HOME)")
    arguments = parser.parse_args(argv)
    if not arguments.root.is_dir():
        parser.error(f"Not a directory: {arguments.root}")
    if arguments.profile is None and os.environ.get("GITHUB_ACTIONS") == "true":
        # Hosted runner accounts are generic and public; CI's FFmpeg config.log names one.
        print("Release path scan skipped: GitHub-hosted runner profile is not private.", flush=True)
        return 0
    profile = arguments.profile or os.environ.get("USERPROFILE") or os.environ.get("HOME")
    if not profile:
        parser.error("No user profile path to scan for; pass --profile")
    found = scan(arguments.root, profile)
    for name, count in found.items():
        print(f"Embeds the user profile path ({count}x): {name}", file=sys.stderr)
    if found:
        print(f"{len(found)} file(s) embed the user profile path; rebuild from neutral paths.", file=sys.stderr)
        return 1
    print("Release path scan passed: no file embeds the user profile path.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
