"""Apple Mail MCP server.

Reading goes straight to Mail's own index database and message files on disk,
read-only, so it is fast and gives the same answer every time.

Sending never goes through Mail's scripting, which wraps every scripted body in a
quote block and produces blank replies. Instead a draft is created and shown to
the user first, and only an explicit confirm sends it over SMTP with the account's
app-specific password from the macOS Keychain. A copy is then filed in Sent.
"""

from __future__ import annotations

import email
import email.policy
import glob
import html
import imaplib
import json
import mimetypes
import os
import re
import shutil
import smtplib
import sqlite3
import ssl
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from urllib.parse import unquote

from mcp.server.fastmcp import FastMCP


def _find_mail_root() -> Path:
    """Mail keeps its data in ~/Library/Mail/V<n>; the number changes with macOS versions."""
    if os.environ.get("APPLE_MAIL_DIR"):
        return Path(os.environ["APPLE_MAIL_DIR"]).expanduser()
    base = Path.home() / "Library" / "Mail"
    try:
        versions = sorted(
            (p for p in base.glob("V*") if p.name[1:].isdigit() and (p / "MailData").is_dir()), key=lambda p: int(p.name[1:])
        )
    except PermissionError:
        versions = []
    return versions[-1] if versions else base / "V10"


MAIL_ROOT = _find_mail_root()
DB_PATH = MAIL_ROOT / "MailData" / "Envelope Index"
STATE_DIR = Path(os.environ.get("APPLE_MAIL_MCP_STATE", Path.home() / ".apple-mail-mcp"))
DRAFTS_FILE = STATE_DIR / "drafts.json"

# Mailboxes left out of "recent mail" unless asked for by name.
NOISE_RE = re.compile(
    r"(^|/)(sent( messages| mail)?|trash|deleted messages|junk|spam|drafts|outbox|sendlater|recovered messages.*)$", re.I
)

mcp = FastMCP(
    "apple-mail",
    instructions=(
        "Apple Mail on this Mac. Message ids are stable integers: always use the id from a "
        "list/search result, never guess one. To send anything: call draft_email or draft_reply, "
        "show the user the exact preview it returns, wait for a clear yes, then call send_draft "
        "with confirm=true. If the user asks for changes, call update_draft and show the new "
        "preview again before sending."
    ),
)


# ---------------------------------------------------------------- database


def db() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise RuntimeError(f"Mail database not found at {DB_PATH}. Is Apple Mail set up on this Mac?")
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("select 1 from messages limit 1")
        return conn
    except sqlite3.OperationalError as e:
        raise RuntimeError(
            "Can't open Apple Mail's database: macOS hasn't given this server Full Disk Access. "
            "Some apps (the Claude desktop app among them) don't pass their own access on to the servers they start, "
            "so turning it on for the app isn't always enough. Add the program that starts this server"
            f"{_launcher_hint()} under System Settings > Privacy & Security > Full Disk Access, "
            f"then restart the app. ({e})"
        ) from e


def _launcher_hint() -> str:
    """Best-effort ' (/path/to/uv)' naming the program that started us, for the Full Disk Access error."""
    try:
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(os.getppid())], capture_output=True, text=True, timeout=2)
        name = out.stdout.strip()
        path = name if name.startswith("/") else shutil.which(name) if name else None
        if path:
            return f" ({os.path.realpath(path)})"
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


_accounts_cache: dict | None = None
_accounts_error: str | None = None
_accounts_cache_at = 0.0


def accounts() -> dict[str, dict]:
    """account uuid -> {name, emails}. From Mail via AppleScript, cached 10 min."""
    global _accounts_cache, _accounts_cache_at
    if _accounts_cache is not None and time.time() - _accounts_cache_at < 600:
        return _accounts_cache
    script = """
    tell application "Mail"
      set out to ""
      repeat with a in every account
        set AppleScript's text item delimiters to ","
        set emails to ""
        try
          set emails to (email addresses of a) as string
        end try
        set f to {"", "", "", "", "", "", ""}
        try
          set item 1 of f to (user name of a) as string
        end try
        try
          set item 2 of f to (full name of a) as string
        end try
        try
          set item 3 of f to (server name of a) as string
        end try
        try
          set item 4 of f to (server name of smtp server of a) as string
        end try
        try
          set item 5 of f to (port of smtp server of a) as string
        end try
        try
          set item 6 of f to (uses ssl of smtp server of a) as string
        end try
        try
          set item 7 of f to (port of a) as string
        end try
        set AppleScript's text item delimiters to tab
        set out to out & (id of a) & tab & (name of a) & tab & emails & tab & (enabled of a as string) & tab & (f as string) & linefeed
      end repeat
      return out
    end tell"""
    result: dict[str, dict] = {}
    global _accounts_error
    try:
        out = osascript(script, timeout=30)
        _accounts_error = None
        for line in out.splitlines():
            parts = line.split("\t") + [""] * 11
            if not parts[0]:
                continue
            result[parts[0]] = {
                "name": parts[1],
                "emails": [e.strip() for e in parts[2].split(",") if e.strip()],
                "enabled": parts[3] != "false",
                "user_name": parts[4],
                "full_name": parts[5],
                "imap_host": parts[6],
                "smtp_host": parts[7],
                "smtp_port": int(parts[8]) if parts[8].isdigit() else 0,
                "smtp_ssl": parts[9] != "false",
                "imap_port": int(parts[10]) if parts[10].isdigit() else 993,
            }
    except Exception as e:
        hint = (
            "Allow the app running this server to control Mail in System Settings > Privacy & Security > Automation."
            if "-1743" in str(e) or "not allowed" in str(e).lower()
            else "Is Mail set up and able to open?"
        )
        _accounts_error = f"Couldn't ask Mail for its accounts, so account names and sending won't work. {hint} ({e})"
    _accounts_cache, _accounts_cache_at = result, time.time()
    return result


def parse_mailbox_url(url: str) -> tuple[str, str]:
    """'imap://UUID/Notifications/Business' -> (UUID, 'Notifications/Business')."""
    m = re.match(r"^[a-z]+://([^/]+)/?(.*)$", url)
    if not m:
        return "", url
    return m.group(1), unquote(m.group(2))


def account_name(acct_id: str, local: bool = False) -> str:
    if local:
        return "On My Mac"
    acct = accounts().get(acct_id)
    return acct["name"] if acct else acct_id


_mailboxes_cache: dict[int, dict] | None = None


def mailboxes(conn) -> dict[int, dict]:
    global _mailboxes_cache
    if _mailboxes_cache is None or len(_mailboxes_cache) != conn.execute("select count(*) from mailboxes").fetchone()[0]:
        res = {}
        for r in conn.execute("select ROWID, url, total_count, unread_count, source from mailboxes"):
            acct, path = parse_mailbox_url(r["url"])
            res[r["ROWID"]] = {
                "id": r["ROWID"],
                "url": r["url"],
                "account_id": acct,
                "path": path,
                "total": r["total_count"],
                "unread": r["unread_count"],
                "is_label": r["source"] is not None,
                "noise": bool(NOISE_RE.search(path)),
                "local": r["url"].startswith("local://"),
            }
        _mailboxes_cache = res
    return _mailboxes_cache


def resolve_account(account: str | None) -> str | None:
    """Match an account by name, email or id. Returns account uuid."""
    if not account:
        return None
    a = account.strip().lower()
    accts = accounts()
    for aid, info in accts.items():
        if a == aid.lower() or a == info["name"].lower() or a in [e.lower() for e in info["emails"]]:
            return aid
    for aid, info in accts.items():
        if a in info["name"].lower() or any(a in e.lower() for e in info["emails"]):
            return aid
    known = "; ".join(f"{i['name']} ({', '.join(i['emails'])})" for i in accts.values())
    raise ValueError(f"No account matches '{account}'. Accounts: {known}")


def resolve_mailboxes(conn, mailbox: str, acct_id: str | None) -> list[int]:
    mb = mailboxes(conn)
    want = mailbox.strip().strip("/").lower()
    aliases = {"inbox": "inbox", "sent": "sent", "trash": "trash", "junk": "junk", "spam": "junk", "drafts": "drafts"}
    hits = []
    for m in mb.values():
        if acct_id and m["account_id"] != acct_id:
            continue
        p = m["path"].lower()
        leaf = p.rsplit("/", 1)[-1]
        if p == want or leaf == want:
            hits.append(m["id"])
        elif (
            want in aliases
            and aliases[want] != "inbox"
            and aliases[want] in leaf.replace("deleted messages", "trash").replace("spam", "junk")
        ):
            hits.append(m["id"])
    if not hits:
        raise ValueError(f"No mailbox matches '{mailbox}'. Call list_mailboxes to see them.")
    return hits


def parse_since(value: str | None) -> int | None:
    """'7d', '24h', '2026-12-01' -> unix seconds."""
    if not value:
        return None
    v = value.strip().lower()
    m = re.fullmatch(r"(\d+)\s*([hdwm])", v)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n), "m": timedelta(days=30 * n)}[unit]
        return int((datetime.now(timezone.utc) - delta).timestamp())
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Bad date '{value}'. Use e.g. '7d', '24h' or '2026-12-01'.") from None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return int(dt.timestamp())


def fmt_time(ts: int | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()


def fmt_addr(address: str | None, comment: str | None) -> str:
    if not address:
        return ""
    return f"{comment} <{address}>" if comment else address


BASE_SELECT = """
select m.ROWID as id, m.message_id as msg_hash, m.date_received, m.date_sent, m.read, m.flagged, m.mailbox, m.conversation_id,
       m.subject_prefix, s.subject, a.address as from_addr, a.comment as from_name,
       su.summary, m.size,
       (select count(*) from attachments at where at.message = m.ROWID) as n_attachments
from messages m
left join subjects s on s.ROWID = m.subject
left join addresses a on a.ROWID = m.sender
left join summaries su on su.ROWID = m.summary
"""


def row_to_brief(conn, r, snippet_len=160) -> dict:
    mb = mailboxes(conn).get(r["mailbox"], {})
    labels = [
        mailboxes(conn)[x[0]]["path"]
        for x in conn.execute("select mailbox_id from labels where message_id=?", (r["id"],))
        if x[0] in mailboxes(conn)
    ]
    subject = ((r["subject_prefix"] or "") + (r["subject"] or "")).strip() or "(no subject)"
    out = {
        "id": r["id"],
        "date": fmt_time(r["date_received"]),
        "from": fmt_addr(r["from_addr"], r["from_name"]),
        "subject": subject,
        "account": account_name(mb.get("account_id", ""), mb.get("local", False)),
        "mailbox": mb.get("path", ""),
        "unread": not r["read"],
    }
    if labels:
        out["labels"] = labels
    if r["flagged"]:
        out["flagged"] = True
    if r["n_attachments"]:
        out["attachments"] = r["n_attachments"]
    if snippet_len and r["summary"]:
        out["snippet"] = re.sub(r"[\s\u00ad\u200c\u034f]+", " ", r["summary"]).strip()[:snippet_len]
    out["_dup"] = r["msg_hash"] or None
    return out


def build_filters(conn, account, mailbox, unread_only, since, until, include_noise):
    where, params = ["m.deleted = 0"], []
    acct_id = resolve_account(account)
    mb = mailboxes(conn)
    if mailbox:
        ids = resolve_mailboxes(conn, mailbox, acct_id)
        ph = ",".join("?" * len(ids))
        where.append(f"(m.mailbox in ({ph}) or m.ROWID in (select message_id from labels where mailbox_id in ({ph})))")
        params += ids + ids
    else:
        if acct_id:
            ids = [m["id"] for m in mb.values() if m["account_id"] == acct_id]
            where.append(f"m.mailbox in ({','.join('?' * len(ids))})")
            params += ids
        if not include_noise:
            noise = [m["id"] for m in mb.values() if m["noise"]]
            if noise:
                ph = ",".join("?" * len(noise))
                where.append(
                    f"m.mailbox not in ({ph}) and not exists (select 1 from labels l where l.message_id = m.ROWID and l.mailbox_id in ({ph}))"
                )
                params += noise + noise
    if unread_only:
        where.append("m.read = 0")
    s = parse_since(since)
    if s:
        where.append("m.date_received >= ?")
        params.append(s)
    u = parse_since(until)
    if u:
        where.append("m.date_received < ?")
        params.append(u)
    return where, params


# ---------------------------------------------------------------- message files

_data_dirs: dict[int, list[Path]] = {}


def mbox_dir(mb: dict) -> Path:
    parts = [p for p in mb["path"].split("/") if p]
    d = MAIL_ROOT / mb["account_id"]
    for p in parts:
        d = d / f"{p}.mbox"
    return d


def find_emlx(conn, msg_id: int, mailbox_id: int) -> Path | None:
    mb = mailboxes(conn).get(mailbox_id)
    if not mb:
        return None
    if mailbox_id not in _data_dirs:
        _data_dirs[mailbox_id] = [Path(p) for p in glob.glob(str(mbox_dir(mb) / "*" / "Data"))] + [
            Path(p) for p in glob.glob(str(mbox_dir(mb) / "Data"))
        ]
    # Mail shards by the reversed digits of id // 1000: 27120 -> Data/7/2/Messages
    shard = "/".join(reversed(str(msg_id // 1000))) if msg_id >= 1000 else ""
    for data in _data_dirs[mailbox_id]:
        base = data / shard / "Messages" if shard else data / "Messages"
        for name in (f"{msg_id}.emlx", f"{msg_id}.partial.emlx"):
            if (base / name).exists():
                return base / name
    # Fallback: search the account folder.
    hits = glob.glob(str(MAIL_ROOT / mb["account_id"] / "**" / f"{msg_id}*.emlx"), recursive=True)
    return Path(hits[0]) if hits else None


def load_emlx(path: Path) -> email.message.Message:
    raw = path.read_bytes()
    nl = raw.index(b"\n")
    length = int(raw[:nl].strip())
    return email.message_from_bytes(raw[nl + 1 : nl + 1 + length], policy=email.policy.default)


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", "", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "- ", s)
    s = re.sub(
        r"""(?is)<a\s[^>]*?href\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""",
        lambda m: m.group(2) if m.group(2).strip() in m.group(1) else f"{m.group(2)} ({m.group(1)})",
        s,
    )
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[\u00ad\u200b\u200c\u034f\ufeff]", "", s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


def message_text(msg: email.message.Message) -> tuple[str, list[dict]]:
    plain, htm, atts = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = part.get_content_disposition()
        fname = part.get_filename()
        ctype = part.get_content_type()
        if disp == "attachment" or (fname and disp != "inline") or (fname and not ctype.startswith("text/")):
            payload = part.get_payload(decode=True)
            atts.append({"name": fname or "(unnamed)", "type": ctype, "size": len(payload) if payload else None})
            continue
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and htm is None:
            htm = content
    if plain and plain.strip():
        text = plain
    elif htm:
        text = html_to_text(htm)
    else:
        text = ""
    return text.strip(), atts


def osascript(script: str, args: list[str] | None = None, timeout: int = 60) -> str:
    p = subprocess.run(["osascript", "-", *(args or [])], input=script, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "AppleScript failed")
    return p.stdout.strip()


# ---------------------------------------------------------------- read tools


@mcp.tool()
def list_accounts() -> dict:
    """List the mail accounts in Apple Mail, with their addresses and unread counts."""
    conn = db()
    if not accounts() and _accounts_error:
        raise RuntimeError(_accounts_error)
    mb = mailboxes(conn)
    out = []
    for aid, info in accounts().items():
        boxes = [m for m in mb.values() if m["account_id"] == aid]
        inbox_unread = sum(m["unread"] for m in boxes if not m["noise"] and not m["is_label"])
        entry = {
            "account": info["name"],
            "emails": info["emails"],
            "enabled": info["enabled"],
            "unread": inbox_unread,
            "mailboxes": len(boxes),
        }
        if not info["enabled"]:
            newest = (
                conn.execute(
                    f"select max(date_received) from messages where mailbox in ({','.join('?' * len(boxes))})",
                    [m["id"] for m in boxes],
                ).fetchone()[0]
                if boxes
                else None
            )
            entry["warning"] = (
                f"This account is turned off in Mail, so its mail stops at {fmt_time(newest)}. "
                "Turn it on in Mail > Settings > Accounts to get new mail."
            )
        out.append(entry)
    return {"accounts": out}


@mcp.tool()
def list_mailboxes(account: str | None = None) -> dict:
    """List mailboxes (folders and Gmail labels) with total and unread counts.

    account: account name or email address (optional).
    """
    conn = db()
    acct_id = resolve_account(account)
    out = []
    for m in sorted(mailboxes(conn).values(), key=lambda m: (m["account_id"], m["path"])):
        if acct_id and m["account_id"] != acct_id:
            continue
        out.append(
            {
                "account": account_name(m["account_id"], m["local"]),
                "mailbox": m["path"],
                "total": m["total"],
                "unread": m["unread"],
            }
        )
    return {"mailboxes": out}


@mcp.tool()
def list_messages(
    account: str | None = None,
    mailbox: str | None = None,
    unread_only: bool = False,
    since: str | None = None,
    until: str | None = None,
    limit: int = 25,
    offset: int = 0,
    include_sent_trash_junk: bool = False,
) -> dict:
    """List recent emails, newest first. This is the tool for "check my email" / "what's new".

    By default covers all accounts and leaves out Sent, Trash, Junk and Drafts.
    account: name or email address. mailbox: e.g. "INBOX", "Sent", "Notifications/Business".
    since/until: "24h", "7d", "2w" or a date like "2026-12-01".
    Returns ids to pass to read_message / get_thread / draft_reply.
    """
    conn = db()
    where, params = build_filters(conn, account, mailbox, unread_only, since, until, include_sent_trash_junk)
    limit = max(1, min(limit, 200))
    sql = f"{BASE_SELECT} where {' and '.join(where)} order by m.date_received desc limit ? offset ?"
    rows = conn.execute(sql, params + [limit + 1, offset]).fetchall()
    total = conn.execute(f"select count(*) from messages m where {' and '.join(where)}", params).fetchone()[0]
    msgs = dedupe([row_to_brief(conn, r) for r in rows[:limit]])
    return {"total_matching": total, "returned": len(msgs), "offset": offset, "has_more": len(rows) > limit, "messages": msgs}


def dedupe(msgs: list[dict]) -> list[dict]:
    """The same email can sit in two places (e.g. iCloud and a forward). Keep one, note the rest."""
    seen, out = {}, []
    for m in msgs:
        dup = m.pop("_dup", None)
        key = dup or (m["from"], m["subject"], m["date"])
        if key in seen:
            seen[key].setdefault("also_in", []).append(f"{m['account']}/{m['mailbox']}")
            continue
        seen[key] = m
        out.append(m)
    return out


@mcp.tool()
def search_messages(
    query: str | None = None,
    from_: str | None = None,
    to: str | None = None,
    subject: str | None = None,
    account: str | None = None,
    mailbox: str | None = None,
    since: str | None = None,
    until: str | None = None,
    unread_only: bool = False,
    has_attachments: bool = False,
    search_body: bool = False,
    include_sent_trash_junk: bool = True,
    limit: int = 25,
) -> dict:
    """Search emails, newest first. All filters are combined with AND, case-insensitive.

    query: words matched against sender, subject and preview text (every word must match).
    from_: sender name or address. to: recipient name or address (To or Cc).
    subject: text in the subject.
    search_body: also look inside full message bodies (slower; checks the newest 3000 candidates).
    Sent, Trash and Junk are included by default here so nothing is missed; set
    include_sent_trash_junk=false to leave them out.
    """
    conn = db()
    where, params = build_filters(conn, account, mailbox, unread_only, since, until, include_sent_trash_junk)
    if from_:
        where.append("(a.address like ? or a.comment like ?)")
        params += [f"%{from_}%"] * 2
    if to:
        where.append(
            "exists (select 1 from recipients r join addresses ra on ra.ROWID = r.address "
            "where r.message = m.ROWID and (ra.address like ? or ra.comment like ?))"
        )
        params += [f"%{to}%"] * 2
    if subject:
        where.append("s.subject like ?")
        params.append(f"%{subject}%")
    if has_attachments:
        where.append("exists (select 1 from attachments at where at.message = m.ROWID)")
    words = [w for w in re.split(r"\s+", query or "") if w]
    body_hits: list = []
    if words and not search_body:
        for w in words:
            where.append("(s.subject like ? or a.address like ? or a.comment like ? or su.summary like ?)")
            params += [f"%{w}%"] * 4
    sql = f"{BASE_SELECT} where {' and '.join(where)} order by m.date_received desc"
    limit = max(1, min(limit, 200))
    if words and search_body:
        checked = 0
        for r in conn.execute(sql + " limit 3000", params):
            checked += 1
            hay = " ".join(str(x or "") for x in (r["subject"], r["from_addr"], r["from_name"], r["summary"])).lower()
            if not all(w.lower() in hay for w in words):
                path = find_emlx(conn, r["id"], r["mailbox"])
                if path:
                    try:
                        hay += " " + message_text(load_emlx(path))[0].lower()
                    except Exception:
                        pass
            if all(w.lower() in hay for w in words):
                body_hits.append(r)
                if len(body_hits) >= limit:
                    break
        msgs = dedupe([row_to_brief(conn, r) for r in body_hits])
        return {"returned": len(msgs), "checked": checked, "messages": msgs}
    rows = conn.execute(sql + " limit ?", params + [limit]).fetchall()
    msgs = dedupe([row_to_brief(conn, r) for r in rows])
    out = {"returned": len(msgs), "messages": msgs}
    if not msgs and words:
        out["hint"] = "Nothing in sender/subject/preview. Try search_body=true to look inside message bodies."
    return out


@mcp.tool()
def read_message(id: int, max_chars: int = 20000, include_headers: bool = False) -> dict:
    """Read one email in full: headers, recipients, body text and attachment list.

    id: from list_messages / search_messages / get_thread.
    """
    conn = db()
    r = conn.execute(f"{BASE_SELECT} where m.ROWID = ?", (id,)).fetchone()
    if not r:
        raise ValueError(f"No message with id {id}.")
    out = row_to_brief(conn, r, snippet_len=0)
    out.pop("_dup", None)
    recips = {"to": [], "cc": [], "bcc": []}
    for rr in conn.execute(
        "select r.type, ra.address, ra.comment from recipients r join addresses ra on ra.ROWID = r.address "
        "where r.message = ? order by r.type, r.position",
        (id,),
    ):
        recips[{0: "to", 1: "cc", 2: "bcc"}.get(rr["type"], "to")].append(fmt_addr(rr["address"], rr["comment"]))
    out.update({k: v for k, v in recips.items() if v})
    path = find_emlx(conn, id, r["mailbox"])
    if path:
        msg = load_emlx(path)
        body, atts = message_text(msg)
        if msg.get("Reply-To"):
            out["reply_to"] = str(msg["Reply-To"])
        out["message_id_header"] = str(msg.get("Message-ID", "")).strip()
        if include_headers:
            out["headers"] = {
                k: str(v)
                for k, v in msg.items()
                if k.lower()
                in (
                    "from",
                    "to",
                    "cc",
                    "date",
                    "subject",
                    "reply-to",
                    "message-id",
                    "in-reply-to",
                    "references",
                    "list-unsubscribe",
                )
            }
        if atts:
            out["attachments"] = atts
        if path.name.endswith(".partial.emlx"):
            out["note"] = "Attachments weren't downloaded by Mail; the body text is complete."
    else:
        body = r["summary"] or ""
        out["note"] = "Mail hasn't downloaded this message's body yet; showing the preview only. Opening it in Mail downloads it."
    if len(body) > max_chars:
        body = (
            body[:max_chars]
            + f"\n\n[... cut at {max_chars} of {len(body)} characters; call again with a larger max_chars for the rest]"
        )
    out["body"] = body
    return out


@mcp.tool()
def get_thread(id: int, max_chars_each: int = 4000) -> dict:
    """Get the whole conversation a message belongs to, oldest first, including your replies."""
    conn = db()
    r = conn.execute("select conversation_id from messages where ROWID = ?", (id,)).fetchone()
    if not r:
        raise ValueError(f"No message with id {id}.")
    rows = (
        conn.execute(
            f"{BASE_SELECT} where m.conversation_id = ? and m.deleted = 0 order by m.date_received asc", (r["conversation_id"],)
        ).fetchall()
        if r["conversation_id"]
        else conn.execute(f"{BASE_SELECT} where m.ROWID = ?", (id,)).fetchall()
    )
    out, seen = [], set()
    for row in rows:
        # The same email can be in several mailboxes (e.g. Inbox and Sent when you mail yourself).
        key = row["msg_hash"] or (row["from_addr"], row["subject"], row["date_received"])
        if key in seen:
            continue
        seen.add(key)
        full = read_message(row["id"], max_chars=max_chars_each)
        out.append(
            {k: full[k] for k in ("id", "date", "from", "to", "cc", "subject", "mailbox", "attachments", "body") if k in full}
        )
    return {"count": len(out), "messages": out}


# ---------------------------------------------------------------- drafts and sending


def load_drafts() -> dict:
    if DRAFTS_FILE.exists():
        return json.loads(DRAFTS_FILE.read_text())
    return {}


def save_drafts(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DRAFTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2))
    tmp.replace(DRAFTS_FILE)


def split_addrs(v: str | list[str] | None) -> list[str]:
    if not v:
        return []
    if isinstance(v, str):
        v = re.split(r"[,;]\s*", v)
    return [x.strip() for x in v if x and x.strip()]


ADDR_RE = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")


def check_addrs(addrs: list[str]) -> None:
    bad = [a for a in addrs if not ADDR_RE.search(a)]
    if bad:
        raise ValueError(f"Not valid email addresses: {bad}. Use full addresses, e.g. name@example.com.")


def resolve_from(
    from_account: str | None, fallback_mailbox_id: int | None = None, conn=None, prefer: list[str] | None = None
) -> tuple[str, str]:
    """Returns (account name, sender address)."""
    accts = accounts()
    if not accts:
        raise RuntimeError(_accounts_error or "Mail has no accounts set up.")
    if from_account:
        aid = resolve_account(from_account)
        info = accts[aid]
        addr = next((e for e in info["emails"] if e.lower() == from_account.lower()), info["emails"][0])
        return info["name"], addr
    if fallback_mailbox_id is not None and conn is not None:
        aid = mailboxes(conn)[fallback_mailbox_id]["account_id"]
        if aid in accts:
            # Reply from whichever of the account's addresses the email was sent to.
            mine = {e.lower(): e for e in accts[aid]["emails"]}
            hits = [mine[m.group(0).lower()] for a in (prefer or []) if (m := ADDR_RE.search(a)) and m.group(0).lower() in mine]
            addr = hits[0] if hits else accts[aid]["emails"][0]
            return accts[aid]["name"], addr
    aid = next(iter(accts))
    return accts[aid]["name"], accts[aid]["emails"][0]


def preview(d: dict) -> str:
    lines = [f"From:    {d.get('from_display') or d['from']}", f"To:      {', '.join(d['to']) or '(nobody)'}"]
    if d.get("cc"):
        lines.append(f"Cc:      {', '.join(d['cc'])}")
    if d.get("bcc"):
        lines.append(f"Bcc:     {', '.join(d['bcc'])}")
    lines.append(f"Subject: {d['subject']}")
    if d.get("attachments"):
        lines.append(f"Attach:  {', '.join(d['attachments'])}")
    lines += ["", d["body"]]
    if d.get("signature"):
        lines += ["", d["signature"]]
    if d["kind"] == "reply":
        o = d["original"]
        n = len(o.get("body", "").splitlines())
        lines += ["", f"On {o['date']}, {o['from']} wrote:", f"> [the original message, {n} lines, quoted]"]
    return "\n".join(lines)


def draft_result(d: dict) -> dict:
    return {
        "draft_id": d["id"],
        "preview": preview(d),
        "next_step": "Show the user this exact preview. Only after they say yes, call send_draft(draft_id, confirm=true). "
        "Nothing has been sent.",
    }


@mcp.tool()
def draft_email(
    to: list[str] | str,
    subject: str,
    body: str,
    cc: list[str] | str | None = None,
    bcc: list[str] | str | None = None,
    from_account: str | None = None,
    attachments: list[str] | None = None,
    include_signature: bool = True,
) -> dict:
    """Prepare a new email. Does NOT send. Returns a draft_id and the exact preview to show the user.

    from_account: account name or one of its addresses (defaults to the first account).
    attachments: absolute file paths.
    """
    to_l, cc_l, bcc_l = split_addrs(to), split_addrs(cc), split_addrs(bcc)
    check_addrs(to_l + cc_l + bcc_l)
    if not to_l:
        raise ValueError("Need at least one 'to' address.")
    for p in attachments or []:
        if not Path(p).expanduser().is_file():
            raise ValueError(f"Attachment not found: {p}")
    acct_name, addr = resolve_from(from_account)
    d = {
        "id": uuid.uuid4().hex[:8],
        "kind": "new",
        "account": acct_name,
        "from": addr,
        "from_display": from_display(addr),
        "signature": signature_for(addr) if include_signature else "",
        "to": to_l,
        "cc": cc_l,
        "bcc": bcc_l,
        "subject": subject,
        "body": body,
        "attachments": [str(Path(p).expanduser()) for p in attachments or []],
        "created": time.time(),
    }
    drafts = load_drafts()
    drafts[d["id"]] = d
    save_drafts(drafts)
    return draft_result(d)


@mcp.tool()
def draft_reply(
    id: int, body: str, reply_all: bool = False, extra_cc: list[str] | str | None = None, include_signature: bool = True
) -> dict:
    """Prepare a reply to a message. Does NOT send. Returns a draft_id and the exact preview.

    id: the message being replied to. It goes out from the account that received it,
    in the same thread, with the original quoted underneath.
    """
    conn = db()
    full = read_message(id, max_chars=8000, include_headers=True)
    r = conn.execute("select mailbox from messages where ROWID=?", (id,)).fetchone()
    acct_name, my_addr = resolve_from(None, r["mailbox"], conn, prefer=full.get("to", []) + full.get("cc", []))
    my_addrs = {e.lower() for info in accounts().values() for e in info["emails"]}
    sender = full.get("reply_to") or full["from"]
    to_l = [sender]
    cc_l = []
    if reply_all:
        for a in full.get("to", []) + full.get("cc", []):
            m = ADDR_RE.search(a)
            if m and m.group(0).lower() not in my_addrs and a not in to_l:
                cc_l.append(a)
    # If you are replying to your own sent message, reply to the original recipients.
    m = ADDR_RE.search(sender)
    if m and m.group(0).lower() in my_addrs:
        to_l = full.get("to", [])
    cc_l += split_addrs(extra_cc)
    subj = full["subject"]
    if not re.match(r"(?i)^re:", subj):
        subj = "Re: " + subj
    d = {
        "id": uuid.uuid4().hex[:8],
        "kind": "reply",
        "reply_to_id": id,
        "reply_all": reply_all,
        "account": acct_name,
        "from": my_addr,
        "from_display": from_display(my_addr),
        "signature": signature_for(my_addr) if include_signature else "",
        "to": to_l,
        "cc": cc_l,
        "bcc": [],
        "subject": subj,
        "body": body,
        "extra_cc": split_addrs(extra_cc),
        "attachments": [],
        "created": time.time(),
        "original": {
            "from": full["from"],
            "date": full["date"],
            "subject": full["subject"],
            "body": full["body"],
            "message_id": full.get("message_id_header", ""),
            "references": full.get("headers", {}).get("References", ""),
        },
    }
    drafts = load_drafts()
    drafts[d["id"]] = d
    save_drafts(drafts)
    return draft_result(d)


@mcp.tool()
def update_draft(
    draft_id: str,
    body: str | None = None,
    subject: str | None = None,
    to: list[str] | str | None = None,
    cc: list[str] | str | None = None,
    bcc: list[str] | str | None = None,
) -> dict:
    """Change a draft after the user asks for edits. Returns the new preview, which must be shown again."""
    drafts = load_drafts()
    d = drafts.get(draft_id)
    if not d:
        raise ValueError(f"No draft {draft_id}.")
    if body is not None:
        d["body"] = body
    if subject is not None:
        d["subject"] = subject
    for k, v in (("to", to), ("cc", cc), ("bcc", bcc)):
        if v is not None:
            d[k] = split_addrs(v)
            check_addrs(d[k])
    d.pop("approved_preview", None)
    save_drafts(drafts)
    return draft_result(d)


@mcp.tool()
def list_drafts() -> dict:
    """List drafts prepared with this server that haven't been sent yet."""
    return {
        "drafts": [
            {"draft_id": d["id"], "to": d["to"], "subject": d["subject"], "created": fmt_time(int(d["created"]))}
            for d in load_drafts().values()
            if not d.get("sent")
        ]
    }


@mcp.tool()
def discard_draft(draft_id: str) -> str:
    """Throw away a draft prepared with this server."""
    drafts = load_drafts()
    if drafts.pop(draft_id, None) is None:
        raise ValueError(f"No draft {draft_id}.")
    save_drafts(drafts)
    return f"Draft {draft_id} discarded."


SEND_NEW = r"""
on run argv
  set {theSender, theSubject, theBody, toList, ccList, bccList, attList, mode} to argv
  tell application "Mail"
    set m to make new outgoing message with properties {sender:theSender, subject:theSubject, content:theBody, visible:(mode is "open")}
    tell m
      repeat with a in my splitLines(toList)
        make new to recipient at end of to recipients with properties {address:a}
      end repeat
      repeat with a in my splitLines(ccList)
        make new cc recipient at end of cc recipients with properties {address:a}
      end repeat
      repeat with a in my splitLines(bccList)
        make new bcc recipient at end of bcc recipients with properties {address:a}
      end repeat
    end tell
    repeat with p in my splitLines(attList)
      tell content of m to make new attachment with properties {file name:(POSIX file p) as alias} at after last paragraph
    end repeat
    if mode is "send" then
      delay 1
      send m
    end if
  end tell
  return "ok"
end run
on splitLines(s)
  if s is "" then return {}
  set AppleScript's text item delimiters to linefeed
  return text items of s
end splitLines
"""

KEYCHAIN_SERVICE = "apple-mail-mcp"


def account_for_address(addr: str) -> dict:
    for info in accounts().values():
        if addr.lower() in [e.lower() for e in info["emails"]]:
            return info
    raise ValueError(f"{addr} isn't an address of any account in Mail.")


def from_display(addr: str) -> str:
    try:
        name = account_for_address(addr).get("full_name")
    except ValueError:
        name = ""
    return formataddr((name, addr)) if name else addr


def signature_for(addr: str) -> str:
    """Plain-text version of the signature Mail uses for this address's account, if any."""
    sig_dir = MAIL_ROOT / "MailData" / "Signatures"
    try:
        import plistlib

        amap = plistlib.loads((sig_dir / "AccountsMap.plist").read_bytes())
        aid = next(a for a, info in accounts().items() if addr.lower() in [e.lower() for e in info["emails"]])
        sig_ids = amap.get(aid, {}).get("Signatures", [])
        if not sig_ids:
            return ""
        raw = (sig_dir / f"{sig_ids[0]}.mailsignature").read_bytes()
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        return html_to_text(msg.get_content()) if msg.get_content_type() == "text/html" else msg.get_content().strip()
    except Exception:
        return ""


def full_text(d: dict) -> str:
    parts = [d["body"].rstrip()]
    if d.get("signature"):
        parts.append(d["signature"])
    text = "\n\n".join(parts)
    if d["kind"] == "reply":
        o = d["original"]
        quoted = "\n".join(">" + (" " + line if line else "") for line in o.get("body", "").splitlines())
        text += f"\n\nOn {o['date']}, {o['from']} wrote:\n\n{quoted}"
    return text + "\n"


def to_html(text: str) -> str:
    out, in_quote = [], False
    for line in text.split("\n"):
        q = line.startswith(">")
        if q and not in_quote:
            out.append('<blockquote style="margin:0 0 0 .8ex;border-left:1px solid #ccc;padding-left:1ex">')
        if not q and in_quote:
            out.append("</blockquote>")
        in_quote = q
        content = line[1:].lstrip() if q else line
        out.append(html.escape(content) + "<br>")
    if in_quote:
        out.append("</blockquote>")
    return '<html><body><div dir="auto">' + "\n".join(out) + "</div></body></html>"


def build_mime(d: dict) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = from_display(d["from"])
    msg["To"] = ", ".join(d["to"])
    if d.get("cc"):
        msg["Cc"] = ", ".join(d["cc"])
    msg["Subject"] = d["subject"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=d["from"].split("@")[-1])
    if d["kind"] == "reply" and d["original"].get("message_id"):
        mid = d["original"]["message_id"]
        msg["In-Reply-To"] = mid
        refs = (d["original"].get("references") or "").split()
        msg["References"] = " ".join(refs + [mid])
    text = full_text(d)
    msg.set_content(text)
    msg.add_alternative(to_html(text), subtype="html")
    for p in d.get("attachments", []):
        ctype, _ = mimetypes.guess_type(p)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(Path(p).read_bytes(), maintype=maintype, subtype=subtype, filename=Path(p).name)
    return msg


def keychain_password(login: str) -> str:
    p = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", login, "-w"], capture_output=True, text=True
    )
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(
            f"No app-specific password saved for {login}. Create one (iCloud: account.apple.com > Sign-In and "
            f"Security > App-Specific Passwords; Google: myaccount.google.com/apppasswords), then run this in "
            f"Terminal and paste it when asked:\n  security add-generic-password -s {KEYCHAIN_SERVICE} -a {login} -w\n"
            f"Nothing was sent."
        )
    return p.stdout.strip()


def smtp_send(d: dict) -> dict:
    acct = account_for_address(d["from"])
    login = acct["user_name"] or d["from"]
    password = keychain_password(login)
    host = acct.get("smtp_host") or ""
    if not host:
        raise RuntimeError(f"Don't know the outgoing mail server for {d['from']}.")
    msg = build_mime(d)
    rcpts = [m.group(0) for a in d["to"] + d.get("cc", []) + d.get("bcc", []) if (m := ADDR_RE.search(a))]
    ctx = ssl.create_default_context()
    port = acct.get("smtp_port") or 587
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=60, context=ctx)
    else:
        smtp = smtplib.SMTP(host, port, timeout=60)
    with smtp:
        if port != 465:
            smtp.starttls(context=ctx)
        smtp.login(login, password)
        refused = smtp.send_message(msg, from_addr=d["from"], to_addrs=rcpts)
    result = {
        "message_id": msg["Message-ID"],
        "server": host,
        "refused_recipients": {k: v[1].decode(errors="replace") for k, v in refused.items()} if refused else {},
    }
    # Gmail files sent mail itself; other servers need a copy put in Sent.
    if "gmail" in host or "gmail" in acct.get("imap_host", ""):
        result["sent_copy"] = "Gmail files sent mail in Sent automatically"
    elif acct.get("imap_host"):
        try:
            result["sent_copy"] = imap_append_sent(acct["imap_host"], login, password, msg, acct.get("imap_port") or 993)
        except Exception as e:
            result["sent_copy"] = f"Sent, but couldn't put a copy in your Sent folder: {e}"
    return result


def imap_append_sent(host: str, login: str, password: str, msg: EmailMessage, port: int = 993) -> str:
    with imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context()) as imap:
        imap.login(login, password)
        sent = None
        typ, data = imap.list()
        for line in data or []:
            line = line.decode(errors="replace")
            if "\\Sent" in line:
                sent = line.rsplit(' "/" ', 1)[-1].strip().strip('"')
                break
        sent = sent or "Sent Messages"
        imap.append(f'"{sent}"', "\\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        return f"saved in {sent}"


@mcp.tool()
def send_draft(draft_id: str, confirm: bool = False) -> dict:
    """Send a draft. Only call this after the user has seen the exact preview and said yes.

    confirm must be true. Sends directly through the account's mail server (not Mail's
    scripting, which mangles the formatting) and files a copy in Sent.
    """
    drafts = load_drafts()
    d = drafts.get(draft_id)
    if not d:
        raise ValueError(f"No draft {draft_id}. Call list_drafts to see them.")
    if d.get("sent"):
        raise ValueError(f"Draft {draft_id} was already sent at {fmt_time(int(d['sent']))}. Not sending it twice.")
    if not confirm:
        return {
            "sent": False,
            "preview": preview(d),
            "next_step": "Not sent. Show the user this preview and call again with confirm=true once they say yes.",
        }
    result = smtp_send(d)
    d["sent"] = time.time()
    d["message_id_header"] = result["message_id"]
    save_drafts(drafts)
    out = {"sent": True, "from": d["from"], "to": d["to"] + d.get("cc", []), "subject": d["subject"], **result}
    if result.get("refused_recipients"):
        out["warning"] = "The server refused some recipients; they did not get it."
    return out


@mcp.tool()
def open_draft_in_mail(draft_id: str) -> str:
    """Open a draft as a compose window in Mail so the user can edit and send it themselves. Does not send."""
    d = load_drafts().get(draft_id)
    if not d:
        raise ValueError(f"No draft {draft_id}.")
    osascript(
        SEND_NEW,
        [
            d["from"],
            d["subject"],
            full_text(dict(d, signature="")),
            "\n".join(d["to"]),
            "\n".join(d["cc"]),
            "\n".join(d["bcc"]),
            "\n".join(d["attachments"]),
            "open",
        ],
        timeout=90,
    )
    osascript('tell application "Mail" to activate')
    return "Opened in Mail. Nothing was sent."


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
