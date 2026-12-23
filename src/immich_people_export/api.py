"""Small read-only client for the parts of the Immich API this tool needs."""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import ipaddress
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, BinaryIO

from . import __version__
from .errors import ItemError, ToolError

MINIMUM_VERSION = (1, 138)
NEEDED_PERMISSIONS = ("asset.download", "asset.read", "person.read", "user.read")
_UUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
_RETRY_STATUS = {408, 429, 500, 502, 503, 504}
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class Person:
    id: str
    name: str


@dataclass(frozen=True)
class Asset:
    id: str
    owner_id: str
    file_name: str
    original_path: str
    kind: str  # IMAGE, VIDEO, AUDIO or OTHER
    taken: datetime | None  # local time of the photographer, for file names
    created: datetime | None  # exact time, for the file's timestamp
    size: int | None
    sha1: str | None  # hex; None when Immich has no checksum of the content
    live_video_id: str | None = None


@dataclass(frozen=True)
class Download:
    size: int
    sha256: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the API key along to the new address, so never follow."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise ToolError(
            f"The server redirects to {_origin(newurl)}. For safety the API key is not sent "
            "there. Use the final address of your Immich server as the URL."
        )


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or '?'}" + (f":{parts.port}" if parts.port else "")


def normalise_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url.strip())
        _ = parts.port
    except ValueError as exc:
        raise ToolError(f"Invalid Immich URL: {exc}") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolError("The Immich URL must look like https://photos.example.com")
    if parts.username or parts.password:
        raise ToolError("Do not put a user name or password into the Immich URL.")
    if parts.query or parts.fragment:
        raise ToolError("The Immich URL must not contain '?' or '#'.")
    path = parts.path.rstrip("/")
    path = path.removesuffix("/api")
    return f"{parts.scheme}://{parts.netloc}{path}"


def is_unencrypted_public(url: str) -> bool:
    """True when the API key would travel unencrypted beyond the local network."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https":
        return False
    try:
        return not ipaddress.ip_address(host).is_private
    except ValueError:
        local = (".local", ".lan", ".home", ".internal", ".home.arpa", ".fritz.box")
        return "." in host and not host.endswith(local)


def _uuid(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise ToolError(f"Unexpected answer from the server: invalid {what} id.")
    return value.lower()


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _content_sha1(raw: dict[str, Any]) -> str | None:
    # For external libraries Immich stores a hash of the *path*, not of the content.
    if raw.get("libraryId"):
        return None
    try:
        digest = base64.b64decode(str(raw.get("checksum") or ""), validate=True)
    except binascii.Error:
        return None
    return digest.hex() if len(digest) == 20 else None


def parse_asset(raw: Any) -> Asset:
    if not isinstance(raw, dict):
        raise ToolError("Unexpected answer from the server: asset is not an object.")
    exif = raw.get("exifInfo")
    size = exif.get("fileSizeInByte") if isinstance(exif, dict) else None
    live = raw.get("livePhotoVideoId")
    return Asset(
        id=_uuid(raw.get("id"), "asset"),
        owner_id=_uuid(raw.get("ownerId"), "owner"),
        file_name=str(raw.get("originalFileName") or ""),
        original_path=str(raw.get("originalPath") or ""),
        kind=str(raw.get("type") or "OTHER"),
        taken=_date(raw.get("localDateTime")) or _date(raw.get("fileCreatedAt")),
        created=_date(raw.get("fileCreatedAt")),
        size=size if isinstance(size, int) and size >= 0 else None,
        sha1=_content_sha1(raw),
        live_video_id=_uuid(live, "video") if live else None,
    )


class Client:
    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        ca_file: str | None = None,
        timeout: float = 60,
        retries: int = 4,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ToolError("The API key is empty or contains invalid characters.")
        self.url = normalise_url(url)
        self._key = api_key
        self._timeout = timeout
        self._retries = retries
        self._sleep = sleep
        try:
            context = ssl.create_default_context(cafile=ca_file)
        except (OSError, ssl.SSLError) as exc:
            raise ToolError(f"Cannot read the CA file: {exc}") from exc
        self._opener = urllib.request.build_opener(
            _NoRedirect, urllib.request.HTTPSHandler(context=context)
        )

    # -- transport ---------------------------------------------------------

    def _open(self, method: str, path: str, params: dict[str, Any] | None, body: Any) -> Any:
        url = f"{self.url}/api{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "x-api-key": self._key,
            "Accept": "*/*",
            "User-Agent": f"immich-people-export/{__version__}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        return self._opener.open(request, timeout=self._timeout)

    def _with_retry(self, what: str, action: Callable[[], Any]) -> Any:
        for attempt in range(self._retries + 1):
            wait = min(2.0**attempt, 30.0)
            try:
                return action()
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 401:
                    raise ToolError("Immich rejected the API key (401).") from None
                if exc.code == 403:
                    raise ToolError(
                        f"The API key is not allowed to {what} (403). It needs these "
                        f"permissions: {', '.join(NEEDED_PERMISSIONS)}"
                    ) from None
                if exc.code not in _RETRY_STATUS or attempt == self._retries:
                    raise ItemError(f"Could not {what}: HTTP {exc.code}") from None
                retry_after = exc.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(float(retry_after), 60.0)
            except (OSError, http.client.HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, ssl.SSLCertVerificationError):
                    raise ToolError(
                        f"The server's certificate is not trusted: {reason.verify_message}. "
                        "For a private certificate authority use --ca-file."
                    ) from None
                if attempt == self._retries:
                    raise ItemError(f"Could not {what}: {reason}") from None
            self._sleep(wait)
        raise AssertionError("unreachable")

    def _json(
        self, method: str, path: str, what: str, *, params: Any = None, body: Any = None
    ) -> dict[str, Any]:
        def action() -> bytes:
            with self._open(method, path, params, body) as response:
                data: bytes = response.read()
                return data

        try:
            result = json.loads(self._with_retry(what, action))
        except ItemError as exc:
            # A missing list would lead to wrong results, so do not go on without it.
            raise ToolError(str(exc)) from None
        except ValueError:
            raise ToolError(
                f"Could not {what}: the answer is not JSON. Is this the address of Immich, "
                "and not of a login page in front of it?"
            ) from None
        if not isinstance(result, dict):
            raise ToolError(f"Could not {what}: unexpected answer from the server.")
        return result

    # -- endpoints ---------------------------------------------------------

    def version(self) -> str:
        v = self._json("GET", "/server/version", "read the server version")
        major, minor, patch = v.get("major"), v.get("minor"), v.get("patch")
        if not isinstance(major, int) or not isinstance(minor, int):
            raise ToolError("Unexpected answer from the server: no version number.")
        if (major, minor) < MINIMUM_VERSION:
            raise ToolError(
                f"Immich {major}.{minor} is too old. This tool needs "
                f"{MINIMUM_VERSION[0]}.{MINIMUM_VERSION[1]} or newer."
            )
        return f"{major}.{minor}.{patch}"

    def user_id(self) -> str:
        return _uuid(self._json("GET", "/users/me", "read the user").get("id"), "user")

    def key_permissions(self) -> list[str] | None:
        """Permissions of the key, or None when this Immich version cannot tell."""
        try:
            raw = self._json("GET", "/api-keys/me", "read the key's permissions")
        except ToolError:
            return None
        permissions = raw.get("permissions")
        return [str(p) for p in permissions] if isinstance(permissions, list) else None

    def people(self) -> list[Person]:
        """All people that have a name and are not hidden."""
        found: dict[str, Person] = {}
        page = 1
        while True:
            raw = self._json(
                "GET",
                "/people",
                "list people",
                params={"page": page, "size": 500, "withHidden": "false"},
            )
            items = raw.get("people")
            if not isinstance(items, list):
                raise ToolError("Could not list people: unexpected answer from the server.")
            for item in items:
                if not isinstance(item, dict):
                    raise ToolError("Could not list people: unexpected answer from the server.")
                name = str(item.get("name") or "").strip()
                if name and not item.get("isHidden"):
                    person = Person(_uuid(item.get("id"), "person"), name)
                    found[person.id] = person
            if not raw.get("hasNextPage"):
                return sorted(found.values(), key=lambda p: (p.name.casefold(), p.id))
            if not items:
                raise ToolError("Could not list people: the server sent an endless list.")
            page += 1

    def assets(self, person_id: str | None = None) -> Iterator[Asset]:
        """Assets of one person, or all assets. Without trash and locked folder."""
        # Always say which ones: without this, Immich 2 leaves out archived photos,
        # and Immich 3 adds the hidden video halves of live photos.
        for visibility in ("timeline", "archive"):
            yield from self._search(person_id, visibility)

    def _search(self, person_id: str | None, visibility: str) -> Iterator[Asset]:
        page = 1
        while True:
            body: dict[str, Any] = {
                "page": page,
                "size": 1000,
                "withExif": True,
                "visibility": visibility,
            }
            if person_id:
                body["personIds"] = [person_id]
            raw = self._json("POST", "/search/metadata", "search assets", body=body).get("assets")
            if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
                raise ToolError("Could not search assets: unexpected answer from the server.")
            for item in raw["items"]:
                asset = parse_asset(item)
                if item.get("visibility") != visibility:
                    raise ToolError("Could not search assets: the server ignored the filter.")
                if item.get("isTrashed") or item.get("isOffline"):
                    continue
                yield asset
            following = raw.get("nextPage")
            if not following:
                return
            if str(following) != str(page + 1):
                raise ToolError("Could not search assets: unexpected page number from the server.")
            page += 1

    def asset(self, asset_id: str) -> Asset | None:
        """One asset, or None if it does not exist (any more)."""

        def action() -> Any:
            with self._open("GET", f"/assets/{asset_id}", None, None) as response:
                return json.load(response)

        try:
            return parse_asset(self._with_retry("read a live photo", action))
        except (ItemError, ValueError):
            return None

    def download(self, asset: Asset, target: BinaryIO) -> Download:
        """Write the original file to `target` and check that it arrived intact."""

        def action() -> Download:
            target.seek(0)
            target.truncate()
            sha1 = hashlib.sha1(usedforsecurity=False)
            sha256 = hashlib.sha256()
            size = 0
            with self._open("GET", f"/assets/{asset.id}/original", None, None) as response:
                if response.headers.get_content_type() in ("text/html", "application/json"):
                    raise ItemError("The server sent a web page instead of the file.")
                expected = response.headers.get("Content-Length")
                while chunk := response.read(_CHUNK):
                    try:
                        target.write(chunk)
                    except OSError as exc:  # disk full and similar: not a network problem
                        raise ToolError(f"Cannot write to the output folder: {exc}") from exc
                    sha1.update(chunk)
                    sha256.update(chunk)
                    size += len(chunk)
            if expected is not None and expected.isdigit() and int(expected) != size:
                raise http.client.IncompleteRead(b"", int(expected) - size)
            if asset.sha1:
                if sha1.hexdigest() != asset.sha1:
                    raise ItemError("The checksum does not match the one in Immich.")
            elif asset.size is None and expected is None:
                raise ItemError("Neither Immich nor the connection tells the size to check.")
            elif asset.size is not None and asset.size != size:
                raise ItemError(
                    f"Immich knows this file with {asset.size} bytes but sent {size}. "
                    "Refresh its metadata in Immich and try again."
                )
            return Download(size, sha256.hexdigest())

        result: Download = self._with_retry("download the file", action)
        return result
