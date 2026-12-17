# Security Policy

## Architecture & Credential Boundaries

LLMx is designed around **local-first, Bring Your Own Keys (BYOK)** operation:

- **Credentials stay in your existing provider stores** (`~/.ssh`, `~/.aws`, Claude, Codex, Antigravity, Grok, Boat). LLMx does not proxy your terminal traffic or upload credentials to third-party servers.
- **Out-of-process extension isolation:** Extensions execute as separate subprocesses with a scrubbed environment (`env_clear()`), forwarding only a minimal non-secret allowlist (`HOME`, `USER`, `PATH`, `LLMX_*`) so ambient API tokens (`ANTHROPIC_*`, `OPENAI_*`, `AWS_*`, `GITHUB_TOKEN`, etc.) are never leaked to extension code.
- **Verified downloads:** Release archives and marketplace extension bundles are verified against published SHA-256 checksums (`https://llmx.dev/downloads/SHA256SUMS`).

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, use GitHub's private security advisory flow on this repository (**Security → Report a vulnerability**) or email **security@generalcontextlabs.com** with:

- A description of the issue and potential impact
- Steps to reproduce or a proof of concept
- Affected `llmx --version` and OS version

We will acknowledge receipt promptly and coordinate a fix before public disclosure.
