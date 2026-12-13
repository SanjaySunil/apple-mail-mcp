"""A fake Apple Mail data folder (Envelope Index + .emlx files) so tests never touch real mail."""

from __future__ import annotations

import sqlite3
import time
from email.message import EmailMessage
from pathlib import Path

import pytest

from apple_mail_mcp import server as s

NOW = int(time.time())
ICLOUD = "ACC1-ICLOUD"
GMAIL = "ACC2-GMAIL"
LOCAL = "LOCAL-MAC"

ACCOUNTS = {
    ICLOUD: {
        "name": "iCloud",
        "emails": ["me@icloud.example", "alias@me.example"],
        "enabled": True,
        "user_name": "me@icloud.example",
        "full_name": "Test User",
        "imap_host": "imap.mail.me.com",
        "smtp_host": "smtp.mail.me.com",
        "smtp_port": 587,
        "smtp_ssl": True,
        "imap_port": 993,
    },
    GMAIL: {
        "name": "Gmail",
        "emails": ["me@gmail.example"],
        "enabled": False,
        "user_name": "me@gmail.example",
        "full_name": "Test User",
        "imap_host": "imap.gmail.com",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_ssl": True,
        "imap_port": 993,
    },
}

SCHEMA = """
create table mailboxes (ROWID integer primary key, url text not null unique, total_count integer not null default 0,
  unread_count integer not null default 0, deleted_count integer default 0, unseen_count integer default 0, source integer);
create table addresses (ROWID integer primary key, address text not null, comment text not null default '');
create table subjects (ROWID integer primary key, subject text not null);
create table summaries (ROWID integer primary key, summary text not null);
create table messages (ROWID integer primary key, message_id integer default 0, global_message_id integer default 0,
  sender integer, subject_prefix text, subject integer not null, summary integer, date_sent integer, date_received integer,
  mailbox integer not null, flags integer default 0, read integer default 0, flagged integer default 0,
  deleted integer default 0, size integer default 0, conversation_id integer default 0);
create table recipients (ROWID integer primary key, message integer not null, address integer not null, type integer, position integer);
create table labels (message_id integer, mailbox_id integer, primary key (message_id, mailbox_id));
create table attachments (ROWID integer primary key, message integer not null, attachment_id text, name text);
"""

MAILBOXES = {
    1: f"imap://{ICLOUD}/INBOX",
    2: f"imap://{ICLOUD}/Sent%20Messages",
    3: f"imap://{ICLOUD}/Junk",
    4: f"imap://{GMAIL}/%5BGmail%5D/All%20Mail",
    5: f"imap://{GMAIL}/Work",
    6: f"local://{LOCAL}/Archive",
    7: f"imap://{ICLOUD}/Notifications/Business",
}


def make_mime(
    frm,
    to,
    subject,
    text=None,
    html=None,
    cc=None,
    reply_to=None,
    msgid=None,
    attachment=None,
    references=None,
) -> bytes:
    m = EmailMessage()
    m["From"] = frm
    m["To"] = to
    if cc:
        m["Cc"] = cc
    if reply_to:
        m["Reply-To"] = reply_to
    if references:
        m["References"] = references
    m["Subject"] = subject
    m["Message-ID"] = msgid or f"<{abs(hash(subject))}@example.com>"
    if text is not None:
        m.set_content(text)
        if html is not None:
            m.add_alternative(html, subtype="html")
    elif html is not None:
        m.set_content(html, subtype="html")
    if attachment:
        m.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename=attachment)
    return m.as_bytes()


def write_emlx(root: Path, account: str, mbox_path: str, msg_id: int, raw: bytes, partial=False):
    d = root / account
    for part in mbox_path.split("/"):
        d = d / f"{part}.mbox"
    data = d / "11111111-2222-3333-4444-555555555555" / "Data"
    shard = "/".join(reversed(str(msg_id // 1000))) if msg_id >= 1000 else ""
    folder = (data / shard / "Messages") if shard else (data / "Messages")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{msg_id}.partial.emlx" if partial else f"{msg_id}.emlx"
    plist = b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict></dict></plist>\n'
    (folder / name).write_bytes(f"{len(raw)}\n".encode() + raw + plist)


class FakeMail:
    def __init__(self, root: Path):
        self.root = root
        (root / "MailData").mkdir(parents=True)
        self.conn = sqlite3.connect(root / "MailData" / "Envelope Index")
        self.conn.executescript(SCHEMA)
        for mid, url in MAILBOXES.items():
            self.conn.execute("insert into mailboxes (ROWID, url, source) values (?, ?, ?)", (mid, url, 4 if mid == 5 else None))
        self._addr: dict = {}

    def addr(self, address, name=""):
        key = (address, name)
        if key not in self._addr:
            cur = self.conn.execute("insert into addresses (address, comment) values (?, ?)", key)
            self._addr[key] = cur.lastrowid
        return self._addr[key]

    def add(
        self,
        msg_id,
        mailbox,
        frm,
        subject,
        *,
        age,
        to=(),
        cc=(),
        read=1,
        deleted=0,
        conv=0,
        prefix="",
        summary=None,
        attachments=(),
        raw=None,
        partial=False,
        labels=(),
        msg_hash=0,
    ):
        fname, faddr = frm
        subj = self.conn.execute("insert into subjects (subject) values (?)", (subject,)).lastrowid
        summ = self.conn.execute("insert into summaries (summary) values (?)", (summary,)).lastrowid if summary else None
        self.conn.execute(
            "insert into messages (ROWID, message_id, sender, subject_prefix, subject, summary, date_sent, date_received,"
            " mailbox, read, deleted, conversation_id) values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (msg_id, msg_hash, self.addr(faddr, fname), prefix, subj, summ, NOW - age, NOW - age, mailbox, read, deleted, conv),
        )
        for kind, lst in ((0, to), (1, cc)):
            for pos, (n, a) in enumerate(lst):
                self.conn.execute(
                    "insert into recipients (message, address, type, position) values (?,?,?,?)",
                    (msg_id, self.addr(a, n), kind, pos),
                )
        for i, name in enumerate(attachments):
            self.conn.execute("insert into attachments (message, attachment_id, name) values (?,?,?)", (msg_id, str(i), name))
        for lab in labels:
            self.conn.execute("insert into labels (message_id, mailbox_id) values (?,?)", (msg_id, lab))
        if raw is not None:
            acct, path = s.parse_mailbox_url(MAILBOXES[mailbox])
            write_emlx(self.root, acct, path, msg_id, raw, partial)
        self.conn.commit()


@pytest.fixture
def mail(tmp_path, monkeypatch):
    root = tmp_path / "V10"
    fake = FakeMail(root)
    me = ("Test User", "me@icloud.example")
    alice = ("Alice", "alice@example.com")

    fake.add(
        5,
        1,
        alice,
        "Lunch tomorrow?",
        age=3600,
        to=[("", "me@icloud.example")],
        read=0,
        conv=100,
        summary="Want to grab lunch at noon?",
        raw=make_mime(
            "Alice <alice@example.com>",
            "me@icloud.example",
            "Lunch tomorrow?",
            text="Want to grab lunch at noon?\n\nAlice",
            msgid="<lunch-1@example.com>",
            references="<earlier@example.com>",
        ),
    )
    fake.add(
        1234,
        2,
        me,
        "Lunch tomorrow?",
        prefix="Re: ",
        age=1800,
        to=[("Alice", "alice@example.com")],
        conv=100,
        raw=make_mime(
            "Test User <me@icloud.example>",
            "Alice <alice@example.com>",
            "Re: Lunch tomorrow?",
            text="Sure, noon works.",
            msgid="<lunch-2@icloud.example>",
        ),
    )
    fake.add(7, 3, ("", "spam@spam.example"), "WIN A PRIZE", age=600, read=0, summary="click here")
    fake.add(
        8,
        1,
        ("Bob", "bob@example.com"),
        "Quarterly report",
        age=2 * 86400 + 600,
        to=[("", "alias@me.example")],
        cc=[("Carol", "carol@example.com"), ("", "me@icloud.example")],
        attachments=["report.pdf"],
        raw=make_mime(
            "Bob <bob@example.com>",
            "alias@me.example",
            "Quarterly report",
            html="<html><head><style>p{color:red}</style></head><body><p>Hi team,</p>"
            "<p>See <b>attached</b> &amp; reply.</p><a href='https://example.com/q3'>link</a></body></html>",
            cc="Carol <carol@example.com>, me@icloud.example",
            reply_to="bob-replies@example.com",
            msgid="<report-8@example.com>",
            attachment="report.pdf",
        ),
    )
    fake.add(
        9,
        4,
        ("Dana", "dana@example.com"),
        "Invoice 42",
        age=3 * 86400,
        read=0,
        to=[("", "me@gmail.example")],
        labels=[5],
        summary="Payment due",
        raw=make_mime("Dana <dana@example.com>", "me@gmail.example", "Invoice 42", text="Payment due friday. Thanks!"),
    )
    fake.add(10, 1, ("Eve", "eve@example.com"), "Not downloaded", age=5 * 86400, summary="Preview only text")
    fake.add(
        11,
        1,
        ("Frank", "frank@example.com"),
        "Big file",
        age=6 * 86400,
        partial=True,
        raw=make_mime("Frank <frank@example.com>", "me@icloud.example", "Big file", text="See the big attachment."),
    )
    fake.add(12, 1, ("Gail", "gail@example.com"), "Deleted one", age=100, deleted=1)
    fake.add(
        13,
        7,
        ("Shop", "shop@example.com"),
        "Your order shipped",
        age=4 * 86400,
        summary="Tracking number inside",
        raw=make_mime("Shop <shop@example.com>", "me@icloud.example", "Your order shipped", text="Tracking: ZX123"),
    )
    fake.add(14, 6, ("Old", "old@example.com"), "Archived locally", age=30 * 86400)

    monkeypatch.setattr(s, "MAIL_ROOT", root)
    monkeypatch.setattr(s, "DB_PATH", root / "MailData" / "Envelope Index")
    monkeypatch.setattr(s, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(s, "DRAFTS_FILE", tmp_path / "state" / "drafts.json")
    monkeypatch.setattr(s, "_accounts_cache", ACCOUNTS)
    monkeypatch.setattr(s, "_accounts_cache_at", 1e18)
    monkeypatch.setattr(s, "_accounts_error", None)
    monkeypatch.setattr(s, "_mailboxes_cache", None)
    monkeypatch.setattr(s, "_data_dirs", {})
    # Signatures: none configured in the fake folder.
    return fake


class FakeSMTP:
    instances: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.ssl_wrapped = host, port, context is not None
        self.started_tls = False
        self.logged_in = None
        self.sent = []
        self.refuse: dict = {}
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, user, pw):
        self.logged_in = (user, pw)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent.append((msg, from_addr, list(to_addrs)))
        return self.refuse


class FakeIMAP:
    instances: list = []

    def __init__(self, host, port, ssl_context=None):
        self.host, self.port = host, port
        self.appended = []
        FakeIMAP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, u, p):
        pass

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Sent Messages"']

    def append(self, mailbox, flags, date, data):
        self.appended.append((mailbox, flags, data))
        return "OK", [b""]


@pytest.fixture
def net(monkeypatch):
    """Fake SMTP/IMAP servers and a Keychain that has a password."""
    FakeSMTP.instances.clear()
    FakeIMAP.instances.clear()
    monkeypatch.setattr(s.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(s.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(s.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(s, "keychain_password", lambda login: "app-pass-1234")
    return {"smtp": FakeSMTP.instances, "imap": FakeIMAP.instances}
