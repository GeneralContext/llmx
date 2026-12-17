"""Run with python3 -m unittest discover -s extensions/git-changes."""

import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import run


class GitChangesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repo ' space"
        self.root.mkdir()
        env = patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": temp.name, "GIT_CONFIG_NOSYSTEM": "1",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q")
        self.paths = ["src/example.rs", "src/src/example.rs", "a [1]*", "a 1b", ":!src"]
        for path in self.paths:
            file = self.root / path
            file.parent.mkdir(exist_ok=True)
            file.write_text("old\n")
        self.git("add", "-A")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "initial")
        self.paths.append(" other dir/new ' file ")
        for index, path in enumerate(self.paths):
            file = self.root / path
            file.parent.mkdir(exist_ok=True)
            file.write_text(f"change {index}\n")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True)

    def panel(self, folder, kind, action_id="refresh", params=None, banner="", **_):
        cwd = str(self.root / folder) if kind == "local" else "~/" + folder
        ctx = dict(cwd=cwd, target_kind=kind, target_id="test",
                   action_id=action_id, params=params)
        execute = subprocess.run

        def host_exec(args, **kwargs):
            if kind == "local":
                return execute(args, **kwargs)
            self.assertEqual(args[:6], ["llmx", "--json", "host", "exec", "test", "--cwd"])
            self.assertEqual(args[7], "--")
            directory = self.root / folder if args[6] == cwd else args[6]
            if args[6] != cwd:
                self.assertEqual(directory, str(self.root))
            proc = execute(["/bin/sh", "-c", args[8]], cwd=directory, **kwargs)
            value = dict(exit_code=proc.returncode, stdout=banner + proc.stdout, stderr=proc.stderr)
            return subprocess.CompletedProcess(args, 0, json.dumps(
                {"ok": True, "data": {"type": "exec_result", "value": value}}))

        with patch.object(sys, "stdin", io.StringIO(json.dumps(ctx))), \
                patch.object(sys, "stdout", io.StringIO()) as output, \
                patch.object(subprocess, "run", side_effect=host_exec) as calls:
            run.main()
        self.assertLessEqual(calls.call_count, 1 if action_id == "refresh" else 2)
        return json.loads(output.getvalue())

    def test_row_actions(self):
        for kind, banner in (("local", ""), ("ssh", ""), ("command", "Welcome")):
            for folder in ("", "src", "src/src"):
                view = self.panel(folder, kind, banner=banner)
                changes = {row["id"]: row for row in view["blocks"][1]["items"]}
                paths = self.paths if folder == "src" else self.paths[:2]
                for index, path in enumerate(paths):
                    with self.subTest(kind=kind, folder=folder, path=path):
                        row = changes["unstaged:" + path]
                        for staged in (False, True):
                            self.assertEqual(shlex.split(row["drag_text"]),
                                             [os.path.relpath(path, folder or ".")])
                            doc = self.panel(folder, kind, banner=banner, **row["on_click"])["open_document"]
                            self.assertEqual(doc["path"], path)
                            self.assertTrue(doc["content"].startswith("diff --git "))
                            self.assertEqual([line for line in doc["content"].splitlines()
                                              if line.startswith("+change")], [f"+change {index}"])
                            view = self.panel(folder, kind, banner=banner, **row["actions"][0]["action"])
                            self.assertEqual(view["toast"], ("Unstaged " if staged else "Staged ") + path)
                            self.assertEqual(self.git("diff", "--cached", "--name-only", "-z"),
                                             "" if staged else path + "\0")
                            if not staged:
                                row, = view["blocks"][1]["items"]

    def test_inline_preview_with_banner(self):
        params = {"path": self.paths[0]}
        local = self.panel("src", "local", "diff", params)
        remote = self.panel("src", "command", "diff", params, banner="Welcome\n")
        self.assertEqual(remote, local)

    def test_missing_remote_reply(self):
        value = {"exit_code": 0, "stdout": "Welcome"}
        with patch.object(subprocess, "run") as execute:
            execute.return_value.stdout = json.dumps({"ok": True, "data": {"value": value}})
            rc, out, err = run.run_cmd({"target_kind": "command"}, "git status")
        self.assertEqual((rc, out, err), (1, "", "Missing remote Git reply"))

    def test_all_changes(self):
        self.panel("src/src", "ssh", "stage-all")
        self.assertCountEqual(self.git("diff", "--cached", "--name-only", "-z").split("\0")[:-1],
                              self.paths)
        self.panel("src/src", "ssh", "unstage-all")
        self.assertEqual(self.git("diff", "--cached"), "")

    def test_confinement(self):
        (self.root / "link").symlink_to(self.root.parent)
        for path in ("link/file", "../file", "/file"):
            view = self.panel("src", "local", "diff_tab", {"path": path, "untracked": True})
            self.assertIsNone(view["open_document"])
        self.panel("src", "ssh", "stage", {"path": "../a 1b"})
        self.assertEqual(self.git("diff", "--cached"), "")

    def test_non_utf8_diff_replaces_invalid_bytes(self):
        latin1 = self.root / "latin1.txt"
        latin1.write_bytes(b"hello\n")
        self.git("add", "latin1.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "add latin1")
        latin1.write_bytes(b"hello\ncaf\xe9 \xff\xfe\n")
        view = self.panel("src", "local", "diff_tab", {"path": "latin1.txt", "staged": False})
        self.assertIsNotNone(view["open_document"])
        self.assertIn("caf\ufffd", view["open_document"]["content"])
