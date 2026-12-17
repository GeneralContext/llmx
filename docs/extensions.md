# Building LLMx Extensions

LLMx keeps its native core small and fast while supporting **out-of-process extensions** in any language (Python, TypeScript, Go, Rust, Bash). Extensions activate lazily, never block the UI thread, and communicate over a minimal JSON stdin/stdout contract.

Formal JSON Schemas live in [`schemas/`](../schemas/):
- [`schemas/extension-manifest.schema.json`](../schemas/extension-manifest.schema.json) — `extension.json`
- [`schemas/extension-view.schema.json`](../schemas/extension-view.schema.json) — declarative stdout JSON (`ExtensionPanelView`)

---

## 1. Directory Layout

Each extension lives in `~/.llmx/extensions/<id>/`:

```text
my-extension/
├── extension.json   # Static manifest (read off the UI thread; zero idle cost)
└── run.py           # Executable entrypoint (or any binary/script)
```

> **Note:** Persistent user data should be stored under `$LLMX_EXT_DATA_DIR` (`~/.llmx/data/<id>/`), never inside `~/.llmx/extensions/<id>/`, so extension upgrades never overwrite user state.

---

## 2. Manifest (`extension.json`)

```json
{
  "id": "my-extension",
  "name": "My Extension",
  "description": "One-line summary shown in Extensions settings",
  "version": "0.1.0",
  "icon": "puzzle",
  "panel": {
    "title": "My Panel",
    "slot": "right_drawer",
    "mode": "native",
    "entrypoint": "run.py",
    "refresh_on_session_change": true
  },
  "commands": [
    {
      "id": "refresh",
      "title": "My Extension: Refresh",
      "description": "Re-render the panel"
    }
  ],
  "config": [
    {
      "key": "limit",
      "type": "int",
      "default": "50",
      "min": 1,
      "max": 500,
      "description": "Maximum rows to display"
    }
  ]
}
```

### Key manifest fields
- **`id`**: `^[a-z0-9][a-z0-9_-]{0,63}$` — matches the directory name and CLI command (`llmx <id>`).
- **`icon`**: `"puzzle"`, `"git"`, `"files"`, `"pull_request"`, `"terminal"`, `"list"`, `"bot"`, `"bot_plus"`, `"search"`, `"refresh"`.
- **`entrypoint`** *(optional)*: Top-level executable for headless CLI-only plugins (`llmx <id> [args...]`).
- **`panel`** *(optional)*:
  - `slot`: `"right_drawer"` (default, toggled via `⌘I`) or `"sidebar"` (top-level left nav tab alongside `Projects` and `Hosts`).
  - `mode`: `"native"` (declarative JSON on stdout) or `"terminal"` (interactive TUI command hosted inside an embedded PTY scoped to the active `(target, cwd)`).
  - `entrypoint` *(for `native`)*: Relative path inside the extension directory. `.py` files run via `python3 <entrypoint>`; all other entrypoints execute directly (`chmod +x`).
  - `command` *(for `terminal`)*: Interactive shell command to launch inside the embedded PTY.
- **`project_actions`** *(optional)*: Context-menu items injected into sidebar project rows (see [`extensions/bots/extension.json`](../extensions/bots/extension.json)).
- **`config`** *(optional)*: Typed config params (`bool`, `int`, `string`, `enum`) exposed via `llmx config set ext.<id>.<key> <value>` and passed to your entrypoint under `ctx["config"]`.

---

## 3. Execution Contract (Input)

When LLMx invokes a native extension, it writes a single JSON object to **stdin**:

```json
{
  "schema_version": 1,
  "extension_id": "my-extension",
  "action_id": "refresh",
  "target_id": "hst_local",
  "target_name": "This Mac",
  "target_kind": "local",
  "cwd": "/Users/dev/my-repo",
  "session_id": "ses_01...",
  "params": "{\"foo\":\"bar\"}",
  "args": [],
  "llmx_bin": "/Applications/LLMx.app/Contents/MacOS/llmx",
  "ext_dir": "/Users/dev/.llmx/extensions/my-extension",
  "config": {
    "limit": 50
  }
}
```

### Environment & Sandbox Boundary
LLMx clears the daemon environment (`env_clear()`) before spawning your extension and forwards only a minimal non-secret allowlist (`HOME`, `USER`, `LOGNAME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`, `SHELL`, `TERM`, `PATH`) plus:

- `LLMX_BIN` — path to the active `llmx` CLI binary
- `LLMX_HOME` — active LLMx state directory (`~/.llmx`)
- `LLMX_EXT_ID` — extension identifier
- `LLMX_EXT_DIR` — extension installation directory
- `LLMX_EXT_DATA_DIR` — persistent per-extension data directory (`~/.llmx/data/<id>`)
- `LLMX_TARGET_ID`, `LLMX_TARGET_KIND`, `LLMX_CWD`, and optional `LLMX_SESSION_ID`

> Ambient provider tokens (`ANTHROPIC_*`, `OPENAI_*`, `AWS_*`, `GITHUB_TOKEN`, etc.) are intentionally scrubbed. To execute commands on remote SSH or sandbox targets, invoke `llmx --json host exec <target_id> --cwd <cwd> -- <script>`.

### Limits
- **Timeout:** 12s default (`--timeout-ms` clamped to `1s..30s`). Long-running work (like bot agent turns) should detach a background worker and poll via `ExtensionChatView.poll_action_id` (see [`extensions/bots/run.py`](../extensions/bots/run.py)).
- **Output cap:** 1 MiB stdout, 64 KiB stderr.

---

## 4. Declarative UI Output (`ExtensionPanelView`)

Write a single JSON object to **stdout** and exit `0`:

```json
{
  "title": "My Panel",
  "subtitle": "my-repo",
  "header_actions": [
    {
      "label": "Refresh",
      "icon": "refresh",
      "action": { "type": "run", "action_id": "refresh" }
    }
  ],
  "blocks": [
    {
      "type": "key_values",
      "items": [{ "label": "Status", "value": "Ready", "tone": "success" }]
    },
    {
      "type": "section",
      "title": "Items",
      "badge": "1",
      "items": [
        {
          "id": "item-1",
          "title": "README.md",
          "subtitle": "Click to open",
          "icon": "file",
          "on_click": {
            "type": "open_document",
            "key": "readme",
            "title": "README.md",
            "content": "# Hello from my extension\n",
            "line_numbers": true
          }
        }
      ]
    }
  ]
}
```

### Supported Blocks (`blocks`)
- `key_values` — compact metadata grid
- `section` — list or collapsible tree of interactive rows (`ExtensionListItem`, supporting `indent`, `chevron`, `icon`, `avatar_path`, `agent_cli`, `badge`, `dot_tone`, `pinned`, `drag_text`, `on_click`, inline `actions`)
- `code` — monospace code/diff preview (`diff`, `line_numbers`)
- `notice` — callout banner (`info`, `success`, `warning`, `error`)

### Supported Actions (`ExtensionAction`)
- `run` — re-invoke your entrypoint with `action_id` and optional JSON `params`
- `open_url` — open an `http://` or `https://` URL in the default browser
- `copy_text` — copy plain text to clipboard
- `send_to_terminal` — insert sanitized text into the active terminal (`submit: true` presses Enter)
- `open_document` — open a full-width file or unified diff tab in the workspace
- `select_session` — focus an existing `ses_*` terminal session
- `pick_file` — open a native file chooser and pass the chosen path in `args[0]`
- `prompt_form` — open a centered modal form (`text`, `multiline`, `select`, `file`, `target`, `agent`, `project` fields) and merge submitted values into `params`

### Full-Screen Chat Views (`open_chat`)
Any extension can return `"open_chat": { ... }` to mount LLMx's native conversational UI in the main workspace—complete with Markdown & table rendering, collapsible tool-step summaries, live polling (`poll_action_id`), inline composer picker (`composer_picker_label` + `composer_picker_actions`), and image paste (`⌘V`) / drag-and-drop / file attachments (delivered in `ctx["args"]`). See [`extensions/bots/run.py`](../extensions/bots/run.py) for a full working example.

---

## 5. Developing & Testing Locally

```sh
# Install from a local directory (copies into ~/.llmx/extensions/<id>)
llmx ext install ./extensions/my-extension

# List installed extensions
llmx ext ls

# Run directly from the CLI and inspect raw JSON output
llmx --json ext run my-extension refresh

# Remove
llmx ext rm my-extension
```
