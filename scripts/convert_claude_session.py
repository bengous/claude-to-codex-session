#!/usr/bin/env python3
"""Import a Claude Code JSONL transcript as a local Codex session.

The script does not replay tools. It preserves Claude tool calls/results as
textual Codex assistant messages and updates Codex's local discovery metadata.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


NOISE_TYPES = {
    "last-prompt",
    "mode",
    "permission-mode",
    "bridge-session",
    "queue-operation",
    "file-history-snapshot",
    "attachment",
}

UI_CLAUDE_COMMANDS = {"/copy", "/status", "/rename"}

COUNT_KEYS = (
    "tool_call",
    "tool_result",
    "away_summary",
    "response_item",
    "filtered_local_command",
    "filtered_local_command_caveat",
    "filtered_local_command_stdout",
    "filtered_system_reminder",
    "filtered_command_ui",
    "filtered_no_response",
    "normalized_claude_command",
    "normalized_skill_context",
    "normalized_task_notification",
)


@dataclass
class ConversionResult:
    reused: bool
    thread_id: str
    session_path: str | None
    source_path: str
    original_source_path: str | None
    content_sha256: str
    title: str
    last_source_timestamp: str | None
    counts: dict[str, int]
    backups: list[str]
    warnings: list[str]


def json_dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def json_pretty(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True)


def text_from(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json_pretty(value)


def initial_counts() -> dict[str, int]:
    return {key: 0 for key in COUNT_KEYS}


def bump(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def one_line(value: str, limit: int = 700) -> str:
    text = " ".join(value.strip().split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def tag_text(value: str, tag: str) -> str | None:
    match = re.search(rf"<{re.escape(tag)}>\s*(.*?)\s*</{re.escape(tag)}>", value, re.DOTALL)
    return match.group(1).strip() if match else None


def uuid7() -> str:
    # RFC 9562 UUIDv7 shape: 48-bit unix ms, version 7, variant 10,
    # remaining random bits. Good enough for Codex's time-sorted IDs.
    ms = int(time.time() * 1000)
    rand = random.getrandbits(74)
    value = (
        (ms << 80)
        | (0x7 << 76)
        | ((rand >> 62) << 64)
        | (0b10 << 62)
        | (rand & ((1 << 62) - 1))
    )
    return str(uuid.UUID(int=value))


def parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_text(command: list[str], cwd: Path | None = None) -> str | None:
    try:
        return subprocess.check_output(command, cwd=str(cwd) if cwd else None, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def current_git(cwd: Path) -> dict[str, str]:
    values = {
        "commit_hash": run_text(["git", "rev-parse", "HEAD"], cwd),
        "branch": run_text(["git", "branch", "--show-current"], cwd),
        "repository_url": run_text(["git", "config", "--get", "remote.origin.url"], cwd),
    }
    return {k: v for k, v in values.items() if v}


def detect_cli_version() -> str:
    raw = run_text(["codex", "--version"])
    if not raw:
        return ""
    return raw.split()[-1]


def backup_file(path: Path, stamp: str, warnings: list[str]) -> str | None:
    if not path.exists():
        warnings.append(f"no backup created for missing file: {path}")
        return None
    backup = path.with_name(path.name + f".bak-{stamp}")
    shutil.copy2(path, backup)
    return str(backup)


def backup_sqlite(path: Path, stamp: str, warnings: list[str]) -> str | None:
    if not path.exists():
        warnings.append(f"sqlite state not present, skipping thread table update: {path}")
        return None
    backup = path.with_name(path.name + f".bak-{stamp}")
    src = sqlite3.connect(str(path))
    dst = sqlite3.connect(str(backup))
    src.backup(dst)
    dst.close()
    src.close()
    return str(backup)


def load_import_records(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not path.exists():
        return {"records": []}, []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("records"), list):
        return data, data["records"]
    if isinstance(data, list):
        wrapper = {"records": data}
        return wrapper, data
    raise ValueError(f"unsupported imports registry shape: {path}")


def save_import_records(path: Path, wrapper: dict[str, Any], records: list[dict[str, Any]]) -> None:
    wrapper["records"] = records
    path.write_text(json.dumps(wrapper, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def find_session_path(home: Path, thread_id: str) -> str | None:
    sessions = home / "sessions"
    if not sessions.exists():
        return None
    matches = sorted(sessions.rglob(f"*{thread_id}.jsonl"))
    return str(matches[-1]) if matches else None


def claude_project_dir_name(cwd: Path) -> str:
    # Claude Code stores per-project transcripts under a cwd-derived directory.
    # For example /home/me/project becomes -home-me-project.
    return str(cwd).replace(os.sep, "-")


def find_claude_session(session_id: str, cwd: Path, projects_dir: Path) -> Path:
    preferred = projects_dir / claude_project_dir_name(cwd) / f"{session_id}.jsonl"
    if preferred.exists():
        return preferred.resolve()

    matches = sorted({match.resolve() for match in projects_dir.rglob(f"{session_id}.jsonl")})
    if not matches:
        raise FileNotFoundError(f"Claude session not found under {projects_dir}: {session_id}.jsonl")
    if len(matches) == 1:
        return matches[0]
    formatted = "\n".join(f"- {match}" for match in matches)
    raise ValueError(f"multiple Claude sessions match {session_id}; pass the JSONL path explicitly:\n{formatted}")


def copy_claude_session_source(
    original: Path,
    cwd: Path,
    session_id: str,
    copy_source_to: str | None,
    overwrite_copy: bool,
    warnings: list[str],
) -> Path:
    target = Path(copy_source_to).expanduser() if copy_source_to else cwd / f"claude-session-{session_id}.jsonl"
    if not target.is_absolute():
        target = cwd / target
    target = target.resolve()

    original_sha = sha256_file(original)
    if target.exists():
        target_sha = sha256_file(target)
        if target_sha == original_sha:
            warnings.append(f"reusing existing Claude session copy: {target}")
            return target
        if not overwrite_copy:
            raise FileExistsError(
                f"refusing to overwrite existing different session copy: {target}; "
                "pass --overwrite-copy or choose --copy-source-to"
            )

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(original, target)
    warnings.append(f"copied Claude session source to: {target}")
    return target


def resolve_import_source(args: argparse.Namespace, cwd: Path, warnings: list[str]) -> tuple[Path, Path | None, str | None]:
    if args.source and args.claude_session_id:
        raise ValueError("provide either a source JSONL path or --claude-session-id, not both")
    if args.source:
        return Path(args.source).expanduser().resolve(), None, None
    if not args.claude_session_id:
        raise ValueError("provide a Claude JSONL source path or --claude-session-id")

    projects_dir = Path(args.claude_projects_dir).expanduser().resolve()
    original = find_claude_session(args.claude_session_id, cwd, projects_dir)
    target = Path(args.copy_source_to).expanduser() if args.copy_source_to else cwd / f"claude-session-{args.claude_session_id}.jsonl"
    if not target.is_absolute():
        target = cwd / target
    target = target.resolve()

    # Dry runs must stay read-only. Parse the original file, but show where the
    # real import would place the working copy.
    if args.dry_run:
        warnings.append(f"dry run only; would copy Claude session source to: {target}")
        return original, original, str(target)

    copied = copy_claude_session_source(
        original,
        cwd,
        args.claude_session_id,
        args.copy_source_to,
        args.overwrite_copy,
        warnings,
    )
    return copied, original, str(copied)


def tool_call_text(block: dict[str, Any]) -> str:
    name = block.get("name", "unknown")
    inp = block.get("input") or {}
    lines = [f"[external_agent_tool_call: {name}]"]
    if isinstance(inp, dict):
        if inp.get("description"):
            lines.append(f"description: {inp['description']}")
        if inp.get("command"):
            lines.append(f"command: {inp['command']}")
        if inp.get("file_path"):
            lines.append(f"file_path: {inp['file_path']}")
        rest = {k: v for k, v in inp.items() if k not in {"description", "command", "file_path"}}
        if rest:
            lines.extend(["input:", json_pretty(rest)])
    else:
        lines.extend(["input:", json_pretty(inp)])
    lines.append("[/external_agent_tool_call]")
    return "\n".join(lines)


def tool_result_text(entry: dict[str, Any], block: Any) -> str:
    lines = ["[external_agent_tool_result]"]
    if entry.get("toolUseResult") is not None:
        lines.append(json_pretty(entry["toolUseResult"]))
    elif isinstance(block, dict):
        payload = {k: block.get(k) for k in ("tool_use_id", "content", "is_error") if k in block}
        lines.append(json_pretty(payload))
    else:
        lines.append(text_from(block))
    lines.append("[/external_agent_tool_result]")
    return "\n".join(lines)


def normalize_claude_command(text: str, counts: dict[str, int]) -> str | None:
    name = tag_text(text, "command-name") or tag_text(text, "command-message") or ""
    args = tag_text(text, "command-args") or ""
    if not name:
        return text
    if name in UI_CLAUDE_COMMANDS:
        bump(counts, "filtered_command_ui")
        return None
    bump(counts, "normalized_claude_command")
    command = f"{name} {args}".strip()
    return f"[external_claude_command]\n{command}\n[/external_claude_command]"


def skill_purpose(body: str) -> str:
    match = re.search(r"^## Purpose\s+(.*?)(?=^##\s+|\Z)", body, re.DOTALL | re.MULTILINE)
    if match:
        return one_line(match.group(1))

    without_base = re.sub(r"^Base directory for this skill:.*?(?:\n\s*\n|$)", "", body, count=1, flags=re.DOTALL)
    before_args = without_base.split("ARGUMENTS:", 1)[0]
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", before_args) if part.strip()]
    for paragraph in paragraphs:
        if paragraph.startswith("#"):
            continue
        return one_line(paragraph)
    return ""


def normalize_skill_context(text: str, counts: dict[str, int]) -> str:
    base_dir = re.search(r"Base directory for this skill:\s*(\S+)", text)
    name = Path(base_dir.group(1)).name if base_dir else "unknown"
    args = text.split("ARGUMENTS:", 1)[1].strip() if "ARGUMENTS:" in text else ""
    purpose = skill_purpose(text)

    lines = [f"[external_agent_skill_context: {name}]"]
    if purpose:
        lines.append(f"purpose: {purpose}")
    if args:
        lines.extend(["args:", args])
    lines.append("[/external_agent_skill_context]")
    bump(counts, "normalized_skill_context")
    return "\n".join(lines)


def normalize_task_notification(text: str, counts: dict[str, int]) -> str:
    summary = tag_text(text, "summary") or "subagent completed"
    result = tag_text(text, "result") or ""
    label_match = re.search(r'Agent\s+"([^"]+)"', summary)
    label = label_match.group(1) if label_match else one_line(summary, 100)

    lines = [f"[external_agent_subagent_result: {label}]", f"summary: {one_line(summary)}"]
    if result:
        lines.extend(["result:", result.strip()])
    lines.append("[/external_agent_subagent_result]")
    bump(counts, "normalized_task_notification")
    return "\n".join(lines)


def normalize_plain_text(role: str, text: str, counts: dict[str, int]) -> str | None:
    stripped = text.strip()
    if not stripped:
        return None

    # Claude local-command records are UI state, not conversation context.
    if stripped == "No response requested." and role == "assistant":
        bump(counts, "filtered_no_response")
        return None
    if "<local-command-caveat>" in stripped:
        bump(counts, "filtered_local_command_caveat")
        return None
    if "<system-reminder>" in stripped:
        bump(counts, "filtered_system_reminder")
        return None
    if "<local-command-stdout>" in stripped and (
        "Copied to clipboard" in stripped or "Settings dialog dismissed" in stripped
    ):
        bump(counts, "filtered_local_command_stdout")
        return None

    if "<command-name>" in stripped or "<command-message>" in stripped:
        return normalize_claude_command(stripped, counts)
    if "Base directory for this skill:" in stripped:
        return normalize_skill_context(stripped, counts)
    if "<task-notification>" in stripped:
        return normalize_task_notification(stripped, counts)
    return text


def append_plain_payload(payloads: list[tuple[str, str]], role: str, text: str, counts: dict[str, int]) -> None:
    normalized = normalize_plain_text(role, text, counts)
    if normalized:
        if normalized.startswith("[external_agent_skill_context:") or normalized.startswith(
            "[external_agent_subagent_result:"
        ):
            role = "assistant"
        payloads.append((role, normalized))


def extract_payloads(entry: dict[str, Any], counts: dict[str, int]) -> list[tuple[str, str]]:
    typ = entry.get("type")
    payloads: list[tuple[str, str]] = []

    if typ == "attachment":
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and isinstance(attachment.get("prompt"), str):
            prompt = attachment["prompt"]
            if "<task-notification>" in prompt:
                append_plain_payload(payloads, "assistant", prompt, counts)
        return payloads

    if typ in NOISE_TYPES or typ == "ai-title":
        return payloads

    if typ == "system":
        subtype = entry.get("subtype")
        if subtype == "away_summary" and entry.get("content"):
            bump(counts, "away_summary")
            payloads.append(
                (
                    "assistant",
                    f"[external_agent_summary]\n{entry['content']}\n[/external_agent_summary]",
                )
            )
        elif subtype == "local_command":
            bump(counts, "filtered_local_command")
        return payloads

    msg = entry.get("message")
    if not isinstance(msg, dict):
        return payloads

    content = msg.get("content")
    if typ == "user":
        if isinstance(content, str):
            append_plain_payload(payloads, "user", content, counts)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    bump(counts, "tool_result")
                    payloads.append(("assistant", tool_result_text(entry, block)))
                elif isinstance(block, dict) and block.get("type") == "text":
                    append_plain_payload(payloads, "user", block.get("text") or "", counts)
                else:
                    append_plain_payload(payloads, "user", text_from(block), counts)
        return payloads

    if typ == "assistant":
        if isinstance(content, str) and content:
            append_plain_payload(payloads, "assistant", content, counts)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    append_plain_payload(payloads, "assistant", text_from(block), counts)
                    continue
                block_type = block.get("type")
                if block_type == "text" and block.get("text"):
                    append_plain_payload(payloads, "assistant", block["text"], counts)
                elif block_type == "tool_use":
                    bump(counts, "tool_call")
                    payloads.append(("assistant", tool_call_text(block)))
                elif block_type == "thinking" and block.get("thinking"):
                    payloads.append(
                        (
                            "assistant",
                            f"[external_agent_thinking]\n{block['thinking']}\n[/external_agent_thinking]",
                        )
                    )
        return payloads

    return payloads


def first_user_text(entries: list[dict[str, Any]]) -> str:
    for entry in entries:
        if entry.get("type") != "user":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content[:4000]
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    continue
                parts.append(text_from(block))
            if parts:
                return "\n".join(parts)[:4000]
    return ""


def choose_title(entries: list[dict[str, Any]], fallback: str) -> str:
    title = fallback
    for entry in entries:
        if entry.get("type") == "ai-title" and entry.get("aiTitle"):
            title = str(entry["aiTitle"])
    return title


def load_entries(source: Path) -> list[dict[str, Any]]:
    entries = []
    with source.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSONL at {source}:{line_no}: {exc}") from exc
    return entries


def write_session(
    entries: list[dict[str, Any]],
    session_path: Path,
    thread_id: str,
    cwd: Path,
    cli_version: str,
    git: dict[str, str],
) -> tuple[str | None, dict[str, int]]:
    counts = initial_counts()
    now_utc = datetime.now(timezone.utc)
    meta_ts = now_utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    lines: list[dict[str, Any]] = [
        {
            "timestamp": meta_ts,
            "type": "session_meta",
            "payload": {
                "id": thread_id,
                "timestamp": meta_ts,
                "cwd": str(cwd),
                "originator": "codex-tui",
                "cli_version": cli_version,
                "source": "cli",
                "thread_source": "user",
                "model_provider": "openai",
                "git": git,
            },
        }
    ]

    turn = 0
    last_ts: str | None = meta_ts
    for entry in entries:
        if entry.get("timestamp"):
            last_ts = str(entry["timestamp"])
        ts = str(entry.get("timestamp") or last_ts or meta_ts)
        for role, body in extract_payloads(entry, counts):
            turn += 1
            turn_id = f"external-import-turn-{turn}"
            lines.append(
                {
                    "timestamp": ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "task_started",
                        "turn_id": turn_id,
                        "started_at": int(time.time()),
                        "model_context_window": None,
                        "collaboration_mode_kind": "default",
                    },
                }
            )
            lines.append(
                {
                    "timestamp": ts,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": role,
                        "content": [
                            {
                                "type": "input_text" if role == "user" else "output_text",
                                "text": body,
                            }
                        ],
                    },
                }
            )
            bump(counts, "response_item")
            lines.append(
                {
                    "timestamp": ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "user_message" if role == "user" else "agent_message",
                        "message": body,
                    },
                }
            )
            lines.append(
                {
                    "timestamp": ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": turn_id,
                        "last_agent_message": body if role == "assistant" else None,
                    },
                }
            )

    session_path.parent.mkdir(parents=True, exist_ok=True)
    with session_path.open("w", encoding="utf-8") as f:
        for line in lines:
            f.write(json_dump(line) + "\n")
    return last_ts, counts


def append_session_index(path: Path, thread_id: str, title: str, updated_at: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json_dump({"id": thread_id, "thread_name": title, "updated_at": updated_at or ""}) + "\n")


def upsert_thread_sqlite(
    state_path: Path,
    thread_id: str,
    session_path: Path,
    cwd: Path,
    title: str,
    cli_version: str,
    git: dict[str, str],
    first_user: str,
) -> bool:
    if not state_path.exists():
        return False
    now = int(time.time())
    values = {
        "id": thread_id,
        "rollout_path": str(session_path),
        "created_at": now,
        "updated_at": now,
        "source": "cli",
        "model_provider": "openai",
        "cwd": str(cwd),
        "title": title,
        "sandbox_policy": json.dumps({"type": "disabled"}, separators=(",", ":")),
        "approval_mode": "never",
        "tokens_used": 0,
        "has_user_event": 1,
        "archived": 0,
        "git_sha": git.get("commit_hash"),
        "git_branch": git.get("branch"),
        "git_origin_url": git.get("repository_url"),
        "cli_version": cli_version,
        # Keep metadata concise. The full first user message remains preserved
        # in the rollout; storing it here can make Codex auto-retitle imports
        # with a huge prompt after fork/resume.
        "first_user_message": title,
        "created_at_ms": now * 1000,
        "updated_at_ms": now * 1000,
        "thread_source": "user",
        "preview": f"Imported Claude session: {title}",
    }
    conn = sqlite3.connect(str(state_path))
    try:
        columns = [row[1] for row in conn.execute("pragma table_info(threads)").fetchall()]
        if not columns:
            return False
        insert_cols = [col for col in columns if col in values]
        placeholders = ",".join("?" for _ in insert_cols)
        assignments = ",".join(f"{col}=excluded.{col}" for col in insert_cols if col != "id")
        sql = (
            f"insert into threads ({','.join(insert_cols)}) values ({placeholders}) "
            f"on conflict(id) do update set {assignments}"
        )
        conn.execute(sql, [values[col] for col in insert_cols])
        conn.commit()
        return True
    finally:
        conn.close()


def validate_counts(counts: dict[str, int], min_tool_events: int, require_away_summary: bool) -> None:
    if min_tool_events:
        if counts["tool_call"] < min_tool_events or counts["tool_result"] < min_tool_events:
            raise ValueError(
                "imported tool marker count below requirement: "
                f"tool_call={counts['tool_call']} tool_result={counts['tool_result']} min={min_tool_events}"
            )
    if require_away_summary and counts["away_summary"] < 1:
        raise ValueError("no away_summary imported")


def convert(args: argparse.Namespace) -> ConversionResult:
    home = Path(args.codex_home).expanduser().resolve() if args.codex_home else codex_home()
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    warnings: list[str] = []
    backups: list[str] = []
    source, original_source, planned_copy_path = resolve_import_source(args, cwd, warnings)

    if not source.exists():
        raise FileNotFoundError(source)
    actual_sha = sha256_file(source)
    if args.expected_sha and actual_sha != args.expected_sha:
        raise ValueError(f"sha256 mismatch: expected {args.expected_sha}, got {actual_sha}")

    imports_path = home / "external_agent_session_imports.json"
    imports_wrapper, records = load_import_records(imports_path)
    existing = [
        record
        for record in records
        if record.get("source_path") == str(source) and record.get("content_sha256") == actual_sha
    ]
    if existing and not args.force_new:
        thread_id = str(existing[-1]["imported_thread_id"])
        session_path_text = find_session_path(home, thread_id)
        if args.repair_existing and not args.dry_run:
            if not session_path_text:
                raise ValueError(f"existing import has no session JSONL under {home / 'sessions'}: {thread_id}")
            entries = load_entries(source)
            title = args.title or choose_title(entries, "Claude session import")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            for backup in (
                backup_file(home / "session_index.jsonl", stamp, warnings),
                backup_sqlite(home / "state_5.sqlite", stamp, warnings),
            ):
                if backup:
                    backups.append(backup)
            index_path = home / "session_index.jsonl"
            index_has_id = index_path.exists() and any(
                line.strip() and json.loads(line).get("id") == thread_id
                for line in index_path.read_text(encoding="utf-8").splitlines()
            )
            if not index_has_id:
                append_session_index(index_path, thread_id, title, None)
            upsert_thread_sqlite(
                home / "state_5.sqlite",
                thread_id,
                Path(session_path_text),
                cwd,
                title,
                args.cli_version or detect_cli_version(),
                current_git(cwd) if args.include_git else {},
                first_user_text(entries),
            )
            warnings.append("existing import repaired")
        return ConversionResult(
            reused=True,
            thread_id=thread_id,
            session_path=session_path_text,
            source_path=str(source),
            original_source_path=str(original_source) if original_source else None,
            content_sha256=actual_sha,
            title=args.title or "",
            last_source_timestamp=None,
            counts={},
            backups=backups,
            warnings=warnings or ["existing import reused; pass --force-new to create another session"],
        )

    entries = load_entries(source)
    title = args.title or choose_title(entries, "Claude session import")
    first_user = first_user_text(entries)

    now_local = datetime.now().astimezone()
    now_utc = datetime.now(timezone.utc)
    thread_id = uuid7()
    session_path = (
        home
        / "sessions"
        / now_local.strftime("%Y")
        / now_local.strftime("%m")
        / now_local.strftime("%d")
        / f"rollout-{now_local.strftime('%Y-%m-%dT%H-%M-%S')}-{thread_id}.jsonl"
    )

    cli_version = args.cli_version or detect_cli_version()
    git = current_git(cwd) if args.include_git else {}
    if args.dry_run:
        counts = initial_counts()
        last_ts = None
        for entry in entries:
            if entry.get("timestamp"):
                last_ts = str(entry["timestamp"])
            counts["response_item"] += len(extract_payloads(entry, counts))
        validate_counts(counts, args.min_tool_events, args.require_away_summary)
        return ConversionResult(
            reused=False,
            thread_id=thread_id,
            session_path=str(session_path),
            source_path=planned_copy_path or str(source),
            original_source_path=str(original_source) if original_source else None,
            content_sha256=actual_sha,
            title=title,
            last_source_timestamp=last_ts,
            counts=counts,
            backups=[],
            warnings=warnings + ["dry run only; no files written"],
        )

    stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    for backup in (
        backup_file(home / "session_index.jsonl", stamp, warnings),
        backup_file(imports_path, stamp, warnings),
        backup_sqlite(home / "state_5.sqlite", stamp, warnings),
    ):
        if backup:
            backups.append(backup)

    last_ts, counts = write_session(entries, session_path, thread_id, cwd, cli_version, git)
    validate_counts(counts, args.min_tool_events, args.require_away_summary)

    append_session_index(home / "session_index.jsonl", thread_id, title, last_ts)
    records.append(
        {
            "source_path": str(source),
            "content_sha256": actual_sha,
            "imported_thread_id": thread_id,
            "imported_at": int(time.time()),
        }
    )
    save_import_records(imports_path, imports_wrapper, records)

    if not upsert_thread_sqlite(home / "state_5.sqlite", thread_id, session_path, cwd, title, cli_version, git, first_user):
        warnings.append("sqlite thread metadata was not updated; codex fork may not discover the session")

    return ConversionResult(
        reused=False,
        thread_id=thread_id,
        session_path=str(session_path),
        source_path=str(source),
        original_source_path=str(original_source) if original_source else None,
        content_sha256=actual_sha,
        title=title,
        last_source_timestamp=last_ts,
        counts=counts,
        backups=backups,
        warnings=warnings,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", help="Claude Code JSONL transcript copy to import")
    parser.add_argument("--claude-session-id", help="Claude Code Session ID from /status; finds and copies the JSONL automatically")
    parser.add_argument("--claude-projects-dir", default=str(Path.home() / ".claude" / "projects"), help="Claude projects directory; defaults to ~/.claude/projects")
    parser.add_argument("--copy-source-to", help="Destination for an automatically copied Claude JSONL; defaults to ./claude-session-<id>.jsonl")
    parser.add_argument("--overwrite-copy", action="store_true", help="Overwrite an existing different destination copy when using --claude-session-id")
    parser.add_argument("--codex-home", help="Codex home directory; defaults to CODEX_HOME or ~/.codex")
    parser.add_argument("--cwd", help="Working directory to store in Codex metadata; defaults to current directory")
    parser.add_argument("--title", help="Override imported thread title")
    parser.add_argument("--expected-sha", help="Expected SHA-256 of the source JSONL")
    parser.add_argument("--cli-version", help="Override Codex CLI version in session metadata")
    parser.add_argument("--min-tool-events", type=int, default=0, help="Require at least this many tool calls and results")
    parser.add_argument("--require-away-summary", action="store_true", help="Fail if no away_summary is imported")
    parser.add_argument("--force-new", action="store_true", help="Create a new import even if source_path + SHA already exists")
    parser.add_argument("--repair-existing", action="store_true", help="When a matching import already exists, repair session_index/state_5.sqlite metadata instead of creating a duplicate")
    parser.add_argument("--dry-run", action="store_true", help="Parse and count without writing")
    parser.add_argument("--no-git", dest="include_git", action="store_false", help="Do not include git metadata")
    parser.set_defaults(include_git=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = convert(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "ok": True,
                "reused": result.reused,
                "id": result.thread_id,
                "session_path": result.session_path,
                "source_path": result.source_path,
                "original_source_path": result.original_source_path,
                "content_sha256": result.content_sha256,
                "title": result.title,
                "last_source_timestamp": result.last_source_timestamp,
                "counts": result.counts,
                "backups": result.backups,
                "warnings": result.warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
