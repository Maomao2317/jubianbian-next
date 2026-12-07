"""Release creation preference controls to staging; preserve all provider settings."""
import copy
import datetime
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys

import release_quality_ledger as common
from release_creation_modes import verify_idle
from release_gpu_transport import stop_when_compute_idle
from release_script_adaptation import restore

REF = "codex/episode-title-staging-20261203"
SOURCE_BASE = "673bed20d3104fd3338d4bfcd1336257e997b7f9"
BASE_BUILD = "creation-modes-20261207-673bed2"
PROJECT, PROTECTED, PORT = "jubianbian-staging", "jubianbian", 18000
ROOT = Path("/opt/jubianbian-staging")
ASSETS = ["backend/app/creation_routes.py", "web-staging/index.html",
          "web-staging/css/app.css", "web-staging/js/creation.js"]
TESTS = ["test_creation", "test_creation_modes"]
CHECKS = ["backend/" + name + ".py" for name in TESTS]
ALLOWED = set(ASSETS + CHECKS + ["backend/creation_modes_smoke.py",
    "web-staging/test-creation-modes.cjs", "ops/release_creation_options.py",
    "ops/creation-options-staging-2026-12-07.md"])


def fetch(commit):
    assert common.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    common.git("fetch", "--no-tags", "origin", REF)
    assert common.git("rev-parse", "FETCH_HEAD").decode().strip() == commit, "Not the pushed branch head"
    common.git("merge-base", "--is-ancestor", SOURCE_BASE, commit)
    changed = set(common.git("diff", "--name-only", SOURCE_BASE, commit).decode().splitlines())
    assert set(ASSETS) <= changed <= ALLOWED, "Unexpected release files: " + str(changed - ALLOWED)


def verify_config(old, new, image, build):
    adjusted = copy.deepcopy(new)
    app, old_app = adjusted["services"]["app"], old["services"]["app"]
    assert app["image"] == image and app["environment"]["JBB_BUILD_VERSION"] == build
    app["image"] = old_app["image"]
    app["environment"]["JBB_BUILD_VERSION"] = old_app["environment"]["JBB_BUILD_VERSION"]
    assert adjusted == old, "Unrelated Compose configuration changed"


def prepare(commit, base, build):
    fetch(commit)
    stage, production = common.fingerprint(PROJECT), common.fingerprint(PROTECTED)
    before = common.inspect(PROJECT)
    env = common.environment(before)
    assert env["JBB_ENVIRONMENT"] == "staging" and env["JBB_BUILD_VERSION"] == BASE_BUILD
    common.health(PORT, "staging", BASE_BUILD)
    common.verify_files(PROJECT, PORT, {p: common.digest(common.git("show", SOURCE_BASE + ":" + p)) for p in ASSETS})
    hashes = {}
    for path in ASSETS + CHECKS:
        data = common.normalized(common.git("show", commit + ":" + path))
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if path in ASSETS:
            hashes[path] = common.digest(data)
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    common.run(["docker", "tag", before["Image"], pinned])
    dockerfile = base / "Dockerfile.staging"
    dockerfile.write_text("FROM " + pinned + "\n" + "".join("COPY " + p + " /app/" + p + "\n" for p in ASSETS))
    common.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, "-f", dockerfile, base])
    command = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1",
        "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/jbb-creation-options-tests",
        "-e", "PYTHONDONTWRITEBYTECODE=1"]
    for path in CHECKS:
        command += ["-v", str(base / path) + ":/app/" + path + ":ro"]
    common.run(command + ["-w", "/app/backend", "--entrypoint", "python", image, "-m", "unittest", *TESTS])
    assert common.fingerprint(PROJECT) == stage and common.fingerprint(PROTECTED) == production
    record = dict(commit=commit, build=build, files=hashes, image=image,
        imageId=json.loads(common.output(["docker", "image", "inspect", image]))[0]["Id"],
        stagingBefore=stage, productionBefore=production, checksPassed=True)
    (base / "prepared.json").write_text(json.dumps(record, indent=2))
    print("CREATION_OPTIONS_PREPARED", commit, "isolated regression passed", flush=True)


def deploy(commit, base, build):
    fetch(commit)
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["build"] == build and record["checksPassed"]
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
        overlay.touch(mode=0o600)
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
        print("CREATION_OPTIONS_STAGING_VERIFIED", commit, build, "production runtime unchanged", flush=True)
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


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in {"prepare", "deploy"} or not re.fullmatch(r"[0-9a-f]{40}", sys.argv[2]):
        raise ValueError("usage: release_creation_options.py prepare|deploy SHA (staging only)")
    mode, commit = sys.argv[1:]
    build = "creation-options-20261207-" + commit[:7]
    base = Path("/opt/jubianbian-" + build)
    import fcntl
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base.mkdir(mode=0o700, exist_ok=True)
        {"prepare": prepare, "deploy": deploy}[mode](commit, base, build)


if __name__ == "__main__":
    main()
