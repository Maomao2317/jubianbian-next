"""Promote only the staging-verified custom creation component to production."""
import ast
import copy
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
BASE = "3b4eb5d"
BASE_BUILD = "account-video-pricing-20261204-3191cf3"
STAGED = "9f691808b7c4a674c8b8eba5ca8173a4a1ebbb15"
STAGE_BUILD = "creation-names-20261208-9f69180"
ROOT = Path("/opt/jubianbian")
STAGE_RECORD = Path("/opt/jubianbian-" + STAGE_BUILD + "/deployment.json")
PRIVATE = Path("/opt/jubianbian-staging/private/creation-shinemoon.json")
ASSETS = ["backend/app/" + n + ".py" for n in ("creation", "creation_routes", "creation_gpt", "creation_modes")]
ASSETS += ["web-staging/" + n for n in ("index.html", "js/creation.js", "css/app.css")]
TESTS = ["test_creation", "test_creation_modes", "test_creation_transport", "test_language_pricing",
         "test_ark_transport", "test_ark_response_recovery"]
CHECKS = ["backend/" + n + ".py" for n in TESTS]
SMOKE = "backend/creation_modes_smoke.py"
SELF = "ops/promote_creation_names.py"
ALLOWED = set(ASSETS + CHECKS + [SMOKE, SELF, "web-staging/test-creation-modes.cjs"])
MANIFEST = """import pathlib,hashlib,json
r=pathlib.Path('/app'); print(json.dumps({str(p.relative_to(r)):hashlib.sha256(p.read_bytes()).hexdigest()
for folder in ['backend/app','web-staging'] for p in (r/folder).rglob('*') if p.is_file()
and '__pycache__' not in p.parts}))"""


def save(path, value):
    path.write_text(json.dumps(value, indent=2))


def bytes_at(commit, path):
    return c.normalized(c.git("show", commit + ":" + path))


def manifest(container):
    return json.loads(c.output(["docker", "exec", container, "python", "-c", MANIFEST]))


def image_id(image):
    return json.loads(c.output(["docker", "image", "inspect", image]))[0]["Id"]


def credentials():
    assert PRIVATE.stat().st_mode & 0o077 == 0
    value = json.loads(PRIVATE.read_text())
    assert set(value) == {"JBB_CREATION_PROVIDER", "JBB_CREATION_GPT_MODEL", "JBB_CREATION_API_KEY"}
    assert value["JBB_CREATION_PROVIDER"] == "shinemoon"
    assert value["JBB_CREATION_GPT_MODEL"] == "gpt-5.6-sol" and value["JBB_CREATION_API_KEY"].strip()
    return value


def fetch(commit):
    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert c.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    c.git("fetch", "--no-tags", "origin", REF)
    assert c.git("rev-parse", "FETCH_HEAD").decode().strip() == commit
    c.git("merge-base", "--is-ancestor", BASE, commit)
    changed = set(c.git("diff", "--name-only", BASE, commit).decode().splitlines())
    assert changed <= ALLOWED, "Unexpected source changes: " + str(changed - ALLOWED)
    assert c.normalized(Path(__file__).read_bytes()) == bytes_at(commit, SELF)
    stage = json.loads(STAGE_RECORD.read_text())
    assert stage["commit"] == STAGED and stage["verified"] and stage["modelSmoke"]["successfulCalls"] == 7
    c.health(18000, "staging", STAGE_BUILD)
    for path, expected in stage["files"].items():
        assert c.digest(c.output(["docker", "exec", "jubianbian-staging-app-1", "cat", "/app/" + path])) == expected
    for path in ("backend/app/creation_gpt.py", SMOKE):
        assert bytes_at(commit, path) == bytes_at(STAGED, path)
    assert bytes_at(commit, "backend/app/creation_modes.py") == bytes_at(STAGED, "backend/app/creation_modes.py").replace(
        b"from .adaptation import Contract", b"from .creation_contract import Contract")
    expected_creation = bytes_at(STAGED, "backend/app/creation.py").replace(
        b"from .adaptation import Contract, _ark_schema",
        b"from .creation_contract import Contract, _ark_schema\nfrom .creation_transport import ark_stream_response")
    expected_creation = expected_creation.replace(b"providers.ark_stream_response(", b"ark_stream_response(")
    assert bytes_at(commit, "backend/app/creation.py") == expected_creation
    old_routes = bytes_at(BASE, "backend/app/creation_routes.py").decode()
    credits_node = next(n for n in ast.parse(old_routes).body if getattr(n, "name", "") == "_adjust_credits")
    credits = ast.get_source_segment(old_routes, credits_node)
    routes = bytes_at(STAGED, "backend/app/creation_routes.py").decode().replace(
        "from . import adaptation as ad", "from .creation_contract import Contract")
    routes = routes.replace("from .adaptation_routes import _adjust_credits\n", "").replace("ad.Contract", "Contract")
    routes = routes.replace("def _dump(value)", credits + "\n\n\ndef _dump(value)")
    assert bytes_at(commit, "backend/app/creation_routes.py") == routes.encode()
    ui_path = "web-staging/js/creation.js"
    old_ui, staged_ui = bytes_at(BASE, ui_path).decode(), bytes_at(STAGED, ui_path).decode()
    old_link = next(line for line in old_ui.splitlines() if 'aria-label="剧本优化改编"' in line)
    staged_link = next(line for line in staged_ui.splitlines() if 'aria-label="剧本优化改编"' in line)
    assert bytes_at(commit, ui_path) == staged_ui.replace(staged_link, old_link).encode()
    css_path = "web-staging/css/app.css"
    old_css, new_css = bytes_at(BASE, css_path), bytes_at(commit, css_path)
    marker = b"/* Custom screenplay studio */"
    assert old_css.split(marker)[0] == new_css.split(marker)[0]
    staged_css = bytes_at(STAGED, css_path)
    creation_css = staged_css.split(marker, 1)[1].split(b"/* Adaptation workspace */", 1)[0]
    settings_css = staged_css[staged_css.index(b".creation-settings-modal {"):]
    assert new_css == old_css.split(marker, 1)[0] + marker + creation_css + b"\n" + settings_css
    html_path = "web-staging/index.html"
    old_html = bytes_at(BASE, html_path).decode()
    expected_html = re.sub(r'(css/app.css|js/creation.js)\?v=[^" ]+', r'\1?v=20261208-creation-names', old_html)
    assert bytes_at(commit, html_path) == expected_html.encode()


def check_api(port):
    for path, expected in (("/api/creations", 401), ("/api/adaptations/availability", 404)):
        try:
            with urlopen("http://127.0.0.1:" + str(port) + path, timeout=5) as response:
                code = response.status
        except HTTPError as exc:
            code = exc.code
        assert code == expected, (path, code)


def idle(conn):
    active = conn.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','running','uploading','finalizing')").fetchone()[0]
    if active:
        raise RuntimeError("Release deferred: active video work")
    for table in ("creation_projects", "adaptations"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            if conn.execute("SELECT count(*) FROM " + table + " WHERE job_id IS NOT NULL").fetchone()[0]:
                raise RuntimeError("Release deferred: active screenplay work")


def tables_digest(conn):
    result = {}
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for table in tables:
        if table.startswith(("sqlite_", "creation_")):
            continue
        digest = hashlib.sha256()
        for row in conn.execute('SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY rowid'):
            digest.update(json.dumps(tuple(row), default=str, ensure_ascii=False).encode())
            digest.update(b"\n")
        result[table] = digest.hexdigest()
    return result


def prepare(commit, base, build):
    before = c.inspect("jubianbian")
    old_env = c.environment(before)
    assert old_env["JBB_ENVIRONMENT"] == "production" and old_env["JBB_BUILD_VERSION"] == BASE_BUILD
    stage_before = c.fingerprint("jubianbian-staging")
    original = manifest("jubianbian-app-1")
    for path in ASSETS:
        if path in original:
            assert c.digest(c.output(["docker", "exec", "jubianbian-app-1", "cat", "/app/" + path])) == c.digest(bytes_at(BASE, path)), path
    for path in ASSETS + CHECKS + [SMOKE]:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes_at(commit, path))
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    c.run(["docker", "tag", before["Image"], pinned])
    (base / "Dockerfile").write_text("FROM " + pinned + "\n" + "".join("COPY " + p + " /app/" + p + "\n" for p in ASSETS))
    c.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, base])
    command = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1",
               "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/creation-regression"]
    for path in CHECKS:
        command += ["-v", str(base / path) + ":/app/" + path + ":ro"]
    with (base / "regression.log").open("w") as log:
        c.run(command + ["-w", "/app/backend", "--entrypoint", "python", image, "-m", "unittest", *TESTS], stdout=log, stderr=log)
    print("CREATION_PRODUCTION_REGRESSION_PASSED", flush=True)
    name = "jbb-creation-names-canary-" + commit[:7]
    env = dict(os.environ)
    secrets = credentials()
    env.update(secrets)
    command = ["docker", "run", "-d", "--rm", "--name", name, "--memory=1g", "--cpus=1",
               "-p", "127.0.0.1:18080:8000", "-e", "JBB_ENVIRONMENT=staging",
               "-e", "JBB_BUILD_VERSION=" + build, "-e", "JBB_DATA_DIR=/app/data"]
    for key in secrets:
        command += ["-e", key]
    c.run(command + [image], env=env)
    try:
        health = c.health(18080, "staging", build)
        check_api(18080)
        candidate = manifest(name)
        changed = {p for p in set(original) | set(candidate) if original.get(p) != candidate.get(p)}
        expected = {p for p in ASSETS if original.get(p) != candidate.get(p)}
        assert changed == expected and changed <= set(ASSETS), "Unexpected image file changes"
        assert not any("adaptation" in p for p in candidate if p.startswith("backend/app/"))
        c.run(["docker", "cp", base / SMOKE, name + ":/app/backend/creation_modes_smoke.py"])
        report = json.loads(c.output(["docker", "exec", "-e", "JBB_DATA_DIR=/tmp/jbb-creation-modes-smoke",
            "-w", "/app/backend", name, "python", "creation_modes_smoke.py"]))
        assert report["verified"] and report["successfulCalls"] == 7
        assert c.fingerprint("jubianbian") == [before["Id"], before["Image"], before["State"]["StartedAt"]]
        assert c.fingerprint("jubianbian-staging") == stage_before
        save(base / "prepared.json", dict(commit=commit, source=STAGED, build=build, image=image,
            imageId=image_id(image), originalManifest=original, candidateManifest=candidate,
            changedFiles=sorted(changed), productionBefore=c.fingerprint("jubianbian"), stagingBefore=stage_before,
            files={p:c.digest((base / p).read_bytes()) for p in ASSETS}, checksPassed=True,
            canaryVerified=True, canaryHealth=health, modelSmoke=report))
        print("CREATION_PRODUCTION_CANDIDATE_VERIFIED", commit, "only creation files changed", flush=True)
    finally:
        c.run(["docker", "stop", "--time", "5", name])


def deploy(commit, base, build):
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["checksPassed"] and record["canaryVerified"]
    assert record["modelSmoke"]["verified"] and record["modelSmoke"]["successfulCalls"] == 7
    assert c.fingerprint("jubianbian") == record["productionBefore"]
    assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
    assert image_id(record["image"]) == record["imageId"]
    before = c.inspect("jubianbian")
    old_env = c.environment(before)
    secrets = credentials()
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(p).parent == ROOT for p in files)
    compose = c.compose_args("jubianbian", ROOT, files)
    overlay = ROOT / ("release-" + build + ".yml")
    assert not overlay.exists()
    backup = base / ("backup-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    backup.mkdir(mode=0o700)
    paths = [ROOT / p for p in ASSETS]
    existed = {p for p in paths if p.exists()}
    for path in existed:
        target = backup / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    record["backup"] = str(backup)
    stopped = False
    try:
        overlay.touch(mode=0o600)
        update = dict(secrets, JBB_BUILD_VERSION=build)
        overlay.write_text(json.dumps({"services":{"app":{"image":record["image"],"environment":update}}}))
        updated = c.compose_args("jubianbian", ROOT, files + [str(overlay)])
        old_config = json.loads(c.output(compose + ["config", "--format", "json"]))
        new_config = json.loads(c.output(updated + ["config", "--format", "json"]))
        expected = copy.deepcopy(old_config)
        expected["services"]["app"]["image"] = record["image"]
        expected["services"]["app"]["environment"].update(update)
        assert expected == new_config, "Unrelated Compose setting changed"
        with sqlite3.connect(str(c.database("jubianbian")), timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            idle(conn)
            c.run(["docker", "stop", "--time", "5", "jubianbian-app-1"], timeout=15)
            stopped = True
            conn.rollback()
        print("CREATION_PRODUCTION_IDLE_SWITCH_BACKUP", flush=True)
        with sqlite3.connect(str(c.database("jubianbian"))) as source, sqlite3.connect(str(backup / "before.sqlite3")) as snapshot:
            source.backup(snapshot)
            record["dataBefore"] = tables_digest(snapshot)
        for path in ASSETS:
            assert c.digest((base / path).read_bytes()) == record["files"][path]
            target = ROOT / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base / path, target)
        c.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        record["health"] = c.health(8000, "production", build)
        after = c.inspect("jubianbian")
        assert after["Image"] == record["imageId"]
        assert c.environment(after) == dict(old_env, **update)
        assert c.mounts(after) == c.mounts(before)
        assert after["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        assert manifest("jubianbian-app-1") == record["candidateManifest"]
        c.verify_files("jubianbian", 8000, record["files"])
        check_api(8000)
        with sqlite3.connect(str(c.database("jubianbian"))) as conn:
            record["dataAfter"] = tables_digest(conn)
        assert record["dataBefore"] == record["dataAfter"], "Existing non-creation data changed"
        assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
        record.update(verified=True, settingsPreserved=True, stagingUnchanged=True,
                      productionAfter=c.fingerprint("jubianbian"), verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        save(base / "deployment.json", record)
        print("CREATION_ONLY_PRODUCTION_VERIFIED", commit, build, flush=True)
    except BaseException as exc:
        record["failure"] = type(exc).__name__
        save(base / "deployment-failure.json", record)
        if stopped and c.inspect("jubianbian")["State"]["Running"]:
            with sqlite3.connect(str(c.database("jubianbian")), timeout=5) as conn:
                conn.execute("BEGIN IMMEDIATE")
                idle(conn)
                c.run(["docker", "stop", "--time", "5", "jubianbian-app-1"], timeout=15)
                conn.rollback()
        for path in paths:
            if path in existed:
                shutil.copy2(backup / path.relative_to(ROOT), path)
            elif path.exists():
                path.unlink()
        overlay.unlink(missing_ok=True)
        if stopped:
            c.run(compose + ["up", "-d", "--no-build", "--no-deps", "app"])
            c.health(8000, "production", old_env["JBB_BUILD_VERSION"])
        raise


def main():
    mode, commit = sys.argv[1:]
    assert mode in {"prepare", "deploy"}
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fetch(commit)
        build = "creation-only-production-20261208-" + commit[:7]
        base = Path("/opt/jubianbian-" + build)
        base.mkdir(mode=0o700, exist_ok=True)
        {"prepare":prepare, "deploy":deploy}[mode](commit, base, build)


if __name__ == "__main__":
    main()
