"""Account video prices across upload transports, retries and refunds."""
import asyncio
import sqlite3
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from app import auth_store, pricing, processing, routes
import test_language_pricing as base


class AccountVideoPricingTests(base.LanguagePricingTests):
    def setUp(self):
        super().setUp()
        item = patch.object(routes, "current_user", lambda _: auth_store._get_user_by_id("owner"))
        item.start()
        self.addCleanup(item.stop)

    def set_rate(self, rate):
        with auth_store.db() as c:
            c.execute("UPDATE users SET video_points_per_minute=? WHERE id='owner'", (rate,))

    def test_account_price_all_languages_and_upload_transports(self):
        self.set_rate(8)
        with auth_store.db() as c:
            c.execute("UPDATE users SET credits=10000 WHERE id='owner'")
        for source in ("zh", "en"):
            for output in ("zh", "en", "both"):
                for transport in ("reserve", "single", "batch"):
                    with self.subTest(source=source, output=output, transport=transport):
                        before = self.balance()
                        if transport == "reserve":
                            result = self.reserve(source, output)
                            tasks = [routes.task_detail(None, u["taskId"]) for u in result["uploads"]]
                        elif transport == "single":
                            tasks = [asyncio.run(routes.create_task(None, BackgroundTasks(), self.upload(),
                                     "Episode", 31, source, output))]
                        else:
                            tasks = asyncio.run(routes.create_tasks_batch(None, [self.upload(), self.upload()],
                                              "Episode", source, output))["tasks"]
                        minutes = 1 if transport == "single" else 2
                        self.assertAlmostEqual(self.balance(), before - minutes * 8)
                        self.assertEqual(sum(t["pointsUsed"] for t in tasks), minutes * 8)
                        self.assertTrue(all(t["pointsPerMinute"] == 8 for t in tasks))

    def test_prices_are_private_to_account_and_migration_is_repeatable(self):
        with auth_store.db() as c:
            c.execute("ALTER TABLE users DROP COLUMN video_points_per_minute")
        auth_store.init_db()
        self.assertIsNone(auth_store._get_user_by_id("owner")["video_points_per_minute"])
        self.set_rate(8)
        auth_store.init_db()
        profile = auth_store._user_payload(auth_store._get_user_by_id("owner"))
        self.assertEqual((profile["videoPointsPerMinute"], profile["englishPointsPerMinute"]), (8, 8))
        with auth_store.db() as c:
            c.execute("INSERT INTO users(id,email,name,password_hash,created_at) VALUES ('other','other@example.test','Other','unused',?)",
                      (auth_store.now_iso(),))
        other = auth_store._user_payload(auth_store._get_user_by_id("other"))
        self.assertEqual((other["videoPointsPerMinute"], other["englishPointsPerMinute"]), (5, 8))
        for invalid in (0, -1, 1.5, "invalid"):
            with self.subTest(invalid=invalid), self.assertRaises(sqlite3.IntegrityError):
                self.set_rate(invalid)

    def test_captured_price_survives_changes_and_refunds_only_once(self):
        self.set_rate(8)
        result = self.reserve("zh", "zh", (20, 20, 20))
        self.assertAlmostEqual(self.balance(), 992.4)
        self.set_rate(12)
        for upload in result["uploads"]:
            task_id = upload["taskId"]
            self.assertEqual(routes.task_detail(None, task_id)["pointsPerMinute"], 8)
            asyncio.run(routes.abort_task_upload(None, task_id))
            processing._refund_task_once(task_id, "owner", 999)
        self.assertAlmostEqual(self.balance(), 1000.4)

    def test_owner_and_admin_retry_charge_owner_current_price(self):
        self.historic_task()
        with auth_store.db() as c:
            c.execute("UPDATE tasks SET source_language='zh',output_language='zh' WHERE id='old'")
        processing._refund_task_once("old", "owner", 2)
        for handler, rate in ((routes.retry_task, 8), (routes.admin_retry_task, 12)):
            self.set_rate(rate)
            before = self.balance()
            with patch.object(routes, "_require_admin", return_value={"id": "different-admin"}):
                asyncio.run(handler(None, "old", BackgroundTasks()))
            self.assertAlmostEqual(self.balance(), before - 2 * rate)
            self.assertEqual(routes.task_detail(None, "old")["pointsUsed"], 2 * rate)
            self.set_rate(20)
            with auth_store.db() as c:
                c.execute("UPDATE tasks SET status='failed',stage='failed' WHERE id='old'")
            processing._refund_task_once("old", "owner", 2)
            self.assertAlmostEqual(self.balance(), before)

    def test_insufficient_account_balance_cannot_use_default_price(self):
        self.set_rate(8)
        with auth_store.db() as c:
            c.execute("UPDATE users SET credits=7.4 WHERE id='owner'")
        with self.assertRaises(HTTPException) as caught:
            self.reserve("zh", "zh", (60,))
        self.assertEqual(caught.exception.status_code, 402)
        self.assertAlmostEqual(self.balance(), 7.4)
        self.assertEqual(pricing.language_rate("zh", "zh", {"videoPointsPerMinute": 1}), 5)
