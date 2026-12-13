import email
import email.policy
import json

import pytest

from apple_mail_mcp import server as s


def parse(raw: bytes):
    return email.message_from_bytes(raw, policy=email.policy.default)


# ---------------------------------------------------------------- drafting


def test_draft_does_not_send_and_shows_exact_preview(mail, net):
    d = s.draft_email(to="bob@example.com", subject="Hi", body="Hello Bob", from_account="alias@me.example")
    assert d["preview"].splitlines()[:3] == ["From:    Test User <alias@me.example>", "To:      bob@example.com", "Subject: Hi"]
    assert "Hello Bob" in d["preview"]
    assert "Nothing has been sent" in d["next_step"]
    assert net["smtp"] == []


def test_draft_validation(mail, tmp_path):
    with pytest.raises(ValueError, match="valid email"):
        s.draft_email(to="bob", subject="x", body="y")
    with pytest.raises(ValueError, match="at least one"):
        s.draft_email(to=[], subject="x", body="y")
    with pytest.raises(ValueError, match="Attachment not found"):
        s.draft_email(to="a@b.example", subject="x", body="y", attachments=[str(tmp_path / "missing.pdf")])
    with pytest.raises(ValueError, match="No account"):
        s.draft_email(to="a@b.example", subject="x", body="y", from_account="nobody@nowhere.example")


def test_address_lists_accept_strings_and_lists(mail):
    d = s.draft_email(to="a@x.example, b@x.example; c@x.example", cc=["d@x.example"], subject="s", body="b")
    stored = s.load_drafts()[d["draft_id"]]
    assert stored["to"] == ["a@x.example", "b@x.example", "c@x.example"]
    assert stored["cc"] == ["d@x.example"]


def test_update_list_and_discard(mail):
    d = s.draft_email(to="a@x.example", subject="s", body="v1")
    u = s.update_draft(d["draft_id"], body="v2", subject="s2", cc="c@x.example")
    assert "v2" in u["preview"] and "Subject: s2" in u["preview"] and "Cc:      c@x.example" in u["preview"]
    assert [x["draft_id"] for x in s.list_drafts()["drafts"]] == [d["draft_id"]]
    s.discard_draft(d["draft_id"])
    assert s.list_drafts()["drafts"] == []
    with pytest.raises(ValueError):
        s.discard_draft(d["draft_id"])


def test_drafts_survive_restart(mail):
    d = s.draft_email(to="a@x.example", subject="s", body="b")
    on_disk = json.loads(s.DRAFTS_FILE.read_text())
    assert on_disk[d["draft_id"]]["body"] == "b"


def test_signature_from_mail_settings(mail):
    sig_dir = s.MAIL_ROOT / "MailData" / "Signatures"
    sig_dir.mkdir(parents=True)
    import plistlib

    (sig_dir / "AccountsMap.plist").write_bytes(plistlib.dumps({"ACC1-ICLOUD": {"Signatures": ["SIG1"]}}))
    (sig_dir / "SIG1.mailsignature").write_bytes(
        b"Content-Type: text/html;\n\tcharset=us-ascii\n\n<body><br>Test User<br>Example Co<br></body>"
    )
    d = s.draft_email(to="a@x.example", subject="s", body="Body")
    assert d["preview"].endswith("Body\n\nTest User\nExample Co")
    plain = s.draft_email(to="a@x.example", subject="s", body="Body", include_signature=False)
    assert plain["preview"].endswith("\nBody")


# ---------------------------------------------------------------- replies


def test_reply_uses_reply_to_and_threads(mail):
    r = s.draft_reply(8, body="Thanks Bob")
    d = s.load_drafts()[r["draft_id"]]
    assert d["to"] == ["bob-replies@example.com"]
    assert d["cc"] == []
    # Bob wrote to the alias, so the reply comes from the alias.
    assert d["from"] == "alias@me.example"
    assert d["subject"] == "Re: Quarterly report"
    assert "wrote:" in r["preview"]


def test_reply_all_leaves_out_my_own_addresses(mail):
    rid = s.draft_reply(8, body="x", reply_all=True)["draft_id"]
    d = s.load_drafts()[rid]
    assert d["cc"] == ["Carol <carol@example.com>"]


def test_reply_does_not_double_re(mail):
    rid = s.draft_reply(1234, body="x")["draft_id"]
    d = s.load_drafts()[rid]
    assert d["subject"] == "Re: Lunch tomorrow?"
    # Replying to my own sent message goes to the original recipients.
    assert d["to"] == ["Alice <alice@example.com>"]


def test_reply_mime_has_threading_headers_and_quote(mail):
    rid = s.draft_reply(5, body="Yes!")["draft_id"]
    d = s.load_drafts()[rid]
    msg = s.build_mime(d)
    assert msg["In-Reply-To"] == "<lunch-1@example.com>"
    assert msg["References"] == "<earlier@example.com> <lunch-1@example.com>"
    text = msg.get_body(("plain",)).get_content()
    assert text.startswith("Yes!")
    assert "> Want to grab lunch at noon?" in text
    html = msg.get_body(("html",)).get_content()
    assert "<blockquote" in html and "Want to grab lunch at noon?" in html


# ---------------------------------------------------------------- MIME


def test_new_message_mime_is_plain_and_clean(mail, tmp_path):
    att = tmp_path / "notes.txt"
    att.write_text("hello")
    did = s.draft_email(
        to="Bob <bob@example.com>",
        bcc="secret@example.com",
        subject="Ünïcode & <tags>",
        body="Line 1\n> not a quote marker issue\n<b>raw</b>",
        attachments=[str(att)],
    )["draft_id"]
    d = s.load_drafts()[did]
    msg = s.build_mime(d)
    assert msg["From"] == "Test User <me@icloud.example>"
    assert msg["Bcc"] is None
    assert msg["Subject"] == "Ünïcode & <tags>"
    assert msg["Message-ID"].endswith("@icloud.example>")
    assert msg.get_body(("plain",)).get_content().startswith("Line 1\n")
    html = msg.get_body(("html",)).get_content()
    assert "&lt;b&gt;raw&lt;/b&gt;" in html
    assert 'blockquote type="cite"' not in html
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert names == ["notes.txt"]


# ---------------------------------------------------------------- sending


def test_send_requires_confirm(mail, net):
    d = s.draft_email(to="a@x.example", subject="s", body="b")
    r = s.send_draft(d["draft_id"])
    assert r["sent"] is False and "confirm=true" in r["next_step"]
    assert net["smtp"] == []


def test_send_without_password_refuses_and_explains(mail, monkeypatch):
    def no_password(login):
        raise RuntimeError(f"No app-specific password saved for {login}. ... Nothing was sent.")

    monkeypatch.setattr(s, "keychain_password", no_password)
    d = s.draft_email(to="a@x.example", subject="s", body="b")
    with pytest.raises(RuntimeError, match="Nothing was sent"):
        s.send_draft(d["draft_id"], confirm=True)
    assert not s.load_drafts()[d["draft_id"]].get("sent")


def test_send_success_smtp_and_sent_copy(mail, net):
    d = s.draft_email(to="a@x.example", cc="c@x.example", bcc="b@x.example", subject="Hello", body="Hi")
    r = s.send_draft(d["draft_id"], confirm=True)
    assert r["sent"] is True and r["server"] == "smtp.mail.me.com" and r["refused_recipients"] == {}
    smtp = net["smtp"][0]
    assert (smtp.host, smtp.port, smtp.started_tls) == ("smtp.mail.me.com", 587, True)
    assert smtp.logged_in == ("me@icloud.example", "app-pass-1234")
    msg, frm, rcpts = smtp.sent[0]
    assert frm == "me@icloud.example"
    assert rcpts == ["a@x.example", "c@x.example", "b@x.example"]
    assert r["sent_copy"] == "saved in Sent Messages"
    mailbox, flags, raw = net["imap"][0].appended[0]
    assert mailbox == '"Sent Messages"' and flags == "\\Seen"
    assert parse(raw)["Subject"] == "Hello"


def test_never_sends_twice(mail, net):
    d = s.draft_email(to="a@x.example", subject="s", body="b")
    s.send_draft(d["draft_id"], confirm=True)
    with pytest.raises(ValueError, match="already sent"):
        s.send_draft(d["draft_id"], confirm=True)
    assert len(net["smtp"]) == 1
    assert s.list_drafts()["drafts"] == []


def test_gmail_skips_sent_copy(mail, net, monkeypatch):
    accts = dict(s._accounts_cache)
    accts["ACC2-GMAIL"] = dict(accts["ACC2-GMAIL"], enabled=True)
    monkeypatch.setattr(s, "_accounts_cache", accts)
    d = s.draft_email(to="a@x.example", subject="s", body="b", from_account="Gmail")
    r = s.send_draft(d["draft_id"], confirm=True)
    assert net["smtp"][0].host == "smtp.gmail.com"
    assert net["imap"] == []
    assert "Gmail" in r["sent_copy"]


def test_port_465_uses_implicit_tls(mail, net, monkeypatch):
    accts = {k: dict(v) for k, v in s._accounts_cache.items()}
    accts["ACC1-ICLOUD"]["smtp_port"] = 465
    monkeypatch.setattr(s, "_accounts_cache", accts)
    s.send_draft(s.draft_email(to="a@x.example", subject="s", body="b")["draft_id"], confirm=True)
    smtp = net["smtp"][0]
    assert smtp.port == 465 and smtp.ssl_wrapped and not smtp.started_tls


def test_refused_recipients_are_reported(mail, net, monkeypatch):
    orig = s.smtplib.SMTP

    def refusing(*a, **k):
        inst = orig(*a, **k)
        inst.refuse = {"bad@x.example": (550, b"No such user")}
        return inst

    monkeypatch.setattr(s.smtplib, "SMTP", refusing)
    r = s.send_draft(s.draft_email(to="bad@x.example", subject="s", body="b")["draft_id"], confirm=True)
    assert r["refused_recipients"] == {"bad@x.example": "No such user"}
    assert "refused" in r["warning"]


def test_sent_copy_failure_does_not_fail_send(mail, net, monkeypatch):
    def boom(*a, **k):
        raise OSError("network down")

    monkeypatch.setattr(s, "imap_append_sent", boom)
    r = s.send_draft(s.draft_email(to="a@x.example", subject="s", body="b")["draft_id"], confirm=True)
    assert r["sent"] is True
    assert "couldn't put a copy" in r["sent_copy"]
