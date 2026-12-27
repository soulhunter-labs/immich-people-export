"""Decide which photo goes where. Reads only, changes nothing."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath

from .api import Asset, Client, Person
from .errors import ToolError
from .naming import assign_folders, key, safe_file, same_name, split_ext, with_suffix
from .store import STATE_DIR, Store


@dataclass(frozen=True)
class Options:
    people: tuple[str, ...] = ()  # empty means everybody with a name
    exclude: tuple[str, ...] = ()
    multi: str = "together"  # or "each"
    multi_folder: str = "Multiple People"
    unrecognized: bool = False
    unrecognized_folder: str = "Unrecognized"
    videos: bool = False
    partner: bool = False
    live_photos: bool = False
    naming: str = "original"  # or "date" or "person"


@dataclass(frozen=True)
class Job:
    asset: Asset
    path: str


@dataclass
class Plan:
    jobs: list[Job] = field(default_factory=list)
    present: int = 0
    elsewhere: int = 0
    live_videos: int = 0  # not exported, because not asked for
    live_missing: int = 0  # asked for, but not found in Immich
    videos_left_out: int = 0
    duplicate_names: list[str] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(job.asset.size or 0 for job in self.jobs)

    @property
    def unknown_sizes(self) -> int:
        return sum(job.asset.size is None for job in self.jobs)

    def per_folder(self) -> Counter[str]:
        return Counter(PurePosixPath(job.path).parts[0] for job in self.jobs)


def _group(named: list[Person]) -> dict[str, list[Person]]:
    """Group people by name: the same name twice is treated as the same person."""
    groups: dict[str, list[Person]] = {}
    for person in named:
        groups.setdefault(same_name(person.name), []).append(person)
    return groups


def _select(groups: dict[str, list[Person]], options: Options) -> dict[str, list[Person]]:
    unknown = [n for n in (*options.people, *options.exclude) if same_name(n) not in groups]
    if unknown:
        raise ToolError(
            f"Not found in Immich: {', '.join(unknown)}. "
            "The command 'people' shows all names you can use."
        )
    wanted = {same_name(n) for n in options.people} or set(groups)
    wanted -= {same_name(n) for n in options.exclude}
    return {k: members for k, members in groups.items() if k in wanted}


def _file_name(asset: Asset, naming: str) -> str:
    name = safe_file(asset.file_name or PurePosixPath(asset.original_path).name or asset.id)
    if naming == "date" and asset.taken:
        return f"{asset.taken:%Y-%m-%d_%H-%M-%S}_{name}"
    return name


class _Names:
    """Hands out free file names. Knows what is on disk and what is planned."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._taken: dict[str, set[str]] = {}
        self._counter: dict[str, int] = {}

    def _names(self, folder: str) -> set[str]:
        if folder not in self._taken:
            self._taken[folder] = self._store.names_in(folder)
        return self._taken[folder]

    def numbered(self, folder: str, ext: str) -> str:
        taken = self._names(folder)
        if folder not in self._counter:
            pattern = re.compile(re.escape(key(folder)) + r"_(\d+)(\..*)?$")
            numbers = [int(m.group(1)) for n in taken if (m := pattern.match(n))]
            self._counter[folder] = max(numbers, default=0)
        self._counter[folder] += 1
        name = f"{folder}_{self._counter[folder]:05d}{ext}"
        taken.add(key(name))
        return name

    def free(self, folder: str, name: str, asset_id: str) -> str:
        taken = self._names(folder)
        for candidate in (
            name,
            with_suffix(name, asset_id[:8]),
            with_suffix(name, asset_id),
        ):
            if key(candidate) not in taken:
                taken.add(key(candidate))
                return candidate
        raise ToolError(f"No free file name for {folder}/{name}.")


def make_plan(
    client: Client, store: Store, options: Options, progress: Callable[[str], None]
) -> Plan:
    named = client.people()
    everybody = _group(named)
    groups = _select(everybody, options)
    if not groups and not options.unrecognized:
        raise ToolError("No named people to export. Give your people names in Immich first.")
    if key(options.multi_folder) == key(options.unrecognized_folder):
        raise ToolError("The folders for several and for unrecognized people must differ.")

    plan = Plan(duplicate_names=[m[0].name for m in groups.values() if len(m) > 1])
    # Based on everybody, so that a folder is the same with and without --person.
    folders = assign_folders(
        [members[0].name for members in everybody.values()],
        reserved=[options.multi_folder, options.unrecognized_folder, STATE_DIR],
    )
    me = None if options.partner else client.user_id()

    def mine(asset: Asset) -> bool:
        return me is None or asset.owner_id == me

    def usable(asset: Asset) -> bool:
        return mine(asset) and (asset.kind == "IMAGE" or (options.videos and asset.kind == "VIDEO"))

    def skipped_video(asset: Asset) -> bool:
        return mine(asset) and asset.kind == "VIDEO" and not options.videos

    assets: dict[str, Asset] = {}
    targets: dict[str, set[str]] = {}
    other_videos: set[str] = set()
    if options.unrecognized:
        progress("Reading all photos ...")
        for asset in client.assets():
            if usable(asset):
                assets[asset.id] = asset
            elif skipped_video(asset):
                other_videos.add(asset.id)

    recognized: set[str] = set()
    videos: set[str] = set()
    for person in named:
        selected = same_name(person.name) in groups
        if not selected and not options.unrecognized:
            continue
        progress(f"Reading photos of {person.name} ...")
        for asset in client.assets(person.id):
            recognized.add(asset.id)
            if selected and skipped_video(asset):
                videos.add(asset.id)
            if selected and usable(asset):
                assets[asset.id] = asset
                folder = folders[groups[same_name(person.name)][0].name]
                targets.setdefault(asset.id, set()).add(folder)

    plan.videos_left_out = len(videos | (other_videos - recognized))

    for asset_id, folder_set in targets.items():
        if len(folder_set) > 1 and options.multi == "together":
            targets[asset_id] = {options.multi_folder}
    if options.unrecognized:
        for asset_id in assets.keys() - recognized:
            targets[asset_id] = {options.unrecognized_folder}

    exported: dict[str, dict[str, str]] = {}  # asset -> folder -> path
    for entry in store.entries.values():
        if store.is_present(entry):
            folder = key(PurePosixPath(entry.path).parts[0])
            exported.setdefault(entry.asset, {})[folder] = entry.path

    names = _Names(store)

    def order(asset_id: str) -> tuple[float, str]:
        created: datetime | None = assets[asset_id].created
        return (created.timestamp() if created else 0.0, asset_id)

    for asset_id in sorted(targets, key=order):
        asset = assets[asset_id]
        done = exported.get(asset_id, {})
        placed: dict[str, str] = {}
        plan.elsewhere += len(done.keys() - {key(f) for f in targets[asset_id]})
        for folder in sorted(targets[asset_id]):
            if key(folder) in done:
                plan.present += 1
                placed[folder] = done[key(folder)]
                continue
            name = _file_name(asset, options.naming)
            if options.naming == "person":
                name = names.numbered(folder, split_ext(name)[1])
            else:
                name = names.free(folder, name, asset_id)
            placed[folder] = f"{folder}/{name}"
            plan.jobs.append(Job(asset, placed[folder]))
        if asset.live_video_id and options.live_photos:
            _add_live_video(client, plan, names, asset, placed, exported)
        elif asset.live_video_id:
            plan.live_videos += 1
    return plan


def _add_live_video(
    client: Client,
    plan: Plan,
    names: _Names,
    still: Asset,
    placed: dict[str, str],
    exported: dict[str, dict[str, str]],
) -> None:
    """Put the video next to its still image, with the same name before the dot."""
    assert still.live_video_id  # noqa: S101
    done = exported.get(still.live_video_id, {})
    missing = [folder for folder in sorted(placed) if key(folder) not in done]
    plan.present += len(placed) - len(missing)
    if not missing:
        return
    video = client.asset(still.live_video_id)
    if video is None:
        plan.live_missing += 1
        return
    video_name = safe_file(video.file_name or PurePosixPath(video.original_path).name)
    extension = split_ext(video_name)[1] or ".mov"
    for folder in missing:
        stem = split_ext(PurePosixPath(placed[folder]).name)[0]
        name = names.free(folder, stem + extension, video.id)
        plan.jobs.append(Job(video, f"{folder}/{name}"))
