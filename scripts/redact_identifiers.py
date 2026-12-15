#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Deterministic, fail-closed confidential identifier redactor (`Unlisted-1..N`).

Replaces literal confidential strings (longest match first) in a staged text
export, validates JSON detected from content, and fails closed without modifying
any file if a case-insensitive scrub regex remains. Git metadata, symlinks,
binary/opaque files, and unsupported text encodings are rejected.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path


JSON_SUFFIXES = {".ipynb", ".json", ".jsonl", ".ndjson"}
OPAQUE_FORMATS = (
    (b"\xff\xfe\x00\x00", "UTF-32"),
    (b"\x00\x00\xfe\xff", "UTF-32"),
    (b"SQLite format 3\x00", "SQLite"),
    (b"\x1f\x8b", "gzip"),
    (b"PK\x03\x04", "ZIP"),
    (b"BZh", "bzip2"),
    (b"\xfd7zXZ\x00", "XZ"),
    (b"\x28\xb5\x2f\xfd", "Zstandard"),
    (b"7z\xbc\xaf\x27\x1c", "7-Zip"),
    (b"%PDF-", "PDF"),
)
BASE64_TOKEN = re.compile(
    r"(?<![A-Za-z0-9+/_=-])([A-Za-z0-9+/_-]{12,}={0,2})(?![A-Za-z0-9+/_=-])"
)
ALLOWED_CONTROL_CHARACTERS = {"\t", "\n", "\r", "\f"}


class UnsupportedContentError(ValueError):
    pass


class OpaqueContentError(UnsupportedContentError):
    pass


def json_contains_scrub(pattern: re.Pattern[str], obj: object) -> bool:
    if isinstance(obj, str):
        return bool(pattern.search(obj))
    if isinstance(obj, list):
        return any(json_contains_scrub(pattern, item) for item in obj)
    if isinstance(obj, dict):
        return any(
            json_contains_scrub(pattern, k) or json_contains_scrub(pattern, v)
            for k, v in obj.items()
        )
    return False


def parse_json_documents(path: Path, text: str) -> list[object] | None:
    def no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        seen: set[str] = set()
        out: dict[str, object] = {}
        for k, v in pairs:
            if k in seen:
                raise ValueError(f"Duplicate JSON object key: {k!r}")
            seen.add(k)
            out[k] = v
        return out

    stripped = text.strip()
    if not stripped:
        if path.suffix.lower() in JSON_SUFFIXES:
            raise ValueError("Empty JSON file")
        return None

    try:
        return [json.loads(stripped, object_pairs_hook=no_duplicate_keys)]
    except (json.JSONDecodeError, ValueError):
        pass

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) > 1:
        documents: list[object] = []
        try:
            for line in lines:
                documents.append(json.loads(line, object_pairs_hook=no_duplicate_keys))
            return documents
        except (json.JSONDecodeError, ValueError):
            pass

    if path.suffix.lower() in JSON_SUFFIXES or stripped[0] in "[{":
        raise ValueError("Invalid JSON or JSONL content")
    return None


def decode_supported_text(data: bytes) -> tuple[str, str]:
    for magic, label in OPAQUE_FORMATS:
        if data.startswith(magic):
            raise OpaqueContentError(f"Unsupported opaque format: {label}")

    try:
        if data.startswith(b"\xef\xbb\xbf"):
            text, encoding = data.decode("utf-8-sig"), "utf-8-sig"
        elif data.startswith(b"\xff\xfe"):
            text, encoding = data[2:].decode("utf-16-le"), "utf-16-le"
        elif data.startswith(b"\xfe\xff"):
            text, encoding = data[2:].decode("utf-16-be"), "utf-16-be"
        else:
            text, encoding = data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as exc:
        raise UnsupportedContentError("Only UTF-8 or BOM-marked UTF-16 text is supported") from exc

    if any(
        unicodedata.category(char) == "Cc" and char not in ALLOWED_CONTROL_CHARACTERS
        for char in text
    ):
        raise UnsupportedContentError("Text contains unsupported control characters")
    return text, encoding


def encode_supported_text(text: str, encoding: str) -> bytes:
    if encoding == "utf-16-le":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if encoding == "utf-16-be":
        return b"\xfe\xff" + text.encode("utf-16-be")
    return text.encode(encoding)


def decode_base64_token(token: str) -> list[bytes]:
    unpadded = token.rstrip("=")
    if len(unpadded) < 12 or len(unpadded) % 4 == 1:
        return []
    padded = unpadded + ("=" * (-len(unpadded) % 4))
    variants: list[bytes | None] = [None]
    if "-" in token or "_" in token:
        variants.append(b"-_")

    decoded: list[bytes] = []
    for altchars in variants:
        try:
            payload = base64.b64decode(padded, altchars=altchars, validate=True)
        except (binascii.Error, ValueError):
            continue
        if payload and payload not in decoded:
            decoded.append(payload)
    return decoded


def encoded_content_contains_scrub(
    pattern: re.Pattern[str], text: str, depth: int = 0
) -> bool:
    if depth >= 2:
        return False

    for match in BASE64_TOKEN.finditer(text):
        token = match.group(1)
        for payload in decode_base64_token(token):
            try:
                decoded, _ = decode_supported_text(payload)
            except OpaqueContentError:
                if token.endswith("=") or any(char.isdigit() for char in token):
                    raise
                continue
            except UnsupportedContentError:
                continue

            if pattern.search(decoded):
                return True
            try:
                documents = parse_json_documents(Path("encoded"), decoded)
            except ValueError:
                documents = None
            if documents is not None and any(
                json_contains_scrub(pattern, document) for document in documents
            ):
                return True
            if encoded_content_contains_scrub(pattern, decoded, depth + 1):
                return True
    return False


def load_map_entries(cli_maps: list[str], map_file: Path | None) -> list[tuple[str, str]]:
    raw_entries = list(cli_maps)
    if map_file is not None:
        for line in map_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                raw_entries.append(s)
    pairs: list[tuple[str, str]] = []
    for idx, entry in enumerate(raw_entries, start=1):
        src, sep, dst = entry.partition("=>")
        if not sep or not src:
            raise SystemExit(f"Invalid map entry #{idx} (expected FROM=>TO)")
        pairs.append((src, dst))
    pairs.sort(key=lambda item: -len(item[0]))
    return pairs


def on_walk_error(err: OSError) -> None:
    raise SystemExit("Directory traversal failed") from err


def main() -> int:
    ap = argparse.ArgumentParser(description="Redact confidential identifiers in a staged directory.")
    ap.add_argument("--root", type=Path, required=True, help="Staged export directory to redact")
    ap.add_argument("--scrub-regex", required=True, help="Case-insensitive regex that must not remain")
    ap.add_argument("--map", action="append", default=[], help="Literal replacement FROM=>TO")
    ap.add_argument("--map-file", type=Path, default=None, help="File of FROM=>TO lines (avoids shell history)")
    ap.add_argument("--dry-run", action="store_true", help="Verify replacements in memory without writing")
    args = ap.parse_args()

    if args.root.is_symlink():
        raise SystemExit("--root must not be a symlink")
    root = args.root.resolve()
    if not root.is_dir():
        raise SystemExit(f"--root is not a directory: {root}")
    if root.name.casefold() == ".git":
        raise SystemExit("Git metadata is not supported; stage with git archive or a fresh export")

    scrub = re.compile(args.scrub_regex, re.IGNORECASE)
    pairs = load_map_entries(args.map, args.map_file)

    staged_writes: list[tuple[Path, bytes]] = []
    changed_files = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=on_walk_error):
        if any(name.casefold() == ".git" for name in (*dirnames, *filenames)):
            raise SystemExit("Git metadata is not supported; stage with git archive or a fresh export")
        for d in dirnames:
            dpath = Path(dirpath) / d
            if dpath.is_symlink():
                raise SystemExit("Symlinks are not supported in staged exports")
            if scrub.search(d):
                raise SystemExit("Scrub regex matched a directory name")
        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                raise SystemExit("Symlinks are not supported in staged exports")
            if scrub.search(fname):
                raise SystemExit("Scrub regex matched a filename")
            orig = fpath.read_bytes()
            try:
                text, encoding = decode_supported_text(orig)
            except UnsupportedContentError as exc:
                raise SystemExit(
                    "Unsupported binary, opaque, or non-UTF text in staged export"
                ) from exc
            try:
                original_documents = parse_json_documents(fpath, text)
            except ValueError as exc:
                raise SystemExit("Invalid pre-existing JSON/JSONL content in staged export") from exc

            updated = text
            for src, dst in pairs:
                updated = updated.replace(src, dst)
            if scrub.search(updated):
                raise SystemExit("Scrub regex still matches file content")
            try:
                if encoded_content_contains_scrub(scrub, updated):
                    raise SystemExit("Scrub regex still matches encoded file content")
            except OpaqueContentError as exc:
                raise SystemExit("Unsupported opaque encoded content in staged export") from exc

            try:
                updated_documents = parse_json_documents(fpath, updated)
            except ValueError as exc:
                raise SystemExit(
                    "Redaction broke JSON/JSONL syntax or left invalid JSON content"
                ) from exc
            if original_documents is not None and updated_documents is None:
                raise SystemExit("Redaction changed JSON/JSONL content into plain text")
            if updated_documents is not None and any(
                json_contains_scrub(scrub, document) for document in updated_documents
            ):
                raise SystemExit("Scrub regex still matches decoded JSON content")

            updated_bytes = encode_supported_text(updated, encoding)
            if updated_bytes != orig:
                changed_files += 1
                staged_writes.append((fpath, updated_bytes))

    if not args.dry_run:
        for fpath, data in staged_writes:
            st = fpath.stat()
            fd, tmp_name = tempfile.mkstemp(dir=fpath.parent)
            try:
                os.write(fd, data)
                os.fchmod(fd, st.st_mode & 0o7777)
                os.close(fd)
                os.utime(tmp_name, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.replace(tmp_name, fpath)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(f"{mode}: verified clean ({changed_files} file(s) updated).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
