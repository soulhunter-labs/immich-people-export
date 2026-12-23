from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any

import pytest

from immich_people_export import store as store_module
from immich_people_export.errors import ItemError, ToolError
from immich_people_export.store import STATE_DIR, Entry, Store


def add(store: Store, path: str, content: bytes = b"photo") -> Entry:
    import hashlib

    with store.partial(path) as (handle, temporary):
        handle.write(content)
        handle.flush()
        entry = Entry(path, "a", len(content), "copy", sha256=hashlib.sha256(content).hexdigest())
        store.add_copy(entry, temporary)
    return entry


def partials(out: Path) -> list[Path]:
    return sorted(out.rglob("*.partial"))


@pytest.mark.parametrize("bad", ["/", "~"])
def test_important_folders_are_refused(bad: str) -> None:
    with pytest.raises(ToolError, match="important"):
        Store.locate(bad)


def test_locate_changes_nothing(out: Path) -> None:
    Store.locate(str(out))
    assert not out.exists()


def test_foreign_folder_needs_permission(out: Path) -> None:
    out.mkdir()
    (out / "holiday.jpg").write_bytes(b"mine")
    with pytest.raises(ToolError, match="not from this tool"):
        Store.locate(str(out))
    Store.locate(str(out), allow_nonempty=True)


@pytest.mark.parametrize("links", [True, False])
def test_never_overwrites(out: Path, monkeypatch: pytest.MonkeyPatch, links: bool) -> None:
    if not links:

        def no_link(*_: Any, **__: Any) -> None:
            raise OSError(errno.EPERM, "not supported")

        monkeypatch.setattr(store_module.os, "link", no_link)
    store = Store.locate(str(out))
    with store.writing():
        add(store, "Anna/a.jpg")
        assert (out / "Anna/a.jpg").read_bytes() == b"photo"
        (out / "Anna/b.jpg").write_bytes(b"mine")
        with pytest.raises(ItemError):
            add(store, "Anna/b.jpg")
        # Even if the file appears after the first check:
        monkeypatch.setattr(store_module.os.path, "lexists", lambda _: False)
        with pytest.raises(ItemError):
            add(store, "Anna/b.jpg")
    assert (out / "Anna/b.jpg").read_bytes() == b"mine"
    assert "Anna/b.jpg" not in Store.locate(str(out)).entries
    assert partials(out) == []


def test_does_not_write_through_a_linked_folder(out: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    store = Store.locate(str(out))
    with store.writing():
        (out / "Anna").symlink_to(elsewhere)
        with pytest.raises(ItemError, match="symbolic link"):
            add(store, "Anna/a.jpg")
    assert list(elsewhere.iterdir()) == []


def test_second_run_at_the_same_time_is_refused(out: Path) -> None:
    first, second = Store.locate(str(out)), Store.locate(str(out))
    with first.writing(), pytest.raises(ToolError, match="Another run"), second.writing():
        pass


@pytest.mark.parametrize("path", ["../x/a", "/etc/passwd", "a", "a/b/c", "a/..", ".ssh/key", ""])
def test_manipulated_journal_is_refused(out: Path, path: str) -> None:
    (out / STATE_DIR).mkdir(parents=True)
    line = {"op": "create", "path": path, "asset": "a", "size": 1, "method": "copy"}
    (out / STATE_DIR / "journal.jsonl").write_text(json.dumps(line) + "\n")
    with pytest.raises(ToolError, match="invalid path"):
        Store.locate(str(out))


def test_half_written_journal_line_does_no_harm(out: Path) -> None:
    store = Store.locate(str(out))
    with store.writing():
        add(store, "Anna/a.jpg")
    with (out / STATE_DIR / "journal.jsonl").open("a") as journal:
        journal.write('{"op": "create", "pa')
    store = Store.locate(str(out))
    assert store.damaged_lines == 1
    with store.writing():
        add(store, "Anna/b.jpg")
    assert set(Store.locate(str(out)).entries) == {"Anna/a.jpg", "Anna/b.jpg"}


def test_old_partial_files_are_cleaned_up_but_nothing_else(out: Path) -> None:
    folder = out / "Anna"
    folder.mkdir(parents=True)
    (folder / f".ipe-{'0' * 16}.partial").write_bytes(b"x")
    (folder / "notes.partial").write_bytes(b"x")
    with Store.locate(str(out), allow_nonempty=True).writing():
        pass
    assert partials(out) == [folder / "notes.partial"]


def test_partial_files_behind_a_linked_folder_are_not_touched(out: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    foreign = elsewhere / f".ipe-{'0' * 16}.partial"
    foreign.write_bytes(b"x")
    out.mkdir()
    (out / "Anna").symlink_to(elsewhere)
    with Store.locate(str(out), allow_nonempty=True).writing():
        pass
    assert foreign.exists()


def test_reserved_name_without_content_is_repaired(out: Path) -> None:
    store = Store.locate(str(out))
    with store.writing():
        entry = add(store, "Anna/a.jpg")
        (out / "Anna/a.jpg").write_bytes(b"")
        assert not store.is_present(entry)
    store = Store.locate(str(out))
    with store.writing():
        assert store.entries == {}
        add(store, "Anna/a.jpg")
    assert (out / "Anna/a.jpg").read_bytes() == b"photo"


def test_journal_on_a_nearly_full_disk(out: Path) -> None:
    """A disk that takes only parts of a line, and then nothing more."""

    class NearlyFull:
        def __init__(self, real: Any, space: int) -> None:
            self.real, self.space = real, space

        def fileno(self) -> int:
            return int(self.real.fileno())

        def write(self, data: Any) -> int:
            part = bytes(data[: min(7, self.space)])
            if not part:
                raise OSError(errno.ENOSPC, "No space left on device")
            self.space -= len(part)
            return int(self.real.write(part))

    store = Store.locate(str(out))
    with store.writing():
        real = store._journal
        store._journal = NearlyFull(real, 10_000)  # type: ignore[assignment]
        add(store, "Anna/a.jpg")
        store._journal = NearlyFull(real, 20)  # type: ignore[assignment]
        with pytest.raises(ToolError, match="journal"):
            add(store, "Anna/b.jpg")
        store._journal = real  # space is free again, but the last line is broken
        with pytest.raises(ToolError, match="journal"):
            add(store, "Anna/c.jpg")
    assert [p.name for p in (out / "Anna").iterdir()] == ["a.jpg"]
    assert set(Store.locate(str(out)).entries) == {"Anna/a.jpg"}


def test_no_empty_folders_are_left_behind(out: Path) -> None:
    store = Store.locate(str(out))
    with store.writing(), pytest.raises(RuntimeError), store.partial("Anna/a.jpg"):
        raise RuntimeError
    assert not (out / "Anna").exists()


@pytest.mark.parametrize(
    "line",
    [
        '{"op": "create", "path": "a/b", "asset": [], "size": 1, "method": "copy"}',
        '{"op": "create", "path": "a/b", "asset": "x", "size": true, "method": "copy"}',
        '{"op": "create", "path": 5, "asset": "x", "size": 1, "method": "copy"}',
        "[]",
        "null",
        "\udcff\x00",
    ],
)
def test_nonsense_in_the_journal_is_skipped(out: Path, line: str) -> None:
    (out / STATE_DIR).mkdir(parents=True)
    (out / STATE_DIR / "journal.jsonl").write_bytes(line.encode("utf-8", "surrogateescape"))
    assert Store.locate(str(out)).damaged_lines == 1


def test_remove_only_own_unchanged_files(out: Path, tmp_path: Path) -> None:
    store = Store.locate(str(out))
    with store.writing():
        same = add(store, "Anna/same.jpg")
        edited = add(store, "Anna/edited.jpg")
        linked = add(store, "Anna/linked.jpg")
        gone = add(store, "Anna/gone.jpg")
        (out / "Anna/edited.jpg").write_bytes(b"PHOTO")  # same size, other content
        outside = tmp_path / "outside.jpg"
        outside.write_bytes(b"photo")
        (out / "Anna/linked.jpg").unlink()
        (out / "Anna/linked.jpg").symlink_to(outside)
        (out / "Anna/gone.jpg").unlink()
        assert store.remove(same) is None
        assert store.remove(gone) is None
        assert store.remove(edited) == "changed"
        assert store.remove(linked) == "no longer a regular file"
    assert outside.exists()
    assert sorted(p.name for p in (out / "Anna").iterdir()) == ["edited.jpg", "linked.jpg"]


def test_last_copy_behind_a_hardlink_is_never_removed(out: Path, tmp_path: Path) -> None:
    source = tmp_path / "original.jpg"
    source.write_bytes(b"photo")
    store = Store.locate(str(out))
    with store.writing():
        entry = Entry("Anna/a.jpg", "a", 5, "hardlink", inode=source.stat().st_ino)
        store.add_hardlink(entry, source)
        source.unlink()
        assert "last copy" in str(store.remove(entry))
        os.link(out / "Anna/a.jpg", source)
        assert store.remove(entry) is None
    assert source.read_bytes() == b"photo"


def test_replaced_hardlink_is_kept(out: Path, tmp_path: Path) -> None:
    source, other = tmp_path / "original.jpg", tmp_path / "other.jpg"
    source.write_bytes(b"photo")
    other.write_bytes(b"other")
    store = Store.locate(str(out))
    with store.writing():
        entry = Entry("Anna/a.jpg", "a", 5, "hardlink", inode=source.stat().st_ino)
        store.add_hardlink(entry, source)
        (out / "Anna/a.jpg").unlink()
        os.link(other, out / "Anna/a.jpg")
        assert store.remove(entry) == "replaced by another file"
    assert (out / "Anna/a.jpg").exists()


def test_nothing_is_removed_behind_a_linked_folder(out: Path, tmp_path: Path) -> None:
    store = Store.locate(str(out))
    with store.writing():
        entry = add(store, "Anna/a.jpg")
        (out / "Anna").rename(tmp_path / "moved")
        (out / "Anna").symlink_to(tmp_path / "moved")
        assert "symbolic link" in str(store.remove(entry))
    assert (tmp_path / "moved/a.jpg").exists()


@pytest.mark.parametrize("name", [STATE_DIR, f"{STATE_DIR}/journal.jsonl"])
def test_linked_journal_is_refused(out: Path, tmp_path: Path, name: str) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = out / name
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    with pytest.raises(ToolError, match="must not be a symbolic link"):
        Store.locate(str(out))
