# Contributing

Thanks for helping. Bug reports, fixes and new tools are all welcome.

## Setup

```bash
uv sync
uv run pytest            # offline: a fake Mail database is built for each test
uv run pytest -m live    # optional: read-only checks against your own Mail
uv run ruff check . && uv run ruff format .
```

## Ground rules

- **Never commit real email.** Tests use the synthetic mailbox in `tests/conftest.py`; extend it for new cases.
- **Reading stays read-only.** Open Mail's database with `mode=ro` and never write to Mail's folders.
- **Anything that sends, moves or deletes mail must use the draft → preview → `confirm=true` pattern**, so the user always sees and approves the action.
- Don't send mail through AppleScript: Mail wraps scripted bodies in a quote block and returns blank replies.
- Add a test for every bug you fix.
