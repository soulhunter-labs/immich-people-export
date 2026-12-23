from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fake_immich import KEY, FakeImmich

from immich_people_export import api, cli, exporter


@pytest.fixture
def immich(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeImmich]:
    fake = FakeImmich()
    for name in (
        "IMMICH_API_KEY_FILE",
        "IMMICH_EXPORT_OUTPUT",
        "http_proxy",
        "HTTP_PROXY",
        "all_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("IMMICH_URL", fake.url)
    monkeypatch.setenv("IMMICH_API_KEY", KEY)
    monkeypatch.setattr(api.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        api.Client.__init__,
        "__kwdefaults__",
        {
            **api.Client.__init__.__kwdefaults__,
            "sleep": lambda _: None,
            "timeout": 5,
        },
    )
    monkeypatch.setattr(exporter, "RESERVE", 0)
    yield fake
    fake.close()


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "out"


@pytest.fixture
def export(immich: FakeImmich, out: Path) -> Callable[..., int]:
    def run(*args: str, apply: bool = True) -> int:
        return cli.main(["export", "-o", str(out), *(["--apply"] if apply else []), *args])

    return run


@pytest.fixture
def files(out: Path) -> Callable[[], list[str]]:
    def list_files() -> list[str]:
        return sorted(
            p.relative_to(out).as_posix()
            for p in out.rglob("*")
            if p.is_file() and not p.relative_to(out).parts[0].startswith(".immich")
        )

    return list_files
