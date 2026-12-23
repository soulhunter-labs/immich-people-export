"""A small Immich server for tests, with the paging and permission rules of the real one."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

ME = str(uuid.UUID(int=1))
PARTNER = str(uuid.UUID(int=2))
KEY = "test-key"


class FakeImmich:
    def __init__(self) -> None:
        self.people: list[dict[str, Any]] = []
        self.assets: list[dict[str, Any]] = []
        self.faces: dict[str, set[str]] = {}
        self.content: dict[str, bytes] = {}
        self.permissions = {"asset.read", "asset.download", "person.read", "user.read"}
        self.page_limit = 1000
        self.version = (2, 7, 5)
        self.failures: list[tuple[str, Any]] = []  # (path pattern, status or action), used once
        self.requests: list[tuple[str, str]] = []
        self._next = 100
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_: Any) -> None:
                pass

            def do_GET(self) -> None:
                fake.handle(self, None)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                fake.handle(self, json.loads(self.rfile.read(length)))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- content -----------------------------------------------------------

    def _id(self) -> str:
        self._next += 1
        return str(uuid.uuid5(uuid.NAMESPACE_OID, str(self._next)))

    def person(self, name: str, *, hidden: bool = False) -> str:
        person_id = self._id()
        self.people.append({"id": person_id, "name": name, "isHidden": hidden, "birthDate": None})
        self.faces[person_id] = set()
        return person_id

    def asset(self, name: str, *people: str, content: bytes | None = None, **extra: Any) -> str:
        asset_id = self._id()
        content = content if content is not None else f"content of {asset_id}".encode()
        path = f"/mnt/photos/{name}"
        # As in Immich: external libraries store a hash of the path.
        hashed = f"path:{path}".encode() if extra.get("libraryId") else content
        minute = len(self.assets) % 60
        self.assets.append(
            {
                "id": asset_id,
                "ownerId": ME,
                "originalFileName": name.rpartition("/")[2],
                "originalPath": path,
                "type": "IMAGE",
                "visibility": "timeline",
                "isTrashed": False,
                "isOffline": False,
                "libraryId": None,
                "livePhotoVideoId": None,
                "localDateTime": f"2024-05-01T12:{minute:02}:00.000Z",
                "fileCreatedAt": f"2024-05-01T10:{minute:02}:00.000Z",
                "checksum": base64.b64encode(hashlib.sha1(hashed).digest()).decode(),
                "exifInfo": {"fileSizeInByte": len(content)},
                **extra,
            }
        )
        self.content[asset_id] = content
        for person_id in people:
            self.faces[person_id].add(asset_id)
        return asset_id

    # -- requests ----------------------------------------------------------

    def handle(self, http: BaseHTTPRequestHandler, body: Any) -> None:
        url = urlsplit(http.path)
        self.requests.append((http.command, http.path))
        for index, (pattern, action) in enumerate(self.failures):
            if re.search(pattern, url.path):
                del self.failures[index]
                if callable(action):
                    action(http)
                else:
                    self.send(http, action, {"message": "test failure"})
                return
        if url.path == "/api/server/version":
            return self.send(
                http, 200, dict(zip(("major", "minor", "patch"), self.version, strict=True))
            )
        if http.headers.get("x-api-key") != KEY:
            return self.send(http, 401, {"message": "Invalid API key"})
        if url.path == "/api/api-keys/me":
            return self.send(http, 200, {"permissions": sorted(self.permissions)})
        if url.path == "/api/users/me" and self.allowed(http, "user.read"):
            return self.send(http, 200, {"id": ME})
        if url.path == "/api/people" and self.allowed(http, "person.read"):
            query = parse_qs(url.query)
            page, size = int(query["page"][0]), min(int(query["size"][0]), self.page_limit)
            start = (page - 1) * size
            return self.send(
                http,
                200,
                {
                    "people": self.people[start : start + size],
                    "hasNextPage": len(self.people) > start + size,
                    "total": len(self.people),
                    "hidden": 0,
                },
            )
        if url.path == "/api/search/metadata" and self.allowed(http, "asset.read"):
            assert body["size"] <= 1000
            size = min(body["size"], self.page_limit)
            found = [
                a
                for a in self.assets
                if all(a["id"] in self.faces[p] for p in body.get("personIds", []))
                # Immich 2: only the timeline, unless another visibility is asked for
                and a["visibility"] == body.get("visibility", "timeline")
            ]
            start = (body["page"] - 1) * size
            more = len(found) > start + size
            items = found[start : start + size]
            return self.send(
                http,
                200,
                {
                    "assets": {
                        "items": items,
                        "count": len(items),
                        "nextPage": str(body["page"] + 1) if more else None,
                    }
                },
            )
        match = re.fullmatch(r"/api/assets/([0-9a-f-]+)", url.path)
        if match and self.allowed(http, "asset.read"):
            found = [a for a in self.assets if a["id"] == match[1]]
            if found:
                return self.send(http, 200, found[0])
            return self.send(http, 400, {"message": "Not found or no asset.read access"})
        match = re.fullmatch(r"/api/assets/([0-9a-f-]+)/original", url.path)
        if match and self.allowed(http, "asset.download"):
            return self.send_bytes(http, 200, self.content[match[1]], "image/jpeg")
        if not http.close_connection:
            self.send(http, 404, {"message": "Not found"})

    def allowed(self, http: BaseHTTPRequestHandler, permission: str) -> bool:
        if permission in self.permissions:
            return True
        self.send(http, 403, {"message": f"Missing required permission: {permission}"})
        http.close_connection = True
        return False

    def send(self, http: BaseHTTPRequestHandler, status: int, body: Any) -> None:
        self.send_bytes(http, status, json.dumps(body).encode(), "application/json")

    @staticmethod
    def send_bytes(http: BaseHTTPRequestHandler, status: int, data: bytes, kind: str) -> None:
        http.send_response(status)
        http.send_header("Content-Type", kind)
        http.send_header("Content-Length", str(len(data)))
        http.end_headers()
        http.wfile.write(data)
