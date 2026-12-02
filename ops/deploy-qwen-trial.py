"""Release the pushed QWEN trial to idle staging; never promote production."""
from pathlib import Path
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.request import urlopen

BASE = Path(__file__).resolve().parent.parent
ROOT = Path('/opt/jubianbian-staging')
REPO = Path('/opt/jubianbian-github-check')
PROJECT = 'jubianbian-staging'
PARENT = 'fb3fae524f2019b34893a3fbf339a90fe55c3de1'
FILES = {'backend/app/config.py', 'backend/app/logging_setup.py',
         'backend/app/processing.py', 'backend/app/evidence.py', 'backend/app/qwen_provider.py', 'backend/test_qwen_provider.py'}
SUPPORT = {'ops/deploy-qwen-trial.py', 'ops/verify-qwen-trial.py'}


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def git(*args):
    return subprocess.check_output(['git', '-c', 'safe.directory=' + str(REPO), '-C', str(REPO), *args])


def inspect(name=PROJECT):
    return json.loads(subprocess.check_output(['docker', 'inspect', name + '-app-1']))[0]


def fingerprint():
    item = inspect('jubianbian')
    return [item['Id'], item['Image'], item['State']['StartedAt']]


def environment(item):
    return dict(line.split('=', 1) for line in item['Config']['Env'])


def mounts(item):
    # Docker does not guarantee the order of inspect's Mounts array.
    return sorted(item['Mounts'], key=lambda mount: mount['Destination'])


def idle():
    code = "import sqlite3; c=sqlite3.connect('file:/app/data/jubianbian.sqlite3?mode=ro',uri=True); print(c.execute(\"select count(*) from tasks where status in ('queued','running','uploading')\").fetchone()[0])"
    count = int(subprocess.check_output(['docker', 'exec', PROJECT + '-app-1', 'python', '-c', code]))
    if count:
        raise RuntimeError(f'{count} active staging tasks; deployment deferred')


def compose(build, *args, **kwargs):
    return run('docker', 'compose', '--env-file', ROOT / 'fangzhou.env', '-p', PROJECT,
        '-f', ROOT / 'docker-compose.yml', '-f', ROOT / 'release-image.yml', *args,
        env=dict(os.environ, JBB_BUILD_VERSION=build), **kwargs)


def health(build):
    for _ in range(30):
        try:
            with urlopen('http://127.0.0.1:18000/api/health', timeout=3) as response:
                result = json.load(response)
            if result.get('status') == 'ok' and result.get('environment') == 'staging' and result.get('build') == build:
                return result
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError('Staging health/build check failed')


def main(commit, sample=None):
    assert re.fullmatch('[0-9a-f]{40}', commit)
    if sample is not None:
        sample = Path(sample).resolve(strict=True)
        assert sample.is_file() and sample.stat().st_size < 200 * 1024 * 1024
    lock = Path('/run/lock/jubianbian-staging-deploy.lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert git('ls-remote', 'origin', 'refs/heads/codex/qwen-omni-trial').decode().split()[0] == commit, 'Push first'
    assert set(git('diff', '--name-only', PARENT, commit).decode().splitlines()) == FILES | SUPPORT
    digests = {}
    for name in FILES | SUPPORT:
        data = (BASE / name).read_bytes()
        assert data == git('show', commit + ':' + name), name + ': not pushed source'
        digests[name] = hashlib.sha256(data).hexdigest()
    production = fingerprint()
    previous = inspect()
    old_env = environment(previous)
    assert old_env['JBB_ENVIRONMENT'] == 'staging'
    assert old_env.get('JBB_VIDEO_PROVIDER', 'ark') in {'ark', 'glm'}
    keyfile = ROOT / 'qwen-trial.env'
    assert keyfile.is_file() and keyfile.stat().st_mode & 0o077 == 0, 'Private QWEN configuration required'
    assert any(line.startswith('QWEN_API_KEY=') and len(line.partition('=')[2]) > 20 for line in keyfile.read_text().splitlines())
    # Validate the actual running baseline, not an obsolete host checkout.
    for name in FILES:
        if git('ls-tree', PARENT, '--', name).strip():
            active = subprocess.check_output(['docker', 'exec', PROJECT + '-app-1', 'cat', '/app/' + name])
            assert active.replace(b'\r\n', b'\n') == git('show', PARENT + ':' + name).replace(b'\r\n', b'\n'), name + ': baseline changed'
    idle()
    build = commit
    image = 'jubianbian-qwen-trial:' + commit[:12]
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    rollback = 'jubianbian-staging-rollback:qwen-before-' + stamp.lower()
    run('docker', 'tag', previous['Image'], rollback)
    dockerfile = BASE / 'Dockerfile.qwen-overlay'
    dockerfile.write_text('FROM ' + rollback + '\nCOPY backend/app /app/backend/app\nCOPY backend/test_*.py /app/backend/\nCOPY ops/verify-qwen-trial.py /app/ops/verify-qwen-trial.py\n')
    run('docker', 'build', '--network=none', '--pull=false', '-t', image, '-f', dockerfile, BASE)
    with (BASE / 'backend-tests.log').open('w') as output:
        run('docker', 'run', '--rm', '--network=none', '-e', 'JBB_DATA_DIR=/tmp/jbb-validation',
            '-w', '/app/backend', '--entrypoint', 'python', image, '-m', 'unittest', 'discover', '-s', '.', stdout=output, stderr=subprocess.STDOUT)
    print('ISOLATED_BACKEND_TESTS_PASSED', flush=True)
    assert fingerprint() == production
    idle()
    backup = BASE / ('backup-staging-' + stamp)
    backup.mkdir(mode=0o700)
    targets = sorted(FILES) + ['fangzhou.env', 'release-image.yml', '.staging-deploy-hold']
    existed = {}
    for name in targets:
        original = ROOT / name
        existed[name] = original.exists()
        if original.exists():
            target = backup / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, target)
    record = dict(commit=commit, build=build, files=digests, backup=str(backup),
                  previousImage=previous['Image'], rollbackImage=rollback,
                  previousMounts=mounts(previous),
                  productionBefore=production, tests='backend-tests.log')
    receipt = BASE / 'staging-deployment.json'
    receipt.write_text(json.dumps(record, indent=2))
    replaced = False
    try:
        for name in FILES:
            target = ROOT / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(BASE / name, target)
        envfile = ROOT / 'fangzhou.env'
        lines = [line for line in envfile.read_text().splitlines() if line.partition('=')[0].strip() != 'JBB_BUILD_VERSION']
        envfile.write_text('\n'.join(lines + ['JBB_BUILD_VERSION=' + build]) + '\n')
        envfile.chmod(0o600)
        settings = {'JBB_VIDEO_PROVIDER': 'qwen', 'QWEN_MODEL': 'qwen3.8-omni-flash', 'QWEN_REASONING_EFFORT': 'high',
                    'QWEN_MAX_OUTPUT_TOKENS': '131072', 'JBB_QWEN_MAX_IN_FLIGHT': '10',
                    'QWEN_BASE_URL': 'https://maas.qianwenaiapi.com/compatible-mode/v1',
                    'QWEN_RESPONSE_TIMEOUT_SECONDS': '1200', 'QWEN_STREAM_IDLE_TIMEOUT_SECONDS': '180',
                    'QWEN_RESPONSE_ATTEMPTS': '2'}
        # Earlier releases pin effective settings in this override rather than
        # fangzhou.env. Retain them all, including literal Compose dollar signs.
        pinned_env = {**old_env, **settings, 'JBB_BUILD_VERSION': build}
        pinned_env.pop('QWEN_API_KEY', None)
        override = {'services': {'app': {'image': image, 'env_file': [str(keyfile)],
            'environment': {k: v.replace('$', '$$') for k, v in pinned_env.items()}}}}
        override_file = ROOT / 'release-image.yml'
        override_file.touch(mode=0o600, exist_ok=True)
        override_file.chmod(0o600)
        override_file.write_text(json.dumps(override, ensure_ascii=True, indent=2) + '\n')
        (ROOT / '.staging-deploy-hold').write_text('Pinned ' + build + '; pushed commit ' + commit + '; backup ' + str(backup) + '\n')
        planned = json.loads(compose(build, 'config', '--format', 'json', stdout=subprocess.PIPE).stdout)
        planned_env = {k: str(v).replace('$$', '$') for k, v in planned['services']['app']['environment'].items()}
        assert {k: v for k, v in planned_env.items() if k != 'QWEN_API_KEY'} == pinned_env, 'Planned settings differ'
        assert planned_env.get('QWEN_API_KEY') and planned['services']['app']['image'] == image
        idle()
        assert inspect()['Id'] == previous['Id'], 'Staging changed externally'
        replaced = True
        compose(build, 'up', '-d', '--no-build', '--no-deps', 'app')
        record['health'] = health(build)
        current = inspect()
        current_env = environment(current)
        permitted = set(settings) | {'QWEN_API_KEY', 'JBB_BUILD_VERSION'}
        assert {k: v for k, v in old_env.items() if k not in permitted} == {k: v for k, v in current_env.items() if k not in permitted}, 'Other settings changed'
        assert all(current_env[k] == v for k, v in settings.items())
        assert current_env.get('QWEN_API_KEY')
        assert mounts(current) == mounts(previous), 'Data mounts changed'
        assert current['HostConfig']['PortBindings'] == previous['HostConfig']['PortBindings']
        for name in FILES:
            actual = subprocess.check_output(['docker', 'exec', PROJECT + '-app-1', 'cat', '/app/' + name])
            assert hashlib.sha256(actual).hexdigest() == digests[name], name + ': runtime differs'
        verify_args = []
        if sample is not None:
            run('docker', 'cp', sample, PROJECT + '-app-1:/tmp/qwen-trial-sample.mp4')
            verify_args = ['--sample', '/tmp/qwen-trial-sample.mp4']
        run('docker', 'exec', PROJECT + '-app-1', 'python', '/app/ops/verify-qwen-trial.py', *verify_args)
        if sample is not None:
            run('docker', 'exec', PROJECT + '-app-1', 'python', '-c',
                "from pathlib import Path; Path('/tmp/qwen-trial-sample.mp4').unlink()")
        proof = subprocess.check_output(['docker', 'exec', PROJECT + '-app-1', 'cat', '/tmp/qwen-trial-verification.json'])
        record['liveVerification'] = json.loads(proof)
        assert fingerprint() == production, 'Production changed externally'
        record.update(productionAfter=fingerprint(), newImage=current['Image'], settings=settings,
                      arkConfigurationPreserved=True, dataMountsPreserved=True,
                      verifiedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        receipt.write_text(json.dumps(record, indent=2))
        print('QWEN_STAGING_VERIFIED', json.dumps(record), flush=True)
    except BaseException:
        for name in targets:
            if existed[name]:
                shutil.copy2(backup / name, ROOT / name)
            elif (ROOT / name).exists():
                (ROOT / name).unlink()
        if replaced:
            # A restored override may contain an obsolete tag even when the
            # pre-release container used a newer image. Pin its exact runtime.
            rollback_override = BASE / 'rollback-runtime.yml'
            rollback_override.touch(mode=0o600, exist_ok=True)
            rollback_override.chmod(0o600)
            rollback_override.write_text(json.dumps({'services': {'app': {
                'image': previous['Image'],
                'environment': {k: v.replace('$', '$$') for k, v in old_env.items()},
            }}}))
            compose(old_env['JBB_BUILD_VERSION'], '-f', rollback_override,
                    'up', '-d', '--no-build', '--no-deps', 'app')
            health(old_env['JBB_BUILD_VERSION'])
            restored = inspect()
            assert restored['Image'] == previous['Image'], 'Rollback image differs'
            assert environment(restored) == old_env, 'Rollback settings differ'
            assert mounts(restored) == mounts(previous), 'Rollback mounts differ'
        print('QWEN_STAGING_ROLLED_BACK', flush=True)
        raise


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
