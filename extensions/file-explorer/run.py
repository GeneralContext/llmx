#!/usr/bin/env python3
"""LLMx starter extension: Expandable File Tree, Search & Tab Viewer (local + remote hosts)."""

import json
import os
import posixpath
import shlex
import subprocess
import sys

MAX_ENTRIES_PER_DIR = 200
MAX_TREE_ITEMS = 600
MAX_EXPANDED_DIRS = 64
MAX_TREE_DEPTH = 10
MAX_SEARCH_RESULTS = 120
MAX_TAB_LINES = 2_500
MAX_TAB_BYTES = 256_000

COMMON_IGNORED = frozenset({
    "target",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".cache",
    ".DS_Store",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".turbo",
    ".parcel-cache",
})


def run_cmd(ctx, script, timeout_sec=15):
    target_kind = ctx.get("target_kind", "local")
    cwd = ctx.get("cwd") or os.getcwd()
    if target_kind == "local":
        proc = subprocess.run(
            ["/bin/sh", "-c", script],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        return proc.returncode, proc.stdout, proc.stderr

    llmx_bin = ctx.get("llmx_bin") or os.environ.get("LLMX_BIN") or "llmx"
    target_id = ctx.get("target_id") or "local"
    proc = subprocess.run(
        [llmx_bin, "--json", "host", "exec", target_id, "--cwd", cwd, "--", script],
        capture_output=True,
        text=True,
        timeout=timeout_sec,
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


def resolve_open_target(raw_file, cwd="", target_kind="local", allow_outside=True):
    """Resolves `raw_file` for `open_tab`.

    Returns `(path, is_external, error)`:
    - Inside workspace: `(rel_path, False, None)`
    - External path (when `allow_outside` is True): `(abs_or_tilde_path, True, None)`
    - Rejected or empty: `(None, False, error_or_None)`
    """
    if not isinstance(raw_file, str):
        return None, False, None
    raw = raw_file.strip()
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None, False, None

    # Absolute path (`/mnt/nvme/...`, `/tmp/...`)
    if raw.startswith("/"):
        rel = clean_rel(raw, cwd, target_kind)
        if rel:
            return rel, False, None
        norm_abs = posixpath.normpath(raw)
        if norm_abs == "/":
            return None, False, "'/' is a directory"
        if not allow_outside:
            return (
                None,
                False,
                "Path is outside workspace (enable allow_outside_workspace in Files settings).",
            )
        return norm_abs, True, None

    # Home-relative path (`~/...`)
    if raw == "~" or raw.startswith("~/"):
        if target_kind == "local":
            expanded_home = os.path.expanduser(raw)
            rel = clean_rel(expanded_home, cwd, target_kind)
            if rel:
                return rel, False, None
        if not allow_outside:
            return (
                None,
                False,
                "Path is outside workspace (enable allow_outside_workspace in Files settings).",
            )
        suffix = posixpath.normpath(raw[2:]) if len(raw) > 2 else ""
        if suffix in ("", ".") or suffix.startswith(".."):
            return None, False, f"Invalid path '{raw}'"
        return f"~/{suffix}", True, None

    # Relative path (`src/main.rs` or `../other/file.md`)
    norm = posixpath.normpath(raw)
    if norm in ("", "."):
        return None, False, None
    if norm.startswith(".."):
        if not allow_outside:
            return (
                None,
                False,
                "Path escapes workspace (enable allow_outside_workspace in Files settings).",
            )
        if cwd:
            joined = posixpath.normpath(posixpath.join(cwd.rstrip("/"), norm))
            return joined, True, None
        return None, False, "Path escapes workspace directory"
    return norm, False, None


def clean_rel(rel, cwd="", target_kind="local"):
    if not isinstance(rel, str):
        return ""
    raw = rel.strip()
    if not raw:
        return ""
    if cwd and raw.startswith("/"):
        norm_cwd = posixpath.normpath(cwd.rstrip("/"))
        norm_raw = posixpath.normpath(raw)
        if norm_raw == norm_cwd:
            return ""
        if norm_raw.startswith(norm_cwd + "/"):
            raw = norm_raw[len(norm_cwd) + 1:]
        elif target_kind == "local":
            real_cwd = os.path.realpath(cwd)
            real_raw = os.path.realpath(raw)
            if real_raw == real_cwd:
                return ""
            if real_raw.startswith(real_cwd + os.sep):
                raw = real_raw[len(real_cwd) + 1:].replace(os.sep, "/")
            else:
                return ""
    norm = posixpath.normpath(raw.lstrip("/"))
    if norm in ("", ".") or norm.startswith(".."):
        return ""
    return norm


def ancestors_of(rel_path):
    """Returns all non-empty parent relative directories of `rel_path` from top to bottom."""
    out = []
    cur = posixpath.dirname(rel_path)
    while cur and cur not in (".", "/"):
        out.append(cur)
        nxt = posixpath.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    out.reverse()
    return out


def clean_expanded(items):
    if not isinstance(items, list):
        return []
    seen = set()
    cleaned = []
    for item in items:
        rel = clean_rel(item)
        if not rel:
            continue
        if rel.count("/") >= MAX_TREE_DEPTH:
            continue
        if rel not in seen:
            seen.add(rel)
            cleaned.append(rel)
    cleaned.sort()
    return cleaned[:MAX_EXPANDED_DIRS]


def parse_line(val):
    if val is None or val == "":
        return None
    try:
        num = int(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def escape_terminal_path(path):
    special = set(" \t\"'\\$`&|;<>()*?[]{}!#~")
    out = []
    for ch in path:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            continue
        out.append("\\" + ch if ch in special else ch)
    return "".join(out)


def resolve_local_confined(cwd, rel):
    real_cwd = os.path.realpath(cwd)
    target = os.path.realpath(os.path.join(real_cwd, rel) if rel else real_cwd)
    try:
        if os.path.commonpath([real_cwd, target]) != real_cwd:
            return None
    except ValueError:
        return None
    return target


def check_local_gitignored(cwd, rel_paths):
    if not rel_paths:
        return set()
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "--stdin"],
            cwd=cwd,
            input="\n".join(rel_paths) + "\n",
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return set()
    if proc.returncode not in (0, 1):
        return set()
    return {line.strip().rstrip("/") for line in proc.stdout.splitlines() if line.strip()}


def list_dirs_local(cwd, dirs_to_list, show_hidden):
    dir_map = {}
    all_paths = []
    root_err = None
    for rel_dir in dirs_to_list:
        full = resolve_local_confined(cwd, rel_dir)
        if full is None:
            if rel_dir == "":
                root_err = "Path escapes workspace directory"
            continue
        try:
            names = os.listdir(full)
        except OSError as exc:
            if rel_dir == "":
                root_err = str(exc)
            continue
        entries = []
        for name in names:
            if name in (".", "..", ".git"):
                continue
            if not show_hidden and name.startswith("."):
                continue
            p = os.path.join(full, name)
            is_dir = os.path.isdir(p)
            entries.append((is_dir, name))
        entries.sort(key=lambda e: (not e[0], e[1].lower()))
        entries = entries[:MAX_ENTRIES_PER_DIR]
        dir_map[rel_dir] = entries
        for _, name in entries:
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            all_paths.append(child_rel)
    if root_err is not None:
        return None, set(), root_err
    ignored = check_local_gitignored(cwd, all_paths)
    return dir_map, ignored, None


def list_dirs_remote(ctx, dirs_to_list, show_hidden):
    glob_pattern = ".[!.]* ..?* *" if show_hidden else "*"
    dir_args = " ".join(shlex.quote(d if d else ".") for d in dirs_to_list)
    script = (
        'root=$(pwd -P) || exit 1; '
        'has_git=0; '
        'if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then has_git=1; fi; '
        f'for req in {dir_args}; do '
        '  if [ "$req" = "." ]; then rel=""; else rel="$req"; fi; '
        '  if ! cur=$(cd -- "$root/$req" 2>/dev/null && pwd -P); then '
        '    [ -z "$rel" ] && exit 2; '
        '    continue; '
        '  fi; '
        '  case "$cur" in "$root"|"$root"/*) ;; *) [ -z "$rel" ] && exit 3; continue;; esac; '
        '  printf "DIR\\t%s\\0" "$rel"; '
        f'  (cd -- "$cur" && for e in {glob_pattern}; do '
        '    [ -e "$e" ] || [ -L "$e" ] || continue; '
        '    [ "$e" = ".git" ] && continue; '
        '    if [ -d "$e" ]; then printf "D\\t%s\\0" "$e"; else printf "F\\t%s\\0" "$e"; fi; '
        '  done); '
        '  if [ "$has_git" -eq 1 ]; then '
        f'    (cd -- "$cur" && for e in {glob_pattern}; do '
        '      [ -e "$e" ] || [ -L "$e" ] || continue; '
        '      [ "$e" = ".git" ] && continue; '
        '      if [ -z "$rel" ]; then printf "%s\\n" "$e"; else printf "%s/%s\\n" "$rel" "$e"; fi; '
        '    done) | git check-ignore --stdin 2>/dev/null | while IFS= read -r ig; do '
        '      printf "I\\t%s\\0" "$ig"; '
        '    done; '
        '  fi; '
        'done'
    )
    rc, out, err = run_cmd(ctx, script, timeout_sec=15)
    if rc != 0:
        return None, set(), err.strip() or "Cannot list workspace directory"

    dir_map = {}
    ignored = set()
    cur_dir = None
    for rec in out.split("\x00"):
        if "\t" not in rec:
            continue
        kind, payload = rec.split("\t", 1)
        if kind == "DIR":
            cur_dir = payload
            dir_map.setdefault(cur_dir, [])
        elif kind in ("D", "F") and cur_dir is not None:
            dir_map[cur_dir].append((kind == "D", payload))
        elif kind == "I":
            ignored.add(payload.strip().rstrip("/"))

    for key, entries in dir_map.items():
        entries.sort(key=lambda e: (not e[0], e[1].lower()))
        dir_map[key] = entries[:MAX_ENTRIES_PER_DIR]

    if "" not in dir_map:
        return None, set(), err.strip() or "Cannot open workspace root directory"
    return dir_map, ignored, None


def list_dirs_batch(ctx, dirs_to_list):
    target_kind = ctx.get("target_kind", "local")
    cwd = ctx.get("cwd") or os.getcwd()
    show_hidden = bool((ctx.get("config") or {}).get("show_hidden", True))
    unique_dirs = [""] + [d for d in dirs_to_list if d]
    if target_kind == "local":
        return list_dirs_local(cwd, unique_dirs, show_hidden)
    return list_dirs_remote(ctx, unique_dirs, show_hidden)


def search_files(ctx, query):
    needle = query.strip().lower()
    if not needle:
        return [], None
    target_kind = ctx.get("target_kind", "local")
    cwd = ctx.get("cwd") or os.getcwd()
    show_hidden = bool((ctx.get("config") or {}).get("show_hidden", True))

    if target_kind == "local":
        real_cwd = os.path.realpath(cwd)
        matches = []
        visited_dirs = 0
        for root, dirs, files in os.walk(real_cwd):
            visited_dirs += 1
            if visited_dirs > 4_000:
                break
            dirs[:] = [
                d for d in dirs
                if d != ".git"
                and d not in COMMON_IGNORED
                and (show_hidden or not d.startswith("."))
            ]
            dirs.sort(key=str.lower)
            rel_root = os.path.relpath(root, real_cwd)
            rel_root = "" if rel_root == "." else rel_root.replace(os.sep, "/")
            for name in sorted(files, key=str.lower):
                if not show_hidden and name.startswith("."):
                    continue
                rel = f"{rel_root}/{name}" if rel_root else name
                if needle in rel.lower():
                    matches.append(rel)
                    if len(matches) >= MAX_SEARCH_RESULTS:
                        return matches, None
        return matches, None

    script = (
        'if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then '
        '  git ls-files --cached --others --exclude-standard 2>/dev/null; '
        'else '
        '  find . -maxdepth 6 '
        '    \\( -name .git -o -name target -o -name node_modules -o -name .venv -o -name __pycache__ -o -name dist -o -name build \\) -prune '
        '    -o -type f -print 2>/dev/null | sed "s|^\\./||"; '
        'fi'
    )
    rc, out, err = run_cmd(ctx, script, timeout_sec=15)
    if rc != 0 and not out:
        return [], err.strip() or "Search failed"
    matches = []
    for line in out.splitlines():
        rel = clean_rel(line)
        if not rel:
            continue
        if not show_hidden and any(part.startswith(".") for part in rel.split("/")):
            continue
        if needle in rel.lower():
            matches.append(rel)
            if len(matches) >= MAX_SEARCH_RESULTS:
                break
    matches.sort(key=str.lower)
    return matches, None


def read_file(ctx, file_path, max_bytes, max_lines, external=False):
    target_kind = ctx.get("target_kind", "local")
    cwd = ctx.get("cwd") or os.getcwd()
    if target_kind == "local":
        if external:
            full = os.path.realpath(os.path.expanduser(file_path))
        else:
            full = resolve_local_confined(cwd, file_path)
            if full is None:
                return None, "Path escapes workspace directory"
        if os.path.isdir(full):
            return None, f"'{file_path}' is a directory"
        try:
            with open(full, "rb") as fh:
                raw = fh.read(max_bytes + 1)
        except OSError as exc:
            return None, str(exc)
        if b"\x00" in raw or raw.startswith(b"%PDF-"):
            return "(binary file)", None
        truncated = len(raw) > max_bytes
        text = raw[:max_bytes].decode("utf-8", errors="replace")
    else:
        if external:
            if file_path.startswith("~/"):
                p_expr = f'"$HOME/"{shlex.quote(file_path[2:])}'
            else:
                p_expr = shlex.quote(file_path)
            script = (
                f'p={p_expr}; '
                '[ -e "$p" ] || { printf "File not found\\n" >&2; exit 1; }; '
                '[ ! -d "$p" ] || { printf "Path is a directory\\n" >&2; exit 1; }; '
                f'head -c {max_bytes} -- "$p"'
            )
        else:
            qfile = shlex.quote(file_path)
            script = (
                'root=$(pwd -P) || exit 1; '
                f'p={qfile}; '
                'dir=$(dirname -- "$p") && base=$(basename -- "$p") || exit 1; '
                'real_dir=$(cd -- "$dir" 2>/dev/null && pwd -P) || { printf "Cannot access path\\n" >&2; exit 1; }; '
                'case "$real_dir" in "$root"|"$root"/*) ;; *) printf "Path escapes workspace directory\\n" >&2; exit 1 ;; esac; '
                'full="$real_dir/$base"; '
                '[ ! -L "$full" ] || { printf "Refusing symlink outside confinement check\\n" >&2; exit 1; }; '
                '[ ! -d "$full" ] || { printf "Path is a directory\\n" >&2; exit 1; }; '
                f'head -c {max_bytes} -- "$full"'
            )
        rc, out, err = run_cmd(ctx, script, timeout_sec=15)
        if rc != 0:
            return None, err.strip() or f"Cannot read '{file_path}'"
        if "\x00" in out or out.startswith("%PDF-"):
            return "(binary file)", None
        truncated = len(out.encode("utf-8", errors="ignore")) >= max_bytes
        text = out

    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    body = "\n".join(lines)
    if truncated:
        body += "\n... (file truncated)"
    return body, None


def build_tree_items(dir_map, ignored_set, expanded_set, expanded_list, active_file):
    items = []

    def walk(rel_dir, depth):
        entries = dir_map.get(rel_dir, [])
        for is_dir, name in entries:
            if len(items) >= MAX_TREE_ITEMS:
                return
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            is_dimmed = child_rel in ignored_set or name in COMMON_IGNORED
            drag_path = escape_terminal_path(child_rel)
            if is_dir:
                is_open = child_rel in expanded_set and depth < MAX_TREE_DEPTH
                items.append({
                    "id": f"dir:{child_rel}",
                    "title": name,
                    "indent": depth,
                    "chevron": is_open,
                    "icon": "folder_open" if is_open else "folder",
                    "dimmed": is_dimmed,
                    "drag_text": drag_path,
                    "on_click": {
                        "type": "run",
                        "action_id": "toggle_dir",
                        "params": json.dumps({
                            "dir": child_rel,
                            "expanded": expanded_list,
                            "active": active_file,
                        }),
                    },
                })
                if is_open:
                    walk(child_rel, depth + 1)
            else:
                items.append({
                    "id": f"file:{child_rel}",
                    "title": name,
                    "indent": depth,
                    "icon": "file",
                    "dimmed": is_dimmed,
                    "active": active_file == child_rel,
                    "drag_text": drag_path,
                    "on_click": {
                        "type": "run",
                        "action_id": "open_tab",
                        "params": json.dumps({
                            "file": child_rel,
                            "expanded": expanded_list,
                        }),
                    },
                })

    walk("", 0)
    return items


def main():
    raw = sys.stdin.read().strip()
    ctx = json.loads(raw) if raw else {}
    cwd = ctx.get("cwd") or ""
    target_kind = ctx.get("target_kind", "local")
    action_id = ctx.get("action_id") or "refresh"
    params = {}
    if ctx.get("params"):
        try:
            params = json.loads(ctx["params"]) if isinstance(ctx["params"], str) else ctx["params"]
        except Exception:
            params = {}

    expanded = clean_expanded(params.get("expanded"))
    active_file = clean_rel(params.get("active", ""), cwd, target_kind)
    allow_outside = bool((ctx.get("config") or {}).get("allow_outside_workspace", True))
    open_tab_file = None
    open_tab_external = False
    open_tab_err = None
    highlight_line = None
    search_query = ""

    if action_id in ("collapse_all", "root"):
        expanded = []
    elif action_id == "toggle_dir":
        target_dir = clean_rel(params.get("dir", ""), cwd, target_kind)
        if target_dir:
            if target_dir in expanded:
                prefix = target_dir + "/"
                expanded = [d for d in expanded if d != target_dir and not d.startswith(prefix)]
            else:
                expanded_set = set(expanded)
                for anc in ancestors_of(target_dir):
                    expanded_set.add(anc)
                expanded_set.add(target_dir)
                expanded = clean_expanded(list(expanded_set))
    elif action_id == "open_tab":
        open_tab_file, open_tab_external, open_tab_err = resolve_open_target(
            params.get("file", ""), cwd, target_kind, allow_outside
        )
        if (
            not open_tab_external
            and target_kind == "local"
            and open_tab_file
            and (open_tab_file.startswith("a/") or open_tab_file.startswith("b/"))
        ):
            direct = resolve_local_confined(cwd, open_tab_file)
            stripped = open_tab_file[2:]
            alt = resolve_local_confined(cwd, stripped)
            if (direct is None or not os.path.exists(direct)) and alt and os.path.exists(alt):
                open_tab_file = stripped
        highlight_line = parse_line(params.get("line"))
        if open_tab_file and not open_tab_external:
            active_file = open_tab_file
            expanded_set = set(expanded)
            for anc in ancestors_of(open_tab_file):
                expanded_set.add(anc)
            expanded = clean_expanded(list(expanded_set))
    elif action_id == "search":
        search_query = str(params.get("query") or "").strip()

    root_label = os.path.basename(cwd.rstrip("/")) or "."

    header_actions = []

    if not search_query and expanded:
        header_actions.append({
            "label": "Collapse",
            "action": {
                "type": "run",
                "action_id": "collapse_all",
                "params": json.dumps({"active": active_file}),
            },
        })

    header_actions.append({
        "label": "Refresh",
        "icon": "refresh",
        "action": {
            "type": "run",
            "action_id": "search" if search_query else "refresh",
            "params": json.dumps(
                {"query": search_query, "expanded": expanded, "active": active_file}
                if search_query
                else {"expanded": expanded, "active": active_file}
            ),
        },
    })

    search_bar = {
        "action_id": "search",
        "query": search_query,
        "placeholder": "Find files…",
        "params": json.dumps({"expanded": expanded, "active": active_file}),
    }

    blocks = []
    if search_query:
        matches, serr = search_files(ctx, search_query)
        subtitle = f"Search: {search_query}"
        if serr is not None:
            blocks.append({"type": "notice", "tone": "error", "text": serr})
        elif not matches:
            blocks.append({
                "type": "notice",
                "tone": "info",
                "text": f"No files matching '{search_query}'.",
            })
        else:
            search_items = []
            for rel in matches:
                parent = posixpath.dirname(rel)
                search_items.append({
                    "id": f"search:{rel}",
                    "title": posixpath.basename(rel),
                    "subtitle": parent if parent else None,
                    "icon": "file",
                    "active": active_file == rel,
                    "drag_text": escape_terminal_path(rel),
                    "on_click": {
                        "type": "run",
                        "action_id": "open_tab",
                        "params": json.dumps({
                            "file": rel,
                            "expanded": expanded,
                        }),
                    },
                })
            blocks.append({
                "type": "section",
                "title": f"Matches for \"{search_query}\"",
                "badge": str(len(search_items)),
                "items": search_items,
            })
    else:
        subtitle = root_label
        dir_map, ignored_set, err = list_dirs_batch(ctx, expanded)
        if err is not None:
            print(json.dumps({
                "title": "Files",
                "header_actions": header_actions,
                "search": search_bar,
                "blocks": [{"type": "notice", "tone": "error", "text": err}],
            }))
            return

        # Drop any expanded dirs that no longer exist on disk so state stays clean.
        live_expanded = [d for d in expanded if d in dir_map]
        items = build_tree_items(
            dir_map,
            ignored_set,
            set(live_expanded),
            live_expanded,
            active_file,
        )
        if items:
            blocks.append({
                "type": "section",
                "title": "",
                "items": items,
            })
        else:
            blocks.append({"type": "notice", "tone": "info", "text": "Directory is empty."})

    open_document = None
    open_tab_toast = None
    if open_tab_err is not None:
        blocks.insert(0, {"type": "notice", "tone": "error", "text": open_tab_err})
        open_tab_toast = open_tab_err
    elif open_tab_file:
        body, perr = read_file(
            ctx, open_tab_file, MAX_TAB_BYTES, MAX_TAB_LINES, external=open_tab_external
        )
        if (
            perr is not None
            and not open_tab_external
            and target_kind != "local"
            and (open_tab_file.startswith("a/") or open_tab_file.startswith("b/"))
        ):
            stripped = open_tab_file[2:]
            alt_body, alt_err = read_file(ctx, stripped, MAX_TAB_BYTES, MAX_TAB_LINES)
            if alt_err is None:
                open_tab_file = stripped
                body, perr = alt_body, None
        if perr is not None:
            blocks.insert(0, {"type": "notice", "tone": "error", "text": perr})
            open_tab_toast = perr
        else:
            doc_key = f"abs:{open_tab_file}" if open_tab_external else f"file:{open_tab_file}"
            doc_obj = {
                "key": doc_key,
                "title": posixpath.basename(open_tab_file) or open_tab_file,
                "subtitle": open_tab_file,
                "content": body or "(empty file)",
                "diff": False,
                "line_numbers": True,
                "path": open_tab_file,
                "reload_action_id": "open_tab",
                "reload_params": json.dumps({
                    "file": open_tab_file,
                    "line": highlight_line,
                    "expanded": expanded,
                }),
            }
            if highlight_line is not None:
                doc_obj["highlight_line"] = highlight_line
            open_document = doc_obj

    view = {
        "title": "Files",
        "header_actions": header_actions,
        "search": search_bar,
        "blocks": blocks,
        "open_document": open_document,
    }
    if open_tab_toast:
        view["toast"] = open_tab_toast
    print(json.dumps(view))


if __name__ == "__main__":
    main()
