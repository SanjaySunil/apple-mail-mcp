"""Read-only checks against the real Apple Mail on this Mac.

Run with:  uv run pytest -m live
Nothing here writes to Mail or sends anything.
"""

import random
import time

import pytest

from apple_mail_mcp import server as s

pytestmark = pytest.mark.live


@pytest.fixture(scope="module", autouse=True)
def real_mail():
    if not s.DB_PATH.exists():
        pytest.skip("Apple Mail isn't set up on this Mac")


def test_accounts_load():
    accts = s.list_accounts()["accounts"]
    assert accts, "Mail returned no accounts"
    for a in accts:
        assert a["account"] and isinstance(a["emails"], list)


def test_recent_mail_is_fast_and_sorted():
    t = time.time()
    r = s.list_messages(limit=50)
    assert time.time() - t < 2
    dates = [m["date"] for m in r["messages"]]
    assert dates == sorted(dates, reverse=True)


def test_every_mailbox_can_be_listed():
    for b in s.list_mailboxes()["mailboxes"]:
        if b["account"] == "On My Mac":
            continue
        s.list_messages(account=b["account"], mailbox=b["mailbox"], limit=1)


def test_search_finds_newest_message_by_sender_and_subject():
    newest = s.list_messages(limit=1)["messages"][0]
    sender = newest["from"].split("<")[-1].rstrip(">")
    hits = s.search_messages(from_=sender, limit=50)
    assert newest["id"] in [m["id"] for m in hits["messages"]]
    word = max(newest["subject"].split(), key=len)
    assert newest["id"] in [m["id"] for m in s.search_messages(subject=word, limit=200)["messages"]]


def test_thread_contains_message():
    newest = s.list_messages(limit=1)["messages"][0]
    assert newest["id"] in [m["id"] for m in s.get_thread(newest["id"])["messages"]]


def test_parse_many_real_messages():
    """Read a large sample of real mail; every one must parse without an exception."""
    conn = s.db()
    all_ids = [r[0] for r in conn.execute("select ROWID from messages where deleted = 0")]
    sample = sorted(all_ids)[-300:] + random.Random(0).sample(all_ids, min(500, len(all_ids)))
    failures, empty, missing = [], 0, 0
    t = time.time()
    for mid in sample:
        try:
            m = s.read_message(mid, max_chars=500)
        except Exception as e:  # noqa: BLE001
            failures.append((mid, repr(e)))
            continue
        if "hasn't downloaded" in m.get("note", ""):
            missing += 1
        elif not m["body"].strip():
            empty += 1
    elapsed = time.time() - t
    print(f"\nread {len(sample)} messages in {elapsed:.1f}s; not downloaded={missing}; empty body={empty}")
    assert not failures, failures[:10]
    assert elapsed / len(sample) < 0.25
