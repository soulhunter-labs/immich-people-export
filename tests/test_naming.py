import pytest

from immich_people_export.naming import (
    assign_folders,
    key,
    printable,
    safe_file,
    safe_folder,
    with_suffix,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Anna", "Anna"),
        ("Jörg Müller", "Jörg Müller"),
        ("../../etc", "_.._etc"),
        ("..", "_"),
        (".", "_"),
        ("", "_"),
        ("a/b\\c", "a_b_c"),
        (".immich-people-export", "immich-people-export"),
        ("CON", "_CON"),
        ("name. ", "name"),
        ("a\x00b\nc\x1b[31m", "abc[31m"),
        ("a\u202eb", "ab"),
    ],
)
def test_safe_folder(name: str, expected: str) -> None:
    assert safe_folder(name) == expected


def test_long_names_fit_into_the_file_system() -> None:
    assert len(safe_folder("ü" * 500).encode()) <= 180
    long = safe_file("ü" * 500 + ".jpeg")
    assert long.endswith(".jpeg")
    assert len(with_suffix(long, "0" * 36).encode()) <= 255


def test_files_cannot_escape() -> None:
    assert safe_file("../../.bashrc") == "_.._.bashrc"
    assert "/" not in safe_file("/etc/passwd")


def test_key_treats_equal_looking_names_as_equal() -> None:
    assert key("J\u00f6RG") == key("Jo\u0308rg")


def test_clashing_people_get_their_own_folder() -> None:
    folders = assign_folders(["A/B", "A_B", "A:B"], [])
    assert folders["A_B"] == "A_B"
    assert len(set(folders.values())) == 3
    assert folders == assign_folders(["A:B", "A_B", "A/B"], [])


def test_names_that_some_file_systems_treat_as_equal() -> None:
    folders = assign_folders(["Weiß", "Weiss"], [])
    assert len({key(folder) for folder in folders.values()}) == 2


def test_person_cannot_take_a_reserved_folder() -> None:
    assert assign_folders(["unrecognized"], ["Unrecognized"])["unrecognized"] != "unrecognized"


def test_terminal_codes_are_removed_from_output() -> None:
    assert "\x1b" not in printable("\x1b]0;evil\x07")
