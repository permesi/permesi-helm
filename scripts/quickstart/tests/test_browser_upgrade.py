"""Check readiness of every candidate backend before starting the real browser."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

spec = importlib.util.spec_from_file_location("browser_upgrade", Path(__file__).with_name("real-browser-upgrade.py"))
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


class BrowserUpgradeTests(unittest.TestCase):
    def test_waits_for_the_exact_revision_on_each_replica(self):
        first = Mock(port=12345)
        second = Mock(port=23456)
        responses = [("degraded", "candidate"), ("ok", "candidate"),
                     ("ok", "other"), ("ok", "candidate")]
        with patch.object(upgrade.runtime, "PortForward", side_effect=[first, second]) as forward, \
             patch.object(upgrade.time, "sleep") as sleep, \
             patch.object(upgrade, "run", side_effect=[
                 json.dumps({"status": status, "commit": revision}) for status, revision in responses
             ]) as curl:
            upgrade.wait_for_authority(["kubectl"], ["core-a", "core-b"], "root.pem", "candidate")
        self.assertEqual(forward.call_args_list, [call(["kubectl"], "pod/core-a"), call(["kubectl"], "pod/core-b")])
        self.assertEqual([req.args[0][-1] for req in curl.call_args_list],
                         [f"https://api.localhost:{port}/health" for port in (12345, 12345, 23456, 23456)])
        self.assertEqual(sleep.call_count, 2)
        first.close.assert_called_once_with()
        second.close.assert_called_once_with()

    def test_unready_replica_fails_before_browser_and_releases_its_forward(self):
        child = Mock(port=12345)
        with patch.object(upgrade.runtime, "PortForward", return_value=child), \
             patch.object(upgrade.time, "monotonic", side_effect=[0, 0, 61]), \
             patch.object(upgrade.time, "sleep"), \
             patch.object(upgrade, "run", return_value='{"status":"degraded","commit":"candidate"}'), \
             self.assertRaisesRegex(RuntimeError, "admission authority"):
            upgrade.wait_for_authority(["kubectl"], ["core-a"], "root.pem", "candidate")
        child.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
