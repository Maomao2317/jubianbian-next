"""Release complete-batch identity reconciliation to staging only."""
import datetime
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import release_quality_ledger as common
from release_custom_creation import verify_idle
from release_gpu_transport import stop_when_compute_idle
from release_script_adaptation import restore, verify_config

REF = "codex/cast-identity-20261202"
SOURCE_BASE = "3e1522832209629ba200cea59cfd32898eae1a5b"
BASE_BUILD = "batch-identity-20261202-3e15228"
PROJECT, PROTECTED, PORT = "jubianbian-staging", "jubianbian", 18000
ROOT = Path("/opt/jubianbian-staging")
APP_FILES = ["backend/app/" + name + ".py" for name in
             ("providers", "script", "task_store", "worker", "batch_identity", "batch_identity_store")]
BASE_FILES = APP_FILES
TESTS = ["test_" + name for name in (
    "batch_identity", "batch_concurrency", "route_queue", "large_batch", "cast_evidence",
    "provider_delivery", "script_quality", "visual_description", "dialogue_export",
    "ark_response_recovery", "recognition_regressions", "subtitle_priority")]
ALLOWED = set(APP_FILES + ["backend/" + name + ".py" for name in TESTS] + [
    "ops/release_cast_identity.py", "ops/test_release_cast_identity.py",
    "ops/cast-identity-staging-2026-12-02.md", "ops/check_batch_identity.py"])


def verify_scope(commit):
    changed = set(common.git("diff", "--name-only", SOURCE_BASE, commit).decode().splitlines())
    assert {"backend/app/script.py", "backend/app/batch_identity.py"} <= changed <= ALLOWED, "Unexpected release files: " + str(changed - ALLOWED)
    common.git("merge-base", "--is-ancestor", SOURCE_BASE, commit)


def fetch(commit):
    assert common.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    common.git("fetch", "--no-tags", "origin", REF)
    assert common.git("rev-parse", "FETCH_HEAD").decode().strip() == commit, "Not the pushed branch head"
    verify_scope(commit)


def image_id(image):
    return json.loads(common.output(["docker", "image", "inspect", image]))[0]["Id"]


def verify_runtime(before, image, env):
    current = common.inspect(PROJECT)
    assert current["Image"] == image, "Runtime image differs"
    assert common.environment(current) == env, "Runtime settings differ"
    assert common.mounts(current) == common.mounts(before), "Data mounts differ"
    assert current["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"], "Ports differ"


def rollback_runtime(before, compose, base):
    # The existing compose image tag may not identify the running baseline.
    # Pin its exact image and effective settings for a reproducible rollback.
    overlay = base / "rollback-runtime.yml"
    overlay.touch(mode=0o600, exist_ok=True)
    overlay.chmod(0o600)
    env = common.environment(before)
    overlay.write_text(json.dumps({"services": {"app": {
        "image": before["Image"],
        "environment": {key: value.replace("$", "$$") for key, value in env.items()},
    }}}))
    common.run(compose + ["-f", str(overlay), "up", "-d", "--no-build", "--no-deps", "app"])
    common.health(PORT, "staging", env["JBB_BUILD_VERSION"])
    verify_runtime(before, before["Image"], env)


def verify_all_idle(connection):
    verify_idle(connection)
    if connection.execute("SELECT 1 FROM tasks WHERE status='finalizing' LIMIT 1").fetchone():
        raise RuntimeError("Release deferred: batch identity finalization is active")


def prepare(commit, base, build):
    fetch(commit)
    stage, production = common.fingerprint(PROJECT), common.fingerprint(PROTECTED)
    before = common.inspect(PROJECT)
    env = common.environment(before)
    assert env["JBB_ENVIRONMENT"] == "staging" and env["JBB_BUILD_VERSION"] == BASE_BUILD
    assert env.get("JBB_VIDEO_PROVIDER") == "ark", "Expected current Doubao provider"
    common.health(PORT, "staging", BASE_BUILD)
    common.verify_files(PROJECT, PORT, {
        path: common.digest(common.git("show", SOURCE_BASE + ":" + path)) for path in BASE_FILES})
    hashes = {}
    checks = ["backend/" + name + ".py" for name in TESTS]
    for path in APP_FILES + checks:
        data = common.normalized(common.git("show", commit + ":" + path))
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if path in APP_FILES:
            hashes[path] = common.digest(data)
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    common.run(["docker", "tag", before["Image"], pinned])
    dockerfile = base / "Dockerfile.staging"
    dockerfile.write_text("FROM " + pinned + "\n" + "".join(
        "COPY " + path + " /app/" + path + "\n" for path in APP_FILES))
    common.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, "-f", dockerfile, base])
    command = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1",
        "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/jbb-cast-tests",
        "-e", "PYTHONDONTWRITEBYTECODE=1"]
    for path in checks:
        command += ["-v", str(base / path) + ":/app/" + path + ":ro"]
    with (base / "backend-tests.log").open("w") as log:
        common.run(command + ["-w", "/app/backend", "--entrypoint", "python", image,
            "-m", "unittest", "-q", *TESTS], stdout=log, stderr=subprocess.STDOUT)
    print("\n".join((base / "backend-tests.log").read_text().splitlines()[-5:]), flush=True)
    assert common.fingerprint(PROJECT) == stage
    assert common.fingerprint(PROTECTED) == production
    record = dict(commit=commit, build=build, files=hashes, image=image, imageId=image_id(image),
        previousImage=before["Image"], stagingBefore=stage, productionBefore=production,
        provider=env.get("JBB_VIDEO_PROVIDER"), model=env.get("ARK_MODEL"), checksPassed=True)
    (base / "prepared.json").write_text(json.dumps(record, indent=2))
    print("CAST_PREPARED", commit, "isolated regression passed; runtimes unchanged", flush=True)


def deploy(commit, base, build):
    fetch(commit)
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["build"] == build and record["checksPassed"]
    assert common.fingerprint(PROJECT) == record["stagingBefore"]
    assert common.fingerprint(PROTECTED) == record["productionBefore"]
    assert image_id(record["image"]) == record["imageId"]
    before = common.inspect(PROJECT)
    old_env = common.environment(before)
    assert old_env["JBB_ENVIRONMENT"] == "staging" and old_env["JBB_BUILD_VERSION"] == BASE_BUILD
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(path).parent == ROOT for path in files)
    overlay, hold = ROOT / ("release-" + build + ".yml"), ROOT / ".staging-deploy-hold"
    assert not overlay.exists()
    compose = common.compose_args(PROJECT, ROOT, files)
    updated = common.compose_args(PROJECT, ROOT, files + [str(overlay)])
    config = json.loads(common.output(compose + ["config", "--format", "json"]))
    backup = base / ("backup-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    backup.mkdir(mode=0o700)
    paths = [overlay, hold, *(ROOT / path for path in APP_FILES)]
    existed = {path for path in paths if path.exists()}
    for path in existed:
        target = backup / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    record["backup"] = str(backup)
    stopped = False
    try:
        overlay.write_text(json.dumps({"services": {"app": {"image": record["image"],
            "environment": {"JBB_BUILD_VERSION": build}}}}, indent=2))
        planned = json.loads(common.output(updated + ["config", "--format", "json"]))
        verify_config(config, planned, record["image"], build)
        expected_env = dict(old_env, JBB_BUILD_VERSION=build)
        assert all(expected_env.get(key) == str(value).replace("$$", "$")
            for key, value in planned["services"]["app"]["environment"].items()), "Compose/runtime settings differ"
        hold.write_text("Pinned " + build + "; pushed commit " + commit + "\n")
        record["tasksAtSwitch"] = stop_when_compute_idle(PROJECT, verify_idle=verify_all_idle)
        stopped = True
        for path in APP_FILES:
            assert common.digest((base / path).read_bytes()) == record["files"][path]
            target = ROOT / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base / path, target)
        common.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        record["health"] = common.health(PORT, "staging", build)
        verify_runtime(before, record["imageId"], expected_env)
        common.verify_files(PROJECT, PORT, record["files"])
        assert common.fingerprint(PROTECTED) == record["productionBefore"], "Production changed"
        record.update(verified=True, productionAfter=common.fingerprint(PROTECTED),
            stagingAfter=common.fingerprint(PROJECT), configurationPreserved=True,
            mountsPreserved=True, portsPreserved=True,
            verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        (base / "deployment.json").write_text(json.dumps(record, indent=2))
        print("CAST_STAGING_VERIFIED", commit, build, "production runtime unchanged", flush=True)
    except BaseException as exc:
        record["failure"] = type(exc).__name__
        (base / "deployment-failure.json").write_text(json.dumps(record, indent=2))
        if stopped and common.inspect(PROJECT)["State"]["Running"]:
            try:
                stop_when_compute_idle(PROJECT, verify_idle=verify_all_idle)
            except RuntimeError:
                record["rollbackDeferredActiveTasks"] = True
                (base / "deployment-failure.json").write_text(json.dumps(record, indent=2))
                raise
        restore(paths if stopped else [overlay, hold], existed, backup, ROOT)
        if stopped:
            rollback_runtime(before, compose, base)
        raise


def main(argv=None):
    args = sys.argv if argv is None else argv
    if len(args) != 3 or args[1] not in {"prepare", "deploy"} or not re.fullmatch(r"[0-9a-f]{40}", args[2]):
        raise ValueError("usage: release_cast_identity.py prepare|deploy SHA (staging only)")
    mode, commit = args[1:]
    build = "batch-identity-20261202-" + commit[:7]
    base = Path("/opt/jubianbian-" + build)
    import fcntl
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base.mkdir(mode=0o700, exist_ok=True)
        (prepare if mode == "prepare" else deploy)(commit, base, build)


if __name__ == "__main__":
    main()
