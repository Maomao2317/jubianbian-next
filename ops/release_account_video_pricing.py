"""Release account video pricing; identities are supplied in a private JSON file.

Usage: python3 release_account_video_pricing.py prepare|deploy PUSHED_SHA TARGETS
TARGETS is a list of {email, name, rate}. It must never be committed to Git.
The exact production candidate is verified first in a private staging service.
"""
import datetime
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
BASE = "3a8c89eae9b10b907288379e6a18891a4dcc9868"
BASE_BUILD = "creation-episodes-production-20261203-56cd7d3"
ASSETS = ["backend/app/" + n + ".py" for n in ("pricing", "auth_store", "routes")]
ASSETS += ["web-staging/js/app.js"]
TESTS = ["test_account_video_pricing", "test_language_pricing", "test_upload_flow",
         "test_account_balance", "test_user_review", "test_admin_console", "test_route_queue",
         "test_creation", "test_creation_transport", "test_ark_transport", "test_ark_response_recovery"]
CHECKS = ["backend/" + n + ".py" for n in TESTS]
SELF = "ops/release_account_video_pricing.py"
ALLOWED = set(ASSETS + ["backend/test_account_video_pricing.py", SELF, "ops/test_release_account_video_pricing.py",
    "web-staging/test-language-pricing.cjs", "ops/account-video-pricing-2026-12-04.md"])
COLUMN = "INTEGER CHECK(video_points_per_minute IS NULL OR (typeof(video_points_per_minute) = 'integer' AND video_points_per_minute > 0))"


def image_id(image):
    return json.loads(c.output(["docker", "image", "inspect", image]))[0]["Id"]


def revision_bytes(commit, path):
    return c.normalized(c.git("show", commit + ":" + path))


def fetch(commit):
    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert c.git("remote", "get-url", "origin").decode().strip() == "https://github.com/Maomao2317/jubianbian-next.git"
    c.git("fetch", "--no-tags", "origin", commit)
    assert c.git("rev-parse", "FETCH_HEAD").decode().strip() == commit
    c.git("merge-base", "--is-ancestor", BASE, commit)
    changed = set(c.git("diff", "--name-only", BASE, commit).decode().splitlines())
    assert changed <= ALLOWED, "Unexpected release scope: " + str(changed - ALLOWED)
    assert c.normalized(Path(__file__).read_bytes()) == revision_bytes(commit, SELF)


def targets_at(path):
    targets = json.loads(path.read_text())
    assert len(targets) == 3 and len({x["email"] for x in targets}) == 3
    assert all(set(x) == {"email", "name", "rate"} and type(x["rate"]) is int and x["rate"] == 8 for x in targets)
    return targets


def account_rows(conn, targets):
    conn.row_factory = sqlite3.Row
    columns = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    price = "video_points_per_minute" if "video_points_per_minute" in columns else "NULL AS video_points_per_minute"
    result = []
    for target in targets:
        rows = conn.execute("SELECT id,email,name,credits," + price + " FROM users WHERE lower(email)=?", (target["email"].lower(),)).fetchall()
        assert len(rows) == 1 and rows[0]["name"] == target["name"], "Target account identity mismatch"
        result.append(dict(rows[0]))
    return result


def prepare(commit, base, build, targets):
    before = c.inspect("jubianbian")
    assert c.environment(before)["JBB_BUILD_VERSION"] == BASE_BUILD
    protected = c.fingerprint("jubianbian-staging")
    original = release.manifest("jubianbian-app-1")
    with sqlite3.connect("file:" + str(c.database("jubianbian")) + "?mode=ro", uri=True) as conn:
        accounts = account_rows(conn, targets)
        assert all(r["video_points_per_minute"] is None for r in accounts)
    for path in ASSETS + CHECKS:
        dest = base / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(revision_bytes(commit, path))
        if path in ASSETS:
            assert c.digest(c.output(["docker", "exec", "jubianbian-app-1", "cat", "/app/" + path])) == c.digest(revision_bytes(BASE, path)), "Production baseline differs: " + path
    image = "jubianbian-release:" + build
    pinned = image + "-before"
    c.run(["docker", "tag", before["Image"], pinned])
    (base / "Dockerfile").write_text("FROM " + pinned + "\n" + "".join("COPY " + p + " /app/" + p + "\n" for p in ASSETS))
    c.run(["docker", "build", "--network=none", "--pull=false", "-q", "-t", image, base])
    args = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1", "-e", "JBB_DATA_DIR=/tmp/account-price-tests"]
    for path in CHECKS:
        args += ["-v", str(base / path) + ":/app/" + path + ":ro"]
    with (base / "regression.log").open("w") as log:
        c.run(args + ["-w", "/app/backend", "--entrypoint", "python", image, "-m", "unittest", *TESTS], stdout=log, stderr=log)
    name = "jbb-account-pricing-canary-" + commit[:7]
    c.run(["docker", "run", "-d", "--name", name, "--memory=1g", "--cpus=1", "-p", "127.0.0.1:18080:8000", "-e", "JBB_ENVIRONMENT=staging", "-e", "JBB_BUILD_VERSION=" + build, image])
    try:
        c.health(18080, "staging", build)
        release.check_api(18080)
        assert release.status(18080, "/api/me") == 401
        candidate = release.manifest(name)
        assert {p for p in set(original) | set(candidate) if original.get(p) != candidate.get(p)} == set(ASSETS)
        assert c.fingerprint("jubianbian") == [before["Id"], before["Image"], before["State"]["StartedAt"]]
        assert c.fingerprint("jubianbian-staging") == protected
        release.save(base / "prepared.json", dict(commit=commit, build=build, image=image, imageId=image_id(image),
            productionBefore=c.fingerprint("jubianbian"), stagingBefore=protected, originalManifest=original,
            candidateManifest=candidate, targets=targets, accountsBefore=accounts, checksPassed=True, stagingVerified=True))
    finally:
        c.run(["docker", "stop", "--time", "5", name])
    print("ACCOUNT_PRICING_PREPARED", commit, flush=True)


def deploy(commit, base, build, targets):
    record = json.loads((base / "prepared.json").read_text())
    assert record["commit"] == commit and record["targets"] == targets and record["checksPassed"] and record["stagingVerified"]
    assert not (base / "deployment.json").exists()
    assert c.fingerprint("jubianbian") == record["productionBefore"]
    assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
    assert image_id(record["image"]) == record["imageId"]
    assert release.manifest("jubianbian-app-1") == record["originalManifest"]
    before = c.inspect("jubianbian")
    root = release.ROOT
    files = before["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    assert all(Path(p).parent == root for p in files)
    compose = c.compose_args("jubianbian", root, files)
    overlay = root / ("release-" + build + ".yml")
    assert not overlay.exists()
    backup = base / "backup"
    backup.mkdir(mode=0o700, exist_ok=True)
    for path in ASSETS:
        target = backup / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / path, target)
    expected = json.loads(c.output(compose + ["config", "--format", "json"]))
    overlay.write_text(json.dumps({"services": {"app": {"image": record["image"], "environment": {"JBB_BUILD_VERSION": build}}}}))
    updated = c.compose_args("jubianbian", root, files + [str(overlay)])
    expected["services"]["app"]["image"] = record["image"]
    expected["services"]["app"]["environment"]["JBB_BUILD_VERSION"] = build
    stopped = False
    changed_prices = False
    dbpath = c.database("jubianbian")
    try:
        assert json.loads(c.output(updated + ["config", "--format", "json"])) == expected
        assert shutil.disk_usage(base).free > dbpath.stat().st_size + 1024 ** 3, "Insufficient backup space"
        with sqlite3.connect(str(dbpath), timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            record["tasksAtSwitch"] = release.idle(conn)
            accounts = account_rows(conn, targets)
            assert [r["id"] for r in accounts] == [r["id"] for r in record["accountsBefore"]]
            assert all(r["video_points_per_minute"] is None for r in accounts)
            stopped = True
            c.run(["docker", "stop", "--time", "15", "jubianbian-app-1"], timeout=30)
            conn.rollback()
        with sqlite3.connect(str(dbpath)) as src, sqlite3.connect(str(backup / "before.sqlite3")) as dst:
            src.backup(dst)
        with sqlite3.connect(str(dbpath)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            snapshots = account_rows(conn, targets)
            columns = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            if "video_points_per_minute" not in columns:
                conn.execute("ALTER TABLE users ADD COLUMN video_points_per_minute " + COLUMN)
            unchanged = [tuple(r) for r in conn.execute("SELECT id,credits FROM users ORDER BY id")]
            count_before = conn.total_changes
            for target, row in zip(targets, snapshots):
                assert conn.execute("UPDATE users SET video_points_per_minute=? WHERE id=? AND email=? AND name=? AND video_points_per_minute IS NULL",
                    (target["rate"], row["id"], row["email"], row["name"])).rowcount == 1
            assert conn.total_changes - count_before == 3
            assert [tuple(r) for r in conn.execute("SELECT id,credits FROM users ORDER BY id")] == unchanged
            assert conn.execute("SELECT count(*) FROM users WHERE video_points_per_minute IS NOT NULL").fetchone()[0] == 3
            record["accountsAtSwitch"] = snapshots
        changed_prices = True
        for path in ASSETS:
            assert (base / path).read_bytes() == revision_bytes(commit, path)
            shutil.copy2(base / path, root / path)
        c.run(updated + ["up", "-d", "--no-build", "--no-deps", "app"])
        c.health(8000, "production", build)
        after = c.inspect("jubianbian")
        assert after["Image"] == record["imageId"] and release.manifest("jubianbian-app-1") == record["candidateManifest"]
        assert c.environment(after) == dict(c.environment(before), JBB_BUILD_VERSION=build)
        assert c.mounts(after) == c.mounts(before) and after["HostConfig"]["PortBindings"] == before["HostConfig"]["PortBindings"]
        release.check_api(8000)
        with sqlite3.connect("file:" + str(dbpath) + "?mode=ro", uri=True) as conn:
            assert all(r["video_points_per_minute"] == 8 for r in account_rows(conn, targets))
        code = "from app.auth_store import db,_user_payload; from app.pricing import language_rate; import json; c=db(); rows=c.execute('SELECT * FROM users WHERE video_points_per_minute IS NOT NULL').fetchall(); assert len(rows)==3; assert all(_user_payload(r)['videoPointsPerMinute']==8 and language_rate('zh','zh',r)==8 for r in rows); others=c.execute('SELECT * FROM users WHERE video_points_per_minute IS NULL').fetchall(); assert all(_user_payload(r)['videoPointsPerMinute']==5 and _user_payload(r)['englishPointsPerMinute']==8 for r in others); print(json.dumps({'targetCount':len(rows),'targetRate':8,'otherAccountsAtDefault':True}))"
        record["livePricing"] = json.loads(c.output(["docker", "exec", "-e", "PYTHONPATH=/app/backend", "jubianbian-app-1", "python", "-c", code]))
        with urlopen("https://jubianbian.com/api/health", timeout=15) as response:
            public = json.load(response)
        assert public["status"] == "ok" and public["environment"] == "production" and public["build"] == build
        for path in ("web-staging/js/app.js", "web-staging/js/creation.js", "web-staging/css/app.css", "web-staging/index.html"):
            with urlopen("https://jubianbian.com/" + path.removeprefix("web-staging/"), timeout=15) as response:
                assert c.digest(response.read()) == c.digest(c.output(["docker", "exec", "jubianbian-app-1", "cat", "/app/" + path]))
        assert c.fingerprint("jubianbian-staging") == record["stagingBefore"]
        record.update(verified=True, publicHealthVerified=True, publicAssetsVerified=True, stagingUnchanged=True,
            productionAfter=c.fingerprint("jubianbian"), verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        release.save(base / "deployment.json", record)
        print("ACCOUNT_PRICING_PRODUCTION_VERIFIED", commit, build, record["livePricing"], flush=True)
    except BaseException:
        if stopped:
            with sqlite3.connect(str(dbpath), timeout=5) as conn:
                conn.execute("BEGIN IMMEDIATE")
                release.idle(conn)
                c.run(["docker", "stop", "--time", "15", "jubianbian-app-1"], timeout=30)
                conn.rollback()
            if changed_prices:
                with sqlite3.connect(str(dbpath)) as conn:
                    for row in record["accountsAtSwitch"]:
                        conn.execute("UPDATE users SET video_points_per_minute=? WHERE id=?", (row["video_points_per_minute"], row["id"]))
            for path in ASSETS:
                shutil.copy2(backup / path, root / path)
            c.run(compose + ["up", "-d", "--no-build", "--no-deps", "app"])
            c.health(8000, "production", BASE_BUILD)
        overlay.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    mode, revision, target_path = sys.argv[1:]
    assert mode in ("prepare", "deploy")
    with Path("/run/lock/jubianbian-quality-release.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fetch(revision)
        build = "account-video-pricing-20261204-" + revision[:7]
        base = Path("/opt/jubianbian-" + build)
        base.mkdir(mode=0o700, exist_ok=True)
        (prepare if mode == "prepare" else deploy)(revision, base, build, targets_at(Path(target_path)))
