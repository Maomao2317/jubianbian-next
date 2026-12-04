"""Restore the compatible GPU video protocol without interrupting work.

prepare SHA validates the unchanged production image in a private staging service.
deploy SHA waits for all video/creation work to finish, then changes one setting.
"""
import copy
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import promote_custom_creation as release

c = release.c
BASE = "30a95ad332e6eccc6cc38df4876d788adf05eecd"
KEY = "JBB_OCR_REMOTE_PAGE_TRANSPORT"
SELF = "ops/restore_gpu_video_transport.py"
ALLOWED = {SELF, "ops/test_restore_gpu_video_transport.py", "ops/gpu-video-transport-restored-2026-12-04.md"}
PROJECT = "jubianbian"
SMOKE = r'''
import json,subprocess,tempfile,time
from pathlib import Path
from urllib.request import Request,urlopen
from app import config
from app.remote_ocr import request_ocr
from app.remote_circuit import CircuitOpen
from app.evidence import _adaptive_ocr_times
assert config.OCR_REMOTE_PAGE_TRANSPORT is False
with tempfile.TemporaryDirectory(prefix="jbb-gpu-video-check-") as d:
 p=Path(d)/"synthetic.mp4"
 subprocess.run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-f","lavfi","-i",
  "color=c=white:s=640x360:r=25:d=3,drawtext=text=GPU TEST 123:fontcolor=black:fontsize=48:x=80:y=150",
  "-c:v","libx264","-threads","1","-pix_fmt","yuv420p",str(p)],check=True,timeout=20,capture_output=True)
 started=time.monotonic(); deadline=started+330
 while True:
  try:
   result=request_ocr(p,3,len(_adaptive_ocr_times(3)))
   break
  except CircuitOpen:
   if time.monotonic()>=deadline:raise
   time.sleep(5)
 assert result["provider"]=="paddleocr-gpu" and result["status"]=="available" and result["sampling"]["complete"]
 assert any("GPU" in item["text"].upper() for item in result["items"])
 with urlopen(Request(config.ASR_REMOTE_URL+"/health",headers={"Authorization":"Bearer "+config.ASR_REMOTE_TOKEN}),timeout=5) as r:
  assert json.load(r)["asrReady"] is True
 print(json.dumps(dict(verified=True,videoProtocol=True,completeSampling=True,asrReady=True,seconds=round(time.monotonic()-started,3))))
'''


def verify_config(old, new, image):
    expected = copy.deepcopy(old)
    expected["services"]["app"]["image"] = image
    expected["services"]["app"]["environment"][KEY] = "0"
    assert new == expected, "Configuration differs beyond pinned image and OCR transport"


def idle_state(conn):
    state = dict(conn.execute("SELECT status,count(*) FROM tasks GROUP BY status"))
    assert not any(state.get(s, 0) for s in ("queued", "running", "uploading", "finalizing")), "Active video work"
    assert not conn.execute("SELECT count(*) FROM tasks WHERE status='paused' AND stage='uploading'").fetchone()[0], "Paused uploads active"
    for table in ("creation_projects", "adaptations"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            assert not conn.execute("SELECT count(*) FROM " + table + " WHERE job_id IS NOT NULL").fetchone()[0], "Active creation work"
    return state


def fetch(commit):
    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert c.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    c.git("fetch", "--no-tags", "origin", commit)
    assert c.git("rev-parse", "FETCH_HEAD").decode().strip() == commit
    c.git("merge-base", "--is-ancestor", BASE, commit)
    assert set(c.git("diff", "--name-only", BASE, commit).decode().splitlines()) <= ALLOWED
    assert c.normalized(Path(__file__).read_bytes()) == c.normalized(c.git("show", commit + ":" + SELF))


def smoke(container):
    return json.loads(c.output(["docker", "exec", "-e", "PYTHONPATH=/app/backend", container, "python", "-c", SMOKE]))


def prepare(commit, base):
    before = c.inspect(PROJECT)
    env = c.environment(before)
    assert env["JBB_ENVIRONMENT"] == "production" and env.get(KEY) == "1"
    protected = c.fingerprint("jubianbian-staging")
    original = release.manifest(PROJECT + "-app-1")
    name = "jbb-gpu-video-canary-" + commit[:7]
    args = ["docker", "run", "-d", "--name", name, "--memory=1g", "--cpus=1", "-p", "127.0.0.1:18080:8000",
            "-e", "JBB_ENVIRONMENT=staging", "-e", KEY + "=0", "-e", "JBB_BUILD_VERSION=" + env["JBB_BUILD_VERSION"]]
    runtime = dict(os.environ)
    for key in ("JBB_OCR_REMOTE_URL", "JBB_OCR_REMOTE_TOKEN", "JBB_ASR_REMOTE_URL", "JBB_ASR_REMOTE_TOKEN"):
        runtime[key] = env[key]
        args += ["-e", key]
    c.run(args + [before["Image"]], env=runtime)
    try:
        c.health(18080, "staging", env["JBB_BUILD_VERSION"])
        release.check_api(18080)
        result = smoke(name)
        assert result["verified"]
        assert release.manifest(name) == original
        assert c.fingerprint(PROJECT) == [before["Id"], before["Image"], before["State"]["StartedAt"]]
        assert c.fingerprint("jubianbian-staging") == protected
        release.save(base / "prepared.json", dict(commit=commit, image=before["Image"], build=env["JBB_BUILD_VERSION"],
            productionBefore=c.fingerprint(PROJECT), stagingBefore=protected, manifest=original,
            stagingVerified=True, stagingSmoke=result))
    finally:
        c.run(["docker", "stop", "--time", "5", name])
    print("GPU_VIDEO_TRANSPORT_PREPARED", commit, result, flush=True)


def deploy(commit, base):
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["stagingVerified"]
    assert not (base / "deployment.json").exists()
    assert c.fingerprint(PROJECT) == record["productionBefore"]
    assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
    before = c.inspect(PROJECT)
    old_env = c.environment(before)
    assert old_env.get(KEY) == "1" and before["Image"] == record["image"]
    root = release.ROOT
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(p).parent == root for p in files)
    compose = c.compose_args(PROJECT, root, files)
    old = json.loads(c.output(compose + ["config", "--format", "json"]))
    overlay = root / ("restore-gpu-video-" + commit[:7] + ".yml")
    assert not overlay.exists()
    overlay.write_text(json.dumps({"services": {"app": {"image": record["image"], "environment": {KEY: "0"}}}}))
    updated = c.compose_args(PROJECT, root, files + [str(overlay)])
    stopped = False
    try:
        verify_config(old, json.loads(c.output(updated + ["config", "--format", "json"])), record["image"])
        deadline = time.monotonic() + 10800
        while True:
            assert c.fingerprint(PROJECT) == record["productionBefore"], "Production changed while waiting"
            with sqlite3.connect(str(c.database(PROJECT)), timeout=5) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    state = idle_state(conn)
                except AssertionError:
                    counts = dict(conn.execute("SELECT status,count(*) FROM tasks WHERE status IN ('queued','running','uploading','finalizing') GROUP BY status"))
                    conn.rollback()
                else:
                    record["tasksAtSwitch"] = state
                    stopped = True
                    c.run(["docker", "stop", "--time", "15", PROJECT + "-app-1"], timeout=30)
                    conn.rollback()
                    break
            release.save(base / "waiting.json", dict(utc=datetime.datetime.now(datetime.timezone.utc).isoformat(), counts=counts))
            print("WAITING_FOR_IDLE", counts, flush=True)
            assert time.monotonic() < deadline, "No idle window within three hours"
            time.sleep(10)
        c.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        c.health(8000, "production", record["build"])
        after = c.inspect(PROJECT)
        assert after["Image"] == record["image"]
        assert c.environment(after) == dict(old_env, **{KEY: "0"})
        assert c.mounts(after) == c.mounts(before) and after["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        assert release.manifest(PROJECT + "-app-1") == record["manifest"]
        result = smoke(PROJECT + "-app-1")
        assert result["verified"]
        assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
        record.update(verified=True, productionSmoke=result, productionAfter=c.fingerprint(PROJECT),
            stagingUnchanged=True, imageUnchanged=True, onlyChangedSetting=KEY,
            verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        release.save(base / "deployment.json", record)
        print("GPU_VIDEO_TRANSPORT_RESTORED", commit, result, flush=True)
    except BaseException:
        if stopped:
            with sqlite3.connect(str(c.database(PROJECT)), timeout=5) as conn:
                conn.execute("BEGIN IMMEDIATE")
                idle_state(conn)
                c.run(["docker", "stop", "--time", "15", PROJECT + "-app-1"], timeout=30)
                conn.rollback()
            c.run(compose + ["up", "-d", "--no-build", "--no-deps", "app"])
            c.health(8000, "production", record["build"])
        overlay.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    mode, commit = sys.argv[1:]
    assert mode in ("prepare", "deploy")
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fetch(commit)
        base = Path("/opt/jbb-gpu-video-restore-20261204-" + commit[:7])
        base.mkdir(mode=0o700, exist_ok=True)
        (prepare if mode == "prepare" else deploy)(commit, base)
