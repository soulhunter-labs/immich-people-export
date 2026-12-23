from __future__ import annotations

import io
import uuid
from pathlib import Path
from typing import Any

import pytest
from fake_immich import KEY, FakeImmich

from immich_people_export.api import Client, is_unencrypted_public, normalise_url, parse_asset
from immich_people_export.errors import ItemError, ToolError


def test_normalise_url() -> None:
    assert normalise_url("https://a.example/api/") == "https://a.example"
    assert normalise_url("http://10.0.0.5:2283/") == "http://10.0.0.5:2283"
    assert normalise_url("https://a.example/immich/api") == "https://a.example/immich"
    for bad in ("a.example", "file:///etc", "https://u:p@a.example", "https://a?x=1", "http://a:x"):
        with pytest.raises(ToolError):
            normalise_url(bad)


@pytest.mark.parametrize(
    ("url", "public"),
    [
        ("https://a.example", False),
        ("http://a.example", True),
        ("http://8.8.8.8", True),
        ("http://192.168.1.5:2283", False),
        ("http://localhost", False),
        ("http://nas.fritz.box", False),
    ],
)
def test_unencrypted(url: str, public: bool) -> None:
    assert is_unencrypted_public(url) is public


@pytest.mark.parametrize("bad", ["", "a b", "a\r\nX-Evil: 1", "schlüssel"])
def test_invalid_key(bad: str) -> None:
    with pytest.raises(ToolError):
        Client("http://localhost", bad)


def test_key_is_not_sent_after_redirect(immich: FakeImmich) -> None:
    other = FakeImmich()

    def redirect(http: Any) -> None:
        http.send_response(302)
        http.send_header("Location", other.url + "/api/users/me")
        http.send_header("Content-Length", "0")
        http.end_headers()

    immich.failures.append(("/users/me", redirect))
    try:
        with pytest.raises(ToolError, match="redirects"):
            Client(immich.url, KEY).user_id()
        assert other.requests == []
    finally:
        other.close()


def test_login_page_instead_of_json(immich: FakeImmich) -> None:
    immich.failures.append(
        ("/users/me", lambda http: immich.send_bytes(http, 200, b"<html>", "text/html"))
    )
    with pytest.raises(ToolError, match="login page"):
        Client(immich.url, KEY).user_id()


def test_wrong_key_and_missing_permission(immich: FakeImmich) -> None:
    with pytest.raises(ToolError, match="401"):
        Client(immich.url, "wrong").people()
    immich.permissions.remove("person.read")
    with pytest.raises(ToolError, match=r"403.*person\.read"):
        Client(immich.url, KEY).people()


def test_people_over_several_pages(immich: FakeImmich) -> None:
    immich.people = [{"id": immich._id(), "name": f"P{i}", "isHidden": False} for i in range(1201)]
    assert len(Client(immich.url, KEY).people()) == 1201


def test_nameless_and_hidden_people_are_ignored(immich: FakeImmich) -> None:
    immich.person("Anna")
    immich.person("")
    immich.person("  ")
    immich.person("Secret", hidden=True)
    immich.people.append({"id": immich._id(), "name": None, "isHidden": False})
    assert [p.name for p in Client(immich.url, KEY).people()] == ["Anna"]


def test_temporary_errors_are_retried(immich: FakeImmich) -> None:
    immich.failures += [("/people", 503), ("/people", 429), ("/people", 502)]
    immich.person("Anna")
    assert len(Client(immich.url, KEY).people()) == 1


def test_incomplete_list_stops_instead_of_returning_less(immich: FakeImmich) -> None:
    immich.failures += [("/search/metadata", 500)] * 5
    with pytest.raises(ToolError):
        list(Client(immich.url, KEY).assets())


@pytest.mark.parametrize("bad_id", ["../../users/me", "", None, 5, "x" * 36, f"{uuid.uuid4()}\n"])
def test_ids_from_the_server_are_checked(bad_id: Any) -> None:
    with pytest.raises(ToolError):
        parse_asset({"id": bad_id, "ownerId": bad_id})


def _download(immich: FakeImmich) -> bytes:
    client = Client(immich.url, KEY)
    target = io.BytesIO()
    client.download(next(client.assets()), target)
    return target.getvalue()


def test_broken_download_is_repeated(immich: FakeImmich) -> None:
    immich.asset("a.jpg", content=b"x" * 5000)

    def half(http: Any) -> None:
        http.send_response(200)
        http.send_header("Content-Type", "image/jpeg")
        http.send_header("Content-Length", "5000")
        http.end_headers()
        http.wfile.write(b"y" * 2500)
        http.close_connection = True

    immich.failures.append(("/original", half))
    assert _download(immich) == b"x" * 5000


def test_wrong_content_is_rejected(immich: FakeImmich) -> None:
    asset_id = immich.asset("a.jpg", content=b"good")
    immich.content[asset_id] = b"evil"
    with pytest.raises(ItemError, match="checksum"):
        _download(immich)


def test_external_library_uses_the_size_instead_of_the_path_hash(immich: FakeImmich) -> None:
    asset_id = immich.asset("a.jpg", content=b"good", libraryId=immich._id())
    assert _download(immich) == b"good"
    immich.content[asset_id] = b"longer than before"
    with pytest.raises(ItemError, match="bytes"):
        _download(immich)


def test_ca_file_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="CA file"):
        Client("https://a.example", KEY, ca_file=str(tmp_path / "missing.pem"))


def _search_answer(immich: FakeImmich, **changes: Any) -> None:
    asset_id = immich.asset("a.jpg")
    item = next(a for a in immich.assets if a["id"] == asset_id)
    page = {"items": [item], "nextPage": None, **changes}
    immich.failures.append(
        ("/search/metadata", lambda http: immich.send(http, 200, {"assets": page}))
    )


def test_server_that_ignores_the_filter(immich: FakeImmich) -> None:
    _search_answer(immich)
    immich.assets[0]["visibility"] = "locked"
    with pytest.raises(ToolError, match="ignored the filter"):
        list(Client(immich.url, KEY).assets())


@pytest.mark.parametrize("page", ["1", "3", "x"])
def test_unexpected_page_number(immich: FakeImmich, page: str) -> None:
    _search_answer(immich, nextPage=page)
    with pytest.raises(ToolError, match="page number"):
        list(Client(immich.url, KEY).assets())


def test_file_that_cannot_be_checked(immich: FakeImmich) -> None:
    immich.asset("a.jpg", libraryId=immich._id(), exifInfo=None)

    def without_length(http: Any) -> None:
        http.send_response(200)
        http.send_header("Content-Type", "image/jpeg")
        http.send_header("Connection", "close")
        http.end_headers()
        http.wfile.write(b"maybe only half")
        http.close_connection = True

    immich.failures.append(("/original", without_length))
    with pytest.raises(ItemError, match="size to check"):
        _download(immich)
    assert _download(immich)


@pytest.mark.parametrize("answer", [[], {"people": ["x"]}, {"people": [None]}, {"people": 1}])
def test_nonsense_instead_of_people(immich: FakeImmich, answer: Any) -> None:
    immich.failures.append(("/people", lambda http: immich.send(http, 200, answer)))
    with pytest.raises(ToolError, match="unexpected answer"):
        Client(immich.url, KEY).people()


def test_nonsense_instead_of_photo_details() -> None:
    ids = {"id": str(uuid.uuid4()), "ownerId": str(uuid.uuid4())}
    assert parse_asset({**ids, "exifInfo": ["x"], "checksum": 5}).size is None
