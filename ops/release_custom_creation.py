"""Release custom screenplay creation to staging; no production target."""
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys

import release_quality_ledger as common
from release_gpu_transport import stop_when_compute_idle
from release_script_adaptation import restore, verify_adaptation_idle, verify_config

REF = "codex/adaptation-ui-polish-20261128"
SOURCE_BASE = "61537ea0099b5704990ec0a67cb273e36240cbe9"
BASE_BUILD = "adaptation-ui-20261128-61537ea"
PROJECT, PROTECTED, PORT = "jubianbian-staging", "jubianbian", 18000
ROOT = Path("/opt/jubianbian-staging")
ASSETS = ["backend/app/" + name + ".py" for name in ("config", "main", "providers", "creation", "creation_routes")]
ASSETS += ["web-staging/" + name for name in
           ("index.html", "css/app.css", "js/app.js", "js/api.js", "js/creation.js")]
NEW_FILES = {"backend/app/creation.py", "backend/app/creation_routes.py", "web-staging/js/creation.js"}
TESTS = ["test_creation", "test_adaptation", "test_language_pricing", "test_ark_transport", "test_ark_response_recovery"]
SMOKE = "backend/creation_smoke.py"
ALLOWED = set(ASSETS + ["backend/test_creation.py", "backend/test_ark_response_recovery.py", SMOKE,
    "web-staging/test-workspace-ui.cjs", "ops/release_custom_creation.py",
    "ops/test_release_custom_creation.py", "ops/custom-creation-verification-2026-11-30.md"])


def verify_idle(connection):
    verify_adaptation_idle(connection)
    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE name='creation_projects'").fetchone()
    if exists and connection.execute("SELECT count(*) FROM creation_projects WHERE job_id IS NOT NULL").fetchone()[0]:
        raise RuntimeError("Release deferred: active custom screenplay jobs")


def verify_scope(commit):
    changed = set(common.git("diff", "--name-only", SOURCE_BASE, commit).decode().splitlines())
    assert changed and changed <= ALLOWED, "Unexpected release files: " + str(changed - ALLOWED)
    common.git("merge-base", "--is-ancestor", SOURCE_BASE, commit)


def fetch(commit):
    assert common.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    common.git("fetch", "--no-tags", "origin", REF)
    assert common.git("rev-parse", "FETCH_HEAD").decode().strip() == commit, "Not the pushed branch head"
    verify_scope(commit)


def prepare(commit, base, build):
    fetch(commit)
    stage, production = common.fingerprint(PROJECT), common.fingerprint(PROTECTED)
    before = common.inspect(PROJECT)
    env = common.environment(before)
    assert env["JBB_ENVIRONMENT"] == "staging" and env["JBB_BUILD_VERSION"] == BASE_BUILD
    common.health(PORT, "staging", BASE_BUILD)
    common.verify_files(PROJECT, PORT, {p: common.digest(common.git("show", SOURCE_BASE + ":" + p)) for p in ASSETS if p not in NEW_FILES})
    hashes = {}
    for path in ASSETS:
        data = common.normalized(common.git("show", commit + ":" + path))
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        hashes[path] = common.digest(data)
    checks = ["backend/" + name + ".py" for name in TESTS]
    for path in checks + [SMOKE]:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(common.git("show", commit + ":" + path))
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    common.run(["docker", "tag", before["Image"], pinned])
    dockerfile = base / "Dockerfile.staging"
    dockerfile.write_text("FROM " + pinned + "\n" + "".join("COPY " + p + " /app/" + p + "\n" for p in ASSETS))
    common.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, "-f", dockerfile, base])
    command = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1",
        "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/jbb-ui-tests",
        "-e", "PYTHONDONTWRITEBYTECODE=1"]
    for path in checks:
        command += ["-v", str(base / path) + ":/app/" + path + ":ro"]
    common.run(command + ["-w", "/app/backend", "--entrypoint", "python", image, "-m", "unittest", *TESTS])
    assert common.fingerprint(PROJECT) == stage
    assert common.fingerprint(PROTECTED) == production
    record = dict(commit=commit, build=build, files=hashes, image=image,
        imageId=json.loads(common.output(["docker", "image", "inspect", image]))[0]["Id"],
        stagingBefore=stage, productionBefore=production, checksPassed=True,
        smokeDigest=common.digest((base / SMOKE).read_bytes()))
    (base / "prepared.json").write_text(json.dumps(record, indent=2))
    print("CREATION_PREPARED", commit, "isolated regression passed", flush=True)


def smoke(commit, base, build):
    fetch(commit)
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["build"] == build and record["checksPassed"]
    assert common.fingerprint(PROJECT) == record["stagingBefore"]
    assert common.fingerprint(PROTECTED) == record["productionBefore"]
    assert common.digest((base / SMOKE).read_bytes()) == record["smokeDigest"]
    assert json.loads(common.output(["docker", "image", "inspect", record["image"]]))[0]["Id"] == record["imageId"]
    staging_env = common.environment(common.inspect(PROJECT))
    names = [name for name in staging_env if name.startswith("ARK_") or name == "JBB_CREATION_MODEL"]
    env = dict(os.environ)
    env.update({name: staging_env[name] for name in names})
    command = ["docker", "run", "--rm", "--memory=1g", "--cpus=1",
        "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/jbb-creation-smoke",
        "-v", str(base / SMOKE) + ":/app/backend/creation_smoke.py:ro"]
    for name in names:
        command += ["-e", name]
    report = common.output(command + ["-w", "/app/backend", "--entrypoint", "python", record["image"], "creation_smoke.py"], env=env)
    record["modelSmoke"] = json.loads(report)
    assert record["modelSmoke"]["verified"] and record["modelSmoke"]["verifiedAccounts"] == 3
    assert common.fingerprint(PROJECT) == record["stagingBefore"]
    assert common.fingerprint(PROTECTED) == record["productionBefore"]
    (base / "prepared.json").write_text(json.dumps(record, indent=2))
    print("CREATION_MODEL_VERIFIED", record["modelSmoke"], flush=True)


def deploy(commit, base, build):
    fetch(commit)
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["build"] == build and record["checksPassed"]
    assert record["modelSmoke"]["verified"] and record["modelSmoke"]["verifiedAccounts"] == 3
    assert common.fingerprint(PROJECT) == record["stagingBefore"]
    assert common.fingerprint(PROTECTED) == record["productionBefore"]
    assert json.loads(common.output(["docker", "image", "inspect", record["image"]]))[0]["Id"] == record["imageId"]
    before = common.inspect(PROJECT)
    old_env = common.environment(before)
    assert old_env["JBB_ENVIRONMENT"] == "staging" and old_env["JBB_BUILD_VERSION"] == BASE_BUILD
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(p).parent == ROOT for p in files)
    overlay, hold = ROOT / ("release-" + build + ".yml"), ROOT / ".staging-deploy-hold"
    assert not overlay.exists()
    compose = common.compose_args(PROJECT, ROOT, files)
    updated = common.compose_args(PROJECT, ROOT, files + [str(overlay)])
    config = json.loads(common.output(compose + ["config", "--format", "json"]))
    backup = base / ("backup-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    backup.mkdir(mode=0o700)
    paths = [overlay, hold, *(ROOT / p for p in ASSETS)]
    existed = {p for p in paths if p.exists()}
    for path in existed:
        target = backup / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    record["backup"] = str(backup)
    stopped = False
    try:
        overlay.write_text(json.dumps({"services": {"app": {"image": record["image"],
            "environment": {"JBB_BUILD_VERSION": build}}}}, indent=2))
        verify_config(config, json.loads(common.output(updated + ["config", "--format", "json"])), record["image"], build)
        hold.write_text("Pinned " + build + "; commit " + commit + "\n")
        record["tasksAtSwitch"] = stop_when_compute_idle(PROJECT, verify_idle=verify_idle)
        stopped = True
        with sqlite3.connect(str(common.database(PROJECT))) as source, sqlite3.connect(str(backup / "before.sqlite3")) as snapshot:
            source.backup(snapshot)
        for path in ASSETS:
            assert common.digest((base / path).read_bytes()) == record["files"][path]
            target = ROOT / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base / path, target)
        common.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        record["health"] = common.health(PORT, "staging", build)
        current = common.inspect(PROJECT)
        assert current["Image"] == record["imageId"]
        assert common.environment(current) == dict(old_env, JBB_BUILD_VERSION=build)
        assert common.mounts(current) == common.mounts(before)
        assert current["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        common.verify_files(PROJECT, PORT, record["files"])
        assert common.fingerprint(PROTECTED) == record["productionBefore"], "Production changed"
        record.update(verified=True, productionAfter=common.fingerprint(PROTECTED))
        (base / "deployment.json").write_text(json.dumps(record, indent=2))
        print("CREATION_STAGING_VERIFIED", commit, build, "production runtime unchanged", flush=True)
    except BaseException as exc:
        record["failure"] = type(exc).__name__
        (base / "deployment-failure.json").write_text(json.dumps(record, indent=2))
        if stopped and common.inspect(PROJECT)["State"]["Running"]:
            try:
                stop_when_compute_idle(PROJECT, verify_idle=verify_idle)
            except RuntimeError:
                record["rollbackDeferredActiveTasks"] = True
                (base / "deployment-failure.json").write_text(json.dumps(record, indent=2))
                raise
        restore(paths if stopped else [overlay, hold], existed, backup, ROOT)
        if stopped:
            common.run(compose + ["up", "-d", "--no-build", "--no-deps", "app"])
            common.health(PORT, "staging", BASE_BUILD)
        raise


def main(argv=None):
    args = sys.argv if argv is None else argv
    if len(args) != 3 or args[1] not in {"prepare", "smoke", "deploy"} or not re.fullmatch(r"[0-9a-f]{40}", args[2]):
        raise ValueError("usage: release_custom_creation.py prepare|smoke|deploy SHA (staging only)")
    mode, commit = args[1:]
    build = "custom-creation-20261130-" + commit[:7]
    base = Path("/opt/jubianbian-" + build)
    import fcntl
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base.mkdir(mode=0o700, exist_ok=True)
        {"prepare": prepare, "smoke": smoke, "deploy": deploy}[mode](commit, base, build)


if __name__ == "__main__":
    main()
