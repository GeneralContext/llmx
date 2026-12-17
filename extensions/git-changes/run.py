#!/usr/bin/env python3
"""LLMx starter extension: Git Changes & Diff (local + remote hosts)."""

import json
import os
import shlex
import subprocess
import sys

GIT = "git -c core.fsmonitor=false --literal-pathspecs"
# Resolve on the target without a separate host exec. --show-cdup is empty at root.
ENTER_ROOT = f'up=$({GIT} rev-parse --show-cdup 2>/dev/null) && cd -P "./$up"'

MAX_DIFF_LINES = 260
MAX_DIFF_CHARS = 28_000
MAX_TAB_DIFF_LINES = 2_000
MAX_TAB_DIFF_CHARS = 256_000


def run_cmd(ctx, script):
    target_kind = ctx.get("target_kind", "local")
    cwd = ctx.get("cwd") or os.getcwd()
    if target_kind == "local":
        proc = subprocess.run(
            ["/bin/sh", "-c", script],
            cwd=cwd,
            capture_output=True,
            timeout=12,
        )
        # Text mode translates carriage returns even in NUL-delimited filenames.
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
        )

    llmx_bin = ctx.get("llmx_bin") or os.environ.get("LLMX_BIN") or "llmx"
    target_id = ctx.get("target_id") or "local"
    # A connector can print a login banner without a trailing newline.
    script = r"printf '\0LLMX_GIT\0' && " + script
    proc = subprocess.run(
        [llmx_bin, "--json", "host", "exec", target_id, "--cwd", cwd, "--", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    try:
        env = json.loads(proc.stdout)
    except Exception:
        return proc.returncode or 1, "", proc.stderr.strip() or proc.stdout.strip()
    if not env.get("ok"):
        err = (env.get("error") or {}).get("message") or "remote command failed"
        return 1, "", err
    val = (env.get("data") or {}).get("value") or {}
    rc = int(val.get("exit_code", 0))
    err = val.get("stderr", "")
    _, marker, out = val.get("stdout", "").partition("\0LLMX_GIT\0")
    if not marker:
        return rc or 1, "", err or "Missing remote Git reply"
    return rc, out, err


def parse_branch_line(line):
    rest = line[3:].strip()
    if rest.startswith("No commits yet on "):
        return rest[len("No commits yet on "):], ""
    if rest.startswith("HEAD (no branch)"):
        return "HEAD (detached)", ""
    tracking = ""
    if "..." in rest:
        branch, after = rest.split("...", 1)
        if "[" in after and "]" in after:
            tracking = after[after.index("[") + 1:after.rindex("]")]
        return branch.strip(), tracking.strip()
    return rest, ""


def badge_for_code(code):
    mapping = {
        "M": ("M", "warning"),
        "A": ("A", "success"),
        "D": ("D", "error"),
        "R": ("R", "accent"),
        "C": ("C", "accent"),
        "?": ("U", "success"),
        "U": ("!", "error"),
    }
    return mapping.get(code, (code, "muted"))


def truncate_diff(text, max_lines=MAX_DIFF_LINES, max_chars=MAX_DIFF_CHARS):
    lines = text.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars]
        truncated = True
    if truncated:
        out += "\n... (diff truncated)"
    return out


def escape_terminal_path(path):
    special = set(" \t\"'\\$`&|;<>()*?[]{}!#~")
    out = []
    for ch in path:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            continue
        out.append("\\" + ch if ch in special else ch)
    return "".join(out)


def is_repo_path(path):
    return (
        isinstance(path, str)
        and "\x00" not in path
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def can_preview(ctx, root, path):
    if not is_repo_path(path):
        return False
    if ctx.get("target_kind", "local") != "local":
        return True
    root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, path))
    return os.path.commonpath([root, target]) == root


def main():
    raw = sys.stdin.read().strip()
    ctx = json.loads(raw) if raw else {}
    action_id = ctx.get("action_id") or "refresh"
    params = {}
    if ctx.get("params"):
        try:
            params = json.loads(ctx["params"]) if isinstance(ctx["params"], str) else ctx["params"]
        except Exception:
            params = {}

    toast = None
    if action_id in ("stage-all", "unstage-all", "stage", "unstage"):
        if action_id in ("stage", "stage-all"):
            verb, op = "Stage", "add"
        else:
            verb, op = "Unstage", "reset HEAD"
        path = params.get("path")
        if action_id.endswith("-all"):
            command = "git add -A" if action_id == "stage-all" else "git reset HEAD"
            label = "all changes"
        elif is_repo_path(path):
            command = f"{GIT} {op} -- {shlex.quote(path)}"
            label = path
        else:
            command = None
            toast = f"{verb} failed: invalid repository path"
        if command:
            rc, _, err = run_cmd(ctx, f"{ENTER_ROOT} && {command}")
            toast = f"{verb}d {label}" if rc == 0 else f"{verb} failed: {err.strip()}"

    # Porcelain paths are root-relative. Drag text is relative to the target shell.
    rc, out, err = run_cmd(
        ctx,
        f"cd -P . && cwd=$PWD && {ENTER_ROOT} && "
        r'printf "%s\0%s\0" "$PWD" "$cwd" && '
        f"{GIT} status --porcelain=v1 -b -uall -z",
    )
    fields = out.split("\x00", 2)
    if rc != 0 or len(fields) != 3:
        detail = err.strip() or "This folder is not a Git repository."
        view = {
            "title": "Git",
            "subtitle": os.path.basename((ctx.get("cwd") or "").rstrip("/")) or None,
            "header_actions": [
                {"label": "Refresh", "action": {"type": "run", "action_id": "refresh"}}
            ],
            "blocks": [{"type": "notice", "tone": "info", "text": detail}],
        }
        print(json.dumps(view))
        return

    root, cwd, status = fields

    def drag_text(path):
        return escape_terminal_path(os.path.relpath(os.path.join(root, path), cwd))

    records = [r for r in status.split("\x00") if r]
    branch, tracking = ("HEAD", "")
    idx = 0
    if records and records[0].startswith("## "):
        branch, tracking = parse_branch_line(records[0])
        idx = 1

    staged = []
    unstaged = []
    while idx < len(records):
        rec = records[idx]
        idx += 1
        if len(rec) < 4:
            continue
        x, y = rec[0], rec[1]
        path = rec[3:]
        # In `--porcelain=v1 -z`, renames/copies (`R`/`C`) emit the original path as a second NUL record.
        if (x in ("R", "C") or y in ("R", "C")) and idx < len(records):
            idx += 1
        if x == "?" and y == "?":
            unstaged.append(("?", path, True))
        else:
            if x != " ":
                staged.append((x, path, False))
            if y != " ":
                unstaged.append((y, path, False))

    is_diff_action = action_id in ("diff", "diff_tab")
    selected_path = params.get("path") if is_diff_action else None
    selected_staged = bool(params.get("staged", False)) if is_diff_action else False
    selected_untracked = bool(params.get("untracked", False)) if is_diff_action else False

    blocks = []
    kv_items = [{"label": "Branch", "value": branch, "tone": "accent"}]
    if tracking:
        kv_items.append({"label": "Sync", "value": tracking, "tone": "muted"})
    total = len(staged) + len(unstaged)
    kv_items.append({
        "label": "Status",
        "value": "Clean" if total == 0 else f"{total} changed",
        "tone": "success" if total == 0 else "warning",
    })
    blocks.append({"type": "key_values", "items": kv_items})

    if staged:
        items = []
        for code, path, _ in staged[:100]:
            _, tone = badge_for_code(code)
            items.append({
                "id": f"staged:{path}",
                "title": os.path.basename(path) or path,
                "subtitle": os.path.dirname(path) or None,
                "dot_tone": tone,
                "active": selected_path == path and selected_staged,
                "drag_text": drag_text(path),
                "on_click": {
                    "type": "run",
                    "action_id": "diff_tab",
                    "params": json.dumps({"path": path, "staged": True, "untracked": False}),
                },
                "actions": [
                    {
                        "label": "−",
                        "action": {
                            "type": "run",
                            "action_id": "unstage",
                            "params": json.dumps({"path": path}),
                        },
                    },
                ],
            })
        blocks.append({"type": "section", "title": "Staged", "badge": str(len(staged)), "items": items})

    if unstaged:
        items = []
        for code, path, is_untracked in unstaged[:100]:
            _, tone = badge_for_code(code)
            items.append({
                "id": f"unstaged:{path}",
                "title": os.path.basename(path) or path,
                "subtitle": os.path.dirname(path) or None,
                "dot_tone": tone,
                "active": selected_path == path and not selected_staged,
                "drag_text": drag_text(path),
                "on_click": {
                    "type": "run",
                    "action_id": "diff_tab",
                    "params": json.dumps({"path": path, "staged": False, "untracked": is_untracked}),
                },
                "actions": [
                    {
                        "label": "+",
                        "action": {
                            "type": "run",
                            "action_id": "stage",
                            "params": json.dumps({"path": path}),
                        },
                    },
                ],
            })
        blocks.append({"type": "section", "title": "Changes", "badge": str(len(unstaged)), "items": items})

    if not staged and not unstaged:
        blocks.append({
            "type": "notice",
            "tone": "success",
            "text": "Working tree clean.",
        })

    open_document = None
    if can_preview(ctx, root, selected_path):
        diff = f"{GIT} diff --no-ext-diff --no-textconv"
        if selected_untracked:
            diff += f" --no-index -- /dev/null {shlex.quote('./' + selected_path)}"
        else:
            if selected_staged:
                diff += " --cached"
            diff += f" -- {shlex.quote(selected_path)}"
        _, dout, derr = run_cmd({**ctx, "cwd": root}, diff)
        diff_body = dout if dout.strip() else (derr.strip() or "(no diff output)")
        diff_title = f"{'Staged · ' if selected_staged else ''}{selected_path}"
        if action_id == "diff_tab":
            base = os.path.basename(selected_path) or selected_path
            open_document = {
                "key": f"diff:{'staged' if selected_staged else 'work'}:{selected_path}",
                "title": f"{'Staged · ' if selected_staged else ''}{base}",
                "subtitle": diff_title,
                "content": truncate_diff(diff_body, MAX_TAB_DIFF_LINES, MAX_TAB_DIFF_CHARS),
                "diff": True,
                "line_numbers": False,
                "path": selected_path,
                "reload_action_id": "diff_tab",
                "reload_params": json.dumps({
                    "path": selected_path,
                    "staged": selected_staged,
                    "untracked": selected_untracked,
                }),
            }
        else:
            # Inline Peek mode: focus the diff with an immediate `← Back` + `Tab` header.
            peek_headers = [
                {"label": "← Back", "action": {"type": "run", "action_id": "refresh"}},
                {
                    "label": "Open Tab",
                    "primary": True,
                    "action": {
                        "type": "run",
                        "action_id": "diff_tab",
                        "params": json.dumps({
                            "path": selected_path,
                            "staged": selected_staged,
                            "untracked": selected_untracked,
                        }),
                    },
                },
            ]
            print(json.dumps({
                "title": "Git",
                "subtitle": diff_title,
                "header_actions": peek_headers,
                "blocks": [{
                    "type": "code",
                    "title": diff_title,
                    "content": truncate_diff(diff_body),
                    "diff": True,
                    "line_numbers": False,
                }],
            }))
            return

    header_actions = [{"label": "↻", "action": {"type": "run", "action_id": "refresh"}}]
    if unstaged:
        header_actions.append({"label": "Stage All", "action": {"type": "run", "action_id": "stage-all"}})
    if staged:
        header_actions.append({"label": "Unstage All", "action": {"type": "run", "action_id": "unstage-all"}})

    view = {
        "title": "Git",
        "subtitle": branch,
        "header_actions": header_actions,
        "blocks": blocks,
        "toast": toast,
        "open_document": open_document,
    }
    print(json.dumps(view))


if __name__ == "__main__":
    main()
