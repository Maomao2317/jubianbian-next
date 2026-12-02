"""Verify a creation navigation-only image on a canary, then switch production."""
import fcntl
import json
from pathlib import Path
import sqlite3
import sys

import promote_custom_creation as release

c = release.c
ASSET = "web-staging/js/creation.js"
ASSETS = [ASSET, "web-staging/css/app.css"]
BASE = "78e72e0fd94049a6b0ccc0d57613dbef479379e6"


def main():
    commit = sys.argv[1]
    c.git("fetch", "--no-tags", "origin", release.REF)
    assert c.git("rev-parse", "FETCH_HEAD").decode().strip() == commit
    changed = set(c.git("diff", "--name-only", BASE, commit).decode().splitlines())
    assert changed == {*ASSETS, "ops/patch_creation_navigation.py"}
    parent = Path("/opt/jubianbian-custom-creation-production-20261202-e6423ef")
    previous = json.loads((parent / "deployment.json").read_text())
    assert previous["verified"] and c.fingerprint("jubianbian") == previous["productionAfter"]
    protected = c.fingerprint("jubianbian-staging")
    before = c.inspect("jubianbian")
    original = release.manifest("jubianbian-app-1")
    assert original == previous["candidateManifest"]
    build = "custom-creation-production-20261202-" + commit[:7]
    base = Path("/opt/jubianbian-" + build)
    base.mkdir(mode=0o700)
    contents, old, hashes = {}, {}, {}
    for asset in ASSETS:
        target = base / asset
        target.parent.mkdir(parents=True, exist_ok=True)
        contents[asset] = c.normalized(c.git("show", commit + ":" + asset))
        target.write_bytes(contents[asset])
        old[asset] = c.output(["docker", "exec", "jubianbian-app-1", "cat", "/app/" + asset])
        (target.parent / (target.name + ".before")).write_bytes(old[asset])
        hashes[asset] = c.digest(contents[asset])
    assert b'href="#/adaptation"' not in contents[ASSET] and b'data-action="show-coming-soon"' in contents[ASSET]
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    c.run(["docker", "tag", before["Image"], pinned])
    (base / "Dockerfile").write_text("FROM " + pinned + "\n" + "".join("COPY " + p + " /app/" + p + "\n" for p in ASSETS))
    c.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, base])
    image_id = json.loads(c.output(["docker", "image", "inspect", image]))[0]["Id"]
    name = "jbb-creation-nav-canary-" + commit[:7]
    c.run(["docker", "run", "-d", "--name", name, "-p", "127.0.0.1:18080:8000", "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_BUILD_VERSION=" + build, image])
    try:
        c.health(18080, "staging", build)
        release.check_api(18080)
        candidate = release.manifest(name)
        assert {p for p in set(original) | set(candidate) if original.get(p) != candidate.get(p)} == set(ASSETS)
        assert c.fingerprint("jubianbian-staging") == protected
    finally:
        c.run(["docker", "stop", "--time", "5", name])
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    compose = c.compose_args("jubianbian", release.ROOT, files)
    overlay = release.ROOT / ("release-" + build + ".yml")
    overlay.write_text(json.dumps({"services": {"app": {"image": image, "environment": {"JBB_BUILD_VERSION": build}}}}))
    updated = c.compose_args("jubianbian", release.ROOT, files + [str(overlay)])
    config = json.loads(c.output(compose + ["config", "--format", "json"]))
    config["services"]["app"]["image"] = image
    config["services"]["app"]["environment"]["JBB_BUILD_VERSION"] = build
    assert json.loads(c.output(updated + ["config", "--format", "json"])) == config
    stopped = False
    try:
        with sqlite3.connect(str(c.database("jubianbian")), timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = release.idle(conn)
            c.run(["docker", "stop", "--time", "5", "jubianbian-app-1"])
            stopped = True
            conn.rollback()
        for asset in ASSETS:
            (release.ROOT / asset).write_bytes(contents[asset])
        c.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        health = c.health(8000, "production", build)
        after = c.inspect("jubianbian")
        assert after["Image"] == image_id
        assert c.environment(after) == dict(c.environment(before), JBB_BUILD_VERSION=build)
        assert c.mounts(after) == c.mounts(before)
        assert after["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        assert release.manifest("jubianbian-app-1") == candidate
        c.verify_files("jubianbian", 8000, hashes)
        release.check_api(8000)
        assert c.fingerprint("jubianbian-staging") == protected
        release.save(base / "deployment.json", dict(verified=True, commit=commit, baseCommit=previous["commit"],
            imageId=image_id, health=health, files=hashes, tasksAtSwitch=state,
            productionAfter=c.fingerprint("jubianbian"), stagingUnchanged=True,
            backendUnchanged=True, stagingCanaryVerified=True, backup=str(parent / "backup/before.sqlite3")))
        print("NAVIGATION_PRODUCTION_VERIFIED", commit, flush=True)
    except BaseException:
        if stopped:
            with sqlite3.connect(str(c.database("jubianbian"))) as conn:
                conn.execute("BEGIN IMMEDIATE")
                release.idle(conn)
                c.run(["docker", "stop", "--time", "5", "jubianbian-app-1"])
                conn.rollback()
        for asset in ASSETS:
            (release.ROOT / asset).write_bytes(old[asset])
        overlay.unlink(missing_ok=True)
        if stopped:
            c.run(compose + ["up", "-d", "--no-build", "--no-deps", "app"])
            c.health(8000, "production", previous["build"])
        raise


if __name__ == "__main__":
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
