"""Scene-local identity regressions, including publication races and preservation."""
from copy import deepcopy
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app import config, providers
from app.batch_identity import (IdentityPlanError, _replace_action, apply_plan,
                                build_request, validate_plan)
from app.batch_identity_store import reconcile
from app.script import normalize_script


def sample():
    scripts = []
    for name, girl in (("林清", "小玉"), ("新娘", "小玉"), ("林清", "宝儿")):
        scripts.append({"title": "第1集", "characters": [name, girl],
            "characterProfiles": [{"name": name, "nameEvidence": "角色自报姓名为林清" if name == "林清" else "无姓名"},
                                  {"name": girl}],
            "scenes": [{"heading": "1-1 日 内 家", "characters": [name, girl], "blocks": [
                {"type": "action", "text": name + "牵住" + girl + "的手。", "startSec": 0, "endSec": 1},
                {"type": "dialogue", "speaker": name, "visibleSpeaker": name,
                 "mouthMoving": True, "text": "林清。小玉，妈妈在这儿。", "startSec": 1, "endSec": 3},
                {"type": "dialogue", "speaker": girl, "text": "妈，我都听你的。", "startSec": 3, "endSec": 4}]}]})
    request = build_request(scripts)
    plan = {"identities": [
        {"id": "person_001", "name": "林清", "nameRef": "e0s0c0", "reason": "自报姓名与连续事件",
         "members": [{"ref": f"e{i}s0c0", "basis": "name" if i != 1 else "continuity", "evidenceRefs": [f"e{i}s0b1"]} for i in range(3)]},
        {"id": "person_002", "name": "小玉", "nameRef": "e0s0c1", "reason": "母女关系与连续事件",
         "members": [{"ref": f"e{i}s0c1", "basis": "relationship", "evidenceRefs": [f"e{i}s0b2"]} for i in (0, 1)]},
        {"id": "person_003", "name": "宝儿", "nameRef": "e2s0c1", "reason": "另一个孩子",
         "members": [{"ref": "e2s0c1", "basis": "relationship", "evidenceRefs": ["e2s0b2"]}]}],
        "speakers": [], "unresolved": []}
    return scripts, request, plan


class IdentityPlanTests(unittest.TestCase):
    def test_later_evidence_and_scene_local_same_label_preserve_all_source_speech(self):
        scripts, request, plan = sample()
        # The label 宝儿 is allowed to designate different children in separate
        # scenes. IDs and source references, rather than a global alias, decide.
        scripts[0]["scenes"][0]["blocks"][0]["text"] = "林清牵住小玉的手。"
        before = deepcopy(scripts)
        fixed, audit = apply_plan(scripts, request, plan)
        self.assertEqual(fixed[1]["characters"], ["林清", "小玉"])
        self.assertEqual(fixed[1]["scenes"][0]["blocks"][0]["text"], "林清牵住小玉的手。")
        self.assertEqual(fixed[2]["characters"], ["林清", "宝儿"])
        self.assertEqual(audit["status"], "aligned")
        self.assertEqual(scripts, before)
        for old, new in zip(scripts, fixed):
            for a, b in zip(old["scenes"][0]["blocks"], new["scenes"][0]["blocks"]):
                self.assertEqual((a["type"], a["startSec"], a["endSec"]), (b["type"], b["startSec"], b["endSec"]))
                if a["type"] != "action":
                    self.assertEqual(a["text"], b["text"])
        normalized = normalize_script(fixed[1], "第2集")
        self.assertEqual(normalized["batchIdentityRegistry"], fixed[1]["batchIdentityRegistry"])
        self.assertEqual(normalized["scenes"][0]["blocks"][1]["speakerIdentityId"], "person_001")

    def test_reject_missing_fabricated_and_duplicate_actor_refs_atomically(self):
        scripts, request, plan = sample()
        for bad_ref in (None, "e99s99c99", "e0s0c0"):
            bad = deepcopy(plan)
            bad["identities"][1]["members"][0]["ref"] = bad_ref
            before = deepcopy(scripts)
            with self.assertRaises(IdentityPlanError):
                apply_plan(scripts, request, bad)
            self.assertEqual(scripts, before)

    def test_reject_same_scene_children_merge_and_unrelated_evidence(self):
        _, request, plan = sample()
        bad = deepcopy(plan)
        bad["identities"][0]["members"].append(bad["identities"][1]["members"].pop(0))
        with self.assertRaisesRegex(IdentityPlanError, "同场"):
            validate_plan(request, bad)
        bad = deepcopy(plan)
        bad["identities"][0]["members"][0]["evidenceRefs"] = ["e2s0b1"]
        with self.assertRaises(IdentityPlanError):
            validate_plan(request, bad)

    def test_confirmed_name_replaces_bride_without_vetoing_batch(self):
        scripts, request, plan = sample()
        plan["identities"][0].update(name="新娘", nameRef="e1s0c0")
        before = deepcopy(plan)
        fixed, audit = apply_plan(scripts, request, plan)
        self.assertEqual([s["characters"][0] for s in fixed], ["林清"] * 3)
        self.assertEqual(audit["status"], "aligned")
        self.assertEqual(plan, before)

    def test_short_name_is_promoted_to_verified_full_name_in_same_identity(self):
        scripts, _, plan = sample()
        scripts[1]["characters"][0] = "阿清"
        scripts[1]["characterProfiles"][0].update(name="阿清", nameEvidence="角色被称呼为阿清")
        scene = scripts[1]["scenes"][0]
        scene["characters"][0] = "阿清"
        scene["blocks"][1].update(speaker="阿清", visibleSpeaker="阿清", text="阿清，过来。")
        # Use a literal shortened name supported by both the profile and speech.
        for old, new in (("林清", "赵春兰"), ("阿清", "春兰")):
            for script in scripts:
                encoded = json.dumps(script, ensure_ascii=False).replace(old, new)
                script.clear(); script.update(json.loads(encoded))
        plan["identities"][0].update(name="春兰", nameRef="e1s0c0")
        fixed, audit = apply_plan(scripts, build_request(scripts), plan)
        self.assertEqual([s["characters"][0] for s in fixed], ["赵春兰"] * 3)
        self.assertEqual(fixed[1]["scenes"][0]["blocks"][1]["text"], "春兰，过来。")
        self.assertEqual(audit["status"], "aligned")

    def test_relative_address_cannot_lock_name_and_does_not_block_other_cast(self):
        scripts, _, plan = sample()
        scripts[2]["characterProfiles"][1].update(name="他叔", nameEvidence="对白直接称呼为他叔")
        scripts[2]["characters"][1] = "他叔"
        scene = scripts[2]["scenes"][0]
        scene["characters"][1] = "他叔"
        scene["blocks"][2].update(speaker="他叔", text="他叔。")
        plan["identities"][2].update(name="他叔")
        fixed, audit = apply_plan(scripts, build_request(scripts), plan)
        self.assertFalse(next(p for p in fixed[2]["batchIdentityRegistry"] if p["id"] == "person_003")["nameVerified"])
        self.assertEqual(fixed[1]["characters"][0], "林清")

    def test_fabricated_anchor_is_quarantined_without_publishing_invented_name(self):
        scripts, request, plan = sample()
        for name, ref in (("编造姓名", "e0s0c0"), ("林清", "e99s0c0")):
            bad = deepcopy(plan)
            bad["identities"][0].update(name=name, nameRef=ref)
            fixed, audit = apply_plan(scripts, request, bad)
            self.assertEqual([s["characters"][0] for s in fixed], ["林清", "新娘", "林清"])
            self.assertEqual(audit["status"], "review_required")
            self.assertFalse(any(p["name"] == "编造姓名" for p in fixed[0]["batchIdentityRegistry"]))

    def test_unresolved_merge_is_isolated_without_vetoing_confirmed_names(self):
        scripts, request, plan = sample()
        plan["identities"][1]["members"][0]["basis"] = "unresolved"
        plan["identities"][0].update(name="新娘", nameRef="e1s0c0")
        plan["speakers"] = [{"blockRef": "e0s0b2", "speaker": "person_002",
                             "confidence": "high", "evidenceRefs": ["e0s0b2"]}]
        fixed, audit = apply_plan(scripts, request, plan)
        self.assertEqual([s["characters"][0] for s in fixed], ["林清"] * 3)
        self.assertEqual(audit["status"], "review_required")
        self.assertNotEqual(fixed[0]["characterProfiles"][1]["batchIdentityId"],
                            fixed[1]["characterProfiles"][1]["batchIdentityId"])
        self.assertTrue(any("未确认成员" in w.get("reason", "") for w in audit["warnings"]))

    def test_homophone_confirmed_name_conflict_is_local_not_guessed(self):
        scripts, _, plan = sample()
        for i, label in enumerate(("李大河", "新郎", "李大和")):
            old = scripts[i]["characters"][0]
            value = json.dumps(scripts[i], ensure_ascii=False).replace(old, label).replace("林清", label)
            scripts[i] = json.loads(value)
            scripts[i]["characterProfiles"][0]["nameEvidence"] = "角色自报姓名为" + label
        plan["identities"][0].update(name="李大河")
        fixed, audit = apply_plan(scripts, build_request(scripts), plan)
        self.assertEqual([s["characters"][0] for s in fixed], ["李大河", "新郎", "李大和"])
        self.assertEqual(audit["status"], "review_required")
        self.assertEqual(fixed[0]["characterProfiles"][1]["batchIdentityId"], "person_002")

    def test_relatives_name_caption_does_not_verify_current_person(self):
        scripts, _, plan = sample()
        for s in scripts:
            s["characterProfiles"][0]["nameEvidence"] = "画面姓名条显示林清父亲"
            s["scenes"][0]["blocks"][1]["text"] = "林清父亲。"
        fixed, audit = apply_plan(scripts, build_request(scripts), plan)
        self.assertEqual(audit["status"], "review_required")
        self.assertEqual(fixed[1]["characters"][0], "新娘")
        self.assertTrue(any("亲属字幕" in w.get("reason", "") for w in audit["warnings"]))

    def test_conflicting_names_stay_independent_while_other_identities_align(self):
        scripts, _, plan = sample()
        scripts[2]["characterProfiles"][0].update(name="周岚", nameEvidence="角色自报姓名为周岚")
        scripts[2]["characters"][0] = "周岚"
        scripts[2]["scenes"][0]["characters"][0] = "周岚"
        scripts[2]["scenes"][0]["blocks"][1].update(speaker="周岚", visibleSpeaker="周岚", text="周岚。")
        fixed, audit = apply_plan(scripts, build_request(scripts), plan)
        self.assertEqual(audit["status"], "review_required")
        self.assertEqual([s["characters"][0] for s in fixed], ["林清", "新娘", "周岚"])
        self.assertEqual(fixed[0]["characterProfiles"][1]["batchIdentityId"], "person_002")

    def test_simultaneous_action_replacement_protects_long_names_and_chains(self):
        self.assertEqual(_replace_action("陈小宝女儿看向陈小宝，女主角海报。",
            {"陈小宝女儿": "王念", "陈小宝": "赵春兰", "赵春兰": "林清", "女主": "林清"}),
            "王念看向赵春兰，女主角海报。")

    def test_action_only_actor_is_included(self):
        scripts, _, _ = sample()
        scripts[0]["characterProfiles"].append({"name": "邻居"})
        scripts[0]["scenes"][0]["blocks"][0]["text"] += "邻居开门。"
        self.assertIn("邻居", [a["label"] for a in build_request(scripts)["episodes"][0]["scenes"][0]["actors"]])

    def test_speaker_changes_are_local_and_uncertain_attribution_is_flagged(self):
        scripts, request, plan = sample()
        plan["speakers"] = [{"blockRef": "e0s0b2", "speaker": "person_001", "confidence": "low", "evidenceRefs": ["e0s0b1"]}]
        fixed, audit = apply_plan(scripts, request, plan)
        self.assertEqual(fixed[0]["scenes"][0]["blocks"][2]["speaker"], "小玉")
        self.assertEqual(audit["status"], "review_required")
        plan["speakers"][0].update(confidence="high", speaker="person_003")
        with self.assertRaisesRegex(IdentityPlanError, "不在该场"):
            validate_plan(request, plan)

    def test_action_self_reference_is_reviewed_or_corrected_at_one_mention(self):
        scripts, _, plan = sample()
        scripts[0]["scenes"][0]["blocks"][0]["text"] = "林清转向林清，林清伸手。"
        request = build_request(scripts)
        _, audit = apply_plan(scripts, request, plan)
        self.assertEqual(audit["status"], "review_required")
        plan["actions"] = [{"blockRef": "e0s0b0", "confidence": "high", "evidenceRefs": ["e0s0b1"],
                            "edits": [{"label": "林清", "occurrence": 2, "personId": "person_002"}]}]
        fixed, audit = apply_plan(scripts, request, plan)
        self.assertEqual(fixed[0]["scenes"][0]["blocks"][0]["text"], "林清转向小玉，林清伸手。")
        self.assertEqual(audit["status"], "aligned")

    def test_evidence_budget_rejects_instead_of_silently_truncating(self):
        scripts, _, _ = sample()
        with patch("app.batch_identity.MAX_REQUEST_CHARS", 10), self.assertRaises(IdentityPlanError):
            build_request(scripts)

    def test_one_bounded_model_repair_keeps_both_calls_usage(self):
        _, request, plan = sample()
        responses = [{"output_text": json.dumps(p), "usage": {"input_tokens": 10, "output_tokens": 5}}
                     for p in ({"identities": []}, plan)]
        with (patch.object(providers, "ark_account_key", return_value="test"),
              patch.object(providers, "ark_stream_response", side_effect=responses) as call):
            fixed, usage = providers.ark_batch_identity_plan(request)
        self.assertEqual(fixed, plan)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(usage["total_tokens"], 30)
        self.assertIn("遗漏actor", call.call_args.args[0]["input"][0]["content"][0]["text"])

    def test_invalid_model_plan_stops_after_two_calls_and_no_transport_retry(self):
        _, request, _ = sample()
        response = {"output_text": '{"identities":[]}', "usage": {"total_tokens": 7}}
        with (patch.object(providers, "ark_account_key", return_value="test"),
              patch.object(providers, "ark_stream_response", return_value=response) as call):
            _, usage = providers.ark_batch_identity_plan(request)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(usage["total_tokens"], 14)
        with (patch.object(providers, "ark_account_key", return_value="test"),
              patch.object(providers, "ark_stream_response", side_effect=RuntimeError("network")) as call):
            with self.assertRaises(RuntimeError):
                providers.ark_batch_identity_plan(request)
        self.assertEqual(call.call_count, 1)


class IdentityStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "identity.sqlite3"
        self.scripts, _, self.plan = sample()
        with self.db() as c:
            c.execute("""CREATE TABLE tasks(id TEXT PRIMARY KEY,batch_id,batch_index,created_at,
                status,stage,progress_percent,result_json,delivery_json,quality_json,evidence_json,
                output_language,updated_at,completed_at,input_tokens,output_tokens,total_tokens,api_cost_rmb)""")
            for i, script in enumerate(self.scripts):
                c.execute("""INSERT INTO tasks(id,batch_id,batch_index,created_at,status,stage,
                    result_json,delivery_json,quality_json,evidence_json,output_language,total_tokens)
                    VALUES(?, 'batch', ?, ?, 'finalizing','batch_finalizing',?,?,?, '{}','zh',10)""",
                    (str(i), i, str(i), json.dumps(script), json.dumps(script),
                     json.dumps({"issues": [{"tag": "台词待核", "severity": "P1"}]})))
        self.env = patch.multiple(config, VIDEO_PROVIDER="ark", ARK_API_KEYS=["fake-test-key"])
        self.env.start()
        self.events = Mock()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=2)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def run_plan(self, callback=None):
        with patch.object(providers, "ark_batch_identity_plan", side_effect=callback or (lambda _: (self.plan, {"total_tokens": 7, "api_cost_rmb": .01}))) as call:
            count = reconcile("batch", self.db, self.events, lambda: "now")
        return count, call

    def test_publish_is_idempotent_preserves_delivery_metadata_and_existing_findings(self):
        with self.db() as c:
            delivery = deepcopy(self.scripts[1]); delivery["exportMetadata"] = {"language": "zh", "revision": "keep"}
            c.execute("UPDATE tasks SET delivery_json=? WHERE id='1'", (json.dumps(delivery),))
        count, call = self.run_plan()
        self.assertEqual(count, 3)
        call.assert_called_once()
        with self.db() as c:
            rows = c.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            self.assertTrue(all(r["status"] == "done" for r in rows))
            self.assertEqual(json.loads(rows[1]["delivery_json"])["exportMetadata"]["revision"], "keep")
            self.assertEqual(json.loads(rows[1]["result_json"])["characters"], ["林清", "小玉"])
            self.assertEqual(rows[0]["total_tokens"], 17)
            self.assertEqual(json.loads(rows[0]["quality_json"])["issues"][0]["tag"], "台词待核")
            self.assertTrue(c.execute("SELECT originals_json,plan_json FROM batch_identity_runs").fetchone()[0])
        count, call = self.run_plan()
        self.assertEqual(count, 0)
        call.assert_not_called()

    def test_inflight_or_concurrent_owner_never_starts_duplicate_paid_call(self):
        entered, release = threading.Event(), threading.Event()
        def provider(_):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.plan, {}
        with patch.object(providers, "ark_batch_identity_plan", side_effect=provider) as call:
            thread = threading.Thread(target=lambda: reconcile("batch", self.db, self.events, lambda: "now"))
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(reconcile("batch", self.db, self.events, lambda: "now"), 0)
            finally:
                release.set(); thread.join(5)
            self.assertFalse(thread.is_alive())
            call.assert_called_once()

    def test_mid_call_retry_or_quality_edit_invalidates_publication(self):
        def provider(_):
            with self.db() as c:
                c.execute("UPDATE tasks SET quality_json=? WHERE id='1'", ('{"externalEdit":true}',))
            return self.plan, {"total_tokens": 7}
        count, _ = self.run_plan(provider)
        self.assertEqual(count, 0)
        with self.db() as c:
            self.assertEqual(c.execute("SELECT status FROM batch_identity_runs").fetchone()[0], "superseded")
            self.assertEqual(c.execute("SELECT status FROM tasks WHERE id='1'").fetchone()[0], "finalizing")

    def test_invalid_plan_publishes_unchanged_draft_with_explicit_review(self):
        count, _ = self.run_plan(lambda _: ({"identities": []}, {"total_tokens": 7}))
        self.assertEqual(count, 3)
        with self.db() as c:
            r = c.execute("SELECT * FROM tasks WHERE id='1'").fetchone()
            self.assertEqual(json.loads(r["result_json"]), self.scripts[1])
            quality = json.loads(r["quality_json"])
            self.assertEqual(quality["automaticQualityStatus"], "review_required")
            self.assertEqual(quality["deliveryStatus"], "downloadable_with_findings")

    def test_structurally_different_delivery_is_not_overwritten(self):
        with self.db() as c:
            c.execute("UPDATE tasks SET delivery_json=? WHERE id='1'", ('{"scenes":[],"keep":true}',))
        self.run_plan()
        with self.db() as c:
            r = c.execute("SELECT * FROM tasks WHERE id='1'").fetchone()
            self.assertTrue(json.loads(r["delivery_json"])["keep"])
            self.assertEqual(json.loads(r["result_json"]), self.scripts[1])


if __name__ == "__main__":
    unittest.main()
