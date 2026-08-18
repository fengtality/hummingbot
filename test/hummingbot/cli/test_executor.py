import io
import json
import unittest
from contextlib import ExitStack, redirect_stdout
from unittest.mock import patch

import typer

from hummingbot.cli import bot
from hummingbot.cli.commands import executor as executor_mod
from hummingbot.cli.output import ExitCode


class GateTest(unittest.TestCase):
    def test_spawn_without_a_bot_fails_not_found(self):
        with patch.object(bot, "exists", return_value=False):
            with self.assertRaises(typer.Exit) as ctx:
                executor_mod.spawn(config='{"type": "order_executor"}', timeout=1.0, as_json=True)
        self.assertEqual(ctx.exception.exit_code, int(ExitCode.NOT_FOUND))

    def test_spawn_with_a_stopped_bot_fails_not_running(self):
        with patch.object(bot, "exists", return_value=True), \
                patch.object(bot, "running", return_value=False):
            with self.assertRaises(typer.Exit) as ctx:
                executor_mod.spawn(config='{"type": "order_executor"}', timeout=1.0, as_json=True)
        self.assertEqual(ctx.exception.exit_code, int(ExitCode.NOT_RUNNING))

    def test_spawn_rejects_bad_json_before_touching_the_engine(self):
        with self.assertRaises(typer.Exit) as ctx:
            executor_mod.spawn(config="{not json", timeout=1.0, as_json=True)
        self.assertEqual(ctx.exception.exit_code, int(ExitCode.CONFIG_ERROR))

    def test_list_with_no_bot_is_an_empty_success(self):
        buf = io.StringIO()
        with patch.object(bot, "exists", return_value=False), redirect_stdout(buf):
            executor_mod.list_(as_json=True)
        self.assertEqual(json.loads(buf.getvalue()), {"running": False, "executors": []})


class SubmitPathTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(bot, "exists", return_value=True))
        self.stack.enter_context(patch.object(bot, "running", return_value=True))

    def test_spawn_submits_and_emits_the_result(self):
        buf = io.StringIO()
        result = {"executor_id": "abc", "type": "order_executor", "controller_id": "main"}
        with patch("hummingbot.cli.commands.executor.spool.submit",
                   return_value={"ok": True, "result": result}) as submit, \
                redirect_stdout(buf):
            executor_mod.spawn(config='{"type": "order_executor", "amount": "1"}',
                               timeout=9.0, as_json=True)
        payload = submit.call_args.args[0]
        self.assertEqual(payload["op"], "spawn")
        self.assertEqual(payload["config"]["type"], "order_executor")
        self.assertEqual(submit.call_args.kwargs, {"timeout": 9.0})
        self.assertEqual(json.loads(buf.getvalue()), result)

    def test_engine_error_becomes_exit_error(self):
        with patch("hummingbot.cli.commands.executor.spool.submit",
                   return_value={"ok": False, "error": "no executor 'x'"}):
            with self.assertRaises(typer.Exit) as ctx:
                executor_mod.stop(executor_id="x", keep_position=False, timeout=1.0, as_json=True)
        self.assertEqual(ctx.exception.exit_code, int(ExitCode.ERROR))

    def test_engine_timeout_becomes_exit_timeout(self):
        with patch("hummingbot.cli.commands.executor.spool.submit",
                   side_effect=TimeoutError("engine did not answer")):
            with self.assertRaises(typer.Exit) as ctx:
                executor_mod.price(connector="c", pair="A-B", timeout=1.0, as_json=True)
        self.assertEqual(ctx.exception.exit_code, int(ExitCode.TIMEOUT))

    def test_stop_forwards_keep_position(self):
        buf = io.StringIO()
        with patch("hummingbot.cli.commands.executor.spool.submit",
                   return_value={"ok": True, "result": {"stopping": True}}) as submit, \
                redirect_stdout(buf):
            executor_mod.stop(executor_id="abc", keep_position=True, timeout=1.0, as_json=True)
        self.assertEqual(submit.call_args.args[0],
                         {"op": "stop", "executor_id": "abc", "keep_position": True})


class ListSnapshotTest(unittest.TestCase):
    def test_list_flattens_controller_buckets_from_a_fresh_snapshot(self):
        snapshot = {"executors": {"main": [
            {"id": "e1", "type": "order_executor", "is_active": True,
             "config": {"trading_pair": "ETH-USD", "side": 1}},
        ]}}
        buf = io.StringIO()
        with patch.object(bot, "exists", return_value=True), \
                patch.object(bot, "running", return_value=True), \
                patch("hummingbot.cli.commands.executor._request_fresh_snapshot") as refresh, \
                patch.object(bot, "read_status", return_value=snapshot), \
                redirect_stdout(buf):
            executor_mod.list_(as_json=True)
        refresh.assert_called_once()
        record = json.loads(buf.getvalue())
        self.assertEqual(record["count"], 1)
        self.assertEqual(record["executors"][0]["id"], "e1")
        self.assertEqual(record["executors"][0]["controller_id"], "main")


if __name__ == "__main__":
    unittest.main()
