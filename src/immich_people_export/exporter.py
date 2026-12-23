"""Carry out a plan."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .api import Client
from .errors import ItemError, ToolError
from .planner import Job, Plan
from .store import Entry, Store

RESERVE = 1024**3  # always leave 1 GiB free
MAX_FAILURES_IN_A_ROW = 20


@dataclass(frozen=True)
class PathMap:
    """Where the originals of the Immich server are found on this machine."""

    server: PurePosixPath
    local: Path

    @classmethod
    def parse(cls, text: str) -> PathMap:
        server, separator, local = text.partition("=")
        if not separator or not server.startswith("/") or not local.startswith("/"):
            raise ToolError("--path-map must look like /path/in/immich=/path/on/this/machine")
        try:
            return cls(PurePosixPath(server), Path(local).resolve(strict=True))
        except OSError as exc:
            raise ToolError(f"--path-map: {exc}") from exc


@dataclass
class Result:
    done: int = 0
    size: int = 0
    failed: list[tuple[Job, str]] = field(default_factory=list)


def find_original(original_path: str, maps: list[PathMap]) -> Path:
    server_path = PurePosixPath(original_path)
    if ".." in server_path.parts:
        raise ItemError("Immich reports an unsafe path for this file.")
    for item in sorted(maps, key=lambda m: len(m.server.parts), reverse=True):
        if server_path.is_relative_to(item.server):
            local = item.local / server_path.relative_to(item.server)
            try:
                if not local.resolve(strict=True).is_relative_to(item.local):
                    raise ItemError("The original lies outside of the mapped folder.")
                if not stat.S_ISREG(local.lstat().st_mode):
                    raise ItemError("The original is not a regular file.")
            except OSError as exc:
                raise ItemError(f"Cannot read the original: {exc}") from exc
            return local
    raise ItemError(f"No --path-map matches {original_path}")


def check_space(store: Store, needed: int) -> None:
    folder = store.root
    while not folder.exists():
        folder = folder.parent
    free = shutil.disk_usage(folder).free
    if needed + RESERVE > free:
        raise ToolError(
            f"Not enough space: the export needs {needed / 1e9:.1f} GB plus a reserve of "
            f"{RESERVE / 1e9:.1f} GB, but only {free / 1e9:.1f} GB are free."
        )


def check_maps(store: Store, maps: list[PathMap]) -> None:
    if not maps:
        raise ToolError("--mode hardlink needs at least one --path-map.")
    for item in maps:
        if store.root.is_relative_to(item.local):
            raise ToolError(
                "The output folder lies inside the originals. Immich would import the "
                "export again as new photos."
            )


def _copy(client: Client, store: Store, job: Job) -> int:
    with store.partial(job.path) as (handle, temporary):
        result = client.download(job.asset, handle)
        try:
            handle.flush()
            os.fsync(handle.fileno())
        except OSError as exc:
            raise ToolError(f"Cannot write to the output folder: {exc}") from exc
        if job.asset.created:
            seconds = job.asset.created.timestamp()
            with contextlib.suppress(OSError, OverflowError):  # date only, not worth failing for
                os.utime(temporary, (seconds, seconds))
        entry = Entry(job.path, job.asset.id, result.size, "copy", sha256=result.sha256)
        store.add_copy(entry, temporary)
        return result.size


def _hardlink(store: Store, job: Job, maps: list[PathMap]) -> int:
    source = find_original(job.asset.original_path, maps)
    info = source.lstat()
    if job.asset.size is not None and info.st_size != job.asset.size:
        raise ItemError("The original has a different size than in Immich. Check --path-map.")
    entry = Entry(job.path, job.asset.id, info.st_size, "hardlink", inode=info.st_ino)
    store.add_hardlink(entry, source)
    return 0


def run(
    client: Client,
    store: Store,
    plan: Plan,
    *,
    mode: str = "copy",
    maps: list[PathMap] | None = None,
    workers: int = 4,
    on_progress: Callable[[Result], None] = lambda _: None,
) -> Result:
    """Export everything in the plan. The store must be open for writing."""
    result = Result()
    stop = threading.Event()

    def work(job: Job) -> int | None:
        if stop.is_set():
            return None
        if mode == "hardlink":
            return _hardlink(store, job, maps or [])
        return _copy(client, store, job)

    jobs = iter(plan.jobs)
    running: dict[Future[int | None], Job] = {}
    failures_in_a_row = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            while True:
                while len(running) < workers * 2 and (job := next(jobs, None)):
                    running[pool.submit(work, job)] = job
                if not running:
                    return result
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    job = running.pop(future)
                    try:
                        size = future.result()
                    except ItemError as exc:
                        result.failed.append((job, str(exc)))
                        failures_in_a_row += 1
                        if failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                            raise ToolError(
                                f"Stopped after {MAX_FAILURES_IN_A_ROW} failures in a row. "
                                f"Last one: {exc}"
                            ) from None
                    else:
                        failures_in_a_row = 0
                        result.done += 1
                        result.size += size or 0
                    on_progress(result)
        except BaseException:
            # Files in progress are finished or cleaned up; the rest is not started.
            stop.set()
            raise
