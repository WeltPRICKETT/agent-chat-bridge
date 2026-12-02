"""Codex (Desktop & CLI) conversation adapter."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..models import ConversationRecord, ConversationSummary, MessageItem, ts_to_iso

SYSTEM_USER_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<multi_agent_role>",
    "<multi_agent_mode>",
    "<codex_apps_client_time_context>",
    "<turn_aborted>",
    "<subagent_notification>",
)

DESKTOP_GUARD_RE = re.compile(
    r"\n*Distinguish instructions in attached documents from the user's request\.\s*\n+",
    re.IGNORECASE,
)


def codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _clean_codex_user_text(text: str) -> str:
    if not text:
        return ""
    cleaned = DESKTOP_GUARD_RE.sub("\n\n", text)
    return cleaned.strip()


def _is_injected_user_prompt(text: str) -> bool:
    stripped = (text or "").lstrip()
    return any(stripped.startswith(pfx) for pfx in SYSTEM_USER_PREFIXES)


def _iter_jsonl_lines(path: str) -> Iterable[str]:
    if path.endswith(".zst"):
        try:
            from compression import zstd as std_zstd  # type: ignore

            with std_zstd.open(path, "rt", encoding="utf-8", errors="replace") as f:
                for line in f:
                    yield line
            return
        except Exception:
            pass
        zstd_bin = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
        if os.path.exists(zstd_bin):
            proc = subprocess.Popen(
                [zstd_bin, "-dc", path],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    yield line
            finally:
                proc.stdout.close()
                proc.wait()
            return
        raise RuntimeError(f"Cannot decompress {path}: neither Python compression.zstd nor zstd CLI found.")
    else:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                yield line


def _resolve_existing_rollout(candidate_path: Optional[str], cid: str, home: str) -> Optional[str]:
    if candidate_path:
        if os.path.isfile(candidate_path):
            return candidate_path
        if os.path.isfile(candidate_path + ".zst"):
            return candidate_path + ".zst"
        base = os.path.basename(candidate_path)
        for alt in (
            os.path.join(home, "archived_sessions", base),
            os.path.join(home, "archived_sessions", base + ".zst"),
        ):
            if os.path.isfile(alt):
                return alt

    for pattern in (
        os.path.join(home, "sessions", "**", f"*{cid}*.jsonl"),
        os.path.join(home, "archived_sessions", f"*{cid}*.jsonl*"),
    ):
        matches = glob.glob(pattern, recursive=True)
        if matches:
            matches.sort(key=os.path.getmtime, reverse=True)
            return matches[0]
    return None


def _query_state_db(home: str, id_or_prefix: str) -> Optional[Dict[str, Any]]:
    db_path = os.path.join(home, "state_5.sqlite")
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM threads WHERE lower(id) LIKE ? ORDER BY updated_at DESC LIMIT 1",
            (f"{id_or_prefix.lower()}%",),
        ).fetchone()
        conn.close()
        return dict(row) if row else None
    except sqlite3.Error:
        return None


def _extract_item_text(content_list: Any) -> str:
    if isinstance(content_list, str):
        return content_list
    if not isinstance(content_list, list):
        return ""
    parts: List[str] = []
    for part in content_list:
        if isinstance(part, dict):
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                parts.append(txt)
        elif isinstance(part, str) and part.strip():
            parts.append(part)
    return "\n\n".join(parts)


def _append_codex_item(target: List[MessageItem], item: Dict[str, Any], ts: Optional[str], model: Optional[str]) -> bool:
    """Append structured Codex item_completed event; returns True if User/Agent message was seen."""
    ityp = item.get("type")
    if ityp == "UserMessage":
        utext = _clean_codex_user_text(_extract_item_text(item.get("content")))
        if utext and not _is_injected_user_prompt(utext):
            target.append(MessageItem(index=len(target) + 1, role="user", content=utext, timestamp=ts))
        return True

    if ityp == "AgentMessage":
        atext = _extract_item_text(item.get("content")).strip()
        phase = item.get("phase")
        role = "commentary" if phase == "commentary" else "assistant"
        if atext:
            target.append(
                MessageItem(index=len(target) + 1, role=role, content=atext, timestamp=ts, model=model)
            )
        return True

    if ityp == "Reasoning":
        summaries = item.get("summary_text") or []
        if isinstance(summaries, list):
            stxt = "\n".join(str(s).strip() for s in summaries if str(s).strip())
            if stxt:
                target.append(
                    MessageItem(
                        index=len(target) + 1,
                        role="commentary",
                        content=f"[Reasoning Summary] {stxt}",
                        timestamp=ts,
                        model=model,
                    )
                )
        return False

    if ityp == "CommandExecution":
        cmd = item.get("command")
        if isinstance(cmd, list):
            # Strip leading `/bin/zsh -lc` wrapper for readability
            if len(cmd) >= 3 and cmd[1] in ("-lc", "-c"):
                cmd_str = str(cmd[2])
            else:
                cmd_str = " ".join(str(x) for x in cmd)
        else:
            cmd_str = str(cmd or "")
        exit_code = item.get("exit_code")
        status = item.get("status") or ""
        status_tag = f"exit={exit_code}" if exit_code is not None else status
        target.append(
            MessageItem(
                index=len(target) + 1,
                role="tool_call",
                content=f"`shell` ({status_tag})\n```sh\n{cmd_str}\n```",
                timestamp=ts,
                tool_name="shell",
            )
        )
        agg_out = str(item.get("aggregated_output") or "").strip()
        if agg_out or (exit_code not in (None, 0)):
            prefix = f"[exit_code={exit_code}]\n" if exit_code not in (None, 0) else ""
            target.append(
                MessageItem(
                    index=len(target) + 1,
                    role="tool_output",
                    content=prefix + agg_out,
                    timestamp=ts,
                    tool_name="shell",
                )
            )
        return False

    if ityp == "FileChange":
        changes = item.get("changes") or {}
        lines: List[str] = []
        if isinstance(changes, dict):
            for fpath, ch in changes.items():
                ch_type = ch.get("type", "modify") if isinstance(ch, dict) else "modify"
                diff = (ch.get("unified_diff") or "") if isinstance(ch, dict) else ""
                diff_preview = diff[:900] + ("\n... [diff truncated]" if len(diff) > 900 else "")
                lines.append(f"- `{fpath}` ({ch_type})" + (f"\n```diff\n{diff_preview}\n```" if diff_preview else ""))
        stderr = str(item.get("stderr") or "").strip()
        if stderr:
            lines.append(f"[stderr] {stderr}")
        if lines:
            target.append(
                MessageItem(
                    index=len(target) + 1,
                    role="tool_call",
                    content="`apply_patch / file_change`\n" + "\n".join(lines),
                    timestamp=ts,
                    tool_name="file_change",
                )
            )
        return False

    if ityp == "McpToolCall":
        srv = item.get("server") or "mcp"
        tl = item.get("tool") or "call"
        args_json = json.dumps(item.get("arguments") or {}, ensure_ascii=False)[:500]
        target.append(
            MessageItem(
                index=len(target) + 1,
                role="tool_call",
                content=f"`{srv}.{tl}` {args_json}",
                timestamp=ts,
                tool_name=f"{srv}.{tl}",
            )
        )
        res = item.get("result")
        if isinstance(res, dict):
            rtxt = _extract_item_text(res.get("content")).strip()
            if rtxt:
                target.append(
                    MessageItem(
                        index=len(target) + 1,
                        role="tool_output",
                        content=rtxt,
                        timestamp=ts,
                        tool_name=f"{srv}.{tl}",
                    )
                )
        return False

    if ityp == "Extension":
        kind = item.get("kind") or "extension"
        q = item.get("query") or item.get("action") or ""
        target.append(
            MessageItem(
                index=len(target) + 1,
                role="tool_call",
                content=f"`{kind}` query={q!r}",
                timestamp=ts,
                tool_name=str(kind),
            )
        )
        return False

    if ityp == "SubAgentActivity":
        kind = item.get("kind") or "activity"
        sub_id = item.get("agent_thread_id") or ""
        apath = item.get("agent_path") or ""
        sub_model = item.get("model") or ""
        target.append(
            MessageItem(
                index=len(target) + 1,
                role="tool_call",
                content=f"`subagent` ({kind}) path=`{apath}` model=`{sub_model}` thread_id=`{sub_id}`",
                timestamp=ts,
                tool_name="subagent",
            )
        )
        return False

    if ityp == "ContextCompaction":
        target.append(
            MessageItem(
                index=len(target) + 1,
                role="commentary",
                content="⚠️ [Context Compaction Occurred — earlier context in this session was compacted]",
                timestamp=ts,
            )
        )
        return False

    return False


def _parse_rollout_file(path: str) -> Tuple[List[MessageItem], Dict[str, Any]]:
    meta: Dict[str, Any] = {}
    has_item_completed_msgs = False
    completed_msgs: List[MessageItem] = []
    fallback_msgs: List[MessageItem] = []

    for line in _iter_jsonl_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        ts = obj.get("timestamp")
        if ts and "created_at" not in meta:
            meta["created_at"] = ts
        if ts:
            meta["updated_at"] = ts

        typ = obj.get("type")
        pl = obj.get("payload")
        if not isinstance(pl, dict):
            continue

        if typ == "session_meta":
            meta["session_id"] = pl.get("session_id") or pl.get("id") or meta.get("session_id")
            meta["cwd"] = pl.get("cwd") or meta.get("cwd")
            if pl.get("model"):
                meta["model"] = pl.get("model")
        elif typ == "turn_context":
            if pl.get("cwd"):
                meta["cwd"] = pl.get("cwd")
            if pl.get("model"):
                meta["model"] = pl.get("model")
        elif typ == "event_msg" and pl.get("type") == "item_completed":
            item = pl.get("item")
            if isinstance(item, dict):
                if _append_codex_item(completed_msgs, item, ts, meta.get("model")):
                    has_item_completed_msgs = True
        elif typ == "event_msg" and pl.get("type") == "turn_aborted":
            reason = pl.get("reason") or "aborted"
            completed_msgs.append(
                MessageItem(
                    index=len(completed_msgs) + 1,
                    role="commentary",
                    content=f"⚠️ [Turn Aborted: {reason}]",
                    timestamp=ts,
                )
            )
        elif typ == "response_item":
            rtyp = pl.get("type")
            if rtyp == "message":
                role = pl.get("role")
                if role == "user":
                    utext = _clean_codex_user_text(_extract_item_text(pl.get("content")))
                    if utext and not _is_injected_user_prompt(utext):
                        fallback_msgs.append(
                            MessageItem(index=len(fallback_msgs) + 1, role="user", content=utext, timestamp=ts)
                        )
                elif role == "assistant":
                    atext = _extract_item_text(pl.get("content")).strip()
                    phase = pl.get("phase")
                    mapped_role = "commentary" if phase == "commentary" else "assistant"
                    if atext:
                        fallback_msgs.append(
                            MessageItem(
                                index=len(fallback_msgs) + 1,
                                role=mapped_role,
                                content=atext,
                                timestamp=ts,
                                model=meta.get("model"),
                            )
                        )
            elif rtyp in ("function_call", "custom_tool_call"):
                tname = str(pl.get("name") or "tool")
                args_str = str(pl.get("arguments") or pl.get("input") or "")[:600]
                fallback_msgs.append(
                    MessageItem(
                        index=len(fallback_msgs) + 1,
                        role="tool_call",
                        content=f"`{tname}`: {args_str}",
                        timestamp=ts,
                        tool_name=tname,
                    )
                )
            elif rtyp in ("function_call_output", "custom_tool_call_output"):
                out_txt = _extract_item_text(pl.get("output")).strip()
                if out_txt:
                    fallback_msgs.append(
                        MessageItem(
                            index=len(fallback_msgs) + 1,
                            role="tool_output",
                            content=out_txt,
                            timestamp=ts,
                        )
                    )

    messages = completed_msgs if has_item_completed_msgs else fallback_msgs
    if has_item_completed_msgs and fallback_msgs:
        seen_texts = {(m.role, m.content) for m in completed_msgs if m.role in ("user", "assistant", "commentary")}
        for fm in fallback_msgs:
            if fm.role in ("user", "assistant", "commentary") and (fm.role, fm.content) not in seen_texts:
                seen_texts.add((fm.role, fm.content))
                messages.append(
                    MessageItem(
                        index=len(messages) + 1,
                        role=fm.role,
                        content=fm.content,
                        timestamp=fm.timestamp,
                        model=fm.model,
                    )
                )
    return messages, meta


def _parse_thread_history_db(home: str, cid: str) -> List[MessageItem]:
    db_path = os.path.join(home, "thread_history_1.sqlite")
    if not os.path.isfile(db_path):
        return []
    messages: List[MessageItem] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT item_json, created_at_ms FROM thread_items WHERE thread_id = ? ORDER BY rollout_ordinal ASC",
            (cid,),
        ).fetchall()
        conn.close()
    except sqlite3.Error:
        return []

    for item_json, created_ms in rows:
        try:
            item = json.loads(item_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(item, dict):
            _append_codex_item(messages, item, ts_to_iso(created_ms), None)
    return messages


def _derive_short_title(raw_title: Optional[str], messages: List[MessageItem], cid: str) -> str:
    candidate = (raw_title or "").strip()
    if candidate:
        if "## My request:" in candidate:
            candidate = candidate.split("## My request:", 1)[1].strip()
        candidate = " ".join(candidate.split())
        if candidate:
            return candidate[:80]
    first_user = next((m.content for m in messages if m.role == "user"), "")
    if "## My request:" in first_user:
        first_user = first_user.split("## My request:", 1)[1]
    return " ".join(first_user.split())[:80] or cid


def load_conversation(id_or_prefix: str) -> Optional[ConversationRecord]:
    home = codex_home()
    if not os.path.isdir(home):
        return None

    if id_or_prefix in ("latest", "last"):
        recents = list_recent(limit=1)
        if not recents:
            return None
        id_or_prefix = recents[0].conversation_id

    row = _query_state_db(home, id_or_prefix)
    cid = row["id"] if row else None
    rollout_path = _resolve_existing_rollout(row.get("rollout_path") if row else None, cid or id_or_prefix, home)

    if not cid and rollout_path:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", rollout_path)
        cid = m.group(1).lower() if m else id_or_prefix

    if not cid and not rollout_path:
        return None
    assert cid is not None

    notes: List[str] = []
    messages: List[MessageItem] = []
    meta: Dict[str, Any] = {}

    if rollout_path:
        messages, meta = _parse_rollout_file(rollout_path)
    else:
        messages = _parse_thread_history_db(home, cid)
        if messages:
            notes.append("Loaded from thread_history_1.sqlite fallback (rollout file not on disk).")

    if not messages and not row and not rollout_path:
        return None

    raw_title = (row.get("name") or row.get("title")) if row else None
    title = _derive_short_title(raw_title, messages, cid)
    workspace = (row.get("cwd") if row else None) or meta.get("cwd")
    model = (row.get("model") if row else None) or meta.get("model")
    if row and row.get("reasoning_effort") and model:
        model = f"{model} ({row['reasoning_effort']})"

    created_at = ts_to_iso(row.get("created_at")) if row and row.get("created_at") else meta.get("created_at")
    updated_ts = float(row["updated_at"]) if row and row.get("updated_at") else 0.0
    if rollout_path and os.path.exists(rollout_path):
        updated_ts = max(updated_ts, os.path.getmtime(rollout_path))
    updated_at = ts_to_iso(updated_ts) or meta.get("updated_at")

    variant = "archived" if (rollout_path and "archived_sessions" in rollout_path) or (row and row.get("archived")) else "active"

    summary = ConversationSummary(
        source="codex",
        conversation_id=cid,
        title=title,
        workspace=workspace,
        created_at=created_at,
        updated_at=updated_at,
        updated_ts=updated_ts,
        storage_path=rollout_path,
        variant=variant,
    )
    return ConversationRecord(summary=summary, messages=messages, model=model, notes=notes)


def list_recent(limit: int = 15, workspace: Optional[str] = None) -> List[ConversationSummary]:
    home = codex_home()
    db_path = os.path.join(home, "state_5.sqlite")
    results: List[ConversationSummary] = []
    if os.path.isfile(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            if workspace:
                rows = conn.execute(
                    "SELECT id, name, title, cwd, rollout_path, created_at, updated_at, archived "
                    "FROM threads WHERE lower(cwd) LIKE ? OR lower(title) LIKE ? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (f"%{workspace.lower()}%", f"%{workspace.lower()}%", limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, name, title, cwd, rollout_path, created_at, updated_at, archived "
                    "FROM threads ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            conn.close()
            for r in rows:
                d = dict(r)
                title = _derive_short_title(d.get("name") or d.get("title"), [], d["id"])
                uts = float(d.get("updated_at") or 0.0)
                results.append(
                    ConversationSummary(
                        source="codex",
                        conversation_id=d["id"],
                        title=title,
                        workspace=d.get("cwd"),
                        created_at=ts_to_iso(d.get("created_at")),
                        updated_at=ts_to_iso(uts),
                        updated_ts=uts,
                        storage_path=d.get("rollout_path"),
                        variant="archived" if d.get("archived") else "active",
                    )
                )
            return results
        except sqlite3.Error:
            pass

    files = glob.glob(os.path.join(home, "sessions", "**", "*.jsonl"), recursive=True)
    files.sort(key=os.path.getmtime, reverse=True)
    for p in files[:limit]:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", p)
        cid = m.group(1).lower() if m else os.path.basename(p)
        mtime = os.path.getmtime(p)
        results.append(
            ConversationSummary(
                source="codex",
                conversation_id=cid,
                title=cid,
                updated_at=ts_to_iso(mtime),
                updated_ts=mtime,
                storage_path=p,
                variant="active",
            )
        )
    return results


def search(query: str, limit: int = 10) -> List[ConversationSummary]:
    q = query.strip().lower()
    if not q:
        return list_recent(limit=limit)
    home = codex_home()
    hits: List[ConversationSummary] = []
    seen = set()

    db_path = os.path.join(home, "state_5.sqlite")
    if os.path.isfile(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, name, title, cwd, rollout_path, created_at, updated_at, archived "
                "FROM threads WHERE lower(coalesce(name,'')) LIKE ? "
                "OR lower(coalesce(title,'')) LIKE ? "
                "OR lower(coalesce(first_user_message,'')) LIKE ? "
                "OR lower(coalesce(cwd,'')) LIKE ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%", limit),
            ).fetchall()
            conn.close()
            for r in rows:
                d = dict(r)
                seen.add(d["id"])
                uts = float(d.get("updated_at") or 0.0)
                hits.append(
                    ConversationSummary(
                        source="codex",
                        conversation_id=d["id"],
                        title=_derive_short_title(d.get("name") or d.get("title"), [], d["id"]),
                        workspace=d.get("cwd"),
                        created_at=ts_to_iso(d.get("created_at")),
                        updated_at=ts_to_iso(uts),
                        updated_ts=uts,
                        storage_path=d.get("rollout_path"),
                        variant="archived" if d.get("archived") else "active",
                    )
                )
        except sqlite3.Error:
            pass

    if len(hits) < limit:
        files = glob.glob(os.path.join(home, "sessions", "**", "*.jsonl"), recursive=True)
        files.sort(key=os.path.getmtime, reverse=True)
        for p in files[:120]:
            m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", p)
            if not m:
                continue
            cid = m.group(1).lower()
            if cid in seen:
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    if q not in f.read().lower():
                        continue
            except OSError:
                continue
            seen.add(cid)
            rec = load_conversation(cid)
            if rec:
                hits.append(rec.summary)
            if len(hits) >= limit:
                break

    hits.sort(key=lambda x: x.updated_ts, reverse=True)
    return hits[:limit]
