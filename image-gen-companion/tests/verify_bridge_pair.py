"""Offline artifact-pair probe. Use Hermes Python with PYTHONPATH set to Hermes source."""
import argparse
import ast
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=')
NAME = 'copilot-bridge-image'
FILES = ('server.mjs', 'package.json', 'package-lock.json')


def constants(path):
    wanted = {'BRIDGE_COMMIT', 'BRIDGE_VERSION', 'BRIDGE_FILE_SHA256'}
    return {node.targets[0].id: ast.literal_eval(node.value)
            for node in ast.parse(path.read_text()).body if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id in wanted}


def child(case, version):
    from tools.image_generation_tool import _handle_image_generate
    from providers import get_provider_profile

    def generate(prompt):
        return json.loads(_handle_image_generate({'prompt': prompt}))

    profile = get_provider_profile('copilot-bridge')
    if case == 'missing-hook':
        assert not callable(getattr(profile, 'ensure_image_bridge', None))
        result = generate('Offline missing hook')
        assert result.get('error_type') == 'not_configured', result
    elif case == 'wrong-version':
        result = generate('Offline mismatched bridge')
        assert result.get('error_type') == 'bridge_unavailable', result
    elif case == 'missing-route':
        result = generate('Offline missing route')
        assert result.get('error_type') == 'bridge_http_error' and 'HTTP 404' in result['error'], result
    else:
        if case == 'candidate-probe-only':
            # Unpublished candidate only. Nothing on disk is repinned or patched.
            module = sys.modules[type(profile).__module__]
            assert module._bp.BRIDGE_VERSION != version
            module._bp.BRIDGE_VERSION = version
        # Bridge's existing SDK fixture intentionally fails the first auth check.
        first = generate('Offline fixture signed out')
        assert not first['success'] and 'HTTP 502' in first['error'], first
        result = generate('Offline image fixture – Leuchtturm')
        assert result['success'], result
        cache = Path(os.environ['HERMES_HOME']) / 'cache' / 'generated' / 'images'
        path = Path(result['image'])
        assert path.parent == cache and path.read_bytes() == PNG
        deadline = generate('fixture-hang')
        assert deadline.get('error_type') == 'bridge_http_error' and 'HTTP 504' in deadline['error'], deadline
        assert list(cache.iterdir()) == [path]
    if case in {'missing-hook', 'wrong-version', 'missing-route'}:
        assert not list(Path(os.environ['HERMES_HOME']).glob('cache/generated/images/*'))
    print(f'{case}: PASS', flush=True)


def endpoint(proc):
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        until = time.monotonic() + 15
        buf = b''
        while (remaining := until - time.monotonic()) > 0 and selector.select(remaining):
            block = os.read(proc.stdout.fileno(), 4096)
            if not block:
                break
            buf += block
            match = re.search(rb'OpenAI-compatible API on (http://127\.0\.0\.1:\d+/v1)\n', buf)
            if match:
                return match.group(1).decode('ascii')
    raise RuntimeError(f'bridge did not start: {buf.decode(errors="replace")}')


def harness(args):
    pin = constants(args.model / 'bridge_process.py')
    version = json.loads((args.bridge / 'package.json').read_text())['version']
    lockfile = json.loads((args.bridge / 'package-lock.json').read_text())
    assert lockfile['version'] == lockfile['packages']['']['version'] == version
    hashes = {name: hashlib.sha256((args.bridge / name).read_bytes()).hexdigest() for name in FILES}
    if args.case in {'missing-hook', 'missing-route', 'exact-pin'}:
        assert version == pin['BRIDGE_VERSION'] and hashes == pin['BRIDGE_FILE_SHA256'], (version, hashes, pin)
    else:
        assert version != pin['BRIDGE_VERSION']
    print(f'bridge={version}; configured pin={pin["BRIDGE_VERSION"]}/{pin["BRIDGE_COMMIT"]}; bridge files={hashes}', flush=True)
    with tempfile.TemporaryDirectory(prefix='hermes-pair-') as name:
        root = Path(name)
        runtime = root / 'bridge'
        runtime.mkdir()
        for file in FILES:
            shutil.copyfile(args.bridge / file, runtime / file)
            assert hashlib.sha256((runtime / file).read_bytes()).hexdigest() == hashes[file]
        shutil.copytree(args.bridge / 'node_modules', runtime / 'node_modules')
        home = root / 'hermes'
        scratch = root / 'tmp'
        scratch.mkdir()
        plugins = home / 'plugins'
        shutil.copytree(args.model, plugins / 'copilot-bridge', ignore=shutil.ignore_patterns('.git', '__pycache__'))
        (plugins / NAME).mkdir()
        for filename in ('plugin.yaml', '__init__.py'):
            shutil.copyfile(args.companion / filename, plugins / NAME / filename)
        (home / 'config.yaml').write_text(f'plugins:\n  enabled: [copilot-bridge, {NAME}]\n  disabled: [basic]\nimage_gen:\n  provider: {NAME}\n')
        key = secrets.token_hex(32)
        keyfile = home / '.copilot-bridge-key'
        keyfile.touch(mode=0o600)
        keyfile.write_text(key)
        env = {'PATH': os.environ['PATH'], 'HOME': name, 'TMPDIR': str(scratch), 'NO_COLOR': '1'}
        node_env = env | {'PORT': '0', 'BRIDGE_API_KEY': key, 'TURN_TIMEOUT_MS': '1600'}
        node = [shutil.which('node'), '--permission', '--allow-net', f'--allow-fs-read={runtime}',
                f'--allow-fs-read={scratch}', f'--allow-fs-write={scratch}']
        if args.case in {'wrong-version', 'candidate-probe-only', 'exact-pin'}:
            shutil.copyfile(args.bridge / 'images.test.mjs', runtime / 'images.test.mjs')
            node += ['--import', './images.test.mjs']
            node_env['BRIDGE_IMAGE_FIXTURE'] = '1'
        else:
            node_env['COPILOT_BRIDGE_SECURITY_TEST'] = '1'
        node += ['server.mjs']
        with subprocess.Popen(node, env=node_env, cwd=runtime, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL) as proc:
            try:
                url = endpoint(proc)
                opener = build_opener(ProxyHandler({}), NoRedirect())
                for supplied, expected in ((None, 401), ('wrong-fixture-key', 401), (key, 200)):
                    headers = {'Authorization': f'Bearer {supplied}'} if supplied else {}
                    requests = [Request(url + '/sessions', headers=headers)]
                    if expected == 401:
                        requests.append(Request(url + '/images/generations', data=b'{"prompt":"Offline auth check"}',
                                                headers=headers | {'Content-Type': 'application/json'}))
                    for request in requests:
                        try:
                            with opener.open(request, timeout=3) as response:
                                assert response.status == expected and json.load(response)['bridge_version'] == version
                        except HTTPError as exc:
                            exc.close()
                            assert exc.code == expected
                child_env = env | {'HERMES_HOME': str(home), 'HERMES_BUNDLED_PLUGINS': str(root / 'empty-bundled'),
                                   'HERMES_ENABLE_PROJECT_PLUGINS': '0', 'COPILOT_BRIDGE_BASE_URL': url,
                                   'COPILOT_BRIDGE_RUNTIME_DIR': str(root / 'managed-runtime'),
                                   'PYTHONPATH': os.environ['PYTHONPATH'], 'PYTHONDONTWRITEBYTECODE': '1'}
                subprocess.run([sys.executable, __file__, '--child', args.case, version], env=child_env,
                               cwd=root, check=True, timeout=100, stdin=subprocess.DEVNULL)
                assert not (root / 'managed-runtime').exists()
            finally:
                proc.terminate()
                try:
                    proc.communicate(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()


if __name__ == '__main__':
    if not __debug__:
        sys.exit("Run without -O: assertions enforce the probe gates.")
    if len(sys.argv) > 1 and sys.argv[1] == '--child':
        child(*sys.argv[2:])
    else:
        p = argparse.ArgumentParser(description=__doc__)
        p.add_argument('case', choices=['missing-hook', 'missing-route', 'wrong-version', 'candidate-probe-only', 'exact-pin'])
        for field in ('model', 'bridge', 'companion'):
            p.add_argument(field, type=lambda s: Path(s).resolve())
        harness(p.parse_args())