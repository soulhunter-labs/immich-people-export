"""Check that the Immich API still has everything this tool relies on.

Reads the official OpenAPI description of the given Immich versions:
    python scripts/check_api_contract.py v2.7.5 v4.0.1 main
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

SPEC = "https://raw.githubusercontent.com/immich-app/immich/{}/open-api/immich-openapi-specs.json"
QUERY = {"/people": {"page", "size", "withHidden"}}
BODY = {"/search/metadata": {"page", "size", "withExif", "personIds", "visibility"}}
ANSWER = {
    ("/server/version", "get"): {"major", "minor", "patch"},
    ("/users/me", "get"): {"id"},
    ("/people", "get"): {"people", "hasNextPage"},
    ("/search/metadata", "post"): {"assets"},
    ("/assets/{id}", "get"): {"id", "checksum", "originalFileName"},
}
NESTED = {
    "PersonResponseDto": {"id", "name", "isHidden"},
    "SearchAssetResponseDto": {"items", "nextPage"},
    "AssetResponseDto": {
        "id", "ownerId", "originalFileName", "originalPath", "type", "checksum", "isTrashed",
        "isOffline", "libraryId", "visibility", "livePhotoVideoId", "localDateTime",
        "fileCreatedAt", "exifInfo",
    },
    "ExifResponseDto": {"fileSizeInByte"},
}  # fmt: skip


def load(version: str) -> Any:
    if Path(version).is_file():
        return json.loads(Path(version).read_text())
    with urllib.request.urlopen(SPEC.format(version), timeout=60) as response:
        return json.load(response)


def missing(spec: Any) -> list[str]:
    schemas = spec["components"]["schemas"]

    def fields(content: Any) -> set[str]:
        schema = content["application/json"]["schema"]
        name = schema.get("$ref", "").rpartition("/")[2]
        return set((schemas[name] if name else schema).get("properties", {}))

    problems = []
    for (path, method), expected in ANSWER.items():
        operation = spec["paths"].get(path, {}).get(method)
        if not operation:
            problems.append(f"{method} {path}")
            continue
        answer = next(v for k, v in operation["responses"].items() if k.startswith("2"))
        problems += [f"{path} answer.{f}" for f in expected - fields(answer["content"])]
        query = {p["name"] for p in operation.get("parameters", [])}
        problems += [f"{path} ?{f}" for f in QUERY.get(path, set()) - query]
        if path in BODY:
            body = fields(operation["requestBody"]["content"])
            problems += [f"{path} body.{f}" for f in BODY[path] - body]
    if "get" not in spec["paths"].get("/assets/{id}/original", {}):
        problems.append("get /assets/{id}/original")
    for name, expected in NESTED.items():
        found = set(schemas.get(name, {}).get("properties", {}))
        problems += [f"{name}.{f}" for f in expected - found]
    return problems


def main() -> int:
    failed = False
    for version in sys.argv[1:] or ["main"]:
        problems = missing(load(version))
        failed |= bool(problems)
        print(f"{version}: {'ok' if not problems else 'MISSING ' + ', '.join(problems)}")
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
