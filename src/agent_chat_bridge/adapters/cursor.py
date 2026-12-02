"""Cursor (IDE Agent Transcripts, globalStorage state.vscdb bubbles, and CLI chats) adapter."""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from ..models import ConversationRecord, ConversationSummary, MessageItem, ts_to_iso

USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
TIMESTAMP_RE = re.compile(r"<timestamp>\s*(.*?)\s*</timestamp>", re.DOTALL)
STRIP_CURSOR_BOILERPLATE_RE = re.compile(
    r"<(?:user_info|system_reminder|git_status|open_and_recently_viewed_files)>.*?"
    r"</(?:user_info|system_reminder|git_status|open_and_recently_viewed_files)>",
    re.DOTALL,
)


def cursor_home() -> str:
    return os.environ.get("CURSOR_HOME") or os.path.join(os.path.expanduser("~"), ".cursor")


def cursor_vscdb_path() -> str:
    env_p = os.environ.get("CURSOR_VSCDB_PATH")
    if env_p:
        return env_p
    home = os.path.expanduser("~")
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(appdata, "Cursor", "User", "globalStorage", "state.vscdb")
    mac_path = os.path.join(home, "Library", "Application Support", "Cursor", "User", "globalStorage", "state.vscdb")
    if os.path.exists(mac_path) or sys_is_darwin():
        return mac_path
    return os.path.join(home, ".config", "Cursor", "User", "globalStorage", "state.vscdb")


def sys_is_darwin() -> bool:
    return os.uname().sysname == "Darwin" if hasattr(os, "uname") else False


def _clean_cursor_user_text(raw: str) -> Tuple[str, Optional[str]]:
    ts = None
    m_ts = TIMESTAMP_RE.search(raw or "")
    if m_ts:
        ts = m_ts.group(1).strip()
    m_uq = USER_QUERY_RE.search(raw or "")
    if m_uq:
        return m_uq.group(1).strip(), ts
    cleaned = TIMESTAMP_RE.sub("", raw or "")
    cleaned = STRIP_CURSOR_BOILERPLATE_RE.sub("", cleaned)
    return cleaned.strip(), ts


def _slug_to_workspace_hint(project_slug: str) -> str:
    if not (project_slug.startswith("Users-") or project_slug.startswith("home-")):
        return project_slug
    tokens = project_slug.split("-")
    cur = "/"
    idx = 0
    while idx < len(tokens):
        matched_next = None
        matched_end = idx
        # Greedily match longest existing path segment containing hyphens
        for end in range(len(tokens), idx, -1):
            candidate_seg = "-".join(tokens[idx:end])
            candidate_path = os.path.join(cur, candidate_seg)
            if os.path.exists(candidate_path):
                matched_next = candidate_path
                matched_end = end
                break
        if matched_next is not None:
            cur = matched_next
            idx = matched_end
        else:
            cur = os.path.join(cur, "-".join(tokens[idx:]))
            break
    return cur


def _query_vscdb_meta(cid_or_prefix: str, conn: Optional[sqlite3.Connection] = None) -> Optional[Dict[str, Any]]:
    close_after = False
    if conn is None:
        vscdb = cursor_vscdb_path()
        if not os.path.isfile(vscdb):
            return None
        try:
            conn = sqlite3.connect(f"file:{vscdb}?mode=ro", uri=True)
            close_after = True
        except sqlite3.Error:
            return None

    needle = cid_or_prefix.lower()
    try:
        if len(needle) == 36:
            # Exact PRIMARY KEY index lookup (<0.1ms)
            row = conn.execute(
                "SELECT key, value FROM cursorDiskKV WHERE key = ?",
                (f"composerData:{needle}",),
            ).fetchone()
        else:
            # Case-sensitive GLOB uses B-tree range index, unlike LIKE!
            row = conn.execute(
                "SELECT key, value FROM cursorDiskKV WHERE key GLOB ? LIMIT 1",
                (f"composerData:{needle}*",),
            ).fetchone()
        if row and row[1]:
            data = json.loads(row[1])
            data["_matched_id"] = row[0].split(":", 1)[1]
            return data
    except (sqlite3.Error, json.JSONDecodeError):
        return None
    finally:
        if close_after and conn is not None:
            conn.close()
    return None


def _format_cursor_tool_use(tname: str, inp: Any) -> str:
    if not isinstance(inp, dict):
        return f"`{tname}`: {str(inp)[:500]}"
    if tname in ("Shell", "RunTerminalCommand", "Bash"):
        cmd = inp.get("command") or ""
        cwd = inp.get("working_directory") or inp.get("cwd") or ""
        cwd_tag = f" (cwd=`{cwd}`)" if cwd else ""
        return f"`{tname}`{cwd_tag}\n```sh\n{cmd}\n```"
    if tname == "Read":
        path = inp.get("path") or inp.get("target_file") or ""
        offset, limit = inp.get("offset"), inp.get("limit")
        span = f" (offset={offset}, limit={limit})" if (offset or limit) else ""
        return f"`Read` `{path}`{span}"
    if tname == "Write":
        path = inp.get("path") or inp.get("file_path") or ""
        contents = str(inp.get("contents") or inp.get("content") or "")
        return f"`Write` `{path}` ({len(contents)} chars)"
    if tname in ("StrReplace", "Edit", "MultiEdit"):
        path = inp.get("path") or inp.get("file_path") or ""
        old_s = str(inp.get("old_string") or "")[:220].replace("\n", "\\n")
        new_s = str(inp.get("new_string") or "")[:220].replace("\n", "\\n")
        return f"`{tname}` `{path}`\n  - old: `{old_s}`\n  - new: `{new_s}`"
    compact = json.dumps(inp, ensure_ascii=False)
    if len(compact) > 550:
        compact = compact[:550] + "…"
    return f"`{tname}`: {compact}"


def _parse_agent_jsonl(jsonl_path: str) -> List[MessageItem]:
    """Parse Cursor ~/.cursor/projects/*/agent-transcripts/<id>/<id>.jsonl."""
    raw_entries: List[Dict[str, Any]] = []
    with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                raw_entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    # Group by turns so we can distinguish intermediate tool-calling assistant steps from final replies
    messages: List[MessageItem] = []
    pending_assistant_group: List[Tuple[str, List[Tuple[str, str]]]] = []

    def flush_assistant_group() -> None:
        nonlocal pending_assistant_group
        if not pending_assistant_group:
            return
        # Any step with no tool_use is a substantive assistant reply; if all had tool_use, promote the last non-empty text
        has_pure_text = any(not tools and txt for txt, tools in pending_assistant_group)
        last_non_empty_idx = -1
        for idx, (txt, _) in enumerate(pending_assistant_group):
            if txt:
                last_non_empty_idx = idx

        for idx, (txt, tools) in enumerate(pending_assistant_group):
            if txt:
                is_final = (not tools) or (not has_pure_text and idx == last_non_empty_idx)
                messages.append(
                    MessageItem(
                        index=len(messages) + 1,
                        role="assistant" if is_final else "commentary",
                        content=txt,
                    )
                )
            for tname, tfmt in tools:
                messages.append(
                    MessageItem(
                        index=len(messages) + 1,
                        role="tool_call",
                        content=tfmt,
                        tool_name=tname,
                    )
                )
        pending_assistant_group = []

    for entry in raw_entries:
        role = entry.get("role")
        msg = entry.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else entry.get("content")

        if role == "user":
            flush_assistant_group()
            texts: List[str] = []
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        texts.append(str(block.get("text") or ""))
            elif isinstance(content, str):
                texts.append(content)
            user_text, ts = _clean_cursor_user_text("\n".join(texts))
            if user_text:
                messages.append(
                    MessageItem(
                        index=len(messages) + 1,
                        role="user",
                        content=user_text,
                        timestamp=ts,
                    )
                )
        elif role == "assistant":
            texts = []
            tools: List[Tuple[str, str]] = []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        t = str(block.get("text") or "").strip()
                        if t:
                            texts.append(t)
                    elif btype == "tool_use":
                        tname = str(block.get("name") or "tool")
                        tools.append((tname, _format_cursor_tool_use(tname, block.get("input"))))
            elif isinstance(content, str) and content.strip():
                texts.append(content.strip())
            pending_assistant_group.append(("\n\n".join(texts), tools))

    flush_assistant_group()
    return messages


def _parse_vscdb_bubbles(cid: str, composer_meta: Optional[Dict[str, Any]]) -> List[MessageItem]:
    vscdb = cursor_vscdb_path()
    if not os.path.isfile(vscdb):
        return []
    messages: List[MessageItem] = []
    try:
        conn = sqlite3.connect(f"file:{vscdb}?mode=ro", uri=True)
        headers = (composer_meta or {}).get("fullConversationHeadersOnly") or []
        bubbles: List[Dict[str, Any]] = []
        if headers:
            for h in headers:
                bid = h.get("bubbleId")
                if not bid:
                    continue
                row = conn.execute(
                    "SELECT value FROM cursorDiskKV WHERE key = ?",
                    (f"bubbleId:{cid}:{bid}",),
                ).fetchone()
                if row and row[0]:
                    bubbles.append(json.loads(row[0]))
        if not bubbles:
            rows = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key GLOB ? ORDER BY rowid ASC",
                (f"bubbleId:{cid}:*",),
            ).fetchall()
            for (val,) in rows:
                if val:
                    bubbles.append(json.loads(val))
        conn.close()
    except (sqlite3.Error, json.JSONDecodeError):
        return []

    for bo in bubbles:
        btype = bo.get("type")
        txt = str(bo.get("text") or "").strip()
        ts = bo.get("createdAt")
        if btype == 1 and txt:
            cleaned, extracted_ts = _clean_cursor_user_text(txt)
            if cleaned:
                messages.append(
                    MessageItem(index=len(messages) + 1, role="user", content=cleaned, timestamp=extracted_ts or ts)
                )
        elif btype == 2 and txt:
            messages.append(MessageItem(index=len(messages) + 1, role="assistant", content=txt, timestamp=ts))
    return messages


def _parse_cli_store(store_db_path: str) -> List[MessageItem]:
    if not os.path.isfile(store_db_path):
        return []
    messages: List[MessageItem] = []
    try:
        conn = sqlite3.connect(f"file:{store_db_path}?mode=ro", uri=True)
        rows = conn.execute("SELECT data FROM blobs ORDER BY rowid ASC").fetchall()
        conn.close()
    except sqlite3.Error:
        return []

    for (blob,) in rows:
        if not blob:
            continue
        raw_str = blob.decode("utf-8", errors="ignore") if isinstance(blob, (bytes, bytearray)) else str(blob)
        if not raw_str.lstrip().startswith("{"):
            continue
        try:
            obj = json.loads(raw_str)
        except json.JSONDecodeError:
            continue
        role = obj.get("role")
        if role not in ("user", "assistant"):
            continue
        content = obj.get("content")
        if isinstance(content, list):
            txt = "\n\n".join(
                str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
            )
        elif isinstance(content, str):
            txt = content
        else:
            txt = ""
        cleaned, ts = _clean_cursor_user_text(txt)
        if cleaned:
            messages.append(MessageItem(index=len(messages) + 1, role=role, content=cleaned, timestamp=ts))
    return messages


def load_conversation(id_or_prefix: str) -> Optional[ConversationRecord]:
    if id_or_prefix in ("latest", "last"):
        recents = list_recent(limit=1)
        if not recents:
            return None
        id_or_prefix = recents[0].conversation_id

    chome = cursor_home()
    needle = id_or_prefix.lower()

    # 1. Check agent-transcripts jsonl files
    jsonl_candidates = glob.glob(
        os.path.join(chome, "projects", "*", "agent-transcripts", f"{needle}*", "*.jsonl")
    )
    # Exclude subagent jsonl if top-level conversation jsonl exists
    jsonl_candidates.sort(key=lambda p: (os.path.getsize(p), os.path.getmtime(p)), reverse=True)

    # 2. Check globalStorage/state.vscdb composerData
    composer_meta = _query_vscdb_meta(needle)

    # 3. Check Cursor CLI ~/.cursor/chats/*/<id>/store.db
    cli_candidates = glob.glob(os.path.join(chome, "chats", "*", f"{needle}*", "store.db"))

    cid: Optional[str] = None
    if jsonl_candidates:
        cid = os.path.splitext(os.path.basename(jsonl_candidates[0]))[0].lower()
    elif composer_meta and composer_meta.get("_matched_id"):
        cid = str(composer_meta["_matched_id"]).lower()
    elif cli_candidates:
        cid = os.path.basename(os.path.dirname(cli_candidates[0])).lower()

    if not cid:
        return None

    if not composer_meta:
        composer_meta = _query_vscdb_meta(cid)

    messages: List[MessageItem] = []
    notes: List[str] = []
    storage_path: Optional[str] = None
    workspace: Optional[str] = None
    variant = "agent-transcript"
    updated_ts = 0.0

    if jsonl_candidates:
        best_jsonl = jsonl_candidates[0]
        storage_path = best_jsonl
        updated_ts = os.path.getmtime(best_jsonl)
        parts = best_jsonl.split(os.sep)
        if "projects" in parts:
            pidx = parts.index("projects")
            if pidx + 1 < len(parts):
                workspace = _slug_to_workspace_hint(parts[pidx + 1])
        messages = _parse_agent_jsonl(best_jsonl)

    if not messages and composer_meta:
        messages = _parse_vscdb_bubbles(cid, composer_meta)
        if messages:
            storage_path = cursor_vscdb_path()
            variant = "vscdb-composer"
            notes.append("Loaded from Cursor globalStorage/state.vscdb live bubbles.")

    if not messages and cli_candidates:
        best_cli = cli_candidates[0]
        storage_path = best_cli
        variant = "cursor-cli"
        updated_ts = os.path.getmtime(best_cli)
        meta_json = os.path.join(os.path.dirname(best_cli), "meta.json")
        if os.path.isfile(meta_json):
            try:
                with open(meta_json, "r", encoding="utf-8") as mf:
                    mobj = json.loads(mf.read())
                workspace = mobj.get("cwd") or workspace
                updated_ts = max(updated_ts, float(mobj.get("updatedAtMs") or 0) / 1000.0)
            except (OSError, json.JSONDecodeError):
                pass
        messages = _parse_cli_store(best_cli)

    if not messages and not composer_meta:
        return None

    title = (composer_meta or {}).get("name")
    if not title or title == "Undefined query":
        first_user = next((m.content for m in messages if m.role == "user"), "")
        title = " ".join(first_user.split())[:76] or title or cid

    created_at = ts_to_iso((composer_meta or {}).get("createdAt"))
    if composer_meta and composer_meta.get("lastUpdatedAt"):
        updated_ts = max(updated_ts, float(composer_meta["lastUpdatedAt"]) / 1000.0)
    updated_at = ts_to_iso(updated_ts)

    model = None
    if composer_meta and isinstance(composer_meta.get("modelConfig"), dict):
        model = composer_meta["modelConfig"].get("modelName")

    summary = ConversationSummary(
        source="cursor",
        conversation_id=cid,
        title=title,
        workspace=workspace,
        created_at=created_at,
        updated_at=updated_at,
        updated_ts=updated_ts,
        storage_path=storage_path or cursor_vscdb_path(),
        variant=variant,
    )
    return ConversationRecord(summary=summary, messages=messages, model=model, notes=notes)


def list_recent(limit: int = 15, workspace: Optional[str] = None) -> List[ConversationSummary]:
    chome = cursor_home()
    jsonl_files = glob.glob(os.path.join(chome, "projects", "*", "agent-transcripts", "*", "*.jsonl"))
    jsonl_files.sort(key=os.path.getmtime, reverse=True)

    seen = set()
    items: List[ConversationSummary] = []
    vscdb = cursor_vscdb_path()
    shared_conn: Optional[sqlite3.Connection] = None
    if os.path.isfile(vscdb):
        try:
            shared_conn = sqlite3.connect(f"file:{vscdb}?mode=ro", uri=True)
        except sqlite3.Error:
            shared_conn = None

    try:
        for p in jsonl_files:
            cid = os.path.splitext(os.path.basename(p))[0].lower()
            if cid in seen:
                continue
            seen.add(cid)
            parts = p.split(os.sep)
            ws = None
            if "projects" in parts:
                pidx = parts.index("projects")
                if pidx + 1 < len(parts):
                    ws = _slug_to_workspace_hint(parts[pidx + 1])

            meta = _query_vscdb_meta(cid, conn=shared_conn)
            title = (meta or {}).get("name")
            if not title or title == "Undefined query":
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        first_line = f.readline()
                    if first_line:
                        o = json.loads(first_line)
                        blocks = (o.get("message") or {}).get("content") or []
                        txt = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict))
                        cleaned, _ = _clean_cursor_user_text(txt)
                        title = " ".join(cleaned.split())[:76]
                except (OSError, json.JSONDecodeError):
                    pass

            mtime = os.path.getmtime(p)
            summary = ConversationSummary(
                source="cursor",
                conversation_id=cid,
                title=title or cid,
                workspace=ws,
                created_at=ts_to_iso((meta or {}).get("createdAt")),
                updated_at=ts_to_iso(mtime),
                updated_ts=mtime,
                storage_path=p,
                variant="agent-transcript",
            )
            if workspace:
                wq = workspace.lower()
                if wq not in (summary.workspace or "").lower() and wq not in (summary.title or "").lower():
                    continue
            items.append(summary)
            if len(items) >= limit:
                break
    finally:
        if shared_conn is not None:
            shared_conn.close()
    return items


def search(query: str, limit: int = 10) -> List[ConversationSummary]:
    q = query.strip().lower()
    if not q:
        return list_recent(limit=limit)
    chome = cursor_home()
    jsonl_files = glob.glob(os.path.join(chome, "projects", "*", "agent-transcripts", "*", "*.jsonl"))
    jsonl_files.sort(key=os.path.getmtime, reverse=True)

    hits: List[ConversationSummary] = []
    seen = set()
    for p in jsonl_files[:250]:
        cid = os.path.splitext(os.path.basename(p))[0].lower()
        if cid in seen:
            continue
        meta = _query_vscdb_meta(cid)
        title = (meta or {}).get("name") or ""
        matched = q in title.lower()
        if not matched:
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    matched = q in f.read().lower()
            except OSError:
                matched = False
        if not matched:
            continue
        seen.add(cid)
        rec = load_conversation(cid)
        if rec:
            hits.append(rec.summary)
        if len(hits) >= limit:
            break
    hits.sort(key=lambda x: x.updated_ts, reverse=True)
    return hits[:limit]
