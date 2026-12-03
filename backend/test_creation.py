import gc
import io
import json
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

from app import auth_store, creation, creation_routes as routes


SOURCE = "第1集 初见\n1-1 日 内 商号\n沈青：账册不能离开柜台。\n△沈青按住账册，伙计走进来。"
SECOND = "第2集\n2-1 夜 外 街口\n沈青：你见过掌柜吗？\n△伙计摇头。"


class CreationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(gc.collect)
        patches = [patch.object(auth_store, "DB_PATH", Path(self.temp.name) / "test.sqlite3"),
                   patch.object(routes, "current_user", return_value={"id": "owner"}),
                   patch.object(creation, "model_choice", return_value="test-model")]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        auth_store.init_db()
        with closing(auth_store.db()) as conn, conn:
            conn.execute("INSERT INTO users(id,email,password_hash,name,credits,created_at) VALUES('owner','owner@example.test','test','测试',100,'now')")
        routes.init_creations()

    def project(self, source=SOURCE):
        return routes.create_project(None, routes.ProjectInput(source_text=source))

    def credits(self):
        with closing(auth_store.db()) as conn:
            return conn.execute("SELECT credits FROM users WHERE id='owner'").fetchone()[0]

    def start(self, p, episode=1, notes=""):
        background = BackgroundTasks()
        pending = routes.generate(p["id"], None, routes.GenerateInput(revision=p["revision"], episode=episode, notes=notes, expected_points=20), background)
        return pending, background.tasks[0]

    def run_success(self, p, number=1, notes=""):
        _, task = self.start(p, number, notes)
        source = next(ep["source"] for ep in p["episodes"] if ep["number"] == number)
        result = creation.Result(screenplay=source + "\n△人物停下，彼此对视。", fidelity_notes=[])
        with patch.object(creation, "generate", return_value=(result, {"model": "test-model"})) as call:
            task.func(*task.args, **task.kwargs)
        return routes.get_project(p["id"], None), call.call_args.args[0]

    def test_success_is_committed_charged_once_and_regeneration_uses_saved_draft(self):
        p = self.project(SOURCE + "\n\n" + SECOND)
        self.assertEqual(p["title"], "剧本创作001")
        self.assertEqual(self.credits(), 100)
        pending, task = self.start(p)
        self.assertEqual(self.credits(), 80)
        self.assertEqual(routes.get_project(p["id"], None)["job"], {"episode": 1})
        with self.assertRaises(HTTPException) as exc:
            self.start(p, 2)
        self.assertEqual(exc.exception.status_code, 409)
        self.assertEqual(self.credits(), 80)
        with patch.object(creation, "generate", return_value=(creation.Result(screenplay=SOURCE, fidelity_notes=[]), {})):
            task.func(*task.args, **task.kwargs)
        p = routes.get_project(p["id"], None)
        self.assertTrue(p["episodes"][0]["locked"])
        for notes in ["", " \n "]:
            with self.assertRaises(HTTPException):
                self.start(p, notes=notes)
        self.assertEqual(self.credits(), 80)
        edited = SOURCE + "\n△沈青抬起头。"
        p = routes.save_episode(p["id"], 1, None, routes.SaveInput(revision=p["revision"], content=edited))
        p, context = self.run_success(p, notes="动作再具体一些")
        self.assertEqual(context["current_draft"], edited)
        self.assertEqual(context["source"], SOURCE)
        self.assertEqual(context["revision_notes"], "动作再具体一些")
        self.assertEqual(self.credits(), 60)
        p, context = self.run_success(p, 2)
        self.assertEqual(len(context["previous_episodes"]), 1)
        self.assertEqual(self.credits(), 40)

    def test_failure_and_expiry_refund_once_and_late_completion_cannot_replace_output(self):
        p = self.project()
        _, task = self.start(p)
        with patch.object(creation, "generate", side_effect=creation.CreationError("生成不完整，积分已退回")):
            task.func(*task.args, **task.kwargs)
            task.func(*task.args, **task.kwargs)
        p = routes.get_project(p["id"], None)
        self.assertEqual(self.credits(), 100)
        self.assertIn("不完整", p["error"])
        _, task = self.start(p)
        with closing(auth_store.db()) as conn, conn:
            conn.execute("UPDATE creation_projects SET job_started=? WHERE id=?", (time.time() - routes.LEASE_SECONDS - 1, p["id"]))
        p = routes.get_project(p["id"], None)
        self.assertIsNone(p["job"])
        self.assertEqual(self.credits(), 100)
        with patch.object(creation, "generate", return_value=(creation.Result(screenplay=SOURCE, fidelity_notes=[]), {})):
            task.func(*task.args, **task.kwargs)
        self.assertEqual(routes.get_project(p["id"], None)["episodes"][0]["output"], "")
        self.assertEqual(self.credits(), 100)

    def test_append_split_boundaries_and_export_selection(self):
        p, _ = self.run_success(self.project())
        p = routes.append_episodes(p["id"], None, routes.AppendInput(revision=p["revision"], source_text=SECOND))
        self.assertEqual([ep["number"] for ep in p["episodes"]], [1, 2])
        p, _ = self.run_success(p, 2)
        plain = routes.download(p["id"], None, "txt", "2").body.decode()
        self.assertIn("街口", plain)
        self.assertNotIn("柜台", plain)
        docx = routes.download(p["id"], None, "docx", "1").body
        with zipfile.ZipFile(io.BytesIO(docx)) as archive:
            self.assertIn("柜台", archive.read("word/document.xml").decode())
        self.assertIn("柜台", routes._read_document(docx, "script.docx"))
        self.assertEqual(routes._read_document("中文".encode("gb18030"), "script.txt"), "中文")
        with self.assertRaises(HTTPException):
            routes._read_document(b"test", "script.pdf")
        self.assertEqual([ep["number"] for ep in routes.split_episodes("第一集标题\n内容\n第二集\n内容")], [1, 2])
        for invalid in ["第81集\n内容", "第1集\n内容\n第一集\n重复", " \n "]:
            with self.assertRaises(HTTPException):
                routes.split_episodes(invalid)
        self.assertEqual(len(routes.split_episodes("\n".join(f"第{i}集\n原文" for i in range(1, 81)))), 80)

    def test_split_episodes_accepts_title_prefixed_headings_without_dialogue_false_positives(self):
        source = "\n\n".join(
            f"丧夫带娃二婚后养猪走上人生巅峰 第{i}集\n"
            f"{i}-1 日 内 场景{i}\n"
            f"人物：他说：第{i}集只是对白里的原话。\n"
            f"△人物完成第{i}集的动作。"
            for i in range(1, 11)
        )
        episodes = routes.split_episodes(source)

        self.assertEqual([episode["number"] for episode in episodes], list(range(1, 11)))
        self.assertEqual(len(episodes), 10)
        for index, episode in enumerate(episodes, 1):
            self.assertIn(f"丧夫带娃二婚后养猪走上人生巅峰 第{index}集", episode["heading"])
            self.assertIn(f"{index}-1 日 内 场景{index}", episode["source"])
            self.assertIn(f"他说：第{index}集只是对白里的原话", episode["source"])
            if index < 10:
                self.assertNotIn(f"第{index + 1}集\n", episode["source"])

        dialogue_only = "人物：他说：第1集\n这句对白不应创建分集边界。"
        parsed = routes.split_episodes(dialogue_only)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["number"], 1)
        self.assertEqual(parsed[0]["source"], dialogue_only)

    def test_ownership_stale_revision_and_invalid_changes_do_not_charge(self):
        p = self.project()
        with patch.object(routes, "current_user", return_value={"id": "other"}):
            with self.assertRaises(HTTPException) as exc:
                routes.get_project(p["id"], None)
            self.assertEqual(exc.exception.status_code, 404)
        renamed = routes.update_title(p["id"], None, routes.TitleInput(revision=p["revision"], title="新项目名"))
        with self.assertRaises(HTTPException):
            self.start(p)
        for value in [" ", SOURCE + "\n" + SECOND]:
            with self.assertRaises((HTTPException, ValidationError)):
                routes.update_source(p["id"], None, routes.SourceInput(revision=renamed["revision"], episode=1, text=value))
        self.assertEqual(self.credits(), 100)

    def test_generation_uses_flex_and_rotates_only_rejected_accounts(self):
        from app.errors import ArkError, ArkAcceptedResponseError
        response = {"output": [], "usage": {}}
        context = {
            "source": SOURCE,
            "current_draft": "旧稿中的对白表达。",
            "revision_notes": "只修改动作，保留原有对白；请优先执行本次要求。",
        }
        with patch.object(creation.config, "ARK_API_KEYS", ("fake-one", "fake-two")), patch.object(
            creation.providers, "ark_model_account_key", side_effect=["fake-one", "fake-two"]), patch.object(
            creation.providers, "ark_stream_response", side_effect=[ArkError("busy", status_code=429), response]) as stream, patch.object(
            creation.providers, "ark_response_text", return_value=creation.Result(screenplay=SOURCE, fidelity_notes=[]).model_dump_json()):
            _, metadata = creation.generate(context, "test-model")
            self.assertEqual(metadata["promptVersion"], "custom-screenplay-v3.3")
            self.assertEqual(stream.call_count, 2)
            self.assertEqual(stream.call_args.args[0]["service_tier"], "flex")
            self.assertIs(stream.call_args.args[0]["store"], False)
            system_prompt = stream.call_args.args[0]["input"][0]["content"]
            user_prompt = json.loads(stream.call_args.args[0]["input"][1]["content"])
            self.assertEqual(user_prompt["revision_notes"], context["revision_notes"])
            self.assertEqual(user_prompt["current_draft"], context["current_draft"])
            self.assertIn("revision_notes 本次明确修改要求", system_prompt)
            self.assertLess(
                system_prompt.index("revision_notes 本次明确修改要求"),
                system_prompt.index("本提示词的默认创作策略"),
            )
            self.assertLess(
                system_prompt.index("本提示词的默认创作策略"),
                system_prompt.index("current_draft 和 previous_episodes 的既有表达"),
            )
            self.assertIn("若要求“保留台词，只改动作”", system_prompt)
            self.assertIn("完成A不等于完成B", system_prompt)
            self.assertIn("新增2轮完整双向交锋", system_prompt)
            self.assertIn("原有音效、特殊画面、系统提示、VO/OS 及其信息逐项保留", system_prompt)
        with patch.object(creation.config, "ARK_API_KEYS", ("fake-one", "fake-two")), patch.object(
            creation.providers, "ark_model_account_key", return_value="fake-one"), patch.object(
            creation.providers, "ark_stream_response", side_effect=ArkAcceptedResponseError("unresolved", provider_code="timeout")) as stream:
            with self.assertRaises(creation.CreationError):
                creation.generate({"source": SOURCE}, "test-model")
            self.assertEqual(stream.call_count, 1)
        creation.validate_result(SOURCE, SOURCE + "\n△沈青转身。")
        with self.assertRaises(creation.CreationError):
            creation.validate_result(SOURCE, SOURCE.replace("1-1 日 内 商号", "1-2 夜 外 街口"))
        amount_source = SOURCE + "\n△账册中少了十两。"
        creation.validate_result(amount_source, amount_source.replace("十两", "10两"))
        with self.assertRaises(creation.CreationError):
            creation.validate_result(amount_source, amount_source.replace("十两", "九两"))
        with self.assertRaises(creation.CreationError):
            creation.validate_result(SOURCE, SOURCE.replace("沈青", "沈清"))

    def test_source_selection_rejects_empty_screenplay_and_edits_respect_project_limit(self):
        with closing(auth_store.db()) as conn, conn:
            conn.execute("""INSERT INTO tasks(id,user_id,title,file_name,stored_path,status,stage,created_at,updated_at,result_json)
                VALUES('source','owner','平台样稿','sample.mp4','','done','done','now','now','{}')""")
        with self.assertRaises(HTTPException):
            routes.get_source("source", None)
        script = {"title": "平台样稿", "scenes": [{"heading": "1-1 日 内 商号", "blocks": [
            {"type": "action", "text": "沈青按住账册。"}]}]}
        with closing(auth_store.db()) as conn, conn:
            conn.execute("UPDATE tasks SET delivery_json=? WHERE id='source'", (json.dumps(script),))
        self.assertIn("沈青按住账册", routes.get_source("source", None)["text"])
        p = self.project(SOURCE + "\n\n" + SECOND)
        with patch.object(routes, "MAX_SOURCE_CHARS", len(p["sourceText"])):
            with self.assertRaises(HTTPException) as exc:
                routes.update_source(p["id"], None, routes.SourceInput(revision=0, episode=1, text=SOURCE + "新增动作"))
            self.assertEqual(exc.exception.status_code, 413)
        self.assertEqual(routes.get_project(p["id"], None)["sourceText"], p["sourceText"])

    def test_fact_correction_keeps_one_charge_and_records_both_model_calls(self):
        source = SOURCE + "\n△账册中少了十两。"
        missing = source.replace("少了十两", "有一处不对劲")
        p = self.project(source)
        _, task = self.start(p)
        responses = [{"output_text": text, "usage": {"input_tokens": 100, "output_tokens": 50}}
                     for text in (missing, source)]
        with patch.object(creation.config, "ARK_API_KEYS", ("fake",)), patch.object(
            creation.providers, "ark_model_account_key", return_value="fake"), patch.object(
            creation.providers, "ark_stream_response", side_effect=responses) as stream, patch.object(
            creation.providers, "ark_response_text", side_effect=lambda response:
                creation.Result(screenplay=response["output_text"], fidelity_notes=[]).model_dump_json()):
            task.func(*task.args, **task.kwargs)
        p = routes.get_project(p["id"], None)
        self.assertEqual(p["episodes"][0]["output"], source)
        self.assertEqual(self.credits(), 80)
        correction = json.loads(stream.call_args.args[0]["input"][1]["content"])
        self.assertEqual(correction["validation_feedback"]["missing_numeric_details"], ["十两"])
        self.assertEqual(correction["source_fact_lines"], ["△账册中少了十两。"])
        with closing(auth_store.db()) as conn:
            usage = json.loads(conn.execute("SELECT usage_json FROM creation_jobs").fetchone()[0])
        self.assertEqual(usage["usage"]["total_tokens"], 300)
        self.assertEqual(usage["correctionPasses"], 1)

    def test_failed_or_unresolved_correction_refunds_and_never_replays(self):
        from app.errors import ArkAcceptedResponseError
        source = SOURCE + "\n△账册中少了十两。"
        missing = source.replace("少了十两", "有一处不对劲")
        response = {"usage": {"input_tokens": 100, "output_tokens": 50}}
        for second in (response, ArkAcceptedResponseError("unresolved", provider_code="timeout")):
            p = self.project(source)
            _, task = self.start(p)
            with patch.object(creation.config, "ARK_API_KEYS", ("fake", "other")), patch.object(
                creation.providers, "ark_model_account_key", return_value="fake"), patch.object(
                creation.providers, "ark_stream_response", side_effect=[response, second]) as stream, patch.object(
                creation.providers, "ark_response_text", return_value=
                    creation.Result(screenplay=missing, fidelity_notes=[]).model_dump_json()):
                task.func(*task.args, **task.kwargs)
            self.assertEqual(stream.call_count, 2)
            self.assertEqual(self.credits(), 100)
            failed = routes.get_project(p["id"], None)
            self.assertEqual(failed["episodes"][0]["output"], "")
            self.assertTrue(failed["error"])
            with closing(auth_store.db()) as conn:
                row = conn.execute("SELECT usage_json FROM creation_jobs WHERE project_id=?", (p["id"],)).fetchone()
            self.assertGreaterEqual(json.loads(row[0])["usage"]["total_tokens"], 150)


if __name__ == "__main__":
    unittest.main()
