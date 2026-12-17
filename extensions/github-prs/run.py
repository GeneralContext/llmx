#!/usr/bin/env python3
"""LLMx starter extension: GitHub PRs & CI Checks via `gh` (local + remote hosts)."""

import json
import os
import subprocess
import sys


def run_cmd(ctx, script):
    target_kind = ctx.get("target_kind", "local")
    cwd = ctx.get("cwd") or os.getcwd()
    if target_kind == "local":
        proc = subprocess.run(
            ["/bin/sh", "-c", script],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.returncode, proc.stdout, proc.stderr

    llmx_bin = ctx.get("llmx_bin") or os.environ.get("LLMX_BIN") or "llmx"
    target_id = ctx.get("target_id") or "local"
    proc = subprocess.run(
        [llmx_bin, "--json", "host", "exec", target_id, "--cwd", cwd, "--", script],
        capture_output=True,
        text=True,
        timeout=18,
    )
    try:
        env = json.loads(proc.stdout)
    except Exception:
        return proc.returncode or 1, "", proc.stderr.strip() or proc.stdout.strip()
    if not env.get("ok"):
        err = (env.get("error") or {}).get("message") or "remote command failed"
        return 1, "", err
    val = (env.get("data") or {}).get("value") or {}
    return int(val.get("exit_code", 0)), val.get("stdout", ""), val.get("stderr", "")


def check_dot_tone(chk):
    conclusion = (chk.get("conclusion") or chk.get("state") or "").upper()
    status = (chk.get("status") or "").upper()
    if conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
        return "success"
    if conclusion in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"):
        return "error"
    if status in ("IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED") or conclusion == "PENDING":
        return "warning"
    return "muted"


def pr_dot_tone(pr):
    if pr.get("isDraft"):
        return "muted"
    decision = (pr.get("reviewDecision") or "").upper()
    if decision == "CHANGES_REQUESTED":
        return "error"
    return "success"


def pr_status_label(pr):
    decision = (pr.get("reviewDecision") or "").upper()
    if decision == "APPROVED":
        return "Approved", "success"
    if decision == "CHANGES_REQUESTED":
        return "Changes requested", "error"
    if pr.get("isDraft"):
        return "Draft", "muted"
    state = (pr.get("state") or "OPEN").capitalize()
    return state, "success" if state == "Open" else "muted"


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

    header_actions = [{"label": "↻", "action": {"type": "run", "action_id": "refresh"}}]

    rc, _, _ = run_cmd(ctx, "command -v gh >/dev/null 2>&1")
    if rc != 0:
        print(json.dumps({
            "title": "PRs",
            "header_actions": header_actions,
            "blocks": [{
                "type": "notice",
                "tone": "info",
                "text": "GitHub CLI (gh) is not installed on this host.",
            }],
        }))
        return

    selected_num = params.get("number") if action_id == "inspect" else None
    valid_selected = (
        selected_num
        if (type(selected_num) is int and selected_num > 0)
        else (
            int(selected_num)
            if (isinstance(selected_num, str) and selected_num.isdigit() and int(selected_num) > 0)
            else None
        )
    )
    pr_fields = "number,title,state,url,headRefName,baseRefName,isDraft,reviewDecision,statusCheckRollup"
    inspect_cmd = (
        f"gh pr view {valid_selected} --json {pr_fields}"
        if valid_selected is not None
        else f"gh pr view --json {pr_fields}"
    )

    cur_rc, cur_out, cur_err = run_cmd(ctx, inspect_cmd)
    current_pr = None
    if cur_rc == 0 and cur_out.strip():
        try:
            current_pr = json.loads(cur_out)
        except Exception:
            current_pr = None

    raw_limit = (ctx.get("config") or {}).get("limit", 15)
    try:
        pr_limit = max(1, min(100, int(raw_limit)))
    except Exception:
        pr_limit = 15

    list_rc, list_out, list_err = run_cmd(
        ctx,
        f"gh pr list --limit {pr_limit} --json number,title,author,state,isDraft,url,headRefName,reviewDecision",
    )
    if list_rc != 0:
        msg = list_err.strip() or cur_err.strip() or "Not a GitHub repository or not signed into gh."
        print(json.dumps({
            "title": "PRs",
            "header_actions": header_actions,
            "blocks": [{"type": "notice", "tone": "warning", "text": msg}],
        }))
        return

    try:
        open_prs = json.loads(list_out) if list_out.strip() else []
    except Exception:
        open_prs = []

    blocks = []
    if current_pr:
        raw_num = current_pr.get("number")
        num = raw_num if (type(raw_num) is int and raw_num > 0) else None
        url = current_pr.get("url") or ""
        status_label, status_tone = pr_status_label(current_pr)
        if valid_selected is not None:
            header_actions.insert(0, {
                "label": "←",
                "action": {"type": "run", "action_id": "refresh"},
            })
        if num is not None:
            header_actions.insert(0, {
                "label": "Checkout",
                "action": {
                    "type": "send_to_terminal",
                    "text": f"gh pr checkout {num}",
                    "submit": True,
                },
            })
        if url and num is not None:
            header_actions.insert(0, {
                "label": f"#{num} ↗",
                "primary": True,
                "action": {"type": "open_url", "url": url},
            })
        blocks.append({
            "type": "key_values",
            "items": [
                {"label": "PR", "value": f"#{num}", "tone": "accent"},
                {"label": "Title", "value": current_pr.get("title") or "", "tone": "muted"},
                {
                    "label": "Branch",
                    "value": f"{current_pr.get('headRefName', '')} → {current_pr.get('baseRefName', '')}",
                    "tone": "muted",
                },
                {"label": "Status", "value": status_label, "tone": status_tone},
            ],
        })
        checks = current_pr.get("statusCheckRollup") or []
        if checks:
            check_items = []
            for idx, chk in enumerate(checks[:25]):
                name = chk.get("name") or chk.get("context") or f"Check {idx + 1}"
                details_url = chk.get("detailsUrl") or chk.get("targetUrl")
                item = {
                    "id": f"chk:{idx}:{name}",
                    "title": name,
                    "dot_tone": check_dot_tone(chk),
                }
                if details_url:
                    item["on_click"] = {"type": "open_url", "url": details_url}
                check_items.append(item)
            blocks.append({
                "type": "section",
                "title": "Checks",
                "badge": str(len(checks)),
                "items": check_items,
            })

    if open_prs and selected_num is None:
        pr_items = []
        active_num = current_pr.get("number") if current_pr else None
        for pr in open_prs:
            num = pr.get("number")
            author = (pr.get("author") or {}).get("login") or ""
            branch = pr.get("headRefName") or ""
            sub_parts = [p for p in (author, branch) if p]
            item = {
                "id": f"pr:{num}",
                "prefix": f"#{num}",
                "prefix_tone": "accent",
                "title": pr.get("title") or "",
                "subtitle": " · ".join(sub_parts) or None,
                "dot_tone": pr_dot_tone(pr),
                "active": num == active_num,
                "on_click": {
                    "type": "run",
                    "action_id": "inspect",
                    "params": json.dumps({"number": num}),
                },
            }
            if pr.get("url"):
                item["drag_text"] = pr["url"]
            pr_items.append(item)
        blocks.append({
            "type": "section",
            "title": "Pull Requests",
            "badge": str(len(open_prs)),
            "items": pr_items,
        })
    elif not current_pr:
        blocks.append({
            "type": "notice",
            "tone": "info",
            "text": "No open pull requests.",
        })

    print(json.dumps({
        "title": "PRs",
        "subtitle": f"#{current_pr['number']}" if current_pr else f"{len(open_prs)} open",
        "header_actions": header_actions,
        "blocks": blocks,
    }))


if __name__ == "__main__":
    main()
