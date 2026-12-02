"""Hermetic unit and protocol tests for agent-chat-bridge (zero external/machine dependencies)."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from agent_chat_bridge.engine import (  # noqa: E402
    list_recent_conversations,
    read_conversation_artifact,
    resolve_conversation,
    search_all_conversations,
)
from agent_chat_bridge.mcp_server import _read_next_rpc, _write_rpc, handle_rpc_message  # noqa: E402
from agent_chat_bridge.models import format_conversation_markdown  # noqa: E402
from agent_chat_bridge.refs import extract_refs, parse_ref  # noqa: E402

CODEX_ID = "01960000-0000-7000-8000-000000000001"
AGY_ID = "a1b2c3d4-e5f6-4789-abcd-ef0123456789"
CURSOR_ID = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
CURSOR_LIVE_ID = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"


class HermeticStoresMixin(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = self._tmp.name
        self.agy_root = os.path.join(root, "agy")
        self.codex_root = os.path.join(root, "codex")
        self.cursor_root = os.path.join(root, "cursor")
        self.vscdb_path = os.path.join(root, "state.vscdb")

        self._setup_agy_fixture()
        self._setup_codex_fixture()
        self._setup_cursor_fixture()

        self._env_backup = {k: os.environ.get(k) for k in ("AGY_DATA_ROOTS", "CODEX_HOME", "CURSOR_HOME", "CURSOR_VSCDB_PATH")}
        os.environ["AGY_DATA_ROOTS"] = self.agy_root
        os.environ["CODEX_HOME"] = self.codex_root
        os.environ["CURSOR_HOME"] = self.cursor_root
        os.environ["CURSOR_VSCDB_PATH"] = self.vscdb_path

    def tearDown(self) -> None:
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _setup_agy_fixture(self) -> None:
        ann_dir = os.path.join(self.agy_root, "annotations")
        brain_dir = os.path.join(self.agy_root, "brain", AGY_ID)
        logs_dir = os.path.join(brain_dir, ".system_generated", "logs")
        os.makedirs(ann_dir)
        os.makedirs(logs_dir)

        # Octal UTF-8 escaped title: "测试架构设计"
        with open(os.path.join(ann_dir, f"{AGY_ID}.pbtxt"), "w", encoding="utf-8") as f:
            f.write('title:"\\346\\265\\213\\350\\257\\225\\346\\236\\266\\346\\236\\204\\350\\256\\276\\350\\256\\241" last_user_view_time:{seconds:1796000100}')

        with open(os.path.join(brain_dir, "implementation_plan.md"), "w", encoding="utf-8") as f:
            f.write("# Implementation Plan\n\n- Verify token refresh edge cases.\n")

        full_steps = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-01T10:00:00Z",
                "content": "<USER_REQUEST>\n排查登录模块 401 死循环\n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-01T10:00:05Z",
                "model": "gemini-4",
                "content": "先运行鉴权单元测试确认复现栈。",
                "tool_calls": [
                    {"name": "update_focus", "args": {"focus": "Running auth tests"}},
                    {"name": "run_command", "args": {"CommandLine": "pytest tests/test_auth.py", "toolSummary": "Run auth tests"}},
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-01T10:00:05Z",
                "content": "Created At: 2026-12-01T10:00:05Z\nCompleted At: 2026-12-01T10:00:06Z\nOK",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-01T10:00:07Z",
                "content": "Created At: 2026-12-01T10:00:06Z\nCompleted At: 2026-12-01T10:00:07Z\nCommand exited with code 1.\nTraceback (most recent call last):\n  File \"auth.py\", line 42\nAssertionError: refresh token expired",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-01T10:00:12Z",
                "model": "gemini-4",
                "content": "定位到根因：`auth.py:42` 在刷新令牌过期时未清空旧重试队列。",
            },
        ]
        with open(os.path.join(logs_dir, "transcript.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps(full_steps[0]) + "\n")
        with open(os.path.join(logs_dir, "transcript_full.jsonl"), "w", encoding="utf-8") as f:
            for st in full_steps:
                f.write(json.dumps(st, ensure_ascii=False) + "\n")

    def _setup_codex_fixture(self) -> None:
        sess_dir = os.path.join(self.codex_root, "sessions", "2026", "12", "01")
        arch_dir = os.path.join(self.codex_root, "archived_sessions")
        os.makedirs(sess_dir)
        os.makedirs(arch_dir)

        rollout_p = os.path.join(sess_dir, f"rollout-2026-12-01T10-00-00-{CODEX_ID}.jsonl")
        events = [
            {"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta", "payload": {"id": CODEX_ID, "cwd": "/workspace/api", "model": "gpt-6"}},
            {"timestamp": "2026-12-01T10:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\ndo not leak this system prompt"}]}},
            {"timestamp": "2026-12-01T10:00:02Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "重构缓存失效逻辑并跑测试"}]}}},
            {"timestamp": "2026-12-01T10:00:04Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "phase": "commentary", "content": [{"type": "Text", "text": "先给 cache.py 打补丁再验证。"}]}}},
            {"timestamp": "2026-12-01T10:00:06Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "FileChange", "changes": {"/workspace/api/cache.py": {"type": "update", "unified_diff": "@@ -1,2 +1,2 @@\n-ttl = 0\n+ttl = 300"}}}}},
            {"timestamp": "2026-12-01T10:00:08Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CommandExecution", "command": ["/bin/zsh", "-lc", "pytest -q"], "exit_code": 0, "aggregated_output": "4 passed in 0.12s"}}},
            {"timestamp": "2026-12-01T10:00:10Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "phase": "final_answer", "content": [{"type": "Text", "text": "缓存 TTL 已调整为 300s，4 项单测全部通过。"}]}}},
        ]
        with open(rollout_p, "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")

        db_p = os.path.join(self.codex_root, "state_5.sqlite")
        conn = sqlite3.connect(db_p)
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER, "
            "cwd TEXT, title TEXT, name TEXT, model TEXT, reasoning_effort TEXT, archived INTEGER, first_user_message TEXT)"
        )
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (CODEX_ID, rollout_p, 1796000000, 1796000200, "/workspace/api", "重构缓存失效逻辑", None, "gpt-6", "high", 0, "重构缓存失效逻辑"),
        )
        conn.commit()
        conn.close()

    def _setup_cursor_fixture(self) -> None:
        tdir = os.path.join(self.cursor_root, "projects", "workspace-frontend", "agent-transcripts", CURSOR_ID)
        os.makedirs(tdir)
        entries = [
            {"role": "user", "message": {"content": [{"type": "text", "text": "<timestamp>Dec 1, 2026</timestamp>\n<user_query>\n检查按钮组件样式错位\n</user_query>"}]}},
            {"role": "assistant", "message": {"content": [{"type": "text", "text": "先读取 Button.tsx。"}, {"type": "tool_use", "name": "Read", "input": {"path": "src/Button.tsx", "limit": 50}}]}},
            {"role": "assistant", "message": {"content": [{"type": "text", "text": "`Button.tsx` 缺少 `items-center`，补齐即可对齐图标与文字。"}]}},
        ]
        with open(os.path.join(tdir, f"{CURSOR_ID}.jsonl"), "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")

        conn = sqlite3.connect(self.vscdb_path)
        conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"composerData:{CURSOR_ID}", json.dumps({"composerId": CURSOR_ID, "name": "Button alignment fix", "modelConfig": {"modelName": "claude-sonnet"}})),
        )
        # Live Ask-mode tab only in state.vscdb without .jsonl
        conn.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"composerData:{CURSOR_LIVE_ID}", json.dumps({"composerId": CURSOR_LIVE_ID, "name": "Live VSCDB Session", "fullConversationHeadersOnly": []})),
        )
        conn.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"bubbleId:{CURSOR_LIVE_ID}:b1", json.dumps({"type": 1, "text": "<user_query>解释下虚拟列表原理</user_query>"})),
        )
        conn.execute(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            (f"bubbleId:{CURSOR_LIVE_ID}:b2", json.dumps({"type": 2, "text": "只渲染可视窗口内的 DOM 节点。"})),
        )
        conn.commit()
        conn.close()


class TestReferenceParsing(unittest.TestCase):
    def test_all_reference_formats(self) -> None:
        self.assertEqual(parse_ref(f"codex://threads/{CODEX_ID}").source_hint, "codex")
        self.assertEqual(parse_ref(f"agy：{AGY_ID}").source_hint, "agy")
        self.assertEqual(parse_ref(f"cursor：{CURSOR_ID}").source_hint, "cursor")
        self.assertEqual(parse_ref(f"conversation://{AGY_ID}").source_hint, "agy")

        bare = parse_ref(CURSOR_ID)
        self.assertIsNone(bare.source_hint)
        self.assertTrue(bare.is_full_uuid)
        self.assertTrue(parse_ref("codex:latest").is_latest)

    def test_extract_multiple_bare_and_prefixed_ids(self) -> None:
        raw = f"{CURSOR_ID}。{AGY_ID} 以及 codex://threads/{CODEX_ID}"
        refs = extract_refs(raw)
        self.assertEqual([r.conversation_id for r in refs], [CURSOR_ID, AGY_ID, CODEX_ID])


class TestCrossAgentBridge(HermeticStoresMixin):
    def test_tagless_bare_uuids_and_full_tool_trace(self) -> None:
        for expected_src, cid in (("codex", CODEX_ID), ("agy", AGY_ID), ("cursor", CURSOR_ID)):
            rec = resolve_conversation(cid)
            self.assertEqual(rec.summary.source, expected_src)
            self.assertEqual(rec.summary.conversation_id, cid)

            md_trace = format_conversation_markdown(rec)
            self.assertIn("🔧 Tool Call", md_trace)
            self.assertNotIn("do not leak this system prompt", md_trace)

            md_dlg = format_conversation_markdown(rec, mode="dialogue")
            self.assertNotIn("🔧 Tool Call", md_dlg)

        # Verify AGY error highlighting & octal title & artifact discovery
        agy_rec = resolve_conversation(AGY_ID)
        self.assertEqual(agy_rec.summary.title, "测试架构设计")
        agy_md = format_conversation_markdown(agy_rec)
        self.assertIn("⚠️", agy_md)
        self.assertIn("AssertionError: refresh token expired", agy_md)

        art = read_conversation_artifact(AGY_ID, "implementation_plan.md")
        self.assertIn("Verify token refresh", art["content"])

        # Verify outline error radar
        outline_md = format_conversation_markdown(agy_rec, mode="outline")
        self.assertIn("⚠️ 1 errors", outline_md)

    def test_cursor_vscdb_live_bubbles_fallback(self) -> None:
        rec = resolve_conversation(CURSOR_LIVE_ID)
        self.assertEqual(rec.summary.source, "cursor")
        self.assertEqual(rec.summary.variant, "vscdb-composer")
        msgs = rec.select_messages()
        self.assertEqual([(m.role, m.content) for m in msgs], [("user", "解释下虚拟列表原理"), ("assistant", "只渲染可视窗口内的 DOM 节点。")])

    def test_codex_zst_compressed_archive(self) -> None:
        zstd_bin = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
        has_py_zstd = False
        try:
            from compression import zstd as _  # type: ignore # noqa: F401
            has_py_zstd = True
        except Exception:
            pass
        if not has_py_zstd and not os.path.exists(zstd_bin or ""):
            self.skipTest("Neither Python 3.14 compression.zstd nor zstd binary available")

        arch_id = "01960000-0000-7000-8000-000000000099"
        raw_jsonl = os.path.join(self.codex_root, "archived_sessions", f"rollout-2026-06-01-{arch_id}.jsonl")
        payload = {
            "timestamp": "2026-06-01T00:00:00Z",
            "type": "event_msg",
            "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "归档压缩测试"}]}},
        }
        raw_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        zst_path = raw_jsonl + ".zst"
        if has_py_zstd:
            from compression import zstd as std_zstd  # type: ignore

            with std_zstd.open(zst_path, "wb") as zf:
                zf.write(raw_bytes)
        else:
            with open(zst_path, "wb") as zf:
                subprocess.run([zstd_bin, "-q", "-c"], input=raw_bytes, stdout=zf, check=True)

        rec = resolve_conversation(arch_id)
        self.assertEqual(rec.summary.source, "codex")
        self.assertEqual(rec.summary.variant, "archived")
        self.assertIn("归档压缩测试", format_conversation_markdown(rec))

    def test_recent_search_and_mcp_multi_uuid(self) -> None:
        recents = list_recent_conversations(source="all", limit=10)
        self.assertEqual({r.source for r in recents}, {"agy", "codex", "cursor"})

        hits = search_all_conversations("缓存", source="all")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].conversation_id, CODEX_ID)

        # Multi-UUID bare string via MCP tools/call
        resp = handle_rpc_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "read_conversation", "arguments": {"ref": f"{CURSOR_ID}。{CODEX_ID}", "mode": "outline"}},
            }
        )
        assert resp is not None
        txt = resp["result"]["content"][0]["text"]
        self.assertIn("Button alignment fix", txt)
        self.assertIn("重构缓存失效逻辑", txt)

        # LSP Content-Length framing roundtrip
        buf = io.BytesIO()
        _write_rpc(buf, {"jsonrpc": "2.0", "id": 11, "method": "ping"}, "lsp")
        buf.seek(0)
        msg, mode = _read_next_rpc(buf)
        self.assertEqual(mode, "lsp")
        assert msg is not None
        self.assertEqual(msg["id"], 11)


if __name__ == "__main__":
    unittest.main()
