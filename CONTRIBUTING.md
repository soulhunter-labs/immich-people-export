# Contributing

Bug reports, ideas and pull requests are welcome.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check . && ruff format . && mypy && pytest
```

The tests use a small simulated Immich server (`tests/fake_immich.py`), so you
need no Immich to work on the tool.

Please keep three rules:

1. Never write to Immich.
2. Never overwrite or delete a file that the tool did not create.
3. No runtime dependencies without a very good reason.
