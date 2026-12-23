# Security

Please report security problems privately through **Security > Report a
vulnerability** on GitHub, not in a public issue.

What the tool guards against, and how:

| Risk | Protection |
|---|---|
| Changing or losing photos in Immich | Only reads from Immich. Needs no write permission. |
| Overwriting your files | New files are created exclusively. An existing name leads to a new name or an error. |
| `undo` deleting the wrong file | Removes only files from its own journal whose content is unchanged, and never the last name of a hard-linked file. |
| Leaking the API key | Not accepted as an option or in the config file, never printed, never sent to another address after a redirect. |
| Harmful names from the server | Names are cleaned, ids are checked, symbolic links in the output folder are not followed. |
| Damaged downloads | Length and, for uploaded photos, checksum are compared before a file gets its final name. |
| Supply chain | No runtime dependencies. GitHub Actions are pinned to commits. |

The journal in `.immich-people-export` contains the names of your people and
files. Do not publish it.
