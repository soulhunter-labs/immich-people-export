# immich-people-export

[Deutsche Anleitung](README.de.md)

Export your photos from [Immich](https://immich.app) into **one ordinary folder
per person**, using the faces Immich has already recognised.

```text
people/
├── Anna/
├── Ben/
├── Multiple People/     photos with several of them
└── Unrecognized/        optional: photos without a named person
```

Useful for giving someone all photos of themselves, for a backup that works
without Immich, or for programs that only understand folders.

- **Immich stays untouched.** The tool only reads and needs no write permission.
- **Preview first.** Nothing is written until you add `--apply`.
- **Never overwrites a file**, and `undo` removes only what the tool created.
- **Run it again** to add only new photos. Interrupted runs simply continue.
- **No dependencies**, just Python 3.11 or newer on Linux or macOS, or Docker.
- Needs Immich 1.138 or newer.

> **Status: early version.** Tested with Immich 4.0.1 on Docker (WSL 2) with real
> photos and its own face recognition: 97 photos of 5 people exported, verified and
> removed again with `undo`. Also tested with Immich 2.7.5 and generated photos.
> Reports from larger libraries are very welcome. macOS should work, but has not
> been tested yet.

## Quick start

**1. Create an API key** in Immich under *Account settings > API keys* with only
these permissions: `asset.read`, `asset.download`, `person.read`, `user.read`.
`check` warns you if the key can do more.

**2. Install**

```bash
git clone https://github.com/soulhunter-labs/immich-people-export
cd immich-people-export
python3 -m venv .venv && . .venv/bin/activate
pip install .
```

**3. Store the key** in a file that only you can read, and test the connection

```bash
(umask 077; cat > ~/.immich_api_key)   # paste the key, Enter, then Ctrl+D
export IMMICH_API_KEY_FILE=~/.immich_api_key
export IMMICH_URL=http://192.168.1.10:2283
immich-people-export check
```

**4. Export**

```bash
immich-people-export export -o /srv/people           # preview
immich-people-export export -o /srv/people --apply   # really export
```

> **Do not put the output folder inside an external library of Immich.** Immich
> would import all exported photos again.

### Docker

There is a ready-made image for x86 and ARM (for example a Raspberry Pi):
`ghcr.io/soulhunter-labs/immich-people-export:0.1.0`

Copy `compose.example.yaml` to `compose.yaml` and adjust it, write the key into
`api_key.txt`, and create the output folder. Then:

```bash
docker compose run --rm people-export check
docker compose run --rm people-export export
docker compose run --rm people-export export --apply
```

## Commands

| Command | What it does |
|---|---|
| `check` | Tests the connection and warns if the API key can do too much |
| `people` | Lists the names you can use |
| `export` | Shows the plan; with `--apply` exports |
| `verify` | Checks that exported files are complete and unchanged |
| `undo` | Shows what would be removed; with `--apply` removes it |

## Options for `export`

| Option | Meaning |
|---|---|
| `--person NAME`, `--exclude NAME` | Choose people, repeatable |
| `--multi together` or `each` | Photos with several of the chosen people: one common folder (default) or a copy in each folder |
| `--unrecognized` | Also export photos without any named person |
| `--videos` | Also export videos |
| `--live-photos` | Also export the video part of live photos, next to the image and with the same name |
| `--partner` | Also export photos your partner shares with you |
| `--naming original`, `date` or `person` | `IMG_1.jpg`, `2024-05-01_12-30-00_IMG_1.jpg` or `Anna_00001.jpg` |
| `--mode hardlink` | Use no extra space, see below |
| `--allow-nonempty` | Use a folder that already contains other files |
| `--config FILE` | Read options from a file, see [config.example.toml](config.example.toml) |

`immich-people-export export --help` shows all of them.

### Hard links instead of copies

A copy of a large library needs a lot of space. If the output folder is on the
**same file system** as the originals, hard links need almost none:

```bash
immich-people-export export -o /volume1/people --mode hardlink \
  --path-map /path/inside/immich=/volume1/photos
```

`--path-map` says where a folder that Immich sees is on this machine. Things to
know:

- A hard link **is** the original under a second name. If you edit one, you edit
  both. Deleting one leaves the other.
- It does not protect you from anything a backup should protect you from.
- In Docker, originals and output must be inside the same mounted volume, so the
  originals cannot be mounted read-only.
- Linux may only allow links to files you own or can write to.

## Good to know

- Only people **with a name** count. Hidden people are ignored.
- Several people with the same name in Immich share one folder. Upper and lower
  case make no difference.
- With `--person Anna`, a photo of Anna and Ben goes to Anna, because Ben was not
  chosen.
- If you rename a person or correct a face later, the next run adds the photo to
  the right folder. The old copy stays, because the tool never deletes on its
  own. To start fresh, use `undo` and export again.
- Videos are left out unless you add `--videos`. The preview tells you how many.
- For live photos only the still image is exported, unless you add
  `--live-photos`. With `--mode hardlink` this fails for videos that Immich took
  out of the image itself, because they are not among your originals.
- You get the original files. Edits made in Immich are not included.
- Archived photos are included. Trash, locked folder and offline files are not.
- For photos in external libraries Immich has no checksum of the content. The
  tool then compares the file size.

## Undo

The tool writes a journal to `.immich-people-export` in the output folder. With
it, `undo --apply` removes the exported files again. Files you have changed or
added stay. If you delete the journal, the tool no longer knows its files and
leaves all of them alone.

## Similar tools

- [fileworks/immich-export](https://github.com/fileworks/immich-export) exports a
  whole library with albums, people and tags. Its people folders contain symbolic
  links.
- [facesort](https://github.com/SujithThirumalaisamy/facesort) sorts a folder of
  event photos and starts its own temporary Immich for that.
- [immich-face-to-album](https://github.com/romainrbr/immich-face-to-album) fills
  an album inside Immich with the photos of a person.

This tool is for real files, sorted by person, from the Immich you already use.

## How it was made

The code and its documentation were written with substantial help from an AI
assistant (Claude).

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

MIT licensed. This is an independent project, not affiliated with Immich.
