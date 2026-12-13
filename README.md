<!-- mcp-name: io.github.SanjaySunil/apple-mail-mcp -->

# Apple Mail MCP Server

**Let Claude, Cursor and any MCP client read, search and send email through Apple Mail on your Mac: instantly, reliably, and only with your OK.**

[![CI](https://github.com/SanjaySunil/apple-mail-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/SanjaySunil/apple-mail-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/apple-mail-mcp-server.svg)](https://pypi.org/project/apple-mail-mcp-server/)
[![Python](https://img.shields.io/pypi/pyversions/apple-mail-mcp-server.svg)](https://pypi.org/project/apple-mail-mcp-server/)
[![macOS](https://img.shields.io/badge/platform-macOS-lightgrey.svg)](#requirements)
[![MCP](https://img.shields.io/badge/MCP-server-blue.svg)](https://modelcontextprotocol.io)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io) server for **Apple Mail (Mail.app) on macOS**. It works with **Claude Desktop, Claude Code, Cursor, VS Code, Windsurf** and any other MCP client, and covers every account you have in Mail: **iCloud, Gmail, Google Workspace, Outlook, Yahoo, Fastmail** and any IMAP server.

```text
You:    What did I get today that actually needs a reply?
Claude: 3 emails need you. Alice asked about lunch tomorrow at noon…
You:    Tell her noon works.
Claude: Here's the reply. Send it?
        From:    You <you@icloud.com>
        To:      Alice <alice@example.com>
        Subject: Re: Lunch tomorrow?
        Noon works, see you then!
You:    Yes
Claude: Sent. It's in your Sent folder, in the same thread.
```

---

## Why this one

Most Apple Mail integrations script Mail.app with AppleScript. That's where the trouble comes from:

| Problem with AppleScript-based mail tools | What this server does |
|---|---|
| Slow and times out on big mailboxes | Reads Mail's own SQLite index directly, **read-only**. Listing and search take milliseconds. |
| Picks the wrong message ("reply to that one" goes to the wrong email) | Every message has a **stable id** from Mail's database |
| **Every scripted email body is wrapped in a quote block** (recipients in plain-text clients see `> ` before every line) | Sends **real emails** over SMTP: clean plain-text + HTML, your Mail signature included |
| **Scripted replies come out blank** on current macOS | Real replies with `In-Reply-To` / `References` headers, so they **thread correctly** in Gmail, Outlook and Mail |
| The AI can send mail without you seeing it | **Draft → you see the exact email → you say yes → sent.** No confirm, no send. The same draft never goes out twice. |
| "Sent" but not really | Confirms the server accepted it, reports refused recipients, and files a copy in **Sent** |

Everything runs locally on your Mac. No cloud service sees your mail, and no mail data is stored except drafts you create.

## Features

- 📥 **Recent mail across all accounts**, newest first, with Junk, Trash, Sent and Drafts left out unless you ask
- 🔎 **Search** by words, sender, recipient, subject, date range, unread, or has-attachments, plus **full-text body search**
- 📖 **Read full emails**: HTML converted to clean text, links kept, attachments listed, To/Cc/Reply-To
- 🧵 **Whole conversations**, oldest first, including your own replies
- 🏷️ **Gmail labels** and nested folders work like mailboxes
- ✍️ **Draft, edit and send** new emails and replies (reply / reply-all) with attachments
- 🔐 **App-specific passwords in the macOS Keychain**, never in config files
- ✅ **56 offline tests** plus live read-only tests; CI on macOS

## Quick start

### 1. Install

You need [uv](https://docs.astral.sh/uv/) (`brew install uv`). Then add the server to your MCP client.

**Claude Desktop**: edit `~/Library/Application Support/Claude/claude_desktop_config.json`:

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

**Claude Code**:

```bash
claude mcp add --scope user apple-mail -- uvx apple-mail-mcp-server
```

**Cursor / VS Code / Windsurf**: add the same `command` / `args` as in the Claude Desktop config to your MCP settings.

> If your client can't find `uvx`, use its full path, which `which uvx` prints (e.g. `/opt/homebrew/bin/uvx`).

### 2. Give it permission to read Mail

macOS protects Mail's data. In **System Settings → Privacy & Security → Full Disk Access**, turn on the app that runs the server (Claude, Cursor, Terminal…), then restart that app.

The first time the server looks up your accounts, macOS asks whether the app may control **Mail**. Click **OK**.

That's it for reading. Try: *"What's in my inbox today?"*

### 3. (Optional) Enable sending

Sending goes straight to your mail provider, which needs an **app-specific password** for each account you send from:

| Provider | Where to create one |
|---|---|
| iCloud | [account.apple.com](https://account.apple.com) → Sign-In and Security → App-Specific Passwords |
| Gmail / Google Workspace | [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) (needs 2-Step Verification) |
| Outlook.com | [account.microsoft.com/security](https://account.microsoft.com/security) → Advanced security options → App passwords |
| Yahoo | Account Security → Generate app password |
| Fastmail | Settings → Privacy & Security → App passwords |

Save it in your Keychain under the account's **login** (usually your email address). The command asks for the password, so it never lands in your shell history:

```bash
security add-generic-password -s apple-mail-mcp -a you@icloud.com -w
```

One iCloud login also covers its aliases and custom-domain addresses.

## Tools

| Tool | What it does |
|---|---|
| `list_accounts` | Accounts, their addresses and unread counts. Warns when an account is switched off in Mail. |
| `list_mailboxes` | Folders and Gmail labels with total/unread counts |
| `list_messages` | Recent mail, newest first. Filter by account, mailbox, unread, `since` / `until` (`24h`, `7d`, `2026-01-31`). Paginated. |
| `search_messages` | Search by `query`, `from_`, `to`, `subject`, dates, unread, attachments. `search_body=true` looks inside bodies. |
| `read_message` | One email in full: recipients, body text, attachments, optional headers |
| `get_thread` | The whole conversation, oldest first |
| `draft_email` | Prepare a new email (to / cc / bcc / attachments / from-address). **Doesn't send.** Returns the exact preview. |
| `draft_reply` | Prepare a reply or reply-all, from the address the email was sent to, threaded and quoted. **Doesn't send.** |
| `update_draft` | Change a draft after feedback; returns the new preview |
| `send_draft` | Sends a draft. Needs `confirm=true`, refuses to send the same draft twice, files a copy in Sent. |
| `list_drafts` / `discard_draft` | Manage pending drafts |
| `open_draft_in_mail` | Opens the draft in a Mail compose window so you can finish and send it yourself |

### Things to ask

- *"Summarize my unread email from the last 2 days."*
- *"Find the invoice Dana sent last month and tell me the amount."*
- *"Show me the whole thread about the Q3 report."*
- *"Which newsletters did I get this week? Just the senders."*
- *"Reply all to Bob: thanks, I'll review it Monday."*
- *"Email the PDF in ~/Downloads/contract.pdf to legal@example.com with a short note."*

## How it works

```text
            ┌──────────── read-only ────────────┐
MCP client ─┤  ~/Library/Mail/V10/MailData/Envelope Index  (SQLite: senders, subjects, dates, flags)
 (Claude)   │  ~/Library/Mail/V10/<account>/…/*.emlx       (full messages, parsed with Python's email)
            └────────────────────────────────────┘
            ┌──────────── sending ──────────────┐
            │  draft → preview → user says yes → SMTP (STARTTLS / TLS) → IMAP APPEND to Sent
            └─ password from the macOS Keychain ─┘
```

- Mail's data folder (`V10`, `V9`, …) is found automatically. Override it with `APPLE_MAIL_DIR`.
- AppleScript is used only to read account names, addresses and server settings, and for `open_draft_in_mail`.
- Drafts are stored in `~/.apple-mail-mcp/drafts.json` (override with `APPLE_MAIL_MCP_STATE`).

## Privacy and safety

- **Local only.** The server talks to your MCP client over stdio, and to your own mail provider only when you send.
- **Read-only access** to Mail's database and files. It never changes, moves or deletes your mail.
- **No silent sending.** `send_draft` refuses without `confirm=true`, and the tool instructions tell the AI to show you the exact email and wait for your yes.
- **Passwords stay in the Keychain.** Nothing is written to config files or logs.

## Requirements

- macOS with Apple Mail set up (tested on macOS 27 with Mail data `V10`)
- Python 3.10+ (installed automatically by `uvx`)
- Full Disk Access for the app running the server

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Can't open Apple Mail's database" | Give the app running the server **Full Disk Access**, then restart it |
| "Couldn't ask Mail for its accounts" | System Settings → Privacy & Security → **Automation** → allow the app to control **Mail** |
| An account's mail is old | It's switched off in Mail → Settings → Accounts |
| "No app-specific password saved for …" | See [Enable sending](#3-optional-enable-sending). The `-a` value must be the account's login. |
| "Mail hasn't downloaded this message's body" | Open the message in Mail once, or turn off "Download attachments: None" for that account |
| SMTP authentication failed | Create a new app-specific password; your normal password won't work |

## Development

```bash
git clone https://github.com/SanjaySunil/apple-mail-mcp && cd apple-mail-mcp
uv sync
uv run pytest            # offline tests, using a fake Mail database
uv run pytest -m live    # read-only checks against your real Mail
uv run ruff check . && uv run ruff format --check .
```

Run your local copy from an MCP client with `uv run --directory /path/to/apple-mail-mcp apple-mail-mcp`. Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

## Roadmap

- [ ] Mark read/unread, flag, move and archive (behind the same confirmation pattern)
- [ ] Save attachments to disk
- [ ] Forwarding
- [ ] OAuth sending for Google Workspace accounts that block app passwords
- [ ] Exchange accounts (EWS) sending

## License

[MIT](LICENSE)

---

<sub>Keywords: Apple Mail MCP, Mail.app MCP server, macOS email MCP, Claude email integration, Claude Desktop Apple Mail, Claude Code email, Cursor email MCP, iCloud mail AI, Gmail via Apple Mail, AI email assistant for Mac, Model Context Protocol email.</sub>
