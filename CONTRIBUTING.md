# Contributing

Issues and PRs are welcome.

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format .
```

The tests build a fake Mail database (`tests/conftest.py`), so please never commit real email. Add a case there if you need one.

A few rules the code sticks to:

- Mail's database and folders are only ever opened read-only.
- Anything that sends, moves or deletes mail goes through a draft first and needs `confirm=true`.
- Don't send through AppleScript. Mail quote-wraps scripted bodies and blanks scripted replies.
