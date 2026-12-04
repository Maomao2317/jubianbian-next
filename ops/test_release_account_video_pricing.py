"""Reject incorrect account identities before any price change."""
import json
import sqlite3
import sys
import types
import unittest
from unittest.mock import Mock

try:
    import fcntl
except ModuleNotFoundError:
    sys.modules["fcntl"] = types.ModuleType("fcntl")

import release_account_video_pricing as release


class AccountPriceReleaseTests(unittest.TestCase):
    def targets(self):
        return [{"email": f"fixture{i}@example.test", "name": f"Fixture{i}", "rate": 8} for i in range(3)]

    def test_reject_duplicate_accounts_or_unintended_rates(self):
        targets = self.targets()
        self.assertEqual(release.targets_at(Mock(read_text=lambda: json.dumps(targets))), targets)
        for bad in ([targets[0]] * 3, targets[:2], [dict(t, rate=5) for t in targets],
                    [dict(t, rate=True) for t in targets]):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                release.targets_at(Mock(read_text=lambda: json.dumps(bad)))

    def test_match_every_email_and_name_before_mutation(self):
        with sqlite3.connect(":memory:") as c:
            c.execute("CREATE TABLE users(id,email,name,credits)")
            for i, t in enumerate(self.targets()):
                c.execute("INSERT INTO users VALUES (?,?,?,100)", (str(i), t["email"], t["name"]))
            self.assertEqual([r["video_points_per_minute"] for r in release.account_rows(c, self.targets())], [None] * 3)
            wrong = self.targets()
            wrong[2]["name"] = "Different account"
            with self.assertRaisesRegex(AssertionError, "identity mismatch"):
                release.account_rows(c, wrong)
            self.assertEqual(c.execute("SELECT sum(credits) FROM users").fetchone()[0], 300)
            c.execute("DELETE FROM users WHERE id='2'")
            with self.assertRaisesRegex(AssertionError, "identity mismatch"):
                release.account_rows(c, self.targets())

    def test_schema_rejects_invalid_prices_and_preserves_existing_rows(self):
        with sqlite3.connect(":memory:") as c:
            c.execute("CREATE TABLE users(id,credits)")
            c.execute("INSERT INTO users VALUES ('fixture',100)")
            c.execute("ALTER TABLE users ADD COLUMN video_points_per_minute " + release.COLUMN)
            self.assertEqual(c.execute("SELECT credits,video_points_per_minute FROM users").fetchone(), (100, None))
            for invalid in (0, -8, 1.5, "invalid"):
                with self.subTest(invalid=invalid), self.assertRaises(sqlite3.IntegrityError):
                    c.execute("UPDATE users SET video_points_per_minute=?", (invalid,))


if __name__ == "__main__":
    unittest.main()
