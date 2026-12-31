# <img src="assets/llmx.svg" width="44" height="44" align="absmiddle" alt=""> LLMx

**LLMx** is a fast, minimalist native **Agentic Swarm Development Environment (ASDE)** for running coding agents and real terminals across This Mac, SSH hosts, and sandboxes.

Website & downloads: **[llmx.dev](https://llmx.dev)**

---

## Install

### macOS (Homebrew — recommended)

```sh
brew install --cask generalcontext/tap/llmx
```

Or install the standalone headless CLI/daemon only (macOS & Linux):

```sh
brew install generalcontext/tap/llmx-cli
```

### Direct installer (macOS & static Linux `musl`)

```sh
curl -fsSL https://llmx.dev/install | sh
```

---

## What lives in this repository

Like VS Code's extension API and Claude Code's public hub, this repository is the public home for **LLMx's open-source extension ecosystem, schemas, skills, and community feedback**:

| Path | Description |
| --- | --- |
| [`docs/extensions.md`](docs/extensions.md) | Developer guide for building out-of-process LLMx extensions in any language |
| [`schemas/`](schemas/) | Formal JSON Schemas for `extension.json` manifests and declarative native views |
| [`extensions/`](extensions/) | Official open-source reference extensions (`bots`, `file-explorer`, `git-changes`, `github-prs`) |
| [`skills/llmx/SKILL.md`](skills/llmx/SKILL.md) | Built-in CLI & swarm coordination guide for coding agents |
| [Issues](https://github.com/GeneralContext/llmx/issues) | Bug reports, feature requests, and extension submissions |
| [Discussions](https://github.com/GeneralContext/llmx/discussions) | Questions, workflows, and extension showcase |

### Build an extension in 5 minutes

LLMx extensions run **out-of-process** over a minimal JSON stdin/stdout contract—write them in Python, TypeScript, Go, Rust, or Bash with zero native ABI coupling:

1. Create a directory with `extension.json` + an executable entrypoint (see [`docs/extensions.md`](docs/extensions.md) or [`extensions/git-changes`](extensions/git-changes/)).
2. Install locally:
   ```sh
   llmx ext install ./my-extension
   ```
3. Run or test directly from the CLI:
   ```sh
   llmx ext run my-extension
   ```

---

## Feedback & Bug Reports

- **Found a bug?** [Open a Bug Report](https://github.com/GeneralContext/llmx/issues/new?template=bug_report.yml)
- **Want a feature or agent harness?** [Open a Feature Request](https://github.com/GeneralContext/llmx/issues/new?template=feature_request.yml)
- **Built an extension?** [Submit it or open a PR](https://github.com/GeneralContext/llmx/issues/new?template=extension_submission.yml)
- **Security issue?** See [`SECURITY.md`](SECURITY.md)

---

## Licensing

The extension interface, JSON schemas, documentation, agent skills, and official extensions in this repository are open-source under the [MIT License](LICENSE).

The native `LLMx` desktop application and core `llmx` CLI/daemon binaries distributed via [llmx.dev](https://llmx.dev) and `generalcontext/tap` are proprietary software provided by General Context.
