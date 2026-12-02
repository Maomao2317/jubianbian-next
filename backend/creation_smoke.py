"""Exercise all three real Ark accounts with synthetic text in a disposable DB."""
import json
from contextlib import closing
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from app import config, creation, creation_routes as routes
from app.auth_store import db, init_db

SOURCE = """第1集 账房
1-1 夜 内 商号账房
人物：沈青、迟巧
△沈青翻开账册，发现货款少了十两。迟巧站在柜台前。
沈青：账册不能离开柜台。
迟巧：掌柜刚才来过。他拿走的是另一本。
△门外铜铃响起，沈青合上账册，望向门口。"""


def main():
    assert config.JBB_ENVIRONMENT == "staging" and str(config.DATA_DIR) == "/tmp/jbb-creation-smoke"
    keys = tuple(config.ARK_API_KEYS)
    assert len(keys) == 3, "Expected three existing Ark accounts"
    init_db()
    routes.init_creations()
    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO users(id,email,password_hash,name,credits,created_at) VALUES('smoke','creation-smoke@example.test','test','隔离验证',100,'now')")
    with patch.object(routes, "current_user", return_value={"id": "smoke"}):
        project = routes.create_project(None, routes.ProjectInput(source_text=SOURCE))
        quality_refunds = 0
        for index, key in enumerate(keys):
            for attempt in range(3):
                background = BackgroundTasks()
                # Fix the selected credential as well as the attempt count:
                # providers keeps its own imported account tuple.
                with patch.object(config, "ARK_API_KEYS", (key,)), patch.object(
                    creation.providers, "ark_model_account_key", return_value=key):
                    routes.generate(project["id"], None, routes.GenerateInput(revision=project["revision"], episode=1,
                        notes="加强动作的连贯性，保留全部原稿事实和场次。" if project["episodes"][0]["output"] else "", expected_points=20), background)
                    task = background.tasks[0]
                    task.func(*task.args, **task.kwargs)
                project = routes.get_project(project["id"], None)
                if not project["error"]:
                    break
                # A rejected quality result has already refunded its charge.
                # Verify a fresh user retry; never retry an unresolved response.
                if not any(word in project["error"] for word in ("遗漏", "场次", "疑似")):
                    break
                quality_refunds += 1
            assert not project["error"], "Account " + str(index + 1) + ": " + project["error"]
            output = project["episodes"][0]["output"]
            assert all(value in output for value in ("账册", "柜台", "沈青", "迟巧")), "Synthetic source facts missing"
            creation.validate_result(SOURCE, output)
        # Regeneration without notes must not charge, and saving restores read-only mode.
        try:
            routes.generate(project["id"], None, routes.GenerateInput(revision=project["revision"], episode=1), BackgroundTasks())
            raise AssertionError("Empty regeneration requirements were accepted")
        except HTTPException as exc:
            assert exc.status_code == 422
        project = routes.save_episode(project["id"], 1, None, routes.SaveInput(revision=project["revision"], content=output))
        assert project["episodes"][0]["locked"]
        for fmt in ("txt", "md", "docx"):
            exported = routes.download(project["id"], None, fmt, "1").body
            assert len(exported) > 50
        background = BackgroundTasks()
        routes.generate(project["id"], None, routes.GenerateInput(revision=project["revision"], episode=1, notes="退款回归", expected_points=20), background)
        with patch.object(creation, "generate", side_effect=creation.CreationError("隔离退款验证")):
            task = background.tasks[0]
            task.func(*task.args, **task.kwargs)
        with closing(db()) as conn:
            balance = conn.execute("SELECT credits FROM users WHERE id='smoke'").fetchone()[0]
            refunds = conn.execute("SELECT SUM(amount) FROM credit_ledger WHERE entry_type='refund'").fetchone()[0]
            successes = conn.execute("SELECT count(*) FROM creation_jobs WHERE status='success' AND usage_json!='{}'").fetchone()[0]
        assert balance == 40 and refunds == 20 * (quality_refunds + 1) and successes == 3
    print(json.dumps({"verified": True, "verifiedAccounts": 3, "model": config.ARK_CREATION_MODEL,
        "serviceTier": "flex", "successfulCalls": successes, "creditsCharged": 60, "refundVerified": True,
        "qualityRejectionsRefunded": quality_refunds,
        "exports": ["txt", "md", "docx"], "promptVersion": creation.PROMPT_VERSION}))


if __name__ == "__main__":
    main()
