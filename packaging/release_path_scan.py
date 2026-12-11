"""Fail a release whose files embed the build machine's user profile path.

Compilers, pip and Rust record absolute build paths; under a user profile those
name the local account. Matches are case-insensitive, either separator, in
ASCII and UTF-16LE. Only file names and counts are reported, never the path.
"""

import argparse
import os
from pathlib import Path
import sys


def needles(profile):
    """Byte patterns for one profile path in the forms binaries store it."""
    text = str(profile).rstrip("\\/")
    if not text:
        raise ValueError("The user profile path is empty")
    forms = {text.replace("/", "\\"), text.replace("\\", "/")}
    return [form.lower().encode(encoding) for form in sorted(forms) for encoding in ("utf-8", "utf-16-le")]


def scan(root, profile):
    """Return {relative file: match count} for files under root that embed profile."""
    patterns = needles(profile)
    found = {}
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        # bytes.lower() folds only ASCII letters, which also covers UTF-16LE text.
        content = path.read_bytes().lower()
        count = sum(content.count(pattern) for pattern in patterns)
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
