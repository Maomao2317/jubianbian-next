"""Promote only custom creation over the pinned production video implementation.

prepare SHA builds and verifies the identical image in a private staging canary;
deploy SHA switches production after an atomic idle check and database backup.
The existing staging application is protected throughout.
"""
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from urllib.error import HTTPError
from urllib.request import urlopen

import release_quality_ledger as c

REF = "codex/production-custom-creation-20261202"
BASE = "aa7d073"
PRODUCTION_IMAGE = "sha256:6db75655a0a2d77a7b9f4e8967f4372789aa76e08cebea56d3c0f9b4c3397614"
BASE_BUILD = "ark-network-recovery-20261126-aa7d073"
ROOT = Path("/opt/jubianbian")
ASSETS = ["backend/app/" + name + ".py" for name in (
    "config", "main", "creation", "creation_routes", "creation_contract", "creation_transport")]
ASSETS += ["web-staging/" + name for name in (
    "index.html", "css/app.css", "js/api.js", "js/app.js", "js/creation.js")]
NEW = {p for p in ASSETS if "creation" in p}
TESTS = ["test_creation", "test_creation_transport", "test_language_pricing", "test_ark_transport", "test_ark_response_recovery"]
CHECKS = ["backend/" + n + ".py" for n in TESTS] + ["backend/creation_smoke.py"]
ALLOWED = set(ASSETS + CHECKS + ["web-staging/test-workspace-ui.cjs", "ops/promote_custom_creation.py",
    "ops/custom-creation-production-2026-12-02.md"])
MANIFEST = """import pathlib,hashlib,json
r=pathlib.Path('/app'); print(json.dumps({str(p.relative_to(r)):hashlib.sha256(p.read_bytes()).hexdigest()
for folder in ['backend/app','web-staging'] for p in (r/folder).rglob('*') if p.is_file()
and '__pycache__' not in p.parts and p.suffix in {'.py','.js','.css','.html','.svg'}}))"""


def save(path, value):
    path.write_text(json.dumps(value, indent=2))


def fetch(commit):
    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert c.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    # Reuse a verified pushed application SHA after helper-only follow-ups.
    c.git("fetch", "--no-tags", "origin", commit)
    assert c.git("rev-parse", "FETCH_HEAD").decode().strip() == commit
    changed = set(c.git("diff", "--name-only", BASE, commit).decode().splitlines())
    assert changed <= ALLOWED, "Unexpected scope: " + str(changed - ALLOWED)


def manifest(container):
    return json.loads(c.output(["docker", "exec", container, "python", "-c", MANIFEST]))


def status(port, path):
    try:
        with urlopen("http://127.0.0.1:" + str(port) + path, timeout=5) as response:
            return response.status
    except HTTPError as exc:
        return exc.code


def check_api(port):
    assert status(port, "/api/creations") == 401
    assert status(port, "/api/adaptations/availability") == 404


def idle(conn):
    state = dict(conn.execute("SELECT status,count(*) FROM tasks GROUP BY status"))
    assert not any(state.get(s, 0) for s in ("queued", "running", "uploading", "finalizing")), "Active tasks: " + str(state)
    for table in ("creation_projects", "adaptations"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            assert not conn.execute("SELECT count(*) FROM " + table + " WHERE job_id IS NOT NULL").fetchone()[0]
    return state


def database_digest(conn):
    result = {}
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for table in tables:
        if table.startswith("sqlite_") or table.startswith("creation_"):
            continue
        digest = hashlib.sha256()
        for row in conn.execute('SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY rowid'):
            digest.update(json.dumps(tuple(row), default=str, ensure_ascii=False).encode())
            digest.update(b"\n")
        result[table] = digest.hexdigest()
    return result


def prepare(commit, base, build):
    before = c.inspect("jubianbian")
    assert before["Image"] == PRODUCTION_IMAGE
    assert c.environment(before)["JBB_BUILD_VERSION"] == BASE_BUILD
    protected = c.fingerprint("jubianbian-staging")
    original = manifest("jubianbian-app-1")
    hashes = {}
    for p in ASSETS + CHECKS:
        data = c.normalized(c.git("show", commit + ":" + p))
        target = base / p
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if p in ASSETS:
            hashes[p] = c.digest(data)
            if p not in NEW:
                assert c.digest(c.output(["docker", "exec", "jubianbian-app-1", "cat", "/app/" + p])) == c.digest(c.git("show", BASE + ":" + p)), "Production baseline differs: " + p
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    c.run(["docker", "tag", before["Image"], pinned])
    dockerfile = base / "Dockerfile"
    dockerfile.write_text("FROM " + pinned + "\n" + "".join("COPY " + p + " /app/" + p + "\n" for p in ASSETS))
    c.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, base])
    command = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1",
        "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/creation-regression"]
    for p in CHECKS:
        command += ["-v", str(base / p) + ":/app/" + p + ":ro"]
    with (base / "regression.log").open("w") as log:
        c.run(command + ["-w", "/app/backend", "--entrypoint", "python", image, "-m", "unittest", *TESTS], stdout=log, stderr=log)
    name = "jbb-creation-canary-" + commit[:7]
    env = dict(os.environ)
    env.update({k: v for k, v in c.environment(before).items() if k.startswith("ARK_") or k == "JBB_CREATION_MODEL"})
    command = ["docker", "run", "-d", "--name", name, "--memory=1g", "--cpus=1",
        "-p", "127.0.0.1:18080:8000", "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_BUILD_VERSION=" + build,
        "-e", "JBB_DATA_DIR=/app/data"]
    for k in c.environment(before):
        if k.startswith("ARK_") or k == "JBB_CREATION_MODEL":
            command += ["-e", k]
    c.run(command + [image], env=env)
    try:
        c.health(18080, "staging", build)
        check_api(18080)
        candidate = manifest(name)
        changed = {p for p in set(original) | set(candidate) if original.get(p) != candidate.get(p)}
        assert changed == set(ASSETS), "Image scope differs: " + str(changed ^ set(ASSETS))
        assert not any("adaptation" in p or "batch_identity" in p for p in candidate)
        for p in ASSETS:
            assert c.digest(c.output(["docker", "exec", name, "cat", "/app/" + p])) == hashes[p]
        c.run(["docker", "cp", base / "backend/creation_smoke.py", name + ":/app/backend/creation_smoke.py"])
        smoke = json.loads(c.output(["docker", "exec", "-e", "JBB_DATA_DIR=/tmp/jbb-creation-smoke", "-w", "/app/backend", name, "python", "creation_smoke.py"]))
        assert smoke["verified"] and smoke["verifiedAccounts"] == 3
        assert c.fingerprint("jubianbian") == [before["Id"], before["Image"], before["State"]["StartedAt"]]
        assert c.fingerprint("jubianbian-staging") == protected
        save(base / "prepared.json", dict(commit=commit, build=build, image=image, imageId=c.inspect_image(image), files=hashes,
            productionBefore=c.fingerprint("jubianbian"), stagingBefore=protected, originalManifest=original,
            candidateManifest=candidate, checksPassed=True, stagingVerified=True, modelSmoke=smoke))
    finally:
        c.run(["docker", "stop", "--time", "5", name])
    print("CREATION_CANDIDATE_VERIFIED", commit, flush=True)


def deploy(commit, base, build):
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["checksPassed"] and record["stagingVerified"]
    assert c.fingerprint("jubianbian") == record["productionBefore"]
    assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
    assert c.inspect_image(record["image"]) == record["imageId"]
    before = c.inspect("jubianbian")
    old_env = c.environment(before)
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(p).parent == ROOT for p in files)
    compose = c.compose_args("jubianbian", ROOT, files)
    overlay = ROOT / ("release-" + build + ".yml")
    assert not overlay.exists()
    backup = base / "backup"
    backup.mkdir(mode=0o700)
    paths = [ROOT / p for p in ASSETS]
    existed = [p for p in paths if p.exists()]
    for p in existed:
        target = backup / p.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
    config = json.loads(c.output(compose + ["config", "--format", "json"]))
    overlay.write_text(json.dumps({"services": {"app": {"image": record["image"], "environment": {"JBB_BUILD_VERSION": build}}}}))
    updated = c.compose_args("jubianbian", ROOT, files + [str(overlay)])
    next_config = json.loads(c.output(updated + ["config", "--format", "json"]))
    config["services"]["app"]["image"] = record["image"]
    config["services"]["app"]["environment"]["JBB_BUILD_VERSION"] = build
    assert next_config == config, "Unexpected Compose setting change"
    stopped = False
    try:
        with sqlite3.connect(str(c.database("jubianbian")), timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            record["tasksAtSwitch"] = idle(conn)
            record["dataBefore"] = database_digest(conn)
            c.run(["docker", "stop", "--time", "5", "jubianbian-app-1"])
            stopped = True
            conn.rollback()
        with sqlite3.connect(str(c.database("jubianbian"))) as source, sqlite3.connect(str(backup / "before.sqlite3")) as snapshot:
            source.backup(snapshot)
        for p in ASSETS:
            assert c.digest((base / p).read_bytes()) == record["files"][p]
            target = ROOT / p
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base / p, target)
        c.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        record["health"] = c.health(8000, "production", build)
        after = c.inspect("jubianbian")
        assert after["Image"] == record["imageId"]
        assert c.environment(after) == dict(old_env, JBB_BUILD_VERSION=build)
        assert c.mounts(after) == c.mounts(before)
        assert after["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        assert manifest("jubianbian-app-1") == record["candidateManifest"]
        c.verify_files("jubianbian", 8000, record["files"])
        check_api(8000)
        with sqlite3.connect(str(c.database("jubianbian"))) as conn:
            record["dataAfter"] = database_digest(conn)
        assert record["dataAfter"] == record["dataBefore"], "Existing database content changed"
        assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
        record.update(verified=True, productionAfter=c.fingerprint("jubianbian"), verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        save(base / "deployment.json", record)
        print("CREATION_PRODUCTION_VERIFIED", commit, build, flush=True)
    except BaseException:
        save(base / "deployment-failure.json", record)
        if stopped:
            with sqlite3.connect(str(c.database("jubianbian"))) as conn:
                conn.execute("BEGIN IMMEDIATE")
                idle(conn)
                c.run(["docker", "stop", "--time", "5", "jubianbian-app-1"])
                conn.rollback()
        for p in paths:
            if p in existed:
                shutil.copy2(backup / p.relative_to(ROOT), p)
            elif p.exists():
                p.unlink()
        overlay.unlink(missing_ok=True)
        if stopped:
            rollback = base / "rollback.yml"
            rollback.write_text(json.dumps({"services": {"app": {"image": record["productionBefore"][1], "environment": {"JBB_BUILD_VERSION": BASE_BUILD}}}}))
            c.run(c.compose_args("jubianbian", ROOT, files + [str(rollback)]) + ["up", "-d", "--no-build", "--no-deps", "app"])
            c.health(8000, "production", BASE_BUILD)
        raise


def main():
    mode, commit = sys.argv[1:]
    assert mode in {"prepare", "deploy"}
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fetch(commit)
        build = "custom-creation-production-20261202-" + commit[:7]
        base = Path("/opt/jubianbian-" + build)
        base.mkdir(mode=0o700, exist_ok=True)
        c.inspect_image = lambda image: json.loads(c.output(["docker", "image", "inspect", image]))[0]["Id"]
        {"prepare": prepare, "deploy": deploy}[mode](commit, base, build)


if __name__ == "__main__":
    main()
