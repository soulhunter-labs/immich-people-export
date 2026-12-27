"""Command line."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import tomllib
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from types import FrameType
from typing import Any

from . import __version__
from .api import NEEDED_PERMISSIONS, Client, is_unencrypted_public
from .errors import ToolError
from .exporter import PathMap, check_maps, check_space, run
from .naming import printable, safe_folder
from .planner import Options, Plan, make_plan
from .store import Store

EXPORT_DEFAULTS: dict[str, Any] = {
    "output": None,
    "person": [],
    "exclude": [],
    "multi": "together",
    "multi_folder": "Multiple People",
    "unrecognized": False,
    "unrecognized_folder": "Unrecognized",
    "videos": False,
    "partner": False,
    "live_photos": False,
    "naming": "original",
    "mode": "copy",
    "path_map": [],
    "workers": 4,
    "allow_nonempty": False,
}
SERVER_DEFAULTS: dict[str, Any] = {"url": None, "ca_file": None}
CHOICES = {
    "multi": ("together", "each"),
    "naming": ("original", "date", "person"),
    "mode": ("copy", "hardlink"),
}


def say(text: str = "") -> None:
    print("\n".join(printable(line) for line in text.split("\n")), flush=True)


def warn(text: str) -> None:
    print(f"Warning: {printable(text)}", file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    # Options default to None so that we can tell "not given" from "given" and
    # apply: command line, then environment (url and output), then config, then default.
    server = argparse.ArgumentParser(add_help=False)
    server.add_argument("--url", help="address of Immich (or IMMICH_URL)")
    server.add_argument("--ca-file", help="certificate of a private certificate authority")
    config = argparse.ArgumentParser(add_help=False)
    config.add_argument("--config", help="TOML file with options (see config.example.toml)")
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--output", "-o", help="folder for the export (or IMMICH_EXPORT_OUTPUT)")

    parser = argparse.ArgumentParser(
        prog="immich-people-export",
        description="Export photos from Immich into one folder per recognised person. "
        "Never changes anything in Immich.",
        epilog="The API key is read from IMMICH_API_KEY or from the file named in "
        "IMMICH_API_KEY_FILE. It cannot be given as an option, because other users of the "
        "machine could see it there.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", parents=[server, config], help="test connection and API key")
    commands.add_parser("people", parents=[server, config], help="list the names in Immich")

    export = commands.add_parser(
        "export",
        parents=[server, config, output],
        help="export photos (only shows the plan unless you add --apply)",
    )
    export.add_argument("--apply", action="store_true", help="really write files")
    export.add_argument("--verbose", "-v", action="store_true", help="list every file")
    export.add_argument("--person", action="append", help="only this person (repeatable)")
    export.add_argument("--exclude", action="append", help="not this person (repeatable)")
    export.add_argument(
        "--multi",
        choices=CHOICES["multi"],
        help="photos with several of the people: one common folder (default) or a copy in each",
    )
    export.add_argument("--multi-folder", help='default: "Multiple People"')
    flag = argparse.BooleanOptionalAction
    export.add_argument(
        "--unrecognized", action=flag, help="also export photos without any named person"
    )
    export.add_argument("--unrecognized-folder", help='default: "Unrecognized"')
    export.add_argument("--videos", action=flag, help="also export videos")
    export.add_argument(
        "--live-photos", action=flag, help="also export the video part of live photos"
    )
    export.add_argument("--partner", action=flag, help="also export photos of your partner")
    export.add_argument(
        "--naming",
        choices=CHOICES["naming"],
        help="IMG_1.jpg (default), 2024-05-01_12-30-00_IMG_1.jpg or Anna_00001.jpg",
    )
    export.add_argument(
        "--mode",
        choices=CHOICES["mode"],
        help="copy: download verified copies (default); hardlink: no extra space, "
        "needs direct access to the originals",
    )
    export.add_argument(
        "--path-map",
        action="append",
        metavar="IMMICH=LOCAL",
        help="for hardlink: where the originals are on this machine (repeatable)",
    )
    export.add_argument("--workers", type=int, help="parallel downloads, 1-16 (default 4)")
    export.add_argument(
        "--allow-nonempty", action=flag, help="use a folder that already contains other files"
    )

    commands.add_parser(
        "verify", parents=[config, output], help="check that exported files are unchanged"
    )
    undo = commands.add_parser(
        "undo",
        parents=[config, output],
        help="remove exported files again (only shows them unless you add --apply)",
    )
    undo.add_argument("--apply", action="store_true", help="really remove files")
    undo.add_argument("--verbose", "-v", action="store_true", help="list every file")
    return parser


def _load_config(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    try:
        with open(path, "rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ToolError(f"Cannot read the config file: {exc}") from exc
    if any("key" in name.lower() for name in config):
        raise ToolError(
            "Do not store the API key in the config file. Use IMMICH_API_KEY_FILE instead."
        )
    defaults = SERVER_DEFAULTS | EXPORT_DEFAULTS
    for name, value in config.items():
        if name not in defaults:
            raise ToolError(f"Unknown option in the config file: {name}")
        expected = str if defaults[name] is None else type(defaults[name])
        if type(value) is not expected or (
            expected is list and not all(isinstance(v, str) for v in value)
        ):
            raise ToolError(f"Wrong type for {name!r} in the config file.")
        if name in CHOICES and value not in CHOICES[name]:
            raise ToolError(f"{name!r} must be one of: {', '.join(CHOICES[name])}")
    return config


def _settings(args: argparse.Namespace) -> dict[str, Any]:
    config = _load_config(args.config)
    environment = {
        "url": os.environ.get("IMMICH_URL") or None,
        "output": os.environ.get("IMMICH_EXPORT_OUTPUT") or None,
    }
    result: dict[str, Any] = {}
    for name, default in (SERVER_DEFAULTS | EXPORT_DEFAULTS).items():
        candidates = (getattr(args, name, None), environment.get(name), config.get(name), default)
        result[name] = next((c for c in candidates if c is not None), None)
    if not 1 <= result["workers"] <= 16:
        raise ToolError("--workers must be between 1 and 16.")
    return result


def _api_key() -> str:
    file = os.environ.get("IMMICH_API_KEY_FILE")
    value = os.environ.get("IMMICH_API_KEY", "")
    if file and value:
        raise ToolError("Set either IMMICH_API_KEY or IMMICH_API_KEY_FILE, not both.")
    if file:
        try:
            value = Path(file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ToolError(f"Cannot read IMMICH_API_KEY_FILE: {exc}") from exc
    if not value.strip():
        raise ToolError("No API key. Set IMMICH_API_KEY or IMMICH_API_KEY_FILE.")
    return value.strip()


def _client(settings: dict[str, Any]) -> Client:
    if not settings["url"]:
        raise ToolError("No Immich address. Use --url or IMMICH_URL.")
    client = Client(settings["url"], _api_key(), ca_file=settings["ca_file"])
    if is_unencrypted_public(client.url):
        warn("the connection is not encrypted, your API key can be read on the way. Use https.")
    return client


def _connected(settings: dict[str, Any]) -> Client:
    client = _client(settings)
    client.version()  # stops if Immich is too old
    return client


def _store(settings: dict[str, Any], *, must_exist: bool = False) -> Store:
    if not settings["output"]:
        raise ToolError("No output folder. Use --output.")
    store = Store.locate(settings["output"], allow_nonempty=settings["allow_nonempty"])
    if must_exist and not store.entries:
        raise ToolError(f"No exported files are recorded in {store.root}.")
    if store.damaged_lines:
        warn(
            f"{store.damaged_lines} damaged journal line(s) ignored. "
            "Files recorded there are left alone."
        )
    return store


def _amount(size: int) -> str:
    return f"{size / 1e9:.2f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"


def _check(settings: dict[str, Any]) -> int:
    client = _client(settings)
    say(f"Immich {client.version()} at {client.url}")
    client.user_id()
    people = client.people()
    next(client.assets(), None)
    say(f"API key works. {len(people)} people have a name.")
    permissions = client.key_permissions()
    if permissions is None:
        say("This Immich version does not show the permissions of the key.")
    else:
        if "all" not in permissions and "asset.download" not in permissions:
            raise ToolError("The API key lacks the permission asset.download.")
        extra = sorted(set(permissions) - set(NEEDED_PERMISSIONS))
        if extra:
            warn(
                "the API key can do more than this tool needs "
                f"({', '.join(extra[:5])}{', ...' if len(extra) > 5 else ''}). "
                f"Safer is a key with only: {', '.join(NEEDED_PERMISSIONS)}"
            )
    return 0


def _show_plan(plan: Plan, verbose: bool) -> None:
    if verbose:
        for job in plan.jobs:
            say(f"  {job.path}")
    for folder, count in sorted(plan.per_folder().items()):
        say(f"{count:>8}  {folder}")
    say(f"{len(plan.jobs):>8}  new files, {_amount(plan.size)}")
    if plan.unknown_sizes:
        say(f"{plan.unknown_sizes:>8}  of them with unknown size")
    say(f"{plan.present:>8}  already exported")
    if plan.elsewhere:
        say(
            f"{plan.elsewhere:>8}  older exports of these photos lie in folders that no longer "
            "match. They are left alone."
        )
    if plan.videos_left_out:
        say(f"{plan.videos_left_out:>8}  videos left out (--videos adds them)")
    if plan.live_videos:
        say(f"{plan.live_videos:>8}  live photos without their video (--live-photos adds it)")
    if plan.live_missing:
        warn(f"the video of {plan.live_missing} live photo(s) was not found in Immich.")
    if plan.duplicate_names:
        warn(
            "several people in Immich share a name and get one common folder: "
            + ", ".join(plan.duplicate_names)
        )


def _export(settings: dict[str, Any], args: argparse.Namespace) -> int:
    store = _store(settings)
    client = _connected(settings)
    hardlink = settings["mode"] == "hardlink"
    maps = [PathMap.parse(text) for text in settings["path_map"]]
    if hardlink:
        check_maps(store, maps)
    options = Options(
        people=tuple(settings["person"]),
        exclude=tuple(settings["exclude"]),
        multi=settings["multi"],
        multi_folder=settings["multi_folder"],
        unrecognized=settings["unrecognized"],
        unrecognized_folder=settings["unrecognized_folder"],
        videos=settings["videos"],
        partner=settings["partner"],
        live_photos=settings["live_photos"],
        naming=settings["naming"],
    )
    for name in (options.multi_folder, options.unrecognized_folder):
        _check_folder_name(name)

    if not args.apply:
        plan = make_plan(client, store, options, say)
        _show_plan(plan, args.verbose)
        if not hardlink:
            check_space(store, plan.size)
        say("\nThis was only a preview, nothing was written. Add --apply to export.")
        return 0

    with store.writing():
        plan = make_plan(client, store, options, say)
        _show_plan(plan, args.verbose)
        if not hardlink:
            check_space(store, plan.size)
        total = len(plan.jobs)

        def progress(result: Any) -> None:
            finished = result.done + len(result.failed)
            if finished % 100 == 0 or finished == total:
                say(f"{finished}/{total}  {_amount(result.size)}")

        result = run(
            client,
            store,
            plan,
            mode=settings["mode"],
            maps=maps,
            workers=settings["workers"],
            on_progress=progress,
        )
    say(f"\nExported {result.done} files to {store.root}")
    if result.failed:
        warn(f"{len(result.failed)} files failed. Run the same command again to retry them:")
        for job, reason in result.failed:
            say(f"  {job.path}: {reason}")
        return 1
    return 0


def _check_folder_name(name: str) -> None:
    if safe_folder(name) != name:
        raise ToolError(f"{name!r} is not a usable folder name.")


def _verify(settings: dict[str, Any]) -> int:
    store = _store(settings, must_exist=True)
    problems = 0
    for path in sorted(store.entries):
        reason = store.problem(store.entries[path])
        if reason:
            problems += 1
            say(f"  {path}: {reason}")
    say(f"{len(store.entries) - problems} files are fine, {problems} are not.")
    return 1 if problems else 0


def _undo(settings: dict[str, Any], args: argparse.Namespace) -> int:
    store = _store(settings, must_exist=True)
    if not args.apply:
        kept = Counter[str]()
        for path in sorted(store.entries):
            reason = store.problem(store.entries[path])
            if reason:
                kept[reason] += 1
                say(f"  skip  {path}: {reason}")
            elif args.verbose:
                say(f"  remove  {path}")
        say(f"{len(store.entries) - kept.total()} files would be removed, others are left alone.")
        say("This was only a preview, nothing was removed. Add --apply to remove them.")
        return 0
    removed = kept_count = 0
    with store.writing():
        for path in sorted(store.entries):
            reason = store.remove(store.entries[path])
            if reason:
                kept_count += 1
                say(f"  kept  {path}: {reason}")
            else:
                removed += 1
                if args.verbose:
                    say(f"  removed  {path}")
    say(f"{removed} files removed, {kept_count} kept.")
    return 1 if kept_count else 0


def _on_terminate(_signal: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt  # "docker stop" ends the run as cleanly as Ctrl+C


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # never fail on names the terminal cannot show
            stream.reconfigure(errors="replace")
    if argv is None:
        signal.signal(signal.SIGTERM, _on_terminate)
    try:
        settings = _settings(args)
        if args.command == "check":
            return _check(settings)
        if args.command == "people":
            for name in dict.fromkeys(p.name for p in _connected(settings).people()):
                say(name)
            return 0
        if args.command == "export":
            return _export(settings, args)
        if args.command == "verify":
            return _verify(settings)
        return _undo(settings, args)
    except ToolError as exc:
        print(f"Error: {printable(str(exc))}", file=sys.stderr)
        return 2
    except BrokenPipeError:  # for example "| head"
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1
    except OSError as exc:
        print(f"Error: {printable(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Finished files are kept, the next run continues.", file=sys.stderr)
        return 130
