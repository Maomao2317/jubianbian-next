"""Publish the meal picker and its private Amap proxy behind existing Caddy.

Run as root: python3 release.py stage|promote PUSHED_COMMIT
The upload must be a git archive with a REVISION file added by packaging.
"""
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request

ROOT = Path('/opt/xiaofen')
PROXY = 'jubianbian-proxy-1'
SOURCE = Path(__file__).resolve().parent


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def section(config, hostname):
    match = re.search(r'^' + re.escape(hostname) + r'\s*\{', config, re.M)
    if not match:
        raise RuntimeError('Expected site block is absent: ' + hostname)
    start = match.end()
    depth = 1
    for pos in range(start, len(config)):
        depth += (config[pos] == '{') - (config[pos] == '}')
        if depth == 0:
            return start, pos
    raise RuntimeError('Unbalanced site block')


def add_route(config, hostname, container, revision):
    start, end = section(config, hostname)
    body = config[start:end]
    body = re.sub(r'\n    # BEGIN XIAOFEN\n.*?    # END XIAOFEN\n', '', body, flags=re.S)
    if '/xiaofen' in body:
        raise RuntimeError('Unmanaged /xiaofen route already exists')
    route = (
        '\n    # BEGIN XIAOFEN\n'
        '    @xiaofen_bare path /xiaofen\n'
        '    redir @xiaofen_bare /xiaofen/ 308\n'
        '    handle_path /xiaofen/* {\n'
        f'        reverse_proxy {container}:8080 {{\n'
        '            header_down Cache-Control "no-cache"\n'
        f'            header_down X-Xiaofen-Revision "{revision}"\n'
        '        }\n'
        '    }\n'
        '    # END XIAOFEN\n'
    )
    return config[:start] + route + body + config[end:]


def verify(hostname, revision, expected_hash):
    url = f'https://{hostname}/xiaofen/'
    with urllib.request.urlopen(url, timeout=30) as response:
        assert response.status == 200
        assert response.headers['X-Xiaofen-Revision'] == revision
        assert digest(response.read()) == expected_hash
    with urllib.request.urlopen(f'https://{hostname}/xiaofen', timeout=30) as response:
        assert response.url == url, 'Missing trailing-slash redirect'
    with urllib.request.urlopen(f'https://{hostname}/', timeout=30) as response:
        assert response.status == 200, 'Existing site is unavailable'
    return url


def main():
    action, revision = sys.argv[1:]
    assert action in ('stage', 'promote')
    assert re.fullmatch('[0-9a-f]{40}', revision)
    assert (SOURCE / 'REVISION').read_text().strip() == revision
    html = (SOURCE / 'index.html').read_bytes()
    expected_hash = digest(html)
    assert 'radius-label' in html.decode()
    assert '收藏保存在当前设备的浏览器里' not in html.decode()
    assert b'mascot-speech' not in html
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / 'release.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        publish(action, revision, html, expected_hash)


def publish(action, revision, html, expected_hash):
    staged = ROOT / f'staged-{revision}.json'
    if action == 'promote':
        record = json.loads(staged.read_text())
        assert record['sha256'] == expected_hash
        verify('test.jubianbian.com', revision, expected_hash)

    proxy = json.loads(docker('inspect', PROXY))[0]
    config_path = Path(next(m['Source'] for m in proxy['Mounts']
                            if m['Destination'] == '/etc/caddy/Caddyfile'))
    networks = proxy['NetworkSettings']['Networks']
    network = 'jubianbian_default' if 'jubianbian_default' in networks else next(iter(networks))
    assert len(networks) == 1 or network == 'jubianbian_default'
    original = config_path.read_bytes()
    container = f'xiaofen-meals-{revision[:12]}'
    release_dir = ROOT / 'releases' / revision
    release_dir.mkdir(parents=True, exist_ok=True)
    deployed = release_dir / 'index.html'
    for name in ('index.html', 'server.py'):
        data = (SOURCE / name).read_bytes()
        target = release_dir / name
        if target.exists():
            assert target.read_bytes() == data, 'Immutable release directory differs'
        else:
            target.write_bytes(data)
    (release_dir / 'REVISION').write_text(revision + '\n')
    # Reuse a preinstalled Python runtime without importing the main app's
    # environment, business data, credentials or volumes.
    runtime = json.loads(docker('inspect', 'jubianbian-app-1'))[0]['Image']
    secrets = ROOT / 'config'
    secrets.mkdir(mode=0o750, parents=True, exist_ok=True)
    config = secrets / 'amap.env'
    if not config.exists():
        config.write_text('# Server-only Amap Web Service API key\nAMAP_WEB_SERVICE_KEY=\nAMAP_DAILY_LIMIT=120\n')
    os.chown(secrets, 0, 65534)
    secrets.chmod(0o750)
    os.chown(config, 0, 65534)
    config.chmod(0o640)
    known = docker('ps', '-a', '--format', '{{.Names}}').splitlines()
    if container not in known:
        docker('run', '-d', '--name', container, '--restart', 'unless-stopped',
               '--network', network, '--read-only', '--security-opt', 'no-new-privileges:true',
               '--cap-drop', 'ALL', '--user', '65534:65534',
               '--entrypoint', 'python', '--workdir', '/srv',
               '--pids-limit', '96', '--memory', '192m', '--cpus', '0.5',
               '--env', 'PYTHONDONTWRITEBYTECODE=1',
               '--mount', f'type=bind,src={secrets},dst=/run/xiaofen,readonly',
               '--mount', f'type=bind,src={release_dir},dst=/srv,readonly',
               runtime, '/srv/server.py')
    else:
        running = json.loads(docker('inspect', container))[0]
        mount = next(m for m in running['Mounts'] if m['Destination'] == '/srv')
        assert mount['Source'] == str(release_dir) and not mount['RW']
        assert running['Image'] == runtime
        if not running['State']['Running']:
            docker('start', container)

    # Check the private server before changing the externally visible routing.
    for attempt in range(20):
        try:
            response = docker('exec', PROXY, 'wget', '-qO-', f'http://{container}:8080/REVISION')
            break
        except subprocess.CalledProcessError:
            if attempt == 19:
                raise
            time.sleep(0.25)
    assert response == revision
    health = json.loads(docker('exec', PROXY, 'wget', '-qO-', f'http://{container}:8080/api/health'))
    assert health['ok']
    hostname = 'test.jubianbian.com' if action == 'stage' else 'jubianbian.com, www.jubianbian.com'
    candidate = add_route(original.decode(), hostname, container, revision).encode()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = ROOT / f'Caddyfile.{action}.{stamp}.backup'
    backup.write_bytes(original)
    proposed = ROOT / f'Caddyfile.{action}.{revision}'
    proposed.write_bytes(candidate)
    docker('cp', str(proposed), f'{PROXY}:/tmp/xiaofen-Caddyfile')
    docker('exec', PROXY, 'caddy', 'validate', '--config', '/tmp/xiaofen-Caddyfile', '--adapter', 'caddyfile')
    assert config_path.read_bytes() == original, 'Proxy config changed during release'
    try:
        # Preserve the inode because the existing container bind-mounts this file.
        config_path.write_bytes(candidate)
        docker('exec', PROXY, 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile')
        url = verify('test.jubianbian.com' if action == 'stage' else 'jubianbian.com', revision, expected_hash)
        if action == 'promote':
            verify('www.jubianbian.com', revision, expected_hash)
    except Exception:
        config_path.write_bytes(original)
        docker('exec', PROXY, 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile')
        raise
    record = {'action': action, 'revision': revision, 'sha256': expected_hash,
              'url': url, 'verified_at': stamp, 'backup': str(backup), 'container': container}
    (staged if action == 'stage' else ROOT / 'production.json').write_text(json.dumps(record, indent=2) + '\n')
    print(json.dumps(record, indent=2))


if __name__ == '__main__':
    main()
