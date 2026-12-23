"""The output folder: safe paths, exclusive creation, lock and journal.

Two rules hold everywhere in this file:
1. An existing file is never overwritten.
2. A file is only removed if the journal says that this tool created it and the
   file has not changed since.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import threading
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import IO, BinaryIO

from .errors import ItemError, ToolError
from .naming import key

STATE_DIR = ".immich-people-export"
_PARTIAL = re.compile(r"^\.ipe-[0-9a-f]{16}\.partial$")
_NO_LINKS = {errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EMLINK, errno.EACCES}


@dataclass(frozen=True)
class Entry:
    path: str  # relative to the output folder, with forward slashes
    asset: str
    size: int
    method: str  # "copy" or "hardlink"
    sha256: str = ""  # copies only
    inode: int = 0  # hardlinks only


def _checked(path: str) -> PurePosixPath:
    """The journal is a file on disk, so do not trust the paths in it."""
    pure = PurePosixPath(path)
    if pure.is_absolute() or len(pure.parts) != 2 or ".." in pure.parts or "\0" in path:
        raise ToolError(f"The journal contains an invalid path: {path!r}")
    if pure.parts[0].startswith("."):
        raise ToolError(f"The journal contains an invalid path: {path!r}")
    return pure


def _typed(entry: Entry) -> list[tuple[object, type]]:
    return [
        (entry.path, str),
        (entry.asset, str),
        (entry.size, int),
        (entry.method, str),
        (entry.sha256, str),
        (entry.inode, int),
    ]


def _sha256(path: Path) -> str:
    # O_NOFOLLOW: never read through a symbolic link that replaced our file.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.entries: dict[str, Entry] = {}
        self.damaged_lines = 0
        self._state = root / STATE_DIR
        self._journal_path = self._state / "journal.jsonl"
        self._journal: IO[bytes] | None = None
        self._mutex = threading.Lock()
        self._journal_broken = False
        self._new_folders: set[Path] = set()

    # -- opening -----------------------------------------------------------

    @classmethod
    def locate(cls, output: str, *, allow_nonempty: bool = False) -> Store:
        """Check the output folder and read the journal. Changes nothing."""
        root = Path(output).expanduser().resolve()
        home = os.path.expanduser("~")  # unlike Path.home() never fails in containers
        if root in (Path(root.anchor), Path(home).resolve()):
            raise ToolError(f"{root} is too important to be the output folder. Use a subfolder.")
        store = cls(root)
        if root.exists():
            if not root.is_dir():
                raise ToolError(f"{root} is not a folder.")
            if store._state.is_symlink() or store._journal_path.is_symlink():
                raise ToolError(f"{store._state} must not be a symbolic link.")
            try:
                foreign = not store._state.exists() and any(root.iterdir())
            except OSError as exc:
                raise ToolError(f"Cannot read the output folder: {exc}") from exc
            if foreign and not allow_nonempty:
                raise ToolError(
                    f"{root} already contains files that are not from this tool. Use an empty "
                    "folder, or --allow-nonempty (existing files are never changed)."
                )
        store._read_journal()
        return store

    def _read_journal(self) -> None:
        try:
            lines = self._journal_path.read_bytes().split(b"\n")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ToolError(f"Cannot read the journal: {exc}") from exc
        for line in lines:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                operation = raw.pop("op")
                entry = Entry(**raw)
                if any(type(value) is not kind for value, kind in _typed(entry)):
                    raise ValueError
            except (ValueError, KeyError, TypeError, AttributeError):
                self.damaged_lines += 1  # e.g. half a line after a power failure
                continue
            _checked(entry.path)
            if operation == "create":
                self.entries[entry.path] = entry
            elif operation == "remove":
                self.entries.pop(entry.path, None)

    @contextlib.contextmanager
    def writing(self) -> Iterator[None]:
        """Create the folder if needed, lock it and open the journal for writing."""
        try:
            self._state.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = open(self._state / "lock", "a+b")  # noqa: SIM115
        except OSError as exc:
            raise ToolError(f"Cannot write to the output folder: {exc}") from exc
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ToolError("Another run is already using this output folder.") from None
            except OSError as exc:
                raise ToolError(f"This file system does not support locks: {exc}") from exc
            # Somebody else may have finished a run between reading and locking.
            self.entries.clear()
            self.damaged_lines = 0
            self._read_journal()
            self._remove_partials()
            fd = os.open(
                self._journal_path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "r+b", buffering=0) as journal:
                end = journal.seek(0, os.SEEK_END)
                if end:
                    journal.seek(end - 1)
                    if journal.read(1) != b"\n":
                        journal.write(b"\n")
                self._journal = journal
                self._journal_broken = False
                self._remove_empty_placeholders()
                try:
                    yield
                finally:
                    self._journal = None
                    for folder in self._new_folders:
                        with contextlib.suppress(OSError):
                            folder.rmdir()  # only succeeds when empty
                    self._new_folders.clear()

    def _remove_partials(self) -> None:
        for folder in self.root.iterdir():
            if folder.is_symlink() or not folder.is_dir():
                continue
            with contextlib.suppress(PermissionError):  # a folder that is not ours
                for name in os.listdir(folder):
                    if _PARTIAL.fullmatch(name):
                        (folder / name).unlink(missing_ok=True)

    def _remove_empty_placeholders(self) -> None:
        """After a power failure a reserved name can be left without content."""
        for entry in list(self.entries.values()):
            path = self.path(entry.path)
            if entry.method != "copy" or entry.size == 0 or path.parent.is_symlink():
                continue
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_size == 0:
                    path.unlink()
                    self._record("remove", entry)

    # -- journal -----------------------------------------------------------

    def _record(self, operation: str, entry: Entry) -> None:
        if self._journal is None:
            raise AssertionError("journal is not open")
        line = json.dumps({"op": operation, **asdict(entry)}, ensure_ascii=True).encode() + b"\n"
        with self._mutex:
            # After a failed write the end of the journal is unknown. Another line
            # there could get lost, so nothing more may be created or removed.
            if self._journal_broken:
                raise ToolError("Cannot write the journal.")
            try:
                rest = memoryview(line)
                while rest:  # a nearly full disk may take only a part
                    rest = rest[self._journal.write(rest) :]
                os.fsync(self._journal.fileno())
            except OSError as exc:
                self._journal_broken = True
                raise ToolError(f"Cannot write the journal: {exc}") from exc
            if operation == "create":
                self.entries[entry.path] = entry
            else:
                self.entries.pop(entry.path, None)

    # -- reading -----------------------------------------------------------

    def path(self, relative: str) -> Path:
        return self.root.joinpath(*_checked(relative).parts)

    def is_present(self, entry: Entry) -> bool:
        """Is there a file? An empty one can be left over from a power failure."""
        try:
            return self.path(entry.path).lstat().st_size > 0 or entry.size == 0
        except OSError:
            return False

    def names_in(self, folder: str) -> set[str]:
        """Comparison keys of all names that exist in a folder."""
        try:
            return {key(name) for name in os.listdir(self.root / folder)}
        except (FileNotFoundError, NotADirectoryError):
            return set()

    # -- creating ----------------------------------------------------------

    def _folder(self, relative: str) -> Path:
        folder = self.path(relative).parent
        try:
            folder.mkdir()
            self._new_folders.add(folder)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ToolError(f"Cannot create {folder}: {exc}") from exc
        if folder.is_symlink():
            raise ItemError(f"{folder} is a symbolic link. Refusing to write through it.")
        if not folder.is_dir():
            raise ItemError(f"{folder} is not a folder.")
        return folder

    @contextlib.contextmanager
    def partial(self, relative: str) -> Iterator[tuple[BinaryIO, Path]]:
        """A new temporary file for this target that always disappears again."""
        # In the target folder, because merged file systems such as mergerfs or
        # Unraid shares cannot always rename from one folder to another.
        path = self._folder(relative) / f".ipe-{secrets.token_hex(8)}.partial"
        try:
            handle = open(path, "xb")  # noqa: SIM115
        except OSError as exc:
            raise ToolError(f"Cannot write to the output folder: {exc}") from exc
        try:
            with handle:
                yield handle, path
        finally:
            path.unlink(missing_ok=True)

    def add_copy(self, entry: Entry, temporary: Path) -> None:
        """Move a complete temporary file to its final name. Never overwrites."""
        target = self._folder(entry.path) / PurePosixPath(entry.path).name
        if os.path.lexists(target):
            raise ItemError("A file with this name appeared in the meantime.")
        # Record first: after a crash the worst case is a record without a file,
        # which the next run simply repairs. The reverse would leave unknown files.
        self._record("create", entry)
        try:
            try:
                os.link(temporary, target)  # atomic and fails if the target exists
            except FileExistsError:
                raise
            except OSError as exc:
                if exc.errno not in _NO_LINKS:
                    raise
                # exFAT, some network shares: reserve the name, then replace our own file.
                os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                try:
                    os.replace(temporary, target)
                except OSError:
                    target.unlink(missing_ok=True)
                    raise
        except FileExistsError:
            self._record("remove", entry)
            raise ItemError("A file with this name appeared in the meantime.") from None
        except OSError as exc:
            self._record("remove", entry)
            raise ItemError(f"Cannot create the file: {exc}") from exc

    def add_hardlink(self, entry: Entry, source: Path) -> None:
        target = self._folder(entry.path) / PurePosixPath(entry.path).name
        if os.path.lexists(target):
            raise ItemError("A file with this name appeared in the meantime.")
        self._record("create", entry)
        try:
            os.link(source, target, follow_symlinks=False)
        except OSError as exc:
            self._record("remove", entry)
            if exc.errno == errno.EXDEV:
                raise ToolError(
                    "Hard links only work inside one file system, and in Docker inside one "
                    "volume. Put the output next to the originals or use --mode copy."
                ) from None
            raise ItemError(f"Cannot create the hard link: {exc}") from exc

    # -- checking and removing ----------------------------------------------

    def problem(self, entry: Entry) -> str | None:
        """Why this file is not (or no longer) exactly what the tool created."""
        path = self.path(entry.path)
        if path.parent.is_symlink():
            return "its folder is now a symbolic link"
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "missing"
        except OSError as exc:
            return f"unreadable ({exc.strerror})"
        if not stat.S_ISREG(info.st_mode):
            return "no longer a regular file"
        if entry.method == "hardlink":
            if info.st_ino != entry.inode:
                return "replaced by another file"
            # The last name of a file must never be removed.
            return "the original is gone, this is the last copy" if info.st_nlink < 2 else None
        if info.st_size != entry.size:
            return "changed"
        try:
            return None if _sha256(path) == entry.sha256 else "changed"
        except OSError as exc:
            return f"unreadable ({exc.strerror})"

    def remove(self, entry: Entry) -> str | None:
        """Remove one exported file. Returns the reason if it was kept."""
        reason = self.problem(entry)
        if reason not in (None, "missing"):
            return reason
        if reason is None:
            try:
                self.path(entry.path).unlink()
            except OSError as exc:
                return f"cannot be removed ({exc.strerror})"
        self._record("remove", entry)
        with contextlib.suppress(OSError):
            self.path(entry.path).parent.rmdir()  # only succeeds when empty
        return None
