<!-- mcp-name: io.github.SanjaySunil/apple-mail-mcp -->

# apple-mail-mcp

[![CI](https://github.com/SanjaySunil/apple-mail-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/SanjaySunil/apple-mail-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/apple-mail-mcp-server.svg)](https://pypi.org/project/apple-mail-mcp-server/)

An MCP server for Apple Mail on macOS. It lets Claude (or Cursor, or any other MCP client) read, search and send email from the accounts you already have in Mail.app.

I wrote it because asking Claude to deal with my email through Mail kept going wrong. It would time out on big mailboxes, reply to the wrong message, or send something mangled. Most of that comes from driving Mail with AppleScript, so this mostly doesn't:

- Reading goes straight to Mail's own SQLite index and the `.emlx` files on disk, read-only. Listing and searching are fast, and every message keeps the same id, so "reply to that one" means the same email every time.
- Sending goes over SMTP using an app-specific password from your Keychain. On current macOS, Mail wraps any body you set through AppleScript in a quote block (plain-text readers see `>` on every line) and scripted replies come out blank. Sending directly avoids both, and replies get proper `In-Reply-To`/`References` headers so they stay in the thread.
- Nothing is sent until you've seen it. The AI drafts the email, you get the exact text back, and it only goes out when you say yes. The same draft can't be sent twice.

It works with iCloud, Gmail/Google Workspace, Outlook, Fastmail or anything else Mail can talk to over IMAP.

## Install

You need [uv](https://docs.astral.sh/uv/) (`brew install uv`).

Claude Code:

```bash
claude mcp add --scope user apple-mail -- uvx apple-mail-mcp-server
```

Claude Desktop, in `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "apple-mail": {
      "command": "uvx",
      "args": ["apple-mail-mcp-server"]
    }
  }
}
```

Cursor, VS Code and the rest take the same `command`/`args`. If the client can't find `uvx`, give it the full path (`which uvx`, usually `/opt/homebrew/bin/uvx`).

### Permissions

macOS won't let anything read Mail's data by default. Add whichever app runs the server (Claude, Cursor, your terminal) under System Settings > Privacy & Security > Full Disk Access, then restart it.

Some apps, the Claude desktop app included, don't pass their own access on to the servers they start. There, add the program in your config's `command` as well: the real file, so `/opt/homebrew/Cellar/uv/<version>/bin/uvx` rather than the `/opt/homebrew/bin/uvx` link (`readlink -f $(which uvx)` prints it). Homebrew changes that path when it upgrades uv, so add it again after an upgrade. The error message names the program to add.

The first time it looks up your accounts, macOS will also ask whether that app can control Mail. Say yes.

That's enough for reading. Try "what came in today?"

### Sending

To send, you need an app-specific password for the account. Your normal password won't work.

- iCloud: account.apple.com > Sign-In and Security > App-Specific Passwords
- Google: myaccount.google.com/apppasswords (needs 2-step verification on)
- Outlook.com, Yahoo and Fastmail all have an "app passwords" page in their security settings

Then put it in your Keychain under the account's login, usually its email address. The command prompts for the password so it doesn't end up in your shell history:

```bash
security add-generic-password -s apple-mail-mcp -a you@icloud.com -w
```

One iCloud login covers its aliases and custom-domain addresses too.

## Tools

| Tool | |
|---|---|
| `list_accounts` | Accounts, addresses and unread counts. Warns if an account is switched off in Mail. |
| `list_mailboxes` | Folders and Gmail labels |
| `list_messages` | Recent mail, newest first. Skips Sent/Trash/Junk/Drafts unless asked. Filters for account, mailbox, unread, `since`/`until` (`24h`, `7d`, `2026-01-31`). |
| `search_messages` | By words, sender, recipient, subject, date, unread, attachments. `search_body=true` also looks inside the message bodies. |
| `read_message` | The whole email: recipients, body as text, attachment names |
| `get_thread` | The conversation, oldest first, your replies included |
| `draft_email`, `draft_reply` | Write a new email or a reply/reply-all. Returns the exact text; doesn't send. |
| `update_draft` | Change a draft and get the new text back |
| `send_draft` | Send it. Needs `confirm=true`. Puts a copy in Sent. |
| `list_drafts`, `discard_draft` | Pending drafts |
| `open_draft_in_mail` | Open the draft in a Mail window to finish and send yourself. This goes through AppleScript, so it has the quote-block problem. |

Things you can ask:

- "Anything unread from the last two days I actually need to reply to?"
- "Find the invoice Dana sent last month. How much was it?"
- "Reply all to Bob: thanks, I'll look at it Monday."
- "Email ~/Downloads/contract.pdf to legal@example.com with a short note."

## Notes

- Mail's data lives in `~/Library/Mail/V10` on recent macOS. The server picks the newest `V*` folder; set `APPLE_MAIL_DIR` to override it.
- AppleScript is only used to get account names, addresses and server settings (and for `open_draft_in_mail`).
- Drafts are kept in `~/.apple-mail-mcp/drafts.json`. Nothing else is written anywhere, and your mail is never modified.
- If an account is switched off in Mail, its mail just stops at the day you switched it off.
- Messages Mail hasn't downloaded yet only show their preview line. Opening them in Mail once fixes that.

## Troubleshooting

"Can't open Apple Mail's database": the server doesn't have Full Disk Access yet, or the app hasn't been restarted since you gave it. If the app already has it, add the program the error names (usually `uvx` or `uv`); see [Permissions](#permissions).

"Couldn't ask Mail for its accounts": allow the app to control Mail under Privacy & Security > Automation.

"No app-specific password saved for ...": see [Sending](#sending). The `-a` value has to be the account's login.

SMTP authentication fails: make a new app-specific password.

## Development

```bash
git clone https://github.com/SanjaySunil/apple-mail-mcp
cd apple-mail-mcp
uv sync
uv run pytest            # uses a fake Mail database, safe to run anywhere
uv run pytest -m live    # read-only checks against your own Mail
```

To point a client at your checkout: `uv run --directory /path/to/apple-mail-mcp apple-mail-mcp`.

Things I'd like to add: mark read/flag/move/archive (behind the same confirm step), saving attachments, forwarding, and OAuth for Workspace accounts that don't allow app passwords. PRs welcome.

MIT licensed.
