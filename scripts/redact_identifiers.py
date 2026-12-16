#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Deterministic, fail-closed confidential identifier redactor (`Unlisted-1..N`).

Replaces literal confidential strings (longest match first) in a staged text
export, then refuses to write anything if a case-insensitive scrub regex still
matches a file name, the text, or any of these derived views of it: Unicode
NFKC form, text with invisible characters removed, text with string escapes
(`\\uXXXX`, `\\xXX`, `\\"`, `\\/`), percent and HTML-entity escapes decoded
(repeatedly, to a fixed bound, wherever they appear), JSON keys and values, and
base64 or hexadecimal payloads (wrapped, nested, UTF-8, UTF-16, or mixed with
stray bytes).

Anything that cannot be inspected is rejected rather than reported clean: Git
metadata, symlinks, special files, oversized files, binary or opaque content,
unsupported encodings, invisible format characters, and base64 that decodes to
non-text data or nests beyond the inspection bound.

The tree is read and rewritten through directory handles that never follow
symlinks, each file's identity is rechecked before replacement, and the tree
is scanned again after writing. Stage the export in a private directory that
no other user or process can write to; the handles limit, but cannot remove,
the damage a concurrent writer can do.

Base64 detection is heuristic. It cannot recognise every possible encoding of
an identifier (encryption, compression inside text, custom alphabets), so
treat a clean result as "no known encoding found", not as proof.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import html
import json
import os
import re
import secrets
import stat
import sys
import unicodedata
import urllib.parse
from dataclasses import dataclass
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
ALLOWED_CONTROL_CHARACTERS = {"\t", "\n", "\r", "\f"}
# Invisible or direction-changing code points that can hide an identifier from a
# literal match while leaving it readable: format (Cf), surrogate (Cs), private
# use (Co) and unassigned (Cn) characters.
REJECTED_CATEGORIES = {"Cf", "Cs", "Co", "Cn"}

DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_DECODE_DEPTH = 4
MAX_ESCAPE_LAYERS = 8
MAX_JSON_NESTING = 8

# Padding counts only at the end of a token: the '=' of `name=value` is not padding.
BASE64_RUN = re.compile(r"[A-Za-z0-9+/_-]{8,}(?:={1,2}(?![A-Za-z0-9+/_=-]))?")
BASE64_SHORT = re.compile(
    r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{4,7}(?:={1,2}(?![A-Za-z0-9+/_=-]))?(?![A-Za-z0-9+/_-])"
)
BASE64_LINE = re.compile(r"[A-Za-z0-9+/_-]{4,}={0,2}")
HEX_RUN = re.compile(r"(?:[0-9A-Fa-f]{2}[ :]?){3,}")
# String escapes of JSON and common languages, decoded wherever they appear in the
# text: a JSON fragment after a log prefix, a string literal in source code, JSON
# serialized inside a JSON string (one layer per pass).
ESCAPE_SEQUENCE = re.compile(
    r"\\u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})"
    r"|\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})|\\x([0-9a-fA-F]{2})|\\u\{([0-9a-fA-F]{1,6})\}"
    r"|\\([\\\"'/])"
)


class UnsupportedContentError(ValueError):
    pass


class OpaqueContentError(UnsupportedContentError):
    pass


@dataclass
class Limits:
    max_file_bytes: int
    max_total_bytes: int
    allow_undecodable_base64: bool
    total_bytes: int = 0
    decoded_bytes: int = 0
    decode_budget: int = 1 << 62


@dataclass
class FileRecord:
    parts: tuple[str, ...]
    identity: tuple[int, int, int, int]
    mode: int
    atime_ns: int
    mtime_ns: int
    new_bytes: bytes | None


ASCII_CONTROL_DELETE = {
    code: None for code in [*range(0x20), 0x7F] if chr(code) not in ALLOWED_CONTROL_CHARACTERS
}
BYTE_CONTROL_DELETE = {code: None for code in [*range(0x20), *range(0x7F, 0xA0)]}


def strip_invisible(text: str) -> str:
    if text.isascii():
        return text.translate(ASCII_CONTROL_DELETE)
    return "".join(
        ch
        for ch in text
        if ch in ALLOWED_CONTROL_CHARACTERS
        or unicodedata.category(ch) not in ({"Cc", "Mn", "Me"} | REJECTED_CATEGORIES)
    )


def decode_escapes(text: str) -> str:
    """Decode escape notations layer by layer; fail closed if layers never settle.

    Each notation is decoded independently and leniently, so a malformed sequence
    (for example `%ff`) cannot stop the others from being decoded.
    """

    def repl(match: re.Match[str]) -> str:
        if match.group(7) is not None:
            return match.group(7)
        if match.group(1) is not None:
            high, low = int(match.group(1), 16), int(match.group(2), 16)
            return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))
        digits = next(group for group in match.groups()[2:6] if group is not None)
        code = int(digits, 16)
        if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            return match.group(0)
        return chr(code)

    current = text
    for _ in range(MAX_ESCAPE_LAYERS):
        step = ESCAPE_SEQUENCE.sub(repl, current)
        if "%" in step:
            step = urllib.parse.unquote(step, errors="replace")
        step = html.unescape(step)
        if step == current:
            return current
        current = step
    raise UnsupportedContentError("Escape sequences nest too deeply to inspect")


def comparison_views(text: str) -> list[str]:
    """Return the text plus normalized shadows that the scrub regex must also miss."""
    views = [text]

    def add(candidate: str) -> None:
        if candidate not in views:
            views.append(candidate)

    unescaped = decode_escapes(text) if ("\\" in text or "%" in text or "&" in text) else text
    for base in (text, unescaped):
        add(base)
        stripped = strip_invisible(base)
        add(stripped)
        if not base.isascii():
            add(unicodedata.normalize("NFKC", base))
            add(unicodedata.normalize("NFKC", stripped))
            add(strip_invisible(unicodedata.normalize("NFKD", base)))
    return views


def text_matches(pattern: re.Pattern[str], text: str) -> bool:
    return any(pattern.search(view) for view in comparison_views(text))


class DuplicateJSONKey(Exception):
    pass


def no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject objects that repeat a key: a parser keeps one value and hides the others."""
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            raise DuplicateJSONKey(k)
        out[k] = v
    return out


class AllPairs(list):
    """Every (key, value) pair of a JSON object, including pairs a later duplicate key would hide."""


def keep_all_pairs(pairs: list[tuple[str, object]]) -> AllPairs:
    return AllPairs(pairs)


def parse_json_documents(name: str, text: str) -> list[object] | None:
    suffix = Path(name).suffix.lower()
    stripped = text.strip()
    if not stripped:
        if suffix in JSON_SUFFIXES:
            raise ValueError("Empty JSON file")
        return None

    try:
        return [json.loads(stripped, object_pairs_hook=no_duplicate_keys)]
    except DuplicateJSONKey as exc:
        raise ValueError("Duplicate JSON object key") from exc
    except RecursionError as exc:
        raise ValueError("JSON nests too deeply to inspect") from exc
    except (json.JSONDecodeError, ValueError):
        pass

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) > 1:
        documents: list[object] = []
        try:
            for line in lines:
                documents.append(json.loads(line, object_pairs_hook=no_duplicate_keys))
            return documents
        except DuplicateJSONKey as exc:
            raise ValueError("Duplicate JSON object key") from exc
        except RecursionError as exc:
            raise ValueError("JSON nests too deeply to inspect") from exc
        except (json.JSONDecodeError, ValueError):
            pass

    # A file named as JSON must be JSON. Anything else that merely starts with a
    # bracket (TOML and INI sections, bracketed log lines, Markdown links) is
    # text; its escapes are still decoded and searched by the text checks.
    if suffix in JSON_SUFFIXES:
        raise ValueError("Invalid JSON or JSONL content")
    return None


def check_opaque(data: bytes) -> None:
    for magic, label in OPAQUE_FORMATS:
        if data.startswith(magic):
            raise OpaqueContentError(f"Unsupported opaque format: {label}")


def decode_supported_text(data: bytes) -> tuple[str, str]:
    check_opaque(data)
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

    for char in text:
        category = unicodedata.category(char)
        if category == "Cc" and char not in ALLOWED_CONTROL_CHARACTERS:
            raise UnsupportedContentError("Text contains unsupported control characters")
        if category in REJECTED_CATEGORIES:
            raise UnsupportedContentError(
                "Text contains invisible, private-use, or unassigned characters "
                f"(U+{ord(char):04X}); remove them before export"
            )
    return text, encoding


def encode_supported_text(text: str, encoding: str) -> bytes:
    if encoding == "utf-16-le":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if encoding == "utf-16-be":
        return b"\xfe\xff" + text.encode("utf-16-be")
    return text.encode(encoding)


def base64_candidates(text: str) -> list[tuple[str, bool, int]]:
    """Return (token, primary, group) triples worth decoding.

    Primary tokens are whole runs and blocks wrapped at a uniform width, as an
    encoder produces. Derived tokens (suffixes after a separator, shifted
    alignments, chunks re-joined across irregular line breaks or spaces) recover
    a payload hidden in neighbouring text; they are searched but, being guesses,
    never trigger the fail-closed "cannot inspect" rule. Tokens derived from the
    same run share a group number.
    """
    found: list[tuple[str, bool, int]] = []
    seen: set[str] = set()
    group = 0

    def add(token: str, primary: bool) -> None:
        if len(token.rstrip("=")) >= 4 and token not in seen:
            seen.add(token)
            found.append((token, primary, group))

    def add_with_variants(run: str, primary: bool) -> None:
        nonlocal group
        group += 1
        add(run, primary)
        # A run can absorb a non-base64 prefix that ends in '/', '-' or '_' (URL
        # paths, flag names); every suffix after such a separator is a candidate.
        cuts = [i + 1 for i, ch in enumerate(run) if ch in "/-_"][:16]
        for cut in cuts:
            add(run[cut:], False)
        body = run.rstrip("=")
        for offset in (1, 2, 3):
            add(body[offset:], False)

    block: list[str] = []

    def flush_block() -> None:
        if len(block) >= 2:
            width = len(block[0])
            uniform = width >= 16 and all(len(line) == width for line in block[:-1]) and len(block[-1]) <= width
            add_with_variants("".join(block), uniform)
        block.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if BASE64_LINE.fullmatch(stripped):
            block.append(stripped)
            if stripped.endswith("="):
                flush_block()
        else:
            flush_block()
    flush_block()

    # Chunks separated by spaces on one line (`c2Vj cmV0 ...`), joined in a single pass.
    for line in text.splitlines():
        if " " not in line and "\t" not in line:
            continue
        chunks: list[str] = []
        for word in line.split():
            if BASE64_LINE.fullmatch(word):
                chunks.append(word)
                if not word.endswith("="):
                    continue
            if len(chunks) >= 3:
                add_with_variants("".join(chunks), False)
            chunks = []
        if len(chunks) >= 3:
            add_with_variants("".join(chunks), False)
    for match in BASE64_RUN.finditer(text):
        add_with_variants(match.group(0), True)
    return found


def short_payloads(text: str) -> bytes:
    """Decode every stand-alone short token (3 to 5 bytes) into one newline-separated blob.

    Short identifiers encode to short tokens that look like ordinary words, so
    there are far too many to inspect one by one; searching one blob is cheap.
    """
    parts: list[bytes] = []
    for match in BASE64_SHORT.finditer(text):
        parts.extend(decode_base64_token(match.group(0)))
    return b"\n".join(parts)


def hex_payloads(text: str) -> list[bytes]:
    """Decode hexadecimal runs (`73 65 63...`, `73:65:63...`, `736563...`) into bytes."""
    payloads: list[bytes] = []
    for match in HEX_RUN.finditer(text):
        digits = re.sub(r"[ :]", "", match.group(0))
        if len(digits) % 2:
            digits = digits[:-1]
        if len(digits) >= 6:
            payloads.append(bytes.fromhex(digits))
    return payloads


def decode_base64_token(token: str) -> list[bytes]:
    unpadded = token.rstrip("=")
    if len(unpadded) < 4:
        return []
    decoded: list[bytes] = []
    for trim in (0, 1) if len(unpadded) % 4 == 1 else (0,):
        body = unpadded[: len(unpadded) - trim]
        padded = body + ("=" * (-len(body) % 4))
        variants: list[bytes | None] = [None]
        if "-" in body or "_" in body:
            variants.append(b"-_")
        for altchars in variants:
            try:
                payload = base64.b64decode(padded, altchars=altchars, validate=True)
            except (binascii.Error, ValueError):
                continue
            if payload and payload not in decoded:
                decoded.append(payload)
    return decoded


def payload_texts(payload: bytes) -> list[str]:
    """Decode a base64 payload as UTF-8 and, when it looks like it, UTF-16."""
    texts: list[str] = []
    candidates = [(payload, "utf-8")]
    if payload.startswith(b"\xef\xbb\xbf"):
        candidates = [(payload[3:], "utf-8")]
    elif payload.startswith(b"\xff\xfe"):
        candidates = [(payload[2:], "utf-16-le")]
    elif payload.startswith(b"\xfe\xff"):
        candidates = [(payload[2:], "utf-16-be")]
    elif b"\x00" in payload and len(payload) % 2 == 0:
        candidates += [(payload, "utf-16-le"), (payload, "utf-16-be")]
    for data, encoding in candidates:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if text and text not in texts:
            texts.append(text)
    return texts


def looks_like_deliberate_base64(token: str) -> bool:
    """Tell encoded binary apart from paths, identifiers and hex digests.

    Long random base64 mixes upper case, lower case and digits evenly; file
    paths, hyphenated or camel-case names and hexadecimal digests do not.
    """
    body = token.rstrip("=")
    if len(body) < 32:
        return False
    upper = sum(ch.isupper() for ch in body) / len(body)
    lower = sum(ch.islower() for ch in body) / len(body)
    digits = sum(ch.isdigit() for ch in body)
    return upper >= 0.2 and lower >= 0.2 and digits >= 2


def payload_matches(pattern: re.Pattern[str], payload: bytes) -> bool:
    """Search a decoded payload even when it is not clean text.

    A stray non-UTF-8 byte must not hide an identifier, so the payload is also
    searched byte-for-byte (as Latin-1), with and without its control bytes;
    dropping NUL bytes also exposes ASCII text stored as UTF-16.
    """
    view = payload.decode("latin-1")
    return bool(pattern.search(view) or pattern.search(view.translate(BYTE_CONTROL_DELETE)))


def encoded_content_contains_scrub(
    pattern: re.Pattern[str], text: str, limits: Limits, depth: int = 0
) -> bool:
    """Return True if an encoded payload in `text` matches; raise if it cannot be inspected."""
    # Stand-alone short tokens, followed through as many layers as longer ones.
    blob = short_payloads(text)
    for _ in range(MAX_DECODE_DEPTH):
        if not blob:
            break
        if payload_matches(pattern, blob):
            return True
        blob = short_payloads(blob.decode("latin-1"))

    work: list[tuple[bytes, bool, bool, int]] = []
    for token, primary, group in base64_candidates(text):
        deliberate = primary and looks_like_deliberate_base64(token)
        long_primary = primary and len(token.rstrip("=")) >= 16
        for payload in decode_base64_token(token):
            work.append((payload, deliberate, long_primary, group))
    for payload in hex_payloads(text):
        work.append((payload, False, False, 0))

    # Payloads of the current run that were already inspected in depth. A suffix of
    # one of them is still searched, but not decoded further: without this, nested
    # encodings with many separators multiply the work at every layer.
    covered: list[bytes] = []
    covered_group = -1
    for payload, deliberate, long_primary, group in work:
        limits.decoded_bytes += len(payload) + 1
        if limits.decoded_bytes > limits.decode_budget:
            raise UnsupportedContentError("Too much encoded content to inspect")
        if long_primary:
            check_opaque(payload)
        if payload_matches(pattern, payload):
            return True
        if len(payload) < 4:
            continue
        texts = payload_texts(payload)
        if not texts:
            if deliberate and not limits.allow_undecodable_base64:
                raise OpaqueContentError(
                    "Base64 content decodes to non-text data that cannot be inspected "
                    "(remove it, or pass --allow-undecodable-base64 to accept the risk)"
                )
            continue
        if any(text_matches(pattern, decoded) for decoded in texts):
            return True
        if group != covered_group:
            covered, covered_group = [], group
        if group and any(payload in done for done in covered):
            continue
        covered.append(payload)
        for decoded in texts:
            if json_text_contains_scrub(pattern, decoded, limits, depth + 1):
                return True
            if depth + 1 >= MAX_DECODE_DEPTH:
                # Text that is still encoded after this many layers was nested on purpose.
                if any(
                    payload_texts(inner)
                    for nested, _, _ in base64_candidates(decoded)
                    for inner in decode_base64_token(nested)
                    if len(inner) >= 6
                ) or any(payload_texts(inner) for inner in hex_payloads(decoded) if len(inner) >= 6):
                    raise UnsupportedContentError("Encoded content nests too deeply to inspect")
                continue
            if encoded_content_contains_scrub(pattern, decoded, limits, depth + 1):
                return True
    return False


def json_value_contains_scrub(
    pattern: re.Pattern[str], obj: object, limits: Limits, depth: int
) -> bool:
    if isinstance(obj, str):
        if text_matches(pattern, obj):
            return True
        if json_text_contains_scrub(pattern, obj, limits, depth + 1):
            return True
        return encoded_content_contains_scrub(pattern, obj, limits)
    if isinstance(obj, AllPairs):
        # JSON found inside text or strings: scan every pair, so a repeated key hides nothing.
        return any(
            json_value_contains_scrub(pattern, k, limits, depth)
            or json_value_contains_scrub(pattern, v, limits, depth)
            for k, v in obj
        )
    if isinstance(obj, list):
        return any(json_value_contains_scrub(pattern, item, limits, depth) for item in obj)
    if isinstance(obj, dict):
        return any(
            json_value_contains_scrub(pattern, k, limits, depth)
            or json_value_contains_scrub(pattern, v, limits, depth)
            for k, v in obj.items()
        )
    return False


def json_text_contains_scrub(
    pattern: re.Pattern[str], text: str, limits: Limits, depth: int
) -> bool:
    """Scan JSON serialized inside a string (for example tool-call arguments)."""
    stripped = text.strip()
    if not stripped or stripped[0] not in '[{"':
        return False
    try:
        nested = json.loads(stripped, object_pairs_hook=keep_all_pairs)
    except RecursionError as exc:
        raise UnsupportedContentError("JSON nests too deeply to inspect") from exc
    except (json.JSONDecodeError, ValueError):
        return False
    if depth >= MAX_JSON_NESTING:
        raise UnsupportedContentError("Serialized JSON nests too deeply to inspect")
    return json_value_contains_scrub(pattern, nested, limits, depth)


def content_problem(
    pattern: re.Pattern[str], name: str, text: str, limits: Limits
) -> tuple[str | None, list[object] | None]:
    """Return (problem, parsed JSON documents) for one file's text."""
    documents = parse_json_documents(name, text)
    # Bound the decoding work for this file; hostile nesting fails closed instead of stalling.
    limits.decoded_bytes = 0
    limits.decode_budget = 256 * len(text) + (16 << 20)
    if text_matches(pattern, text):
        return ("Scrub regex still matches file content", documents)
    if encoded_content_contains_scrub(pattern, text, limits):
        return ("Scrub regex still matches encoded file content", documents)
    # An escape such as `\/` can split an encoded run; look again with escapes decoded.
    unescaped = decode_escapes(text)
    if unescaped != text and encoded_content_contains_scrub(pattern, unescaped, limits):
        return ("Scrub regex still matches encoded file content", documents)
    if documents is not None and any(
        json_value_contains_scrub(pattern, doc, limits, 0) for doc in documents
    ):
        return ("Scrub regex still matches decoded JSON content", documents)
    return (None, documents)


def name_problem(pattern: re.Pattern[str], name: str, limits: Limits) -> str | None:
    if any(unicodedata.category(ch) in ({"Cc"} | REJECTED_CATEGORIES) for ch in name):
        return "File or directory name contains control or invisible characters"
    if text_matches(pattern, name):
        return "Scrub regex matched a file or directory name"
    if encoded_content_contains_scrub(pattern, name, limits):
        return "Scrub regex matched an encoded file or directory name"
    return None


def read_private_lines(path: Path, option: str) -> list[str]:
    """Read a file of confidential values: regular, owned by the caller, closed to others."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise SystemExit(f"Cannot open {option}: {exc.strerror}") from exc
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SystemExit(f"{option} must be a regular file")
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise SystemExit(
                f"{option} must be owned by you and not readable by group or others (chmod 600)"
            )
        lines = [ln.strip() for ln in fh.read().splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def load_map_entries(cli_maps: list[str], map_file: Path | None) -> list[tuple[str, str]]:
    raw_entries = list(cli_maps)
    if map_file is not None:
        raw_entries += read_private_lines(map_file, "--map-file")
    pairs: list[tuple[str, str]] = []
    for idx, entry in enumerate(raw_entries, start=1):
        src, sep, dst = entry.partition("=>")
        if not sep or not src:
            raise SystemExit(f"Invalid map entry #{idx} (expected FROM=>TO)")
        pairs.append((src, dst))
    pairs.sort(key=lambda item: -len(item[0]))
    return pairs


def load_scrub_regex(inline: str | None, regex_file: Path | None) -> re.Pattern[str]:
    if (inline is None) == (regex_file is None):
        raise SystemExit("Supply exactly one of --scrub-regex or --scrub-regex-file")
    if regex_file is not None:
        patterns = read_private_lines(regex_file, "--scrub-regex-file")
        if not patterns:
            raise SystemExit("--scrub-regex-file contains no pattern")
        source = "|".join(f"(?:{p})" for p in patterns)
    else:
        source = inline or ""
    if not source:
        raise SystemExit("Scrub regex must not be empty")
    try:
        compiled = re.compile(source, re.IGNORECASE)
    except re.error as exc:
        raise SystemExit("Scrub regex is not a valid regular expression") from exc
    if compiled.search(""):
        raise SystemExit("Scrub regex matches the empty string and would reject every file")
    return compiled


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def read_regular_file(dir_fd: int, name: str, limits: Limits) -> tuple[bytes, os.stat_result]:
    try:
        fd = os.open(name, FILE_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        raise SystemExit("Symlinks and unreadable entries are not supported in staged exports") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SystemExit("Only regular files are supported in staged exports")
        if st.st_size > limits.max_file_bytes:
            raise SystemExit("Staged file exceeds --max-file-bytes")
        limits.total_bytes += st.st_size
        if limits.total_bytes > limits.max_total_bytes:
            raise SystemExit("Staged export exceeds --max-total-bytes")
        chunks: list[bytes] = []
        remaining = st.st_size + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) != st.st_size:
            raise SystemExit("Staged file changed size while it was being read")
        return data, st
    finally:
        os.close(fd)


def scan_tree(
    root_fd: int,
    scrub: re.Pattern[str],
    pairs: list[tuple[str, str]],
    limits: Limits,
) -> list[FileRecord]:
    records: list[FileRecord] = []

    def visit(dir_fd: int, parts: tuple[str, ...]) -> None:
        try:
            with os.scandir(dir_fd) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise SystemExit("Directory traversal failed") from exc
        if any(entry.name.casefold() == ".git" for entry in entries):
            raise SystemExit("Git metadata is not supported; stage with git archive or a fresh export")
        for entry in entries:
            try:
                problem = name_problem(scrub, entry.name, limits)
            except UnsupportedContentError as exc:
                raise SystemExit(f"File or directory name cannot be inspected: {exc}") from exc
            if problem:
                raise SystemExit(problem)
            if entry.is_symlink():
                raise SystemExit("Symlinks are not supported in staged exports")
            if entry.is_dir(follow_symlinks=False):
                try:
                    child_fd = os.open(entry.name, DIR_FLAGS, dir_fd=dir_fd)
                except OSError as exc:
                    raise SystemExit("Directory changed during traversal") from exc
                try:
                    visit(child_fd, (*parts, entry.name))
                finally:
                    os.close(child_fd)
                continue
            orig, st = read_regular_file(dir_fd, entry.name, limits)
            try:
                text, encoding = decode_supported_text(orig)
            except UnsupportedContentError as exc:
                raise SystemExit(f"Unsupported content in staged export: {exc}") from exc
            try:
                original_documents = parse_json_documents(entry.name, text)
            except ValueError as exc:
                raise SystemExit("Invalid pre-existing JSON/JSONL content in staged export") from exc

            updated = text
            for src, dst in pairs:
                updated = updated.replace(src, dst)
            try:
                problem, updated_documents = content_problem(scrub, entry.name, updated, limits)
            except OpaqueContentError as exc:
                raise SystemExit(f"Unsupported opaque encoded content in staged export: {exc}") from exc
            except UnsupportedContentError as exc:
                raise SystemExit(f"Content cannot be inspected: {exc}") from exc
            except RecursionError as exc:
                raise SystemExit("Content cannot be inspected: structure nests too deeply") from exc
            except ValueError as exc:
                raise SystemExit(
                    "Redaction broke JSON/JSONL syntax or left invalid JSON content"
                ) from exc
            if problem:
                raise SystemExit(problem)
            if original_documents is not None and updated_documents is None:
                raise SystemExit("Redaction changed JSON/JSONL content into plain text")

            updated_bytes = encode_supported_text(updated, encoding)
            records.append(
                FileRecord(
                    parts=(*parts, entry.name),
                    identity=(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns),
                    mode=stat.S_IMODE(st.st_mode),
                    atime_ns=st.st_atime_ns,
                    mtime_ns=st.st_mtime_ns,
                    new_bytes=updated_bytes if updated_bytes != orig else None,
                )
            )

    visit(root_fd, ())
    return records


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def replace_file(root_fd: int, record: FileRecord) -> None:
    """Rewrite one file through no-follow directory handles, checking its identity first."""
    assert record.new_bytes is not None
    dir_fd = os.dup(root_fd)
    tmp_name: str | None = None
    try:
        for part in record.parts[:-1]:
            try:
                next_fd = os.open(part, DIR_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise SystemExit("Staged tree changed during redaction; nothing more was written") from exc
            os.close(dir_fd)
            dir_fd = next_fd
        name = record.parts[-1]
        try:
            check_fd = os.open(name, FILE_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            raise SystemExit("Staged tree changed during redaction; nothing more was written") from exc
        try:
            st = os.fstat(check_fd)
        finally:
            os.close(check_fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != record.identity:
            raise SystemExit("Staged file changed during redaction; nothing more was written")

        tmp_name = f".redact-{secrets.token_hex(8)}.tmp"
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            write_all(fd, record.new_bytes)
            os.fchmod(fd, record.mode & 0o777)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.utime(tmp_name, ns=(record.atime_ns, record.mtime_ns), dir_fd=dir_fd, follow_symlinks=False)
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def main() -> int:
    ap = argparse.ArgumentParser(description="Redact confidential identifiers in a staged directory.")
    ap.add_argument("--root", type=Path, required=True, help="Staged export directory to redact")
    ap.add_argument(
        "--scrub-regex",
        default=None,
        help="Case-insensitive regex that must not remain (visible in the process list and shell "
        "history; prefer --scrub-regex-file for confidential identifiers)",
    )
    ap.add_argument(
        "--scrub-regex-file",
        type=Path,
        default=None,
        help="Owner-only (chmod 600) file with one regex per line; lines are OR-ed together",
    )
    ap.add_argument("--map", action="append", default=[], help="Literal replacement FROM=>TO")
    ap.add_argument("--map-file", type=Path, default=None, help="Owner-only (chmod 600) file of FROM=>TO lines (avoids shell history)")
    ap.add_argument("--dry-run", action="store_true", help="Verify replacements in memory without writing")
    ap.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES, help="Reject larger files")
    ap.add_argument("--max-total-bytes", type=int, default=DEFAULT_MAX_TOTAL_BYTES, help="Reject larger exports")
    ap.add_argument(
        "--allow-undecodable-base64",
        action="store_true",
        help="Accept base64 that decodes to non-text data without inspecting it (weakens the gate)",
    )
    args = ap.parse_args()
    if args.max_file_bytes <= 0 or args.max_total_bytes <= 0:
        raise SystemExit("--max-file-bytes and --max-total-bytes must be positive")

    scrub = load_scrub_regex(args.scrub_regex, args.scrub_regex_file)
    pairs = load_map_entries(args.map, args.map_file)

    if Path(os.path.abspath(args.root)).name.casefold() == ".git":
        raise SystemExit("Git metadata is not supported; stage with git archive or a fresh export")
    try:
        root_fd = os.open(args.root, DIR_FLAGS)
    except OSError as exc:
        raise SystemExit(f"--root must be a real directory, not a symlink: {exc.strerror}") from exc

    try:
        def new_limits() -> Limits:
            return Limits(args.max_file_bytes, args.max_total_bytes, args.allow_undecodable_base64)

        records = scan_tree(root_fd, scrub, pairs, new_limits())
        changed = [r for r in records if r.new_bytes is not None]

        if not args.dry_run:
            for record in changed:
                replace_file(root_fd, record)
            # Scan again: the tree must hold the same files, be clean without any
            # replacement, and no unchanged file may have been swapped meanwhile.
            after = scan_tree(root_fd, scrub, [], new_limits())
            if any(r.new_bytes is not None for r in after):
                raise SystemExit("Post-write verification failed: content still needs redaction")
            before_unchanged = {r.parts: r.identity for r in records if r.new_bytes is None}
            after_ids = {r.parts: r.identity for r in after}
            if set(after_ids) != {r.parts for r in records}:
                raise SystemExit("Post-write verification failed: files were added or removed during redaction")
            if any(after_ids[parts] != ident for parts, ident in before_unchanged.items()):
                raise SystemExit("Post-write verification failed: a file changed during redaction")
            sizes = {r.parts: len(r.new_bytes) for r in changed if r.new_bytes is not None}
            if any(after_ids[parts][2] != size for parts, size in sizes.items()):
                raise SystemExit("Post-write verification failed: a rewritten file changed during redaction")
    finally:
        os.close(root_fd)

    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(f"{mode}: verified clean ({len(changed)} file(s) updated).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
