"""Antigravity (AGY / agy CLI / Antigravity IDE) conversation adapter."""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from ..models import ArtifactInfo, ConversationRecord, ConversationSummary, MessageItem, ts_to_iso

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
STRIP_BLOCKS_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|EPHEMERAL_MESSAGE)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|EPHEMERAL_MESSAGE)>",
    re.DOTALL,
)
GENERIC_TS_HEADER_RE = re.compile(
    r"^(?:(?:Created|Completed) At:\s*\S+\s*\n)+",
    re.MULTILINE,
)
PBTXT_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')
PBTXT_SECONDS_RE = re.compile(r"last_user_view_time\s*:\s*\{\s*seconds\s*:\s*(\d+)")

UI_NOISE_TOOLS = {"update_focus"}


def default_agy_roots() -> List[Tuple[str, str]]:
    env_override = os.environ.get("AGY_DATA_ROOTS")
    if env_override:
        roots = []
        for p in env_override.split(os.pathsep):
            p = p.strip()
            if p:
                roots.append((os.path.basename(p.rstrip("/")), p))
        return roots
    home = os.path.expanduser("~")
    candidates = [
        ("antigravity", os.path.join(home, ".gemini", "antigravity")),
        ("antigravity-cli", os.path.join(home, ".gemini", "antigravity-cli")),
        ("antigravity-ide", os.path.join(home, ".gemini", "antigravity-ide")),
    ]
    return [(variant, path) for variant, path in candidates if os.path.isdir(path)]


def _unescape_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format string escapes (including octal UTF-8 byte sequences)."""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= n:
            out.append(ord("\\"))
            break
        esc = raw[i]
        if esc in "01234567":
            oct_digits = esc
            i += 1
            for _ in range(2):
                if i < n and raw[i] in "01234567":
                    oct_digits += raw[i]
                    i += 1
                else:
                    break
            out.append(int(oct_digits, 8) & 0xFF)
        elif esc == "x" and i + 2 < n:
            hex_digits = raw[i + 1 : i + 3]
            try:
                out.append(int(hex_digits, 16))
                i += 3
            except ValueError:
                out.extend(b"\\x")
                i += 1
        elif esc == "n":
            out.append(ord("\n"))
            i += 1
        elif esc == "r":
            out.append(ord("\r"))
            i += 1
        elif esc == "t":
            out.append(ord("\t"))
            i += 1
        elif esc in ('"', "'", "\\"):
            out.append(ord(esc))
            i += 1
        else:
            out.extend(esc.encode("utf-8"))
            i += 1
    return out.decode("utf-8", errors="replace")


def _read_pbtxt_meta(pbtxt_path: str) -> Tuple[Optional[str], Optional[float]]:
    if not os.path.isfile(pbtxt_path):
        return None, None
    try:
        with open(pbtxt_path, "r", encoding="utf-8", errors="surrogateescape") as f:
            raw = f.read()
        raw_bytes = raw.encode("utf-8", errors="surrogateescape")
        text = raw_bytes.decode("utf-8", errors="replace")
    except OSError:
        return None, None

    title = None
    m_title = PBTXT_TITLE_RE.search(text)
    if m_title:
        title = _unescape_pbtxt_string(m_title.group(1)).strip()

    ts = None
    m_ts = PBTXT_SECONDS_RE.search(text)
    if m_ts:
        try:
            ts = float(m_ts.group(1))
        except ValueError:
            ts = None
    return title, ts


def _clean_agy_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = USER_REQ_RE.search(raw)
    if m:
        return m.group(1).strip()
    cleaned = STRIP_BLOCKS_RE.sub("", raw)
    return cleaned.strip()


def _clean_generic_output(raw: str) -> str:
    if not raw:
        return ""
    return GENERIC_TS_HEADER_RE.sub("", raw).strip()


def _format_agy_tool_call(tname: str, args: Any) -> str:
    if not isinstance(args, dict):
        return f"`{tname}`: {str(args)[:500]}"
    if tname == "run_command":
        cmd = args.get("CommandLine") or ""
        summary = args.get("toolSummary") or ""
        prefix = f"({summary}) " if summary else ""
        return f"`run_command` {prefix}\n```sh\n{cmd}\n```"
    if tname == "read_file":
        path = args.get("Path") or ""
        s, e = args.get("StartLine"), args.get("EndLine")
        span = f" (lines {s or 1}–{e or 'end'})" if (s or e) else ""
        return f"`read_file` `{path}`{span}"
    if tname == "write_file":
        path = args.get("Path") or ""
        content = str(args.get("Content") or "")
        return f"`write_file` `{path}` ({len(content)} chars, overwrite={args.get('Overwrite')})"
    if tname == "edit_file":
        path = args.get("Path") or ""
        tgt = str(args.get("Target") or "")[:240].replace("\n", "\\n")
        rep = str(args.get("Replacement") or "")[:240].replace("\n", "\\n")
        return f"`edit_file` `{path}`\n  - target: `{tgt}`\n  - replacement: `{rep}`"
    if tname == "call_mcp_tool":
        srv = args.get("ServerName")
        tl = args.get("ToolName")
        targs = json.dumps(args.get("Arguments") or {}, ensure_ascii=False)[:400]
        return f"`call_mcp_tool` `{srv}.{tl}` {targs}"
    if tname == "update_steps":
        steps = args.get("steps") or []
        summary = ", ".join(f"{s.get('title')}[{s.get('status')}]" for s in steps if isinstance(s, dict))
        return f"`update_steps`: {summary}"
    compact = json.dumps(args, ensure_ascii=False)
    if len(compact) > 600:
        compact = compact[:600] + "…"
    return f"`{tname}`: {compact}"


def _discover_artifacts(brain_dir: str) -> List[ArtifactInfo]:
    if not os.path.isdir(brain_dir):
        return []
    artifacts: List[ArtifactInfo] = []
    try:
        entries = sorted(os.listdir(brain_dir))
    except OSError:
        return []
    for name in entries:
        if name.startswith(".") or name in ("scratch", "browser_sandbox"):
            continue
        full = os.path.join(brain_dir, name)
        if os.path.isfile(full):
            try:
                st = os.stat(full)
                artifacts.append(
                    ArtifactInfo(
                        name=name,
                        path=full,
                        size_bytes=st.st_size,
                        updated_at=ts_to_iso(st.st_mtime),
                    )
                )
            except OSError:
                continue
    return artifacts


def _parse_transcript_logs(logs_dir: str) -> Tuple[List[MessageItem], Optional[str], Optional[str], Optional[str]]:
    compact_path = os.path.join(logs_dir, "transcript.jsonl")
    full_path = os.path.join(logs_dir, "transcript_full.jsonl")

    source_path = full_path if os.path.isfile(full_path) else compact_path
    if not os.path.isfile(source_path):
        return [], None, None, None

    messages: List[MessageItem] = []
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    last_model: Optional[str] = None
    prev_user_text: Optional[str] = None
    pending_turn_items: List[MessageItem] = []
    expected_tool_queue: List[str] = []

    def flush_turn_items() -> None:
        nonlocal pending_turn_items, expected_tool_queue
        expected_tool_queue = []
        if not pending_turn_items:
            return
        has_final_assistant = any(m.role == "assistant" for m in pending_turn_items)
        if not has_final_assistant:
            for m in reversed(pending_turn_items):
                if m.role == "commentary" and m.content.strip():
                    m.role = "assistant"
                    break
        for m in pending_turn_items:
            m.index = len(messages) + 1
            messages.append(m)
        pending_turn_items = []

    with open(source_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            ts = obj.get("created_at")
            if ts:
                if created_at is None:
                    created_at = ts
                updated_at = ts
            if obj.get("model"):
                last_model = obj.get("model")

            src = obj.get("source")
            typ = obj.get("type")

            if src == "USER_EXPLICIT" and typ == "USER_INPUT":
                user_text = _clean_agy_user_text(str(obj.get("content") or ""))
                if not user_text or user_text == prev_user_text:
                    continue
                flush_turn_items()
                prev_user_text = user_text
                messages.append(
                    MessageItem(
                        index=len(messages) + 1,
                        role="user",
                        content=user_text,
                        timestamp=ts,
                    )
                )
            elif src == "MODEL" and typ == "PLANNER_RESPONSE":
                prev_user_text = None
                expected_tool_queue = []
                content = str(obj.get("content") or "").strip()
                thinking = str(obj.get("thinking") or "").strip() or None
                tool_calls = obj.get("tool_calls") or []
                has_tools = bool(tool_calls and isinstance(tool_calls, list))
                if content:
                    pending_turn_items.append(
                        MessageItem(
                            index=0,
                            role="commentary" if has_tools else "assistant",
                            content=content,
                            timestamp=ts,
                            model=obj.get("model"),
                            thinking=thinking,
                        )
                    )
                if has_tools:
                    substantive_lines: List[str] = []
                    substantive_names: List[str] = []
                    for tc in tool_calls:
                        if isinstance(tc, dict):
                            tname = str(tc.get("name") or tc.get("tool_name") or "tool")
                            targs = tc.get("args") if "args" in tc else tc.get("arguments")
                            expected_tool_queue.append(tname)
                            if tname in UI_NOISE_TOOLS:
                                continue
                            substantive_names.append(tname)
                            substantive_lines.append(_format_agy_tool_call(tname, targs))
                        else:
                            expected_tool_queue.append("tool")
                            substantive_lines.append(str(tc)[:300])
                    if substantive_lines:
                        pending_turn_items.append(
                            MessageItem(
                                index=0,
                                role="tool_call",
                                content="\n".join(substantive_lines),
                                timestamp=ts,
                                model=obj.get("model"),
                                thinking=thinking if not content else None,
                                tool_name=", ".join(substantive_names[:4]),
                            )
                        )
            elif src == "MODEL" and typ == "GENERIC":
                paired_tool = expected_tool_queue.pop(0) if expected_tool_queue else None
                out_text = _clean_generic_output(str(obj.get("content") or ""))
                if paired_tool in UI_NOISE_TOOLS and out_text in ("OK", ""):
                    continue
                if paired_tool == "update_steps" and out_text == "OK":
                    continue
                if out_text:
                    pending_turn_items.append(
                        MessageItem(
                            index=0,
                            role="tool_output",
                            content=out_text,
                            timestamp=ts,
                            tool_name=paired_tool,
                        )
                    )
            elif src == "SYSTEM" and typ == "ERROR_MESSAGE":
                err_text = str(obj.get("content") or "").strip()
                if err_text:
                    pending_turn_items.append(
                        MessageItem(
                            index=0,
                            role="tool_output",
                            content=f"[SYSTEM ERROR] {err_text}",
                            timestamp=ts,
                            tool_name="system_error",
                        )
                    )
    flush_turn_items()
    return messages, created_at, updated_at, last_model


def _parse_db_fallback(db_path: str) -> List[MessageItem]:
    """Best-effort UTF-8 text extraction for DB-only AGY conversations without .system_generated/logs."""
    if not os.path.isfile(db_path):
        return []
    messages: List[MessageItem] = []
    printable_re = re.compile(rb"[\x09\x0a\x0d\x20-\x7e\x80-\xff]{24,}")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute("SELECT idx, step_type, step_payload FROM steps ORDER BY idx ASC").fetchall()
        conn.close()
    except sqlite3.Error:
        return []

    for _, step_type, payload in rows:
        if not payload:
            continue
        raw_bytes = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode("utf-8")
        chunks: List[str] = []
        for m in printable_re.finditer(raw_bytes):
            try:
                decoded = m.group(0).decode("utf-8")
            except UnicodeDecodeError:
                continue
            if "<USER_REQUEST>" in decoded or len(decoded.strip()) >= 30:
                chunks.append(decoded.strip())
        if not chunks:
            continue
        joined = "\n".join(chunks)
        if "<USER_REQUEST>" in joined or step_type == 14:
            role = "user"
            joined = _clean_agy_user_text(joined)
        elif step_type == 15:
            role = "assistant"
        else:
            role = "tool_output"
        if joined:
            messages.append(MessageItem(index=len(messages) + 1, role=role, content=joined))
    return messages


def find_candidates(id_or_prefix: str) -> List[Tuple[str, str, str]]:
    """Return list of (variant, root_dir, exact_conversation_id) matching UUID or prefix."""
    needle = id_or_prefix.lower()
    matches: Dict[Tuple[str, str], str] = {}
    for variant, root in default_agy_roots():
        for sub, ext in (("brain", ""), ("conversations", ".db"), ("annotations", ".pbtxt")):
            pattern = os.path.join(root, sub, f"{needle}*{ext}")
            for p in glob.glob(pattern):
                base = os.path.basename(p)
                cid = base[: -len(ext)] if ext and base.endswith(ext) else base
                if cid.lower().startswith(needle) and len(cid) >= 32:
                    matches[(variant, cid.lower())] = root
    return [(variant, root, cid) for (variant, cid), root in matches.items()]


def load_conversation(id_or_prefix: str) -> Optional[ConversationRecord]:
    if id_or_prefix in ("latest", "last"):
        recents = list_recent(limit=1)
        if not recents:
            return None
        id_or_prefix = recents[0].conversation_id

    candidates = find_candidates(id_or_prefix)
    if not candidates:
        return None

    def score_candidate(item: Tuple[str, str, str]) -> Tuple[int, float]:
        _, root, cid = item
        logs_full = os.path.join(root, "brain", cid, ".system_generated", "logs", "transcript_full.jsonl")
        logs_compact = os.path.join(root, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
        db_p = os.path.join(root, "conversations", f"{cid}.db")
        has_logs = 1 if (os.path.isfile(logs_full) or os.path.isfile(logs_compact)) else 0
        mtime = 0.0
        for p in (logs_full, logs_compact, db_p):
            if os.path.exists(p):
                mtime = max(mtime, os.path.getmtime(p))
        return (has_logs, mtime)

    candidates.sort(key=score_candidate, reverse=True)
    variant, root, cid = candidates[0]

    brain_dir = os.path.join(root, "brain", cid)
    logs_dir = os.path.join(brain_dir, ".system_generated", "logs")
    pbtxt_path = os.path.join(root, "annotations", f"{cid}.pbtxt")
    db_path = os.path.join(root, "conversations", f"{cid}.db")

    title, pb_ts = _read_pbtxt_meta(pbtxt_path)
    messages, created_at, updated_at, last_model = _parse_transcript_logs(logs_dir)
    notes: List[str] = []

    storage_path = os.path.join(logs_dir, "transcript_full.jsonl")
    if not os.path.isfile(storage_path):
        storage_path = os.path.join(logs_dir, "transcript.jsonl")

    if not messages and os.path.isfile(db_path):
        messages = _parse_db_fallback(db_path)
        storage_path = db_path
        notes.append("Parsed from conversations SQLite payload fallback (no transcript.jsonl present).")

    artifacts = _discover_artifacts(brain_dir)

    if not title:
        first_user = next((m.content for m in messages if m.role == "user"), "")
        title = " ".join(first_user.split())[:72] or cid

    mtime = pb_ts or 0.0
    if os.path.exists(storage_path):
        mtime = max(mtime, os.path.getmtime(storage_path))
    if not updated_at and mtime:
        updated_at = ts_to_iso(mtime)

    summary = ConversationSummary(
        source="agy",
        conversation_id=cid,
        title=title,
        workspace=None,
        created_at=created_at,
        updated_at=updated_at,
        updated_ts=mtime,
        storage_path=storage_path if os.path.exists(storage_path) else brain_dir,
        variant=variant,
    )
    return ConversationRecord(summary=summary, messages=messages, artifacts=artifacts, model=last_model, notes=notes)


def list_recent(limit: int = 15, workspace: Optional[str] = None) -> List[ConversationSummary]:
    items: List[ConversationSummary] = []
    seen = set()
    for variant, root in default_agy_roots():
        brain_root = os.path.join(root, "brain")
        if not os.path.isdir(brain_root):
            continue
        entries = []
        try:
            for cid in os.listdir(brain_root):
                if len(cid) < 32 or cid.startswith("."):
                    continue
                logs_p = os.path.join(brain_root, cid, ".system_generated", "logs", "transcript.jsonl")
                if os.path.isfile(logs_p):
                    entries.append((os.path.getmtime(logs_p), cid, logs_p))
        except OSError:
            continue

        entries.sort(reverse=True)
        for mtime, cid, logs_p in entries[: max(limit * 2, 30)]:
            if cid in seen:
                continue
            seen.add(cid)
            pbtxt_path = os.path.join(root, "annotations", f"{cid}.pbtxt")
            title, pb_ts = _read_pbtxt_meta(pbtxt_path)
            if not title:
                try:
                    with open(logs_p, "r", encoding="utf-8", errors="replace") as f:
                        for _ in range(6):
                            ln = f.readline()
                            if not ln:
                                break
                            o = json.loads(ln)
                            if o.get("source") == "USER_EXPLICIT":
                                title = " ".join(_clean_agy_user_text(o.get("content", "")).split())[:72]
                                break
                except (OSError, json.JSONDecodeError):
                    pass
            items.append(
                ConversationSummary(
                    source="agy",
                    conversation_id=cid,
                    title=title or cid,
                    workspace=None,
                    updated_at=ts_to_iso(max(mtime, pb_ts or 0.0)),
                    updated_ts=max(mtime, pb_ts or 0.0),
                    storage_path=logs_p,
                    variant=variant,
                )
            )
    if workspace:
        ws_lower = workspace.lower()
        items = [it for it in items if ws_lower in (it.title or "").lower() or ws_lower in (it.workspace or "").lower()]
    items.sort(key=lambda x: x.updated_ts, reverse=True)
    return items[:limit]


def search(query: str, limit: int = 10) -> List[ConversationSummary]:
    q = query.strip().lower()
    if not q:
        return list_recent(limit=limit)
    hits: List[ConversationSummary] = []
    seen = set()
    for variant, root in default_agy_roots():
        ann_dir = os.path.join(root, "annotations")
        if os.path.isdir(ann_dir):
            for fname in os.listdir(ann_dir):
                if not fname.endswith(".pbtxt"):
                    continue
                cid = fname[:-6]
                title, pb_ts = _read_pbtxt_meta(os.path.join(ann_dir, fname))
                if title and q in title.lower():
                    logs_p = os.path.join(root, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                    mtime = os.path.getmtime(logs_p) if os.path.isfile(logs_p) else (pb_ts or 0.0)
                    seen.add(cid)
                    hits.append(
                        ConversationSummary(
                            source="agy",
                            conversation_id=cid,
                            title=title,
                            updated_at=ts_to_iso(mtime),
                            updated_ts=mtime,
                            storage_path=logs_p if os.path.isfile(logs_p) else os.path.join(ann_dir, fname),
                            variant=variant,
                        )
                    )
        brain_root = os.path.join(root, "brain")
        if not os.path.isdir(brain_root):
            continue
        log_files = glob.glob(os.path.join(brain_root, "*", ".system_generated", "logs", "transcript.jsonl"))
        log_files.sort(key=os.path.getmtime, reverse=True)
        for lp in log_files[:200]:
            cid = lp.split(os.sep)[-4]
            if cid in seen:
                continue
            try:
                with open(lp, "r", encoding="utf-8", errors="replace") as f:
                    raw = f.read()
                if q not in raw.lower():
                    continue
            except OSError:
                continue
            seen.add(cid)
            title, _ = _read_pbtxt_meta(os.path.join(root, "annotations", f"{cid}.pbtxt"))
            mtime = os.path.getmtime(lp)
            hits.append(
                ConversationSummary(
                    source="agy",
                    conversation_id=cid,
                    title=title or cid,
                    updated_at=ts_to_iso(mtime),
                    updated_ts=mtime,
                    storage_path=lp,
                    variant=variant,
                )
            )
    hits.sort(key=lambda x: x.updated_ts, reverse=True)
    return hits[:limit]
