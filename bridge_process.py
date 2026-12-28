"""Downloads, installs, starts, health-checks and stops the GitHub Copilot OpenAI bridge for the plugin.

The bridge is a separate project (https://github.com/paq85/github-copilot-openai-bridge). The plugin
pins one release of it (BRIDGE_VERSION), downloads that tag from GitHub on first use, installs its
Node.js dependencies once into a durable per-user directory and runs it from there.

Kept free of Hermes imports so it can be tested on its own.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BRIDGE_REPO = "harrybin/github-copilot-openai-bridge"
BRIDGE_COMMIT = "742ba5515c49e7295d312f69b8840f120b86c52a"
BRIDGE_VERSION = "3.0.1"
BRIDGE_FILE_SHA256 = {
    "server.mjs": "ee0bf7bcd347d301c5c2213d96d26994c16137d922f4b44ba4ddedb1defd1c34",
    "package.json": "905ffe3737fdea2949edd299ac21adb1625bad8633c36d51657077dda113007b",
    "package-lock.json": "6cd6bd5553aa001cdb201fe1e26cd66202a50c52a5a1c59278d83e2647e90ffd",
}
BRIDGE_FILES = tuple(BRIDGE_FILE_SHA256)
DEFAULT_PORT = 8788  # not the bridge's own 8787, so a bridge started by hand is never mistaken for ours
USAGE_FILENAME = "copilot-bridge-usage.jsonl"

ROOT = Path(__file__).resolve().parent
_lock = threading.Lock()  # one start at a time in this process
_install_lock = threading.Lock()  # one install at a time in this process (background prepare + first use)
_proc: subprocess.Popen | None = None
_log_handle = None


def port() -> int:
    configured = os.environ.get("COPILOT_BRIDGE_PORT")
    if configured:
        return int(configured)
    profile_home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    digest = hashlib.sha256(profile_home.encode("utf-8")).digest()
    return 20000 + int.from_bytes(digest[:2], "big") % 20000


def base_url() -> str:
    return os.environ.get("COPILOT_BRIDGE_BASE_URL") or f"http://127.0.0.1:{port()}/v1"


def api_key() -> str:
    """Return a per-profile random bridge key, persisted with owner-only permissions."""
    override = os.environ.get("COPILOT_BRIDGE_API_KEY")
    if override:
        if len(override) < 32:
            raise RuntimeError("COPILOT_BRIDGE_API_KEY must contain at least 32 characters")
        return override
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    home.mkdir(parents=True, exist_ok=True)
    path = home / ".copilot-bridge-key"
    flags = os.O_RDONLY | (getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        generated = secrets.token_hex(32)
        temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}")
        tfd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(tfd, "w", encoding="ascii") as stream:
                stream.write(generated)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.replace(temp, path)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
        try:
            fd = os.open(path, flags)
        except Exception as exc:
            raise RuntimeError(f"cannot open bridge key file {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{path} is not a regular file")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise RuntimeError(f"{path} is owned by another user")
        if os.name != "nt" and info.st_mode & 0o777 != 0o600:
            raise RuntimeError(f"{path} permissions are not 0600")
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            value = stream.read().strip()
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    if len(value) < 32:
        raise RuntimeError(f"bridge key file {path} is invalid; remove it and retry")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _managed() -> bool:
    """False when the user points the plugin at a bridge they run themselves."""
    return not os.environ.get("COPILOT_BRIDGE_BASE_URL")


def _validated_request_url(path: str) -> str:
    url = base_url().rstrip("/") + path
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        raise RuntimeError("COPILOT_BRIDGE_BASE_URL must be HTTP(S) without embedded credentials")
    if parsed.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError("non-loopback bridge URLs must use HTTPS")
    return url


def _request(path: str, timeout: float = 2.0):
    url = _validated_request_url(path)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key()}"})
    opener = urllib.request.build_opener(_NoRedirect)
    return opener.open(req, timeout=timeout)


def _probe(open_sessions=None) -> str:
    """Accept only a pinned-version bridge that authenticates with our per-profile key."""
    if open_sessions is None:
        open_sessions = lambda: _request("/sessions")
    try:
        with open_sessions() as response:
            payload = json.load(response)
            matches = isinstance(payload, dict) and payload.get("bridge_version") == BRIDGE_VERSION
            return "ok" if response.status == 200 and matches else "foreign"
    except urllib.error.HTTPError as exc:
        exc.close()
        return "foreign"
    except Exception:
        return "down"


def running_version() -> str | None:
    """Version the bridge on our port reports; None when none runs or it is older than 1.7.0."""
    try:
        with _request("/sessions") as r:
            payload = json.load(r)
            version = payload.get("bridge_version") if isinstance(payload, dict) else None
    except Exception:
        return None
    return version if isinstance(version, str) else None


def is_healthy() -> bool:
    return _probe() == "ok"


def list_models(timeout: float = 15.0) -> list[str] | None:
    try:
        with _request("/models", timeout) as r:
            return [m["id"] for m in json.load(r).get("data", [])]
    except Exception:
        return None


def list_pricing(timeout: float = 15.0) -> dict[str, dict[str, str]] | None:
    """{model id: {prompt, completion, ...}} (USD per token strings) for models the bridge prices."""
    try:
        with _request("/models", timeout) as r:
            return {m["id"]: m["pricing"] for m in json.load(r).get("data", []) if isinstance(m.get("pricing"), dict)}
    except Exception:
        return None


def log_path() -> Path:
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    d = home / "logs"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        d = Path(tempfile.gettempdir())
    return d / "copilot-bridge.log"


def _usage_home(env) -> Path:
    # Mirror Hermes' native data locations when HERMES_HOME isn't set. The install
    # location (including WindowsApps) is not a data directory.
    raw_home = env.get("HERMES_HOME", "").strip()
    if raw_home:
        return Path(os.path.expandvars(raw_home)).expanduser().absolute()
    suffix = env.get("HERMES_DATA_DIR_SUFFIX", "")
    if sys.platform == "win32":
        local = env.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return (base / ("hermes" + suffix)).absolute()
    return Path.home() / (".hermes" + suffix)


def _usage_root(home: Path) -> Path:
    # Keep the lexical profile layout, including symlinked profile directories.
    return home.parent.parent if home.parent.name == "profiles" else home


def usage_path(env=None) -> Path:
    """One absolute write path for the bridge shared by CLI, Desktop and profiles."""
    if env is None:
        env = os.environ
    root = _usage_root(_usage_home(env))
    override = env.get("COPILOT_BRIDGE_USAGE_FILE")
    if override:
        return root / Path(os.path.expandvars(override)).expanduser()
    return root / "logs" / USAGE_FILENAME


def usage_read_paths() -> tuple[Path, ...]:
    primary = usage_path()
    if not os.environ.get("COPILOT_BRIDGE_USAGE_FILE"):
        legacy = _usage_home(os.environ) / "logs" / USAGE_FILENAME
        if legacy != primary:
            return primary, legacy
    return (primary,)


def _log(msg: str) -> None:
    try:
        with open(log_path(), "a", encoding="utf-8") as f:
            f.write(f"[copilot-bridge plugin] {msg}\n")
    except OSError:
        pass


def _clean_path(value: str) -> str:
    """Remove Hermes' packaged (MSIX) tool directories from a PATH value.

    Hermes may run from a packaged layout whose bundled tools (node, npm, gh, git shims) live under
    WindowsApps\\...\\agent-payload. Spawning those from the plugin fails with "Access is denied"
    (package identity), and the Copilot CLI prefers a `gh` found on PATH for authentication, so a
    bridge that inherits them reports itself unauthenticated.
    """
    kept = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue
        lowered = entry.lower().replace("/", "\\")
        if "agent-payload" in lowered or "windowsapps\\nousresearchinc" in lowered:
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def _which(name: str) -> str | None:
    """Resolve node/npm outside Hermes' packaged tool directories (a user-installed Node.js first)."""
    return shutil.which(name, path=_clean_path(os.environ.get("PATH", ""))) or shutil.which(name)


def _child_env(**extra: str) -> dict:
    """Pass only environment needed for Node/npm, auth state, locale and networking."""
    allowed = {
        "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
        "XDG_DATA_HOME", "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
        "HERMES_HOME", "HERMES_DATA_DIR_SUFFIX", "COPILOT_BRIDGE_USAGE_FILE",
        "LANG", "LC_ALL", "LC_CTYPE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NPM_CONFIG_CACHE",
        "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_REGISTRY", "NPM_CONFIG_STRICT_SSL",
    }
    env = {key: value for key, value in os.environ.items() if key in allowed}
    env.update(extra)
    env["PATH"] = _clean_path(env.get("PATH", ""))
    env["COPILOT_BRIDGE_USAGE_FILE"] = str(usage_path(env))
    # The SDK resolves the logged-in identity from its state directory. Do not inherit a Copilot CLI
    # from the launching process, or any provider/API tokens from Hermes itself.
    env.pop("COPILOT_CLI_PATH", None)
    return env


def _hidden(detach: bool = False) -> dict:
    """Popen kwargs so children never open a console window on Windows.

    Hermes may run without a console (desktop app, pythonw); a console child (node, npm.cmd)
    then gets a new visible console - a Windows Terminal window on Windows 11 - unless told not to.
    """
    if sys.platform != "win32":
        return {"start_new_session": True} if detach else {}
    flags = subprocess.CREATE_NO_WINDOW
    if detach:
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP  # survives the parent and ignores its Ctrl+C
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE, also for a GUI or .cmd-shim launched through cmd.exe
    return {"creationflags": flags, "startupinfo": si}


def _runtime_manifest_matches(d: Path) -> bool:
    manifest_path = d / ".install.sha256.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        roots = manifest["files"]
        for relative, expected in roots.items():
            path = d / relative
            if path.is_symlink() or not path.is_file():
                return False
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                return False
        if not manifest.get("complete"):
            return False
    except Exception:
        return False
    actual_files = {
        str(path.relative_to(d))
        for root in (d / "node_modules",)
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    return actual_files == set(roots)


def _write_runtime_manifest(d: Path) -> None:
    files = {}
    for path in (d / "node_modules").rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"symlink in installed bridge runtime: {path}")
        if path.is_file():
            files[str(path.relative_to(d))] = hashlib.sha256(path.read_bytes()).hexdigest()
    payload = {"complete": True, "files": files}
    manifest = d / ".install.sha256.json"
    manifest.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    if os.name != "nt":
        manifest.chmod(0o600)


def _files_match(d: Path) -> bool:
    if _source_dir() is not None:
        return all((d / name).is_file() for name in BRIDGE_FILES)
    for name, expected in BRIDGE_FILE_SHA256.items():
        path = d / name
        if not path.is_file() or path.is_symlink():
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return False
    return True


def _has_deps(d: Path) -> bool:
    if _source_dir() is not None:
        return any(
            (d / "node_modules" / scope / "copilot-sdk" / "package.json").is_file()
            for scope in ("@microsoft", "@github")
        )
    if not _runtime_manifest_matches(d) or not _files_match(d) or d.is_symlink():
        return False
    return any(
        (d / "node_modules" / scope / "copilot-sdk" / "package.json").is_file()
        for scope in ("@microsoft", "@github")
    )


def _runtime_base() -> Path:
    """Durable, per-user home for installed bridges, shared by every Hermes profile and process."""
    if os.environ.get("COPILOT_BRIDGE_RUNTIME_DIR"):
        return Path(os.environ["COPILOT_BRIDGE_RUNTIME_DIR"])
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "hermes-plugin-github-copilot" / "bridge"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "hermes-plugin-github-copilot" / "bridge"


def _source_dir() -> Path | None:
    """A local bridge checkout to install from instead of downloading (development and tests)."""
    src = os.environ.get("COPILOT_BRIDGE_SOURCE")
    return Path(src) if src else None


def bridge_url(name: str = "server.mjs") -> str:
    if name not in BRIDGE_FILES:
        raise ValueError(f"unknown bridge file: {name}")
    return f"https://raw.githubusercontent.com/{BRIDGE_REPO}/{BRIDGE_COMMIT}/{name}"


def _runtime_key() -> str:
    src = _source_dir()
    if src is None:
        return f"v{BRIDGE_VERSION}-{BRIDGE_COMMIT[:12]}"
    digest = hashlib.sha256()
    for name in BRIDGE_FILES:
        digest.update(name.encode() + b"\0" + (src / name).read_bytes() + b"\0")
    return "local-" + digest.hexdigest()[:16]


def _fetch_bridge(dest: Path) -> None:
    """Copy a local source or fetch immutable, SHA-256-verified bridge files."""
    src = _source_dir()
    if src is not None:
        for name in BRIDGE_FILES:
            shutil.copy2(src / name, dest / name)
        return
    for name, expected in BRIDGE_FILE_SHA256.items():
        url = bridge_url(name)
        _log(f"downloading {url}")
        with urllib.request.urlopen(url, timeout=120) as response:
            data = response.read()
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected:
            raise RuntimeError(f"bridge file {name} hash mismatch: expected {expected}, got {actual}")
        (dest / name).write_bytes(data)
    version = json.loads((dest / "package.json").read_text(encoding="utf-8")).get("version")
    if version != BRIDGE_VERSION:
        raise RuntimeError(f"bridge commit {BRIDGE_COMMIT} contains version {version}, expected {BRIDGE_VERSION}")


def _secure_runtime_base(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    if base.is_symlink():
        raise RuntimeError(f"bridge runtime directory may not be a symlink: {base}")
    info = base.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"bridge runtime path is not a directory: {base}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise RuntimeError(f"bridge runtime directory is owned by another user: {base}")
    if os.name != "nt":
        base.chmod(0o700)


def runtime_dir() -> Path:
    """Directory with the pinned bridge and its node_modules, ready to run; installs it on first use.

    Hermes may import the plugin from a per-process snapshot of its directory, so nothing is kept in
    the plugin directory: the bridge lives in a durable per-user directory, one subdirectory per
    bridge version, shared by every Hermes profile and process.
    """
    base = _runtime_base()
    _secure_runtime_base(base)
    target = base / _runtime_key()
    if _has_deps(target):
        # Also prune here, not only after an install: an older bridge that was still running when
        # this version got installed couldn't be removed then, and this runs on every bridge start.
        _prune_runtimes(base, keep=target)
        return target
    with _install_lock:
        if _has_deps(target):
            _prune_runtimes(base, keep=target)
            return target
        npm = _which("npm")
        if not npm:
            raise RuntimeError("npm not found; install Node.js 20.19+ (20.x) or 22.12+ (https://nodejs.org) to use the GitHub Copilot plugin")
        base.mkdir(parents=True, exist_ok=True)
        _remove_stale_staging(base)
        # Install into a private staging directory, then rename it into place: concurrent Hermes
        # processes never see (or run from) a half-installed bridge.
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=base))
        (staging / ".copilot-bridge-staging").write_text(BRIDGE_COMMIT, encoding="ascii")
        try:
            _fetch_bridge(staging)
            _log(f"installing bridge {target.name} dependencies into {target}")
            with open(log_path(), "ab") as log:
                code = subprocess.run([npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund"], cwd=staging,
                                      env=_child_env(), stdin=subprocess.DEVNULL, stdout=log,
                                      stderr=subprocess.STDOUT, **_hidden()).returncode
            if code != 0:
                raise RuntimeError(f"npm ci failed with exit code {code}; see {log_path()}")
            _write_runtime_manifest(staging)
            try:
                os.replace(staging, target)
            except OSError:
                if not _has_deps(target):  # not a concurrent install that got there first
                    raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    _prune_runtimes(base, keep=target)
    return target


def _remove_stale_staging(base: Path, max_age_s: float = 3600) -> None:
    """Staging dirs left by a process that exited mid-install (e.g. a short `hermes` command)."""
    for d in base.glob(".staging-*"):
        try:
            marker = d / ".copilot-bridge-staging"
            if marker.is_file() and time.time() - d.stat().st_mtime > max_age_s:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def _prune_runtimes(base: Path, keep: Path) -> None:
    """Remove only completed staging-trash directories carrying our ownership marker."""
    _remove_stale_staging(base)


def _idle_exit_ms() -> str:
    # A plugin-started bridge is shared by every Hermes process on this port (desktop gateway,
    # `hermes chat`, cron), so it must not die with the process that happened to start it.
    # It exits on its own after this many idle minutes instead (0 = never).
    return str(int(float(os.environ.get("COPILOT_BRIDGE_IDLE_MINUTES", "30")) * 60_000))


def _foreign_error(bind_port: int) -> RuntimeError:
    return RuntimeError(
        f"port {bind_port} is used by another server that doesn't accept this plugin's key; "
        "set COPILOT_BRIDGE_PORT to a free port")


def configured_endpoint() -> tuple[str, int | None]:
    """Snapshot the registered endpoint and whether it is managed by this plugin."""
    external = os.environ.get("COPILOT_BRIDGE_BASE_URL")
    if external:
        return external, None
    bind_port = port()
    return f"http://127.0.0.1:{bind_port}/v1", bind_port


def ensure_image_bridge(endpoint: str, *, api_key: str, managed_port: int | None = None,
                        wait: float = 40.0) -> str:
    """Bootstrap only the supplied loopback endpoint, without proxies or redirects."""
    parsed = urllib.parse.urlsplit(endpoint)
    netloc = {"127.0.0.1": "127.0.0.1", "::1": "[::1]"}.get(parsed.hostname)
    endpoint_port = parsed.port
    if netloc and endpoint_port is not None:
        netloc += f":{endpoint_port}"
    if (parsed.scheme not in ("http", "https") or not netloc or endpoint_port == 0
            or endpoint != f"{parsed.scheme}://{netloc}/v1"):
        raise ValueError("expected a normalized loopback bridge endpoint")
    if managed_port is not None and endpoint != f"http://127.0.0.1:{managed_port}/v1":
        raise ValueError("managed port doesn't match the supplied bridge endpoint")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(endpoint + "/sessions", headers={"Authorization": f"Bearer {api_key}"})

    return _ensure_running(wait, probe=lambda: _probe(lambda: opener.open(request, timeout=2.0)),
                           get_url=lambda: endpoint, is_managed=lambda: managed_port is not None,
                           get_port=lambda: managed_port, get_key=lambda: api_key)


def ensure_running(wait: float = 40.0) -> str:
    """Make sure the bridge answers on base_url(); install and start it if needed. Returns the base URL."""
    return _ensure_running(wait, probe=_probe, get_url=base_url, is_managed=_managed,
                           get_port=port, get_key=api_key)


def _ensure_running(wait, *, probe, get_url, is_managed, get_port, get_key):
    global _proc, _log_handle
    state = probe()
    if state == "ok":
        return get_url()
    if not is_managed():
        raise RuntimeError(f"GitHub Copilot bridge at {get_url()} is not reachable with the configured key")
    if state == "foreign":
        raise _foreign_error(get_port())
    with _lock:
        if probe() != "ok" and (_proc is None or _proc.poll() is not None):
            node = _which("node")
            if not node:
                raise RuntimeError("Node.js not found; install Node.js 20.19+ (20.x) or 22.12+ to use the GitHub Copilot plugin")
            cwd = runtime_dir()
            env = _child_env(PORT=str(get_port()), NO_COLOR="1", IDLE_EXIT_MS=_idle_exit_ms(), BRIDGE_API_KEY=get_key())
            _log_handle = open(log_path(), "ab")
            # server.mjs always binds 127.0.0.1 only; nothing in the environment can widen that.
            _proc = subprocess.Popen([node, "server.mjs"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=_log_handle, stderr=subprocess.STDOUT, **_hidden(detach=True))
            if os.environ.get("COPILOT_BRIDGE_STOP_ON_EXIT"):
                atexit.register(stop)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        state = probe()
        if state == "ok":
            return get_url()
        code = _proc.poll() if _proc is not None else None
        if code == 3 and state == "foreign":
            raise _foreign_error(get_port())
        # Exit code 3 = port taken: a bridge started by another Hermes process won the race; wait for it.
        if code is not None and code != 3:
            raise RuntimeError(f"GitHub Copilot bridge exited with code {code}; see {log_path()}")
        time.sleep(0.25)
    raise RuntimeError(f"GitHub Copilot bridge did not become ready within {wait:.0f}s; see {log_path()}")


def stop() -> None:
    global _proc
    p, _proc = _proc, None
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
