"""opencode sessions: one SQLite database, ~/.local/share/opencode/opencode.db.

A session is a row in `session_v2`. Its messages are rows in `session_message`,
and the pieces of each assistant turn (text, reasoning, tool calls) are rows in
`session_part`. Sessions started by another session (subagents) are hidden.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time

from ..common import Conv, Msg, env_path, one_line

ROOT = env_path("CONVO_OPENCODE_HOME", (os.environ.get("XDG_DATA_HOME") or "~/.local/share") + "/opencode")


def _db():
    return ROOT / "opencode.db"

hidden = 0  # subagent sessions left out of the last listing, for `convo doctor`


def _ro() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{_db()}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    return con


def _secs(ms) -> float | None:
    return ms / 1000 if isinstance(ms, (int, float)) and ms else None


def _json(text) -> dict:
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def list_convs() -> list[Conv]:
    global hidden
    hidden = 0
    if not _db().exists():
        return []
    con = _ro()
    try:
        sessions = [dict(r) for r in con.execute("select * from session_v2")]
        users = dict(con.execute("select session_id, count(*) from session_message where type = 'user' group by 1").fetchall())
        # an assistant turn counts when it said something, not when it only ran tools
        replies = dict(con.execute(
            "select session_id, count(distinct message_id) from session_part where type = 'text' group by 1").fetchall())
        size: dict[str, int] = {}
        for table in ("session_message", "session_part"):
            for sid, n in con.execute(f"select session_id, sum(length(data)) from {table} group by 1"):
                size[sid] = size.get(sid, 0) + (n or 0)
        # SQLite returns the row holding the minimum when a bare column sits beside min()
        first = {sid: _json(data).get("text") or ""
                 for sid, data, _ in con.execute("select session_id, data, min(seq) from session_message where type = 'user' group by 1")}
    finally:
        con.close()
    now, out = time.time(), []
    for s in sessions:
        if s.get("parent_id"):
            hidden += 1
            continue
        sid = s["id"]
        prompt = one_line(first.get(sid, ""), 300)
        created = _secs(s.get("time_created")) or _db().stat().st_mtime
        updated = _secs(s.get("time_updated")) or created
        out.append(Conv(
            tool="opencode", id=sid, title=one_line(s.get("title") or prompt or "(no prompt)", 120), cwd=s.get("directory") or "",
            origin="cli", created=created, updated=updated, size=size.get(sid, 0),
            nmsg=users.get(sid, 0) + replies.get(sid, 0), paths=[str(_db())], first=prompt,
            archived=bool(s.get("time_archived")), live=now - updated < 90,
            extra={"model": _json(s.get("model")).get("id") or ""},
        ))
    return out


def _call(given) -> str:
    """A tool call's input as one readable string: the command or code when that is all there is."""
    if isinstance(given, dict):
        for key in ("command", "code"):
            if isinstance(given.get(key), str) and len(given) == 1:
                return given[key]
        return json.dumps(given, ensure_ascii=False)
    return str(given or "")


def _part_msgs(p: dict, ts) -> list[Msg]:
    kind = p.get("type")
    if kind == "text":
        return [Msg("assistant", p.get("text") or "", ts)]
    if kind == "reasoning":
        return [Msg("assistant", p["text"], ts, "thinking")] if (p.get("text") or "").strip() else []
    if kind == "tool":
        state = p.get("state") if isinstance(p.get("state"), dict) else {}
        out = [Msg("assistant", _call(state.get("input")), ts, "call", p.get("name") or "tool")]
        result = "".join(c.get("text") or "" for c in state.get("content") or [] if isinstance(c, dict))
        if isinstance(state.get("error"), dict):
            result = f"error: {state['error'].get('message') or state['error'].get('type') or ''}"
        if result:
            out.append(Msg("tool", result, ts, "result"))
        return out
    return []


def messages(conv: Conv) -> list[Msg]:
    con = _ro()
    try:
        rows = con.execute(
            "select id, type, data, time_created from session_message where session_id = ? order by seq", (conv.id,)).fetchall()
        parts: dict[str, list[dict]] = {}
        for mid, data in con.execute(
                "select message_id, data from session_part where session_id = ? order by message_id, ordinal", (conv.id,)):
            parts.setdefault(mid, []).append(_json(data))
    finally:
        con.close()
    out: list[Msg] = []
    for mid, kind, data, created in rows:
        d = _json(data)
        ts = _secs((d.get("time") or {}).get("created") if isinstance(d.get("time"), dict) else None) or _secs(created)
        if kind == "user":
            out.append(Msg("user", d.get("text") or "", ts))
        elif kind == "assistant":
            for p in parts.get(mid, []):
                out += _part_msgs(p, ts)
        elif kind == "system":
            out.append(Msg("system", d.get("description") or one_line(d.get("text") or "", 200), ts, "note"))
    return out


def _columns(con: sqlite3.Connection) -> dict[str, set[str]]:
    names = [n for (n,) in con.execute("select name from sqlite_master where type = 'table'")]
    return {n: {r[1] for r in con.execute(f'pragma table_info("{n}")')} for n in names}


def _check_layout() -> None:
    """Refuse to change opencode's data when its database does not look the way this module expects."""
    if not _db().exists():
        raise RuntimeError("opencode's database was not found")
    con = _ro()
    try:
        cols = _columns(con)
    finally:
        con.close()
    if not {"id", "title", "parent_id"} <= cols.get("session_v2", set()) \
            or "session_id" not in cols.get("session_message", set()) or "session_id" not in cols.get("session_part", set()):
        raise RuntimeError("opencode's database has an unfamiliar layout; this opencode version is not supported for changes")


def is_live(conv: Conv) -> bool:
    """Whether the session, or anything in it, was written in the last 90 seconds."""
    con = _ro()
    try:
        last = [con.execute("select max(time_updated) from session_v2 where id = ?", (conv.id,)).fetchone()[0]]
        last += [con.execute(f"select max(time_updated) from {t} where session_id = ?", (conv.id,)).fetchone()[0]
                 for t in ("session_message", "session_part")]
    except sqlite3.Error:
        return True  # cannot tell, so leave it alone
    finally:
        con.close()
    return time.time() - max(_secs(v) or 0 for v in last) < 90


def rename(conv: Conv, title: str) -> None:
    _check_layout()
    con = sqlite3.connect(_db(), timeout=5)
    try:
        con.execute("update session_v2 set title = ? where id = ?", (title, conv.id))
        con.commit()
    finally:
        con.close()


def trash_plan(conv: Conv) -> dict:
    """What `opencode session delete` removes: the session, the sessions it started, and every record that names them.
    Nothing is a file of its own, so the plan is all database rows."""
    _check_layout()
    con = _ro()
    try:
        cols = _columns(con)
        ids, todo = [conv.id], [conv.id]
        while todo:  # subagent sessions, and theirs
            kids = [r[0] for r in con.execute("select id from session_v2 where parent_id = ?", (todo.pop(),))]
            kids = [k for k in kids if k not in ids]
            ids += kids
            todo += kids
    finally:
        con.close()
    db = str(_db())
    rows = [{"db": db, "table": "session_v2", "col": "id", "values": ids}]
    # a scheduled automation outlives the session it last ran in
    rows += [{"db": db, "table": t, "col": "session_id", "values": ids}
             for t, c in sorted(cols.items()) if "session_id" in c and t != "automation"]
    rows += [{"db": db, "table": t, "col": "aggregate_id", "values": ids} for t, c in sorted(cols.items()) if "aggregate_id" in c]
    return {"files": [], "rows": rows}


def resume_cmd(conv: Conv) -> list[str]:
    return ["opencode", "--session", conv.id]
