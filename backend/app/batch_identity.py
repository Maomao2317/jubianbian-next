"""Resolve a complete batch by scene-local identities, never global string aliases.

Plans are untrusted model output. They can change identity fields and generated
action subjects only; dialogue, captions, timestamps and scene order are immutable.
The request uses server-assigned references rather than recycled provider IDs.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re
from typing import Any

VERSION = "batch-cast-v3"
MAX_REQUEST_CHARS = 500_000


class IdentityPlanError(ValueError):
    pass


def _labels(scene, known=()):
    values = list(scene.get("characters") or [])
    for block in scene.get("blocks") or []:
        if block.get("type") in {"dialogue", "vo"}:
            values.extend(block.get(key) for key in ("speaker", "visibleSpeaker"))
        elif block.get("type") == "action" and known:
            pattern = "|".join(re.escape(n) for n in sorted(known, key=len, reverse=True) if n)
            if pattern:
                values.extend(re.findall(pattern, str(block.get("text") or "")))
    return list(dict.fromkeys(str(v).strip() for v in values if v and str(v).strip()))


def build_request(scripts: list[dict], evidence: list[dict] | None = None) -> dict:
    """Keep all scene/block references and all speech; fail visibly over budget."""
    episodes = []
    for ei, script in enumerate(scripts):
        profiles = {p.get("name"): p for p in script.get("characterProfiles") or [] if isinstance(p, dict)}
        scenes = []
        for si, scene in enumerate(script.get("scenes") or []):
            actors = []
            for ci, label in enumerate(_labels(scene, profiles.keys())):
                profile = profiles.get(label, {})
                actors.append({"ref": f"e{ei}s{si}c{ci}", "label": label,
                               "profile": {key: deepcopy(profile[key]) for key in (
                                   "aliases", "appearance", "clothing", "species", "nameEvidence",
                                   "identityEvidence", "relationships") if key in profile}})
            blocks = []
            for bi, block in enumerate(scene.get("blocks") or []):
                blocks.append({"ref": f"e{ei}s{si}b{bi}", **{
                    key: block[key] for key in ("type", "text", "speaker", "visibleSpeaker",
                        "speakerEvidence", "mouthMoving", "speechContinuity", "screenType", "startSec", "endSec") if key in block}})
            scenes.append({"heading": scene.get("heading"), "actors": actors, "blocks": blocks})
        sources = []
        for source in ((evidence or [])[ei] if evidence and ei < len(evidence) else {}).get("sources") or []:
            if source.get("kind") not in {"audio", "ocr"}:
                continue
            for ii, item in enumerate(source.get("items") or []):
                if isinstance(item, dict) and item.get("text"):
                    sources.append({"ref": f"e{ei}{source['kind']}{ii}", "sourceKind": source["kind"], **{
                        key: item[key] for key in ("text", "startSec", "endSec") if key in item}})
        episodes.append({"index": ei, "title": script.get("title"), "scenes": scenes, "sources": sources})
    request = {"version": VERSION, "episodes": episodes}
    if len(json.dumps(request, ensure_ascii=False, separators=(",", ":"))) > MAX_REQUEST_CHARS:
        raise IdentityPlanError("完整批次人物证据超过单次对齐上限，已保留原稿并标记复核，未截断证据")
    return request


def _index(request):
    actors, blocks, sources = {}, {}, {}
    for ep in request["episodes"]:
        for source in ep["sources"]:
            sources[source["ref"]] = {**source, "episode": ep["index"]}
        for si, scene in enumerate(ep["scenes"]):
            for actor in scene["actors"]:
                actors[actor["ref"]] = {**actor, "episode": ep["index"], "scene": si}
            for block in scene["blocks"]:
                blocks[block["ref"]] = {**block, "episode": ep["index"], "scene": si}
                sources[block["ref"]] = blocks[block["ref"]]
    return actors, blocks, sources


def _supported_name(name, actor, sources):
    """Names embedded in somebody else's relative caption are not their name."""
    from .script import _looks_like_explicit_name, _NAME_EVIDENCE_UNCERTAIN_RE
    if not _looks_like_explicit_name(name):
        return False
    evidence = str(actor.get("profile", {}).get("nameEvidence") or "")
    if _NAME_EVIDENCE_UNCERTAIN_RE.search(evidence):
        return False
    # 陈小宝父亲 names the father of 陈小宝, never the woman named 陈小宝.
    own = re.search(re.escape(name) + r"(?!的?(?:父亲|母亲|爸爸|妈妈|儿子|女儿|丈夫|妻子|公公|婆婆))", evidence)
    if not own or not re.search(r"姓名条|自报|自称|称呼|喊|名字|姓名|名叫", evidence):
        return False
    return any((item.get("sourceKind") in {"audio", "ocr"}
                or item.get("type") in {"dialogue", "vo"}
                or item.get("screenType") == "name_card")
               and item.get("episode") == actor["episode"]
               and ("scene" not in item or item["scene"] == actor["scene"])
               and re.search(re.escape(name) + r"(?!的?(?:父亲|母亲|爸爸|妈妈|儿子|女儿|丈夫|妻子|公公|婆婆))",
                             str(item.get("text") or "")) for item in sources.values())


def _local_proof(proof, subject, sources):
    return (isinstance(proof, list) and bool(proof)
            and all(isinstance(p, str) and p in sources for p in proof)
            and any(sources[p]["episode"] == subject["episode"]
                    and ("scene" not in sources[p] or sources[p]["scene"] == subject["scene"])
                    for p in proof))


def validate_plan(request: dict, plan: dict) -> dict:
    actors, blocks, sources = _index(request)
    if not isinstance(plan, dict) or not isinstance(plan.get("identities"), list):
        raise IdentityPlanError("批次人物对齐返回结构无效")
    plan = _quarantine_name_conflicts(plan, actors, sources)
    identities, membership, warnings = {}, {}, []
    for person in plan["identities"]:
        if not isinstance(person, dict):
            raise IdentityPlanError("人物记录无效")
        key, name = person.get("id"), person.get("name")
        members = person.get("members")
        if (not isinstance(key, str) or not re.fullmatch(r"person_\d{3,5}", key)
                or key in identities or not isinstance(name, str) or not name.strip()
                or not isinstance(members, list) or not members):
            raise IdentityPlanError("人物编号、显示名或成员列表无效")
        if name != name.strip() or len(name) > 32 or re.search(r"待核|待确认|或自报|未知姓名", name):
            raise IdentityPlanError("人物显示名包含占位内容")
        refs = []
        seen_scenes = set()
        for member in members:
            ref = member.get("ref") if isinstance(member, dict) else None
            proof = member.get("evidenceRefs") if isinstance(member, dict) else None
            kind = member.get("basis") if isinstance(member, dict) else None
            if (ref not in actors or ref in membership or not isinstance(proof, list) or not proof
                    or not _local_proof(proof, actors[ref], sources)
                    or kind not in {"name", "relationship", "continuity", "unresolved"}):
                raise IdentityPlanError("人物成员或证据引用无效；不接受仅靠服装的归并")
            actor = actors[ref]
            scope = (actor["episode"], actor["scene"])
            if scope in seen_scenes:
                raise IdentityPlanError("同场两个独立人物不能合并为一个身份")
            seen_scenes.add(scope)
            if kind == "unresolved":
                warnings.append({"ref": ref, "reason": "人物身份证据不足，保留独立称呼"})
                if len(members) != 1:
                    raise IdentityPlanError("未确认的人物不得跨场自动合并")
            membership[ref] = key
            refs.append(ref)
        anchor = person.get("nameRef")
        if anchor not in refs or actors[anchor]["label"] != name:
            raise IdentityPlanError("规范姓名必须来自该身份的现有人物引用，禁止创造新名字")
        anchor_actor = actors[anchor]
        verified = _supported_name(name, anchor_actor, sources)
        if re.search(re.escape(name) + r"的?(?:父亲|母亲|爸爸|妈妈|儿子|女儿|丈夫|妻子|公公|婆婆)",
                     str(anchor_actor.get("profile", {}).get("nameEvidence") or "")) and not verified and not all(
                         m.get("basis") == "unresolved" for m in members):
            raise IdentityPlanError(f"规范姓名{name}只出现在他人的亲属字幕中，不能作为本人姓名")
        # A locked formal name cannot be replaced with a nickname/visual label.
        supported = {actors[r]["label"] for r in refs if _supported_name(actors[r]["label"], actors[r], sources)}
        if len(supported) > 1:
            # Full name + source-attested short form is valid; different full
            # names, including homophones, require video review instead.
            longest = max(supported, key=len)
            if not all(n in longest for n in supported) or name != longest:
                raise IdentityPlanError("同一身份出现多个直接证实的不同姓名")
        elif supported and name not in supported:
            raise IdentityPlanError("已证实姓名不能退回泛称")
        if not verified and len(refs) > 1 and not person.get("reason"):
            raise IdentityPlanError("无名人物跨场沿用缺少身份依据")
        identities[key] = {**person, "nameVerified": verified}
    if set(membership) != set(actors):
        raise IdentityPlanError("人物对齐遗漏了场景角色")
    overrides = {}
    for item in plan.get("speakers") or []:
        ref = item.get("blockRef") if isinstance(item, dict) else None
        if ref not in blocks or ref in overrides or blocks[ref].get("type") not in {"dialogue", "vo"}:
            raise IdentityPlanError("说话人修订引用无效")
        block = blocks[ref]
        present = {membership[r] for r, a in actors.items()
                   if (a["episode"], a["scene"]) == (block["episode"], block["scene"])}
        for field in ("speaker", "visibleSpeaker"):
            target = item.get(field)
            if target and target not in present:
                raise IdentityPlanError("说话人修订指向不在该场的人物")
        if not _local_proof(item.get("evidenceRefs"), block, sources):
            raise IdentityPlanError("说话人修订缺少可回溯证据")
        if item.get("confidence") != "high":
            warnings.append({"ref": ref, "reason": "说话人归属需回看口型与声源"})
        else:
            overrides[ref] = item
    for item in plan.get("unresolved") or []:
        if not isinstance(item, dict) or item.get("ref") not in actors.keys() | blocks.keys():
            raise IdentityPlanError("未解决问题引用无效")
        warnings.append(item)
    for name in {p["name"] for p in identities.values()}:
        if sum(p["name"] == name for p in identities.values()) > 1:
            warnings.append({"reason": f"不同身份仍共用显示名“{name}”，需确认是否同一人物"})
    actions = {}
    for item in plan.get("actions") or []:
        ref = item.get("blockRef") if isinstance(item, dict) else None
        if ref not in blocks or blocks[ref].get("type") != "action" or ref in actions:
            raise IdentityPlanError("动作人物修订引用无效")
        block = blocks[ref]
        if not _local_proof(item.get("evidenceRefs"), block, sources):
            raise IdentityPlanError("动作人物修订缺少当前场景证据")
        if item.get("confidence") != "high":
            warnings.append({"ref": ref, "reason": "动作人物归属需回看原片"})
            continue
        present = {membership[r] for r, a in actors.items()
                   if (a["episode"], a["scene"]) == (block["episode"], block["scene"])}
        edits = []
        for edit in item.get("edits") or []:
            label, occurrence, target = edit.get("label"), edit.get("occurrence"), edit.get("personId")
            labels = {a["label"] for a in actors.values()
                      if (a["episode"], a["scene"]) == (block["episode"], block["scene"])}
            if label not in labels or target not in present or type(occurrence) is not int or occurrence < 1:
                raise IdentityPlanError("动作人物修订只能替换该场已有标签")
            matches = list(re.finditer(re.escape(label), block.get("text") or ""))
            if occurrence > len(matches):
                raise IdentityPlanError("动作人物修订位置不存在")
            match = matches[occurrence - 1]
            if any(match.start() < end and start < match.end() for start, end, _ in edits):
                raise IdentityPlanError("动作人物修订位置重叠")
            edits.append((match.start(), match.end(), identities[target]["name"]))
        if not edits:
            raise IdentityPlanError("动作人物修订为空")
        actions[ref] = edits
    return {"identities": identities, "membership": membership, "speakers": overrides,
            "actions": actions, "warnings": warnings}


def _quarantine_name_conflicts(plan, actors, sources):
    """Keep disputed groups as independent original labels, align the rest.

    Within an already evidenced identity, prefer its verified name anchor.
    Incompatible confirmed names remain separate for review.
    Structurally invalid plans still fail the ordinary validation wholesale.
    """
    result = deepcopy(plan)
    allocated = {p.get("id") for p in result["identities"] if isinstance(p, dict)}
    next_id, held, identities = 1, set(), []
    for person in result["identities"]:
        members = person.get("members") if isinstance(person, dict) else None
        if not isinstance(members, list) or not members or any(
                not isinstance(m, dict) or not isinstance(m.get("ref"), str) or m["ref"] not in actors for m in members):
            identities.append(person)
            continue
        refs = [m["ref"] for m in members]
        scopes = [(actors[r]["episode"], actors[r]["scene"]) for r in refs]
        if len(set(scopes)) != len(scopes):
            identities.append(person)
            continue
        supported = {actors[r]["label"] for r in refs if _supported_name(actors[r]["label"], actors[r], sources)}
        name, anchor = person.get("name"), person.get("nameRef")
        invalid_anchor = (not isinstance(anchor, str) or anchor not in refs
                          or actors[anchor]["label"] != name)
        conflict = len(supported) > 1 and not all(n in max(supported, key=len) for n in supported)
        unresolved_merge = len(members) > 1 and any(m.get("basis") == "unresolved" for m in members)
        bad_relative = (isinstance(name, str) and anchor in actors and anchor in refs
            and not _supported_name(name, actors[anchor], sources)
            and re.search(re.escape(name) + r"的?(?:父亲|母亲|爸爸|妈妈|儿子|女儿|丈夫|妻子|公公|婆婆)",
                          str(actors[anchor].get("profile", {}).get("nameEvidence") or "")))
        # Naming is a deterministic projection of the accepted member group.
        # A model choosing a nickname/visual label must not veto every other
        # identity in the batch. Do not create or merge membership here.
        valid_anchor = isinstance(anchor, str) and anchor in refs and actors[anchor]["label"] == name
        if supported and valid_anchor and not conflict and not any(m.get("basis") == "unresolved" for m in members):
            canonical = max(supported, key=len)
            canonical_ref = next(r for r in refs if actors[r]["label"] == canonical
                                 and _supported_name(canonical, actors[r], sources))
            person.update(name=canonical, nameRef=canonical_ref)
            name, anchor, bad_relative = canonical, canonical_ref, False
        if not conflict and not bad_relative and not unresolved_merge and not invalid_anchor:
            identities.append(person)
            continue
        held.add(person.get("id"))
        reason = ("姓名锚点不对应现有成员标签，已保留独立称呼" if invalid_anchor else
                  "未确认成员混入跨场身份组，已保留独立称呼" if unresolved_merge else
                  "同一身份存在不同姓名证据，未自动归并" if conflict else
                  "姓名仅出现在他人亲属字幕中，未自动归并")
        for member in members:
            while f"person_{next_id:03d}" in allocated:
                next_id += 1
            key = f"person_{next_id:03d}"
            allocated.add(key)
            ref = member["ref"]
            identities.append({"id": key, "name": actors[ref]["label"], "nameRef": ref,
                "reason": reason, "members": [{**member, "basis": "unresolved"}]})
            result.setdefault("unresolved", []).append({"ref": ref, "reason": reason})
    result["identities"] = identities
    for field in ("speakers", "actions"):
        keep = []
        for item in result.get(field) or []:
            targets = {item.get("speaker"), item.get("visibleSpeaker")} if field == "speakers" else {
                e.get("personId") for e in item.get("edits") or []}
            if targets & held:
                result.setdefault("unresolved", []).append({"ref": item.get("blockRef"),
                    "reason": "修订指向未确认的姓名组，已保留原稿"})
            else:
                keep.append(item)
        result[field] = keep
    return result


def plan_feedback(request, plan):
    """Give a bounded repair exact references, never guessed identity answers."""
    actors, _, sources = _index(request)
    seen, errors = set(), []
    for person in plan.get("identities", []) if isinstance(plan, dict) else []:
        for member in person.get("members", []) if isinstance(person, dict) else []:
            ref = member.get("ref") if isinstance(member, dict) else None
            if not isinstance(ref, str) or ref not in actors:
                errors.append({"ref": ref, "error": "actor ref不存在"})
                continue
            if ref in seen:
                errors.append({"ref": ref, "error": "actor重复分配"})
            seen.add(ref)
            if not _local_proof(member.get("evidenceRefs"), actors[ref], sources):
                errors.append({"ref": ref, "error": "缺少当前场/当前集有效证据，或证据ref不存在"})
    errors.extend({"ref": ref, "error": "遗漏actor"} for ref in sorted(set(actors) - seen))
    try:
        validate_plan(request, plan)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        errors.append({"error": str(exc)})
    return {"errors": errors, "verifiedNameAnchors": [
        {"ref": ref, "name": a["label"]} for ref, a in actors.items()
        if _supported_name(a["label"], a, sources)]}


def _replace_action(text, mapping):
    # Simultaneous longest-label replacement prevents chains and substrings
    # such as 陈小宝女儿 becoming 赵春兰女儿 after 陈小宝 -> 赵春兰.
    if not isinstance(text, str) or not mapping:
        return text
    pattern = "|".join(re.escape(k) + (r"(?!角)" if k == "女主" else r"(?!角|人)" if k == "男主" else "")
                       for k in sorted(mapping, key=len, reverse=True) if k)
    if not pattern:
        return text
    return re.sub(pattern, lambda m: mapping[m.group()], text)


def _action_edits(text, mapping, edits):
    # Replace the untouched spans with the ordinary scene map. Explicit edits
    # are applied to source offsets and never fed back through alias matching.
    parts, cursor = [], 0
    for start, end, name in sorted(edits):
        parts.extend((_replace_action(text[cursor:start], mapping), name))
        cursor = end
    parts.append(_replace_action(text[cursor:], mapping))
    return "".join(parts)


def apply_plan(scripts: list[dict], request: dict, plan: dict) -> tuple[list[dict], dict]:
    """Validate first, then apply atomically to copies; preserve every source line."""
    checked = validate_plan(request, plan)
    actors, _, _ = _index(request)
    people, membership = checked["identities"], checked["membership"]
    result = deepcopy(scripts)
    registry = {key: {"id": key, "name": p["name"], "nameVerified": p["nameVerified"]} for key, p in people.items()}
    for ei, script in enumerate(result):
        profiles = {}
        for si, scene in enumerate(script.get("scenes") or []):
            mapping, ids = {}, {}
            for ref, actor in actors.items():
                if (actor["episode"], actor["scene"]) != (ei, si):
                    continue
                key = membership[ref]
                mapping[actor["label"]] = people[key]["name"]
                ids[actor["label"]] = key
                anchor = actors[people[key]["nameRef"]]
                profile = profiles.setdefault(key, {**deepcopy(anchor.get("profile", {})),
                    "name": people[key]["name"], "batchIdentityId": key,
                    "canonicalNameLocked": people[key]["nameVerified"], "aliases": [], "sourceLabels": []})
                profile["sourceLabels"] = list(dict.fromkeys(profile["sourceLabels"] + [actor["label"]]))
            scene["characters"] = list(dict.fromkeys(mapping.get(n, n) for n in scene.get("characters") or []))
            for bi, block in enumerate(scene.get("blocks") or []):
                if block.get("type") == "action":
                    for field in ("text", "object", "result"):
                        if field in block:
                            edits = checked["actions"].get(f"e{ei}s{si}b{bi}", []) if field == "text" else []
                            block[field] = _action_edits(block[field], mapping, edits)
                if block.get("type") in {"dialogue", "vo"}:
                    override = checked["speakers"].get(f"e{ei}s{si}b{bi}", {})
                    for field in ("speaker", "visibleSpeaker"):
                        key = override.get(field) or ids.get(block.get(field))
                        if key:
                            block[field] = people[key]["name"]
                            block[field + "IdentityId"] = key
            # The scene roster includes all actually used speakers after a correction.
            scene["characters"] = list(dict.fromkeys(scene["characters"] + [b[f] for b in scene.get("blocks") or []
                if b.get("type") in {"dialogue", "vo"} for f in ("speaker", "visibleSpeaker") if b.get(f)]))
        # Relationships in old profiles may be reversed or already contaminated.
        # Retain them as audit evidence rather than advertise them as new facts.
        for p in profiles.values():
            if p.get("relationships"):
                p["sourceRelationships"] = p.pop("relationships")
            p.pop("id", None)
            p["id"] = p["batchIdentityId"]
        script["characters"] = list(dict.fromkeys(n for s in script.get("scenes") or [] for n in s.get("characters") or []))
        script["characterProfiles"] = list(profiles.values())
        script["batchIdentityRegistry"] = list(registry.values())
        script["batchIdentityVersion"] = VERSION
        script["characterNameScope"] = "labels"
    for ei, script in enumerate(result):
        for si, scene in enumerate(script.get("scenes") or []):
            for bi, block in enumerate(scene.get("blocks") or []):
                if block.get("type") != "action":
                    continue
                for name in scene["characters"]:
                    if re.search(re.escape(name) + r"[^，。；！？\n]{0,12}(?:看向|转向|拉住|抱住|牵住|走向|询问)" + re.escape(name), block.get("text") or ""):
                        checked["warnings"].append({"ref": f"e{ei}s{si}b{bi}", "reason": "动作主体与对象自指，需确认人物归属"})
    audit = {"version": VERSION, "status": "review_required" if checked["warnings"] else "aligned",
             "identityCount": len(people), "warnings": checked["warnings"]}
    return result, audit


def fingerprint(rows):
    payload = [dict(r) for r in rows]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
