"""Turn names that come from the server into safe file and folder names."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable

MAX_BYTES = 180  # most file systems allow 255 bytes; leaves room for suffixes
_FORBIDDEN = re.compile(r'[<>:"/\\|?*]')
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)


def printable(text: str) -> str:
    """Remove control characters so that a name cannot send terminal codes."""
    return "".join(c if unicodedata.category(c)[0] != "C" else "?" for c in text)


def key(name: str) -> str:
    """Comparison key: equal keys may be the same file on some file systems."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def same_name(name: str) -> str:
    """Key for names of people. Unlike key(), "Weiß" and "Weiss" are different."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).lower()).strip()


def _cut(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def _clean(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C")
    name = _FORBIDDEN.sub("_", name)
    # Leading dots would hide the entry (or be "." / ".."); Windows drops trailing ones.
    return name.strip().lstrip(".").rstrip(". ").strip()


def safe_folder(name: str) -> str:
    cleaned = _cut(_clean(name), MAX_BYTES).rstrip(". ") or "_"
    return f"_{cleaned}" if _RESERVED.match(cleaned) else cleaned


def split_ext(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    if dot and stem and 0 < len(ext) <= 10 and ext.isalnum():
        return stem, f".{ext}"
    return name, ""


def safe_file(name: str) -> str:
    stem, ext = split_ext(_clean(name))
    stem = _cut(stem, MAX_BYTES).rstrip(". ") or "_"
    result = stem + ext
    return f"_{result}" if _RESERVED.match(result) else result


def with_suffix(name: str, suffix: str) -> str:
    stem, ext = split_ext(name)
    return f"{stem} ({suffix}){ext}"


def assign_folders(names: Iterable[str], reserved: Iterable[str]) -> dict[str, str]:
    """Map each person name to its own folder.

    Different people must never share a folder just because their names look the
    same after cleaning ("A/B" and "A_B"), so clashing names get a short, stable
    suffix that depends only on the name itself.
    """
    unique = sorted(set(names))
    blocked = {key(r) for r in reserved}
    groups: dict[str, list[str]] = {}
    for name in unique:
        groups.setdefault(key(safe_folder(name)), []).append(name)
    result: dict[str, str] = {}
    for folder_key, members in groups.items():
        # Only one of them may keep the plain name, preferably one that needed no cleaning.
        plain = next((n for n in members if safe_folder(n) == n), members[0])
        for name in members:
            folder = safe_folder(name)
            if folder_key in blocked or name != plain:
                folder = (
                    f"{folder} ({hashlib.sha256(name.encode('utf-8', 'replace')).hexdigest()[:8]})"
                )
            result[name] = folder
    return result
