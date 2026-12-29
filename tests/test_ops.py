import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

import ops


class Releases(unittest.TestCase):
    def test_web_control_is_independent_of_project_secrets(self):
        from yt2llm.authorization import GRANT, Grants

        with TemporaryDirectory() as tmp, patch.object(ops, "VIEWER", Path(tmp)), patch("builtins.print"):
            home = Path(tmp) / "oauth"
            home.mkdir()
            store = Grants(home)
            store.issue("pair", "test", 60, GRANT)
            ops.web_control("revoke", "a" * 40)
            self.assertIsNone(store.read("pair", "test"))
            with self.assertRaises(ValueError):
                ops.web_control("enable", "b" * 40)

    @patch.object(ops, "snapshot")
    @patch.object(ops.subprocess, "run")
    @patch.object(ops, "wait_ready")
    def test_failed_rollback_restores_version(self, ready, run, snapshot):
        versions = {"active": "a" * 40, "previous": "b" * 40}
        ready.side_effect = [ValueError("unhealthy"), None]
        with TemporaryDirectory() as tmp, patch.object(ops, "BASE", Path(tmp)), patch.object(
                ops, "CONFIG", Path(tmp) / "versions.json"):
            ops.write_versions(versions)
            with self.assertRaisesRegex(ValueError, "unhealthy"):
                ops.deploy("rollback", "HEAD", versions)
            self.assertEqual(json.loads(ops.CONFIG.read_text()), versions)
        self.assertEqual(ready.call_args_list, [call(versions["previous"]), call(versions["active"])])
        self.assertEqual(run.call_args_list, [call(["baiyu-service", "restart", "youtube2llm"],
                                                  check=True)] * 2)

    @patch.object(ops, "snapshot", side_effect=ValueError("test failure"))
    @patch.object(ops.subprocess, "run")
    @patch.object(ops, "write_versions")
    def test_bad_candidate_does_not_touch_running_service(self, write, run, snapshot):
        with self.assertRaisesRegex(ValueError, "test failure"):
            ops.deploy("rollback", "HEAD", {"active": "a" * 40, "previous": "b" * 40})
        write.assert_not_called()
        run.assert_not_called()
