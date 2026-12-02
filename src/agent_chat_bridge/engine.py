"""Unified cross-agent resolution, listing, search, artifact access, and health check engine."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from .adapters import agy, codex, cursor
from .models import ArtifactInfo, ConversationRecord, ConversationSummary
from .refs import ConversationRef, normalize_source, parse_ref

ADAPTERS = {
    "agy": agy,
    "codex": codex,
    "cursor": cursor,
}


class ConversationNotFoundError(LookupError):
    pass


def resolve_conversation(ref_input: str | ConversationRef, default_source: Optional[str] = None) -> ConversationRecord:
    ref = ref_input if isinstance(ref_input, ConversationRef) else parse_ref(ref_input, default_source=default_source)

    if ref.is_latest:
        recents = list_recent_conversations(source=ref.source_hint or "all", limit=1)
        if not recents:
            raise ConversationNotFoundError(f"No conversations found for source={ref.source_hint or 'all'!r}.")
        top = recents[0]
        rec = ADAPTERS[top.source].load_conversation(top.conversation_id)
        if not rec:
            raise ConversationNotFoundError(f"Failed to load latest conversation {top.uri}.")
        return rec

    cid = ref.conversation_id
    if ref.source_hint:
        primary = ADAPTERS[ref.source_hint].load_conversation(cid)
        if primary:
            return primary
        # Cross-platform fallback in case user mislabeled source prefix
        for alt_name, adapter in ADAPTERS.items():
            if alt_name == ref.source_hint:
                continue
            alt = adapter.load_conversation(cid)
            if alt:
                alt.notes.append(f"Source hint was '{ref.source_hint}', auto-resolved in '{alt_name}'.")
                return alt
        raise ConversationNotFoundError(
            f"Conversation {cid!r} (hint={ref.source_hint}) not found in AGY, Codex, or Cursor local stores."
        )

    # No source hint: probe smart order (UUIDv7 019*/01a* is almost always Codex)
    order = ["codex", "agy", "cursor"] if cid[:3] in ("019", "01a") else ["agy", "codex", "cursor"]
    matches: List[ConversationRecord] = []
    for src in order:
        rec = ADAPTERS[src].load_conversation(cid)
        if rec:
            matches.append(rec)
            # Full UUID match is globally unique; return immediately
            if ref.is_full_uuid:
                return rec

    if not matches:
        raise ConversationNotFoundError(
            f"Conversation {cid!r} not found in AGY, Codex, or Cursor local stores."
        )

    matches.sort(key=lambda r: r.summary.updated_ts, reverse=True)
    chosen = matches[0]
    if len(matches) > 1:
        others = ", ".join(m.summary.uri for m in matches[1:])
        chosen.notes.append(f"Prefix matched multiple sessions; also matched: {others}")
    return chosen


def list_recent_conversations(
    source: Optional[str] = "all",
    limit: int = 15,
    workspace: Optional[str] = None,
) -> List[ConversationSummary]:
    norm = normalize_source(source)
    targets = [norm] if norm else ["agy", "codex", "cursor"]
    per_source_limit = limit if norm else max(limit, 15)
    combined: List[ConversationSummary] = []
    for src in targets:
        combined.extend(ADAPTERS[src].list_recent(limit=per_source_limit, workspace=workspace))
    combined.sort(key=lambda x: x.updated_ts, reverse=True)
    return combined[:limit]


def search_all_conversations(
    query: str,
    source: Optional[str] = "all",
    limit: int = 10,
) -> List[ConversationSummary]:
    norm = normalize_source(source)
    targets = [norm] if norm else ["agy", "codex", "cursor"]
    combined: List[ConversationSummary] = []
    for src in targets:
        combined.extend(ADAPTERS[src].search(query=query, limit=limit))
    combined.sort(key=lambda x: x.updated_ts, reverse=True)
    return combined[:limit]


def read_conversation_artifact(
    ref_input: str | ConversationRef,
    artifact_name: Optional[str] = None,
    max_chars: int = 40000,
) -> Dict[str, Any]:
    rec = resolve_conversation(ref_input)
    if not rec.artifacts:
        return {
            "uri": rec.summary.uri,
            "artifacts": [],
            "message": "No attached artifacts found for this conversation.",
        }
    if not artifact_name:
        return {
            "uri": rec.summary.uri,
            "artifacts": [
                {"name": a.name, "path": a.path, "size_bytes": a.size_bytes, "updated_at": a.updated_at}
                for a in rec.artifacts
            ],
        }
    needle = artifact_name.strip().lower()
    target: Optional[ArtifactInfo] = None
    for a in rec.artifacts:
        if a.name.lower() == needle:
            target = a
            break
    if not target:
        for a in rec.artifacts:
            if needle in a.name.lower():
                target = a
                break
    if not target:
        available = ", ".join(a.name for a in rec.artifacts)
        raise FileNotFoundError(f"Artifact {artifact_name!r} not found in {rec.summary.uri}. Available: {available}")

    with open(target.path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read(max_chars + 1 if max_chars > 0 else None)
    truncated = False
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars] + f"\n\n... [truncated at {max_chars} chars; full file at {target.path}] ..."
        truncated = True
    return {
        "uri": rec.summary.uri,
        "artifact": {
            "name": target.name,
            "path": target.path,
            "size_bytes": target.size_bytes,
            "updated_at": target.updated_at,
            "truncated": truncated,
        },
        "content": text,
    }


def doctor_report() -> Dict[str, Any]:
    home = os.path.expanduser("~")
    agy_roots = agy.default_agy_roots()
    c_home = codex.codex_home()
    cur_home = cursor.cursor_home()
    vscdb = cursor.cursor_vscdb_path()

    def has_str(path: str, needle: str) -> bool:
        if not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return needle in f.read()
        except OSError:
            return False

    return {
        "stores": {
            "agy_roots": [{"variant": v, "path": p, "exists": os.path.isdir(p)} for v, p in agy_roots],
            "codex_home": {"path": c_home, "state_db": os.path.isfile(os.path.join(c_home, "state_5.sqlite"))},
            "cursor": {
                "projects_dir": os.path.isdir(os.path.join(cur_home, "projects")),
                "vscdb": os.path.isfile(vscdb),
            },
        },
        "integrations": {
            "cli_xchat": os.path.exists(os.path.join(home, ".local", "bin", "xchat")),
            "skill_shared": os.path.isfile(os.path.join(home, ".agents", "skills", "agent-chat-bridge", "SKILL.md")),
            "skill_agy": os.path.exists(os.path.join(home, ".gemini", "config", "skills", "agent-chat-bridge")),
            "skill_codex": os.path.exists(os.path.join(home, ".codex", "skills", "agent-chat-bridge")),
            "skill_cursor": os.path.exists(os.path.join(home, ".cursor", "skills", "agent-chat-bridge")),
            "mcp_agy_global": has_str(os.path.join(home, ".gemini", "config", "mcp_config.json"), "agent-chat-bridge"),
            "mcp_agy_app": has_str(os.path.join(home, ".gemini", "antigravity", "mcp_config.json"), "agent-chat-bridge"),
            "mcp_codex": has_str(os.path.join(home, ".codex", "config.toml"), "agent-chat-bridge"),
            "mcp_cursor": has_str(os.path.join(home, ".cursor", "mcp.json"), "agent-chat-bridge"),
        },
    }
