#!/usr/bin/env python3
"""Prepare and activate a pinned literature command and explicit context hooks.

Inputs: private candidate binding, reviewed adjacent workflow and text assets.
Outputs: immutable release/binding, explicit skill copies and managed blocks,
adjacent backups and private rollback receipts. Workflow feature, 2026-11-30.
Default is read-only. Prepare never changes discovery/launchers; apply requires
the same preparation after an externally verified canary. No cloud requests,
credential copies, service changes, source discovery, or automatic downloads.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import types
import unicodedata
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_literature_sync import (
    absolute, check_path, disjoint_roots, private_directory, read_file, write_new,
)


FILES = ("literature_workflow.py", "shared-literature.SKILL.md",
         "literature-workflow-context.md", "artifact-provenance.md")
BINDING_FIELDS = {"schema_version", "drive_config", "drive_config_sha256",
                  "drive_release", "drive_source_sha256"}
BEGIN = b"<!-- xmechbay:shared-literature:begin -->"
END = b"<!-- xmechbay:shared-literature:end -->"
COMMON_BEGIN = b"<!-- common-agreements:begin -->"
COMMON_END = b"<!-- common-agreements:end -->"
PYTHON = "/usr/bin/python3"


def encoded(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def digest(content):
    return hashlib.sha256(content).hexdigest()


def parse(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate configuration field")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    return value


def owned_directory(path, private=False):
    check_path(path, directory=True)
    if path.exists():
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.getuid() or mode & 0o022 or (private and mode != 0o700):
            raise ValueError("Directory ownership or mode differs")


def snapshot(path, private=False):
    check_path(path)
    if not path.exists():
        return None, None
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid != os.getuid() or mode & 0o022 or (private and mode != 0o600):
        raise ValueError("File ownership or mode differs")
    raw = read_file(path)
    return {"sha256": digest(raw), "mode": mode}, raw


def key(path):
    return tuple(unicodedata.normalize("NFD", part.casefold()) for part in path.parts)


def within(path, parent):
    left, right = key(path), key(parent)
    return left[:len(right)] == right


def selected_path(value, home):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ValueError("Targets must be explicit absolute paths")
    path = absolute(value)
    if str(path) != value or path == home or not within(path, home):
        raise ValueError("Target must be a normalized path inside the selected home")
    return path


def managed_context(original, payload):
    original.decode("utf-8")
    payload.decode("utf-8")
    if any(marker in payload for marker in (BEGIN, END, COMMON_BEGIN, COMMON_END)):
        raise ValueError("Managed payload must not contain boundary markers")
    common = None
    if COMMON_BEGIN in original or COMMON_END in original:
        if original.count(COMMON_BEGIN) != 1 or original.count(COMMON_END) != 1:
            raise ValueError("Ambiguous common-agreements block")
        common = (original.index(COMMON_BEGIN), original.index(COMMON_END) + len(COMMON_END))
        if common[0] >= common[1] - len(COMMON_END):
            raise ValueError("Malformed common-agreements block")
    block = BEGIN + b"\n" + payload.strip(b"\n") + b"\n" + END
    if BEGIN in original or END in original:
        if original.count(BEGIN) != 1 or original.count(END) != 1:
            raise ValueError("Ambiguous managed context block")
        start, stop = original.index(BEGIN), original.index(END) + len(END)
        if start >= stop - len(END):
            raise ValueError("Malformed managed context block")
        if common and start < common[1] and stop > common[0]:
            raise ValueError("Managed context must remain outside common agreements")
        return original[:start] + block + original[stop:]
    separator = b"\n" if original.endswith(b"\n") else b"\n\n"
    return original + separator + block + b"\n"


def captured_module(bundle, source_dir):
    module = types.ModuleType("captured_literature_workflow")
    module.__file__ = str(source_dir / FILES[0])
    exec(compile(bundle[FILES[0]], module.__file__, "exec"), module.__dict__)
    return module


def installed_receipt(root):
    path = root / "installation.json"
    _, raw = snapshot(path, private=True)
    if raw is None:
        return None
    value = parse(raw)
    if value.get("action") != "installed" or value.get("root") != str(root):
        raise ValueError("Unexpected installation receipt")
    if not isinstance(value.get("targets"), dict):
        raise ValueError("Incomplete installation receipt")
    return value


def make_plan(home, root, candidate, bundle, runtime):
    home, root = absolute(home), absolute(root)
    if not within(root, home) or root == home or set(bundle) != set(FILES):
        raise ValueError("Invalid installation root or captured bundle")
    if set(candidate) - {"hold_publication"} != BINDING_FIELDS | {"context_files", "skill_directories"}:
        raise ValueError("Unexpected candidate fields")
    binding = {name: candidate[name] for name in BINDING_FIELDS}
    binding, drive, _, _ = runtime.inspect_inputs(binding)
    held = candidate.get("hold_publication", False)
    if type(held) is not bool or (held and drive["role"] != "cache"):
        raise ValueError("A publication hold requires a Boolean and a cache")
    for forbidden in (drive["root"], Path(binding["drive_config"]).parent,
                      Path(drive["rclone_config"]).parent):
        disjoint_roots(root, forbidden)
    for directory in (root, root / "releases", root / "bindings", root / "receipts", root / "previews"):
        owned_directory(directory, private=True)
    owned_directory(home)
    context, skills = [], []
    for name, destinations, maximum in (("context_files", context, 32), ("skill_directories", skills, 16)):
        values = candidate[name]
        if not isinstance(values, list) or not values or len(values) > maximum:
            raise ValueError("Explicit nonempty bounded target lists are required")
        destinations.extend(selected_path(value, home) for value in values)
    if any(path.name not in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "SKILL.md") for path in context):
        raise ValueError("Context targets must be existing instruction or skill files")
    if any(path.name != "shared-literature" for path in skills):
        raise ValueError("Skill destinations must name shared-literature explicitly")
    # Issue #66: preparation would otherwise create runtime state inside the
    # selected skill, making its later exact-content activation fail.
    for directory in skills:
        disjoint_roots(root, directory)
    launcher = home / ".local" / "bin" / "literature"
    hashes = {name: digest(bundle[name]) for name in FILES}
    release_hash = digest(json.dumps(hashes, sort_keys=True).encode())
    release = root / "releases" / release_hash
    config_bytes = encoded(binding)
    config_path = root / "bindings" / (digest(config_bytes) + ".json")
    launch = ("#!/bin/sh\n# XMechBay managed literature workflow; immutable reviewed release.\n"
              "umask 077\nexec /usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin "
              + PYTHON + " -E -s -B " + shlex.quote(str(release / FILES[0]))
              + (" --hold-publication" if held else "")
              + " --config " + shlex.quote(str(config_path)) + ' "$@"\n').encode()
    preview = root / "previews" / (digest(launch) + ".sh")
    payload = bundle[FILES[2]]
    for token, value in ((b"{{launcher}}", str(launcher)),
                         (b"{{skill_path}}", str(skills[0] / "SKILL.md"))):
        if token not in payload:
            raise ValueError("Context template lacks a required path placeholder")
        payload = payload.replace(token, value.encode())
    if b"{{" in payload or b"}}" in payload:
        raise ValueError("Unknown context placeholder")
    receipt = installed_receipt(root)
    if receipt and receipt.get("hold_publication") and "hold_publication" not in candidate:
        raise ValueError("Update must explicitly retain or release the publication hold")
    prior = receipt["targets"] if receipt else {}
    retained_backups = receipt.get("backup_states", {}) if receipt else {}
    if not isinstance(retained_backups, dict):
        raise ValueError("Malformed backup ownership record")

    def backup_names(directory):
        names = set()
        for filename, state in retained_backups.items():
            path = Path(filename)
            if path.parent == directory:
                if snapshot(path)[0] != state:
                    raise ValueError("Retained backup differs from its recorded bytes")
                names.add(path.name)
        return names

    outputs = {launcher: (launch, 0o700, "launcher")}
    for directory in skills:
        owned_directory(directory.parent)
        if not directory.parent.exists():
            raise ValueError("Skill discovery parent must already exist")
        owned_directory(directory)
        if directory.exists():
            if {item.name for item in directory.iterdir()} != {"SKILL.md", "references"} | backup_names(directory):
                raise ValueError("Existing skill has unexpected content")
            references = directory / "references"
            owned_directory(references)
            if {item.name for item in references.iterdir()} != {"artifact-provenance.md"} | backup_names(references):
                raise ValueError("Existing skill references have unexpected content")
        outputs[directory / "SKILL.md"] = (bundle[FILES[1]], 0o444, "skill")
        outputs[directory / "references" / "artifact-provenance.md"] = (bundle[FILES[3]], 0o444, "skill")
    for path in context:
        before, raw = snapshot(path)
        if raw is None or before["mode"] not in (0o600, 0o644):
            raise ValueError("Context targets must be ordinary existing text files")
        outputs[path] = (managed_context(raw, payload), before["mode"], "context")
    requested = [launcher] + context + [path / "SKILL.md" for path in skills] + [path / "references" / "artifact-provenance.md" for path in skills]
    if len({key(path) for path in requested}) != len(requested):
        raise ValueError("Duplicate or overlapping target paths")
    targets = {}
    for path, (content, mode, kind) in outputs.items():
        owned_directory(path.parent)
        for forbidden in (root, Path(drive["root"]), Path(binding["drive_config"]).parent,
                          Path(drive["rclone_config"]).parent):
            if within(path, forbidden):
                raise ValueError("Context or discovery output overlaps protected state")
        before, raw = snapshot(path)
        if kind != "context" and raw is not None and raw != content:
            expected = prior.get(str(path))
            if not isinstance(expected, dict) or before != expected:
                raise ValueError("Existing launcher or skill is not owned by this installer")
        targets[str(path)] = {"before": before, "after": {"sha256": digest(content), "mode": mode}, "kind": kind}
    plan = {"action": "plan", "home": str(home), "root": str(root),
            "release": str(release), "release_sha256": release_hash, "source_sha256": hashes,
            "config_path": str(config_path), "config_sha256": digest(config_bytes),
            "launcher": str(launcher), "preview_launcher": str(preview),
            "preview_sha256": digest(launch), "targets": targets,
            "hold_publication": held,
            "cloud_access_performed": False, "credentials_copied": False,
            "external_canary_required": True}
    return plan, config_bytes, outputs


def build_plan(candidate_path, root, home=None, source_dir=None):
    candidate_path = absolute(candidate_path)
    owned_directory(candidate_path.parent, private=True)
    _, raw = snapshot(candidate_path, private=True)
    if raw is None:
        raise ValueError("Candidate is missing")
    source_dir = absolute(source_dir or Path(__file__).parent)
    repo = source_dir.parent
    bundle = {FILES[0]: read_file(source_dir / FILES[0]),
              FILES[1]: read_file(repo / ".agents/skills/shared-literature/SKILL.md"),
              FILES[2]: read_file(repo / "docs" / FILES[2]),
              FILES[3]: read_file(repo / ".agents/skills/shared-literature/references" / FILES[3])}
    runtime = captured_module(bundle, source_dir)
    candidate = parse(raw)
    plan, config, outputs = make_plan(home or Path.home(), root, candidate, bundle, runtime)
    return plan, {"candidate": candidate, "bundle": bundle, "config": config, "outputs": outputs}, runtime


def verify_release(plan, bundle):
    release = Path(plan["release"])
    check_path(release, directory=True)
    if not release.exists():
        return False
    info = release.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o500:
        raise ValueError("Immutable release directory differs")
    if {path.name for path in release.iterdir()} != set(FILES):
        raise ValueError("Immutable release file set differs")
    for name, raw in bundle.items():
        path = release / name
        state, found = snapshot(path)
        if state != {"sha256": digest(raw), "mode": 0o444} or found != raw:
            raise ValueError("Immutable release differs from captured bytes")
    return True


def atomic_replace(path, content, mode, expected):
    current, _ = snapshot(path)
    if current != expected:
        raise RuntimeError("Destination changed since planning")
    pending = path.with_name("." + path.name + ".pending-" + uuid.uuid4().hex)
    write_new(pending, content, mode)
    current, _ = snapshot(path)
    if current != expected:
        raise RuntimeError("Destination changed before replacement")
    os.replace(str(pending), str(path))
    if snapshot(path)[0] != {"sha256": digest(content), "mode": mode}:
        raise RuntimeError("Written artifact differs")


def backup(path, expected, backups):
    current, raw = snapshot(path)
    if current != expected:
        raise RuntimeError("Destination changed before backup")
    if raw is None:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = path.with_name(path.name + ".bak-literature-workflow-" + stamp)
    write_new(destination, raw, expected["mode"])
    backups[str(path)] = str(destination)


def save_receipt(path, value):
    before, raw = snapshot(path, private=True)
    content = encoded(value)
    if raw == content:
        return
    if before is not None:
        backup(path, before, {})
    atomic_replace(path, content, 0o600, before)


def binding_of(plan):
    return {name: plan[name] for name in ("root", "release", "release_sha256", "source_sha256",
                                        "config_path", "config_sha256", "launcher", "preview_launcher",
                                        "preview_sha256", "targets", "hold_publication")}


def install(plan, package, runtime, prepare=False):
    checked, config, outputs = make_plan(plan["home"], plan["root"], package["candidate"], package["bundle"], runtime)
    if checked != plan or config != package["config"] or outputs != package["outputs"]:
        raise RuntimeError("Plan differs from captured inputs or current targets")
    root, release, config_path = Path(plan["root"]), Path(plan["release"]), Path(plan["config_path"])
    release_exists = verify_release(plan, package["bundle"])
    config_state, old_config = snapshot(config_path, private=True)
    if old_config is not None and old_config != config:
        raise ValueError("Immutable binding bytes differ")
    preview = Path(plan["preview_launcher"])
    launcher_bytes = outputs[Path(plan["launcher"])][0]
    preview_state, old_preview = snapshot(preview)
    if old_preview is not None and (old_preview != launcher_bytes
                                   or preview_state != {"sha256": plan["preview_sha256"], "mode": 0o700}):
        raise ValueError("Immutable preview launcher bytes or mode differ")
    active = installed_receipt(root)
    expected_targets = {path: value["after"] for path, value in plan["targets"].items()}
    if not prepare and active and all(active.get(name) == plan[name] for name in
                                    ("release", "config_path", "config_sha256", "source_sha256")):
        if active["targets"] == expected_targets and all(value["before"] == value["after"] for value in plan["targets"].values()):
            if not release_exists or old_config != config or old_preview != launcher_bytes:
                raise ValueError("Active installation is incomplete")
            return {"action": "unchanged", "root": str(root), "release": str(release), "launcher": plan["launcher"]}
    if not prepare:
        _, raw = snapshot(root / "preparation.json", private=True)
        prepared = parse(raw) if raw is not None else {}
        if (not release_exists or old_config != config or old_preview != launcher_bytes
                or prepared.get("action") != "prepared"
                or prepared.get("binding") != binding_of(plan)):
            raise RuntimeError("Prepare this exact source, binding and target plan before activation")
    for directory in (root, root / "releases", root / "bindings", root / "receipts", root / "previews"):
        private_directory(directory)
    if not release_exists:
        release.mkdir(mode=0o700)
        for name, raw in package["bundle"].items():
            write_new(release / name, raw, 0o444)
        release.chmod(0o500)
        verify_release(plan, package["bundle"])
    if config_state is None:
        write_new(config_path, config)
    if preview_state is None:
        write_new(preview, launcher_bytes, 0o700)
    runtime.inspect_config(config_path)
    if prepare:
        receipt = {"action": "prepared", "prepared_at": datetime.now(timezone.utc).isoformat(),
                   "preview_launcher": str(preview), "preview_sha256": plan["preview_sha256"],
                   "binding": binding_of(plan), "cloud_access_performed": False,
                   "credentials_copied": False, "discovery_changed": False}
        save_receipt(root / "preparation.json", receipt)
        return receipt
    changes = {path: values for path, values in outputs.items()
               if plan["targets"][str(path)]["before"] != plan["targets"][str(path)]["after"]}
    backups = {}
    for path in changes:
        if path.exists():
            backup(path, plan["targets"][str(path)]["before"], backups)
    backup_states = dict(active.get("backup_states", {})) if active else {}
    backup_states.update({filename: snapshot(Path(filename))[0] for filename in backups.values()})
    receipt = {"action": "applying", "root": str(root), "started_at": datetime.now(timezone.utc).isoformat(),
               "release": str(release), "source_sha256": plan["source_sha256"],
               "config_path": str(config_path), "config_sha256": plan["config_sha256"],
               "launcher": plan["launcher"], "targets": expected_targets, "backups": backups,
               "preview_launcher": str(preview), "preview_sha256": plan["preview_sha256"],
               "hold_publication": plan["hold_publication"],
               "backup_states": backup_states,
               "created_files": [str(path) for path in changes if plan["targets"][str(path)]["before"] is None],
               "cloud_access_performed": False, "credentials_copied": False}
    journal = root / "receipts" / (uuid.uuid4().hex + ".json")
    write_new(journal, encoded(receipt))
    for path, (content, mode, _) in changes.items():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        owned_directory(path.parent)
        atomic_replace(path, content, mode, plan["targets"][str(path)]["before"])
    receipt.update(action="installed", finished_at=datetime.now(timezone.utc).isoformat(), receipt_path=str(journal))
    save_receipt(journal, receipt)
    save_receipt(root / "installation.json", receipt)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--root", type=Path)
    phase = parser.add_mutually_exclusive_group()
    phase.add_argument("--prepare", action="store_true")
    phase.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if (args.prepare or args.apply) and (sys.platform != "darwin" or os.getuid() == 0):
        parser.error("Mutation requires a non-root macOS user")
    try:
        home = Path.home()
        plan, package, runtime = build_plan(args.config, args.root or home / ".local/share/xmechbay/literature-workflow", home)
        result = install(plan, package, runtime, args.prepare) if args.prepare or args.apply else plan
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0
    except Exception:
        print("literature workflow installation refused or failed; inspect private setup locally", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
