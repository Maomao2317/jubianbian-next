import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

if sys.platform == "win32" and "fcntl" not in sys.modules:
    sys.modules["fcntl"] = types.ModuleType("fcntl")

import release_cast_identity as release


class CastIdentityReleaseTests(unittest.TestCase):
    def test_rejects_production_and_unpinned_revisions(self):
        for args in (["release", "production", "a" * 40],
                     ["release", "deploy", "production", "a" * 40],
                     ["release", "deploy", "HEAD"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                release.main(args)

    def test_scope_rejects_unrelated_adaptation_change(self):
        with patch.object(release.common, "git", return_value=b"backend/app/providers.py\nbackend/app/adaptation.py\n"):
            with self.assertRaisesRegex(AssertionError, "Unexpected release files"):
                release.verify_scope("a" * 40)

    def test_active_creation_and_adaptation_jobs_block_restart(self):
        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE TABLE adaptations(job_id TEXT,job_started REAL)")
            connection.execute("CREATE TABLE creation_projects(job_id TEXT)")
            release.verify_idle(connection)
            connection.execute("INSERT INTO creation_projects VALUES('running')")
            with self.assertRaisesRegex(RuntimeError, "custom screenplay"):
                release.verify_idle(connection)
            connection.execute("DELETE FROM creation_projects")
            connection.execute("INSERT INTO adaptations VALUES('running',?)", (time.time(),))
            with self.assertRaisesRegex(RuntimeError, "adaptation"):
                release.verify_idle(connection)

    def test_rollback_pins_exact_image_and_preserves_literal_dollars(self):
        before = {"Image": "sha256:exact-running-image", "Config": {"Env": [
            "JBB_BUILD_VERSION=old-build", "LITERAL=prefix$value"]}}
        with tempfile.TemporaryDirectory() as temporary, patch.object(release.common, "run") as run, \
             patch.object(release.common, "health"), patch.object(release, "verify_runtime") as verify:
            release.rollback_runtime(before, ["docker", "compose", "-p", release.PROJECT], Path(temporary))
            overlay = Path(temporary) / "rollback-runtime.yml"
            app = json.loads(overlay.read_text())["services"]["app"]
            self.assertEqual(app["image"], before["Image"])
            self.assertEqual(app["environment"]["LITERAL"], "prefix$$value")
            self.assertIn(str(overlay), run.call_args.args[0])
            verify.assert_called_once_with(before, before["Image"], {
                "JBB_BUILD_VERSION": "old-build", "LITERAL": "prefix$value"})

    def test_batch_finalization_blocks_restart(self):
        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE TABLE tasks(status TEXT)")
            with patch.object(release, "verify_idle"):
                release.verify_all_idle(connection)
                connection.execute("INSERT INTO tasks VALUES('finalizing')")
                with self.assertRaisesRegex(RuntimeError, "finalization"):
                    release.verify_all_idle(connection)


if __name__ == "__main__":
    unittest.main()
