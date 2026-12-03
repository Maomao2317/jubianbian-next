"""Promote the staging-verified episode parser over the pinned production image.

Usage: python3 release_creation_episode_title.py prepare|deploy PUSHED_SHA
Only creation_routes.py enters the image. No provider, UI, or schema changes.
"""
import datetime
import difflib
import fcntl
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from urllib.request import urlopen

import promote_custom_creation as release

c = release.c
REF = "codex/production-custom-creation-20261202"
SOURCE = "8a8760b23e8a4ab1064e721b100ddd943d3e8f5a"
STAGED = "6efe69ebcea1dbbbd2b56eef0541e9d23f114072"
BASE = "1af8f572ad3c8d0cb96b152742a028b304e4a354"
BASE_BUILD = "custom-creation-production-20261202-1af8f57"
ASSET = "backend/app/creation_routes.py"
TESTS = release.TESTS
CHECKS = ["backend/" + name + ".py" for name in TESTS]
SELF = "ops/release_creation_episode_title.py"


def bytes_at(revision, path=ASSET):
    return c.normalized(c.git("show", revision + ":" + path))


def edits(before, after):
    a, b = before.splitlines(), after.splitlines()
    return [(a[i:j], b[k:l]) for op, i, j, k, l in
            difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if op != "equal"]


def fetch(commit):
    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert c.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    c.git("fetch", "--no-tags", "origin", REF)
    assert c.git("rev-parse", "FETCH_HEAD").decode().strip() == commit
    c.git("merge-base", "--is-ancestor", SOURCE, commit)
    assert bytes_at(commit) == bytes_at(SOURCE)
    changed = set(c.git("diff", "--name-only", SOURCE, commit).decode().splitlines())
    assert changed <= {SELF, "ops/creation-episode-title-production-2026-12-03.md"}
    assert edits(bytes_at(SOURCE + "^"), bytes_at(SOURCE)) == edits(bytes_at(STAGED + "^"), bytes_at(STAGED))
    assert c.normalized(Path(__file__).read_bytes()) == bytes_at(commit, SELF)


def prepare(commit, base, build):
    before = c.inspect("jubianbian")
    assert c.environment(before)["JBB_BUILD_VERSION"] == BASE_BUILD
    assert c.environment(before)["JBB_ENVIRONMENT"] == "production"
    assert c.digest(c.output(["docker", "exec", "jubianbian-app-1", "cat", "/app/" + ASSET])) == c.digest(bytes_at(BASE))
    staged = json.loads(Path("/opt/jbb-staging-episode-title-20261203-6efe69e/deployment.json").read_text())
    assert staged["commit"] == STAGED and staged["publicHealthVerified"] and staged["publicCreationJsVerified"]
    c.health(18000, "staging", staged["build"])
    assert c.digest(c.output(["docker", "exec", "jubianbian-staging-app-1", "cat", "/app/" + ASSET])) == c.digest(bytes_at(STAGED))
    protected = c.fingerprint("jubianbian-staging")
    original = release.manifest("jubianbian-app-1")
    for path in [ASSET, *CHECKS]:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes_at(commit, path))
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    c.run(["docker", "tag", before["Image"], pinned])
    (base / "Dockerfile").write_text("FROM " + pinned + "\nCOPY " + ASSET + " /app/" + ASSET + "\n")
    c.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, base])
    args = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1", "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_DATA_DIR=/tmp/episode-regression"]
    for path in CHECKS:
        args += ["-v", str(base / path) + ":/app/" + path + ":ro"]
    with (base / "regression.log").open("w") as log:
        c.run(args + ["-w", "/app/backend", "--entrypoint", "python", image, "-m", "unittest", *TESTS], stdout=log, stderr=log)
    name = "jbb-episode-canary-" + commit[:7]
    c.run(["docker", "run", "-d", "--name", name, "--memory=1g", "--cpus=1", "-p", "127.0.0.1:18080:8000", "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_BUILD_VERSION=" + build, image])
    try:
        c.health(18080, "staging", build)
        release.check_api(18080)
        candidate = release.manifest(name)
        assert {p for p in set(original) | set(candidate) if original.get(p) != candidate.get(p)} == {ASSET}
        assert c.fingerprint("jubianbian") == [before["Id"], before["Image"], before["State"]["StartedAt"]]
        assert c.fingerprint("jubianbian-staging") == protected
        release.save(base / "prepared.json", dict(commit=commit, applicationCommit=SOURCE, stagedCommit=STAGED, build=build,
            image=image, imageId=json.loads(c.output(["docker", "image", "inspect", image]))[0]["Id"],
            productionBefore=c.fingerprint("jubianbian"), stagingBefore=protected, candidateManifest=candidate,
            originalManifest=original, checksPassed=True, stagingCanaryVerified=True))
    finally:
        c.run(["docker", "rm", "-f", name])
    print("EPISODE_CANDIDATE_VERIFIED", commit, flush=True)


def deploy(commit, base, build):
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["checksPassed"] and record["stagingCanaryVerified"]
    assert not (base / "deployment.json").exists(), "Release already completed; verify its receipt instead"
    assert c.fingerprint("jubianbian") == record["productionBefore"]
    assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
    assert release.manifest("jubianbian-app-1") == record["originalManifest"]
    assert json.loads(c.output(["docker", "image", "inspect", record["image"]]))[0]["Id"] == record["imageId"]
    before = c.inspect("jubianbian")
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(p).parent == release.ROOT for p in files)
    compose = c.compose_args("jubianbian", release.ROOT, files)
    overlay = release.ROOT / ("release-" + build + ".yml")
    assert not overlay.exists()
    backup = base / "backup"
    backup.mkdir(mode=0o700)
    target = release.ROOT / ASSET
    shutil.copy2(target, backup / "creation_routes.py")
    overlay.write_text(json.dumps({"services": {"app": {"image": record["image"], "environment": {"JBB_BUILD_VERSION": build}}}}))
    updated = c.compose_args("jubianbian", release.ROOT, files + [str(overlay)])
    expected = json.loads(c.output(compose + ["config", "--format", "json"]))
    expected["services"]["app"]["image"] = record["image"]
    expected["services"]["app"]["environment"]["JBB_BUILD_VERSION"] = build
    stopped = False
    try:
        assert json.loads(c.output(updated + ["config", "--format", "json"])) == expected
        with sqlite3.connect(str(c.database("jubianbian")), timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            record["tasksAtSwitch"] = release.idle(conn)
            stopped = True
            c.run(["docker", "stop", "--time", "15", "jubianbian-app-1"], timeout=30)
            conn.rollback()
        with sqlite3.connect(str(c.database("jubianbian"))) as src, sqlite3.connect(str(backup / "before.sqlite3")) as dst:
            src.backup(dst)
        assert (base / ASSET).read_bytes() == bytes_at(commit)
        shutil.copy2(base / ASSET, target)
        c.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        record["health"] = c.health(8000, "production", build)
        after = c.inspect("jubianbian")
        assert after["Image"] == record["imageId"]
        assert c.environment(after) == dict(c.environment(before), JBB_BUILD_VERSION=build)
        assert c.mounts(after) == c.mounts(before)
        assert after["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        assert release.manifest("jubianbian-app-1") == record["candidateManifest"]
        release.check_api(8000)
        assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
        with urlopen("https://jubianbian.com/api/health", timeout=15) as response:
            public = json.load(response)
        assert public["status"] == "ok" and public["environment"] == "production" and public["build"] == build
        for path in ("web-staging/js/creation.js", "web-staging/css/app.css", "web-staging/index.html"):
            url = "https://jubianbian.com/" + path.removeprefix("web-staging/").replace("index.html", "")
            with urlopen(url, timeout=15) as response:
                assert c.digest(response.read()) == record["originalManifest"][path]
        record.update(verified=True, publicHealthVerified=True, publicAssetsUnchanged=True, onlyChangedFile=ASSET,
            productionAfter=c.fingerprint("jubianbian"), stagingUnchanged=True, backup=str(backup),
            verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        release.save(base / "deployment.json", record)
        print("EPISODE_PRODUCTION_VERIFIED", commit, build, flush=True)
    except BaseException:
        if stopped:
            with sqlite3.connect(str(c.database("jubianbian")), timeout=5) as conn:
                conn.execute("BEGIN IMMEDIATE")
                release.idle(conn)
                c.run(["docker", "stop", "--time", "15", "jubianbian-app-1"], timeout=30)
                conn.rollback()
            shutil.copy2(backup / "creation_routes.py", target)
            c.run(compose + ["up", "-d", "--no-build", "--no-deps", "app"])
            c.health(8000, "production", BASE_BUILD)
        overlay.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    mode, revision = sys.argv[1:]
    assert mode in ("prepare", "deploy")
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fetch(revision)
        build = "creation-episodes-production-20261203-" + revision[:7]
        base = Path("/opt/jubianbian-" + build)
        base.mkdir(mode=0o700, exist_ok=True)
        (prepare if mode == "prepare" else deploy)(revision, base, build)
