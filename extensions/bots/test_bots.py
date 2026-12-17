"""Run with python3 -B -m unittest discover -s extensions/bots."""

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import run


class BotTurns(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        paths = patch.multiple(
            run,
            BOTS_PATH=directory.name + "/bots.jsonl",
            CHATS_DIR=directory.name + "/chats",
            WORKSPACES_DIR=directory.name + "/workspaces",
            AVATARS_DIR=directory.name + "/avatars",
            ATTACHMENTS_DIR=directory.name + "/attachments",
        )
        paths.start()
        self.addCleanup(paths.stop)
        self.spawn = self.mock(run, "spawn_worker", return_value=42)
        self.mock(run, "load_target_names", return_value={})
        self.folders = self.mock(run, "load_folders", return_value={})
        self.alive = self.mock(run, "pid_alive", return_value=True)
        self.stop = self.mock(run.os, "killpg")
        self.mock(run.os, "kill")
        self.agent = self.mock(run, "run_llmx")
        run.save_bots([{"id": key, "target": "fake"} for key in ("a", "b")])

    def mock(self, obj, name, **kwargs):
        stub = patch.object(obj, name, **kwargs)
        self.addCleanup(stub.stop)
        return stub.start()

    def action(self, message="", bot="a", action="send_message", status=0, args=None, **params):
        ctx = {"action_id": action, "params": {"bot_id": bot, "message": message, **params}}
        if args is not None:
            ctx["args"] = list(args)
        with patch("sys.argv", ["run.py"]), patch("sys.stdin", io.StringIO(json.dumps(ctx))), \
                patch("sys.stdout", io.StringIO()) as output:
            self.assertEqual(run.main(), status)
            self.assertLessEqual(len(output.getvalue().encode()), run.MAX_VIEW_BYTES)
            return json.loads(output.getvalue()).get("open_chat")

    def finish(self, bot, reply, run_id=None):
        self.agent.return_value = (True, reply, "")
        run.run_worker(bot, run_id or self.spawn.call_args.args[-1])

    def test_add_bot_opens_the_same_form_from_the_header_and_empty_list(self):
        empty = run.build_view({}, [], {}, {})
        item = empty["blocks"][0]["items"][0]
        self.assertEqual(item["title"], "Add your first bot")
        for view in (empty, run.build_view({}, run.load_bots(), {}, {})):
            add = view["header_actions"][0]
            self.assertEqual((add["label"], add["icon"]), ("Add bot", "bot_plus"))
            self.assertEqual(add["action"], item["on_click"])
            self.assertNotIn("params", add["action"])

    def test_pin_and_disconnect_keep_bot_data(self):
        bots = run.load_bots()
        bots[1].update(folder_id="docs", project_name="Docs", project_cwd="/docs",
                       cli_session_id="old", instructions="Explain changes", avatar_path="test.png")
        run.save_bots(bots)
        run.append_message("b", "user", "hello")
        self.action(bot="b", action="pin_bot")
        self.action(bot="b", action="pin_bot")
        view = run.build_view({}, run.load_bots(), {}, {})
        first = view["blocks"][0]["items"][0]
        self.assertEqual(first["id"], "bot-b")
        self.assertTrue(first["pinned"])
        self.assertEqual(first["actions"][0]["label"], "Unpin bot")
        disconnect = first["actions"][-1]["action"]
        view, status = run.handle_action({}, disconnect["action_id"], json.loads(disconnect["params"]), {}, {})
        self.assertEqual(status, 0)
        self.assertTrue(view["reveal_panel"])
        self.assertEqual(first["chat_key"], view["open_chat"]["key"])
        self.assertEqual([button["label"] for button in view["blocks"][0]["items"][0]["actions"]],
                         ["Unpin bot", "Edit…"])
        self.assertNotIn("folder_id", view["blocks"][0]["items"][0])
        self.assertEqual(view["open_chat"]["messages"][0]["content"], "hello")
        bot = run.load_bots()[1]
        for field in ("folder_id", "project_name", "project_cwd", "cli_session_id"):
            self.assertIsNone(bot[field])
        for field in ("target", "instructions", "avatar_path"):
            self.assertEqual(bot[field], bots[1][field])
        self.assertTrue(bot["pinned"])
        self.action(bot="b", action="unpin_bot")
        self.assertFalse(run.load_bots()[1]["pinned"])

    def test_list_preview_keeps_the_original_markdown_in_chat(self):
        reply = "## Setup\n\nUse **Terminal** to run `llmx`."
        run.append_message("a", "assistant", reply)
        view = run.build_view({}, run.load_bots(), {}, {}, open_bot_id="a")
        self.assertEqual(view["blocks"][0]["items"][0]["subtitle"], "Setup Use Terminal to run llmx.")
        self.assertEqual(view["open_chat"]["messages"][0]["content"], reply)

    def test_cannot_disconnect_a_different_project_or_running_bot(self):
        bots = run.load_bots()
        bots[0].update(folder_id="current", cli_session_id="active")
        run.save_bots(bots)
        self.action(action="disconnect_bot", folder_id="previous", status=1)
        self.action("Hello")
        view = run.build_view({}, run.load_bots(), {}, {})
        busy = next(row for row in view["blocks"][0]["items"] if row["id"] == "bot-a")
        self.assertNotIn("disconnect_bot", [button["action"]["action_id"] for button in busy["actions"]])
        self.action(action="disconnect_bot", folder_id="current", status=1)
        self.assertEqual(run.load_bots()[0]["folder_id"], "current")

    def test_overlap_preserves_first_reply_and_allows_another_bot(self):
        def spawn(*args):
            with open(run.BOTS_PATH + ".lock", "a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 42

        self.spawn.side_effect = spawn
        self.action("first")
        first = self.spawn.call_args.args[-1]
        before = run.load_bots()
        self.assertTrue(self.action("second", status=1)["busy"])
        self.assertEqual(run.load_bots(), before)
        self.spawn.assert_called_once()
        self.action("other", bot="b")
        self.finish("b", "other reply")
        self.assertTrue(self.action(action="poll_chat")["busy"])
        self.finish("a", "first reply", first)
        self.action("second")
        self.finish("a", "second reply")
        chat = self.action(action="open_bot")
        self.assertFalse(chat["busy"])
        self.assertEqual([m["content"] for m in chat["messages"]],
                         ["first", "first reply", "second", "second reply"])
        self.assertEqual([m["content"] for m in run.load_messages("b")],
                         ["other", "other reply"])

    def test_stop_and_retry_ignore_late_result(self):
        self.action("first")
        first = self.spawn.call_args.args[-1]

        def cancel_and_retry(*args, **kwargs):
            self.action(action="stop_bot", run_id=first)
            self.action("retry")
            run.save_live_steps("a", self.spawn.call_args.args[-1], ["Retrying"])
            run.save_live_steps("a", first, ["Old step"])
            return True, "late reply", ""

        self.agent.side_effect = cancel_and_retry
        run.run_worker("a", self.spawn.call_args.args[-1])
        self.assertEqual(run.load_live_steps("a"), ["Retrying"])
        self.agent.side_effect = None
        self.finish("a", "new reply")
        self.assertFalse(run.load_live_steps("a"))
        self.assertEqual([m["content"] for m in run.load_messages("a")],
                         ["first", "Stopped.", "retry", "new reply"])

    def test_delayed_stop_cannot_cancel_new_turn(self):
        chat = self.action("first")
        button = next(a for a in chat["header_actions"] if a["label"] == "Stop")
        old_id = json.loads(button["action"]["params"])["run_id"]
        self.assertEqual(old_id, self.spawn.call_args.args[-1])
        self.finish("a", "first reply")
        self.action("second")
        for stale in (None, old_id):
            self.assertTrue(self.action(action="stop_bot", run_id=stale)["busy"])
        self.stop.assert_not_called()
        self.finish("a", "second reply")
        self.assertEqual(run.load_messages("a")[-1]["content"], "second reply")

    def test_busy_bot_requires_stop_before_clear_or_delete(self):
        chat = self.action("first")
        self.assertEqual([a["label"] for a in chat["header_actions"]], ["Stop", "Edit"])
        before = run.load_bots()
        for action in ("clear_chat", "delete_bot"):
            self.assertTrue(self.action(action=action, status=1)["busy"])
            self.assertEqual(run.load_bots(), before)
            self.assertEqual(run.load_messages("a")[0]["content"], "first")
        run_id = self.spawn.call_args.args[-1]
        self.stop.side_effect = PermissionError()
        self.assertTrue(self.action(action="stop_bot", run_id=run_id, status=1)["busy"])
        self.stop.side_effect = None
        self.assertFalse(self.action(action="stop_bot", run_id=run_id)["busy"])
        self.stop.assert_called_with(42, run.signal.SIGTERM)
        self.assertEqual(self.action(action="clear_chat")["messages"], [])
        self.assertIsNone(self.action(action="delete_bot"))
        self.assertEqual([b["id"] for b in run.load_bots()], ["b"])

    def test_large_transcript_keeps_acknowledgement_and_full_history(self):
        long_reply = "文" * 200_000
        run.append_message("a", "assistant", long_reply)
        preview = self.action(action="open_bot")
        self.assertIn("truncated", preview["messages"][-1]["content"])
        chat = self.action("next")
        self.assertEqual(chat["messages"][-1]["content"], "next")
        self.assertTrue(chat["busy"])
        self.assertEqual(run.load_messages("a")[0]["content"], long_reply)
        self.spawn.assert_called_once()

    def test_dead_worker_does_not_block_retry(self):
        self.action("first")
        self.alive.return_value = False
        self.assertFalse(self.action(action="poll_chat")["busy"])
        self.action("retry")
        self.finish("a", "reply")
        self.assertEqual([m["content"] for m in run.load_messages("a")],
                         ["first", "retry", "reply"])

    def test_failed_spawn_does_not_commit_a_turn(self):
        self.spawn.side_effect = OSError()
        self.assertFalse(self.action("first", status=1)["busy"])
        self.assertEqual(run.load_messages("a"), [])
        self.spawn.side_effect = None
        self.assertTrue(self.action("first")["busy"])

    def test_edit_during_reply_cannot_restore_old_session(self):
        self.action("first")

        def edit(*args, **kwargs):
            with run.bots_lock():
                run.handle_action({}, "save_bot", {
                    "bot_id": "a", "name": "Docs", "folder_id": "docs",
                    "model_account": "codex:work", "instructions": "Review docs",
                }, {}, {"docs": {"target_id": "hst_local", "name": "Docs", "cwd": "/docs"}})
            return True, json.dumps({"type": "result", "result": "done", "session_id": "old"}), ""

        self.agent.side_effect = edit
        run.run_worker("a", self.spawn.call_args.args[-1])
        bot = run.load_bots()[0]
        self.assertEqual(bot["folder_id"], "docs")
        self.assertIsNone(bot.get("cli_session_id"))
        self.assertEqual(run.load_messages("a")[-1]["content"], "done")

    def test_set_model_keeps_session_within_same_agent_and_updates_subtitle(self):
        bots = run.load_bots()
        bots[0].update(model_account="claude:default", cli_session_id="ses-keep")
        run.save_bots(bots)

        chat = self.action(
            bot="a",
            action="set_model",
            model_account="claude:default",
            model_preset="opus",
            custom_model="",
        )
        bot = run.load_bots()[0]
        self.assertEqual(bot["model"], "opus")
        self.assertEqual(bot["cli_session_id"], "ses-keep")
        self.assertEqual(chat["agent_cli"], "claude")
        self.assertEqual(chat["composer_picker_label"], "Claude · Opus")
        self.assertIn("✓ Opus", [btn["label"] for btn in chat["composer_picker_actions"]])
        self.assertEqual(chat["composer_picker_actions"][0]["agent_cli"], "claude")

        # Custom model overrides preset.
        chat = self.action(
            bot="a",
            action="set_model",
            model_account="claude:default",
            model_preset="sonnet",
            custom_model="claude-opus-4-6",
        )
        self.assertEqual(run.load_bots()[0]["model"], "claude-opus-4-6")
        self.assertEqual(chat["composer_picker_label"], "Claude · claude-opus-4-6")

    def test_switching_agent_clears_incompatible_preset_and_hands_off_history(self):
        bots = run.load_bots()
        bots[0].update(model_account="claude:default", model="opus", cli_session_id="ses-claude")
        run.save_bots(bots)
        run.append_message("a", "user", "We are debugging deploy script")
        run.append_message("a", "assistant", "Found the GraphQL rate limit")

        chat = self.action(
            bot="a",
            action="set_model",
            model_account="codex:default",
            model_preset="opus",
            custom_model="",
        )
        bot = run.load_bots()[0]
        self.assertEqual(bot["model_account"], "codex:default")
        self.assertIsNone(bot["model"])
        self.assertIsNone(bot["cli_session_id"])
        self.assertEqual(chat["agent_cli"], "codex")
        self.assertEqual(chat["composer_picker_label"], "Codex")

        # Next turn passes recent conversation recap into the new agent's system prompt.
        self.action("What next?")
        self.finish("a", json.dumps({"response": "Run REST API"}))
        joined = " ".join(str(arg) for arg in self.agent.call_args.args)
        self.assertIn("Recent Conversation", joined)
        self.assertIn("Found the GraphQL rate limit", joined)

    def test_invalid_model_name_is_rejected(self):
        self.action(
            bot="a",
            action="set_model",
            status=1,
            model_account="claude:default",
            model_preset="",
            custom_model="--bad flag",
        )
        self.assertIsNone(run.load_bots()[0].get("model"))

    def test_usage_and_refresh_actions_render_in_bots_view(self):
        run.append_message(
            "a",
            "assistant",
            "All clear.",
            usage={"input_tokens": 12400, "output_tokens": 1200, "cost_usd": 0.04},
        )
        view = run.build_view({}, run.load_bots(), {}, {}, open_bot_id="a")
        self.assertEqual([a["label"] for a in view["header_actions"]], ["Add bot", "Refresh"])
        self.assertEqual(view["blocks"][0]["items"][0]["agent_cli"], "claude")
        chat = view["open_chat"]
        self.assertEqual(chat["agent_cli"], "claude")
        self.assertIn("Refresh", [a["label"] for a in chat["header_actions"]])
        self.assertIn("12.4k in · 1.2k out · $0.04", chat["messages"][-1]["timestamp"])

    def test_send_message_accepts_image_only_attachment_and_normalizes_paste_name(self):
        with tempfile.TemporaryDirectory() as src_dir:
            pasted = os.path.join(src_dir, "llmx-paste-1234-999999.png")
            with open(pasted, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nfakepng")

            chat = self.action("", args=[pasted])
            self.assertEqual(len(chat["messages"]), 1)
            msg = chat["messages"][0]
            self.assertEqual(msg["content"], "")
            self.assertEqual(len(msg["attachments"]), 1)
            att = msg["attachments"][0]
            self.assertEqual(att["name"], "image.png")
            self.assertTrue(att["is_image"])
            self.assertTrue(att["path"].startswith(run.ATTACHMENTS_DIR))
            self.assertTrue(os.path.isfile(att["path"]))
            self.assertEqual(os.stat(att["path"]).st_mode & 0o777, 0o600)

            view = run.build_view({}, run.load_bots(), {}, {})
            row = next(r for r in view["blocks"][0]["items"] if r["id"] == "bot-a")
            self.assertEqual(row["subtitle"], "Thinking…")

            run.append_message(
                "b",
                "user",
                "",
                attachments=[{"name": "image.png", "path": att["path"], "is_image": True}],
            )
            view2 = run.build_view({}, run.load_bots(), {}, {})
            row_b = next(r for r in view2["blocks"][0]["items"] if r["id"] == "bot-b")
            self.assertEqual(row_b["subtitle"], "Attached image.png")

    def test_send_message_rejects_missing_empty_or_too_many_attachments(self):
        self.action("check this", args=["/nonexistent/path/shot.png"], status=1)
        with tempfile.TemporaryDirectory() as src_dir:
            empty_file = os.path.join(src_dir, "empty.txt")
            with open(empty_file, "wb"):
                pass
            self.action("check", args=[empty_file], status=1)

            many = []
            for idx in range(run.MAX_ATTACHMENTS_PER_MSG + 1):
                p = os.path.join(src_dir, f"f{idx}.txt")
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("ok")
                many.append(p)
            self.action("too many", args=many, status=1)

    def test_codex_argv_includes_image_flags_and_remote_worker_uploads_attachments(self):
        argv_new = run.build_agent_argv("codex", "codex", "describe", None, image_paths=["/tmp/a.png"])
        self.assertIn("-i", argv_new)
        self.assertEqual(argv_new[argv_new.index("-i") + 1], "/tmp/a.png")

        argv_res = run.build_agent_argv("codex", "codex", "again", "thr_1", image_paths=["/tmp/b.jpg"])
        self.assertEqual(argv_res[argv_res.index("-i") + 1], "/tmp/b.jpg")
        self.assertEqual(argv_res[-2:], ["thr_1", "again"])

        with tempfile.TemporaryDirectory() as src_dir:
            img = os.path.join(src_dir, "screen.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nhello-remote")
            self.action("what is this?", args=[img])

            calls = []

            def fake_llmx(_ctx, cli_args, timeout=15):
                calls.append(cli_args)
                script = cli_args[-1]
                if "mv -f" in script:
                    return True, {"exit_code": 0, "stdout": "/home/ubuntu/.llmx/bots/a/attachments/screen.png\n", "stderr": ""}, None
                if "base64" in script:
                    return True, {"exit_code": 0, "stdout": "", "stderr": ""}, None
                return True, {"exit_code": 0, "stdout": json.dumps({"type": "result", "result": "Looks like a PNG."}), "stderr": ""}, None

            self.agent.side_effect = fake_llmx
            run.run_worker("a", self.spawn.call_args.args[-1])

            self.assertGreaterEqual(len(calls), 3)
            final_cmd = calls[-1][-1]
            self.assertIn("/home/ubuntu/.llmx/bots/a/attachments/screen.png", final_cmd)
            msgs = run.load_messages("a")
            self.assertEqual(msgs[-1]["role"], "assistant")
            self.assertEqual(msgs[-1]["content"], "Looks like a PNG.")


class BotStreaming(unittest.TestCase):
    def test_drain_diagnostics_and_preserve_steps(self):
        script = """import sys
sys.stderr.write("x" * 1024 * 1024)
print('{"item":{"type":"command_execution","command":"git status"}}')
print('{"item":{"type":"agent_message","text":"Done"}}')
"""
        with patch.object(run, "save_live_steps") as live:
            rc, out, err, steps = run.run_local_streaming(
                "a", "turn", "codex", [sys.executable, "-c", script], None, os.environ, timeout=10
            )
        self.assertEqual((rc, len(err)), (0, 1024 * 1024))
        self.assertEqual(steps, ["Running git status"])
        live.assert_called_once_with("a", "turn", steps)
        self.assertEqual(run.parse_agent_output("codex", out, err)[0], "Done")

    def test_timeout_without_a_complete_line(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            run.run_local_streaming(
                "a", "turn", "codex", [sys.executable, "-c", "pass"], None, os.environ, timeout=0
            )

    def test_antigravity_argv_and_stream_json_parsing(self):
        argv = run.build_agent_argv("antigravity", "agy", "hello world", "conv-123")
        self.assertEqual(
            argv,
            [
                "agy",
                "--dangerously-skip-permissions",
                "--output-format",
                "stream-json",
                "--resume",
                "conv-123",
                "-p=hello world",
            ],
        )
        stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-999"}),
            json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "run_command", "tool_name": "run_command", "input": {"command": "ls"}},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": "Hi"},
            }),
            json.dumps({
                "event": "result",
                "result": {"conversation_id": "conv-999", "status": "SUCCESS", "response": "Hi there\n"},
            }),
        ])
        reply, sid, steps = run.parse_agent_output("antigravity", stream, "")
        self.assertEqual(reply, "Hi there")
        self.assertEqual(sid, "conv-999")
        self.assertEqual(steps, ["Running ls"])

    def test_build_agent_argv_passes_model_flag(self):
        self.assertEqual(
            run.build_agent_argv("claude", "claude", "hi", "sid-1", model="opus"),
            [
                "claude",
                "--dangerously-skip-permissions",
                "-p",
                "--verbose",
                "--output-format",
                "stream-json",
                "--model",
                "opus",
                "--resume",
                "sid-1",
                "hi",
            ],
        )
        self.assertEqual(
            run.build_agent_argv("codex", "codex", "hi", None, model="gpt-5.4"),
            [
                "codex",
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--skip-git-repo-check",
                "--json",
                "-m",
                "gpt-5.4",
                "hi",
            ],
        )
        self.assertEqual(
            run.build_agent_argv("codex", "codex", "hi", "sid-2", model="o3"),
            [
                "codex",
                "exec",
                "resume",
                "--dangerously-bypass-approvals-and-sandbox",
                "--json",
                "-m",
                "o3",
                "sid-2",
                "hi",
            ],
        )
        self.assertEqual(
            run.build_agent_argv("antigravity", "agy", "hi", "conv-1", model="gemini-4-neon-high"),
            [
                "agy",
                "--dangerously-skip-permissions",
                "--output-format",
                "stream-json",
                "--model",
                "gemini-4-neon-high",
                "--resume",
                "conv-1",
                "-p=hi",
            ],
        )
        self.assertEqual(
            run.build_agent_argv("grok", "grok", "hi", None, model="grok-4"),
            ["grok", "--always-approve", "--output-format", "json", "--model", "grok-4", "-p", "hi"],
        )

    def test_extract_and_format_agent_usage(self):
        claude_out = json.dumps({
            "type": "result",
            "result": "ok",
            "total_cost_usd": 0.042,
            "usage": {"input_tokens": 1000, "cache_read_input_tokens": 11400, "output_tokens": 1200},
        })
        usage = run.extract_agent_usage("claude", claude_out)
        self.assertEqual(usage, {"input_tokens": 12400, "output_tokens": 1200, "cost_usd": 0.042})
        self.assertEqual(run.format_usage(usage), "12.4k in · 1.2k out · $0.04")

        codex_out = json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 2500, "cached_input_tokens": 500, "output_tokens": 400},
        })
        codex_usage = run.extract_agent_usage("codex", codex_out)
        self.assertEqual(codex_usage, {"input_tokens": 3000, "output_tokens": 400})
        self.assertEqual(run.format_usage(codex_usage), "3.0k in · 400 out")

        agy_out = json.dumps({
            "event": "result",
            "result": {"response": "hi", "usage": {"prompt_tokens": 800, "completion_tokens": 200}},
        })
        agy_usage = run.extract_agent_usage("antigravity", agy_out)
        self.assertEqual(run.format_usage(agy_usage), "800 in · 200 out")

    def test_migrate_legacy_data_preserves_bots_chats_and_rewrites_avatar(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext_dir = os.path.join(tmp, "ext")
            data_dir = os.path.join(tmp, "data")
            os.makedirs(os.path.join(ext_dir, "avatars"), exist_ok=True)
            os.makedirs(os.path.join(ext_dir, "chats"), exist_ok=True)
            old_avatar = os.path.join(ext_dir, "avatars", "bot-1.png")
            with open(old_avatar, "wb") as fh:
                fh.write(b"png")
            with open(os.path.join(ext_dir, "chats", "bot1.jsonl"), "w", encoding="utf-8") as fh:
                fh.write('{"role":"user","content":"hi"}\n')
            with open(os.path.join(ext_dir, "bots.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"id": "bot1", "avatar_path": old_avatar}) + "\n")

            with patch.multiple(
                run,
                EXT_DIR=ext_dir,
                DATA_DIR=data_dir,
                BOTS_PATH=os.path.join(data_dir, "bots.jsonl"),
                CHATS_DIR=os.path.join(data_dir, "chats"),
                AVATARS_DIR=os.path.join(data_dir, "avatars"),
                WORKSPACES_DIR=os.path.join(data_dir, "workspaces"),
            ):
                run.migrate_legacy_data_if_needed()
                bots = run.load_bots()
                self.assertEqual(len(bots), 1)
                self.assertEqual(bots[0]["avatar_path"], os.path.join(data_dir, "avatars", "bot-1.png"))
                self.assertTrue(os.path.isfile(bots[0]["avatar_path"]))
                self.assertTrue(os.path.isfile(os.path.join(data_dir, "chats", "bot1.jsonl")))

    def test_fresh_install_creates_missing_data_dir_before_locking(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_data = os.path.join(tmp, "nested", "data", "bots")
            with patch.multiple(
                run,
                DATA_DIR=missing_data,
                BOTS_PATH=os.path.join(missing_data, "bots.jsonl"),
                CHATS_DIR=os.path.join(missing_data, "chats"),
                AVATARS_DIR=os.path.join(missing_data, "avatars"),
                WORKSPACES_DIR=os.path.join(missing_data, "workspaces"),
            ), patch.object(run, "load_target_names", return_value={}), \
               patch.object(run, "load_folders", return_value={}), \
               patch("sys.argv", ["run.py"]), \
               patch("sys.stdin", io.StringIO(json.dumps({"action_id": "refresh"}))), \
               patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(run.main(), 0)
                view = json.loads(out.getvalue())
                self.assertEqual(view["title"], "Bots")
                self.assertTrue(os.path.isdir(missing_data))
