"""Run one complete-batch model check on a private snapshot; never update tasks.

Usage: PYTHONPATH=/app/backend python check_batch_identity.py SNAPSHOT OUTPUT_DIR
An existing OUTPUT_DIR/plan.json is reused without another provider call.
Private source, plan and export files must stay outside the source repository.
"""
import argparse
import json
from pathlib import Path

from app.batch_identity import apply_plan, build_request
from app.providers import ark_batch_identity_plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repair-plan", type=Path, help="One explicit paid repair of a saved invalid plan")
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = json.loads(args.snapshot.read_text(encoding="utf8"))
    scripts = [json.loads(r["result_json"]) for r in rows]
    request = build_request(scripts, [json.loads(r["evidence_json"] or "{}") for r in rows])
    (args.output / "request.json").write_text(json.dumps(request, ensure_ascii=False), encoding="utf8")
    plan_path = args.output / "plan.json"
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf8"))
    else:
        plan, usage = ark_batch_identity_plan(request, **({"repair_plan": json.loads(args.repair_plan.read_text(encoding="utf8"))}
                                                        if args.repair_plan else {}))
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf8")
        (args.output / "usage.json").write_text(json.dumps(usage), encoding="utf8")
    fixed, audit = apply_plan(scripts, request, plan)
    for source, target in zip(scripts, fixed):
        assert len(source["scenes"]) == len(target["scenes"])
        for old_scene, new_scene in zip(source["scenes"], target["scenes"]):
            assert len(old_scene["blocks"]) == len(new_scene["blocks"])
            for old, new in zip(old_scene["blocks"], new_scene["blocks"]):
                assert old["type"] == new["type"]
                assert (old.get("startSec"), old.get("endSec")) == (new.get("startSec"), new.get("endSec"))
                if old["type"] != "action":
                    assert old["text"] == new["text"]
    (args.output / "aligned.json").write_text(json.dumps(fixed, ensure_ascii=False), encoding="utf8")
    (args.output / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf8")
    lines = []
    for row, script in zip(rows, fixed):
        lines.extend((f"第{row['batch_index']}集", "人物：" + "、".join(script["characters"]), ""))
        for scene in script["scenes"]:
            lines.append(scene.get("heading") or "")
            for b in scene["blocks"]:
                if b.get("suppressInOutput"):
                    continue
                if b["type"] in {"dialogue", "vo"}:
                    lines.append(f"{b.get('speaker', '')}：{b['text']}")
                elif b["type"] == "action":
                    lines.append("▲" + b["text"])
                elif b["type"] == "screen_text" and b.get("screenType") == "subtitle":
                    continue
                else:
                    lines.append(b.get("text") or "")
            lines.append("")
    (args.output / "screenplay.txt").write_text("\n".join(lines), encoding="utf8")
    print("BATCH_IDENTITY_CHECK", json.dumps({"episodes": len(fixed), "status": audit["status"],
        "identities": audit["identityCount"], "warnings": len(audit["warnings"]),
        "allSpeechAndTimestampsPreserved": True}))


if __name__ == "__main__":
    main()
