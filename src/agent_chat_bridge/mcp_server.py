"""Zero-dependency Stdio MCP Server for Cross-Agent Conversation Reading."""

from __future__ import annotations

import json
import sys
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

from . import __version__
from .engine import (
    ConversationNotFoundError,
    list_recent_conversations,
    read_conversation_artifact,
    resolve_conversation,
    search_all_conversations,
)
from .models import SOURCE_LABELS, format_conversation_markdown
from .refs import extract_refs

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "read_conversation",
        "description": (
            "Read local conversation context AND full tool-execution trace across Antigravity (AGY), Codex, and Cursor. "
            "Works with BARE UUIDs (e.g. 'f47ac10b-58cc-4372-a567-0e02b2c3d479' with NO tag/prefix needed — auto-detects Cursor/AGY/Codex!), "
            "multiple UUIDs in one string, URIs (codex://threads/<id>, conversation://<id>, cursor://chats/<id>), "
            "prefixed IDs (agy:<id>, cursor:<id>), or 'codex:latest'/'agy:latest'/'cursor:latest'. "
            "Default mode 'trace' includes user inputs, intermediate reasoning/commentary, every tool call & file edit, and digested tool results/errors so you can audit problem-solving logic and spot mistakes."
        ),
        "annotations": {
            "title": "Read Cross-Agent Conversation & Tool Trace",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {
                    "type": "string",
                    "description": "Conversation ID(s) or URI(s), e.g. bare UUID 'f47ac10b-58cc-4372-a567-0e02b2c3d479', 'codex://threads/...', or 'codex:latest'.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["trace", "dialogue", "outline", "full"],
                    "default": "trace",
                    "description": "'trace' (default: full chain including intermediate commentary, tool calls, file edits, and digested tool outputs/errors), 'dialogue' (User/Assistant Q&A only), 'outline' (compact turn & tool summary), or 'full' (untruncated raw tool outputs).",
                },
                "turns": {
                    "type": "string",
                    "description": "Optional 1-based inclusive step range, e.g. '1-10' or '15-30'.",
                },
                "tail": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional: only return the last N steps.",
                },
                "max_chars": {
                    "type": "integer",
                    "default": 36000,
                    "description": "Character budget (default 36000; pass 0 for unlimited).",
                },
                "include_artifacts": {
                    "type": "boolean",
                    "default": False,
                    "description": "Inline attached AGY artifact markdown files if present.",
                },
            },
            "required": ["ref"],
        },
    },
    {
        "name": "list_recent_conversations",
        "description": "List most recently updated local conversations across Antigravity (AGY), Codex, and Cursor.",
        "annotations": {
            "title": "List Recent Conversations",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "enum": ["all", "agy", "codex", "cursor"],
                    "default": "all",
                    "description": "Filter by platform ('all', 'agy', 'codex', or 'cursor').",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 15,
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional substring filter on workspace path or conversation title.",
                },
            },
        },
    },
    {
        "name": "search_conversations",
        "description": "Search local Antigravity (AGY), Codex, and Cursor conversations by keyword in title or message text.",
        "annotations": {
            "title": "Search Cross-Agent Conversations",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword or phrase to search for.",
                },
                "source": {
                    "type": "string",
                    "enum": ["all", "agy", "codex", "cursor"],
                    "default": "all",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                    "default": 10,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_conversation_artifact",
        "description": "List or read attached artifact files (e.g. implementation_plan.md, walkthrough.md, reports) from an Antigravity (AGY) conversation.",
        "annotations": {
            "title": "Read Conversation Artifact",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {
                    "type": "string",
                    "description": "Conversation ID or URI.",
                },
                "artifact_name": {
                    "type": "string",
                    "description": "Artifact filename (omit to list available artifacts).",
                },
                "max_chars": {
                    "type": "integer",
                    "default": 40000,
                },
            },
            "required": ["ref"],
        },
    },
]


def _format_summary_table(items: list) -> str:
    if not items:
        return "No matching conversations found."
    lines = ["| # | Source | Updated | URI | Workspace | Title |", "|---|---|---|---|---|---|"]
    for idx, s in enumerate(items, start=1):
        src = SOURCE_LABELS.get(s.source, s.source)
        upd = s.updated_at or "-"
        ws = s.workspace or "-"
        title = (s.title or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {idx} | {src} | `{upd}` | `{s.uri}` | `{ws}` | {title} |")
    return "\n".join(lines)


def _handle_tool_call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if name == "read_conversation":
            raw_ref = str(args.get("ref") or "")
            extracted = extract_refs(raw_ref)
            target_refs = [r.raw for r in extracted] if len(extracted) > 1 else [raw_ref]
            per_budget = int(args.get("max_chars", 36000))
            if per_budget > 0 and len(target_refs) > 1:
                per_budget = max(6000, per_budget // len(target_refs))

            blocks: List[str] = []
            for single_ref in target_refs:
                rec = resolve_conversation(single_ref)
                blocks.append(
                    format_conversation_markdown(
                        rec,
                        mode=str(args.get("mode") or "trace"),
                        turns=args.get("turns"),
                        tail=args.get("tail"),
                        max_chars=per_budget,
                        include_artifacts=bool(args.get("include_artifacts", False)),
                    )
                )
            return {"content": [{"type": "text", "text": ("\n\n" + "=" * 80 + "\n\n").join(blocks)}]}

        if name == "list_recent_conversations":
            items = list_recent_conversations(
                source=str(args.get("source") or "all"),
                limit=int(args.get("limit", 15)),
                workspace=args.get("workspace"),
            )
            return {"content": [{"type": "text", "text": _format_summary_table(items)}]}

        if name == "search_conversations":
            items = search_all_conversations(
                query=str(args.get("query") or ""),
                source=str(args.get("source") or "all"),
                limit=int(args.get("limit", 10)),
            )
            return {"content": [{"type": "text", "text": _format_summary_table(items)}]}

        if name == "read_conversation_artifact":
            res = read_conversation_artifact(
                ref_input=str(args.get("ref") or ""),
                artifact_name=args.get("artifact_name"),
                max_chars=int(args.get("max_chars", 40000)),
            )
            if "content" in res:
                meta = res["artifact"]
                txt = f"# Artifact `{meta['name']}` ({res['uri']})\n- Path: `{meta['path']}`\n\n{res['content']}"
            else:
                txt = json.dumps(res, ensure_ascii=False, indent=2)
            return {"content": [{"type": "text", "text": txt}]}

        return {"isError": True, "content": [{"type": "text", "text": f"Unknown tool: {name}"}]}
    except (ConversationNotFoundError, FileNotFoundError, ValueError) as exc:
        return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    except Exception as exc:
        return {"isError": True, "content": [{"type": "text", "text": f"Internal error in {name}: {exc}"}]}


def handle_rpc_message(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = msg.get("method")
    req_id = msg.get("id")

    if req_id is None:
        return None

    params = msg.get("params") or {}

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "")
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[1]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agent-chat-bridge", "version": __version__},
                "instructions": (
                    "Whenever the user pastes a bare 36-char UUID (e.g. f47ac10b-58cc-4372-a567-0e02b2c3d479 without any agy/codex/cursor tag) "
                    "or a conversation URI (codex://threads/<id>, conversation://<id>, cursor://chats/<id>), "
                    "call read_conversation (default mode='trace' preserves intermediate commentary and tool calls/results for auditing)."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}

    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") or {}
        result = _handle_tool_call(tname, targs)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    if method in ("resources/list",):
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method in ("prompts/list",):
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_next_rpc(stream: BinaryIO) -> Tuple[Optional[Dict[str, Any]], str]:
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8", errors="replace")), "lsp"
        return json.loads(stripped.decode("utf-8", errors="replace")), "ndjson"


def _write_rpc(stream: BinaryIO, payload: Dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header)
        stream.write(encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def run_stdio_server() -> int:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_next_rpc(stdin)
        except json.JSONDecodeError:
            continue
        except KeyboardInterrupt:
            return 0
        if msg is None:
            return 0
        if isinstance(msg, list):
            responses = [r for item in msg if isinstance(item, dict) for r in [handle_rpc_message(item)] if r is not None]
            if responses:
                _write_rpc(stdout, responses, framing)  # type: ignore[arg-type]
        elif isinstance(msg, dict):
            resp = handle_rpc_message(msg)
            if resp is not None:
                _write_rpc(stdout, resp, framing)
