#!/usr/bin/env python3
"""Plan or install a private macOS literature-sync LaunchAgent, 2026-11-29.

Inputs: private sync JSON, the adjacent sync/store sources, installation root.
Outputs: an immutable release, backed-up private config/plist, and loaded-job
verification. Shared-publication-store feature; Python 3.9+, standard library.
The default only plans. --apply initializes the store and loads one owned job.
No data, releases, backups or jobs are deleted; loaded updates are refused.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import types
import unicodedata
import uuid


LABEL = "org.xmechbay.literature-sync"
SOURCES = ("literature_store.py", "literature_sync.py")
PYTHON = "/usr/bin/python3"
DEFAULT_INTERVAL = 900


def absolute(path):
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def check_path(path, directory=False):
    """Reject links and non-directory ancestors without following them."""
    for parent in reversed(path.parents):
        if parent.exists() or parent.is_symlink():
            if not stat.S_ISDIR(parent.lstat().st_mode):
                raise ValueError("Path has a symlink or non-directory ancestor")
    if path.exists() or path.is_symlink():
        info = path.lstat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected(info.st_mode) or (not directory and info.st_nlink != 1):
            raise ValueError("Expected an ordinary directory or unlinked regular file")


def directory_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Expected a real directory when checking root identity")
    return info.st_dev, info.st_ino


def disjoint_roots(root, data_root):
    """Issue #43: installation artifacts must never share the data hierarchy."""
    root, data_root = absolute(root), absolute(data_root)
    for path in (root, data_root):
        check_path(path, directory=True)
    # Conservatively treat case and Unicode spellings as aliases even before
    # creation, including on case-sensitive filesystems. Compare components,
    # so similarly prefixed but disjoint sibling names remain valid.
    def folded(path):
        return tuple(unicodedata.normalize("NFD", part.casefold()) for part in path.parts)
    def overlaps(left, right):
        return left[:len(right)] == right or right[:len(left)] == left
    left, right = folded(root), folded(data_root)
    if overlaps(left, right):
        raise ValueError("Installation and data roots must be disjoint")
    # Existing aliases can have unrelated spellings (for example, a volume
    # alias). Compare the relative suffixes beneath every matching real parent
    # too: both requested roots may still be nonexistent below aliased parents.
    def ancestor_bindings(path):
        bindings = []
        for ancestor in (path,) + tuple(path.parents):
            identity = directory_identity(ancestor)
            if identity is not None:
                bindings.append((identity, folded(path.relative_to(ancestor))))
        return bindings
    left_bindings, right_bindings = ancestor_bindings(root), ancestor_bindings(data_root)
    for left_id, left_suffix in left_bindings:
        for right_id, right_suffix in right_bindings:
            if left_id == right_id and overlaps(left_suffix, right_suffix):
                raise ValueError("Installation and data roots must be disjoint (filesystem identity overlap)")
    return root, data_root


def read_file(path, limit=8 * 1024 * 1024):
    check_path(path)
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("Expected an unlinked regular file")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        current = path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if len(data) > limit or any(getattr(before, k) != getattr(after, k) for k in fields):
        raise ValueError("File is oversized or changed during read")
    if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
        raise ValueError("File was replaced during read")
    return data


def runtime_modules(bundle, source_dir):
    """Load the exact captured bytes, never a stale pyc or a second source read."""
    previous = {name[:-3]: sys.modules.get(name[:-3]) for name in SOURCES}
    modules = {}
    try:
        for filename in SOURCES:
            name = filename[:-3]
            module = types.ModuleType(name)
            module.__file__ = str(source_dir / filename)
            sys.modules[name] = module
            exec(compile(bundle[filename], module.__file__, "exec"), module.__dict__)
            modules[name] = module
    finally:
        for name, old in previous.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
    return modules["literature_sync"], modules["literature_store"]


def make_plan(home, root, config, bundle, interval=DEFAULT_INTERVAL):
    if type(interval) is not int or not 300 <= interval <= 86400:
        raise ValueError("Interval must be between 300 and 86400 seconds")
    home = absolute(home)
    root, data_root = disjoint_roots(root, config["root"])
    config = dict(config, root=str(data_root))
    hashes = {name: hashlib.sha256(bundle[name]).hexdigest() for name in SOURCES}
    release_hash = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    release = root / "releases" / release_hash
    config_path = root / "config.json"
    config_bytes = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode()
    plist_path = home / "Library" / "LaunchAgents" / (LABEL + ".plist")
    arguments = [PYTHON, "-B", str(release / "literature_sync.py"), "--config", str(config_path), "sync"]
    plist = {
        "Label": LABEL, "ProgramArguments": arguments, "RunAtLoad": True,
        "StartInterval": interval, "ProcessType": "Background", "Umask": 0o077,
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(root / "logs" / "stdout.log"),
        "StandardErrorPath": str(root / "logs" / "stderr.log"),
    }
    plan = {
        "action": "plan", "label": LABEL, "root": str(root),
        "store": config["root"], "role": config["role"],
        "config_path": str(config_path), "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "release": str(release), "release_sha256": release_hash, "source_sha256": hashes,
        "plist_path": str(plist_path), "plist": plist,
    }
    return plan, config_bytes


def build_plan(config_path, root, home=None, interval=DEFAULT_INTERVAL, source_dir=None):
    home = absolute(home or Path.home())
    source_dir = absolute(source_dir or Path(__file__).parent)
    bundle = {name: read_file(source_dir / name) for name in SOURCES}
    sync, store = runtime_modules(bundle, source_dir)
    config = sync.validate_config(json.loads(read_file(absolute(config_path), 1024 * 1024)))
    plan, config_bytes = make_plan(home, root, config, bundle, interval)
    return plan, config_bytes, bundle, store.Store


def private_directory(path):
    check_path(path, directory=True)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Existing private directory must be owned by this user with mode 0700")


def private_file(path):
    check_path(path)
    if path.exists():
        info = path.lstat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Existing private file must be owned by this user and owner-only")


def write_new(path, content, mode=0o600):
    check_path(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    if read_file(path) != content:
        raise RuntimeError("Written file did not match the planned bytes")


def replace_backed_up(path, content, backups):
    private_file(path)
    old = read_file(path) if path.exists() else None
    if old == content:
        return
    if old is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = path.with_name(path.name + ".bak-literature-sync-" + stamp)
        write_new(backup, old)
        backups.append(str(backup))
    pending = path.with_name("." + path.name + ".pending-" + uuid.uuid4().hex)
    write_new(pending, content)
    # Failed staging is retained for inspection; no backup or data cleanup.
    if (path.exists() and read_file(path) != old) or (old is not None and not path.exists()):
        raise RuntimeError("Destination changed while preparing its replacement")
    os.replace(str(pending), str(path))
    if read_file(path) != content:
        raise RuntimeError("Installed file did not match the plan")


def verify_release(plan, bundle):
    release = Path(plan["release"])
    check_path(release, directory=True)
    if not release.exists():
        return False
    if set(p.name for p in release.iterdir()) != set(SOURCES):
        raise ValueError("Existing immutable release is incomplete or contains unexpected files")
    info = release.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o500:
        raise ValueError("Immutable release directory must have mode 0500")
    for name in SOURCES:
        path = release / name
        info = path.lstat()
        if (read_file(path) != bundle[name] or stat.S_IMODE(info.st_mode) != 0o444
                or info.st_uid != os.getuid()):
            raise ValueError("Immutable release bytes or permissions differ")
    return True


def owned_plist(path, root):
    private_file(path)
    if not path.exists():
        return None
    content = read_file(path)
    value = plistlib.loads(content)
    args = value.get("ProgramArguments", [])
    if value.get("Label") != LABEL or len(args) != 6 or args[:2] != [PYTHON, "-B"]:
        raise ValueError("Existing LaunchAgent is not owned by this installer")
    script = Path(args[2])
    if (script.parent.parent != root / "releases" or script.name != "literature_sync.py"
            or args[3:] != ["--config", str(root / "config.json"), "sync"]):
        raise ValueError("Existing LaunchAgent belongs to another installation")
    return content


def launchctl(*arguments, required=True):
    result = subprocess.run(["/bin/launchctl", *arguments], capture_output=True,
                            text=True, timeout=20, check=False)
    if required and result.returncode:
        raise RuntimeError("launchctl " + arguments[0] + " failed (exit " + str(result.returncode) + ")")
    return result


def verify_loaded(result, plan):
    # Do not expose launchctl's environment or raw diagnostic text.
    expected = (plan["plist_path"], plan["plist"]["ProgramArguments"][2], plan["config_path"], PYTHON)
    if result.returncode or not all(value in result.stdout for value in expected):
        raise RuntimeError("Loaded job does not identify the planned plist, release and config")


def require_absent(result):
    # Other print failures (including permission/transport errors) do not prove
    # absence, and must never permit a configuration change beneath a live job.
    diagnostic = result.stderr + result.stdout
    if result.returncode == 0 or "Could not find service" not in diagnostic or LABEL not in diagnostic:
        raise RuntimeError("Could not establish that the LaunchAgent is unloaded")


def install(plan, config_bytes, bundle, store_class, uid):
    root, _ = disjoint_roots(plan["root"], plan["store"])
    plist_path = Path(plan["plist_path"])
    config_path, release = Path(plan["config_path"]), Path(plan["release"])
    for directory in (root, root / "releases", root / "logs", Path(plan["store"])):
        check_path(directory, directory=True)
        if directory.exists():
            info = directory.lstat()
            if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("Existing private directories must have mode 0700 and the current owner")
    check_path(plist_path.parent, directory=True)
    old_plist = owned_plist(plist_path, root)
    private_file(config_path)
    for path in (root / "installation.json", root / "logs" / "stdout.log", root / "logs" / "stderr.log"):
        private_file(path)
    old_config = read_file(config_path) if config_path.exists() else None
    plist_bytes = plistlib.dumps(plan["plist"], sort_keys=True)
    release_exists = verify_release(plan, bundle)
    domain, target = "gui/" + str(uid), "gui/" + str(uid) + "/" + LABEL
    launchctl("print", domain)
    loaded = launchctl("print", target, required=False)
    if loaded.returncode == 0:
        if old_plist != plist_bytes or old_config != config_bytes or not release_exists:
            raise RuntimeError("Loaded job differs; stop its schedule explicitly before changing this installation")
        verify_loaded(loaded, plan)
        return {"action": "unchanged", "loaded": True, **{k: plan[k] for k in ("label", "release", "config_path")}}
    require_absent(loaded)
    # Store.init is the only creator of the data root/layout.
    store_class(plan["store"]).init()
    for directory in (root, root / "releases", root / "logs"):
        private_directory(directory)
    if not release_exists:
        release.mkdir(mode=0o700)
        for name in SOURCES:
            write_new(release / name, bundle[name], 0o444)
        release.chmod(0o500)
        verify_release(plan, bundle)
    plist_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    backups = []
    replace_backed_up(config_path, config_bytes, backups)
    replace_backed_up(plist_path, plist_bytes, backups)
    for name in ("stdout.log", "stderr.log"):
        path = root / "logs" / name
        private_file(path)
        if not path.exists():
            write_new(path, b"")
    launchctl("bootstrap", domain, str(plist_path))
    verify_loaded(launchctl("print", target), plan)
    receipt = {"action": "installed", "loaded": True, "installed_at": datetime.now(timezone.utc).isoformat(),
               "release": plan["release"], "release_sha256": plan["release_sha256"],
               "config_path": plan["config_path"], "config_sha256": plan["config_sha256"],
               "plist_path": plan["plist_path"], "label": LABEL, "backups": list(backups)}
    replace_backed_up(root / "installation.json", (json.dumps(receipt, indent=2) + "\n").encode(), [])
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="existing private sync configuration")
    parser.add_argument("--root", type=Path, help="installation base, separate from the configured data root")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="seconds between runs (default 900)")
    parser.add_argument("--apply", action="store_true", help="initialize the store, install files and bootstrap the job")
    args = parser.parse_args(argv)
    if args.apply and (sys.platform != "darwin" or os.getuid() == 0):
        parser.error("Apply requires a non-root macOS GUI login user")
    home = Path.home()
    root = absolute(args.root or home / ".local" / "share" / "xmechbay" / "literature-sync")
    try:
        plan, config_bytes, bundle, store_class = build_plan(args.config, root, home, args.interval)
        result = install(plan, config_bytes, bundle, store_class, os.getuid()) if args.apply else plan
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, plistlib.InvalidFileException) as error:
        print("literature-sync installation failed: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
