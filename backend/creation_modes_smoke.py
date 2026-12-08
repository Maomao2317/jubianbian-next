"""Real GPT creation calls against synthetic scripts in a disposable database."""
import json
import sys
from contextlib import closing
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from app import config, creation, creation_gpt, creation_modes, creation_routes as routes
from app.auth_store import db, init_db

SOURCE = """第1集 封存的账本
1-1 日 内 云锦商号账房
人物：沈青、迟巧、赵掌柜
△沈青核对出库签单，发现柜里短了十两银子。迟巧挡住门口，把今日账本压在柜台上。
沈青：早上验收的时候，钱还是齐的。
迟巧：只有掌柜在午后开过柜。可钥匙现在在你手里，他一定会把账算到你头上。
△赵掌柜推门进来，将一张签单拍在柜台上。
赵掌柜：签的是你的名，少的也是你管的钱。天黑之前补齐，否则送官。
沈青：这张单据上的印泥还没干。今天的印章一直锁在您的抽屉里。
△赵掌柜伸手去抢，迟巧抢先用空盘盖住签单。
迟巧：既然要查，就当着东家的面查。
△门外响起车轮声。赵掌柜停在半空的手缓缓收紧。
赵掌柜：东家怎么会这时候回来？
△沈青望向门口，没有回答。"""
SECOND = """第2集 第二枚印章
2-1 夜 内 云锦商号账房
人物：沈青、迟巧、赵掌柜
△门外脚步声远去。沈青把签单放进木盒，迟巧守在柜台另一边。
赵掌柜：刚才不过是送货的车，你们想拿东家吓我？
沈青：我没说东家来了，是您自己说的。
△迟巧把另一张旧签单推到灯下，两枚印记的边缘有同样的缺口。
迟巧：上个月的亏空，也盖着这个印。
赵掌柜：旧账与你无关！
△赵掌柜撞开木椅，伸手扣住木盒。沈青没有松手。
沈青：只要您现在把十两银子放回去，我就给您留一晚时间解释。
△赵掌柜松开手，从袖中掏出钱袋。迟巧数清十两，封进钱柜。
赵掌柜：钱给你们了，木盒留下。
△窗外传来一声轻响。沈青回头，看见窗纸上露出一枚陌生印章的影子。"""


def main():
    assert config.JBB_ENVIRONMENT == "staging"
    assert str(config.DATA_DIR) == "/tmp/jbb-creation-modes-smoke"
    assert creation_gpt.configured() and creation.model_choice() == "gpt-5.6-sol"
    init_db()
    routes.init_creations()
    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO users(id,email,password_hash,name,credits,created_at) VALUES('smoke','modes@example.test','test','隔离验证',500,'now')")
    samples = []
    with patch.object(routes, "current_user", return_value={"id": "smoke"}):
        for mode in ("A", "B", "C"):
            settings = {"mode": mode}
            if mode == "B":
                settings.update(audience="女频", genre="当代职场悬疑", tags=["智斗", "职场"], highlights=["证据反击"])
            if mode == "C":
                settings.update(country="美国", background="当代纽约的小型纺织公司")
            project = routes.create_project(None, routes.ProjectInput(source_text=SOURCE + "\n\n" + SECOND))
            naming_before = {}
            for episode, country in ([(1,""),(2,"")] if mode == "A" else
                                     [(1,"美国"),(2,"美国"),(1,"日本"),(1,"美国")] if mode == "C" else [(1,"")]):
                if country:
                    settings.update(country=country, background="当代当地的小型纺织公司")
                print("REAL_GENERATION_START", mode, episode, file=sys.stderr, flush=True)
                background = BackgroundTasks()
                routes.generate(project["id"], None, routes.GenerateInput(revision=project["revision"], episode=episode,
                    settings=creation_modes.Settings.model_validate(settings),
                    notes="按目标国家统一人物姓名" if project["episodes"][episode-1].get("output") else "",
                    expected_points=20), background)
                task = background.tasks[0]
                task.func(*task.args, **task.kwargs)
                project = routes.get_project(project["id"], None)
                assert not project["error"], mode + ": " + project["error"]
                assert not project["settingsLocked"] and len(project["episodes"]) == 2
                item = project["episodes"][episode - 1]
                assert item["output"] and item["design"] and item["continuity"]
                with closing(db()) as conn:
                    job = conn.execute("SELECT * FROM creation_jobs WHERE project_id=? AND episode=? AND status='success' ORDER BY rowid DESC", (project["id"], episode)).fetchone()
                    bible = json.loads(conn.execute("SELECT bible_json FROM creation_projects WHERE id=?", (project["id"],)).fetchone()[0])
                usage = json.loads(job["usage_json"])
                names = {m["source"]:m["target"] for m in bible["mappings"] if m["kind"] == "character"}
                scope = creation_modes.naming_scope(settings)
                for name, target in naming_before.get(scope, {}).items():
                    assert names[name] == target, (mode, episode, name, target, names[name])
                if scope:
                    assert all(names[name] != name and name not in item["output"]
                               for name in ("沈青","迟巧","赵掌柜"))
                    assert all(m.get("local_name") for m in bible["mappings"]
                               if m["kind"] == "character" and not creation_modes.role_label(m["source"]))
                naming_before[scope] = names
                assert job["provider"] == "shinemoon" and job["model"] == "gpt-5.6-sol"
                assert usage["usage"]["output_tokens"] > 0 and usage["correctionPasses"] in (0, 1)
                for fmt in ("txt", "md", "docx"):
                    exported = routes.download(project["id"], None, fmt, str(episode)).body
                    assert len(exported) > 100
                samples.append(dict(mode=mode, country=country, episode=episode, screenplay=item["output"], design=item["design"],
                    doubts=item["fidelityNotes"], bible=bible, continuity=item["continuity"], usage=usage))
                print("REAL_GENERATION_OK", mode, country, episode, "chars", len(item["output"]), "names", names, file=sys.stderr, flush=True)
        try:
            routes.generate(project["id"], None, routes.GenerateInput(revision=project["revision"], episode=1), BackgroundTasks())
            raise AssertionError("Empty regeneration requirements accepted")
        except HTTPException as exc:
            assert exc.status_code == 422
        background = BackgroundTasks()
        routes.generate(project["id"], None, routes.GenerateInput(revision=project["revision"], episode=1,
            notes="隔离退款测试", expected_points=20), background)
        with patch.object(creation, "generate", side_effect=creation.CreationError("隔离模拟失败")):
            task = background.tasks[0]
            task.func(*task.args, **task.kwargs)
            task.func(*task.args, **task.kwargs)
        with closing(db()) as conn:
            balance = conn.execute("SELECT credits FROM users WHERE id='smoke'").fetchone()[0]
            refunds = conn.execute("SELECT SUM(amount) FROM credit_ledger WHERE entry_type='refund'").fetchone()[0]
            successes = conn.execute("SELECT count(*) FROM creation_jobs WHERE status='success'").fetchone()[0]
        assert balance == 360 and refunds == 20 and successes == 7
    print(json.dumps(dict(verified=True, model="gpt-5.6-sol", successfulCalls=successes,
        creditsCharged=140, refundVerified=True, exports=["txt", "md", "docx"], samples=samples), ensure_ascii=False))


if __name__ == "__main__":
    main()
