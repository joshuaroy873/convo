"""opencode keeps everything in one database: reading it, renaming, and a trash made only of rows."""

import sqlite3
import time

import pytest

from conftest import OPENCODE_CHILD, OPENCODE_ID, OPENCODE_OTHER, fingerprint, get, make_opencode
from convo import cli, store, trash
from convo.query import parse
from convo.sources import opencode
from test_app import drive


def rows(root, table, col="session_id"):
    con = sqlite3.connect(root / "opencode.db")
    try:
        return sorted(r[0] for r in con.execute(f"select {col} from {table}"))
    finally:
        con.close()


def test_sessions_are_listed_without_subagents(opencode_store):
    convs = {c.id: c for c in store.load_all()[0] if c.tool == "opencode"}
    assert set(convs) == {OPENCODE_ID, OPENCODE_OTHER} and opencode.hidden == 1
    c = convs[OPENCODE_ID]
    assert (c.title, c.cwd, c.origin, c.nmsg) == ("Map the binary", str(opencode_store["cwd"]), "cli", 3)
    assert c.first == "Find out what this binary does" and c.size > 0 and not c.live
    assert c.updated - c.created == pytest.approx(9, abs=0.01)
    assert convs[OPENCODE_OTHER].title == "An untitled question about fonts"  # no title yet: the first prompt stands in


def test_no_database_means_no_conversations(stores):
    assert [c for c in store.load_all()[0] if c.tool == "opencode"] == []
    assert store.load_all()[1] == []


def test_messages_in_order_with_tool_calls(opencode_store):
    got = [(m.role, m.kind, m.name, m.text) for m in store.messages(get("opencode", OPENCODE_ID))]
    assert got == [
        ("user", "text", "", "Find out what this binary does"),
        ("assistant", "thinking", "", "Start with the file type."),
        ("assistant", "text", "", "Let me look at the header."),
        ("assistant", "call", "shell", "file target.bin"),
        ("tool", "result", "", "ELF 64-bit executable"),
        ("assistant", "call", "read", '{"path": "/nope", "limit": 5}'),
        ("tool", "result", "", "error: File not found"),
        ("system", "note", "", "Instructions updated"),
        ("assistant", "text", "", "It is a kumquat firmware loader."),
    ]


def test_search_and_commands_know_the_tool(opencode_store, capsys):
    convs = store.load_all()[0]
    assert {c.tool for c in convs if parse("tool:opencode").match(c)} == {"opencode"}
    assert {c.tool for c in convs if parse("tool:o").match(c)} == {"opencode"}  # the only tool starting with o
    assert [c.id for c in store.search(convs, "kumquat")] == [OPENCODE_ID]  # said inside, not in the title
    assert cli.command_line(get("opencode", OPENCODE_ID)).endswith(f"opencode --session {OPENCODE_ID}")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "opencode" in out and "1 subagent session(s)" in out


def test_rename_changes_only_the_title(opencode_store):
    c = get("opencode", OPENCODE_ID)
    store.rename(c, "Loader notes")
    again = get("opencode", OPENCODE_ID)
    assert again.title == "Loader notes" and again.updated == c.updated
    assert get("opencode", OPENCODE_OTHER).title == "An untitled question about fonts"


def test_trash_takes_the_session_and_its_subagents_and_restores_exactly(opencode_store):
    root = opencode_store["opencode"]
    before = fingerprint(root)
    trash.put(get("opencode", OPENCODE_ID))
    assert rows(root, "session_v2", "id") == [OPENCODE_OTHER]
    assert rows(root, "session_message") == [OPENCODE_OTHER] and rows(root, "session_part") == []
    assert rows(root, "event_sequence", "aggregate_id") == [OPENCODE_OTHER] and rows(root, "instruction_state") == []
    assert rows(root, "automation") == [OPENCODE_ID]  # a schedule is not part of the conversation
    assert rows(root, "kv", "key") == ["catalog"]
    assert [c.id for c in store.load_all()[0] if c.tool == "opencode"] == [OPENCODE_OTHER]
    entry, manifest = trash.entries()[0]
    assert manifest["files"] == [] and {OPENCODE_ID, OPENCODE_CHILD} <= {r[0] for s in manifest["rows"] for r in s["rows"]}
    trash.restore(entry)
    assert fingerprint(root) == before


def test_a_session_just_written_cannot_be_trashed(stores):
    make_opencode(stores["opencode"], stores["cwd"], age=5)
    c = get("opencode", OPENCODE_ID)
    assert c.live
    with pytest.raises(RuntimeError, match="last 90 seconds"):
        trash.put(c)
    assert trash.entries() == []


def test_unfamiliar_database_is_read_only(opencode_store):
    con = sqlite3.connect(opencode_store["opencode"] / "opencode.db")
    con.execute("alter table session_v2 rename column parent_id to parent")
    con.commit()
    con.close()
    c = get("opencode", OPENCODE_ID)  # still listed
    with pytest.raises(RuntimeError, match="unfamiliar layout"):
        store.rename(c, "x")
    with pytest.raises(RuntimeError, match="unfamiliar layout"):
        trash.put(c)


def test_list_sizes_title_and_folder_columns_to_what_is_listed(opencode_store):
    deep = "/srv/" + "/".join(f"level{n}-folder" for n in range(8))  # longer than the screen can show beside the titles
    con = sqlite3.connect(opencode_store["opencode"] / "opencode.db")
    con.execute("update session_v2 set directory = ?, time_updated = ? where id = ?", (deep, int(time.time() - 600) * 1000, OPENCODE_ID))
    con.execute("update session_v2 set directory = '/srv/app-with-a-long-name/backend' where id = ?", (OPENCODE_OTHER,))
    con.commit()
    con.close()

    async def script(app, pilot):
        table = app.query_one("#table")

        def widths():
            return {str(col.label): col.width for col in table.columns.values()}

        flex = app.size.width - 56
        assert widths()["Tool"] == 8 and widths()["Title"] + widths()["Project"] == flex
        assert widths()["Project"] > 30  # the old fixed width
        cell = next(str(table.get_row_at(i)[3]) for i in range(table.row_count) if "level7" in str(table.get_row_at(i)[3]))
        assert cell.startswith("…") and cell.endswith("level7-folder") and len(cell) == widths()["Project"]  # a cut path keeps its end
        await pilot.press("slash", *"fonts", "enter")  # one row, whose folder and title both fit
        await pilot.pause()
        assert [c.id for c in app.shown] == [OPENCODE_OTHER]
        # both fit, so each column is exactly as wide as its text and the spare width is left empty
        assert widths()["Title"] == len(app.shown[0].title) and widths()["Project"] == len("/srv/app-with-a-long-name/backend")
        assert widths()["Title"] + widths()["Project"] < flex
        assert str(table.get_row_at(0)[3]) == "/srv/app-with-a-long-name/backend"
    drive(script)
