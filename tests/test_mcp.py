"""The tools as an MCP client sees them."""

import json

import anyio

from apple_mail_mcp import server as s

EXPECTED = {
    "list_accounts",
    "list_mailboxes",
    "list_messages",
    "search_messages",
    "read_message",
    "get_thread",
    "draft_email",
    "draft_reply",
    "update_draft",
    "list_drafts",
    "discard_draft",
    "send_draft",
    "open_draft_in_mail",
}


def test_tools_are_registered_with_descriptions():
    tools = anyio.run(s.mcp.list_tools)
    assert {t.name for t in tools} == EXPECTED
    for t in tools:
        assert t.description and len(t.description) > 20, t.name


def test_send_tool_tells_model_to_ask_first():
    tools = {t.name: t for t in anyio.run(s.mcp.list_tools)}
    assert "said yes" in tools["send_draft"].description
    assert "show the user the exact preview" in s.mcp.instructions


def test_call_through_mcp_returns_json(mail):
    async def call():
        return await s.mcp.call_tool("list_messages", {"unread_only": True, "limit": 5})

    result = anyio.run(call)
    content = result[0] if isinstance(result, tuple) else result
    data = json.loads(content[0].text)
    assert [m["id"] for m in data["messages"]] == [5, 9]
