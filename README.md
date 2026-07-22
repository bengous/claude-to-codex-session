# claude-to-codex-session

> [!IMPORTANT]
> This project is archived. [Codex CLI 0.145.0](https://github.com/openai/codex/releases/tag/rust-v0.145.0) added native Claude Code session migration through `/import`; use it instead. This repository remains available as historical reference.

Import a Claude Code JSONL transcript into local Codex session history without replaying tools.

The converter preserves Claude messages, tool calls, tool results, slash-command context, and away summaries as textual Codex `response_item` entries. It also updates Codex discovery metadata so the imported thread can be found by `codex resume` and `codex fork`.

## Install

Clone this repository as a Codex skill:

```bash
git clone https://github.com/bengous/claude-to-codex-session.git \
  ~/.codex/skills/claude-to-codex-session
```

Optional CLI wrapper:

```bash
ln -sf ~/.codex/skills/claude-to-codex-session/bin/claude-to-codex-session \
  ~/.local/bin/claude-to-codex-session
```

## Usage

Dry run first:

```bash
claude-to-codex-session \
  --claude-session-id "<claude-session-id>" \
  --title "<Claude session name>" \
  --cwd "$PWD" \
  --dry-run \
  --force-new
```

Import:

```bash
claude-to-codex-session \
  --claude-session-id "<claude-session-id>" \
  --title "<Claude session name>" \
  --cwd "$PWD"
```

Or use an explicit copied JSONL:

```bash
python scripts/convert_claude_session.py /path/to/claude-session.jsonl --cwd "$PWD" --dry-run
```

## Safety

- Does not replay imported tool calls.
- Creates backups before mutating Codex state files.
- Keeps Claude tool calls and results as text markers.
- Avoids reading original `~/.claude/projects` transcripts when you pass an explicit copied source file.

## Validate

```bash
jq -c . <session_path> >/dev/null
rg '<new-id>' ~/.codex/session_index.jsonl ~/.codex/external_agent_session_imports.json
sqlite3 ~/.codex/state_5.sqlite "select id, title, rollout_path from threads where id='<new-id>';"
```

Use `codex fork <id>` rather than `codex resume <id>` when you want proof that imported context survives without mutating the imported thread.

## License

MIT
