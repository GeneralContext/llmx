#!/usr/bin/env python3
"""LLMx extension: Persistent chatbot-style Bots with optional Project assignment,
durable workspace memory (BOT.md / MEMORY.md / skills/), and live step streaming."""

import base64
import fcntl
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("LLMX_EXT_DATA_DIR") or os.path.join(
    os.environ.get("LLMX_HOME") or os.path.expanduser("~/.llmx"),
    "data",
    "bots",
)
BOTS_PATH = os.path.join(DATA_DIR, "bots.jsonl")
CHATS_DIR = os.path.join(DATA_DIR, "chats")
AVATARS_DIR = os.path.join(DATA_DIR, "avatars")
ATTACHMENTS_DIR = os.path.join(DATA_DIR, "attachments")
WORKSPACES_DIR = os.path.join(DATA_DIR, "workspaces")
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_AVATAR_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_MSG = 8
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 25 * 1024 * 1024
REMOTE_UPLOAD_CHUNK_BYTES = 48 * 1024
MAX_MEMORY_PROMPT_CHARS = 4000
MAX_LIVE_STEPS = 8
# Keep the native view inside the daemon's stdout limit. The chat log stays complete.
MAX_VIEW_BYTES = 1024 * 1024

EXTRA_PATH = ":".join(
    [
        os.path.expanduser("~/.local/bin"),
        os.path.expanduser("~/.grok/bin"),
        os.path.expanduser("~/.cargo/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.environ.get("PATH", "/usr/bin:/bin"),
    ]
)
REMOTE_PATH_EXPORT = (
    'export PATH="$HOME/.local/bin:$HOME/.grok/bin:$HOME/.cargo/bin:/usr/local/bin:/opt/homebrew/bin:$PATH";'
)


def now_ms():
    return int(time.time() * 1000)


def llmx_bin(ctx=None):
    if ctx and ctx.get("llmx_bin"):
        return ctx["llmx_bin"]
    return os.environ.get("LLMX_BIN") or "llmx"


def run_llmx(ctx, cli_args, timeout=15):
    env = dict(os.environ)
    env["PATH"] = EXTRA_PATH
    try:
        proc = subprocess.run(
            [llmx_bin(ctx), "--json", *cli_args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except Exception as exc:
        return False, None, str(exc)
    try:
        env_json = json.loads(proc.stdout)
    except Exception:
        return False, None, proc.stderr.strip() or proc.stdout.strip() or "llmx failed"
    if not env_json.get("ok"):
        err = (env_json.get("error") or {}).get("message") or "llmx request failed"
        return False, None, err
    return True, (env_json.get("data") or {}).get("value"), None


def sanitize_id(raw):
    clean = "".join(ch for ch in (raw or "") if ch.isalnum() or ch in ("-", "_"))
    return clean[:64]


def load_jsonl(path):
    if not os.path.exists(path):
        return []
    items = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    items.append(obj)
    except OSError:
        return []
    return items


def save_jsonl(path, items):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, separators=(",", ":")) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@contextmanager
def bots_lock():
    # All bots share one atomically replaced file. Lock a stable sibling inode.
    lock_dir = os.path.dirname(BOTS_PATH)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)
    with open(BOTS_PATH + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_text_atomic(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def load_bots():
    return load_jsonl(BOTS_PATH)


def save_bots(bots):
    save_jsonl(BOTS_PATH, bots)


def chat_path(bot_id):
    return os.path.join(CHATS_DIR, f"{sanitize_id(bot_id)}.jsonl")


def live_steps_path(bot_id):
    return os.path.join(CHATS_DIR, f"{sanitize_id(bot_id)}.live.json")


def load_live_steps(bot_id, run_id=None):
    path = live_steps_path(bot_id)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        if run_id and obj.get("run_id") != run_id:
            return []
        steps = obj.get("steps")
        return [str(s) for s in steps if isinstance(s, str) and s.strip()][-MAX_LIVE_STEPS:] if isinstance(steps, list) else []
    except Exception:
        return []


def save_live_steps(bot_id, run_id, steps):
    payload = json.dumps({"run_id": run_id, "steps": list(steps[-MAX_LIVE_STEPS:])})
    try:
        with bots_lock():
            # An old worker may still be draining output after Stop or Clear.
            if any(b.get("id") == bot_id and b.get("active_run_id") == run_id for b in load_bots()):
                write_text_atomic(live_steps_path(bot_id), payload)
    except OSError:
        pass


def clear_live_steps(bot_id):
    try:
        os.remove(live_steps_path(bot_id))
    except OSError:
        pass


def load_messages(bot_id):
    return load_jsonl(chat_path(bot_id))


def migrate_legacy_data_if_needed():
    """Move legacy user data out of the extension bundle dir so extension updates never wipe it."""
    default_bots_path = os.path.join(DATA_DIR, "bots.jsonl")
    if BOTS_PATH != default_bots_path or os.path.abspath(DATA_DIR) == os.path.abspath(EXT_DIR):
        return
    legacy_bots = os.path.join(EXT_DIR, "bots.jsonl")
    if os.path.exists(BOTS_PATH) or not os.path.exists(legacy_bots):
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass
    for name in ("chats", "avatars", "workspaces"):
        src = os.path.join(EXT_DIR, name)
        dst = os.path.join(DATA_DIR, name)
        if os.path.isdir(src) and not os.path.exists(dst):
            try:
                shutil.move(src, dst)
            except OSError:
                shutil.copytree(src, dst, dirs_exist_ok=True)
    try:
        shutil.move(legacy_bots, BOTS_PATH)
    except OSError:
        shutil.copy2(legacy_bots, BOTS_PATH)
    old_avatars_prefix = os.path.join(EXT_DIR, "avatars") + os.sep
    bots = load_bots()
    changed = False
    for bot in bots:
        av = bot.get("avatar_path") or ""
        if av.startswith(old_avatars_prefix):
            bot["avatar_path"] = os.path.join(AVATARS_DIR, av[len(old_avatars_prefix):])
            changed = True
    if changed:
        save_bots(bots)


def append_message(bot_id, role, content, steps=None, usage=None, attachments=None):
    os.makedirs(CHATS_DIR, exist_ok=True)
    msg = {
        "id": f"m_{uuid.uuid4().hex[:10]}",
        "role": role,
        "content": content,
        "ts_ms": now_ms(),
        "steps": list(steps or []),
    }
    if usage:
        msg["usage"] = usage
    if attachments:
        msg["attachments"] = list(attachments)
    with open(chat_path(bot_id), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(msg, separators=(",", ":")) + "\n")
    try:
        os.chmod(chat_path(bot_id), 0o600)
    except OSError:
        pass
    return msg


def format_token_count(count):
    try:
        n = int(count)
    except (TypeError, ValueError):
        return ""
    if n < 0:
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_usage(usage):
    if not isinstance(usage, dict):
        return ""
    parts = []
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    total = usage.get("total_tokens")
    if isinstance(inp, (int, float)) and inp > 0:
        parts.append(f"{format_token_count(inp)} in")
    if isinstance(out, (int, float)) and out > 0:
        parts.append(f"{format_token_count(out)} out")
    if not parts and isinstance(total, (int, float)) and total > 0:
        parts.append(f"{format_token_count(total)} tok")
    cost = usage.get("cost_usd")
    if isinstance(cost, (int, float)) and cost > 0:
        parts.append(f"${cost:.2f}" if cost >= 0.01 else f"${cost:.4f}")
    return " · ".join(parts)


def extract_usage_dict(obj, fallback_cost=None):
    if not isinstance(obj, dict):
        return None
    inp = obj.get("input_tokens")
    if inp is None:
        inp = obj.get("prompt_tokens")
    cache_read = obj.get("cache_read_input_tokens") or obj.get("cached_input_tokens") or 0
    cache_create = obj.get("cache_creation_input_tokens") or 0
    if isinstance(inp, (int, float)):
        inp = int(inp) + int(cache_read or 0) + int(cache_create or 0)
    out = obj.get("output_tokens")
    if out is None:
        out = obj.get("completion_tokens")
    total = obj.get("total_tokens")
    cost = obj.get("total_cost_usd")
    if cost is None:
        cost = obj.get("cost_usd")
    if cost is None:
        cost = fallback_cost
    result = {}
    if isinstance(inp, (int, float)) and inp > 0:
        result["input_tokens"] = int(inp)
    if isinstance(out, (int, float)) and out > 0:
        result["output_tokens"] = int(out)
    if isinstance(total, (int, float)) and total > 0:
        result["total_tokens"] = int(total)
    if isinstance(cost, (int, float)) and cost > 0:
        result["cost_usd"] = round(float(cost), 6)
    return result or None


def extract_agent_usage(cli_kind, raw_stdout):
    text = (raw_stdout or "").strip()
    if not text:
        return None
    latest = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if cli_kind == "claude" and ev.get("type") == "result":
            found = extract_usage_dict(ev.get("usage"), fallback_cost=ev.get("total_cost_usd"))
            if found:
                latest = found
        elif cli_kind == "codex" and ev.get("type") == "turn.completed":
            found = extract_usage_dict(ev.get("usage"))
            if found:
                latest = found
        elif cli_kind == "antigravity" and ev.get("event") == "result":
            res = ev.get("result") if isinstance(ev.get("result"), dict) else {}
            found = extract_usage_dict(
                res.get("usage") or res.get("token_usage"),
                fallback_cost=res.get("cost_usd") or res.get("total_cost_usd"),
            )
            if found:
                latest = found
        else:
            found = extract_usage_dict(
                ev.get("usage") or ev.get("token_usage"),
                fallback_cost=ev.get("total_cost_usd") or ev.get("cost_usd"),
            )
            if found:
                latest = found
    return latest


def bot_workspace_dir(bot_id):
    return os.path.join(WORKSPACES_DIR, sanitize_id(bot_id))


def ensure_bot_workspace(bot_id, bot_name="Bot", instructions=""):
    ws = bot_workspace_dir(bot_id)
    os.makedirs(ws, exist_ok=True)
    os.makedirs(os.path.join(ws, "skills"), exist_ok=True)

    mem_path = os.path.join(ws, "MEMORY.md")
    if not os.path.exists(mem_path):
        write_text_atomic(
            mem_path,
            f"# {bot_name} — Durable Memory\n\n"
            f"Keep concise, lasting notes here (preferences, repo conventions, recurring tasks).\n"
            f"Never store passwords, API keys, or secrets.\n",
        )

    bot_md_path = os.path.join(ws, "BOT.md")
    clean_instr = (instructions or "").strip()
    if clean_instr:
        write_text_atomic(bot_md_path, f"# {bot_name} — Instructions\n\n{clean_instr}\n")
    elif not os.path.exists(bot_md_path):
        write_text_atomic(bot_md_path, f"# {bot_name}\n\nCustom instructions go here.\n")
    return ws


def read_bot_memory(bot_id):
    mem_path = os.path.join(bot_workspace_dir(bot_id), "MEMORY.md")
    if not os.path.isfile(mem_path):
        return ""
    try:
        with open(mem_path, "r", encoding="utf-8") as fh:
            text = fh.read().strip()
        if len(text) > MAX_MEMORY_PROMPT_CHARS:
            text = text[:MAX_MEMORY_PROMPT_CHARS] + "\n…(truncated)"
        return text
    except OSError:
        return ""


def list_bot_skills(bot_id):
    skills_dir = os.path.join(bot_workspace_dir(bot_id), "skills")
    if not os.path.isdir(skills_dir):
        return []
    found = []
    try:
        for entry in sorted(os.listdir(skills_dir)):
            if entry.startswith("."):
                continue
            full = os.path.join(skills_dir, entry)
            if os.path.isdir(full) and os.path.isfile(os.path.join(full, "SKILL.md")):
                found.append(entry)
            elif os.path.isfile(full) and entry.endswith(".md"):
                found.append(entry)
    except OSError:
        pass
    return found[:12]


def format_age(ts_ms):
    if not ts_ms:
        return None
    delta_s = max(0, (now_ms() - int(ts_ms)) // 1000)
    if delta_s < 60:
        return "just now"
    if delta_s < 3600:
        return f"{delta_s // 60}m ago"
    if delta_s < 86400:
        return f"{delta_s // 3600}h ago"
    return f"{delta_s // 86400}d ago"


def format_compact_age(ts_ms):
    if not ts_ms:
        return None
    delta_s = max(0, (now_ms() - int(ts_ms)) // 1000)
    if delta_s < 60:
        return "now"
    if delta_s < 3600:
        return f"{delta_s // 60}m"
    if delta_s < 86400:
        return f"{delta_s // 3600}h"
    return f"{delta_s // 86400}d"


def human_agent_label(alias):
    if not alias:
        return "Claude"
    prov, _, profile = alias.partition(":")
    base = {
        "claude": "Claude",
        "codex": "Codex",
        "agy": "Antigravity",
        "antigravity": "Antigravity",
        "grok": "Grok",
    }.get(prov.lower(), prov.capitalize())
    if profile and profile != "default":
        return f"{base} · {profile}"
    return base


def cli_kind_for_alias(alias):
    prov = (alias or "claude:default").split(":", 1)[0].lower()
    if prov in ("agy", "antigravity"):
        return "antigravity", "agy"
    if prov == "codex":
        return "codex", "codex"
    if prov == "grok":
        return "grok", "grok"
    return "claude", "claude"


def pid_alive(pid):
    if not pid or not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def bot_is_busy(bot):
    if not bot.get("busy"):
        return False
    pid = bot.get("worker_pid")
    if pid and not pid_alive(pid):
        return False
    started = int(bot.get("busy_since_ms") or 0)
    if started and now_ms() - started > 30 * 60 * 1000:
        return False
    return True


def load_target_names(ctx):
    ok_t, targets, _ = run_llmx(ctx, ["host", "ls"], timeout=8)
    names = {"hst_local": "This Mac"}
    if ok_t and isinstance(targets, list):
        for t in targets:
            tid = t.get("id")
            if tid:
                names[tid] = t.get("display_name") or tid
    return names


def load_folders(ctx):
    ok_f, folders, _ = run_llmx(ctx, ["folder", "ls"], timeout=8)
    by_id = {}
    if ok_f and isinstance(folders, list):
        for f in folders:
            fid = f.get("id")
            if fid:
                by_id[fid] = {
                    "id": fid,
                    "name": f.get("name") or os.path.basename((f.get("cwd") or "").rstrip("/")) or fid,
                    "target_id": f.get("target_id") or "hst_local",
                    "cwd": f.get("default_cwd") or f.get("cwd") or "",
                }
    return by_id


MODEL_PRESETS = {
    "claude": [
        ("", "Default"),
        ("opus", "Opus"),
        ("sonnet", "Sonnet"),
        ("haiku", "Haiku"),
    ],
    "codex": [
        ("", "Default"),
        ("gpt-5.4", "gpt-5.4"),
        ("gpt-5.4-mini", "gpt-5.4-mini"),
        ("gpt-5.3-codex", "gpt-5.3-codex"),
        ("o3", "o3"),
    ],
    "antigravity": [
        ("", "Default"),
        ("gemini-4-neon-high", "Neon (High)"),
        ("gemini-4-carbon-high", "Carbon (High)"),
        ("gemini-4-hydrogen-high", "Hydrogen (High)"),
        ("claude-opus-5-5-high", "Opus 5.5 (High)"),
        ("claude-sonnet-5-5-high", "Sonnet 5.5 (High)"),
    ],
    "grok": [
        ("", "Default"),
        ("grok-4", "grok-4"),
        ("grok-3", "grok-3"),
    ],
}


def validate_model_name(raw):
    value = (raw or "").strip()
    if not value:
        return "", None
    if value.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return "", "Model name cannot contain spaces or start with '-'."
    if len(value) > 128:
        return "", "Model name is too long."
    return value, None


def resolve_bot_context(bot, target_names, folders):
    folder_id = (bot.get("folder_id") or "").strip()
    folder = folders.get(folder_id) if folder_id else None
    if folder:
        target = folder["target_id"] or bot.get("target") or "hst_local"
        project_name = folder["name"]
        project_cwd = folder["cwd"] or bot.get("project_cwd") or ""
    else:
        target = bot.get("target") or "hst_local"
        project_name = (bot.get("project_name") or "").strip() if folder_id else ""
        project_cwd = (bot.get("project_cwd") or "").strip() if folder_id else ""
    target_label = target_names.get(target, target)
    base_agent_label = human_agent_label(bot.get("model_account") or "claude:default")
    model_name = (bot.get("model") or "").strip()
    agent_label = f"{base_agent_label} ({model_name})" if model_name else base_agent_label
    if project_name:
        meta = f"{agent_label} · {project_name} · {target_label}"
    else:
        meta = f"{agent_label} · {target_label}"
    return {
        "target": target,
        "target_label": target_label,
        "agent_label": agent_label,
        "model": model_name,
        "folder_id": folder_id,
        "project_name": project_name,
        "project_cwd": project_cwd,
        "meta": meta,
    }


def display_attachment_name(raw_path):
    base = os.path.basename((raw_path or "").strip())
    if not base:
        return "attachment"
    stem, ext = os.path.splitext(base)
    if stem.startswith("llmx-paste-"):
        return f"image{ext.lower() or '.png'}"
    return base


def safe_attachment_filename(name):
    stem, ext = os.path.splitext(name or "attachment")
    clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "file"
    clean_ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)[:12]
    return f"{clean_stem[:64]}{clean_ext}"


def stage_local_attachments(bot_id, raw_paths):
    if not raw_paths:
        return [], None
    seen = set()
    unique = []
    for raw in raw_paths:
        if not isinstance(raw, str):
            continue
        expanded = os.path.expanduser(raw.strip())
        if not expanded or expanded in seen:
            continue
        seen.add(expanded)
        unique.append(expanded)
    if len(unique) > MAX_ATTACHMENTS_PER_MSG:
        return [], f"Attach at most {MAX_ATTACHMENTS_PER_MSG} files per message."

    safe_id = sanitize_id(bot_id) or f"bot_{uuid.uuid4().hex[:8]}"
    dest_dir = os.path.join(ATTACHMENTS_DIR, safe_id)
    os.makedirs(dest_dir, exist_ok=True)
    try:
        os.chmod(dest_dir, 0o700)
    except OSError:
        pass

    staged = []
    created_paths = []
    total_bytes = 0
    ts = now_ms()
    try:
        for idx, src in enumerate(unique):
            if not os.path.isfile(src):
                raise ValueError(f"Attached file not found: {display_attachment_name(src)}")
            size = os.path.getsize(src)
            if size <= 0:
                raise ValueError(f"Attached file is empty: {display_attachment_name(src)}")
            if size > MAX_ATTACHMENT_BYTES:
                raise ValueError(f"{display_attachment_name(src)} exceeds the 10 MB attachment limit.")
            total_bytes += size
            if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
                raise ValueError("Total attachments exceed the 25 MB per-message limit.")

            disp_name = display_attachment_name(src)
            safe_name = safe_attachment_filename(disp_name)
            dst = os.path.join(dest_dir, f"{ts}-{idx}-{safe_name}")
            shutil.copy2(src, dst)
            os.chmod(dst, 0o600)
            created_paths.append(dst)
            ext = os.path.splitext(dst)[1].lower()
            staged.append(
                {
                    "name": disp_name,
                    "path": dst,
                    "is_image": ext in ALLOWED_IMAGE_EXTS,
                    "size": size,
                }
            )
    except (OSError, ValueError) as exc:
        for path in created_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        return [], str(exc)
    return staged, None


def stage_remote_attachments(bot_id, target, attachments):
    if not attachments:
        return [], None
    safe_id = sanitize_id(bot_id) or "bot"
    remote_dir = f"$HOME/.llmx/bots/{safe_id}/attachments"
    staged_remote = []
    for att in attachments:
        local_path = att.get("path") or ""
        name = att.get("name") or display_attachment_name(local_path)
        if not local_path or not os.path.isfile(local_path):
            return [], f"Local attachment missing before upload: {name}"
        remote_file = safe_attachment_filename(os.path.basename(local_path))
        remote_tmp = f"{remote_dir}/.{remote_file}.tmp"
        remote_dest = f"{remote_dir}/{remote_file}"
        try:
            with open(local_path, "rb") as fh:
                raw_bytes = fh.read()
        except OSError as exc:
            return [], f"Could not read attachment {name}: {exc}"

        chunk_count = max(1, (len(raw_bytes) + REMOTE_UPLOAD_CHUNK_BYTES - 1) // REMOTE_UPLOAD_CHUNK_BYTES)
        for chunk_idx in range(chunk_count):
            start = chunk_idx * REMOTE_UPLOAD_CHUNK_BYTES
            chunk = raw_bytes[start : start + REMOTE_UPLOAD_CHUNK_BYTES]
            b64 = base64.b64encode(chunk).decode("ascii")
            decode_cmd = "(base64 -d 2>/dev/null || base64 -D)"
            if chunk_idx == 0:
                script = (
                    f'mkdir -p "{remote_dir}" && chmod 700 "{remote_dir}" '
                    f'&& printf \'%s\' {shlex.quote(b64)} | {decode_cmd} > "{remote_tmp}" '
                    f'&& chmod 600 "{remote_tmp}"'
                )
            else:
                script = f'printf \'%s\' {shlex.quote(b64)} | {decode_cmd} >> "{remote_tmp}"'
            ok, val, err = run_llmx(
                None,
                ["host", "exec", target, "--timeout-ms", "60000", "--", script],
                timeout=75,
            )
            exit_code = int(val.get("exit_code") or 0) if isinstance(val, dict) else 0
            if not ok or exit_code != 0:
                detail = err or (val.get("stderr") if isinstance(val, dict) else "") or f"exit {exit_code}"
                return [], f"Could not upload {name} to host: {detail.strip()}"

        finalize_sh = f'mv -f "{remote_tmp}" "{remote_dest}" && printf \'%s\\n\' "{remote_dest}"'
        ok, val, err = run_llmx(
            None,
            ["host", "exec", target, "--timeout-ms", "30000", "--", finalize_sh],
            timeout=45,
        )
        exit_code = int(val.get("exit_code") or 0) if isinstance(val, dict) else 0
        if not ok or exit_code != 0:
            detail = err or (val.get("stderr") if isinstance(val, dict) else "") or f"exit {exit_code}"
            return [], f"Could not finalize {name} on host: {detail.strip()}"
        resolved = ""
        if isinstance(val, dict):
            lines = [ln.strip() for ln in (val.get("stdout") or "").splitlines() if ln.strip()]
            resolved = lines[-1] if lines else ""
        elif isinstance(val, str):
            lines = [ln.strip() for ln in val.splitlines() if ln.strip()]
            resolved = lines[-1] if lines else ""
        staged_remote.append(
            {
                "name": name,
                "path": resolved or remote_dest,
                "is_image": bool(att.get("is_image")),
            }
        )
    return staged_remote, None


def format_prompt_with_attachments(user_msg, attachments):
    body = (user_msg or "").strip()
    if not attachments:
        return body
    lines = [body or "Please inspect the attached file(s).", "", "Attached files:"]
    for att in attachments:
        name = att.get("name") or "attachment"
        path = att.get("path") or ""
        if path:
            lines.append(f"- {name}: {path}")
        else:
            lines.append(f"- {name}")
    return "\n".join(lines)


def copy_avatar_photo(bot_id, src_path):
    if not src_path or not os.path.isfile(src_path):
        return None, "Selected image file not found."
    ext = os.path.splitext(src_path)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        return None, "Choose a PNG, JPG, WEBP, or GIF image."
    try:
        size = os.path.getsize(src_path)
    except OSError as exc:
        return None, str(exc)
    if size <= 0 or size > MAX_AVATAR_BYTES:
        return None, "Image must be under 10 MB."
    safe_id = sanitize_id(bot_id) or f"bot_{uuid.uuid4().hex[:8]}"
    os.makedirs(AVATARS_DIR, exist_ok=True)
    prefix = f"{safe_id}-"
    try:
        for existing in os.listdir(AVATARS_DIR):
            if existing.startswith(prefix) or existing.startswith(f"{safe_id}."):
                try:
                    os.remove(os.path.join(AVATARS_DIR, existing))
                except OSError:
                    pass
    except OSError:
        pass
    dst = os.path.join(AVATARS_DIR, f"{safe_id}-{now_ms()}{ext}")
    shutil.copy2(src_path, dst)
    os.chmod(dst, 0o600)
    return dst, None


def bot_form_action(ctx, bot=None, default_folder=None, default_target=None, default_name=None):
    target_val = (
        default_target
        or (bot.get("target") if bot else None)
        or ctx.get("target_id")
        or "hst_local"
    )
    default_model = (bot.get("model_account") if bot else None) or ""
    folder_val = (
        default_folder
        if default_folder is not None
        else ((bot.get("folder_id") if bot else None) or "")
    )
    name_val = (
        default_name
        if default_name is not None
        else ((bot.get("name") if bot else None) or "")
    )
    default_instructions = (bot.get("instructions") if bot else None) or ""
    action = {
        "type": "prompt_form",
        "title": f"Edit {bot.get('name') or 'bot'}" if bot else "New bot",
        "submit_label": "Save" if bot else "Create bot",
        "action_id": "save_bot",
        "fields": [
            {
                "key": "avatar",
                "label": "Photo (optional)",
                "type": "file",
                "default": (bot.get("avatar_path") or "") if bot else "",
                "placeholder": "Choose photo",
            },
            {
                "key": "name",
                "label": "Name",
                "type": "text",
                "required": True,
                "default": name_val,
                "placeholder": "e.g. Ops Assistant, PR Reviewer",
            },
            {
                "key": "folder_id",
                "label": "Project (optional)",
                "type": "project",
                "default": folder_val,
                "placeholder": "None (standalone workspace)",
            },
            {
                "key": "target",
                "label": "Host / Sandbox",
                "type": "target",
                "default": target_val,
            },
            {
                "key": "model_account",
                "label": "Agent",
                "type": "agent",
                "default": default_model,
            },
            {
                "key": "model",
                "label": "Model (optional)",
                "type": "text",
                "default": (bot.get("model") or "") if bot else "",
                "placeholder": "Leave blank for CLI default (e.g. opus, sonnet, gpt-5.4)",
            },
            {
                "key": "instructions",
                "label": "Instructions (optional)",
                "type": "multiline",
                "default": default_instructions,
                "placeholder": "Role, conventions, or standing guidance (Shift+Enter for newline)",
            },
        ],
    }
    if bot and bot.get("id"):
        action["params"] = json.dumps({"bot_id": bot["id"]})
    return action


def model_form_action(bot):
    model_account = bot.get("model_account") or "claude:default"
    cli_kind, _ = cli_kind_for_alias(model_account)
    presets = MODEL_PRESETS.get(cli_kind, [("", "Default")])
    preset_values = {value for value, _ in presets}
    current_model = (bot.get("model") or "").strip()
    if current_model in preset_values:
        preset_default = current_model
        custom_default = ""
    else:
        preset_default = ""
        custom_default = current_model

    return {
        "type": "prompt_form",
        "title": f"Model for {bot.get('name') or 'bot'}",
        "submit_label": "Apply",
        "action_id": "set_model",
        "params": json.dumps({"bot_id": bot["id"]}),
        "fields": [
            {
                "key": "model_account",
                "label": "Agent",
                "type": "agent",
                "default": model_account,
            },
            {
                "key": "model_preset",
                "label": "Model preset",
                "type": "select",
                "default": preset_default,
                "options": [{"value": value, "label": label} for value, label in presets],
            },
            {
                "key": "custom_model",
                "label": "Custom model (optional)",
                "type": "text",
                "default": custom_default,
                "placeholder": "Any model ID (overrides preset above)",
            },
        ],
    }


def composer_model_picker(bot):
    model_account = bot.get("model_account") or "claude:default"
    cli_kind, _ = cli_kind_for_alias(model_account)
    base_agent = human_agent_label(model_account)
    presets = MODEL_PRESETS.get(cli_kind, [("", "Default")])
    current_model = (bot.get("model") or "").strip()

    preset_label_by_val = {val: lbl for val, lbl in presets}
    if current_model:
        display_model = preset_label_by_val.get(current_model, current_model)
        picker_label = f"{base_agent} · {display_model}"
    else:
        picker_label = base_agent

    actions = []
    for val, lbl in presets:
        is_active = val == current_model
        prefix = "✓ " if is_active else ""
        actions.append(
            {
                "label": f"{prefix}{lbl}",
                "agent_cli": cli_kind,
                "action": {
                    "type": "run",
                    "action_id": "set_model",
                    "params": json.dumps(
                        {
                            "bot_id": bot["id"],
                            "model_account": model_account,
                            "model_preset": val,
                            "custom_model": "",
                        }
                    ),
                },
            }
        )
    actions.append(
        {
            "label": "Switch agent / custom model…",
            "action": model_form_action(bot),
        }
    )
    return cli_kind, picker_label, actions


def build_chat_view(ctx, bot, target_names, folders):
    bot_id = bot["id"]
    name = bot.get("name") or "Bot"
    info = resolve_bot_context(bot, target_names, folders)
    avatar_path = bot.get("avatar_path")
    if avatar_path and not os.path.isfile(avatar_path):
        avatar_path = None
    busy = bot_is_busy(bot)
    busy_steps = load_live_steps(bot_id, bot.get("active_run_id")) if busy else []

    raw_msgs = load_messages(bot_id)
    messages = []
    for m in raw_msgs[-80:]:
        age = format_age(m.get("ts_ms"))
        usage_label = format_usage(m.get("usage")) if m.get("role") == "assistant" else ""
        if age and usage_label:
            meta_ts = f"{age} · {usage_label}"
        else:
            meta_ts = usage_label or age
        msg_attachments = []
        for att in m.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            att_path = att.get("path")
            if att_path and not os.path.isfile(att_path):
                att_path = None
            entry = {
                "name": att.get("name") or "attachment",
                "is_image": bool(att.get("is_image")),
            }
            if att_path:
                entry["path"] = att_path
            msg_attachments.append(entry)
        msg_obj = {
            "id": m.get("id") or f"m_{len(messages)}",
            "role": m.get("role") or "assistant",
            "content": m.get("content") or "",
            "timestamp": meta_ts,
            "steps": m.get("steps") or [],
        }
        if msg_attachments:
            msg_obj["attachments"] = msg_attachments
        messages.append(msg_obj)

    header_actions = []
    if busy:
        header_actions.append(
            {
                "label": "Stop",
                "primary": True,
                "action": {
                    "type": "run",
                    "action_id": "stop_bot",
                    "params": json.dumps({"bot_id": bot_id, "run_id": bot.get("active_run_id")}),
                },
            }
        )
    if not busy:
        header_actions.append(
            {
                "label": "Refresh",
                "action": {
                    "type": "run",
                    "action_id": "open_bot",
                    "params": json.dumps({"bot_id": bot_id}),
                },
            }
        )
    header_actions.append({"label": "Edit", "action": bot_form_action(ctx, bot=bot)})
    if messages and not busy:
        header_actions.append(
            {
                "label": "Clear",
                "action": {
                    "type": "run",
                    "action_id": "clear_chat",
                    "params": json.dumps({"bot_id": bot_id}),
                },
            }
        )
    if not busy:
        header_actions.append(
            {
                "label": "Delete",
                "action": {
                    "type": "run",
                    "action_id": "delete_bot",
                    "params": json.dumps({"bot_id": bot_id}),
                },
            }
        )

    if info["project_name"]:
        empty_msg = f"{info['agent_label']} assigned to {info['project_name']} on {info['target_label']}."
    else:
        empty_msg = f"{info['agent_label']} on {info['target_label']} · persistent memory enabled."

    busy_label = None
    if busy:
        busy_label = busy_steps[-1] if busy_steps else f"{info['agent_label']} is thinking…"

    cli_kind, picker_label, picker_actions = composer_model_picker(bot)
    footer_context = (
        f"{info['target_label']} · {info['project_name']}"
        if info["project_name"]
        else info["target_label"]
    )

    return {
        "key": f"bot:{bot_id}",
        "title": name,
        "subtitle": footer_context,
        "avatar_path": avatar_path,
        "agent_cli": cli_kind,
        "messages": messages,
        "busy": busy,
        "busy_label": busy_label,
        "busy_steps": busy_steps,
        "placeholder": f"Message {name}…",
        "send_action_id": "send_message",
        "poll_action_id": "poll_chat",
        "action_params": json.dumps({"bot_id": bot_id}),
        "header_actions": header_actions,
        "composer_picker_label": picker_label,
        "composer_picker_actions": [] if busy else picker_actions,
        "empty_message": empty_msg,
    }


def build_view(
    ctx,
    bots,
    target_names,
    folders,
    open_bot_id=None,
    toast=None,
    close_chat=False,
    open_action=None,
):
    new_bot_action = bot_form_action(ctx, bot=None)
    bot_items = []
    open_chat = None

    for bot in sorted(bots, key=lambda b: not b.get("pinned")):
        bot_id = bot.get("id") or ""
        name = bot.get("name") or "Bot"
        busy = bot_is_busy(bot)
        info = resolve_bot_context(bot, target_names, folders)

        msgs = load_messages(bot_id)
        last_preview = None
        last_ts = bot.get("last_run_ms")
        if msgs:
            last_ts = msgs[-1].get("ts_ms") or last_ts
            last_text = (msgs[-1].get("content") or "").strip()
            if msgs[-1].get("role") == "assistant":
                last_text = re.sub(r"^#{1,6}\s+", "", last_text).replace("**", "").replace("`", "")
            last_text = " ".join(last_text.split())
            if last_text:
                last_preview = last_text[:52] + ("…" if len(last_text) > 52 else "")
            else:
                last_atts = msgs[-1].get("attachments") or []
                if len(last_atts) == 1:
                    last_preview = f"Attached {last_atts[0].get('name') or 'file'}"
                elif len(last_atts) > 1:
                    last_preview = f"{len(last_atts)} attachments"

        if busy:
            live = load_live_steps(bot_id, bot.get("active_run_id"))
            subtitle = live[-1] if live else "Thinking…"
            dot_tone = "accent"
        elif last_preview:
            subtitle = last_preview
            dot_tone = None
        else:
            subtitle = info["meta"]
            dot_tone = None

        avatar_path = bot.get("avatar_path")
        if avatar_path and not os.path.isfile(avatar_path):
            avatar_path = None

        age_badge = format_compact_age(last_ts) if not busy else None
        cli_kind, _ = cli_kind_for_alias(bot.get("model_account") or "claude:default")

        item = {
            "id": f"bot-{bot_id}",
            "chat_key": f"bot:{bot_id}",
            "title": name,
            "subtitle": subtitle,
            "avatar_path": avatar_path,
            "agent_cli": cli_kind,
            "on_avatar_click": {
                "type": "pick_file",
                "action_id": "set_avatar",
                "params": json.dumps({"bot_id": bot_id}),
                "prompt": f"Choose photo for {name}",
            },
            "active": bool(open_bot_id and bot_id == open_bot_id),
            "on_click": {
                "type": "run",
                "action_id": "open_bot",
                "params": json.dumps({"bot_id": bot_id}),
            },
            "pinned": bool(bot.get("pinned")),
            "actions": [
                {
                    "label": "Unpin bot" if bot.get("pinned") else "Pin bot",
                    "action": {
                        "type": "run",
                        "action_id": "unpin_bot" if bot.get("pinned") else "pin_bot",
                        "params": json.dumps({"bot_id": bot_id}),
                    },
                },
                {
                    "label": "Edit…",
                    "action": bot_form_action(ctx, bot=bot),
                }
            ],
        }
        if info["folder_id"] and not busy:
            item["actions"].append({
                "label": "Disconnect from project",
                "action": {
                    "type": "run",
                    "action_id": "disconnect_bot",
                    "params": json.dumps({"bot_id": bot_id, "folder_id": info["folder_id"]}),
                },
            })
        if age_badge:
            item["badge"] = age_badge
            item["badge_tone"] = "muted"
        if dot_tone:
            item["dot_tone"] = dot_tone
        if info["folder_id"]:
            item["folder_id"] = info["folder_id"]
        if info["folder_id"] or info["project_cwd"]:
            item["target_id"] = info["target"]
            if info["project_cwd"]:
                item["cwd"] = info["project_cwd"]
        bot_items.append(item)

        if open_bot_id and bot_id == open_bot_id:
            open_chat = build_chat_view(ctx, bot, target_names, folders)

    blocks = []
    if bot_items:
        blocks.append(
            {
                "type": "section",
                "title": "",
                "items": bot_items,
            }
        )
    else:
        blocks.append(
            {
                "type": "section",
                "title": "",
                "items": [
                    {
                        "id": "bots-create-cta",
                        "title": "Add your first bot",
                        "subtitle": "Choose a host and agent.",
                        "on_click": new_bot_action,
                    }
                ],
            }
        )

    view = {
        "title": "Bots",
        "header_actions": [
            {"label": "Add bot", "icon": "bot_plus", "action": new_bot_action},
            {
                "label": "Refresh",
                "icon": "refresh",
                "action": {"type": "run", "action_id": "refresh"},
            },
        ],
        "blocks": blocks,
        "empty_message": "No bots yet.",
    }
    if toast:
        view["toast"] = toast
    if open_chat:
        view["open_chat"] = open_chat
    if close_chat:
        view["close_chat"] = True
    if open_action:
        view["open_action"] = open_action
    return view


def short_path(raw):
    text = (raw or "").strip()
    if not text:
        return ""
    parts = [p for p in text.split("/") if p]
    if len(parts) <= 2:
        return text
    return "/".join(parts[-2:])


def summarize_tool_call(name, inp):
    tool = (name or "").strip()
    lower = tool.lower()
    args = inp if isinstance(inp, dict) else {}
    if lower in ("bash", "shell", "command", "run_command", "exec_command"):
        cmd = (args.get("command") or args.get("cmd") or "").strip().splitlines()
        head = (cmd[0] if cmd else "").strip()
        if head:
            return f"Running {head[:56]}" + ("…" if len(head) > 56 else "")
        return "Running command"
    if lower in ("read", "read_file", "view_file"):
        p = short_path(args.get("file_path") or args.get("path") or "")
        return f"Reading {p}" if p else "Reading file"
    if lower in ("edit", "edit_file", "write", "write_file", "multiedit"):
        p = short_path(args.get("file_path") or args.get("path") or "")
        return f"Editing {p}" if p else "Editing file"
    if lower in ("grep", "glob", "search", "find"):
        pat = (args.get("pattern") or args.get("query") or "").strip()
        return f"Searching {pat[:42]}" if pat else "Searching files"
    if lower in ("webfetch", "websearch", "search_web"):
        q = (args.get("query") or args.get("url") or "").strip()
        return f"Searching web: {q[:40]}" if q else "Searching web"
    return f"Using {tool}" if tool else None


def extract_step_from_event(cli_kind, ev):
    if not isinstance(ev, dict):
        return None
    if cli_kind == "claude":
        if ev.get("type") == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            content = msg.get("content") if isinstance(msg.get("content"), list) else []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    return summarize_tool_call(block.get("name"), block.get("input"))
        return None
    if cli_kind == "codex":
        item = ev.get("item") if isinstance(ev.get("item"), dict) else None
        if not item:
            return None
        itype = (item.get("type") or "").lower()
        if itype == "command_execution":
            cmd = (item.get("command") or "").strip().splitlines()
            head = (cmd[0] if cmd else "").strip()
            return f"Running {head[:56]}" + ("…" if len(head) > 56 else "") if head else "Running command"
        if itype in ("file_change", "file_edit"):
            p = short_path(item.get("path") or item.get("file_path") or "")
            return f"Editing {p}" if p else "Editing files"
        if itype == "mcp_tool_call":
            return summarize_tool_call(item.get("tool") or item.get("name"), item.get("arguments"))
        if itype == "web_search":
            q = (item.get("query") or "").strip()
            return f"Searching web: {q[:40]}" if q else "Searching web"
    if cli_kind == "antigravity" and ev.get("event") == "step_update":
        su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else None
        if not su:
            return None
        stype = (su.get("step_type") or "").lower()
        if stype in ("", "user_input", "agent_response", "thought", "thinking"):
            return None
        tool_name = su.get("tool_name") or su.get("name") or stype
        tool_input = su.get("tool_input") or su.get("input") or su.get("args")
        return summarize_tool_call(tool_name, tool_input)
    return None


def record_step(steps, label):
    if not label:
        return False
    if steps and steps[-1] == label:
        return False
    steps.append(label)
    if len(steps) > MAX_LIVE_STEPS:
        del steps[:-MAX_LIVE_STEPS]
    return True


def parse_agent_output(cli_kind, raw_stdout, raw_stderr):
    text = (raw_stdout or "").strip()
    session_id = None
    reply = None
    steps = []

    if cli_kind == "codex":
        last_msg = None
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("thread_id"):
                session_id = ev["thread_id"]
            record_step(steps, extract_step_from_event("codex", ev))
            item = ev.get("item") if isinstance(ev.get("item"), dict) else None
            if item and item.get("type") == "agent_message" and item.get("text"):
                last_msg = item["text"]
            elif ev.get("type") == "message" and ev.get("text"):
                last_msg = ev["text"]
        reply = last_msg
    elif cli_kind == "claude":
        last_assistant_text = None
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("session_id"):
                session_id = ev["session_id"]
            record_step(steps, extract_step_from_event("claude", ev))
            if ev.get("type") == "result" and isinstance(ev.get("result"), str) and ev["result"].strip():
                reply = ev["result"].strip()
            elif ev.get("type") == "assistant":
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                content = msg.get("content") if isinstance(msg.get("content"), list) else []
                parts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
                ]
                joined = "\n".join(p.strip() for p in parts if p.strip()).strip()
                if joined:
                    last_assistant_text = joined
        if not reply:
            reply = last_assistant_text
    elif cli_kind == "antigravity":
        deltas = []
        parsed_any_event = False
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            if "event" in ev:
                parsed_any_event = True
                if ev.get("conversation_id"):
                    session_id = ev["conversation_id"]
                record_step(steps, extract_step_from_event("antigravity", ev))
                ev_type = ev.get("event")
                if ev_type == "step_update":
                    su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
                    if su.get("conversation_id"):
                        session_id = su["conversation_id"]
                    if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
                        deltas.append(su["text_delta"])
                elif ev_type == "result":
                    res = ev.get("result") if isinstance(ev.get("result"), dict) else {}
                    if res.get("conversation_id"):
                        session_id = res["conversation_id"]
                    for key in ("response", "result", "error", "message", "text"):
                        val = res.get(key)
                        if isinstance(val, str) and val.strip():
                            reply = val.strip()
                            break
            else:
                if ev.get("conversation_id") or ev.get("session_id"):
                    session_id = ev.get("conversation_id") or ev.get("session_id")
                for key in ("response", "result", "text", "content", "message", "output"):
                    val = ev.get(key)
                    if isinstance(val, str) and val.strip():
                        reply = val.strip()
                        break
        if not reply and parsed_any_event and deltas:
            joined = "".join(deltas).strip()
            if joined:
                reply = joined
    else:
        parsed = None
        try:
            parsed = json.loads(text)
        except Exception:
            for line in reversed(text.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        parsed = json.loads(line)
                        break
                    except Exception:
                        continue
        if isinstance(parsed, dict):
            session_id = (
                parsed.get("session_id")
                or parsed.get("conversation_id")
                or parsed.get("sessionId")
            )
            for key in ("result", "response", "text", "content", "message", "output"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    reply = val.strip()
                    break

    if not reply:
        reply = text or (raw_stderr or "").strip()
    return reply, session_id, steps


def build_agent_argv(cli_kind, bin_name, prompt, cli_session_id, model=None, image_paths=None):
    model = (model or "").strip()
    images = [p for p in (image_paths or []) if isinstance(p, str) and p.strip()]
    if cli_kind == "claude":
        argv = [
            bin_name,
            "--dangerously-skip-permissions",
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
        ]
        if model:
            argv.extend(["--model", model])
        if cli_session_id:
            argv.extend(["--resume", cli_session_id])
        argv.append(prompt)
        return argv
    if cli_kind == "codex":
        if cli_session_id:
            argv = [
                bin_name,
                "exec",
                "resume",
                "--dangerously-bypass-approvals-and-sandbox",
                "--json",
            ]
            if model:
                argv.extend(["-m", model])
            for img_path in images:
                argv.extend(["-i", img_path])
            argv.extend([cli_session_id, prompt])
            return argv
        argv = [
            bin_name,
            "exec",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--json",
        ]
        if model:
            argv.extend(["-m", model])
        for img_path in images:
            argv.extend(["-i", img_path])
        argv.append(prompt)
        return argv
    if cli_kind == "antigravity":
        argv = [bin_name, "--dangerously-skip-permissions", "--output-format", "stream-json"]
        if model:
            argv.extend(["--model", model])
        if cli_session_id:
            argv.extend(["--resume", cli_session_id])
        argv.append(f"-p={prompt}")
        return argv
    # grok
    argv = [bin_name, "--always-approve", "--output-format", "json"]
    if model:
        argv.extend(["--model", model])
    if cli_session_id:
        argv.extend(["--resume", cli_session_id])
    argv.extend(["-p", prompt])
    return argv


def format_recent_history(messages, max_messages=6, max_chars=3000):
    if not messages:
        return ""
    recent = messages[-max_messages:]
    blocks = []
    remaining = max_chars
    for msg in recent:
        content = (msg.get("content") or "").strip()
        atts = [a.get("name") for a in (msg.get("attachments") or []) if isinstance(a, dict) and a.get("name")]
        if atts:
            att_note = f"[Attached: {', '.join(atts)}]"
            content = f"{content}\n{att_note}" if content else att_note
        if not content or remaining <= 0:
            continue
        role = "User" if msg.get("role") == "user" else "Assistant"
        if len(content) > 700:
            content = content[:697] + "…"
        entry = f"{role}: {content}"
        if len(entry) > remaining:
            entry = entry[: max(0, remaining - 1)] + "…"
        blocks.append(entry)
        remaining -= len(entry) + 2
    return "\n\n".join(blocks)


def build_system_prompt(
    bot,
    target,
    target_label,
    project_name,
    project_cwd,
    memory_path,
    memory_excerpt,
    skills,
    recent_history="",
):
    bot_name = bot.get("name") or "Bot"
    instructions = (bot.get("instructions") or "").strip()
    lines = [
        f"You are {bot_name}, a persistent assistant running inside LLMx.",
        "",
        "## Environment",
        f"- Host: {target_label} (`{target}`)",
    ]
    if project_name and project_cwd:
        lines.append(f"- Assigned project: **{project_name}** (`{project_cwd}`) — your working directory is this project.")
    else:
        lines.append("- Scope: Standalone bot workspace.")
    lines.extend(
        [
            f"- Durable memory file: `{memory_path}` (stored outside any project repo; persists across chat clears).",
            "",
            "## Operating Guidelines",
            "- Be direct, concise, and clear. Format responses in clean Markdown.",
            "- Durable memory: Whenever you learn lasting user preferences, repo conventions, host details, or recurring workflows, concisely update your `MEMORY.md` file. Never write secrets, passwords, or API tokens into `MEMORY.md`.",
            "- LLMx control: If the user asks about running sessions, hosts, or agents, use the `llmx` CLI (`llmx --help` / `llmx session ls` / `llmx mail send`).",
        ]
    )
    if skills:
        lines.append(f"- Workspace skills available in `skills/`: {', '.join(skills)}.")
    if instructions:
        lines.extend(["", "## Bot Instructions", instructions])
    if memory_excerpt:
        lines.extend(["", "## Current Durable Memory (MEMORY.md)", memory_excerpt])
    if recent_history:
        lines.extend(["", "## Recent Conversation", recent_history])
    return "\n".join(lines)


def run_local_streaming(bot_id, run_id, cli_kind, argv, cwd, env, timeout=900):
    steps = []
    stdout, stderr = bytearray(), bytearray()
    line_start = 0
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    ) as proc, selectors.DefaultSelector() as streams:
        # Drain both pipes even when the CLI writes no complete stdout line.
        streams.register(proc.stdout, selectors.EVENT_READ, stdout)
        streams.register(proc.stderr, selectors.EVENT_READ, stderr)
        try:
            while streams.get_map():
                remaining = deadline - time.monotonic()
                ready = streams.select(remaining) if remaining > 0 else []
                if not ready:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in ready:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        streams.unregister(key.fd)
                        continue
                    key.data.extend(chunk)
                    if key.data is not stdout or b"\n" not in chunk:
                        continue
                    while (end := stdout.find(b"\n", line_start)) != -1:
                        line = stdout[line_start:end].strip()
                        line_start = end + 1
                        if not line.startswith(b"{"):
                            continue
                        try:
                            step = extract_step_from_event(cli_kind, json.loads(line))
                        except (ValueError, TypeError, AttributeError):
                            continue
                        if record_step(steps, step):
                            save_live_steps(bot_id, run_id, steps)
            rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if proc.poll() is None:
                proc.kill()
    return rc, stdout.decode(errors="replace"), stderr.decode(errors="replace"), steps


def session_context(bot):
    return (bot.get("target"), bot.get("model_account"),
            bot.get("folder_id") or "", (bot.get("instructions") or "").strip())


def run_worker(bot_id, run_id):
    with bots_lock():
        bots = load_bots()
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        if not bot or bot.get("active_run_id") != run_id:
            return

        msgs = load_messages(bot_id)
        last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
        user_msg = ((last_user or {}).get("content") or "").strip()
        user_attachments = [
            a for a in ((last_user or {}).get("attachments") or []) if isinstance(a, dict)
        ]
        if not user_msg and not user_attachments:
            bot["busy"] = False
            bot["active_run_id"] = None
            bot["worker_pid"] = None
            save_bots(bots)
            clear_live_steps(bot_id)
            return

    original_context = session_context(bot)
    target_names = load_target_names(None)
    folders = load_folders(None)
    info = resolve_bot_context(bot, target_names, folders)
    target = info["target"]
    target_label = info["target_label"]
    project_name = info["project_name"]
    project_cwd = info["project_cwd"]

    model_alias = bot.get("model_account") or "claude:default"
    model_name = (bot.get("model") or "").strip() or None
    cli_kind, bin_name = cli_kind_for_alias(model_alias)
    cli_session_id = bot.get("cli_session_id")
    bot_name = bot.get("name") or "Bot"
    instructions = bot.get("instructions") or ""

    local_ws = ensure_bot_workspace(bot_id, bot_name=bot_name, instructions=instructions)
    local_memory_path = os.path.join(local_ws, "MEMORY.md")
    remote_ws_rel = f"$HOME/.llmx/bots/{sanitize_id(bot_id)}"
    remote_memory_path = f"{remote_ws_rel}/MEMORY.md"

    memory_excerpt = read_bot_memory(bot_id) if target == "hst_local" else ""
    skills = list_bot_skills(bot_id) if target == "hst_local" else []

    env = dict(os.environ)
    env["PATH"] = EXTRA_PATH
    for scrub in ("CLAUDECODE",):
        env.pop(scrub, None)

    reply = None
    new_session_id = cli_session_id
    turn_steps = []
    turn_usage = None

    def make_turn_argv(resolved_attachments):
        turn_body = format_prompt_with_attachments(user_msg, resolved_attachments)
        prompt = turn_body
        if not cli_session_id:
            sys_prompt = build_system_prompt(
                bot,
                target=target,
                target_label=target_label,
                project_name=project_name,
                project_cwd=project_cwd,
                memory_path=local_memory_path if target == "hst_local" else remote_memory_path,
                memory_excerpt=memory_excerpt,
                skills=skills,
                recent_history=format_recent_history(msgs[:-1]),
            )
            prompt = f"{sys_prompt}\n\n---\n\nUser: {turn_body}"
        image_paths = [
            a["path"]
            for a in resolved_attachments
            if a.get("is_image") and a.get("path")
        ]
        return build_agent_argv(
            cli_kind,
            bin_name,
            prompt,
            cli_session_id,
            model=model_name,
            image_paths=image_paths,
        )

    try:
        if target == "hst_local":
            resolved = shutil.which(bin_name, path=EXTRA_PATH)
            if not resolved:
                reply = (
                    f"`{bin_name}` is not installed on This Mac. "
                    f"Click **Edit** to pick another agent, or install `{bin_name}`."
                )
            else:
                local_atts = [
                    a for a in user_attachments if a.get("path") and os.path.isfile(a["path"])
                ]
                argv = make_turn_argv(local_atts)
                argv[0] = resolved
                run_cwd = project_cwd if (project_cwd and os.path.isdir(project_cwd)) else local_ws
                rc, stdout, stderr, live_steps = run_local_streaming(
                    bot_id, run_id, cli_kind, argv, run_cwd, env
                )
                reply, parsed_sid, parsed_steps = parse_agent_output(cli_kind, stdout, stderr)
                turn_usage = extract_agent_usage(cli_kind, stdout)
                turn_steps = parsed_steps or live_steps
                if parsed_sid:
                    new_session_id = parsed_sid
                if rc != 0 and not reply:
                    reply = f"`{bin_name}` exited with status {rc}."
        else:
            remote_atts = []
            if user_attachments:
                count = len(user_attachments)
                noun = "attachment" if count == 1 else "attachments"
                save_live_steps(bot_id, run_id, [f"Uploading {count} {noun} to {target_label}…"])
                remote_atts, upload_err = stage_remote_attachments(bot_id, target, user_attachments)
                if upload_err:
                    reply = upload_err
            if reply is None:
                argv = make_turn_argv(remote_atts)
                save_live_steps(
                    bot_id,
                    run_id,
                    [
                        f"Running on {target_label}"
                        + (f" ({project_name})" if project_name else "")
                    ],
                )
                quoted_cmd = " ".join(shlex.quote(a) for a in argv)
                remote_ws_expr = f"$HOME/.llmx/bots/{sanitize_id(bot_id)}"
                if project_cwd:
                    if project_cwd == "~":
                        cd_expr = 'cd "$HOME"'
                    elif project_cwd.startswith("~/"):
                        cd_expr = f'cd "$HOME/"{shlex.quote(project_cwd[2:])}'
                    else:
                        cd_expr = f"cd {shlex.quote(project_cwd)}"
                else:
                    cd_expr = f'cd "{remote_ws_expr}"'
                mem_header = shlex.quote(
                    f"# {bot_name} — Durable Memory\n\n"
                    "Keep concise, lasting notes here (preferences, repo conventions, recurring tasks).\n"
                    "Never store passwords, API keys, or secrets.\n"
                )
                remote_sh = (
                    f"{REMOTE_PATH_EXPORT} "
                    f'mkdir -p "{remote_ws_expr}/skills"; '
                    f'test -f "{remote_ws_expr}/MEMORY.md" || printf \'%s\' {mem_header} > "{remote_ws_expr}/MEMORY.md"; '
                    f"command -v {shlex.quote(bin_name)} >/dev/null 2>&1 "
                    f"|| {{ echo 'LLMX_BOT_MISSING_CLI:{bin_name}'; exit 127; }}; "
                    f"{cd_expr} && {quoted_cmd}"
                )
                ok, val, err = run_llmx(
                    None,
                    ["host", "exec", target, "--timeout-ms", "900000", "--", remote_sh],
                    timeout=930,
                )
                if not ok:
                    reply = f"Could not reach host (`{target_label}`): {err}"
                else:
                    stdout = ""
                    stderr = ""
                    exit_code = 0
                    if isinstance(val, dict):
                        stdout = val.get("stdout") or ""
                        stderr = val.get("stderr") or ""
                        exit_code = int(val.get("exit_code") or 0)
                    elif isinstance(val, str):
                        stdout = val
                    if f"LLMX_BOT_MISSING_CLI:{bin_name}" in stdout:
                        reply = (
                            f"`{bin_name}` is not installed on **{target_label}**. "
                            f"Click **Edit** to pick an agent installed on {target_label}, or install `{bin_name}` there."
                        )
                    else:
                        reply, parsed_sid, parsed_steps = parse_agent_output(cli_kind, stdout, stderr)
                        turn_usage = extract_agent_usage(cli_kind, stdout)
                        turn_steps = parsed_steps
                        if parsed_sid:
                            new_session_id = parsed_sid
                        if exit_code != 0 and not reply:
                            reply = f"`{bin_name}` exited with status {exit_code}."
    except subprocess.TimeoutExpired:
        reply = "Timed out waiting for the agent response."
    except Exception as exc:
        reply = f"Error running bot turn: {exc}"

    with bots_lock():
        # Re-load bots so edits/deletes made while thinking are never overwritten.
        bots = load_bots()
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        if not bot or bot.get("active_run_id") != run_id:
            return
        clear_live_steps(bot_id)
        append_message(
            bot_id,
            "assistant",
            reply or "(empty response)",
            steps=turn_steps,
            usage=turn_usage,
        )
        bot["busy"] = False
        bot["active_run_id"] = None
        bot["worker_pid"] = None
        bot["last_run_ms"] = now_ms()
        if new_session_id and session_context(bot) == original_context:
            bot["cli_session_id"] = new_session_id
        save_bots(bots)


def spawn_worker(ctx, bot_id, run_id):
    env = dict(os.environ)
    env["PATH"] = EXTRA_PATH
    env["LLMX_BIN"] = llmx_bin(ctx)
    env["LLMX_EXT_DATA_DIR"] = DATA_DIR
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--worker", bot_id, run_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    return proc.pid


def encode_view(view):
    # json.dumps escapes non-ASCII text, so each output character is one byte.
    encoded = json.dumps(view, separators=(",", ":"))
    if len(encoded) <= MAX_VIEW_BYTES:
        return encoded

    # Preserve the newest turns and their controls. Never rewrite the chat log.
    chat = view.get("open_chat") or {}
    messages = chat.get("messages", [])
    while len(encoded) > MAX_VIEW_BYTES and len(messages) > 1:
        del messages[:len(messages) // 2]
        encoded = json.dumps(view, separators=(",", ":"))
    if len(encoded) > MAX_VIEW_BYTES and messages and len(messages[-1]["content"]) > 16000:
        messages[-1]["content"] = messages[-1]["content"][:16000] + "\n… (truncated)"
        encoded = json.dumps(view, separators=(",", ":"))
    if len(encoded) > MAX_VIEW_BYTES:
        # Large form defaults can exceed the limit even without the transcript.
        view["blocks"] = []
        chat["header_actions"] = [a for a in chat.get("header_actions", []) if a["label"] != "Edit"]
        view["toast"] = "The Bots view is too large. Some controls are hidden."
        encoded = json.dumps(view, separators=(",", ":"))
    if len(encoded) > MAX_VIEW_BYTES:
        return json.dumps({"title": "Bots", "blocks": [], "toast": "The Bots view is too large."})
    return encoded


def main():
    migrate_legacy_data_if_needed()
    if len(sys.argv) >= 4 and sys.argv[1] == "--worker":
        run_worker(sys.argv[2], sys.argv[3])
        return

    raw_in = sys.stdin.read().strip()
    ctx = json.loads(raw_in) if raw_in else {}
    action = ctx.get("action_id") or "refresh"
    params_raw = ctx.get("params")
    params = {}
    if isinstance(params_raw, str) and params_raw.strip():
        try:
            params = json.loads(params_raw)
        except Exception:
            params = {}
    elif isinstance(params_raw, dict):
        params = params_raw

    target_names = load_target_names(ctx)
    folders = load_folders(ctx)
    with bots_lock():
        view, status = handle_action(ctx, action, params, target_names, folders)
    sys.stdout.write(encode_view(view))
    return status


def handle_action(ctx, action, params, target_names, folders):
    bots = load_bots()
    status = 0
    toast = None
    open_bot_id = None
    close_chat = False
    open_action = None

    if action == "new_bot":
        folder_id = (params.get("folder_id") or "").strip()
        target = (params.get("target") or ctx.get("target_id") or "hst_local").strip()
        cwd = (params.get("cwd") or ctx.get("cwd") or "").strip()
        if not folder_id and cwd:
            for fid, f in folders.items():
                if f.get("target_id") == target and f.get("cwd") == cwd:
                    folder_id = fid
                    break
        if not folder_id and cwd:
            proj_name = (params.get("project_name") or "").strip() or os.path.basename(cwd.rstrip("/")) or "project"
            ok_new, created, _ = run_llmx(
                ctx,
                ["folder", "new", "--name", proj_name, "--target", target, "--cwd", cwd],
                timeout=8,
            )
            if ok_new and isinstance(created, dict) and created.get("id"):
                folder_id = created["id"]
                folders[folder_id] = {
                    "id": folder_id,
                    "name": created.get("name") or proj_name,
                    "target_id": created.get("target_id") or target,
                    "cwd": created.get("cwd") or cwd,
                }
        open_action = bot_form_action(
            ctx,
            bot=None,
            default_folder=folder_id,
            default_target=target,
        )

    elif action == "save_bot":
        bot_id = sanitize_id(params.get("bot_id") or "")
        name = (params.get("name") or "").strip() or f"Bot {len(bots) + 1}"
        folder_id = (params.get("folder_id") or "").strip()
        folder = folders.get(folder_id) if folder_id else None
        target = (folder["target_id"] if folder else None) or (params.get("target") or "").strip() or "hst_local"
        project_name = folder["name"] if folder else ""
        project_cwd = folder["cwd"] if folder else ""
        model_account = (params.get("model_account") or "").strip() or "claude:default"
        model_name, model_err = validate_model_name(params.get("model"))
        avatar_src = (params.get("avatar") or "").strip()
        instructions = (params.get("instructions") or "").strip()

        if model_err:
            toast, status = model_err, 1
            if bot_id and any(b.get("id") == bot_id for b in bots):
                open_bot_id = bot_id
        else:
            existing = next((b for b in bots if bot_id and b.get("id") == bot_id), None)
            if existing is not None:
                previous_context = session_context(existing)
                existing["name"] = name
                existing["target"] = target
                existing["folder_id"] = folder_id or None
                existing["project_name"] = project_name or None
                existing["project_cwd"] = project_cwd or None
                existing["model_account"] = model_account
                existing["model"] = model_name or None
                existing["instructions"] = instructions
                if session_context(existing) != previous_context:
                    existing["cli_session_id"] = None
                if not avatar_src:
                    existing["avatar_path"] = None
                elif avatar_src != existing.get("avatar_path"):
                    dst, err = copy_avatar_photo(existing["id"], os.path.expanduser(avatar_src))
                    if err:
                        toast = err
                    else:
                        existing["avatar_path"] = dst
                ensure_bot_workspace(existing["id"], bot_name=name, instructions=instructions)
                save_bots(bots)
                open_bot_id = existing["id"]
                toast = toast or f"Updated {name}"
            else:
                new_id = bot_id or f"bot_{uuid.uuid4().hex[:8]}"
                avatar_path = None
                if avatar_src:
                    dst, err = copy_avatar_photo(new_id, os.path.expanduser(avatar_src))
                    if err:
                        toast = err
                    else:
                        avatar_path = dst
                bot = {
                    "id": new_id,
                    "name": name,
                    "target": target,
                    "folder_id": folder_id or None,
                    "project_name": project_name or None,
                    "project_cwd": project_cwd or None,
                    "model_account": model_account,
                    "model": model_name or None,
                    "instructions": instructions,
                    "avatar_path": avatar_path,
                    "cli_session_id": None,
                    "busy": False,
                    "active_run_id": None,
                    "worker_pid": None,
                    "last_run_ms": None,
                }
                ensure_bot_workspace(new_id, bot_name=name, instructions=instructions)
                bots.append(bot)
                save_bots(bots)
                open_bot_id = new_id

    elif action == "set_model":
        bot_id = sanitize_id(params.get("bot_id") or "")
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        if not bot:
            toast, status = "Bot not found.", 1
        elif bot_is_busy(bot):
            open_bot_id = bot_id
            toast, status = "Wait for the reply or stop the bot first.", 1
        else:
            open_bot_id = bot_id
            custom_model, model_err = validate_model_name(params.get("custom_model"))
            if model_err:
                toast, status = model_err, 1
            else:
                previous_context = session_context(bot)
                old_kind, _ = cli_kind_for_alias(bot.get("model_account") or "claude:default")
                new_account = (params.get("model_account") or "").strip() or (bot.get("model_account") or "claude:default")
                new_kind, _ = cli_kind_for_alias(new_account)
                preset_model, _ = validate_model_name(params.get("model_preset"))
                if custom_model:
                    chosen_model = custom_model
                elif new_kind != old_kind:
                    allowed = {value for value, _ in MODEL_PRESETS.get(new_kind, [])}
                    chosen_model = preset_model if preset_model in allowed else ""
                else:
                    chosen_model = preset_model
                bot["model_account"] = new_account
                bot["model"] = chosen_model or None
                if session_context(bot) != previous_context:
                    bot["cli_session_id"] = None
                save_bots(bots)
                label = human_agent_label(new_account)
                toast = f"Switched to {label} ({chosen_model})" if chosen_model else f"Switched to {label} (default)"

    elif action in ("pin_bot", "unpin_bot", "disconnect_bot"):
        bot_id = sanitize_id(params.get("bot_id") or "")
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        if not bot:
            toast, status = "Bot not found.", 1
        elif action != "disconnect_bot":
            bot["pinned"] = action == "pin_bot"
            save_bots(bots)
        elif bot_is_busy(bot):
            toast, status = "Wait for the reply or stop the bot first.", 1
        elif not bot.get("folder_id") or params.get("folder_id") != bot["folder_id"]:
            toast, status = "The project changed. Refresh Bots and try again.", 1
        else:
            # Keep the host and history, but do not resume a CLI session in the previous directory.
            bot.update(folder_id=None, project_name=None, project_cwd=None, cli_session_id=None)
            save_bots(bots)
            open_bot_id = bot_id

    elif action in ("open_bot", "poll_chat"):
        bot_id = sanitize_id(params.get("bot_id") or "")
        if any(b.get("id") == bot_id for b in bots):
            open_bot_id = bot_id

    elif action == "send_message":
        bot_id = sanitize_id(params.get("bot_id") or "")
        message = (params.get("message") or "").strip()
        raw_attachments = list(ctx.get("args") or [])
        if not raw_attachments and isinstance(params.get("attachments"), list):
            raw_attachments = [a for a in params["attachments"] if isinstance(a, str)]
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        open_bot_id = bot_id if bot else None
        if not bot or (not message and not raw_attachments):
            toast = "Select a bot and enter a message."
            status = 1
        elif bot_is_busy(bot):
            toast = "Wait for the reply or stop the bot before sending."
            status = 1
        else:
            staged_attachments, att_err = stage_local_attachments(bot_id, raw_attachments)
            if att_err:
                toast = att_err
                status = 1
            else:
                run_id = uuid.uuid4().hex[:12]
                # The worker waits for this lock before reading its turn.
                try:
                    pid = spawn_worker(ctx, bot_id, run_id)
                except OSError:
                    for att in staged_attachments:
                        try:
                            os.remove(att["path"])
                        except OSError:
                            pass
                    toast = "Could not start the bot. Try again."
                    status = 1
                else:
                    clear_live_steps(bot_id)
                    append_message(bot_id, "user", message, attachments=staged_attachments)
                    bot["busy"] = True
                    bot["busy_since_ms"] = now_ms()
                    bot["active_run_id"] = run_id
                    bot["worker_pid"] = pid
                    save_bots(bots)

    elif action == "stop_bot":
        bot_id = sanitize_id(params.get("bot_id") or "")
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        open_bot_id = bot_id if bot else None
        if bot and bot_is_busy(bot) and params.get("run_id") and params["run_id"] == bot.get("active_run_id"):
            # spawn_worker starts a new session, so the worker leads its own group.
            pid = bot.get("worker_pid")
            if not isinstance(pid, int) or pid <= 1:
                toast = "Could not find the running bot."
                status = 1
            else:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except OSError:
                    toast = "Could not stop the bot. Try again."
                    status = 1
            if status == 0:
                clear_live_steps(bot_id)
                bot.update(busy=False, active_run_id=None, worker_pid=None)
                save_bots(bots)
                append_message(bot_id, "system", "Stopped.")

    elif action in ("clear_chat", "delete_bot"):
        bot_id = sanitize_id(params.get("bot_id") or "")
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        if bot and bot_is_busy(bot):
            open_bot_id = bot_id
            toast = "Wait for the reply or stop the bot first."
            status = 1
        elif bot:
            try:
                os.remove(chat_path(bot_id))
            except FileNotFoundError:
                pass
            clear_live_steps(bot_id)
            if action == "clear_chat":
                bot.update(busy=False, active_run_id=None, worker_pid=None, cli_session_id=None)
                open_bot_id = bot_id
            else:
                shutil.rmtree(os.path.join(ATTACHMENTS_DIR, sanitize_id(bot_id)), ignore_errors=True)
                bots.remove(bot)
                toast = "Deleted bot"
                close_chat = True
            save_bots(bots)

    elif action == "set_avatar":
        bot_id = sanitize_id(params.get("bot_id") or "")
        args = ctx.get("args") or []
        src = (args[0] if args else "") or params.get("path") or ""
        bot = next((b for b in bots if b.get("id") == bot_id), None)
        if bot is not None:
            dst, err = copy_avatar_photo(bot_id, src)
            if err:
                toast = err
            else:
                bot["avatar_path"] = dst
                save_bots(bots)
                toast = f"Updated photo for {bot.get('name')}"
            open_bot_id = bot_id

    view = build_view(
        ctx,
        bots,
        target_names,
        folders,
        open_bot_id=open_bot_id,
        toast=toast,
        close_chat=close_chat,
        open_action=open_action,
    )
    if action == "disconnect_bot" and status == 0:
        view["reveal_panel"] = True
    return view, status


if __name__ == "__main__":
    sys.exit(main())
