---
name: llmx
description: Operate LLMx via the `llmx` CLI with stable IDs, --json envelopes, and idempotent retries across local and remote hosts.
---

# LLMx Agent Skill

Every action in the LLMx desktop app has a matching CLI command talking to the same `llmx daemon`. Always pass `--json` when scripting or verifying effects, and run `llmx <group> --help` for full options.

## JSON Envelope Contract

Every `--json` command prints one envelope: `{ "schema_version": 1, "ok": true|false, "data": ..., "error": { "code", "message", "retryable", "hint" } | null }`. Commands that ask the daemon return `data` as `{ "type", "value" }`; `skill`, `update`, `account login` and `session write` answer locally and return a flat `data` object.

## Command Reference

```bash
# Hosts & filesystems (This Mac, ~/.ssh/config, presets, or custom connectors)
llmx host ls --json
# Sidebar only. Use a stable host ID. Reset either key with llmx config reset.
llmx config set ui.host.<host_id>.label <name> --json
llmx config set ui.host.<host_id>.placement normal|pinned|hidden --json
llmx host add <alias> [--preset <preset> --target-arg <arg>] [--default-cwd <dir>] --idempotency-key <key> --json
llmx host create --profile <profile_id> [--name <name>] [--cwd <dir>] --idempotency-key <key> --json
llmx host bootstrap <host> [--force] --json
llmx host up|probe|down <host> --json
llmx host exec <host> [--cwd <dir>] --json -- '<script>'
llmx host rm <host> --idempotency-key <key> --json
llmx fs ls [<host>:]<path> --json

# Reusable host creation profiles, agent role profiles, and scaling policy
llmx profile ls [--cwd <dir>] --json
llmx profile host add <id> --create-cmd '<cmd>' [--label <label>] [--default-cwd <dir>] [--max-instances <n>] [--allow-agent <cli>] --json
llmx profile host rm <id> --json
llmx profile role add <id> [--label <label>] [--host <host> | --host-profile <id>] [--model-account <alias>] [--cwd <dir>] [--allow-env <NAME> | --no-env] [--env <KEY=VAL>] --json
llmx profile role rm <id> --json
llmx profile policy [--allow <profile_id>] [--clear] --json

# Accounts & shared environment variables (never stored in SQLite or CLI args)
llmx account ls --json
llmx account probe [<alias>] --json  # Omit the alias to discover installed CLIs and check all accounts.
llmx account add --kind model|compute --provider <provider> --alias <alias> --idempotency-key <key> --json
# Use provider:label for isolated profiles. Add rejects duplicate aliases and conflicting folders.
llmx account config <alias> [--login-cmd '<command>'] [--auth-env <NAME>] --idempotency-key <key> --json
llmx account login <alias> [--target <host>] --json  # Remote command completion returns unverified.
llmx account login <alias> --session --idempotency-key <key> --json
llmx env ls --json
printf '%s' "$TOKEN" | llmx env set <NAME> --scope all|agents --idempotency-key <key> --json
llmx env share <NAME> --scope all|agents --idempotency-key <key> --json

# Launch agents (compute target + model account, or a role --profile) or plain shells
llmx agent new --target <host> --cwd <dir> --model-account <alias> [--prompt '<prompt>'] --idempotency-key <key> --json
llmx agent new --profile <role_id> [--prompt '<prompt>'] --idempotency-key <key> --json
llmx term new --target <host> --cwd <dir> --idempotency-key <key> --json

# Sessions, I/O, files, panes & folders
llmx session ls --tree --json
llmx session show|attach <ses_id> --json
llmx read <ses_id> --tail 4096 [--ack] --json            # data.value.text (lossy UTF-8) + data.value.bytes (base64)
llmx session write <ses_id> '<text>' [--enter] --json   # omit text to read stdin
llmx session stage-file <ses_id> <local_path> --json
llmx session rename <ses_id> <title> --idempotency-key <key> --json
llmx session move <ses_id> (--folder <sel> | --own-project) --idempotency-key <key> --json
llmx session detach|close <ses_id> --idempotency-key <key> --json
llmx event <ses_id> idle|running|turn-done|needs-input --idempotency-key <key> --json
llmx pane focus <ses_id> --json
llmx pane split [<ses_id>] --direction right|down [--agent] --json
llmx folder ls --json
llmx folder new --target <host> --cwd <dir> [--name <name>] --idempotency-key <key> --json
llmx folder rename <folder> <name> --idempotency-key <key> --json
llmx folder set-default <folder> [--cwd <dir> | --reset] --idempotency-key <key> --json

# Swarm messaging ($LLMX_SESSION_ID is auto-set in every session)
llmx tell <ses_id|title|folder|parent|children|all> [--inject] --idempotency-key <key> "<message>" --json
llmx inbox [--keep-unread] [--all] --json
llmx mail ack [<msg_id> | --session <ses_id|title>] --json

# Out-of-process extensions (UI panels + headless CLI plugins), settings & local skill
llmx ext ls|enable|disable|rm --json
llmx ext search [query] [--mode native|terminal|cli] --json
llmx ext install <dir> --json                              # ask the user to opt in first: Settings -> General (`security.allow_agent_ext_install`)
llmx ext run <ext_id> [<action>] [--params <json>] [--target <host>] [--cwd <dir>] --json [-- <args...>]
llmx --json ext run bots pin_bot --params '{"bot_id":"<id>"}'
llmx --json ext run bots unpin_bot --params '{"bot_id":"<id>"}'
llmx --json ext run bots disconnect_bot --params '{"bot_id":"<id>","folder_id":"<current folder id>"}'
llmx [--json] <ext_id> [args...]                           # invoke any installed extension directly as a CLI plugin
llmx config ls --json                                      # built-in (`ui.*`, `security.*`) + extension (`ext.<id>.<key>`) settings
llmx config get|set|reset <key> [<value>] --json           # `protected` keys (e.g. `security.*`) belong to the user: never change them another way
llmx skill status|install|rm --json
```

An agent started with a nonblank `--prompt` starts in the running state. If tmux or the agent does not forward program status, use `llmx event` on the Mac that owns the session. Report `running` when work starts, `needs-input` when waiting for a decision, `turn-done` when a result is ready, and `idle` on cancellation. Use a new idempotency key for each transition.

## Safe Retries & Invariants

1. **Pass `--idempotency-key <unique-key>` on every mutation.** Retrying with the same key and parameters replays the original result without creating duplicates.
2. **Verify dual aliases on agent launch:** Read `data.value.compute_account_alias` and `data.value.model_account_alias` from `agent new --json`.
3. **Never blindly retry `sso_expired`:** Surface `error.hint` (e.g. `llmx account login <alias>`) so auth can be refreshed.
4. **`session write` is not idempotent:** It retries `backpressure` automatically, but never resend after `disconnected` or a timeout.
5. **`pane` commands return `ui_not_running`** when the desktop window is closed; daemon/session commands still work headlessly.
6. **Keep secrets out of `--prompt`:** the agent CLI receives it as an argument, which other users of the host can read in the process list. Use `llmx env set` for secrets.
7. **`needs_approval` means the user was asked:** `env set`, `env share`, a host with custom commands, and `tell --inject` need the user's answer in the app. Do not loop. Tell the user, and run the same command again after they allow it.
