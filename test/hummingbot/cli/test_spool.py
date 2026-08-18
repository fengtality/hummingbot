import json
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hummingbot.cli import bot, spool


class SpoolTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.object(bot, "bot_dir", return_value=self.tmp / "bot"))

    def test_round_trip(self):
        def engine():
            deadline = time.time() + 5
            while time.time() < deadline:
                requests = spool.drain_requests()
                for request in requests:
                    self.assertEqual(request["op"], "price")
                    spool.write_response(request["id"], {"ok": True, "result": {"mid": "1.5"}})
                    return
                time.sleep(0.02)

        t = threading.Thread(target=engine)
        t.start()
        response = spool.submit({"op": "price"}, timeout=5.0)
        t.join()
        self.assertEqual(response, {"ok": True, "result": {"mid": "1.5"}})
        # both files consumed
        self.assertEqual(list(spool.commands_dir().glob("*.json")), [])

    def test_timeout_withdraws_the_request(self):
        with self.assertRaises(TimeoutError):
            spool.submit({"op": "price"}, timeout=0.3)
        self.assertEqual(list(spool.commands_dir().glob("req-*.json")), [])

    def test_drain_is_oldest_first_and_consumes(self):
        d = spool.commands_dir()
        d.mkdir(parents=True)
        for i, req_id in enumerate(["a", "b"]):
            path = d / f"req-{req_id}.json"
            path.write_text(json.dumps({"id": req_id, "n": i}))
            ts = time.time() - (10 - i)
            import os
            os.utime(path, (ts, ts))
        requests = spool.drain_requests()
        self.assertEqual([r["id"] for r in requests], ["a", "b"])
        self.assertEqual(list(d.glob("req-*.json")), [])

    def test_prune_stale_drops_old_files_only(self):
        d = spool.commands_dir()
        d.mkdir(parents=True)
        old = d / "res-old.json"
        old.write_text("{}")
        import os
        os.utime(old, (1, 1))
        fresh = d / "res-fresh.json"
        fresh.write_text("{}")
        spool.prune_stale()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())


if __name__ == "__main__":
    unittest.main()
