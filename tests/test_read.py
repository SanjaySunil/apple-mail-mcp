import time

import pytest

from apple_mail_mcp import server as s


def ids(result):
    return [m["id"] for m in result["messages"]]


# ---------------------------------------------------------------- helpers


@pytest.mark.parametrize(
    "msg_id,expected",
    [(5, "Data/Messages"), (1234, "Data/1/Messages"), (27120, "Data/7/2/Messages"), (100000, "Data/0/0/1/Messages")],
)
def test_emlx_shard_paths(tmp_path, msg_id, expected):
    shard = "/".join(reversed(str(msg_id // 1000))) if msg_id >= 1000 else ""
    assert ("Data/" + shard + "/Messages" if shard else "Data/Messages") == expected


def test_parse_since_relative_and_absolute():
    now = time.time()
    assert abs(s.parse_since("24h") - (now - 86400)) < 5
    assert abs(s.parse_since("7d") - (now - 7 * 86400)) < 5
    assert abs(s.parse_since("2w") - (now - 14 * 86400)) < 5
    assert s.parse_since("2026-01-01") > 0
    assert s.parse_since(None) is None
    with pytest.raises(ValueError, match="Bad date"):
        s.parse_since("last tuesday")


def test_parse_mailbox_url_decodes_nested_paths():
    assert s.parse_mailbox_url("imap://ABC/%5BGmail%5D/All%20Mail") == ("ABC", "[Gmail]/All Mail")
    assert s.parse_mailbox_url("local://XYZ/Archive") == ("XYZ", "Archive")


def test_html_to_text_strips_styles_and_keeps_links():
    out = s.html_to_text("<style>p{}</style><p>Hi&nbsp;there</p><a href='https://x.example/a'>Click</a><br>bye")
    assert "p{}" not in out
    assert "Hi there" in out
    assert "Click (https://x.example/a)" in out
    assert out.endswith("bye")


def test_find_mail_root_prefers_highest_version(tmp_path, monkeypatch):
    for v in ("V8", "V10", "V9"):
        (tmp_path / "Library" / "Mail" / v / "MailData").mkdir(parents=True)
    monkeypatch.setattr(s.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("APPLE_MAIL_DIR", raising=False)
    assert s._find_mail_root().name == "V10"
    monkeypatch.setenv("APPLE_MAIL_DIR", str(tmp_path / "custom"))
    assert s._find_mail_root() == tmp_path / "custom"


def test_missing_database_gives_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "DB_PATH", tmp_path / "nope" / "Envelope Index")
    with pytest.raises(RuntimeError, match="not found"):
        s.db()


# ---------------------------------------------------------------- accounts / mailboxes


def test_list_accounts_warns_about_disabled_account(mail):
    accts = {a["account"]: a for a in s.list_accounts()["accounts"]}
    assert accts["iCloud"]["enabled"] is True
    assert "warning" not in accts["iCloud"]
    assert "turned off in Mail" in accts["Gmail"]["warning"]


def test_list_accounts_reports_automation_permission_problem(mail, monkeypatch):
    monkeypatch.setattr(s, "_accounts_cache", {})
    monkeypatch.setattr(s, "_accounts_error", "Allow ... Automation")
    with pytest.raises(RuntimeError, match="Automation"):
        s.list_accounts()


def test_list_mailboxes_filters_by_account_and_names_local(mail):
    all_boxes = s.list_mailboxes()["mailboxes"]
    assert {"account": "On My Mac", "mailbox": "Archive", "total": 0, "unread": 0} in all_boxes
    icloud = s.list_mailboxes("iCloud")["mailboxes"]
    assert {b["mailbox"] for b in icloud} == {"INBOX", "Sent Messages", "Junk", "Notifications/Business"}
    assert s.list_mailboxes("me@gmail.example")["mailboxes"][0]["account"] == "Gmail"


def test_unknown_account_lists_real_ones(mail):
    with pytest.raises(ValueError, match="iCloud"):
        s.list_messages(account="hotmail")


# ---------------------------------------------------------------- list_messages


def test_recent_mail_is_newest_first_and_skips_noise(mail):
    r = s.list_messages()
    # Junk (7), Sent (1234) and deleted (12) are left out by default.
    assert ids(r) == [5, 8, 9, 13, 10, 11, 14]
    assert r["total_matching"] == 7
    first = r["messages"][0]
    assert first["from"] == "Alice <alice@example.com>"
    assert first["account"] == "iCloud" and first["mailbox"] == "INBOX" and first["unread"] is True
    assert first["snippet"] == "Want to grab lunch at noon?"


def test_include_sent_trash_junk(mail):
    assert {7, 1234} <= set(ids(s.list_messages(include_sent_trash_junk=True)))


def test_unread_only_and_since(mail):
    assert ids(s.list_messages(unread_only=True)) == [5, 9]
    assert ids(s.list_messages(since="1d")) == [5]
    assert ids(s.list_messages(since="7d", until="2d")) == [8, 9, 13, 10, 11]


def test_filter_by_account_and_mailbox_and_gmail_label(mail):
    assert ids(s.list_messages(account="Gmail")) == [9]
    assert ids(s.list_messages(mailbox="INBOX", account="iCloud")) == [5, 8, 10, 11]
    assert ids(s.list_messages(mailbox="Notifications/Business")) == [13]
    assert ids(s.list_messages(mailbox="Business")) == [13]
    work = s.list_messages(mailbox="Work")
    assert ids(work) == [9]
    assert work["messages"][0]["labels"] == ["Work"]
    assert ids(s.list_messages(mailbox="Sent")) == [1234]


def test_unknown_mailbox(mail):
    with pytest.raises(ValueError, match="list_mailboxes"):
        s.list_messages(mailbox="Nope")


def test_pagination(mail):
    p1 = s.list_messages(limit=3)
    p2 = s.list_messages(limit=3, offset=3)
    assert p1["has_more"] is True
    assert ids(p1) + ids(p2) == [5, 8, 9, 13, 10, 11]


def test_attachment_and_flags_in_brief(mail):
    bob = next(m for m in s.list_messages()["messages"] if m["id"] == 8)
    assert bob["attachments"] == 1
    assert bob["unread"] is False


# ---------------------------------------------------------------- search


def test_search_by_sender_recipient_subject(mail):
    assert ids(s.search_messages(from_="alice")) == [5]
    assert ids(s.search_messages(from_="Bob")) == [8]
    assert ids(s.search_messages(to="carol")) == [8]
    assert ids(s.search_messages(subject="invoice")) == [9]
    # Sent mail is searched by default.
    assert ids(s.search_messages(to="alice@example.com")) == [1234]


def test_search_words_all_must_match(mail):
    assert ids(s.search_messages(query="lunch noon")) == [5]
    assert ids(s.search_messages(query="lunch pizza")) == []


def test_search_hints_body_search_when_empty(mail):
    r = s.search_messages(query="ZX123")
    assert r["messages"] == [] and "search_body" in r["hint"]
    assert ids(s.search_messages(query="ZX123", search_body=True)) == [13]


def test_search_body_finds_html_text(mail):
    assert ids(s.search_messages(query="attached reply", search_body=True)) == [8]


def test_search_attachments_and_excluding_junk(mail):
    assert ids(s.search_messages(has_attachments=True)) == [8]
    assert 7 in ids(s.search_messages(query="prize"))
    assert ids(s.search_messages(query="prize", include_sent_trash_junk=False)) == []


# ---------------------------------------------------------------- read / thread


def test_read_plain_message(mail):
    m = s.read_message(5)
    assert m["subject"] == "Lunch tomorrow?"
    assert m["to"] == ["me@icloud.example"]
    assert m["body"] == "Want to grab lunch at noon?\n\nAlice"
    assert m["message_id_header"] == "<lunch-1@example.com>"


def test_read_html_message_with_attachment_cc_and_reply_to(mail):
    m = s.read_message(8, include_headers=True)
    assert "Hi team," in m["body"] and "See attached & reply." in m["body"]
    assert "color:red" not in m["body"]
    assert "link (https://example.com/q3)" in m["body"]
    assert m["cc"] == ["Carol <carol@example.com>", "me@icloud.example"]
    assert m["reply_to"] == "bob-replies@example.com"
    assert m["attachments"][0]["name"] == "report.pdf"
    assert m["headers"]["Subject"] == "Quarterly report"


def test_read_message_in_sharded_folder(mail):
    assert s.read_message(1234)["body"] == "Sure, noon works."


def test_read_partial_and_not_downloaded(mail):
    partial = s.read_message(11)
    assert partial["body"] == "See the big attachment."
    assert "Attachments weren't downloaded" in partial["note"]
    missing = s.read_message(10)
    assert missing["body"] == "Preview only text"
    assert "hasn't downloaded" in missing["note"]


def test_read_truncates(mail):
    m = s.read_message(5, max_chars=10)
    assert m["body"].startswith("Want to gr")
    assert "cut at 10" in m["body"]


def test_read_unknown_id(mail):
    with pytest.raises(ValueError, match="No message"):
        s.read_message(999999)


def test_thread_is_oldest_first_and_includes_my_reply(mail):
    t = s.get_thread(5)
    assert t["count"] == 2
    assert [m["id"] for m in t["messages"]] == [5, 1234]
    assert t["messages"][1]["subject"] == "Re: Lunch tomorrow?"


def test_thread_for_single_message(mail):
    assert [m["id"] for m in s.get_thread(9)["messages"]] == [9]


def test_copies_of_one_email_show_once(mail):
    """Mailing yourself puts the same email in Inbox and Sent; it should appear once."""
    me = ("Test User", "me@icloud.example")
    raw = b"From: me@icloud.example\nTo: me@icloud.example\nSubject: Note to self\nMessage-ID: <self@x>\n\nhi\n"
    mail.add(20, 1, me, "Note to self", age=50, conv=300, msg_hash=777, raw=raw)
    mail.add(21, 2, me, "Note to self", age=55, conv=300, msg_hash=777, raw=raw)
    assert [m["id"] for m in s.get_thread(20)["messages"]] == [21]
    hits = s.search_messages(subject="Note to self")["messages"]
    assert len(hits) == 1 and hits[0]["also_in"] == ["iCloud/Sent Messages"]
    assert "_dup" not in s.read_message(20)
