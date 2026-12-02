"""CLI entrypoint (`xchat` / `agent-chat`) for cross-agent conversation context reading."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import sys
from typing import List, Optional

from . import __version__
from .engine import (
    ConversationNotFoundError,
    doctor_report,
    list_recent_conversations,
    read_conversation_artifact,
    resolve_conversation,
    search_all_conversations,
)
from .mcp_server import run_stdio_server
from .models import SOURCE_LABELS, format_conversation_markdown
from .refs import extract_refs

SUBCOMMANDS = {"read", "outline", "recent", "search", "artifact", "extract", "doctor", "mcp"}


def _print_summaries(items: list, as_json: bool = False) -> None:
    if as_json:
        out = [{**asdict(s), "uri": s.uri} for s in items]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if not items:
        print("No matching conversations found.")
        return
    for idx, s in enumerate(items, start=1):
        src = SOURCE_LABELS.get(s.source, s.source)
        upd = s.updated_at or "unknown-time"
        ws = f"  [{s.workspace}]" if s.workspace else ""
        print(f"{idx:2d}. [{src}] {s.uri}  ({upd}){ws}\n    {s.title}")


def _build_read_parser(prog: str = "xchat read") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description="Read conversation context and tool execution trace from Antigravity (AGY), Codex, or Cursor.",
    )
    p.add_argument(
        "refs",
        nargs="+",
        help="One or more conversation IDs/URIs (bare UUIDs, codex://threads/<id>, agy:<id>, cursor:<id>, or codex:latest).",
    )
    p.add_argument("-s", "--source", choices=["all", "agy", "codex", "cursor"], default=None, help="Optional source hint.")
    mode_grp = p.add_mutually_exclusive_group()
    mode_grp.add_argument("--trace", action="store_true", help="Default: include intermediate commentary, tool calls, and digested tool results/errors.")
    mode_grp.add_argument("--dialogue", "--no-tools", action="store_true", help="Dialogue only: show User and final Assistant messages without tool trace.")
    mode_grp.add_argument("--outline", "--summary", action="store_true", help="Show compact turn & tool-step outline only.")
    mode_grp.add_argument("--full", "--raw", action="store_true", help="Include raw untruncated tool outputs.")
    p.add_argument("--turns", default=None, help="1-based inclusive step range, e.g. '1-10' or '15-30'.")
    p.add_argument("--tail", type=int, default=None, help="Only show the last N steps.")
    p.add_argument("--head", type=int, default=None, help="Only show the first N steps.")
    p.add_argument("--max-chars", type=int, default=36000, help="Character budget per conversation (default 36000; 0 = unlimited).")
    p.add_argument("--with-thinking", action="store_true", help="Include internal model thinking blocks when stored.")
    p.add_argument("--with-artifacts", action="store_true", help="Inline attached AGY artifact markdown files.")
    p.add_argument("--json", action="store_true", help="Emit structured JSON instead of Markdown.")
    return p


def _cmd_read(argv: List[str], force_outline: bool = False) -> int:
    parser = _build_read_parser()
    args = parser.parse_args(argv)
    if force_outline or args.outline:
        mode = "outline"
    elif args.dialogue:
        mode = "dialogue"
    elif args.full:
        mode = "full"
    else:
        mode = "trace"

    expanded_refs: List[str] = []
    for raw in args.refs:
        extracted = extract_refs(raw)
        if len(extracted) > 1:
            expanded_refs.extend(r.raw for r in extracted)
        else:
            expanded_refs.append(raw)

    json_records = []
    exit_code = 0
    for idx, r in enumerate(expanded_refs):
        try:
            rec = resolve_conversation(r, default_source=args.source)
        except (ConversationNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            exit_code = 1
            continue

        if args.json:
            json_records.append(
                rec.to_dict(
                    mode=mode,
                    turns=args.turns,
                    tail=args.tail,
                    include_thinking=args.with_thinking,
                )
            )
        else:
            if idx > 0:
                print("\n" + "=" * 80 + "\n")
            print(
                format_conversation_markdown(
                    rec,
                    mode=mode,
                    turns=args.turns,
                    tail=args.tail,
                    head=args.head,
                    max_chars=args.max_chars,
                    include_thinking=args.with_thinking,
                    include_artifacts=args.with_artifacts,
                )
            )

    if args.json:
        payload = json_records[0] if len(json_records) == 1 else json_records
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)

    if not args_list or args_list[0] in ("-h", "--help"):
        print(
            "xchat (agent-chat-bridge) v" + __version__ + "\n"
            "Cross-agent conversation & tool-trace reader for Antigravity (AGY), Codex, and Cursor.\n\n"
            "Quick Usage (defaults to full problem-solving & tool trace):\n"
            "  xchat <uuid-or-uri>                Read full execution trace (User + Commentary + Tools + Assistant)\n"
            "  xchat <uuid-or-uri> --dialogue     Read clean Q&A only (hide intermediate tools)\n"
            "  xchat outline <uuid-or-uri>        Show turn & tool-count outline\n"
            "  xchat <uuid-or-uri> --full         Read raw untruncated tool outputs\n\n"
            "Subcommands:\n"
            "  xchat read <ref...> [options]      Read trace/dialogue (--turns 1-12, --tail 8, --dialogue, --full, --json)\n"
            "  xchat outline <ref...>             Show compact turn & tool-step outline\n"
            "  xchat recent [-s agy|codex|cursor] List recent conversations across agents\n"
            "  xchat search <query> [-s ...]      Keyword search across titles and messages\n"
            "  xchat artifact <ref> [name]        List or read AGY conversation artifacts\n"
            "  xchat extract <text>               Extract all conversation IDs/URIs from text\n"
            "  xchat doctor                       Verify local stores, CLI, Skill, and MCP status\n"
            "  xchat mcp                          Start Stdio MCP server"
        )
        return 0

    if args_list[0] in ("-V", "--version"):
        print(f"agent-chat-bridge {__version__}")
        return 0

    cmd = args_list[0]
    rest = args_list[1:]

    if cmd not in SUBCOMMANDS:
        return _cmd_read(args_list)

    if cmd == "read":
        return _cmd_read(rest)

    if cmd == "outline":
        return _cmd_read(rest, force_outline=True)

    if cmd == "recent":
        p = argparse.ArgumentParser(prog="xchat recent")
        p.add_argument("-s", "--source", choices=["all", "agy", "codex", "cursor"], default="all")
        p.add_argument("-n", "--limit", type=int, default=15)
        p.add_argument("-w", "--workspace", default=None)
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        items = list_recent_conversations(source=a.source, limit=a.limit, workspace=a.workspace)
        _print_summaries(items, as_json=a.json)
        return 0

    if cmd == "search":
        p = argparse.ArgumentParser(prog="xchat search")
        p.add_argument("query", help="Keyword or phrase to search")
        p.add_argument("-s", "--source", choices=["all", "agy", "codex", "cursor"], default="all")
        p.add_argument("-n", "--limit", type=int, default=10)
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        items = search_all_conversations(query=a.query, source=a.source, limit=a.limit)
        _print_summaries(items, as_json=a.json)
        return 0

    if cmd == "artifact":
        p = argparse.ArgumentParser(prog="xchat artifact")
        p.add_argument("ref", help="Conversation ID or URI")
        p.add_argument("name", nargs="?", default=None, help="Artifact filename (omit to list)")
        p.add_argument("--max-chars", type=int, default=40000)
        p.add_argument("--json", action="store_true")
        a = p.parse_args(rest)
        try:
            res = read_conversation_artifact(a.ref, artifact_name=a.name, max_chars=a.max_chars)
        except (ConversationNotFoundError, FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if a.json or "content" not in res:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res["content"])
        return 0

    if cmd == "extract":
        text = " ".join(rest) if rest else sys.stdin.read()
        refs = extract_refs(text)
        print(
            json.dumps(
                [{"raw": r.raw, "conversation_id": r.conversation_id, "source_hint": r.source_hint} for r in refs],
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if cmd == "doctor":
        print(json.dumps(doctor_report(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "mcp":
        return run_stdio_server()

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
