# Changelog

All notable changes to LLMx and its official extensions are documented here.

## v0.1.0

### Core App & Daemon
- Native macOS GPUI desktop app (`~14 MB` bundle) + standalone static Linux `musl` CLI/daemon (`x86_64` & `aarch64`).
- Unified sessions across **This Mac**, **SSH hosts** (reused `ControlMaster` + remote `tmux`), and **sandboxes** (AWS, Boat, Sail, Docker, Kubernetes, OrbStack, or custom CLI connectors).
- Split panes, clickable file/URL links (including wrapped paths and OSC 8), native diff/file tabs, and image paste into local and remote terminals.
- Durable cross-host swarm mailbox (`llmx tell`, `llmx inbox`, `llmx mail send --inject` with automatic idle delivery).
- Homebrew distribution (`generalcontext/tap/llmx` and `generalcontext/tap/llmx-cli`) and verified auto-updates (`llmx update`).

### Extension Interface & Official Extensions
- Out-of-process JSON stdin/stdout extension contract (`extension.json` + declarative panels, documents, forms, and chat views) with scrubbed environments.
- **Bots (`extensions/bots`):** Persistent local and remote chat bots with project binding, durable `MEMORY.md`, inline model/agent switcher, harness icons, live tool-step streaming, usage tracking, pinned standalone bots, and image paste (`⌘V`) / drag-and-drop / file attachments.
- **Files (`extensions/file-explorer`):** Local & remote project tree, fast search, external path inspection, and clickable terminal file tabs.
- **Git Changes (`extensions/git-changes`):** Stage/unstage files and inspect unified diffs in workspace tabs.
- **GitHub PRs (`extensions/github-prs`):** Browse pull requests and CI checks for the active repository.
