import sqlite3
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

if sys.platform == "win32" and "fcntl" not in sys.modules:
    sys.modules["fcntl"] = types.ModuleType("fcntl")

import release_custom_creation as release


class CustomCreationReleaseTests(unittest.TestCase):
    def test_rejects_production_and_unpinned_revisions(self):
        for args in (["release", "production", "a" * 40], ["release", "deploy", "production", "a" * 40],
                     ["release", "deploy", "HEAD"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                release.main(args)
        self.assertEqual(release.PROJECT, "jubianbian-staging")

    def test_scope_rejects_unrelated_processing_changes(self):
        with patch.object(release.common, "git", return_value=b"backend/app/processing.py\n"):
            with self.assertRaisesRegex(AssertionError, "Unexpected release files"):
                release.verify_scope("a" * 40)

    def test_active_creation_and_adaptation_jobs_block_restart(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE adaptations(job_id TEXT,job_started REAL)")
        conn.execute("CREATE TABLE creation_projects(job_id TEXT)")
        release.verify_idle(conn)
        conn.execute("INSERT INTO creation_projects VALUES('running')")
        with self.assertRaisesRegex(RuntimeError, "custom screenplay"):
            release.verify_idle(conn)
        conn.execute("DELETE FROM creation_projects")
        conn.execute("INSERT INTO adaptations VALUES('running',?)", (time.time(),))
        with self.assertRaisesRegex(RuntimeError, "adaptation"):
            release.verify_idle(conn)

    def test_deploy_requires_three_account_smoke_before_runtime_mutations(self):
        import json
        record = {"commit": "a" * 40, "build": "candidate", "checksPassed": True,
                  "modelSmoke": {"verified": True, "verifiedAccounts": 2}}
        with patch.object(release, "fetch"), patch.object(Path, "read_text", return_value=json.dumps(record)), patch.object(
            release.common, "fingerprint") as fingerprint:
            with self.assertRaises(AssertionError):
                release.deploy("a" * 40, Path("candidate"), "candidate")
            fingerprint.assert_not_called()


if __name__ == "__main__":
    unittest.main()
