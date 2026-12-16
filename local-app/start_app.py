"""Start the whole app on this computer: renderer, backend and UI. Ctrl+C stops everything."""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
BACKEND = ROOT
UI = next((p for p in (ROOT / 'transformation-agent-ui', ROOT.parent / 'transformation-agent-ui') if p.is_dir()), None)
LOGS = ROOT / 'runtime-private' / 'logs'
WINDOWS = os.name == 'nt'
running = []


class Stop(Exception):
    pass


def say(text):
    print(text, flush=True)


def fetch(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, response.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as error:
        return error.code, ''
    except (OSError, ValueError):
        return 0, ''


def busy(port):
    for host in ('127.0.0.1', '::1'):
        try:
            with socket.create_connection((host, port), timeout=.5):
                return True
        except OSError:
            continue
    return False


def start(name, command, folder, env=None):
    log = (LOGS / f'{name}.log').open('w', encoding='utf-8', errors='replace')
    options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {'start_new_session': True}
    process = subprocess.Popen(command, cwd=folder, env={**os.environ, 'PYTHONUTF8': '1', **(env or {})},
                               stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **options)
    running.append((name, process))
    return process


def wait(name, process, ready, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        if ready():
            return
        time.sleep(1)
    log = LOGS / f'{name}.log'
    tail = '\n'.join(log.read_text(encoding='utf-8', errors='replace').splitlines()[-15:])
    raise Stop(f'The {name} did not start.\n\n{tail}\n\nFull log: {log}')


def stop_all():
    for _, process in reversed(running):
        if process.poll() is not None:
            continue
        if WINDOWS:
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
        else:
            os.killpg(process.pid, signal.SIGTERM)


def find_java():
    name = 'java.exe' if WINDOWS else 'java'
    places = [Path(os.environ['JAVA_HOME']) / 'bin' / name] if os.environ.get('JAVA_HOME') else []
    if shutil.which('java'):
        places.append(Path(shutil.which('java')))
    if WINDOWS:
        for base in (r'C:\Program Files\Java', r'C:\Program Files\Eclipse Adoptium', r'C:\Program Files\Microsoft', r'C:\Program Files\Amazon Corretto',
                     r'C:\Program Files\Zulu', str(Path.home() / '.jdks')):
            places += sorted(Path(base).glob('*/bin/java.exe'), reverse=True) if Path(base).is_dir() else []
    for place in places:
        try:
            if subprocess.run([str(place), '-version'], capture_output=True, timeout=20).returncode == 0:
                return str(place)
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def renderer():
    """Your own JAVA_RUNTIME_URL wins; otherwise run the local FreeMarker renderer."""
    if os.environ.get('JAVA_RUNTIME_URL'):
        say('  Renderer: ' + os.environ['JAVA_RUNTIME_URL'] + ' (from JAVA_RUNTIME_URL)')
        return {'JAVA_RUNTIME_PROTOCOL': os.environ.get('JAVA_RUNTIME_PROTOCOL', 'sculpt')}
    port = next((p for p in range(8090, 8100) if 'local-renderer' in fetch(f'http://127.0.0.1:{p}/health', 1)[1] or not busy(p)), None)
    java = find_java()
    if java is None or port is None:
        say('  Renderer: not started, because Java was not found. Mapping works; testing and approving will not.')
        say('            Install Java 8 or newer, or set JAVA_RUNTIME_URL to your Sculpt server.')
        return {'JAVA_RUNTIME_PROTOCOL': 'sculpt', 'JAVA_RUNTIME_URL': 'http://127.0.0.1:8090'}
    url = f'http://127.0.0.1:{port}'
    if not busy(port):
        process = start('renderer', [java, '-cp', str(HERE / 'renderer' / 'lib' / '*'), 'LocalRenderer', str(port)], HERE)
        wait('renderer', process, lambda: fetch(url + '/health', 1)[0] == 200, 40)
    say(f'  Renderer: local FreeMarker on port {port} (not your Sculpt)')
    return {'JAVA_RUNTIME_PROTOCOL': 'sculpt', 'JAVA_RUNTIME_URL': url, 'JAVA_RUNTIME_BEARER_TOKEN': ''}


def packages():
    if not all(find_spec(name) for name in ('fastapi', 'uvicorn', 'alembic', 'lxml', 'pdfplumber', 'yaml')):
        say('  Installing Python packages. This happens once.')
        result = subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', '-q', '-r', str(BACKEND / 'requirements-runtime.lock.txt')])
        if result.returncode:
            raise Stop('The Python packages could not be installed. Check your internet connection or company proxy, then try again.')


def backend(env):
    config = ROOT / 'runtime-private' / 'local-config.json'
    port = json.loads(config.read_text(encoding='utf-8'))['port'] if config.exists() else 8020
    base = f'http://127.0.0.1:{port}/transformation-agent'
    if busy(port):
        raise Stop(f'Port {port} is already in use, probably by an earlier copy of the backend. Close that window, then try again.')
    process = start('backend', [sys.executable, '-m', 'scripts.run_local'], BACKEND, {'LOG_LEVEL': 'WARNING', **env})
    wait('backend', process, lambda: fetch(base + '/ready', 5)[0] == 200, 120)
    say(f'  Backend:  {base}/api/v2/docs')
    return f'http://127.0.0.1:{port}'


def ui(address):
    if UI is None:
        raise Stop('The transformation-agent-ui folder was not found beside or inside this project.')
    node, npm = shutil.which('node'), shutil.which('npm')
    if not node or not npm:
        raise Stop('Node.js was not found. Install Node 24 LTS from https://nodejs.org, open a new window, and try again.')
    version = subprocess.run([node, '--version'], capture_output=True, text=True).stdout.strip()
    numbers = tuple(int(n) for n in re.findall(r'\d+', version)[:3])
    if not (numbers >= (26,) or (24, 15) <= numbers < (25,) or (22, 22, 3) <= numbers < (23,)):
        raise Stop(f'Node {version} is not supported by this UI. Install Node 24 LTS from https://nodejs.org, open a new window, and try again.')
    installed = UI / 'node_modules' / '.package-lock.json'
    if not installed.exists() or installed.stat().st_mtime < (UI / 'package-lock.json').stat().st_mtime:
        say('  Installing UI packages. This happens once and can take a few minutes.')
        if subprocess.run([npm, 'ci', '--no-audit', '--no-fund', '--loglevel=error'], cwd=UI, stdin=subprocess.DEVNULL).returncode:
            raise Stop('The UI packages could not be installed. Check your internet connection or company proxy, then try again.')
        installed.touch()
    port = next((p for p in range(4200, 4210) if not busy(p)), None)
    if port is None:
        raise Stop('Ports 4200 to 4209 are all in use. Close other Angular apps and try again.')
    address_ui = f'http://localhost:{port}'
    process = start('ui', [npm, 'start', '--', '--port', str(port)], UI, {
        'TA_BACKEND': address, 'TA_LOCAL_CONFIG': str(ROOT / 'runtime-private' / 'local-config.json'), 'NG_CLI_ANALYTICS': 'false'})
    wait('ui', process, lambda: fetch(address_ui + '/transformation-agent/ready', 5)[0] == 200, 180)
    say(f'  UI:       {address_ui}')
    return address_ui


def main():
    LOGS.mkdir(parents=True, exist_ok=True)
    for name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)
    say('Starting Transformation Agent\n')
    try:
        packages()
        address = ui(backend(renderer()))
        say('\nReady. Keep this window open while you test. Press Ctrl+C to stop everything.')
        if '--no-browser' not in sys.argv:
            webbrowser.open(address)
        while True:
            for name, process in running:
                if process.poll() is not None:
                    raise Stop(f'The {name} stopped unexpectedly. Log: {LOGS / (name + ".log")}')
            time.sleep(2)
    except Stop as problem:
        say('\n' + str(problem))
        return 1
    except KeyboardInterrupt:
        say('\nStopping.')
        return 0
    finally:
        stop_all()


if __name__ == '__main__':
    sys.exit(main())
