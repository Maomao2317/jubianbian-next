import json
import unittest
from contextlib import closing
from unittest.mock import patch, MagicMock

from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

import test_creation as fixtures
from app import auth_store, creation, creation_gpt as gpt, creation_modes as modes, creation_routes as routes


def result(episode=1, target="顾宁", premise="新商号故事"):
    source = fixtures.SOURCE if episode == 1 else fixtures.SECOND
    return modes.ModeResult(screenplay=source.replace("沈青", target).replace("商号", "拍卖行"),
        fidelity_notes=[], design="以拍卖行重设冲突的触发方式。",
        bible=modes.Bible(premise=premise, mappings=[modes.Mapping(source="沈青", target=target, kind="character")],
                          continuity=f"截至第{episode}集的已知信息"))


class ModeTests(unittest.TestCase):
    setUp = fixtures.CreationTests.setUp
    project = fixtures.CreationTests.project
    credits = fixtures.CreationTests.credits

    def start(self, p, settings=None, episode=1, notes=""):
        tasks = BackgroundTasks()
        pending = routes.generate(p["id"], None, routes.GenerateInput(revision=p["revision"], episode=episode,
            notes=notes, settings=settings, expected_points=20), tasks)
        return pending, tasks.tasks[0]

    def test_settings_constraints(self):
        for invalid in ({"mode":"D"}, {"mode":"C"}, {"mode":"B","tags":["a","b","c","d"]},
                        {"mode":"B","highlights":["x"*31]}, {"mode":"A","system":"injection"}):
            with self.assertRaises(ValidationError): modes.Settings.model_validate(invalid)
        self.assertEqual(modes.Settings(mode="A", country="美国").country, "")
        self.assertEqual(modes.Settings(mode="B", tags=[" 逆袭 ","逆袭"]).tags, ["逆袭"])

    def test_unconfigured_and_out_of_order_never_charge(self):
        p = self.project(fixtures.SOURCE + "\n\n" + fixtures.SECOND)
        with patch.object(gpt,"configured",return_value=False):
            with self.assertRaises(HTTPException): self.start(p, {"mode":"A"})
        with patch.object(gpt,"configured",return_value=True):
            with self.assertRaises(HTTPException): self.start(p, {"mode":"A"}, episode=2)
        self.assertEqual(self.credits(),100)

    def test_settings_remain_editable_with_snapshots_and_continuity(self):
        p = self.project(fixtures.SOURCE + "\n\n" + fixtures.SECOND)
        with patch.object(gpt,"configured",return_value=True):
            pending, task = self.start(p,{"mode":"A","direction":"职场智斗"})
        self.assertFalse(pending["settingsLocked"])
        with closing(auth_store.db()) as conn:
            job = conn.execute("SELECT * FROM creation_jobs").fetchone()
        self.assertEqual(json.loads(job["settings_json"])["direction"],"职场智斗")
        self.assertEqual(job["provider"],"shinemoon")
        with patch.object(creation,"generate",return_value=(result(),{"provider":"shinemoon"})) as call:
            task.func(*task.args,**task.kwargs)
        context = call.call_args.args[0]
        self.assertEqual(len(context["source_outline"]),2)
        self.assertEqual(context["provider"],"shinemoon")
        p = routes.get_project(p["id"],None)
        self.assertFalse(p["settingsLocked"])
        self.assertTrue(p["episodes"][0]["design"])
        self.assertEqual(self.credits(),80)
        with patch.object(gpt,"configured",return_value=True):
            _, task = self.start(p,{"mode":"B", "audience":"女频", "genre":"豪门总裁",
                                   "tags":["重生","女强"], "highlights":["掉马"]},episode=2)
        with closing(auth_store.db()) as conn:
            job = conn.execute("SELECT * FROM creation_jobs WHERE id=?", (task.args[2],)).fetchone()
        self.assertEqual(json.loads(job["settings_json"])["tags"],["重生","女强"])
        with patch.object(creation,"generate",return_value=(result(2),{})) as call:
            task.func(*task.args,**task.kwargs)
        self.assertEqual(call.call_args.args[0]["bible"]["continuity"],"截至第1集的已知信息")
        self.assertEqual(call.call_args.args[0]["settings"]["genre"],"豪门总裁")
        p = routes.get_project(p["id"],None)
        self.assertEqual(p["episodes"][0]["mode"],"A", "Changing settings must not rewrite existing episodes")
        self.assertEqual(p["settings"]["audience"],"女频")
        with patch.object(gpt,"configured",return_value=True):
            _, task = self.start(p,episode=1,notes="强化开场")
        with patch.object(creation,"generate",return_value=(result(),{})) as call:
            task.func(*task.args,**task.kwargs)
        self.assertEqual(call.call_args.args[0]["bible"]["continuity"],"")
        self.assertEqual(call.call_args.args[0]["bible"]["mappings"][0]["target"],"顾宁")
        self.assertEqual(self.credits(),40)

    def test_failure_refunds_and_allows_new_direction_before_success(self):
        p = self.project()
        with patch.object(gpt,"configured",return_value=True):
            _, task = self.start(p,{"mode":"C","country":"日本"})
        with patch.object(creation,"generate",side_effect=creation.CreationError("接口失败")):
            task.func(*task.args,**task.kwargs)
            task.func(*task.args,**task.kwargs)
        p = routes.get_project(p["id"],None)
        self.assertEqual(self.credits(),100)
        self.assertFalse(p["settingsLocked"])
        with patch.object(gpt,"configured",return_value=True): self.start(p,{"mode":"B"})
        self.assertEqual(self.credits(),80)


class TransportTests(unittest.TestCase):
    def test_abc_uses_gpt_without_faithful_correction(self):
        for mode in ("A","B","C"):
            settings = {"mode":mode,"country":"美国"} if mode == "C" else {"mode":mode}
            response = {"choices":[{"finish_reason":"stop","message":{"content":result().model_dump_json()}}],
                        "usage":{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150}}
            with patch.object(gpt,"completion",return_value=response) as completion, patch.object(creation,"validate_result") as faithful:
                output,usage = creation.generate({"source":fixtures.SOURCE,"episode":1,"provider":"shinemoon","settings":settings},"gpt-5.6-sol")
            self.assertIn("顾宁",output.screenplay)
            self.assertEqual(usage["usage"]["total_tokens"],150)
            self.assertEqual(usage["model"],"gpt-5.6-sol")
            self.assertEqual(completion.call_count,1)
            messages = completion.call_args.args[0]
            self.assertIn("请现在按以上要求生成第1集", messages[1]["content"])
            self.assertIn("字段严格为 screenplay、fidelity_notes、design、bible", messages[1]["content"])
            self.assertIn("<creation_reference_data>", messages[1]["content"])
            faithful.assert_not_called()

    def test_rejects_mapping_changes_and_wrong_episode(self):
        context = {"episode":1,"source_speakers":["沈青"],"bible":result().bible.model_dump()}
        for bad in (result(target="顾南"), result(premise="另一个世界"), result().model_copy(update={"screenplay":"第十二集\n" + result().screenplay})):
            with self.assertRaises(creation.CreationError): modes.validate(fixtures.SOURCE,bad,context)
        modes.validate(fixtures.SOURCE,result(),context)

    def test_repair_feedback_identifies_missing_mappings_and_short_output(self):
        context = {"episode":1,"source_speakers":["沈青"],"bible":{}}
        no_mapping = result().model_copy(update={"bible":modes.Bible(
            premise="新商号故事", mappings=[], continuity="")})
        with self.assertRaises(creation.CreationError) as missing:
            modes.validate(fixtures.SOURCE,no_mapping,context)
        self.assertEqual(missing.exception.repair_feedback["missing_character_mappings"],["沈青"])
        self.assertEqual(missing.exception.repair_feedback["mapped_names_not_used_in_screenplay"],[])

        mapped_but_unused = result(target="顾宁").model_copy(
            update={"screenplay":result(target="林知").screenplay})
        with self.assertRaises(creation.CreationError) as unused:
            modes.validate(fixtures.SOURCE,mapped_but_unused,context)
        self.assertEqual(unused.exception.repair_feedback["mapped_names_not_used_in_screenplay"],["顾宁"])

        short = result().model_copy(update={"screenplay":"第1集\n1-1 日 内 商号\n沈青：你好。"})
        with self.assertRaises(creation.CreationError) as truncated:
            modes.validate(fixtures.SOURCE,short,context)
        self.assertIn("minimum_characters",truncated.exception.repair_feedback)

    def test_abc_repairs_one_completed_invalid_result_and_preserves_usage(self):
        bad = result().model_copy(update={"bible":modes.Bible(
            premise="新商号故事", mappings=[], continuity="")})
        responses = [
            {"choices":[{"finish_reason":"stop","message":{"content":bad.model_dump_json()}}],"usage":{"total_tokens":30}},
            {"choices":[{"finish_reason":"stop","message":{"content":result().model_dump_json()}}],"usage":{"total_tokens":40}},
        ]
        with patch.object(gpt,"completion",side_effect=responses) as call:
            output,usage = gpt.generate({"source":fixtures.SOURCE,"episode":1,"provider":"shinemoon",
                "settings":{"mode":"A"},"bible":{}},"gpt-5.6-sol")
        self.assertEqual(output.bible.mappings[0].source,"沈青")
        self.assertEqual(call.call_count,2)
        repair_payload = json.loads(call.call_args.args[0][1]["content"].split(
            "<creation_reference_data>\n",1)[1].split("\n</creation_reference_data>",1)[0])
        self.assertEqual(repair_payload["validation_feedback"]["missing_character_mappings"],["沈青"])
        self.assertEqual(usage["correctionPasses"],1)
        self.assertEqual(usage["usage"]["total_tokens"],70)

    def test_incomplete_response_is_not_replayed(self):
        for response in ({"choices":[]}, {"choices":[{"finish_reason":"length","message":{"content":"{}"}}]},
                         {"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}):
            with patch.object(gpt,"completion",return_value=response) as call:
                with self.assertRaises(creation.CreationError):
                    gpt.generate({"source":fixtures.SOURCE,"episode":1,"settings":{"mode":"A"}},"gpt-5.6-sol")
            self.assertEqual(call.call_count,1)

    def test_request_configuration_and_safe_errors(self):
        client = MagicMock()
        response = client.request.return_value
        response.status = 200
        response.read.return_value = b'{"choices":[]}'
        with patch.dict("os.environ",{"JBB_CREATION_API_KEY":"secret-test"}),patch.object(gpt.urllib3,"PoolManager",return_value=client):
            gpt.completion([],"gpt-5.6-sol")
            body = json.loads(client.request.call_args.kwargs["body"])
            self.assertEqual(body["model"],"gpt-5.6-sol")
            self.assertEqual(body["response_format"],{"type":"json_object"})
            self.assertFalse(body["stream"])
            response.status = 401
            with self.assertRaises(creation.CreationError) as error: gpt.completion([],"gpt-5.6-sol")
        self.assertNotIn("secret-test",str(error.exception))
        self.assertEqual(client.request.call_count,2)
        client.clear.assert_called()
        response.close.assert_called()


if __name__ == "__main__": unittest.main()
