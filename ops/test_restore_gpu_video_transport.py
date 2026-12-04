import copy
import sqlite3
import sys
import types
import unittest

try:
    import fcntl
except ModuleNotFoundError:
    sys.modules["fcntl"] = types.ModuleType("fcntl")

import restore_gpu_video_transport as release


class SafeGpuTransportRestoreTests(unittest.TestCase):
    def test_only_transport_setting_and_image_pin_can_change(self):
        old = {"services": {"app": {"image": "old-tag", "environment": {release.KEY: "1", "KEEP": "same"}, "ports": ["8000:8000"]}}}
        new = copy.deepcopy(old)
        new["services"]["app"]["image"] = "sha256:pinned"
        new["services"]["app"]["environment"][release.KEY] = "0"
        release.verify_config(old, new, "sha256:pinned")
        for key, value in (("ports", ["18000:8000"]), ("environment", {release.KEY: "0", "KEEP": "changed"})):
            bad = copy.deepcopy(new)
            bad["services"]["app"][key] = value
            with self.assertRaises(AssertionError):
                release.verify_config(old, bad, "sha256:pinned")

    def test_all_running_queued_and_finalizing_work_blocks_stop(self):
        with sqlite3.connect(":memory:") as c:
            c.execute("CREATE TABLE tasks(status,stage)")
            c.execute("CREATE TABLE creation_projects(job_id)")
            self.assertEqual(release.idle_state(c), {})
            for status, stage in (("running", "evidence_wait"), ("queued", "queued"),
                                  ("queued", "uploading"), ("paused", "uploading"),
                                  ("uploading", "uploading"), ("finalizing", "batch_finalizing")):
                with self.subTest(status=status, stage=stage):
                    c.execute("INSERT INTO tasks VALUES (?,?)", (status, stage))
                    with self.assertRaises(AssertionError):
                        release.idle_state(c)
                    c.execute("DELETE FROM tasks")
            c.execute("INSERT INTO creation_projects VALUES ('active-job')")
            with self.assertRaises(AssertionError):
                release.idle_state(c)
            c.execute("DELETE FROM creation_projects")
            c.execute("INSERT INTO tasks VALUES ('done','done')")
            self.assertEqual(release.idle_state(c), {"done": 1})


if __name__ == "__main__":
    unittest.main()
