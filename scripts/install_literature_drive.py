#!/usr/bin/env python3
"""Plan/install the separate private Drive transfer LaunchAgent, 2026-11-29.

Inputs: private candidate JSON, adjacent reviewed transport/store sources, and
an installation base separate from the existing Literature store and OAuth dir.
Outputs with --prepare: immutable runtime, private config and preparation receipt;
no LaunchAgent plist or bootstrap. After a separately verified transfer canary,
--apply loads only that same prepared pin/config and writes an install receipt.
With --client-only, plan or prepare a separate cache runtime in a fresh root.
That mode has no schedule, launchctl calls, or activation step.
The candidate may omit release; a supplied release must match the captured code.
OAuth configuration is checked by the transport but never copied or hashed here.
No login, cloud requests, store initialization, removal or loaded-job updates.
The default is a read-only plan. Serves the Drive transfer feature PR.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
import types
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_literature_sync import (
    absolute, check_path, disjoint_roots, launchctl, private_directory,
    private_file, read_file, write_new,
)


LABEL = "org.xmechbay.literature-drive"
SOURCES = ("literature_store.py", "literature_drive_transfer.py")
PYTHON = "/usr/bin/python3"
DEFAULT_INTERVAL = 900
DEFAULT_PUBLISH_LIMIT = 1


def encoded(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def runtime_module(bundle, source_dir):
    """Validate with captured source bytes without creating or importing a pyc."""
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
    runtime = modules["literature_drive_transfer"]
    runtime._captured_store = modules["literature_store"]
    return runtime


def require_private_directory(path, mode=0o700):
    check_path(path, directory=True)
    info = path.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise ValueError("Expected an existing private owned directory")


def parse_config(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate configuration field")
            value[key] = item
        return value
    value = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("Expected a configuration object")
    return value


def make_plan(home, root, config, bundle, runtime, interval=DEFAULT_INTERVAL, publish_limit=None,
              *, receive_limit=None):
    if type(interval) is not int or not 300 <= interval <= 86400:
        raise ValueError("Interval must be between 300 and 86400 seconds")
    if receive_limit is not None:
        if (publish_limit is not None or config.get("role") != "cache" or type(receive_limit) is not int
                or not 1 <= receive_limit <= runtime.MAX_PUBLISH_LIMIT):
            raise ValueError("Receive limit requires a bounded cache job without a publish limit")
        action = ["receive", "--limit", str(receive_limit)]
    else:
        if publish_limit is None:
            publish_limit = DEFAULT_PUBLISH_LIMIT
        if type(publish_limit) is not int or not 1 <= publish_limit <= runtime.MAX_PUBLISH_LIMIT:
            raise ValueError(f"Publish limit must be between 1 and {runtime.MAX_PUBLISH_LIMIT} records")
        action = ["sync", "--publish-limit", str(publish_limit)]
    home, root = absolute(home), absolute(root)
    hashes = {name: hashlib.sha256(bundle[name]).hexdigest() for name in SOURCES}
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    release = root / "releases" / digest
    if "release" in config and config["release"] != str(release):
        raise ValueError("Candidate release differs from the captured source pin")
    config = runtime.validate_config(dict(config, release=str(release)))
    disjoint_roots(root, config["root"])
    disjoint_roots(root, Path(config["rclone_config"]).parent)
    # Issue #55: validation must use the exact store bytes captured with this
    # transport, never a later read/exec from a changing development checkout.
    config = runtime.inspect_inputs(config, verify_runtime=False,
                                    captured_store=runtime._captured_store)
    config_path = root / "config.json"
    config_bytes = encoded(config)
    plist_path = home / "Library" / "LaunchAgents" / (LABEL + ".plist")
    disjoint_roots(plist_path.parent, config["root"])
    args = [PYTHON, "-E", "-s", "-B", str(release / SOURCES[1]),
            "--config", str(config_path), *action]
    plist = {
        "Label": LABEL, "ProgramArguments": args, "RunAtLoad": True,
        "StartInterval": interval, "ProcessType": "Background", "Umask": 0o077,
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(root / "logs" / "stdout.log"),
        "StandardErrorPath": str(root / "logs" / "stderr.log"),
    }
    plan = {"action": "plan", "label": LABEL, "root": str(root),
            "store": config["root"], "role": config["role"], "node": config["node"],
            "config_path": str(config_path), "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
            "release": str(release), "release_sha256": digest, "source_sha256": hashes,
            "plist_path": str(plist_path), "plist": plist,
            "oauth_configuration_copied": False, "cloud_access_performed": False}
    if receive_limit is not None:
        plan["receive_limit"] = receive_limit
    else:
        plan["publish_limit"] = publish_limit
    return plan, config_bytes


def build_plan(config_path, root, home=None, interval=DEFAULT_INTERVAL, source_dir=None, *,
               publish_limit=None, receive_limit=None):
    config_path = absolute(config_path)
    require_private_directory(config_path.parent)
    private_file(config_path)
    if stat.S_IMODE(config_path.lstat().st_mode) != 0o600:
        raise ValueError("Candidate configuration must have mode 0600")
    source_dir = absolute(source_dir or Path(__file__).parent)
    bundle = {name: read_file(source_dir / name) for name in SOURCES}
    runtime = runtime_module(bundle, source_dir)
    config = parse_config(read_file(config_path, 1024 * 1024))
    plan, content = make_plan(home or Path.home(), root, config, bundle, runtime, interval,
                              publish_limit, receive_limit=receive_limit)
    return plan, content, bundle, runtime


def verify_release(plan, bundle):
    release = Path(plan["release"])
    check_path(release, directory=True)
    if not release.exists():
        return False
    require_private_directory(release, 0o500)
    if set(path.name for path in release.iterdir()) != set(SOURCES):
        raise ValueError("Immutable release contains unexpected files or is incomplete")
    for name in SOURCES:
        path = release / name
        info = path.lstat()
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o444
                or read_file(path) != bundle[name]):
            raise ValueError("Immutable release bytes or permissions differ")
    return True


def owned_plist(path, root, max_publish_limit):
    private_file(path)
    if not path.exists():
        return None
    content = read_file(path)
    value = plistlib.loads(content)
    args = value.get("ProgramArguments", [])
    if (value.get("Label") != LABEL or not isinstance(args, list)
            or args[5:7] != ["--config", str(root / "config.json")]
            or args[:4] != [PYTHON, "-E", "-s", "-B"]):
        raise ValueError("Existing LaunchAgent is not owned by this installer")
    # Legacy schedules ended at "sync". Bounded schedules use canonical decimal argv.
    options = args[7:]
    if options != ["sync"] and (len(options) != 3
                               or options[:2] not in (["sync", "--publish-limit"], ["receive", "--limit"])
                               or options[2] not in map(str, range(1, max_publish_limit + 1))):
        raise ValueError("Existing LaunchAgent is not owned by this installer")
    source = Path(args[4])
    if (source.name != SOURCES[1] or source.parent.parent != root / "releases"
            or not re.fullmatch(r"[0-9a-f]{64}", source.parent.name)):
        raise ValueError("Existing LaunchAgent belongs to another installation")
    return content


def replace_backed_up(path, content, backups):
    private_file(path)
    old = read_file(path) if path.exists() else None
    if old == content:
        return
    if old is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = path.with_name(path.name + ".bak-literature-drive-" + stamp)
        write_new(backup, old)
        backups.append(str(backup))
    pending = path.with_name("." + path.name + ".pending-" + uuid.uuid4().hex)
    write_new(pending, content)
    if (path.exists() and read_file(path) != old) or (old is not None and not path.exists()):
        raise RuntimeError("Destination changed during replacement")
    os.replace(str(pending), str(path))
    if read_file(path) != content:
        raise RuntimeError("Installed bytes differ")


def require_absent(result):
    diagnostic = result.stderr + result.stdout
    if result.returncode == 0 or "Could not find service" not in diagnostic or LABEL not in diagnostic:
        raise RuntimeError("Could not establish that the Drive LaunchAgent is unloaded")


def verify_loaded(result, plan):
    expected = (plan["plist_path"], plan["plist"]["ProgramArguments"][4], plan["config_path"], PYTHON)
    if result.returncode or not all(value in result.stdout for value in expected):
        raise RuntimeError("Loaded job does not identify the planned plist, release and config")
    if "receive_limit" in plan:
        lines = [line.strip() for line in result.stdout.splitlines()]
        for field, value in (("program", PYTHON), ("path", plan["plist_path"])):
            prefix = field + " = "
            if [line for line in lines if line.startswith(prefix)] != [prefix + value]:
                raise RuntimeError("Loaded receive-only program or plist differs")
        # Repeated options can override a qualified limit. Require exactly
        # one whole arguments block, including the closing delimiter.
        marker = "arguments = {"
        if lines.count(marker) != 1:
            raise RuntimeError("Missing or ambiguous receive-only arguments")
        start = lines.index(marker) + 1
        expected_block = [*plan["plist"]["ProgramArguments"], "}"]
        if lines[start:start + len(expected_block)] != expected_block:
            raise RuntimeError("Loaded job differs from the receive-only arguments")


def preparation_binding(plan):
    return {**{key: plan[key] for key in ("label", "release", "release_sha256", "source_sha256",
                                        "config_path", "config_sha256", "plist_path")},
            "planned_plist_sha256": hashlib.sha256(plistlib.dumps(plan["plist"], sort_keys=True)).hexdigest()}


def require_prepared(plan, config_bytes, old_config, release_exists):
    path = Path(plan["root"]) / "preparation.json"
    private_file(path)
    if not path.exists() or old_config != config_bytes or not release_exists:
        raise RuntimeError("Prepare the exact runtime and configuration before activation")
    receipt = parse_config(read_file(path, 65536))
    if (receipt.get("action") != "prepared" or receipt.get("loaded") is not False
            or any(receipt.get(key) != value for key, value in preparation_binding(plan).items())):
        raise RuntimeError("Prepared installation differs from this activation plan")


def client_runtime(candidate, root, home, prepare=False):
    """Prepare a cache client pin without editing any installed job or config."""
    root, home = absolute(root), absolute(home)
    if home not in root.parents or os.path.lexists(str(root)):
        raise ValueError("Client requires a fresh private root below home")
    disjoint_roots(root, home / "Library" / "LaunchAgents")
    require_private_directory(root.parent)
    plan, content, bundle, runtime = build_plan(candidate, root, home, receive_limit=1)
    result = {key: plan[key] for key in ("root", "config_path", "config_sha256", "release",
                                         "source_sha256", "cloud_access_performed",
                                         "oauth_configuration_copied")}
    result.update(action="plan-client", schedule_changed=False)
    if prepare:
        root.mkdir(mode=0o700)
        private_directory(root)
        private_directory(root / "releases")
        release = Path(plan["release"])
        release.mkdir(mode=0o700)
        for name in SOURCES:
            write_new(release / name, bundle[name], 0o444)
        release.chmod(0o500)
        verify_release(plan, bundle)
        config = Path(plan["config_path"])
        write_new(config, content)
        runtime.inspect_config(config, verify_runtime=True)
        result.update(action="prepared-client")
        write_new(root / "client.json", encoded(result))
    return result


def install(plan, config_bytes, bundle, runtime, uid, prepare=False):
    if uid != os.getuid():
        raise ValueError("Installation UID differs from the current user")
    config = parse_config(config_bytes)
    home = Path(plan["plist_path"]).parents[2]
    checked, content = make_plan(home, plan["root"], config, bundle, runtime,
                                 plan["plist"]["StartInterval"], plan.get("publish_limit"),
                                 receive_limit=plan.get("receive_limit"))
    if checked != plan or content != config_bytes:
        raise ValueError("Installation plan differs from its captured inputs")
    root = Path(plan["root"])
    config_path, release, plist_path = map(Path, (plan["config_path"], plan["release"], plan["plist_path"]))
    for directory in (root, root / "releases", root / "logs"):
        check_path(directory, directory=True)
        if directory.exists():
            require_private_directory(directory)
    check_path(plist_path.parent, directory=True)
    old_plist = owned_plist(plist_path, root, runtime.MAX_PUBLISH_LIMIT)
    private_file(config_path)
    for path in (root / "preparation.json", root / "installation.json",
                 root / "logs" / "stdout.log", root / "logs" / "stderr.log"):
        private_file(path)
    old_config = read_file(config_path) if config_path.exists() else None
    plist_bytes = plistlib.dumps(plan["plist"], sort_keys=True)
    release_exists = verify_release(plan, bundle)
    domain, target = "gui/" + str(uid), "gui/" + str(uid) + "/" + LABEL
    launchctl("print", domain)
    loaded = launchctl("print", target, required=False)
    if loaded.returncode == 0:
        if prepare:
            raise RuntimeError("Preparation requires an explicitly unloaded Drive job")
        if old_plist != plist_bytes or old_config != config_bytes or not release_exists:
            raise RuntimeError("Loaded job differs; stop its schedule explicitly before updating")
        verify_loaded(loaded, plan)
        return {"action": "unchanged", "loaded": True,
                **{key: plan[key] for key in ("label", "release", "config_path")}}
    require_absent(loaded)
    if prepare and old_plist is not None:
        # A lingering RunAtLoad plist could start on the next login while the
        # canary is still pending. Never claim preparation disabled a schedule.
        raise RuntimeError("Retire the existing owned schedule file explicitly before preparation")
    if not prepare:
        require_prepared(plan, config_bytes, old_config, release_exists)
    for directory in (root, root / "releases", root / "logs"):
        private_directory(directory)
    if not release_exists:
        release.mkdir(mode=0o700)
        for name in SOURCES:
            write_new(release / name, bundle[name], 0o444)
        release.chmod(0o500)
        verify_release(plan, bundle)
    backups = []
    replace_backed_up(config_path, config_bytes, backups)
    for name in ("stdout.log", "stderr.log"):
        path = root / "logs" / name
        if not path.exists():
            write_new(path, b"")
    # Revalidate mutable credential metadata/binding immediately before launch.
    # This performs no authentication, token hash, token copy, or cloud request.
    runtime.inspect_config(config_path, verify_runtime=True)
    if prepare:
        receipt = {"action": "prepared", "loaded": False,
                   "prepared_at": datetime.now(timezone.utc).isoformat(),
                   **preparation_binding(plan), "backups": list(backups),
                   "oauth_configuration_copied": False, "cloud_access_performed": False}
        replace_backed_up(root / "preparation.json", encoded(receipt), [])
        return receipt
    plist_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    replace_backed_up(plist_path, plist_bytes, backups)
    launchctl("bootstrap", domain, str(plist_path))
    verify_loaded(launchctl("print", target), plan)
    receipt = {"action": "installed", "loaded": True,
               "installed_at": datetime.now(timezone.utc).isoformat(),
               **{key: plan[key] for key in ("label", "release", "release_sha256",
                                              "config_path", "config_sha256", "plist_path")},
               "backups": list(backups), "oauth_configuration_copied": False}
    replace_backed_up(root / "installation.json", encoded(receipt), [])
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--interval", type=int)
    parser.add_argument("--client-only", action="store_true",
                        help="plan or prepare a cache runtime in a fresh --root without touching launchd")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish-limit", type=int,
                      help="maximum record updates per scheduled sync (default: 1)")
    mode.add_argument("--receive-limit", type=int,
                      help="cache only: import up to this many updates without publishing")
    phase = parser.add_mutually_exclusive_group()
    phase.add_argument("--prepare", action="store_true", help="write pinned runtime/config without creating or loading a schedule")
    phase.add_argument("--apply", action="store_true", help="activate the matching prepared runtime/config after the single-record canary")
    args = parser.parse_args(argv)
    if args.client_only and (not args.root or args.apply or args.interval is not None
                             or args.publish_limit is not None or args.receive_limit is not None):
        parser.error("Client mode requires --root and refuses scheduling or activation options")
    if (args.prepare or args.apply) and (sys.platform != "darwin" or os.getuid() == 0):
        parser.error("Mutation requires a non-root macOS GUI login user")
    home = Path.home()
    root = args.root or home / ".local/share/xmechbay/literature-drive"
    try:
        if args.client_only:
            result = client_runtime(args.config, root, home, prepare=args.prepare)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        interval = DEFAULT_INTERVAL if args.interval is None else args.interval
        plan, content, bundle, runtime = build_plan(args.config, root, home, interval,
                                                    publish_limit=args.publish_limit, receive_limit=args.receive_limit)
        result = (install(plan, content, bundle, runtime, os.getuid(), prepare=args.prepare)
                  if args.prepare or args.apply else plan)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except Exception:
        # Provider/parser errors can contain credential contents or local paths.
        # Never print their raw text, captured process output, or traceback.
        print("literature-drive installation refused or failed; inspect the private setup locally", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
