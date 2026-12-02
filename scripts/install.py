#!/usr/bin/env python3
"""Portable installer & uninstaller for agent-chat-bridge across AGY, Codex, and Cursor."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
XCHAT_BIN = os.path.join(REPO_ROOT, "bin", "xchat")
BUNDLED_SKILL_DIR = os.path.join(REPO_ROOT, "skills", "agent-chat-bridge")
HOME = os.path.expanduser("~")


def detect_python_bin() -> str:
    for candidate in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", shutil.which("python3"), sys.executable):
        if candidate and os.path.exists(candidate):
            return candidate
    return sys.executable


def build_default_path() -> str:
    local_bin = os.path.join(HOME, ".local", "bin")
    parts = [local_bin, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return os.pathsep.join(parts)


def ensure_symlink(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.islink(dst) or os.path.exists(dst):
        if os.path.realpath(dst) == os.path.realpath(src):
            return
        if os.path.islink(dst):
            os.unlink(dst)
        else:
            raise RuntimeError(f"Refusing to overwrite existing non-symlink path: {dst}")
    os.symlink(src, dst)


def remove_symlink_if_ours(dst: str, target_prefix: str) -> bool:
    if os.path.islink(dst) and os.path.realpath(dst).startswith(os.path.realpath(target_prefix)):
        os.unlink(dst)
        return True
    return False


def ensure_json_mcp(config_path: str, python_bin: str, env_path: str) -> bool:
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    if os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        data = json.loads(raw) if raw else {}
    else:
        data = {}

    servers = data.setdefault("mcpServers", {})
    desired = {
        "command": python_bin,
        "args": [XCHAT_BIN, "mcp"],
        "env": {"PATH": env_path},
    }
    if servers.get("agent-chat-bridge") == desired:
        return False
    servers["agent-chat-bridge"] = desired
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return True


def remove_json_mcp(config_path: str) -> bool:
    if not os.path.isfile(config_path):
        return False
    with open(config_path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    if not raw:
        return False
    data = json.loads(raw)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "agent-chat-bridge" not in servers:
        return False
    del servers["agent-chat-bridge"]
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return True


def ensure_codex_toml_mcp(toml_path: str, python_bin: str, env_path: str) -> bool:
    os.makedirs(os.path.dirname(toml_path), exist_ok=True)
    content = ""
    if os.path.isfile(toml_path):
        with open(toml_path, "r", encoding="utf-8") as f:
            content = f.read()
    if "[mcp_servers.agent-chat-bridge]" in content:
        return False
    snippet = (
        "\n[mcp_servers.agent-chat-bridge]\n"
        f'command = "{python_bin}"\n'
        f'args = ["{XCHAT_BIN}", "mcp"]\n\n'
        "[mcp_servers.agent-chat-bridge.env]\n"
        f'PATH = "{env_path}"\n'
    )
    with open(toml_path, "w", encoding="utf-8") as f:
        f.write((content.rstrip() + "\n" if content.strip() else "") + snippet)
    return True


def remove_codex_toml_mcp(toml_path: str) -> bool:
    if not os.path.isfile(toml_path):
        return False
    with open(toml_path, "r", encoding="utf-8") as f:
        content = f.read()
    cleaned = re.sub(
        r"\n*\[mcp_servers\.agent-chat-bridge\]\n(?:[^\[]*\n)*?(?:\[mcp_servers\.agent-chat-bridge\.env\]\n(?:[^\[]*\n)*?)?",
        "\n",
        content,
    )
    if cleaned == content:
        return False
    with open(toml_path, "w", encoding="utf-8") as f:
        f.write(cleaned.lstrip("\n"))
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall agent-chat-bridge CLI, Skills, and MCP servers.")
    parser.add_argument("--client", choices=["all", "agy", "codex", "cursor"], default="all")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed symlinks and MCP entries.")
    parser.add_argument("--check", action="store_true", help="Only run health check (`xchat doctor`).")
    args = parser.parse_args()

    sys.path.insert(0, os.path.join(REPO_ROOT, "src"))
    from agent_chat_bridge.engine import doctor_report  # noqa: E402

    if args.check:
        print(json.dumps(doctor_report(), ensure_ascii=False, indent=2))
        return 0

    clients = {"agy", "codex", "cursor"} if args.client == "all" else {args.client}
    shared_skill_dst = os.path.join(HOME, ".agents", "skills", "agent-chat-bridge")

    if args.uninstall:
        remove_symlink_if_ours(os.path.join(HOME, ".local", "bin", "xchat"), REPO_ROOT)
        remove_symlink_if_ours(os.path.join(HOME, ".local", "bin", "agent-chat"), REPO_ROOT)
        for p in (
            os.path.join(HOME, ".gemini", "config", "skills", "agent-chat-bridge"),
            os.path.join(HOME, ".codex", "skills", "agent-chat-bridge"),
            os.path.join(HOME, ".cursor", "skills", "agent-chat-bridge"),
            shared_skill_dst,
        ):
            remove_symlink_if_ours(p, REPO_ROOT)
        if "agy" in clients:
            remove_json_mcp(os.path.join(HOME, ".gemini", "config", "mcp_config.json"))
        if "cursor" in clients:
            remove_json_mcp(os.path.join(HOME, ".cursor", "mcp.json"))
        if "codex" in clients:
            remove_codex_toml_mcp(os.path.join(HOME, ".codex", "config.toml"))
        print(json.dumps(doctor_report(), ensure_ascii=False, indent=2))
        return 0

    os.chmod(XCHAT_BIN, 0o755)
    ensure_symlink(XCHAT_BIN, os.path.join(HOME, ".local", "bin", "xchat"))
    ensure_symlink(XCHAT_BIN, os.path.join(HOME, ".local", "bin", "agent-chat"))

    skill_src = shared_skill_dst if (os.path.isdir(shared_skill_dst) and not os.path.islink(shared_skill_dst)) else BUNDLED_SKILL_DIR
    if not os.path.exists(shared_skill_dst):
        ensure_symlink(BUNDLED_SKILL_DIR, shared_skill_dst)

    if "agy" in clients:
        ensure_symlink(skill_src, os.path.join(HOME, ".gemini", "config", "skills", "agent-chat-bridge"))
    if "codex" in clients:
        ensure_symlink(skill_src, os.path.join(HOME, ".codex", "skills", "agent-chat-bridge"))
    if "cursor" in clients:
        ensure_symlink(skill_src, os.path.join(HOME, ".cursor", "skills", "agent-chat-bridge"))

    python_bin = detect_python_bin()
    env_path = build_default_path()

    if "agy" in clients:
        ensure_json_mcp(os.path.join(HOME, ".gemini", "config", "mcp_config.json"), python_bin, env_path)
    if "cursor" in clients:
        ensure_json_mcp(os.path.join(HOME, ".cursor", "mcp.json"), python_bin, env_path)
    if "codex" in clients:
        ensure_codex_toml_mcp(os.path.join(HOME, ".codex", "config.toml"), python_bin, env_path)

    print(json.dumps(doctor_report(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
