"""Universal conversation reference & URI parser across AGY, Codex, and Cursor."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import List, Optional

SOURCES = ("agy", "codex", "cursor")

SOURCE_ALIASES = {
    "agy": "agy",
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "antigravity-ide": "agy",
    "conversation": "agy",
    "gemini": "agy",
    "codex": "codex",
    "openai": "codex",
    "gpt": "codex",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "composer": "cursor",
}

UUID_FULL_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
UUID_PREFIX_RE = re.compile(
    r"\b([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){0,3}(?:-[0-9a-fA-F]{1,12})?)\b"
)

# URI form: codex://threads/<id>, conversation://<id>, agy://<id>, cursor://chats/<id>, etc.
URI_RE = re.compile(
    r"\b(codex|conversation|agy|antigravity|gemini|cursor|composer)://"
    r"(?:[a-zA-Z0-9_-]+/)*"
    r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){0,3}(?:-[0-9a-fA-F]{1,12})?|latest|last)\b",
    re.IGNORECASE,
)

# Labeled form: "agy：a1b2c3d4-...", "cursor: f47ac10b-...", "codex 01960000-...", "codex:latest"
LABELED_RE = re.compile(
    r"(?<![a-zA-Z0-9_-])(agy|antigravity|gemini|codex|cursor|composer)"
    r"\s*(?:[:：=]|/+|\s+)\s*"
    r"(?:threads/|chats/|conversations?/)?"
    r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){0,3}(?:-[0-9a-fA-F]{1,12})?|latest|last)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ConversationRef:
    raw: str
    conversation_id: str  # lowercase UUID, prefix, or "latest"
    source_hint: Optional[str] = None  # "agy" | "codex" | "cursor" | None

    @property
    def is_latest(self) -> bool:
        return self.conversation_id in ("latest", "last")

    @property
    def is_full_uuid(self) -> bool:
        return bool(UUID_FULL_RE.fullmatch(self.conversation_id))


def normalize_source(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    key = name.strip().lower()
    if key == "all":
        return None
    return SOURCE_ALIASES.get(key)


def canonical_uri(source: str, conversation_id: str) -> str:
    if source == "codex":
        return f"codex://threads/{conversation_id}"
    if source == "agy":
        return f"conversation://{conversation_id}"
    if source == "cursor":
        return f"cursor://chats/{conversation_id}"
    return f"{source}://{conversation_id}"


def parse_ref(raw: str, default_source: Optional[str] = None) -> ConversationRef:
    """Parse a single user-supplied reference string, URI, labeled ID, file path, or bare UUID."""
    text = (raw or "").strip().strip("<>\"'`")
    hint = normalize_source(default_source)

    if not text:
        raise ValueError("Empty conversation reference")

    if text.lower() in ("latest", "last"):
        return ConversationRef(raw=raw, conversation_id="latest", source_hint=hint)

    # Check filesystem paths first
    lower = text.lower()
    if "/.codex/" in lower:
        hint = hint or "codex"
    elif "/.gemini/antigravity" in lower:
        hint = hint or "agy"
    elif "/.cursor/" in lower or "/application support/cursor/" in lower:
        hint = hint or "cursor"

    # 1. Explicit URI (e.g. codex://threads/01960000-..., conversation://a1b2c3d4-...)
    m_uri = URI_RE.search(text)
    if m_uri:
        src = normalize_source(m_uri.group(1)) or hint
        cid = m_uri.group(2).lower()
        if cid == "last":
            cid = "latest"
        return ConversationRef(raw=raw, conversation_id=cid, source_hint=src)

    # 2. Explicit label (e.g. "agy：a1b2c3d4-...", "cursor: f47ac10b-...", "codex:latest")
    m_lbl = LABELED_RE.search(text)
    if m_lbl:
        src = normalize_source(m_lbl.group(1)) or hint
        cid = m_lbl.group(2).lower()
        if cid == "last":
            cid = "latest"
        return ConversationRef(raw=raw, conversation_id=cid, source_hint=src)

    # 3. Full UUID anywhere in string
    m_uuid = UUID_FULL_RE.search(text)
    if m_uuid:
        return ConversationRef(raw=raw, conversation_id=m_uuid.group(1).lower(), source_hint=hint)

    # 4. Short UUID prefix (8+ hex chars)
    m_pfx = UUID_PREFIX_RE.search(text)
    if m_pfx and len(m_pfx.group(1).replace("-", "")) >= 8:
        return ConversationRef(raw=raw, conversation_id=m_pfx.group(1).lower(), source_hint=hint)

    raise ValueError(
        f"Unrecognized conversation reference: {raw!r}. "
        "Expected e.g. codex://threads/<uuid>, agy:<uuid>, cursor:<uuid>, conversation://<uuid>, or <uuid>."
    )


def extract_refs(text: str) -> List[ConversationRef]:
    """Extract all conversation references (URIs, labeled IDs, or bare UUIDs) from free-form text."""
    if not text:
        return []

    found: List[tuple[int, int, ConversationRef]] = []
    occupied: List[tuple[int, int]] = []

    def overlaps(s: int, e: int) -> bool:
        return any(not (e <= os_ or s >= oe) for os_, oe in occupied)

    for regex in (URI_RE, LABELED_RE):
        for m in regex.finditer(text):
            s, e = m.span()
            if overlaps(s, e):
                continue
            src = normalize_source(m.group(1))
            cid = m.group(2).lower()
            if cid == "last":
                cid = "latest"
            occupied.append((s, e))
            found.append((s, e, ConversationRef(raw=m.group(0), conversation_id=cid, source_hint=src)))

    for m in UUID_FULL_RE.finditer(text):
        s, e = m.span()
        if overlaps(s, e):
            continue
        occupied.append((s, e))
        found.append((s, e, ConversationRef(raw=m.group(0), conversation_id=m.group(1).lower(), source_hint=None)))

    found.sort(key=lambda item: item[0])
    # Deduplicate while preserving first seen source_hint
    deduped: List[ConversationRef] = []
    seen = set()
    for _, _, ref in found:
        key = (ref.source_hint, ref.conversation_id)
        if key in seen:
            continue
        # Also skip bare UUID if already captured with a source_hint
        if ref.source_hint is None and any(r.conversation_id == ref.conversation_id for r in deduped):
            continue
        seen.add(key)
        deduped.append(ref)
    return deduped
