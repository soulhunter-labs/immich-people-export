from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fake_immich import KEY, PARTNER, FakeImmich

from immich_people_export import cli, exporter
from immich_people_export import store as store_module

Run = Callable[..., int]
Files = Callable[[], list[str]]


def test_preview_is_the_default_and_writes_nothing(
    immich: FakeImmich, export: Run, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    immich.asset("a.jpg", immich.person("Anna"))
    assert export(apply=False) == 0
    assert not out.exists()
    assert "only a preview" in capsys.readouterr().out


def test_export_sorts_by_person(immich: FakeImmich, export: Run, files: Files, out: Path) -> None:
    anna, ben, nobody = immich.person("Anna"), immich.person("Ben"), immich.person("")
    first = immich.asset("a.jpg", anna)
    immich.asset("b.jpg", ben, nobody)
    immich.asset("ab.jpg", anna, ben)
    immich.asset("none.jpg", nobody)
    immich.asset("landscape.jpg")
    assert export("--unrecognized") == 0
    assert files() == [
        "Anna/a.jpg",
        "Ben/b.jpg",
        "Multiple People/ab.jpg",
        "Unrecognized/landscape.jpg",
        "Unrecognized/none.jpg",
    ]
    exported = out / "Anna/a.jpg"
    assert exported.read_bytes() == immich.content[first]
    assert exported.stat().st_mtime == 1714557600  # 2024-05-01T10:00Z
    assert {method for method, path in immich.requests if "search" not in path} == {"GET"}


def test_multi_each(immich: FakeImmich, export: Run, files: Files) -> None:
    immich.asset("ab.jpg", immich.person("Anna"), immich.person("Ben"))
    assert export("--multi", "each") == 0
    assert files() == ["Anna/ab.jpg", "Ben/ab.jpg"]


def test_second_run_only_adds_new_files(immich: FakeImmich, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    immich.asset("a.jpg", anna)
    assert export() == 0
    immich.asset("a.jpg", anna)
    immich.requests.clear()
    assert export() == 0
    assert sum("/original" in path for _, path in immich.requests) == 1
    assert len(files()) == 2
    immich.requests.clear()
    assert export() == 0
    assert not any("/original" in path for _, path in immich.requests)


def test_deleted_export_is_restored_under_its_name(
    immich: FakeImmich, export: Run, files: Files, out: Path
) -> None:
    immich.asset("a.jpg", immich.person("Anna"))
    export()
    (out / "Anna/a.jpg").unlink()
    assert export() == 0
    assert files() == ["Anna/a.jpg"]


def test_same_file_names_do_not_collide(immich: FakeImmich, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    for name in ("x/IMG_1.jpg", "y/IMG_1.jpg", "z/img_1.JPG"):
        immich.asset(name, anna)
    assert export() == 0
    assert len({f.casefold() for f in files()}) == 3


def test_foreign_files_survive_export_and_undo(
    immich: FakeImmich, export: Run, files: Files, out: Path
) -> None:
    (out / "Anna").mkdir(parents=True)
    (out / "Anna/a.jpg").write_bytes(b"mine")
    immich.asset("a.jpg", immich.person("Anna"))
    assert export() == 2
    assert export("--allow-nonempty") == 0
    assert len(files()) == 2
    assert cli.main(["undo", "-o", str(out), "--apply"]) == 0
    assert files() == ["Anna/a.jpg"]
    assert (out / "Anna/a.jpg").read_bytes() == b"mine"


def test_filters(immich: FakeImmich, export: Run, files: Files) -> None:
    anna, ben = immich.person("Anna"), immich.person("Ben")
    immich.asset("a.jpg", anna)
    immich.asset("b.jpg", ben)
    immich.asset("ab.jpg", anna, ben)
    assert export("--person", "anna", "--unrecognized") == 0
    assert files() == ["Anna/a.jpg", "Anna/ab.jpg"]  # Ben's photo is not "unrecognized"
    assert export("--exclude", "Nobody") == 2


def test_what_is_left_out(immich: FakeImmich, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    immich.asset("trash.jpg", anna, isTrashed=True)
    immich.asset("offline.jpg", anna, isOffline=True)
    immich.asset("live.mov", anna, type="VIDEO", visibility="hidden")
    immich.asset("locked.jpg", anna, visibility="locked")
    immich.asset("partner.jpg", anna, ownerId=PARTNER)
    immich.asset("film.mp4", anna, type="VIDEO")
    immich.asset("archived.jpg", anna, visibility="archive")
    assert export() == 0
    assert files() == ["Anna/archived.jpg"]
    assert export("--videos", "--partner") == 0
    assert files() == ["Anna/archived.jpg", "Anna/film.mp4", "Anna/partner.jpg"]


def test_live_photos(
    immich: FakeImmich, export: Run, files: Files, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    anna = immich.person("Anna")
    video = immich.asset("clip.MOV", type="VIDEO", visibility="hidden")
    still = immich.asset("x/IMG_1.heic", anna, livePhotoVideoId=video)
    other = immich.asset("clip2.mov", type="VIDEO", visibility="hidden")
    immich.asset("y/IMG_1.heic", anna, livePhotoVideoId=other)
    immich.asset("lost.heic", anna, livePhotoVideoId=immich._id())
    assert export() == 0
    assert "3  live photos without their video" in capsys.readouterr().out
    assert not any(f.lower().endswith(".mov") for f in files())
    assert export("--live-photos") == 0
    assert "1 live photo(s) was not found" in capsys.readouterr().err
    second = next(f for f in files() if f.endswith(").heic"))
    assert files() == sorted(
        [
            "Anna/IMG_1.heic",
            "Anna/IMG_1.MOV",
            second,
            second.replace(".heic", ".mov"),
            "Anna/lost.heic",
        ]
    )
    assert (out / "Anna/IMG_1.MOV").read_bytes() == immich.content[video]
    assert (out / "Anna/IMG_1.heic").read_bytes() == immich.content[still]
    immich.requests.clear()
    assert export("--live-photos", "--unrecognized") == 0
    assert not any("/original" in path for _, path in immich.requests)
    assert len(files()) == 5


def test_live_photos_in_every_folder_and_numbered(
    immich: FakeImmich, export: Run, files: Files
) -> None:
    video = immich.asset("clip.mov", type="VIDEO", visibility="hidden")
    immich.asset("a.jpg", immich.person("Anna"), immich.person("Ben"), livePhotoVideoId=video)
    assert export("--live-photos", "--multi", "each", "--naming", "person") == 0
    assert files() == [
        "Anna/Anna_00001.jpg",
        "Anna/Anna_00001.mov",
        "Ben/Ben_00001.jpg",
        "Ben/Ben_00001.mov",
    ]


def test_naming(immich: FakeImmich, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    immich.asset("x.jpg", anna)
    assert export("--naming", "person") == 0
    immich.asset("y.PNG", anna)
    assert export("--naming", "person") == 0
    immich.asset("z.jpg", anna)
    assert export("--naming", "date") == 0
    assert files() == [
        "Anna/2024-05-01_12-02-00_z.jpg",
        "Anna/Anna_00001.jpg",
        "Anna/Anna_00002.PNG",
    ]


def test_dangerous_names_stay_inside(immich: FakeImmich, export: Run, out: Path) -> None:
    for name in ("../../evil", "/etc", "..", ".immich-people-export", "Multiple People"):
        immich.asset("x.jpg", immich.person(name), originalFileName="../../../evil.jpg")
    assert export() == 0
    assert [p.name for p in out.parent.iterdir()] == ["out"]
    assert len([p for p in out.iterdir() if p.name != ".immich-people-export"]) == 5
    assert not (out / "Multiple People").exists()


def test_people_with_the_same_name_share_a_folder(
    immich: FakeImmich, export: Run, files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    one, two = immich.person("Anna"), immich.person("anna")
    immich.asset("a.jpg", one)
    immich.asset("b.jpg", two)
    immich.asset("c.jpg", one, two)
    assert export() == 0
    assert [f.split("/")[1] for f in files()] == ["a.jpg", "b.jpg", "c.jpg"]
    assert "share a name" in capsys.readouterr().err


def test_large_library_over_many_pages(immich: FakeImmich, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    immich.page_limit = 7
    for i in range(100):
        immich.asset(f"{i}.jpg", anna)
    assert export("--workers", "8") == 0
    assert len(files()) == 100


def test_one_broken_file_does_not_stop_the_rest(
    immich: FakeImmich, export: Run, files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    anna = immich.person("Anna")
    bad = immich.asset("bad.jpg", anna)
    immich.asset("good.jpg", anna)
    good_content, immich.content[bad] = immich.content[bad], b"broken"
    assert export() == 1
    assert files() == ["Anna/good.jpg"]
    assert "bad.jpg: The checksum" in capsys.readouterr().out
    immich.content[bad] = good_content
    assert export() == 0
    assert files() == ["Anna/bad.jpg", "Anna/good.jpg"]


def test_many_failures_stop_the_run(immich: FakeImmich, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    for i in range(60):
        immich.content[immich.asset(f"{i}.jpg", anna)] = b"broken"
    assert export() == 2
    assert files() == []


def test_missing_download_permission_stops_at_once(immich: FakeImmich, export: Run) -> None:
    immich.asset("a.jpg", immich.person("Anna"))
    immich.permissions.remove("asset.download")
    assert export() == 2
    assert cli.main(["check"]) == 2


def test_full_disk(
    immich: FakeImmich, export: Run, files: Files, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    immich.asset("a.jpg", immich.person("Anna"))
    monkeypatch.setattr(exporter, "RESERVE", 10**18)
    assert export(apply=False) == 2
    assert export() == 2
    monkeypatch.setattr(exporter, "RESERVE", 0)

    def full(_: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store_module.os, "fsync", full)
    assert export() == 2
    assert files() == []
    assert list(out.rglob("*.partial")) == []


def test_interrupted_run_can_continue(
    immich: FakeImmich, export: Run, files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna = immich.person("Anna")
    for i in range(30):
        immich.asset(f"{i}.jpg", anna)
    with monkeypatch.context() as patch:

        def interrupt(*_: Any, **__: Any) -> None:
            raise KeyboardInterrupt

        patch.setattr(exporter, "wait", interrupt)
        assert export() == 130
    assert export() == 0
    assert len(files()) == 30


@pytest.fixture
def originals(immich: FakeImmich, tmp_path: Path) -> Path:
    folder = tmp_path / "photos"
    folder.mkdir()
    return folder


def test_hardlinks(
    immich: FakeImmich, export: Run, files: Files, out: Path, originals: Path
) -> None:
    immich.asset("a.jpg", immich.person("Anna"), immich.person("Ben"), content=b"photo")
    (originals / "a.jpg").write_bytes(b"photo")
    mapping = f"/mnt/photos={originals}"
    assert export("--mode", "hardlink") == 2
    assert export("--mode", "hardlink", "--path-map", mapping, "--multi", "each") == 0
    assert files() == ["Anna/a.jpg", "Ben/a.jpg"]
    assert os.path.samefile(out / "Anna/a.jpg", originals / "a.jpg")
    assert not any("/original" in path for _, path in immich.requests)
    assert cli.main(["verify", "-o", str(out)]) == 0
    assert cli.main(["undo", "-o", str(out), "--apply"]) == 0
    assert files() == []
    assert (originals / "a.jpg").read_bytes() == b"photo"


def test_hardlink_refuses_paths_outside_of_the_map(
    immich: FakeImmich, export: Run, files: Files, originals: Path, tmp_path: Path
) -> None:
    anna = immich.person("Anna")
    (tmp_path / "secret").write_bytes(b"secret")
    (originals / "link.jpg").symlink_to(tmp_path / "secret")
    (originals / "size.jpg").write_bytes(b"another size")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/x.jpg").write_bytes(b"x")
    (originals / "folder").symlink_to(tmp_path / "elsewhere")
    immich.asset("folder/x.jpg", anna, content=b"x")
    immich.asset("1.jpg", anna, originalPath="/mnt/photos/../secret")
    immich.asset("2.jpg", anna, originalPath="/etc/passwd")
    immich.asset("link.jpg", anna)
    immich.asset("size.jpg", anna)
    immich.asset("missing.jpg", anna)
    assert export("--mode", "hardlink", "--path-map", f"/mnt/photos={originals}") == 1
    assert files() == []


def test_hardlink_output_inside_the_originals_is_refused(
    immich: FakeImmich, originals: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    immich.asset("a.jpg", immich.person("Anna"))
    args = ["export", "-o", str(originals / "people"), "--mode", "hardlink"]
    assert cli.main([*args, "--path-map", f"/mnt/photos={originals}"]) == 2
    assert "lies inside the originals" in capsys.readouterr().err


def test_undo_and_verify(
    immich: FakeImmich, export: Run, files: Files, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    anna = immich.person("Anna")
    immich.asset("a.jpg", anna)
    immich.asset("b.jpg", anna)
    export()
    assert cli.main(["verify", "-o", str(out)]) == 0
    assert cli.main(["undo", "-o", str(out)]) == 0
    assert len(files()) == 2
    (out / "Anna/b.jpg").write_bytes(b"edited by me")
    assert cli.main(["verify", "-o", str(out)]) == 1
    assert cli.main(["undo", "-o", str(out), "--apply"]) == 1
    assert files() == ["Anna/b.jpg"]
    assert "kept  Anna/b.jpg: changed" in capsys.readouterr().out


def test_output_from_the_environment(
    immich: FakeImmich, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    immich.asset("a.jpg", immich.person("Anna"))
    monkeypatch.setenv("IMMICH_EXPORT_OUTPUT", str(tmp_path / "env"))
    assert cli.main(["export", "--apply"]) == 0
    assert (tmp_path / "env/Anna/a.jpg").exists()


def test_old_immich_is_refused(immich: FakeImmich, export: Run) -> None:
    immich.version = (1, 137, 3)
    assert export() == 2
    assert cli.main(["check"]) == 2


def test_similar_names_stay_separate(immich: FakeImmich, export: Run, files: Files) -> None:
    immich.asset("a.jpg", immich.person("Weiß"))
    immich.asset("b.jpg", immich.person("Weiss"))
    assert export("--person", "weiß") == 0
    assert len(files()) == 1
    assert export() == 0
    assert len({f.split("/")[0] for f in files()}) == 2


def test_names_with_broken_unicode(immich: FakeImmich, export: Run, files: Files) -> None:
    for name in ("\ud800", "x\udfff", "\ud83d\ude00", "\ud801"):
        immich.asset("\ud800.jpg", immich.person(name))
    assert export("--verbose") == 0
    assert len(files()) == 4


def _process(immich: FakeImmich, out: Path, **env: str) -> subprocess.Popen[bytes]:
    source = Path(__file__).parent.parent / "src"
    return subprocess.Popen(
        [sys.executable, "-m", "immich_people_export", "export", "-o", str(out), "-v", "--apply"],
        env={**os.environ, "PYTHONPATH": str(source), **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_terminal_that_cannot_show_a_name(immich: FakeImmich, out: Path, files: Files) -> None:
    immich.asset("a.jpg", immich.person("Jörg 😀"))
    process = _process(immich, out, PYTHONIOENCODING="ascii", PYTHONUTF8="0")
    output, errors = process.communicate(timeout=30)
    assert process.returncode == 0, errors
    assert b"J?rg ?" in output
    assert files() == ["Jörg 😀/a.jpg"]


def test_terminate_stops_cleanly(immich: FakeImmich, out: Path, export: Run, files: Files) -> None:
    anna = immich.person("Anna")
    for i in range(400):
        immich.asset(f"{i}.jpg", anna)
    process = _process(immich, out)
    while not files():
        time.sleep(0.01)
    process.terminate()
    _, errors = process.communicate(timeout=30)
    assert process.returncode == 130
    assert b"next run continues" in errors
    assert list(out.rglob("*.partial")) == []
    assert export() == 0
    assert len(files()) == 400


def test_undo_needs_a_recorded_export(tmp_path: Path) -> None:
    assert cli.main(["undo", "-o", str(tmp_path / "nothing")]) == 2


def test_check_and_people(
    immich: FakeImmich, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    immich.person("Anna")
    assert cli.main(["check"]) == 0
    captured = capsys.readouterr()
    assert "Immich 2.7.5" in captured.out
    assert captured.err == ""
    immich.permissions.add("asset.delete")
    assert cli.main(["check"]) == 0
    assert "asset.delete" in capsys.readouterr().err
    immich.failures.append(("api-keys/me", 404))
    assert cli.main(["check"]) == 0
    capsys.readouterr()
    assert cli.main(["people"]) == 0
    assert capsys.readouterr().out == "Anna\n"


def test_key_from_file_and_never_shown(
    immich: FakeImmich,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    file = tmp_path / "key"
    file.write_text(KEY + "\n")
    monkeypatch.setenv("IMMICH_API_KEY_FILE", str(file))
    assert cli.main(["check"]) == 2  # both set
    monkeypatch.delenv("IMMICH_API_KEY")
    assert cli.main(["check"]) == 0
    file.write_text("wrong-secret")
    assert cli.main(["check"]) == 2
    captured = capsys.readouterr()
    assert "wrong-secret" not in captured.out + captured.err


def test_config_file(
    immich: FakeImmich, export: Run, files: Files, tmp_path: Path, capsys: Any
) -> None:
    immich.asset("ab.jpg", immich.person("Anna"), immich.person("Ben"))
    config = tmp_path / "c.toml"
    config.write_text('multi = "each"\nperson = ["Anna", "Ben"]\n')
    assert export("--config", str(config)) == 0
    assert files() == ["Anna/ab.jpg", "Ben/ab.jpg"]
    for bad in ('api_key = "x"', "typo = 1", 'workers = "4"', 'mode = "move"', "=", "workers = 99"):
        config.write_text(bad)
        assert export("--config", str(config)) == 2, bad


def test_example_config_is_valid() -> None:
    example = Path(__file__).parent.parent / "config.example.toml"
    text = "\n".join(
        line[1:] if line.startswith("#") and " = " in line and line[1] != " " else line
        for line in example.read_text().splitlines()
    )
    import tomllib

    assert set(tomllib.loads(text)) == set(cli.SERVER_DEFAULTS | cli.EXPORT_DEFAULTS)


def test_unexpected_file_error_is_a_message(
    immich: FakeImmich, export: Run, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (out / ".immich-people-export/journal.jsonl").mkdir(parents=True)
    immich.asset("a.jpg", immich.person("Anna"))
    assert export() == 2
    (out / ".immich-people-export/journal.jsonl").rmdir()
    (out / "Anna" / f".ipe-{'0' * 16}.partial").mkdir(parents=True)
    assert export() == 2
    assert capsys.readouterr().err.count("Error: ") == 2


def test_left_out_videos_are_mentioned(
    immich: FakeImmich, export: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    anna, ben = immich.person("Anna"), immich.person("Ben")
    immich.asset("a.jpg", anna)
    immich.asset("ab.mp4", anna, ben, type="VIDEO")
    immich.asset("b.mp4", ben, type="VIDEO")
    immich.asset("nobody.mp4", type="VIDEO")
    immich.asset("partner.mp4", anna, type="VIDEO", ownerId=PARTNER)
    for options, expected in (
        (["--person", "Anna"], "1  videos left out"),
        (["--person", "Anna", "--unrecognized"], "2  videos left out"),
        (["--unrecognized"], "3  videos left out"),
        ([], "2  videos left out"),
    ):
        assert export(*options, apply=False) == 0
        assert expected in capsys.readouterr().out
    assert export("--videos", apply=False) == 0
    assert "left out" not in capsys.readouterr().out
