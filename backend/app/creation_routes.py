"""Custom single-file screenplay creation workspace."""

from __future__ import annotations

import html
import io
import json
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import Field

from .creation_contract import Contract
from . import creation
from . import creation_gpt, creation_modes
from .auth_store import current_user, db, now_iso
from .logging_setup import logger
from .script import screenplay_output_scenes, script_to_markdown
from .task_store import row_to_task

router = APIRouter(prefix="/api/creations")
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_CHARS = creation.MAX_PROJECT_CHARS
MAX_EPISODES = 80
POINTS = 20
LEASE_SECONDS = 45 * 60


class ProjectInput(Contract):
    title: str = Field(default="", max_length=100)
    task_id: str = Field(default="", max_length=100)
    source_text: str = Field(default="", max_length=MAX_SOURCE_CHARS)


class SourceInput(Contract):
    revision: int
    episode: int = Field(ge=1, le=MAX_EPISODES)
    text: str = Field(min_length=1, max_length=creation.MAX_EPISODE_CHARS)


class AppendInput(Contract):
    revision: int
    source_text: str = Field(min_length=1, max_length=MAX_SOURCE_CHARS)


class TitleInput(Contract):
    revision: int
    title: str = Field(min_length=1, max_length=100)


class GenerateInput(Contract):
    revision: int
    episode: int = Field(ge=1, le=MAX_EPISODES)
    notes: str = Field(default="", max_length=4000)
    expected_points: int | None = Field(default=None, ge=0)
    settings: creation_modes.Settings | None = None


class SaveInput(Contract):
    revision: int
    content: str = Field(min_length=1, max_length=100000)


def _fail(message: str, status: int = 422):
    raise HTTPException(status_code=status, detail=message)


def _adjust_credits(conn, user_id: str, amount: int, entry_type: str, reason: str) -> int:
    user = conn.execute("SELECT credits FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        _fail("用户账户不存在，无法结算积分", 409)
    balance = int(user["credits"] or 0) + amount
    if amount < 0:
        changed = conn.execute(
            "UPDATE users SET credits=credits+? WHERE id=? AND credits>=?",
            (amount, user_id, -amount),
        ).rowcount
        if changed != 1:
            _fail("积分不足，请先充值后再生成", 402)
    else:
        conn.execute("UPDATE users SET credits=credits+? WHERE id=?", (amount, user_id))
    conn.execute(
        """INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (user_id, amount, balance, entry_type, reason[:200], now_iso()),
    )
    return balance


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _number(value: str) -> int | None:
    value = str(value or "").strip()
    if value.isdigit():
        return int(value)
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if not value or any(char not in digits and char not in "十百千万" for char in value):
        return None
    total = current = 0
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    for char in value:
        if char in digits:
            current = digits[char]
        else:
            unit = units[char]
            if unit == 10000:
                total = (total + current) * unit
                current = 0
            else:
                total += (current or 1) * unit
                current = 0
    return total + current


_EPISODE_HEADING = re.compile(
    # A heading may begin with a work title, for example
    # “丧夫带娃二婚后养猪走上人生巅峰 第1集”.  Keep the marker on an
    # independent line, require spacing before the episode marker, and avoid
    # treating action cues or “他说：第1集……” as episode boundaries.
    r"(?im)^[ \t]*(?:[#>*]+[ \t]*|[△▲](?=[ \t]*(?:第|episode)))?(?:(?![△▲])([^:\n]*?\S[ \t]+))?(?:第[ \t]*([零〇一二两三四五六七八九十百千万\d]+)[ \t]*[集话]|episode[ \t]*(\d+)(?!\d))[^\n]*"
)


def split_episodes(text: str, default_number: int = 1) -> list[dict]:
    value = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value or "\x00" in value:
        _fail("原稿不能为空或包含无效字符")
    if len(value) > MAX_SOURCE_CHARS:
        _fail("项目原稿超过160万字，请精简后重试", 413)
    matches = list(_EPISODE_HEADING.finditer(value))
    if not matches:
        if len(value) > creation.MAX_EPISODE_CHARS:
            _fail("单集原稿最多60,000字；多集原稿请按独立行的“第1集”标题分集", 413)
        if default_number > MAX_EPISODES:
            _fail("单个项目最多上传80集")
        return [{"number": default_number, "heading": f"第{default_number}集", "source": value, "output": "", "locked": False, "version": 0}]
    episodes = []
    for index, match in enumerate(matches):
        number = _number(match.group(2) or match.group(3))
        if not number or number < 1 or number > MAX_EPISODES:
            _fail("集标题编号必须在第1集到第80集之间")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        body = value[0 if index == 0 else match.start():end].strip()
        if len(body) > creation.MAX_EPISODE_CHARS:
            _fail(f"第{number}集原稿超过60,000字，请按集整理后重试", 413)
        episodes.append({"number": number, "heading": match.group(0).strip(), "source": body,
                         "output": "", "locked": False, "version": 0})
    if len(episodes) > MAX_EPISODES:
        _fail("单个项目最多上传80集")
    seen = set()
    for episode in episodes:
        if episode["number"] in seen:
            _fail("原稿中存在重复集数，请整理后再上传")
        seen.add(episode["number"])
    episodes.sort(key=lambda item: item["number"])
    return episodes


def _read_document(raw: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".txt":
        encodings = ("utf-16",) if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
        for encoding in encodings:
            try:
                return raw.decode(encoding)
            except UnicodeError:
                continue
        _fail("无法读取文本编码，请另存为 UTF-8 TXT")
    if ext != ".docx":
        _fail("仅支持 .docx 和 .txt 文件")
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if archive.getinfo("word/document.xml").file_size > 16 * 1024 * 1024:
                _fail("Word 文档内容过大，请精简后再导入", 413)
            xml = archive.read("word/document.xml")
        if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
            _fail("Word 文档结构不受支持，请另存为 DOCX 或 TXT")
        root = ET.fromstring(xml)
        paragraphs = []
        for paragraph in root.iter(ns + "p"):
            chunks = []
            for node in paragraph.iter():
                if node.tag == ns + "t":
                    chunks.append(node.text or "")
                elif node.tag == ns + "br":
                    chunks.append("\n")
                elif node.tag == ns + "tab":
                    chunks.append("\t")
            paragraphs.append("".join(chunks))
        return "\n".join(paragraphs)
    except (zipfile.BadZipFile, KeyError, ET.ParseError, RuntimeError, NotImplementedError):
        _fail("无法读取这个 Word 文档，请另存为 DOCX 或 TXT")


def _task_source(task_id: str, owner: str) -> tuple[str, str]:
    with closing(db()) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=? AND user_id=?", (task_id, owner)).fetchone()
    if not row or row["status"] not in {"done", "review"}:
        _fail("只能选择自己已完成的剧本任务", 404)
    task = row_to_task(row)
    script = task.get("delivery") or task.get("result") or {}
    if not isinstance(script, dict) or not screenplay_output_scenes(script):
        _fail("这项任务没有可用的剧本正文")
    text = script_to_markdown({**task, "delivery": script})
    if not text.strip():
        _fail("这项任务没有可用的剧本正文")
    return task.get("batch_title") or task.get("title") or "平台剧本", text


def init_creations():
    with closing(db()) as conn, conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS creation_projects (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
                source_text TEXT NOT NULL, episodes_json TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0, job_id TEXT,
                job_episode INTEGER, job_started REAL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS creations_owner ON creation_projects(user_id, updated_at);
            CREATE TABLE IF NOT EXISTS creation_jobs (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, user_id TEXT NOT NULL,
                episode INTEGER NOT NULL, status TEXT NOT NULL,
                credits_reserved INTEGER NOT NULL DEFAULT 0, credits_refunded INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL, finished_at TEXT
            );
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(creation_projects)")}
        if "last_error" not in columns:
            conn.execute("ALTER TABLE creation_projects ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
        for name in ("settings_json", "bible_json"):
            if name not in columns:
                conn.execute(f"ALTER TABLE creation_projects ADD COLUMN {name} TEXT NOT NULL DEFAULT '{{}}'")
        job_columns = {row[1] for row in conn.execute("PRAGMA table_info(creation_jobs)")}
        if "usage_json" not in job_columns:
            conn.execute("ALTER TABLE creation_jobs ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}'")
        if "settings_json" not in job_columns:
            conn.execute("ALTER TABLE creation_jobs ADD COLUMN settings_json TEXT NOT NULL DEFAULT '{}'")
        _recover_expired_jobs(conn)


def _recover_expired_jobs(conn):
    expired = conn.execute("SELECT * FROM creation_projects WHERE job_id IS NOT NULL AND job_started<?",
                           (time.time() - LEASE_SECONDS,)).fetchall()
    for project in expired:
        job = conn.execute("SELECT * FROM creation_jobs WHERE id=?", (project["job_id"],)).fetchone()
        if job and job["status"] == "running":
            refund = max(0, int(job["credits_reserved"] or 0) - int(job["credits_refunded"] or 0))
            if refund:
                _adjust_credits(conn, job["user_id"], refund, "refund", "自定义剧本生成超时退回积分")
            conn.execute("UPDATE creation_jobs SET status='failed',credits_refunded=?,error=?,finished_at=? WHERE id=?",
                         (int(job["credits_refunded"] or 0) + refund, "任务超时中断，已退回积分。", now_iso(), job["id"]))
        conn.execute("UPDATE creation_projects SET job_id=NULL,job_episode=NULL,job_started=NULL,last_error=?,revision=revision+1 WHERE id=?",
                     ("任务超时中断，预扣积分已退回，请重试。", project["id"]))

def _get(conn, project_id: str, owner: str):
    row = conn.execute("SELECT * FROM creation_projects WHERE id=? AND user_id=?", (project_id, owner)).fetchone()
    if not row:
        _fail("找不到这个自定义剧本项目", 404)
    return row


def _project(row):
    episodes = json.loads(row["episodes_json"])
    return {"id": row["id"], "title": row["title"], "sourceText": row["source_text"],
            "episodes": episodes, "revision": row["revision"], "updatedAt": row["updated_at"],
            "job": {"episode": row["job_episode"]} if row["job_id"] else None,
            "error": row["last_error"],
            "settings": creation_modes.Settings.model_validate_json(row["settings_json"]).model_dump(),
            "settingsLocked": False,
            "pointsPerGeneration": POINTS}


def _idle(row, revision: int):
    if row["job_id"]:
        _fail("当前已有一集正在生成，请稍后再试", 409)
    if row["revision"] != revision:
        _fail("项目已更新，请刷新后再试", 409)


@router.get("/availability")
def availability(request: Request):
    current_user(request)
    try:
        creation.model_choice()
        ready = True
    except creation.CreationError:
        ready = False
    return {"enabled": True, "ready": ready, "pointsPerGeneration": POINTS, "maxEpisodes": MAX_EPISODES}


@router.post("/parse")
async def parse_document(request: Request, file: UploadFile = File(...)):
    current_user(request)
    raw = await file.read(MAX_FILE_BYTES + 1)
    await file.close()
    if len(raw) > MAX_FILE_BYTES:
        _fail("文件最大8MB，请按要求整理后再上传", 413)
    text = _read_document(raw, file.filename or "").strip()
    if not text or "\x00" in text:
        _fail("这个文件没有可读取的正文")
    if len(text) > MAX_SOURCE_CHARS:
        _fail("项目原稿超过160万字，请精简后再上传", 413)
    episodes = split_episodes(text)
    return {"text": text, "episodes": [{"number": e["number"], "heading": e["heading"], "length": len(e["source"])} for e in episodes]}


@router.get("/sources")
def sources(request: Request):
    owner = current_user(request)["id"]
    with closing(db()) as conn:
        rows = conn.execute("""SELECT id,title,batch_title,batch_index,batch_total,created_at
            FROM tasks WHERE user_id=? AND status IN ('done','review') ORDER BY created_at DESC LIMIT 100""", (owner,)).fetchall()
    return [dict(row) for row in rows]


@router.get("/sources/{task_id}")
def get_source(task_id: str, request: Request):
    title, text = _task_source(task_id, current_user(request)["id"])
    return {"title": title, "text": text}


@router.get("")
def list_projects(request: Request):
    owner = current_user(request)["id"]
    with closing(db()) as conn:
        rows = conn.execute("SELECT id,title,updated_at AS updatedAt,episodes_json FROM creation_projects WHERE user_id=? ORDER BY updated_at DESC", (owner,)).fetchall()
    items = []
    for row in rows:
        episodes = json.loads(row["episodes_json"])
        items.append({"id": row["id"], "title": row["title"], "updatedAt": row["updatedAt"],
                      "episodeCount": len(episodes), "generatedCount": sum(bool(e.get("output")) for e in episodes),
                      "wordCount": sum(len(e.get("output", "")) for e in episodes)})
    return items


@router.post("", status_code=201)
def create_project(request: Request, body: ProjectInput):
    owner = current_user(request)["id"]
    if bool(body.task_id) == bool(body.source_text.strip()):
        _fail("请选择一份 TXT/DOCX 原稿，或选择系统里已完成的剧本")
    if body.task_id:
        title, text = _task_source(body.task_id, owner)
    else:
        title, text = "剧本创作", body.source_text.strip()
    episodes = split_episodes(text)
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT COUNT(*) FROM creation_projects WHERE user_id=?", (owner,)).fetchone()[0]
        project_title = body.title.strip() or f"剧本创作{count + 1:03d}"
        project_id = uuid.uuid4().hex
        conn.execute("INSERT INTO creation_projects(id,user_id,title,source_text,episodes_json,updated_at) VALUES(?,?,?,?,?,?)",
                     (project_id, owner, project_title, text, _dump(episodes), now_iso()))
        return _project(_get(conn, project_id, owner))


@router.get("/{project_id}")
def get_project(project_id: str, request: Request):
    owner = current_user(request)["id"]
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _recover_expired_jobs(conn)
        return _project(_get(conn, project_id, owner))


@router.patch("/{project_id}/title")
def update_title(project_id: str, request: Request, body: TitleInput):
    owner = current_user(request)["id"]
    title = body.title.strip()
    if not title or len(title) > 100:
        _fail("项目名称不能为空且不超过100个字")
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _get(conn, project_id, owner)
        _idle(row, body.revision)
        conn.execute("UPDATE creation_projects SET title=?,revision=revision+1,updated_at=? WHERE id=?", (title, now_iso(), project_id))
        return _project(_get(conn, project_id, owner))


@router.patch("/{project_id}/source")
def update_source(project_id: str, request: Request, body: SourceInput):
    owner = current_user(request)["id"]
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _get(conn, project_id, owner)
        _idle(row, body.revision)
        episodes = json.loads(row["episodes_json"])
        item = next((e for e in episodes if int(e["number"]) == body.episode), None)
        if not item:
            _fail("找不到这一集", 404)
        if item.get("output"):
            _fail("已生成的剧集请使用右侧编辑功能修改")
        if not body.text.strip() or "\x00" in body.text:
            _fail("原稿不能为空或包含无效字符")
        parts = split_episodes(body.text, body.episode)
        if len(parts) != 1 or parts[0]["number"] != body.episode:
            _fail("请只编辑当前集原稿，并保持当前集标题编号")
        item["source"] = body.text.strip()
        combined = "\n\n".join(e["source"] for e in episodes)
        if len(combined) > MAX_SOURCE_CHARS:
            _fail("项目原稿超过160万字，请精简后重试", 413)
        conn.execute("UPDATE creation_projects SET source_text=?,episodes_json=?,revision=revision+1,updated_at=? WHERE id=?",
                     (combined, _dump(episodes), now_iso(), project_id))
        return _project(_get(conn, project_id, owner))


@router.post("/{project_id}/episodes")
def append_episodes(project_id: str, request: Request, body: AppendInput):
    owner = current_user(request)["id"]
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _get(conn, project_id, owner)
        _idle(row, body.revision)
        episodes = json.loads(row["episodes_json"])
        last = max(e["number"] for e in episodes)
        additions = split_episodes(body.source_text, last + 1)
        if any(e["number"] <= last for e in additions):
            _fail(f"新增原稿请从第{last + 1}集开始，不能覆盖已有剧集")
        if len(episodes) + len(additions) > MAX_EPISODES:
            _fail("单个项目最多上传80集")
        combined = "\n\n".join(e["source"] for e in episodes + additions)
        if len(combined) > MAX_SOURCE_CHARS:
            _fail("项目原稿超过160万字，请精简后重试", 413)
        conn.execute("UPDATE creation_projects SET source_text=?,episodes_json=?,revision=revision+1,updated_at=? WHERE id=?",
                     (combined, _dump(episodes + additions), now_iso(), project_id))
        return _project(_get(conn, project_id, owner))


def _run_generation(project_id: str, owner: str, job_id: str, episode: int, notes: str, model: tuple[str, str]):
    try:
        with closing(db()) as conn:
            row = _get(conn, project_id, owner)
            if row["job_id"] != job_id:
                return
            episodes = json.loads(row["episodes_json"])
            item = next(e for e in episodes if int(e["number"]) == episode)
            prior = [e for e in episodes if int(e["number"]) < episode and e.get("output")][-3:]
            context = {"episode": episode, "source": item["source"], "previous_episodes": prior,
                       "current_draft": item.get("output", ""), "revision_notes": notes}
            job = conn.execute("SELECT * FROM creation_jobs WHERE id=?", (job_id,)).fetchone()
            context.update(provider=model[0], settings=json.loads(job["settings_json"]),
                           bible=json.loads(row["bible_json"]))
            if context["settings"].get("mode", "faithful") != "faithful":
                context["bible"] = creation_modes.bible_for_settings(context["bible"], context["settings"])
                # Bound whole-project context while retaining every episode's speakers
                # and beginning/end. Never send all 1.6M characters per generation.
                context["source_outline"] = [{"episode": e["number"],
                    "speakers": sorted(creation_modes.characters(e["source"])),
                    "opening": e["source"][:350], "ending": e["source"][-350:]}
                    for e in episodes]
                # Continuity comes from earlier completed episodes; a regeneration
                # of episode 1 must not inherit events from episode 2 onward.
                matching_prior = [e for e in prior if e.get("namingCountry", "") ==
                                  creation_modes.naming_scope(context["settings"])]
                context["bible"]["continuity"] = matching_prior[-1].get("continuity", "") if matching_prior else ""
        result, usage = creation.generate(context, model[1])
        with closing(db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM creation_projects WHERE id=? AND user_id=? AND job_id=?", (project_id, owner, job_id)).fetchone()
            job = conn.execute("SELECT * FROM creation_jobs WHERE id=?", (job_id,)).fetchone()
            if not row or not job or job["status"] != "running":
                return
            episodes = json.loads(row["episodes_json"])
            item = next(e for e in episodes if int(e["number"]) == episode)
            item.update(output=result.screenplay, locked=True, version=int(item.get("version", 0)) + 1,
                        fidelityNotes=result.fidelity_notes, generatedAt=now_iso(), notes=notes)
            bible = json.loads(row["bible_json"])
            if isinstance(result, creation_modes.ModeResult):
                item.update(design=result.design, continuity=result.bible.continuity,
                            mode=context["settings"]["mode"],
                            namingCountry=creation_modes.naming_scope(context["settings"]))
                # Project bible stores stable mappings; episode-specific continuity
                # lives with its episode so regenerating an older one is safe.
                bible = creation_modes.save_bible(bible, result.bible, context["settings"])
            conn.execute("UPDATE creation_projects SET bible_json=? WHERE id=?", (_dump(bible), project_id))
            conn.execute("UPDATE creation_projects SET episodes_json=?,revision=revision+1,job_id=NULL,job_episode=NULL,job_started=NULL,last_error='',updated_at=? WHERE id=?",
                         (_dump(episodes), now_iso(), project_id))
            conn.execute("UPDATE creation_jobs SET status='success',provider=?,model=?,usage_json=?,finished_at=? WHERE id=?",
                         (model[0], model[1], _dump(usage), now_iso(), job_id))
    except Exception as exc:
        message = str(exc) if isinstance(exc, creation.CreationError) else "本次生成失败，预扣积分已退回，请重试。"
        if not isinstance(exc, creation.CreationError):
            logger.exception("creation_generation_failed project=%s episode=%s", project_id, episode)
        with closing(db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM creation_projects WHERE id=? AND user_id=? AND job_id=?", (project_id, owner, job_id)).fetchone()
            job = conn.execute("SELECT * FROM creation_jobs WHERE id=?", (job_id,)).fetchone()
            if row and job and job["status"] == "running":
                refund = max(0, int(job["credits_reserved"] or 0) - int(job["credits_refunded"] or 0))
                if refund:
                    _adjust_credits(conn, owner, refund, "refund", f"自定义剧本第{episode}集生成失败退回")
                failed_usage = exc.usage if isinstance(exc, creation.CreationError) else {}
                conn.execute("UPDATE creation_jobs SET status='failed',credits_refunded=?,error=?,usage_json=?,finished_at=? WHERE id=?", (int(job["credits_refunded"] or 0) + refund, message[:400], _dump(failed_usage), now_iso(), job_id))
                conn.execute("UPDATE creation_projects SET job_id=NULL,job_episode=NULL,job_started=NULL,last_error=?,revision=revision+1,updated_at=? WHERE id=?", (message[:400], now_iso(), project_id))


@router.post("/{project_id}/generate", status_code=202)
def generate(project_id: str, request: Request, body: GenerateInput, background: BackgroundTasks):
    owner = current_user(request)["id"]
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _recover_expired_jobs(conn)
        row = _get(conn, project_id, owner)
        _idle(row, body.revision)
        episodes = json.loads(row["episodes_json"])
        item = next((e for e in episodes if int(e["number"]) == body.episode), None)
        if not item or not item.get("source", "").strip():
            _fail("请先在左侧填写这一集的原稿")
        if body.notes.strip() == "" and item.get("output"):
            _fail("重新生成时请填写补充要求，留空不能提交")
        if body.expected_points is not None and body.expected_points != POINTS:
            _fail("积分报价已更新，请刷新后重试", 409)
        saved = creation_modes.Settings.model_validate_json(row["settings_json"])
        settings = body.settings or saved
        if settings.mode != "faithful":
            if not creation_gpt.configured():
                _fail("A/B/C 创作模型尚未配置，请联系管理员。", 503)
            if any(e["number"] < body.episode and not e.get("output") for e in episodes):
                _fail("请先生成前面的剧集，以保持全剧设定与剧情衔接。", 409)
        try:
            model = ("shinemoon" if creation_gpt.configured() else "ark", creation.model_choice())
        except creation.CreationError as exc:
            _fail(str(exc), 503)
        _adjust_credits(conn, owner, -POINTS, "consume", f"自定义剧本创作 · {row['title']} · 第{body.episode}集")
        job_id = uuid.uuid4().hex
        conn.execute("INSERT INTO creation_jobs(id,project_id,user_id,episode,status,credits_reserved,notes,started_at,provider,model,settings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (job_id, project_id, owner, body.episode, "running", POINTS, body.notes.strip(), now_iso(), model[0], model[1], _dump(settings.model_dump())))
        conn.execute("UPDATE creation_projects SET settings_json=? WHERE id=?", (_dump(settings.model_dump()), project_id))
        conn.execute("UPDATE creation_projects SET job_id=?,job_episode=?,job_started=?,last_error='',updated_at=? WHERE id=?",
                     (job_id, body.episode, time.time(), now_iso(), project_id))
        background.add_task(_run_generation, project_id, owner, job_id, body.episode, body.notes.strip(), model)
        return _project(_get(conn, project_id, owner))


@router.put("/{project_id}/episodes/{episode}")
def save_episode(project_id: str, episode: int, request: Request, body: SaveInput):
    owner = current_user(request)["id"]
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _get(conn, project_id, owner)
        _idle(row, body.revision)
        episodes = json.loads(row["episodes_json"])
        item = next((e for e in episodes if int(e["number"]) == episode), None)
        if not item or not item.get("output"):
            _fail("这一集还没有生成稿", 404)
        if not body.content.strip() or "\x00" in body.content:
            _fail("生成稿不能为空或包含无效字符")
        item.update(output=body.content.strip(), locked=True, version=int(item.get("version", 0)) + 1, editedAt=now_iso())
        conn.execute("UPDATE creation_projects SET episodes_json=?,revision=revision+1,updated_at=? WHERE id=?", (_dump(episodes), now_iso(), project_id))
        return _project(_get(conn, project_id, owner))


def _docx(content: str) -> bytes:
    paragraphs = "".join(f"<w:p><w:r><w:t xml:space=\"preserve\">{html.escape(line)}</w:t></w:r></w:p>" for line in content.splitlines() or [""])
    document = f"<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?><w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\"><w:body>{paragraphs}<w:sectPr/></w:body></w:document>"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<?xml version=\"1.0\"?><Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\"><Default Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/><Default Extension=\"xml\" ContentType=\"application/xml\"/><Override PartName=\"/word/document.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml\"/></Types>")
        archive.writestr("_rels/.rels", "<?xml version=\"1.0\"?><Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\"><Relationship Id=\"rId1\" Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument\" Target=\"word/document.xml\"/></Relationships>")
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


@router.get("/{project_id}/download")
def download(project_id: str, request: Request, fmt: Literal["txt", "md", "docx"] = "md", episodes: str = ""):
    owner = current_user(request)["id"]
    with closing(db()) as conn:
        row = _get(conn, project_id, owner)
    if episodes and any(not value.strip().isdigit() or not 1 <= int(value.strip()) <= MAX_EPISODES for value in episodes.split(",")):
        _fail("导出剧集编号无效")
    values = [int(value.strip()) for value in episodes.split(",")] if episodes else []
    selected = [e for e in json.loads(row["episodes_json"]) if (not values or int(e["number"]) in values) and e.get("output")]
    if not selected:
        _fail("请选择至少一集已生成的剧本", 422)
    content = "\n\n".join(e["output"] for e in selected)
    if fmt == "docx":
        return Response(_docx(content), media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        headers={"Content-Disposition": f'attachment; filename="creation-{project_id}.docx"'})
    if fmt == "txt":
        content = re.sub(r"^#{1,6}\s*", "", content, flags=re.M)
    return Response(content.encode("utf-8"), media_type="text/markdown;charset=utf-8" if fmt == "md" else "text/plain;charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="creation-{project_id}.{fmt}"'})
