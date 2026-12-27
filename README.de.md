# immich-people-export

[English](README.md)

Exportiert deine Fotos aus [Immich](https://immich.app) in **einen normalen
Ordner pro Person**. Grundlage sind die Gesichter, die Immich schon erkannt hat.

- **Immich bleibt unverändert.** Das Tool liest nur.
- **Erst die Vorschau.** Ohne `--apply` wird nichts geschrieben.
- **Es überschreibt nie eine Datei.** `undo` entfernt nur, was das Tool selbst
  angelegt hat.
- **Einfach wiederholen:** Ein neuer Lauf ergänzt nur neue Fotos.

> **Frühe Version.** Getestet mit Immich 4.0.1 in Docker (WSL 2), echten Fotos und
> der Gesichtserkennung von Immich: 97 Fotos von 5 Personen exportiert, geprüft und
> mit `undo` wieder entfernt. Außerdem mit Immich 2.7.5 und erzeugten Bildern.
> Rückmeldungen zu größeren Bibliotheken sind willkommen. macOS sollte
> funktionieren, ist aber noch nicht getestet.

## Schnellstart

Du brauchst Immich ab Version 1.138 und Linux oder macOS mit Python ab
Version 3.11, oder Docker.

**1. API-Key anlegen:** in Immich unter *Kontoeinstellungen > API-Schlüssel*, nur
mit `asset.read`, `asset.download`, `person.read` und `user.read`.

**2. Installieren**

```bash
git clone https://github.com/soulhunter-labs/immich-people-export
cd immich-people-export
python3 -m venv .venv && . .venv/bin/activate
pip install .
```

**3. Key speichern und Verbindung testen**

```bash
(umask 077; cat > ~/.immich_api_key)   # Key einfügen, Enter, dann Strg+D
export IMMICH_API_KEY_FILE=~/.immich_api_key
export IMMICH_URL=http://192.168.1.10:2283
immich-people-export check
```

**4. Exportieren**

```bash
immich-people-export export -o /srv/personen --person Anna           # Vorschau
immich-people-export export -o /srv/personen --person Anna --apply   # wirklich
```

> **Der Zielordner darf nicht in einer externen Bibliothek von Immich liegen.**
> Sonst importiert Immich alle exportierten Fotos noch einmal.

## Wichtige Optionen

| Option | Bedeutung |
|---|---|
| `--person NAME`, `--exclude NAME` | Personen auswählen, mehrfach möglich |
| `--multi together` oder `each` | Fotos mit mehreren Personen: ein gemeinsamer Ordner (Standard) oder eine Kopie in jedem |
| `--unrecognized` | Auch Fotos ohne benannte Person |
| `--videos` | Auch Videos |
| `--live-photos` | Bei Live-Fotos auch das Video |
| `--naming original`, `date` oder `person` | `IMG_1.jpg`, `2024-05-01_12-30-00_IMG_1.jpg` oder `Anna_00001.jpg` |
| `--multi-folder`, `--unrecognized-folder` | Eigene Ordnernamen, zum Beispiel "Mehrere Personen" |
| `--mode hardlink` | Kein zusätzlicher Speicherplatz. Lies vorher den Abschnitt im englischen README. |

`verify` prüft die exportierten Dateien, `undo` zeigt und entfernt sie wieder.
Alles Weitere, auch Docker, steht im [englischen README](README.md).
