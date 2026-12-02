#!/usr/bin/env python3
"""Fleet operations: observe the whole Mech fleet and delegate work to its claws.

`observe` gathers three read-only views and ranks what needs attention:
  * sessions  - every agent session on every configured Mac, reusing the
                fleet-session-status collector (or a running dashboard, or a file);
  * resources - disk, swap, load, temporary-root growth, tmp-state guard health,
                Time Machine local snapshots and transcript retention per host
                (host_resources_probe.py, run locally or piped over SSH);
  * backlog   - open issues and pull requests of every Mech repository (GitHub
                GraphQL in batches of three repositories, newest 100 PRs each; the
                repository list comes from the claw fleet manifest and/or the config).
Each finding gets a severity, a category and an owner: the user (merge
decisions, human prompts, usage), the claw responsible for the Mech, or
XMechBay maintenance (host resources and durability).

`plan` turns a run's findings into one brief per claw, a short goal (under 1000
characters) that points the claw at its brief, a list of user decisions, a
maintenance list, and the exact guarded commands to stage and paste each goal.
It sends nothing: dispatch is a separate, approved step (see SKILL.md).

`recommend` synthesizes a run's sessions, resources, backlog and findings into
systemic infrastructure, supervision, workflow and capacity conclusions, checks
open GitHub issues across XMechBay, claw and affected Mech repositories to avoid
duplicates, and writes RECOMMENDATIONS.md, ISSUE_DRAFTS.md and
recommendations.json under <run>/recommendations/ without creating issues.

`verify-binding RUN` is read-only: it exits 2 unless the run's plan is current (no plan/STALE marker) and the
run's goal-cycle binding still matches the current export and config. DISPATCH.md of a bound run starts every
command block with it. A block that carries add_records discovery work first runs `refresh-cycle-status RUN`
(the configured cycle_status_refresh_command, which must rewrite the export) and then `verify-binding RUN
--discovery CLAW`, which also requires that claw's discovery Mechs' cycle evidence to be at most
thresholds.cycle_status_discovery_max_age_minutes old (#136).

Inputs: a private config (default .local/fleet-ops.json; see
examples/fleet-ops.json), and optionally the canonical goal-cycle status export
(cycle_status_json or --cycle-status-json; read-only, failing closed). Outputs: a
run directory (default .local/fleet-ops/runs/<UTC>/) holding sessions.json,
resources.json, issues.json, findings.json and REPORT.md (plus cycle_status.json,
the goal-cycle gates and binding, when an export is active), and plan/ and
recommendations/.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import posixpath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]  # <root>/.agents/skills/fleet-ops/scripts
STATUS_SCRIPTS = ROOT / ".agents/skills/fleet-session-status/scripts"
PROBE = HERE / "host_resources_probe.py"
GOAL_LIMIT = 1000

DEFAULT_THRESHOLDS = {
    "disk_critical_gib": 50,      # near the tmp-state guard's 50 GB (46.6 GiB) backup floor
    "disk_warn_gib": 100,
    "swap_warn_ratio": 0.8,
    "swap_warn_min_gib": 4,
    "tmp_root_warn_gib": 10,
    "watch_warn_gib": 100,
    "codex_sessions_warn_gib": 40,
    "guard_stale_hours": 36,
    "idle_sessions_warn": 12,
    "non_working_sessions_warn": 20,
    "blind_sessions_warn": 2,
    "achieved_goal_age_hours": 12,
    "pr_stale_days": 14,
    "pr_backlog_warn": 25,
    "issue_steward_warn": 100,
    # When true, an open-issue backlog alone no longer moves a Mech out of the `discover`
    # lane; its issues go to a stewardship claw as triage-only work (no record edits).
    "discover_ignores_issue_backlog": False,
    "pr_ci_cohort_min": 5,
    "pr_ci_cohort_ratio": 0.5,
    # Only read when a goal-cycle status export is active: an export or observation older than this fails closed.
    "cycle_status_max_age_hours": 6,
    # Only read when a goal-cycle status export is active: add_records discovery needs every observation in the
    # Mech's row at most this old when observe, plan and each discovery dispatch read it (#136).
    "cycle_status_discovery_max_age_minutes": 30,
}
KNOWN_CLAW_ROLES = frozenset({
    "cycle_supervisor",
    "discovery_supervisor",
    "stewardship_supervisor",
    "infrastructure_supervisor",
    "closure_steward",
    "fleet_maintainer",
})
# Owner-granted merge scopes a closure_steward claw may hold (private config `merge_authority`).
MERGE_AUTHORITY_VALUES = frozenset({"after_per_pr_review"})
# Canonical goal-cycle `closure_policy` (see ROLE_BRIEF_RULES): its steps in order (none may be skipped) and
# the per-PR evidence a closure steward records and a cycle supervisor verifies. The states of the remote-branch
# and writer-host local-cleanup obligations are XMechBay's own names, kept where no cycle-status export is read;
# CLOSURE_OBLIGATION_CANONICAL maps them to the canonical export's names, which everything read from it uses.
CLOSURE_POLICY_STEPS = (
    "commit_and_push_pr", "independent_adversarial_review", "make_issues", "address_issues",
    "independent_rereview", "verify_checks", "merge", "delete_branch", "delete_worktree",
)
CLOSURE_EVIDENCE_FIELDS = (
    "pr_url", "head_sha", "review_verdict", "issues_filed", "checks_verified",
    "remote_merge_sha", "remote_branch_obligation", "local_cleanup_obligation",
)
CLOSURE_OBLIGATION_STATES = ("pending", "unverified_offline", "verified")
INTENTIONAL_WIP_RE = re.compile(r"(?i)(?:^|[\s\[\(])(?:wip|do not merge|dnm)(?:[\s\]\):,-]|$)")
SUPERVISOR_ROLES = frozenset({
    "cycle_supervisor",
    "discovery_supervisor",
    "stewardship_supervisor",
    "infrastructure_supervisor",
})
DEFAULT_INFRA_REPOS = {
    "xmechbay": "CultureBotAI/XMechBay",
    "claw": "CultureBotAI/culturebotai-claw",
}
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2}
HUMAN_PROMPTS = ("APPROVAL", "QUESTION", "SIGN-IN", "TRUST-PROMPT", "UPDATE-PROMPT")
ACTIVE_STATES = ("Pursuing goal", "Working", "Goal stalled", "Goal paused", "Goal hit usage limits") + HUMAN_PROMPTS
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
TMUX_SESSION_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
MACOS_ROOT_SYMLINKS = {Path("/tmp"), Path("/var"), Path("/etc")}
GENERIC_HOST_TOKENS = {
    "local", "localhost", "fleet", "main", "host", "hosts", "mac", "work", "ssh", "tmux", "claw", "mech", "mechs",
    "worker", "workers", "server", "servers", "session", "sessions", "status", "report", "agent", "agents",
    "python", "github", "default", "example", "invalid",
}
CREDENTIAL_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
PRIVATE_KEY_HEADER_RE = re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----")
CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?im)((?:^|(?<=[\s,;|{(\[]))[\"']?(?:api_key|access_token|refresh_token|client_secret|password)[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9_+/=-]{16,})"
)
EMAIL_OR_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_])@*(?P<email>[A-Za-z0-9_][\w.+-]*@(?:[\w-]+\.)+[A-Za-z]{2,})(?![.-]?[A-Za-z0-9_])"
)
LOCAL_HOSTNAME_RE = re.compile(r"(?i)\b[A-Za-z0-9][A-Za-z0-9.-]*\.local\b(?![.-]?[A-Za-z0-9])")
TAILSCALE_HOSTNAME_RE = re.compile(
    r"(?i)\b[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)*\.ts\.net\b(?![.-]?[A-Za-z0-9])"
)
PRIVATE_IP_RE = re.compile(
    r"(?i)(?:(?<!\d)(?<!\d\.)(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})(?!(?:\.\d|\d))|\bfd7a:115c:a1e0:[0-9a-f:]+)"
)
UNIX_LOCAL_PATH_RE = re.compile(
    r"(?i)(?:~[A-Za-z0-9_.-]*/|/(?:Users|home|Volumes)/|/private/var/(?:folders|tmp)/|/var/(?:folders|tmp)/|/private/tmp/|/tmp/)[^\s)\]>\"'`,;]*[^\s)\]>\"'`,;.:]"
)
WIN_LOCAL_PATH_RE = re.compile(
    r"(?i)\b[A-Z]:[\\/](?:Users|Documents and Settings)[\\/][^\s)\]>\"'`,;]*[^\s)\]>\"'`,;.:]"
)


def is_valid_repo_slug(repo: object) -> bool:
    return isinstance(repo, str) and bool(REPO_SLUG_RE.fullmatch(repo)) and ".." not in repo


# --------------------------------------------------------------------------- config

def load_config(path: Path) -> dict:
    config = json.loads(Path(path).read_text())
    if not isinstance(config, dict) or config.get("schema_version") != 1:
        raise SystemExit("fleet-ops config must be a JSON object with schema_version 1")
    config["_dir"] = str(Path(path).resolve().parent)
    sections = {}
    for key in ("thresholds", "infra_repos", "claws", "hosts", "mech_owner", "repos"):
        raw = config.get(key)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise SystemExit(f"fleet-ops config {key!r} must be a JSON object")
        sections[key] = raw
    for key, val in sections["infra_repos"].items():
        if key not in DEFAULT_INFRA_REPOS:
            raise SystemExit(f"infra_repos key must be one of {sorted(DEFAULT_INFRA_REPOS)}, got {key!r}")
        if not is_valid_repo_slug(val):
            raise SystemExit(f"infra_repos[{key!r}] must be OWNER/REPO, got {val!r}")
    for section_name in ("claws", "hosts"):
        cleaned_section = {}
        for subkey, subval in sections[section_name].items():
            if subval is None:
                subval = {}
            if not isinstance(subval, dict):
                raise SystemExit(f"fleet-ops config {section_name}[{subkey!r}] must be a JSON object")
            cleaned_section[subkey] = dict(subval)
        sections[section_name] = cleaned_section
    config["thresholds"] = {**DEFAULT_THRESHOLDS, **sections["thresholds"]}
    config["infra_repos"] = {**DEFAULT_INFRA_REPOS, **sections["infra_repos"]}
    config["claws"] = sections["claws"]
    config["hosts"] = sections["hosts"]
    for key in ("mech_owner", "repos"):
        config[key] = dict(sections[key])
    config["held_mechs"] = [] if config.get("held_mechs") is None else config.get("held_mechs")
    return config


def resolve_path(config: dict, value: str | None) -> Path | None:
    if not value:
        return None
    path = Path(os.path.expanduser(value))
    return path if path.is_absolute() else Path(config["_dir"]) / path


def manifest_repos(text: str) -> dict:
    """Map display_name -> owner/repo from the claw fleet manifest's `mechs:` section (no YAML dependency)."""
    repos, name, in_mechs = {}, None, False
    for line in text.splitlines():
        if re.match(r"^\S", line):
            in_mechs = line.startswith("mechs:")
            continue
        if not in_mechs:
            continue
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
            name = None
        match = re.match(r"^    (display_name|github):\s*(\S+)\s*$", line)
        if match and match.group(1) == "display_name":
            name = match.group(2)
        elif match and name:
            repos[name] = match.group(2)
    return repos


def fleet_repos(config: dict) -> dict:
    repos = {}
    manifest = resolve_path(config, config.get("fleet_manifest"))
    if manifest and manifest.exists():
        repos.update(manifest_repos(manifest.read_text()))
    repos.update(config.get("repos", {}))
    return repos


# --------------------------------------------------------------------------- collection

INITIAL_PAYLOAD_RE = re.compile(
    r"<script\b[^>]*\bid=[\"']initial-payload[\"'][^>]*>(.*?)</script>",
    re.I | re.S,
)


def extract_dashboard_html_payload(html_text: str) -> dict:
    """Extract the embedded `/api/status` JSON payload from a rendered dashboard HTML file."""
    match = INITIAL_PAYLOAD_RE.search(str(html_text or ""))
    if not match:
        raise SystemExit("dashboard HTML missing <script id='initial-payload'> JSON payload")
    try:
        payload = json.loads(match.group(1))
    except ValueError as exc:
        raise SystemExit(f"dashboard HTML initial-payload is not valid JSON: {exc}")
    if not isinstance(payload, dict) or not isinstance(payload.get("sessions"), list):
        raise SystemExit("dashboard HTML initial-payload must be a JSON object with a sessions list")
    return payload


def collect_sessions(args, config: dict) -> dict:
    if getattr(args, "status_json", None):
        return json.loads(Path(args.status_json).read_text())
    if getattr(args, "dashboard_html", None):
        return extract_dashboard_html_payload(Path(args.dashboard_html).read_text())
    if getattr(args, "dashboard_url", None):
        with urllib.request.urlopen(args.dashboard_url.rstrip("/") + "/api/status", timeout=120) as response:
            return json.loads(response.read().decode())
    sys.path.insert(0, str(STATUS_SCRIPTS))
    import fleet_dashboard  # noqa: E402  (sibling skill; shares its collector)
    status_config = None if getattr(args, "snapshot", None) else resolve_path(config, config.get("fleet_status_config"))
    reports, meta = fleet_dashboard.collect_dashboard_reports(
        config_path=status_config, snapshot_path=getattr(args, "snapshot", None))
    return fleet_dashboard.build_dashboard_payload(reports, mode=meta["mode"], role_overrides=meta["role_overrides"])


def status_config_raw(config: dict) -> dict:
    path = resolve_path(config, config.get("fleet_status_config"))
    if not path or not path.exists():
        return {}
    raw = json.loads(path.read_text())
    return raw if isinstance(raw, dict) else {}


def status_hosts(config: dict) -> dict:
    raw = status_config_raw(config)
    hosts = raw.get("hosts")
    return hosts if isinstance(hosts, dict) else {}


def probe_host(
    key: str,
    host_cfg: dict,
    watch: list,
    timeout: int = 1800,
    aliases: dict | None = None,
    ts_status: dict | None = None,
) -> dict:
    args = []
    for item in watch:
        args += ["--watch", item]
    python = host_cfg.get("python", "/usr/bin/python3")
    if host_cfg.get("transport") == "local":
        cmd = [python, str(PROBE)] + args
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"error": "probe timeout"}
        if proc.returncode != 0:
            return {"error": f"probe exit {proc.returncode}: {(proc.stderr or '').strip()[-300:]}"}
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return {"error": "probe output is not JSON: " + (proc.stdout or "").strip()[:120]}

    sys.path.insert(0, str(STATUS_SCRIPTS))
    import fleet_status as fs_mod  # noqa: E402

    effective = fs_mod.enrich_host_with_tailscale(key, host_cfg, aliases=aliases, ts_status=ts_status)
    candidates, _ = fs_mod.resolve_ssh_candidates(effective)
    if not candidates:
        return {"error": "no ssh host configured"}
    # The remote command is parsed by the remote shell: quote every word (no expansion, UTF-8 kept).
    remote = " ".join(shlex.quote(word) for word in [python, "-"] + args)
    probe_src = PROBE.read_text(encoding="utf-8")
    has_fallbacks = len(candidates) > 1
    last_error = "probe failed"
    for idx, (destination, _, alias) in enumerate(candidates):
        conn_timeout = "4" if (idx == 0 and has_fallbacks) else ("8" if has_fallbacks else "10")
        ssh_opts = ["-o", "BatchMode=yes", f"-o", f"ConnectTimeout={conn_timeout}"]
        if alias:
            ssh_opts.extend(["-o", f"HostKeyAlias={alias}"])
        cmd = ["ssh", *ssh_opts, "--", destination, remote]
        try:
            proc = subprocess.run(cmd, input=probe_src, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            last_error = "probe timeout"
            continue
        if proc.returncode == 0:
            try:
                return json.loads(proc.stdout)
            except ValueError:
                return {"error": "probe output is not JSON: " + (proc.stdout or "").strip()[:120]}
        stderr_txt = (proc.stderr or "").strip()
        last_error = f"probe exit {proc.returncode}: {stderr_txt[-300:]}"
        if proc.returncode != 255:
            return {"error": last_error}
    return {"error": last_error}


def collect_resources(config: dict, host_keys: list) -> dict:
    raw_status = status_config_raw(config)
    hosts = raw_status.get("hosts") if isinstance(raw_status.get("hosts"), dict) else {}
    aliases = raw_status.get("aliases") if isinstance(raw_status.get("aliases"), dict) else {}
    sys.path.insert(0, str(STATUS_SCRIPTS))
    import fleet_status as fs_mod  # noqa: E402

    need_ts = any(
        isinstance(hosts.get(k), dict)
        and hosts[k].get("transport", "ssh") != "local"
        and hosts[k].get("tailscale") is not False
        for k in host_keys
    )
    ts_status = fs_mod.discover_tailscale_status() if need_ts else None
    out = {}
    for key in host_keys:
        if key not in hosts:
            out[key] = {"error": "host missing from fleet-status config"}
            continue
        out[key] = probe_host(
            key,
            hosts[key],
            config["hosts"].get(key, {}).get("watch", []),
            aliases=aliases,
            ts_status=ts_status,
        )
    return out


ISSUES_QUERY_PART = """
  r{i}: repository(owner: "{owner}", name: "{name}") {{
    nameWithOwner
    issues(states: OPEN) {{ totalCount }}
    pullRequests(states: OPEN, first: 100, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      totalCount
      nodes {{ number title isDraft updatedAt mergeable reviewDecision
               commits(last: 1) {{ nodes {{ commit {{ oid statusCheckRollup {{ state }} }} }} }} }}
    }}
  }}"""


def graphql(chunk: list) -> tuple:
    parts = []
    for i, (_, full) in enumerate(chunk):
        owner_name, _, name = full.partition("/")
        parts.append(ISSUES_QUERY_PART.format(i=i, owner=owner_name, name=name))
    query = "query {" + "".join(parts) + "\n}"
    try:
        proc = subprocess.run(["gh", "api", "graphql", "-f", f"query={query}"], capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return {}, "gh timeout"
    try:
        return json.loads(proc.stdout or "{}").get("data") or {}, (proc.stderr or "no data").strip()[-200:]
    except ValueError:
        return {}, (proc.stderr or proc.stdout or "unparseable response").strip()[-200:]


def collect_issues(repos: dict, batch: int = 3) -> dict:
    """Open issue counts and open PRs per repository via `gh api graphql`; a failed batch is retried repo by repo."""
    out, items = {}, sorted(repos.items())
    for start in range(0, len(items), batch):
        chunk = items[start:start + batch]
        data, error = graphql(chunk)
        errors = {i: error for i in range(len(chunk))}
        if not data and len(chunk) > 1:
            for i, single in enumerate(chunk):
                single_data, single_error = graphql([single])
                if single_data.get("r0"):
                    data[f"r{i}"] = single_data["r0"]
                else:
                    errors[i] = single_error  # each repository keeps its own error text
        for i, (mech, full) in enumerate(chunk):
            repo = data.get(f"r{i}")
            if not repo:
                out[mech] = {"repo": full, "error": errors[i]}
                continue
            prs = []
            for node in repo["pullRequests"]["nodes"]:
                commits = node.get("commits", {}).get("nodes") or [{}]
                commit_obj = commits[-1].get("commit") or {}
                rollup = (commit_obj.get("statusCheckRollup") or {}).get("state")
                pr_row = {"number": node["number"], "title": node["title"], "draft": node["isDraft"],
                          "updated_at": node["updatedAt"], "mergeable": node["mergeable"],
                          "review": node["reviewDecision"], "checks": rollup}
                if commit_obj.get("oid"):
                    pr_row["head_sha"] = commit_obj["oid"]
                prs.append(pr_row)
            out[mech] = {"repo": full, "open_issues": repo["issues"]["totalCount"],
                         "open_prs": repo["pullRequests"]["totalCount"], "prs": prs}
    return out


# --------------------------------------------------------------------------- ownership

def mech_sessions(sessions: list | None) -> dict:
    by_mech = defaultdict(list)
    for row in (sessions or []):
        if not isinstance(row, dict):
            continue
        proj = row.get("project_label")
        if row.get("role") == "mech" and not row.get("stale_cached") and isinstance(proj, str) and proj:
            by_mech[proj].append(row)
    return by_mech


def valid_tmux_session_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if TMUX_SESSION_RE.fullmatch(cleaned) else None


def claw_roles(claw: object) -> tuple:
    if not isinstance(claw, dict):
        return ()
    raw = claw.get("roles")
    if not isinstance(raw, list):
        return ()
    out = []
    for item in raw:
        if isinstance(item, str):
            role = item.strip()
            if role and role not in out:
                out.append(role)
    return tuple(out)


def is_writer_claw(claw: object) -> bool:
    if not isinstance(claw, dict) or not claw.get("host"):
        return False
    roles = set(claw_roles(claw))
    return not roles or bool(roles & SUPERVISOR_ROLES)


def held_mechs_list(config: dict) -> list:
    """Mech names explicitly isolated via top-level `held_mechs`, as configured (a lone string counts as a
    one-item list so a hold never fails open; `config_findings` warns about it)."""
    raw = config.get("held_mechs")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    for m in raw:
        if isinstance(m, str):
            name = m.strip()
            if name and name != "*" and name not in out:
                out.append(name)
    return out


def held_mechs_set(config: dict) -> set:
    """Case-folded held Mech names; compare through `is_held_mech`."""
    return {m.casefold() for m in held_mechs_list(config)}


def is_held_mech(mech: object, config: dict) -> bool:
    """True when `mech` is held, matching `held_mechs` case-insensitively."""
    return isinstance(mech, str) and mech.strip().casefold() in held_mechs_set(config)


def is_discovery_only_claw(claw: object) -> bool:
    """True when `discovery_supervisor` is a claw's only writer (supervisor) role."""
    return set(claw_roles(claw)) & SUPERVISOR_ROLES == {"discovery_supervisor"}


def claw_cohort_mechs(claw: object) -> list:
    """Explicit non-wildcard cohort scope for stage-scoped role routing (never triggers pinned-lane bypass)."""
    if not isinstance(claw, dict):
        return []
    raw = claw.get("cohort_mechs")
    if not isinstance(raw, list):
        return []
    out = []
    for m in raw:
        if isinstance(m, str):
            name = m.strip()
            if name and name != "*" and name not in out:
                out.append(name)
    return out


def claw_mechs(claw: object) -> list:
    """Configured pinned/catch-all Mech scope for a claw.

    An explicit list (`["AlphaMech"]`, `["*"]`, or `[]`) is respected verbatim so `[]` never
    becomes a catch-all. When `mechs` is omitted (`None`), a claw that declares `cohort_mechs`
    defaults to `[]` (never becoming a catch-all), roleless claws and supervisor claws
    (`cycle_supervisor`, `discovery_supervisor`, `stewardship_supervisor`) default to `["*"]`,
    while pure `closure_steward`, `fleet_maintainer` and `infrastructure_supervisor` claws default to `[]`."""
    if not isinstance(claw, dict):
        return []
    raw = claw.get("mechs")
    if raw is None:
        if claw.get("cohort_mechs") is not None:
            return []
        roles = set(claw_roles(claw))
        if not roles or (roles & {"cycle_supervisor", "discovery_supervisor", "stewardship_supervisor"}):
            return ["*"]
        return []
    if not isinstance(raw, list):
        return []
    return [m.strip() for m in raw if isinstance(m, str) and m.strip()]


def claw_role_scope(claw: object) -> list:
    """Effective Mech scope used during role-based lane routing (cohort_mechs takes precedence over mechs)."""
    if not isinstance(claw, dict):
        return []
    if claw.get("cohort_mechs") is not None:
        return claw_cohort_mechs(claw)
    return claw_mechs(claw)


def _has_explicit_disjoint_scope(claw: object) -> bool:
    """True when a claw declares an explicit, non-empty, non-wildcard `cohort_mechs` scope and no pinned
    `mechs`, so it may share a supervisor role with other same-host claws. Plain `mechs` lists never
    qualify: they pin their Mechs in every lane instead of scoping role routing."""
    if not isinstance(claw, dict):
        return False
    raw_cohort = claw.get("cohort_mechs")
    if not isinstance(raw_cohort, list) or not raw_cohort:
        return False
    if any(not isinstance(m, str) or not m.strip() or m.strip() == "*" for m in raw_cohort):
        return False
    raw_mechs = claw.get("mechs")
    if raw_mechs is not None and (not isinstance(raw_mechs, list) or len(claw_mechs(claw)) > 0):
        return False
    return True


def accepts_infra_cohorts(claw: object) -> bool:
    """Whether an `infrastructure_supervisor` claw takes systemic CI cohorts of Mechs outside its own scope.
    An explicit boolean `accept_infra_cohorts` wins; otherwise a claw that sets `cohort_mechs` never does
    (its cohort is its whole scope), and one with omitted or non-empty `mechs` does."""
    if not isinstance(claw, dict) or "infrastructure_supervisor" not in claw_roles(claw):
        return False
    raw = claw.get("accept_infra_cohorts")
    if isinstance(raw, bool):
        return raw
    if raw is not None:
        return False
    if claw.get("cohort_mechs") is not None:
        return False
    raw_mechs = claw.get("mechs")
    return raw_mechs is None or (isinstance(raw_mechs, list) and len(claw_mechs(claw)) > 0)


def is_infra_catch_all(claw: object) -> bool:
    """Whether an `infrastructure_supervisor` claw takes `infra`-lane Mechs outside every explicit cohort, for both
    routing and `config_findings`: a `*` role scope always does, whatever `accept_infra_cohorts` says, and so does
    a claw that accepts infra cohorts (`accepts_infra_cohorts`)."""
    if not isinstance(claw, dict) or "infrastructure_supervisor" not in claw_roles(claw):
        return False
    return "*" in claw_role_scope(claw) or accepts_infra_cohorts(claw)


def has_role_routing(config: dict) -> bool:
    return any(bool(claw_roles(claw)) for claw in (config.get("claws") or {}).values())


def preferred_hosts_for_mech(rows: list) -> list:
    ranked = sorted(rows, key=lambda r: (not str(r.get("status", "")).startswith(ACTIVE_STATES), str(r.get("host_key") or "")))
    out = []
    for row in ranked:
        row_host = row.get("host_key")
        if isinstance(row_host, str) and row_host and row_host not in out:
            out.append(row_host)
    return out


def pick_claw(candidates: list, live: set | None = None, preferred_hosts: list | None = None,
              claws: dict | None = None, require_live: bool = False) -> str | None:
    if not candidates:
        return None
    if live is not None:
        alive = [key for key in candidates if key in live]
        if require_live:
            if not alive:
                return None
            pool = alive
        else:
            pool = alive or candidates
    else:
        pool = candidates
    if preferred_hosts and claws:
        for host in preferred_hosts:
            for key in pool:
                if (claws.get(key) or {}).get("host") == host:
                    return key
    return pool[0]


def mech_mode(mech: str, repo_data: dict | None, thresholds: dict) -> str:
    """Classify a Mech's operational lane from observed GitHub backlog.

    Returns 'infra' (systemic CI check-failure cohort), 'steward' (open PRs/issues above
    thresholds, failing checks, or truncated PR sample), 'discover' (healthy queue below
    thresholds with all open PRs observed), or 'unknown'."""
    if not isinstance(repo_data, dict) or repo_data.get("error"):
        return "unknown"
    prs = [p for p in (repo_data.get("prs") or []) if isinstance(p, dict)]
    failing = [p for p in prs if p.get("checks") in ("FAILURE", "ERROR")]
    if len(failing) >= thresholds["pr_ci_cohort_min"] and len(failing) / max(len(prs), 1) >= thresholds["pr_ci_cohort_ratio"]:
        return "infra"
    open_prs = repo_data.get("open_prs") or 0
    open_issues = repo_data.get("open_issues") or 0
    issue_blocks = (open_issues >= thresholds["issue_steward_warn"]
                    and thresholds.get("discover_ignores_issue_backlog") is not True)
    if open_prs >= thresholds["pr_backlog_warn"] or failing or issue_blocks or open_prs > len(prs):
        return "steward"
    return "discover"


def stewardship_claw_for_mech(mech: str, config: dict, live: set | None = None) -> str | None:
    """A stewardship claw (else a cycle supervisor) whose scope covers the Mech, preferring explicit scope
    over catch-all `["*"]` and live claws over offline ones; ambiguous explicit scope or a held Mech gives None.
    Used for triage-only issue work while the Mech's writer lane is `discover`, and by `mech_owner` for
    repair and maintenance findings that a discovery-only claw must never own."""
    if is_held_mech(mech, config) or cycle_blocks_writer(mech, config):
        return None
    claws = config["claws"]
    pools = []
    for role in ("stewardship_supervisor", "cycle_supervisor"):
        explicit_pool = []
        catchall_pool = []
        for key, claw in sorted(claws.items()):
            if not isinstance(claw, dict) or not claw.get("host") or role not in claw_roles(claw):
                continue
            scope = claw_role_scope(claw)
            if mech in scope:
                explicit_pool.append(key)
            elif "*" in scope:
                catchall_pool.append(key)
        if len(explicit_pool) >= 2:
            return None  # ambiguous explicit role ownership; never resolve by sort order
        if explicit_pool:
            pools.append(explicit_pool)
        if catchall_pool:
            pools.append(catchall_pool)
    if live is not None:
        for pool in pools:
            chosen = pick_claw(pool, live, require_live=True)
            if chosen:
                return chosen
    for pool in pools:
        if pool:
            return pick_claw(pool, live)
    return None


def issue_triage_claw_for_mech(mech: str, config: dict, live: set | None = None) -> str | None:
    """The claw for triage-only issue work while the Mech's writer lane is `discover` (see
    `stewardship_claw_for_mech`)."""
    return stewardship_claw_for_mech(mech, config, live=live)


def claw_for_mech(mech: str, by_mech: dict, config: dict, live: set | None = None, issues: dict | None = None) -> str | None:
    """Shared writer-routing precedence:
    1. `held_mechs` -> None (suppressed; never routes ordinary writer work),
    2. explicit `mech_owner` (must be a writer claw),
    3. single writer claw listing the Mech in explicit `mechs` (`pinned` lane; >=2 is ambiguous -> None),
    4. role-based lane (`infra` / `discover` / `steward` / `unknown`, preferring explicit `cohort_mechs`
       over catch-all `["*"]` and rejecting ambiguous explicit cohort overlap),
    5. catch-all supervisor claw on the host of its busiest loop.

    Only configured writer claws are returned (unknown or non-writer `mech_owner` values are ignored; config_findings
    reports them). An explicit `mechs: []`, `cohort_mechs` without matching lane, or a claw holding only non-writer
    roles (`closure_steward`, `fleet_maintainer`) never acts as a catch-all primary Mech writer.

    This is the Mech's primary writer claw. Findings take their owner from `mech_owner`, which never gives a
    repair or maintenance finding to a discovery-only claw, even when this returns one. With an active goal-cycle
    status export, a Mech whose canonical state is unusable gets None as well (`cycle_blocks_writer`), and its lane is
    capped so that backlog alone never selects discovery (`cycle_capped_mode`)."""
    if is_held_mech(mech, config) or cycle_blocks_writer(mech, config):
        return None
    claws = config["claws"]
    explicit = config["mech_owner"].get(mech)
    if explicit in claws and is_writer_claw(claws[explicit]):
        return explicit
    preferred_hosts = preferred_hosts_for_mech(by_mech.get(mech, []))

    listed = [
        key for key, claw in sorted(claws.items())
        if is_writer_claw(claw) and mech in claw_mechs(claw)
    ]
    if len(listed) == 1:
        return listed[0]
    if len(listed) >= 2:
        return None  # ambiguous pinned ownership; config_findings reports the overlap

    role_mode = has_role_routing(config)
    mode = cycle_capped_mode(mech, issues, config) if role_mode else "unknown"
    if role_mode:
        def _role_pools(role_name: str, allow_infra_cohorts: bool = False) -> tuple:
            explicit_pool = []
            catchall_pool = []
            for key, claw in sorted(claws.items()):
                if not isinstance(claw, dict) or not claw.get("host") or role_name not in claw_roles(claw):
                    continue
                scope = claw_role_scope(claw)
                if mech in scope:
                    explicit_pool.append(key)
                elif "*" in scope or (allow_infra_cohorts and is_infra_catch_all(claw)):
                    catchall_pool.append(key)
            return explicit_pool, catchall_pool

        if mode == "infra":
            role_order = [("infrastructure_supervisor", True), ("stewardship_supervisor", False), ("cycle_supervisor", False)]
        elif mode == "discover":
            role_order = [("discovery_supervisor", False), ("cycle_supervisor", False)]
        else:
            role_order = [("stewardship_supervisor", False), ("cycle_supervisor", False)]

        pools = []
        for role_name, allow_infra in role_order:
            explicit_pool, catchall_pool = _role_pools(role_name, allow_infra_cohorts=allow_infra)
            if len(explicit_pool) >= 2:
                return None  # ambiguous explicit role ownership; never resolve by sort order
            if allow_infra and not explicit_pool:
                catchall_hosts = [claws[k].get("host") for k in catchall_pool]
                if len(catchall_hosts) != len(set(catchall_hosts)):
                    return None  # same-host infra catch-alls are ambiguous; config_findings reports them
            if explicit_pool:
                pools.append(explicit_pool)
            if catchall_pool:
                pools.append(catchall_pool)

        if live is not None:
            for pool in pools:
                chosen = pick_claw(pool, live, preferred_hosts, claws, require_live=True)
                if chosen:
                    return chosen
        for pool in pools:
            chosen = pick_claw(pool, live, preferred_hosts, claws, require_live=False)
            if chosen:
                return chosen

    allowed_catchall_roles = {"cycle_supervisor", "discovery_supervisor"} if mode == "discover" else {"cycle_supervisor", "stewardship_supervisor"}
    candidates = []
    for row_host in preferred_hosts:
        for key, claw in sorted(claws.items()):
            if not isinstance(claw, dict) or not isinstance(claw.get("host"), str) or claw["host"] != row_host:
                continue
            roles = set(claw_roles(claw))
            if roles and not (roles & (allowed_catchall_roles if role_mode else SUPERVISOR_ROLES)):
                continue
            if "*" in claw_mechs(claw) and key not in candidates:
                candidates.append(key)
    return pick_claw(candidates, live)


def closure_claw_for_mech(mech: str, config: dict, by_mech: dict | None = None, live: set | None = None) -> str | None:
    """A `closure_steward` claw in scope for the Mech's closure findings (green-PR diff review, green-draft
    pre-undraft classification, stale-draft triage). A discovery-only claw never qualifies, even with the
    `closure_steward` role: closure work maintains existing PRs, which belongs to the stewardship side."""
    if is_held_mech(mech, config):
        return None
    claws = config["claws"]
    candidates = []
    for key, claw in sorted(claws.items()):
        if not isinstance(claw, dict) or not claw.get("host") or "closure_steward" not in claw_roles(claw):
            continue
        if is_discovery_only_claw(claw):
            continue  # config_findings reports the unusable closure_steward role
        raw_closure = claw.get("closure_mechs")
        if raw_closure is not None:
            if not isinstance(raw_closure, list) or any(not isinstance(m, str) or not m.strip() for m in raw_closure):
                continue
            scope = [m.strip() for m in raw_closure]
            if "*" not in scope and mech not in scope:
                continue
        elif not is_writer_claw(claw):
            raw_mechs = claw.get("mechs")
            if raw_mechs is not None and not isinstance(raw_mechs, list):
                continue
            scope = claw_mechs(claw)
            if scope and "*" not in scope and mech not in scope:
                continue
        candidates.append(key)
    preferred_hosts = preferred_hosts_for_mech((by_mech or {}).get(mech, []))
    return pick_claw(candidates, live, preferred_hosts, claws, require_live=(live is not None))


def maintenance_owner(config: dict, host: str | None = None, live: set | None = None) -> dict:
    """Route reachable host-local maintenance to a live `fleet_maintainer` on that host;
    cross-host or coordinator-level maintenance stays on XMechBay."""
    if not host:
        return owner("xmechbay", "maintenance")
    claws = config["claws"]
    candidates = [
        key for key, claw in sorted(claws.items())
        if isinstance(claw, dict) and claw.get("host") == host and "fleet_maintainer" in claw_roles(claw)
    ]
    if live is not None:
        candidates = [key for key in candidates if key in live]
    return owner("claw", candidates[0]) if candidates else owner("xmechbay", "maintenance")


def live_claws(sessions: list | None, config: dict) -> set:
    return {key for key, claw in config["claws"].items() if claw_matching_targets({"sessions": sessions or []}, claw)}


def _normalize_brief_dir(value: str) -> str:
    text = value.strip()
    if text.startswith("~/"):
        rest = posixpath.normpath(text[2:])
        return "~" if rest in ("", ".") else f"~/{rest}"
    return posixpath.normpath(text)


def _claw_effective_tmux_session(claw: dict) -> str | None:
    sess = valid_tmux_session_name(claw.get("tmux_session"))
    if not sess:
        hint = str(claw.get("target_hint") or "").strip()
        if ":" in hint:
            sess = valid_tmux_session_name(hint.split(":", 1)[0])
    return sess


def claw_session_map(config: dict, host: str | None = None) -> dict:
    """Deterministic {claw_key: tmux_session} mapping derived from fleet-ops config."""
    out = {}
    for key, claw in sorted((config.get("claws") or {}).items()):
        if not isinstance(claw, dict):
            continue
        if host is not None and claw.get("host") != host:
            continue
        sess = _claw_effective_tmux_session(claw)
        if sess:
            out[key] = sess
    return out


def claw_report_roots(config: dict, host: str | None = None) -> dict:
    """Deterministic {claw_key: brief_dir} mapping derived from fleet-ops config."""
    out = {}
    for key, claw in sorted((config.get("claws") or {}).items()):
        if not isinstance(claw, dict):
            continue
        if host is not None and claw.get("host") != host:
            continue
        raw_bdir = claw.get("brief_dir")
        if isinstance(raw_bdir, str) and raw_bdir.strip():
            out[key] = _normalize_brief_dir(raw_bdir)
    return out


def reconcile_claw_reports(
    config: dict,
    sessions: list | None,
    observed_reports: list,
    host: str | None = None,
    fallback_host: str | None = None,
) -> tuple:
    """Bind every observed claw report run to a visible live session and flag hidden runs.

    Returns `(rollup_rows, findings)` where every row in `rollup_rows` carries
    its canonical `claw`, `run`, `tmux_session`, `target`, and `session_visible`
    boolean, and any run without a visible session produces a `warning` finding.
    """
    claws_cfg = config.get("claws") or {}
    host_claws = {
        key: claw
        for key, claw in sorted(claws_cfg.items())
        if isinstance(claw, dict) and (host is None or claw.get("host") == host)
    }
    sess_map = claw_session_map(config, host=host)
    basename_to_claws = defaultdict(list)
    for key, claw in host_claws.items():
        raw_bdir = claw.get("brief_dir")
        if isinstance(raw_bdir, str) and raw_bdir.strip():
            base = Path(_normalize_brief_dir(raw_bdir)).name
            if base and base not in ("reports", "fleet-ops"):
                basename_to_claws[base].append(key)
    by_brief_basename = {
        base: keys[0] for base, keys in basename_to_claws.items() if len(keys) == 1
    }

    visible_by_session = {}
    for row in sessions or []:
        if not isinstance(row, dict):
            continue
        if row.get("stale_cached") or row.get("tmux_socket"):
            continue
        row_host = row.get("host_key") or row.get("host")
        if host is not None and row_host != host:
            continue
        sname = valid_tmux_session_name(row.get("tmux_session")) or valid_tmux_session_name(row.get("session"))
        if not sname:
            continue
        wname = row.get("tmux_window") or row.get("window") or ""
        target = f"{sname}:{wname}" if wname else sname
        visible_by_session.setdefault(sname, target)

    rollup_rows = []
    findings = []
    for rep in observed_reports or []:
        if not isinstance(rep, dict):
            continue
        raw_claw = str(rep.get("claw") or "").strip()
        run_id = str(rep.get("run") or "").strip()
        canonical_claw = raw_claw if raw_claw in host_claws else by_brief_basename.get(raw_claw, raw_claw)
        tmux_sess = sess_map.get(canonical_claw)
        if not tmux_sess and raw_claw in visible_by_session:
            tmux_sess = raw_claw
        visible_target = visible_by_session.get(tmux_sess) if tmux_sess else None
        is_visible = visible_target is not None
        row_host_val = host or fallback_host or (host_claws.get(canonical_claw) or {}).get("host")
        row_out = {
            "host": row_host_val,
            "claw": canonical_claw,
            "observed_claw": raw_claw,
            "run": run_id,
            "tmux_session": tmux_sess,
            "visible_session": visible_target,
            "session_visible": is_visible,
            "has_report_md": bool(rep.get("has_report_md")),
            "has_summary_json": bool(rep.get("has_summary_json")),
            "has_canary_json": bool(rep.get("has_canary_json")),
        }
        rollup_rows.append(row_out)
        if not is_visible:
            findings.append(
                finding(
                    "warning",
                    "observation",
                    f"hidden/unmapped claw report {raw_claw}/{run_id} has no visible session",
                    "Bind this claw's brief_dir and tmux_session in fleet-ops.json / heartbeat claw_sessions "
                    "and ensure its tmux session is observable so roll-ups never miss a run.",
                    owner("user", "config"),
                    host=row_host_val,
                    evidence={
                        "observed_claw": raw_claw,
                        "canonical_claw": canonical_claw,
                        "run": run_id,
                        "expected_tmux_session": tmux_sess,
                    },
                )
            )
    return rollup_rows, findings


def reconcile_payload_reports(payload: dict, config: dict) -> tuple:
    """Reconcile any observed claw_reports or heartbeats attached to an observe payload."""
    base_sessions = [r for r in (payload.get("sessions") or []) if isinstance(r, dict)]
    configured_hosts = {
        c.get("host") for c in (config.get("claws") or {}).values()
        if isinstance(c, dict) and isinstance(c.get("host"), str) and c.get("host")
    }
    all_rows = []
    all_findings = []
    seen_keys = set()
    seen_finding_keys = set()

    def add_finding(item: dict) -> None:
        fkey = (item.get("host"), item.get("title"))
        if fkey not in seen_finding_keys:
            seen_finding_keys.add(fkey)
            all_findings.append(item)

    for hb in payload.get("heartbeats") or []:
        if not isinstance(hb, dict):
            continue
        raw_host = hb.get("host") or hb.get("host_label")
        safe_raw_host = raw_host if isinstance(raw_host, str) and raw_host.strip() else None
        matched_host = safe_raw_host if safe_raw_host in configured_hosts else None
        effective_host = matched_host or safe_raw_host

        tmux_status = hb.get("tmux_status")
        if isinstance(tmux_status, str) and tmux_status and tmux_status != "ok":
            add_finding(
                finding(
                    "warning",
                    "observation",
                    f"heartbeat tmux status on {effective_host or 'host'} is {tmux_status}",
                    "Check tmux on the VPN host so claw sessions remain observable in heartbeats and roll-ups.",
                    owner("user", "config"),
                    host=effective_host,
                    evidence={"tmux_status": tmux_status},
                )
            )

        for miss in hb.get("missing_sessions") or []:
            if isinstance(miss, str) and miss.strip():
                add_finding(
                    finding(
                        "warning",
                        "observation",
                        f"configured claw session missing in heartbeat: {miss.strip()}",
                        "Restart the missing tmux session or update claw_sessions in the heartbeat config.",
                        owner("user", "config"),
                        host=effective_host,
                        evidence={"missing_session": miss.strip()},
                    )
                )

        reports = hb.get("recent_reports") or []
        if not isinstance(reports, list) or not reports:
            continue
        hb_sessions = []
        for s in hb.get("sessions") or []:
            if isinstance(s, dict):
                row = dict(s)
                if matched_host and not row.get("host_key") and not row.get("host"):
                    row["host_key"] = matched_host
                hb_sessions.append(row)
        # Never mix other hosts' base_sessions when matched_host is unknown.
        if matched_host is not None:
            scoped_base = [r for r in base_sessions if (r.get("host_key") or r.get("host")) == matched_host]
            candidate_sessions = scoped_base + hb_sessions
        else:
            candidate_sessions = hb_sessions
        rows, finds = reconcile_claw_reports(
            config,
            candidate_sessions,
            reports,
            host=matched_host,
            fallback_host=safe_raw_host,
        )
        for r in rows:
            dedup = (r.get("host"), r.get("observed_claw"), r.get("run"))
            if dedup not in seen_keys:
                seen_keys.add(dedup)
                all_rows.append(r)
        for f in finds:
            add_finding(f)

    direct_reports = payload.get("claw_reports") or []
    if isinstance(direct_reports, list) and direct_reports:
        by_host = defaultdict(list)
        for rep in direct_reports:
            if isinstance(rep, dict):
                rh = rep.get("host")
                safe_rh = rh if isinstance(rh, str) and rh.strip() else None
                by_host[safe_rh].append(rep)
        for rh, reps in sorted(by_host.items(), key=lambda kv: kv[0] or ""):
            matched_host = rh if rh in configured_hosts else None
            scoped_base = (
                [r for r in base_sessions if (r.get("host_key") or r.get("host")) == matched_host]
                if matched_host is not None
                else ([] if rh is not None else base_sessions)
            )
            rows, finds = reconcile_claw_reports(
                config, scoped_base, reps, host=matched_host, fallback_host=rh
            )
            for r in rows:
                dedup = (r.get("host"), r.get("observed_claw"), r.get("run"))
                if dedup not in seen_keys:
                    seen_keys.add(dedup)
                    all_rows.append(r)
            for f in finds:
                add_finding(f)

    return all_rows, all_findings


def owner(kind: str, key: str | None = None) -> dict:
    return {"kind": kind, "key": key}


def mech_owner(mech: str, by_mech: dict, config: dict, live: set | None = None, issues: dict | None = None,
               discovery: bool = False) -> dict:
    """Owner of one Mech writer finding: the Mech's primary writer claw (`claw_for_mech`), else
    `user:unassigned-mech`.

    `discovery=True` marks net-new `add_records` discovery work for a `discover`-lane Mech, the only
    finding a discovery-only claw may own. Every other finding repairs or maintains existing PRs or records
    (failing checks, CI-failure cohorts, stale drafts, PR and issue backlogs, stalled or paused goals, idle
    Mechs outside discovery, watched-path retention). When the primary writer is discovery-only (through
    `mech_owner` config, pinned `mechs`, `cohort_mechs` or a catch-all), such a finding re-routes by role
    to the Mech's `stewardship_supervisor`, then `cycle_supervisor` claw, and otherwise to
    `user:unassigned-mech`."""
    key = claw_for_mech(mech, by_mech, config, live, issues=issues)
    if key and not discovery and is_discovery_only_claw(config["claws"].get(key)):
        key = stewardship_claw_for_mech(mech, config, live=live)
    return owner("claw", key) if key else owner("user", "unassigned-mech")


def discover_lane_writer(mech: str, by_mech: dict, config: dict, live: set | None = None,
                         issues: dict | None = None) -> str | None:
    """The discovery-only claw that stays a `discover`-lane Mech's only writer while `mech_owner` re-routes the
    Mech's stale-draft, stall, paused-goal and watched-path findings away from it, else None. Whoever receives
    those findings must not become a second writer: it closes obsolete drafts, reports and hands work back, and
    never advances or pushes to another session's branch (the brief lists the Mech as triage-only)."""
    if not has_role_routing(config) or mech_lane_label(mech, config, issues=issues) != "discover":
        return None
    key = claw_for_mech(mech, by_mech, config, live, issues=issues)
    return key if key and is_discovery_only_claw(config["claws"].get(key)) else None


def _handback_evidence(evidence: dict, writer: str) -> dict:
    """Evidence for a finding handed back to a discover-lane Mech's discovery writer (see `discover_lane_writer`)."""
    return dict(evidence, mode="discover", triage_only=True, writer_claw=writer)


def cycle_routing_config(mech: object, config: dict) -> dict:
    """The config that routes a gated Mech's stalled or paused goal, stale drafts and watched paths (#139, #145): the
    routing without the goal-cycle export (`without_cycle`) when the export gates the Mech and places it in a stage, so
    the cycle's lane cap never gives that work to another claw than without the export, and a discovery-only claw that
    is the Mech's only writer without the export still gets it handed back. The config itself for an ungated Mech (the
    two route alike) and for a cycle-blocked one, which keeps no writer."""
    gate = cycle_gate(mech, config)
    return without_cycle(config) if gate is not None and not gate.get("blocked") else config


def _writer_handback(evidence: dict, writer: str, mech: str, config: dict, issues: dict | None) -> tuple:
    """(role text, evidence) for a finding handed back to `writer`, the discovery-only claw that is the Mech's only
    writer in the routing the finding follows (`cycle_routing_config`). While the goal cycle's lane cap holds the Mech
    out of the `discover` lane (#139), `writer` is its only writer without the export: the evidence keeps the capped
    lane as `mode` with `lane_without_cycle`, and has no `triage_only`, because the brief's Triage-only Mechs rule
    would forbid the stage work the cap gives the Mech (its idle stage action goes to a claw that may do it)."""
    lane = mech_lane_label(mech, config, issues=issues)
    if lane == "discover":
        return "this discover-lane Mech's only writer", _handback_evidence(evidence, writer)
    return ("this Mech's only writer without the goal-cycle export",
            dict(evidence, mode=lane, lane_without_cycle="discover", writer_claw=writer))


def config_findings(config: dict) -> list:
    """Configuration errors that would misroute work."""
    out = []
    raw_held = config.get("held_mechs")
    if isinstance(raw_held, str) and held_mechs_list(config):
        out.append(finding("warning", "observation", f"held_mechs is a string; holding it as the one-item list {held_mechs_list(config)!r}",
                           "Write held_mechs as a list of Mech names.", owner("user", "config")))
    elif raw_held is not None and (
        not isinstance(raw_held, list)
        or any(not isinstance(m, str) or not m.strip() or m.strip() == "*" for m in raw_held)
    ):
        out.append(finding("warning", "observation", "held_mechs must be a list of explicit non-empty Mech names",
                           "Set held_mechs to a list of Mech names (not '*') or [].", owner("user", "config")))
    for mech, key in sorted(config["mech_owner"].items()):
        if key not in config["claws"]:
            out.append(finding("warning", "observation", f"mech_owner names unknown claw {key!r} for {mech}",
                               "Fix the config; the Mech falls back to the default ownership rules.", owner("user", "config"), mech=mech))
        elif not is_writer_claw(config["claws"][key]):
            out.append(finding("warning", "observation", f"mech_owner assigns {mech} to non-writer claw {key!r}",
                               "Assign a supervisor claw or add a supervisor role; the Mech falls back to default writer routing.",
                               owner("user", "config"), mech=mech))
        elif is_discovery_only_claw(config["claws"][key]):
            out.append(finding("warning", "observation", f"mech_owner assigns {mech} to discovery-only claw {key!r}",
                               "A discovery-only claw never owns repair or maintenance findings, so the Mech's failing-PR, CI, "
                               "stale-draft and backlog work goes to its stewardship or cycle supervisor claw (else the user), "
                               "and a pinned Mech gets no discovery findings either. Use cohort_mechs for discovery scope, or "
                               "assign a stewardship or cycle supervisor claw.",
                               owner("user", "config"), mech=mech))
        if is_held_mech(mech, config):
            out.append(finding("warning", "observation", f"held_mechs includes {mech}, which is also configured in mech_owner",
                               "Remove the Mech from mech_owner while it is held, or remove it from held_mechs to resume delegation.",
                               owner("user", "config"), mech=mech))
    opt_in = config["thresholds"].get("discover_ignores_issue_backlog")
    if not isinstance(opt_in, bool):
        out.append(finding("warning", "observation", "thresholds.discover_ignores_issue_backlog must be a boolean",
                           "Set it to true or false; any other value is treated as false.", owner("user", "config")))
    roles_by_host = defaultdict(lambda: defaultdict(list))
    tmux_by_host = defaultdict(lambda: defaultdict(list))
    brief_dir_by_host = defaultdict(lambda: defaultdict(list))
    pinned_by_mech = defaultdict(list)
    role_mech_claims = defaultdict(lambda: defaultdict(list))
    for key, claw in sorted(config["claws"].items()):
        if not isinstance(claw, dict) or not claw.get("host"):
            out.append(finding("warning", "observation", f"claw {key!r} has no host", "Set its host in the config.", owner("user", "config")))
            continue
        raw_mechs = claw.get("mechs")
        if raw_mechs is not None and (not isinstance(raw_mechs, list) or any(not isinstance(m, str) or not m.strip() for m in raw_mechs)):
            out.append(finding("warning", "observation", f"claw {key!r} mechs must be a list of non-empty strings",
                               "Set mechs to a list of Mech names, ['*'], or [].", owner("user", "config")))
        raw_cohort = claw.get("cohort_mechs")
        if raw_cohort is not None:
            if not isinstance(raw_cohort, list) or any(not isinstance(m, str) or not m.strip() or m.strip() == "*" for m in raw_cohort):
                out.append(finding("warning", "observation", f"claw {key!r} cohort_mechs must be a list of explicit non-empty Mech names (not '*')",
                                   "Set cohort_mechs to explicit Mech names or omit it.", owner("user", "config")))
            if not (is_writer_claw(claw) and (set(claw_roles(claw)) & SUPERVISOR_ROLES)):
                out.append(finding("warning", "observation", f"claw {key!r} sets cohort_mechs without a supervisor role",
                                   "cohort_mechs only applies to supervisor claws; add a supervisor role or remove cohort_mechs.",
                                   owner("user", "config")))
            if raw_mechs is not None and isinstance(raw_mechs, list) and len(claw_mechs(claw)) > 0:
                out.append(finding("warning", "observation", f"claw {key!r} sets both cohort_mechs and non-empty mechs",
                                   "Use cohort_mechs with mechs: [] (or omitted) for role-scoped cohorts, or mechs alone for pinned ownership.",
                                   owner("user", "config")))
            if isinstance(raw_cohort, list) and not raw_cohort:
                out.append(finding("warning", "observation", f"claw {key!r} sets cohort_mechs to [], which scopes it to no Mechs",
                                   "List the cohort's Mech names, or omit cohort_mechs to keep the role's default scope.",
                                   owner("user", "config")))
        pinned_names = sorted({m for m in claw_mechs(claw) if m != "*"}) if is_writer_claw(claw) else []
        if pinned_names and is_discovery_only_claw(claw):
            out.append(finding("warning", "observation", f"claw {key!r} pins {', '.join(pinned_names)} to a discovery-only claw",
                               "A discovery-only claw never owns repair or maintenance findings, so these Mechs' failing-PR, CI, "
                               "stale-draft and backlog work goes to their stewardship or cycle supervisor claw (else the user), "
                               "and pinned Mechs get no discovery findings either. Use cohort_mechs for discovery scope, or pin "
                               "the Mechs to a stewardship or cycle supervisor claw.", owner("user", "config")))
        if "closure_steward" in claw_roles(claw) and is_discovery_only_claw(claw):
            out.append(finding("warning", "observation", f"claw {key!r} combines closure_steward with discovery-only writer roles",
                               "Closure findings maintain existing PRs, so they never route to a discovery-only claw and this "
                               "claw gets none; give closure_steward to a claw without discovery_supervisor as its only "
                               "supervisor role.", owner("user", "config")))
        raw_closure = claw.get("closure_mechs")
        if raw_closure is not None and (not isinstance(raw_closure, list) or any(not isinstance(m, str) or not m.strip() for m in raw_closure)):
            out.append(finding("warning", "observation", f"claw {key!r} closure_mechs must be a list of non-empty strings",
                               "Set closure_mechs to a list of Mech names, ['*'], or [].", owner("user", "config")))
        raw_cohorts = claw.get("accept_infra_cohorts")
        if raw_cohorts is not None and not isinstance(raw_cohorts, bool):
            out.append(finding("warning", "observation", f"claw {key!r} accept_infra_cohorts must be a boolean",
                               "Set accept_infra_cohorts to true or false, or omit it.", owner("user", "config")))
        raw_merge = claw.get("merge_authority")
        if raw_merge is not None:
            if raw_merge not in MERGE_AUTHORITY_VALUES:
                out.append(finding("warning", "observation", f"claw {key!r} merge_authority must be one of {sorted(MERGE_AUTHORITY_VALUES)}",
                                   "Fix or omit merge_authority; until then its briefs keep the no-merge rule.", owner("user", "config")))
            elif "closure_steward" not in claw_roles(claw):
                out.append(finding("warning", "observation", f"claw {key!r} has merge_authority without the closure_steward role",
                                   "merge_authority only applies to a closure_steward claw; add the role or remove the field.", owner("user", "config")))
            elif set(claw_roles(claw)) & SUPERVISOR_ROLES:
                out.append(finding("warning", "observation", f"claw {key!r} has merge_authority but also a writer role",
                                   "A claw that opens PRs must not merge them; give merge_authority only to a closure_steward claw "
                                   "without supervisor roles. Until then its briefs keep the no-merge rule.", owner("user", "config")))
        raw_tmux = claw.get("tmux_session")
        if raw_tmux is not None and not valid_tmux_session_name(raw_tmux):
            out.append(finding("warning", "observation", f"claw {key!r} tmux_session must be a valid session name",
                               "Set tmux_session to match ^[A-Za-z0-9_][A-Za-z0-9_-]*$ or omit it.", owner("user", "config")))
        eff_tmux = _claw_effective_tmux_session(claw)
        if eff_tmux:
            tmux_by_host[claw["host"]][eff_tmux].append(key)
        raw_brief_dir = claw.get("brief_dir")
        if raw_brief_dir is not None:
            if not isinstance(raw_brief_dir, str) or not raw_brief_dir.strip():
                out.append(finding("warning", "observation", f"claw {key!r} brief_dir must be a non-empty string",
                                   "Set brief_dir to a unique directory path for this claw or omit it.", owner("user", "config")))
            else:
                brief_dir_by_host[claw["host"]][_normalize_brief_dir(raw_brief_dir)].append(key)
        raw_roles = claw.get("roles")
        if raw_roles is not None:
            if not isinstance(raw_roles, list) or any(not isinstance(r, str) or not r.strip() for r in raw_roles):
                out.append(finding("warning", "observation", f"claw {key!r} roles must be a list of non-empty strings",
                                   f"Use roles from {sorted(KNOWN_CLAW_ROLES)}.", owner("user", "config")))
            for role in claw_roles(claw):
                if role not in KNOWN_CLAW_ROLES:
                    out.append(finding("warning", "observation", f"claw {key!r} names unknown role {role!r}",
                                       f"Use roles from {sorted(KNOWN_CLAW_ROLES)}.", owner("user", "config")))
                else:
                    roles_by_host[claw["host"]][role].append(key)
                    if role in SUPERVISOR_ROLES:
                        for mech in sorted({m for m in claw_role_scope(claw) if m != "*"}):
                            role_mech_claims[role][mech].append(key)
        if is_writer_claw(claw):
            for mech in sorted({m for m in claw_mechs(claw) if m != "*"}):
                pinned_by_mech[mech].append(key)
    for host, role_map in sorted(roles_by_host.items()):
        for role, keys in sorted(role_map.items()):
            if len(keys) >= 2:
                if role in SUPERVISOR_ROLES:
                    group = [config["claws"][k] for k in keys]
                    all_explicit = all(_has_explicit_disjoint_scope(c) for c in group)
                    all_sets = [set(claw_role_scope(c)) for c in group]
                    disjoint = all_explicit and sum(len(s) for s in all_sets) == len(set().union(*all_sets))
                    # An infra catch-all (a '*' scope, or one that accepts infra cohorts) is never exempt: the same
                    # predicate decides routing, where two same-host catch-alls leave an infra-lane Mech unassigned.
                    infra_catch_alls = ([k for k in keys if is_infra_catch_all(config["claws"][k])]
                                        if role == "infrastructure_supervisor" else [])
                    if disjoint and not infra_catch_alls:
                        continue
                else:
                    infra_catch_alls = []
                action = ("Give at most one claw per host each role, or give same-host supervisor claws explicit, "
                          "non-wildcard, pairwise-disjoint Mech scopes.")
                evidence = None
                if len(infra_catch_alls) >= 2:
                    action = (f"{', '.join(infra_catch_alls)} are all infrastructure catch-alls, so an infra-lane Mech outside every "
                              "explicit cohort_mechs goes to user:unassigned-mech. Keep one catch-all per host: set "
                              "accept_infra_cohorts: false on the others. A claw whose scope is '*' (mechs ['*'], or mechs "
                              "omitted on a claw that also holds a cycle, discovery or stewardship role) stays a catch-all "
                              "whatever accept_infra_cohorts says, so give it explicit cohort_mechs or remove its "
                              "infrastructure_supervisor role.")
                    evidence = {"infra_catch_alls": infra_catch_alls}
                out.append(finding("warning", "observation", f"host {host!r} assigns role {role!r} to multiple claws ({', '.join(keys)})",
                                   action, owner("user", "config"), host=host, evidence=evidence))
    for mech, keys in sorted(pinned_by_mech.items()):
        if len(keys) >= 2 and mech not in config["mech_owner"]:
            out.append(finding("warning", "observation", f"pinned ownership for {mech} is claimed by multiple claws ({', '.join(sorted(keys))})",
                               "List the Mech in at most one writer claw's mechs list or disambiguate with mech_owner.",
                               owner("user", "config"), mech=mech))
    for role, mech_map in sorted(role_mech_claims.items()):
        for mech, keys in sorted(mech_map.items()):
            if len(keys) >= 2:
                out.append(finding("warning", "observation", f"role {role!r} assigns {mech} to multiple claws ({', '.join(sorted(keys))})",
                                   "Keep explicit cohort_mechs/mechs pairwise disjoint across all claws sharing a supervisor role (including across hosts).",
                                   owner("user", "config"), mech=mech))
    for key, claw in sorted(config["claws"].items()):
        if not isinstance(claw, dict) or not claw.get("host"):
            continue
        for mech in claw_cohort_mechs(claw):
            owner_key = config["mech_owner"].get(mech)
            owner_is_writer = owner_key in config["claws"] and is_writer_claw(config["claws"][owner_key])
            pinned = sorted(pinned_by_mech.get(mech, ()))
            primary = owner_key if owner_is_writer else (pinned[0] if len(pinned) == 1 else None)
            # A discovery-only primary writer keeps none of the Mech's repair or maintenance findings: `mech_owner`
            # re-routes them by role (`stewardship_claw_for_mech`). They can reach this entry only if that re-route
            # picks this claw when it is the only live one, which rules out a held Mech, a claw without a stewardship
            # or cycle role and an ambiguous explicit scope; a live claw ahead of it in that order still takes them.
            reroute_action = None
            if (primary and is_discovery_only_claw(config["claws"].get(primary))
                    and stewardship_claw_for_mech(mech, config, live={key}) == key):
                reroute_action = (f"{primary!r} is discovery-only, so this cohort entry may still receive {mech}'s re-routed "
                                  "repair and maintenance findings (any live stewardship or cycle claw ahead of it in the "
                                  f"re-route order takes them first), while {primary!r} gets no findings for {mech}; "
                                  "remove one of them.")
            pinned_elsewhere = [k for k in pinned if k != key]
            if pinned_elsewhere:
                out.append(finding("warning", "observation",
                                   f"claw {key!r} cohort_mechs includes {mech}, which mechs pins to {', '.join(pinned_elsewhere)}",
                                   reroute_action or "Pinned mechs win in every lane, so this cohort entry never routes; remove one of them.",
                                   owner("user", "config"), mech=mech))
            if owner_is_writer:
                out.append(finding("warning", "observation",
                                   f"claw {key!r} cohort_mechs includes {mech}, which mech_owner assigns to {owner_key!r}",
                                   reroute_action or "mech_owner wins in every lane, so this cohort entry never routes; remove one of them.",
                                   owner("user", "config"), mech=mech))
            if is_held_mech(mech, config):
                out.append(finding("warning", "observation", f"claw {key!r} cohort_mechs includes held Mech {mech}",
                                   "A held Mech gets no writer work, so this cohort entry never routes; remove it from "
                                   "cohort_mechs or from held_mechs.", owner("user", "config"), mech=mech))
    for host, sess_map in sorted(tmux_by_host.items()):
        for sess_name, keys in sorted(sess_map.items()):
            if len(keys) >= 2:
                out.append(finding("warning", "observation", f"host {host!r} assigns tmux_session {sess_name!r} to multiple claws ({', '.join(keys)})",
                                   "Give each claw its own tmux_session so reports and sessions map one-to-one.", owner("user", "config"), host=host))
    for host, bdir_map in sorted(brief_dir_by_host.items()):
        for bdir, keys in sorted(bdir_map.items()):
            if len(keys) >= 2:
                out.append(finding("warning", "observation", f"host {host!r} assigns brief_dir {bdir!r} to multiple claws ({', '.join(keys)})",
                                   "Give each claw its own brief_dir so run reports never collide or become unattributed.", owner("user", "config"), host=host))
    return out


# --------------------------------------------------------------------------- goal-cycle status (read-only)

# The canonical goal-cycle owner exports its state as JSON (culturebotai-claw:
# "kg-microbe-workflows cycle-status-export", contract "cycle-status-export", producer schema_version 1, as
# defined by kg_microbe_progress.cycle_status and schema/cycle-status-export.yaml 1.0.0). XMechBay reads that
# documented JSON contract without importing the producer and pins below every closed set it validates. The
# envelope (top-level keys, exporter, runs, the observed_at cross-check and state_revision) is validated strictly:
# any violation fails the whole export closed. Each repository row is validated on its own, so a malformed, stale
# or future row blocks only its own Mech. Export warnings are advisory: counted and reported, never gated on.
# Activation is explicit: the config key "cycle_status_json" or "--cycle-status-json" on observe, plan and
# verify-binding (the flag wins). Without either, fleet-ops behaves exactly as before.
CYCLE_STATUS_SCHEMA_VERSION = 1
CYCLE_STATUS_EXPORT_NAME = "cycle-status-export"
CYCLE_STATUS_MAX_BYTES = 4 * 1024 * 1024
CYCLE_STATUS_DEFAULT_MAX_AGE_HOURS = 6
# add_records discovery only (#136): the default bound on the age of a row's oldest observation, and how the
# configured refresh command (cycle_status_refresh_command, an argv list run without a shell) is judged. The
# producer exits 0 (ok), 2 (partial) or 3 (warnings) after writing an export and 1 when it wrote nothing; a refresh
# must also have rewritten the export file since it started (CYCLE_REFRESH_MTIME_SLACK_NS for coarse file clocks).
CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES = 30
CYCLE_REFRESH_OK_EXIT_CODES = (0, 2, 3)
CYCLE_REFRESH_TIMEOUT_SECONDS = 300
CYCLE_REFRESH_MTIME_SLACK_NS = 2_000_000_000
CYCLE_REFRESH_ARG_RE = re.compile(r"[\x00-\x1f\x7f]")
# Gate keys derived from the clock, the latest refresh and the discovery bound: plain plan and verify-binding
# compare gates without them, so non-discovery work keeps the cycle_status_max_age_hours bound (#136).
CYCLE_DISCOVERY_FRESHNESS_KEYS = frozenset({"discovery", "routing", "discovery_evidence_at", "discovery_evidence_fresh"})
CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS = 60
CYCLE_STATUS_RUN_FILE = "cycle_status.json"
# Written by observe last, only with an active export: binds findings.json to the run's cycle_status.json (#133).
CYCLE_BINDING_RUN_FILE = "cycle_binding.json"
# The producer's documents nest at most 6 containers deep; deeper JSON is refused before any recursive step (#137).
CYCLE_STATUS_MAX_DEPTH = 32
# Written into an existing plan/ when a later plan of the same run is refused; verify-binding then fails.
PLAN_STALE_FILE = "STALE"
# Producer schema_version 1 enums (closed).
CS_ROW_STATES = ("ok", "not_initialized", "state_invalid")
CS_ERROR_CODES = (
    "ledger_absent", "unreadable_ledger", "unreadable_status", "identity_mismatch",
    "unsupported_ledger_schema", "malformed_ledger", "workflow_pin_mismatch",
    "unsupported_parent_version", "cycle_version_conflict", "invalid_cycle",
    "stage_out_of_range", "stage_key_mismatch", "mandatory_stage_not_enabled",
    "closure_policy_mismatch", "invalid_observation", "future_observation",
)
CS_HEARTBEAT_OBSERVATIONS = ("current", "stale", "missing", "future")
CS_PHASES = (
    "assessment", "unavailable", "requires_migration", "blocked", "waiting", "awaiting_native_acceptance",
    "ready_to_dispatch", "requires_intervention", "closure_blocked", "awaiting_closure_receipt", "unknown",
)
CS_BLOCKER_CODES = (
    "none", "closure_repairs_exhausted", "agent_busy", "composer_unavailable", "working_tree_changes",
    "goal_cancelled", "goal_identity_changed", "review_required", "repository_freshness_hold",
)
CS_TICK_BLOCKERS = ("repository_freshness_hold", "unknown")
CS_HOLD_REASONS = (
    "held_phase", "latest_tick_held_phase", "repository_freshness_hold", "stop_requested",
    "policy_notification_required", "legacy_migration_required",
)
CS_STAGE_KEYS = (
    "open_issue_triage", "add_records", "causal_graphs", "protein_examples", "record_review",
    "resolve_review_findings", "infrastructure",
)
CS_APPLICABILITY = ("enabled", "blocked", "not_applicable", "unknown")
CS_PR_LIMIT_SOURCES = (
    "not_applicable_parent_version", "default", "manifest", "archived_stage1_scope", "invalid_frozen_scope",
)
CS_INVENTORY_STATES = (
    "frozen", "invalid", "absent", "pending_freshness", "not_applicable_parent_version", "not_required_parent_2_0",
)
CS_BUDGET_STATES = (
    "not_applicable_parent_version", "not_started", "unobservable", "unused", "consumed", "no_verified_closure",
    "invalid",
)
CS_OBLIGATION_STATUSES = ("verified", "pending", "unknown", "not_required")
CS_OBLIGATION_REASONS = (
    "host_unobserved", "not_observed", "not_collected", "durability_alert", "durability_unknown",
    "durability_invalid", "no_change_closure", "parent_version",
)
CS_REMOTE_STEPS = (
    "commit_and_push_pr", "independent_adversarial_review", "make_issues", "address_issues",
    "independent_rereview", "verify_checks", "merge", "delete_branch.remote",
)
CS_LOCAL_STEPS = ("delete_branch.local", "delete_worktree", "checkout_ready", "session_durability")
# Run-scoped warning codes ("CODE:RUN_KEY" or "CODE:RUN_KEY/REPOSITORY_KEY"). requested_key_unsupervised carries
# only the requested repository key and no_rows_selected nothing. Warnings are advisory: an item matching none of
# these forms is counted as unrecognized (under a sanitized code, never echoed), and no warning gates anything.
CS_RUN_WARNING_CODES = (
    "row_not_initialized", "row_state_invalid", "frozen_scope_invalid", "verified_budget_invalid",
    "stale_observation", "held", "durability_alert", "durability_unverified", "local_cleanup_unverifiable",
    "supervisor_heartbeat_missing", "supervisor_heartbeat_stale", "supervisor_heartbeat_future",
)
CS_WARNING_RE = re.compile(
    r"(?:(?:%s):[0-9a-f]{24}(?:/[a-z][a-z0-9_-]*)?|requested_key_unsupervised:[a-z][a-z0-9_-]*|no_rows_selected)\Z"
    % "|".join(CS_RUN_WARNING_CODES))
CS_WARNING_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
# Stage 1 first, with evidence: add_records discovery needs this cycle's verified stage-1 closure with a valid triage
# budget (or a pinned cycle that has no stage-1 evidence), and no stage-1 inventory left invalid or pending. An
# "absent" inventory past stage 1 is normal (the producer reads only the current cycle's archive) and is accepted.
CS_STAGE1_BUDGET_OK = ("consumed", "unused", "not_applicable_parent_version")
CS_STAGE1_INVENTORY_INCOMPLETE = ("invalid", "pending_freshness")
CS_TOP_KEYS = frozenset({
    "schema_version", "export", "exported_at", "observed_at", "state_revision", "exporter", "network",
    "complete", "warnings", "runs", "unsupervised_repository_keys", "repositories",
})
CS_ROW_KEYS = frozenset({
    "repository_key", "run_key", "state", "error_code", "cycle", "parent_version", "stage", "stage_key",
    "stage_count", "mandatory_stage", "applicability", "stage_plan", "status", "pinning", "effective_profile_hash",
    "workflow_sha256", "open_pr_limit", "stage1_inventory_status", "stage1_budget_state", "closure_obligations",
    "revision", "observed_at",
})
CS_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?\+00:00\Z")
CS_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
CS_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
CS_RUN_KEY_RE = re.compile(r"[0-9a-f]{24}\Z")
CS_REPOSITORY_KEY_RE = re.compile(r"[a-z][a-z0-9_-]*\Z")
CS_SEMVER_RE = re.compile(r"\d+\.\d+\.\d+\Z")
# XMechBay's own closure-obligation names (CLOSURE_OBLIGATION_STATES) stay in role briefs, which do not read
# the export. Everything derived from the export uses the canonical ObligationStatus names; the mapping is:
# pending -> pending, unverified_offline -> unknown with reason host_unobserved, verified -> verified. The
# canonical not_required (a step a no-change closure or an older cycle does not perform) has no XMechBay name.
CLOSURE_OBLIGATION_CANONICAL = {
    "pending": ("pending", None), "unverified_offline": ("unknown", "host_unobserved"), "verified": ("verified", None),
}
CANONICAL_OBLIGATION_NOTE = (
    "Closure-obligation states read from the export use its canonical names (`verified`, `pending`, `unknown`, "
    "`not_required`, with a reason); XMechBay's `unverified_offline` is canonical `unknown` with reason "
    "`host_unobserved`, and `pending` and `verified` keep their names."
)


class CycleStatusError(ValueError):
    """A goal-cycle status export that cannot be trusted; `code` is one closed XMechBay error code."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


class PlanRefused(RuntimeError):
    """plan will not emit dispatch commands for a run whose goal-cycle binding no longer holds."""


def _cycle_names(raw) -> list:
    """Explicit Mech names from a config list (a lone string counts as a one-item list); '*', empty and non-string
    entries are dropped."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    for m in raw:
        if isinstance(m, str):
            name = m.strip()
            if name and name != "*" and name not in out:
                out.append(name)
    return out


def cycle_excluded_list(config: dict) -> list:
    """Mech names explicitly kept outside goal-cycle gating via top-level `cycle_excluded_mechs` (a pinned
    specialist, say), as configured; a lone string counts as a one-item list (`cycle_config_findings` warns about it)."""
    return _cycle_names(config.get("cycle_excluded_mechs"))


def cycle_excluded_set(config: dict) -> set:
    return {m.casefold() for m in cycle_excluded_list(config)}


def cycle_gated_list(config: dict) -> list | None:
    """The canary scope: Mech names in top-level `cycle_gated_mechs`, the only Mechs an active export gates (every
    other Mech then routes exactly as without an export). None gates every Mech: the key is absent or null, or its
    value cannot narrow gating safely (not a list or string, a '*' entry, or no valid name at all, such as []), which
    fails closed to gating everything (`cycle_config_findings` warns). A lone string counts as a one-item list."""
    raw = config.get("cycle_gated_mechs")
    if raw is None or not isinstance(raw, (str, list)):
        return None
    if isinstance(raw, list) and any(isinstance(m, str) and m.strip() == "*" for m in raw):
        return None
    return _cycle_names(raw) or None


def _cycle_list_has_invalid(raw) -> bool:
    return raw is not None and not isinstance(raw, str) and (
        not isinstance(raw, list) or any(not isinstance(m, str) or not m.strip() or m.strip() == "*" for m in raw))


def cycle_config_findings(config: dict, known_mechs) -> list:
    """Findings about the goal-cycle config keys, raised only while an export is active (without one these keys change
    nothing): malformed `cycle_excluded_mechs` or `cycle_gated_mechs`, a bad max-age threshold, a discovery bound that
    is not positive or exceeds the non-discovery bound, a missing or malformed `cycle_status_refresh_command` (#136),
    and listed names that match no observed or configured Mech (case-insensitively)."""
    if not isinstance(config.get("_cycle"), dict):
        return []
    out = []
    raw_excluded = config.get("cycle_excluded_mechs")
    if isinstance(raw_excluded, str) and cycle_excluded_list(config):
        out.append(finding("warning", "observation",
                           f"cycle_excluded_mechs is a string; excluding it as the one-item list {cycle_excluded_list(config)!r}",
                           "Write cycle_excluded_mechs as a list of Mech names.", owner("user", "config")))
    elif _cycle_list_has_invalid(raw_excluded):
        out.append(finding("warning", "observation", "cycle_excluded_mechs must be a list of explicit non-empty Mech names",
                           "Set cycle_excluded_mechs to a list of Mech names (not '*') or []; until then only its valid "
                           "names are excluded, and every other Mech stays gated by the goal-cycle status.",
                           owner("user", "config")))
    raw_gated = config.get("cycle_gated_mechs")
    gated = cycle_gated_list(config)
    if isinstance(raw_gated, str) and gated:
        out.append(finding("warning", "observation",
                           f"cycle_gated_mechs is a string; gating it as the one-item list {gated!r}",
                           "Write cycle_gated_mechs as a list of Mech names.", owner("user", "config")))
    elif raw_gated is not None and gated is None:
        out.append(finding("warning", "observation",
                           "cycle_gated_mechs names no Mech it can gate (not a list of Mech names, '*' or empty), so every "
                           "Mech is gated",
                           "List the canary Mechs by name (not '*'), or remove the key (or set it to null) to gate every Mech "
                           "on purpose.", owner("user", "config")))
    elif _cycle_list_has_invalid(raw_gated):
        out.append(finding("warning", "observation", "cycle_gated_mechs must be a list of explicit non-empty Mech names",
                           f"Fix or remove the invalid entries; until then only {gated!r} are gated.", owner("user", "config")))
    max_age = config["thresholds"].get("cycle_status_max_age_hours")
    if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) or not max_age > 0 or max_age == float("inf"):
        out.append(finding("warning", "observation", "thresholds.cycle_status_max_age_hours must be a positive number",
                           f"Set it to a positive number of hours; until then {CYCLE_STATUS_DEFAULT_MAX_AGE_HOURS} h applies.",
                           owner("user", "config")))
    # #136: the discovery bound is positive and never looser than the bound for all other work.
    discovery_age = config["thresholds"].get("cycle_status_discovery_max_age_minutes")
    other_minutes = cycle_status_max_age_hours(config) * 60
    applies = f"until then {cycle_status_discovery_max_age_minutes(config):g} min applies to add_records discovery."
    if not _cycle_positive_number(discovery_age):
        out.append(finding("warning", "observation",
                           "thresholds.cycle_status_discovery_max_age_minutes must be a positive number",
                           f"Set it to a positive number of minutes, at most the non-discovery bound ({other_minutes:g} min); "
                           + applies, owner("user", "config")))
    elif discovery_age > other_minutes:
        out.append(finding("warning", "observation",
                           f"thresholds.cycle_status_discovery_max_age_minutes ({discovery_age:g}) exceeds the non-discovery "
                           f"bound thresholds.cycle_status_max_age_hours ({other_minutes:g} min)",
                           f"Set it to at most {other_minutes:g} min; " + applies, owner("user", "config")))
    # #136: discovery dispatch refreshes the export first, so without a usable refresh command no discovery is routed.
    if config.get("cycle_status_refresh_command") is None:
        out.append(finding("warning", "observation",
                           "cycle_status_refresh_command is not configured: no Mech gets add_records discovery work",
                           "Set cycle_status_refresh_command to the argv (a list of strings, run without a shell in the "
                           "config's directory) that regenerates the export at the path fleet-ops reads (cycle_status_json, "
                           "or the --cycle-status-json path given to plan), then re-run observe and plan. Every discovery "
                           "dispatch runs it first; until it is set, all other work is routed and dispatched as usual.",
                           owner("user", "config")))
    elif cycle_refresh_command(config) is None:
        out.append(finding("warning", "observation",
                           "cycle_status_refresh_command must be a non-empty list of non-empty strings without control "
                           "characters",
                           "Write it as an argv list (no shell; the first item is the program), then re-run observe and plan; "
                           "until then no Mech gets add_records discovery work, and all other work is unaffected.",
                           owner("user", "config")))
    known = {m.strip().casefold() for m in known_mechs if isinstance(m, str) and m.strip()}
    known |= {m.casefold() for m in configured_mech_names(config)}
    for key, names, effect in (
            ("cycle_excluded_mechs", cycle_excluded_list(config), "stays gated by the goal-cycle status"),
            ("cycle_gated_mechs", gated or [], "is not gated: it routes as without an export")):
        out += [finding("warning", "observation", f"{key} names {name!r}, which matches no known Mech",
                        f"Check the name against the fleet manifest; until it matches, the intended Mech {effect}.",
                        owner("user", "config"))
                for name in names if name.casefold() not in known]
    return out


def cycle_status_max_age_hours(config: dict) -> float:
    raw = (config.get("thresholds") or {}).get("cycle_status_max_age_hours")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not raw > 0 or raw == float("inf"):
        return CYCLE_STATUS_DEFAULT_MAX_AGE_HOURS
    return raw


def _cycle_positive_number(value) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0
            and value != float("inf"))


def cycle_status_discovery_max_age_minutes(config: dict) -> float:
    """The add_records discovery bound in minutes (#136): thresholds.cycle_status_discovery_max_age_minutes when it is a
    positive number no larger than the non-discovery bound, else the smaller of the default (30) and that bound."""
    other = cycle_status_max_age_hours(config) * 60
    raw = (config.get("thresholds") or {}).get("cycle_status_discovery_max_age_minutes")
    if not _cycle_positive_number(raw) or raw > other:
        return min(CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES, other)
    return raw


def cycle_refresh_command(config: dict) -> list | None:
    """The configured cycle_status_refresh_command (#136) as an argv list, or None when it is absent or unusable: it
    must be a non-empty list of non-empty strings without control characters, the first not blank. It is run without
    a shell, with the config's directory as its working directory."""
    raw = config.get("cycle_status_refresh_command")
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], str) or not raw[0].strip():
        return None
    if any(not isinstance(arg, str) or not arg or CYCLE_REFRESH_ARG_RE.search(arg) for arg in raw):
        return None
    return list(raw)


def config_fingerprint(config: dict) -> str:
    """SHA-256 of the canonical JSON of the loaded config (defaults merged), without private `_` keys."""
    public = {k: v for k, v in config.items() if not (isinstance(k, str) and k.startswith("_"))}
    canonical = json.dumps(public, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cycle_status_setting(cli_path, config: dict) -> dict | None:
    """The explicit activation, or None when neither `--cycle-status-json` nor `cycle_status_json` is given."""
    if cli_path is not None:
        return {"path": Path(os.path.expanduser(str(cli_path))), "error": None, "from_flag": True}
    raw = config.get("cycle_status_json")
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return {"path": resolve_path(config, raw.strip()), "error": None}
    return {"path": None, "error": ("setting_invalid", "cycle_status_json must be a non-empty path string")}


def _read_cycle_status_bytes(path: Path) -> bytes:
    """Read a regular file without following a symlink (the file or its immediate parent), at most the size bound."""
    target = Path(path)
    if not target.is_absolute():
        target = Path.cwd() / target
    try:
        parent = os.lstat(target.parent)
    except OSError as error:
        raise CycleStatusError("unreadable", f"cannot inspect the export's directory ({error.strerror})")
    if stat.S_ISLNK(parent.st_mode) and not (target.parent in MACOS_ROOT_SYMLINKS and parent.st_uid == 0):
        raise CycleStatusError("symlink", "the export's directory is a symlink; pass the real path")
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        raise CycleStatusError("missing", "the configured export file does not exist")
    except OSError as error:
        raise CycleStatusError("unreadable", f"cannot inspect the export ({error.strerror})")
    if stat.S_ISLNK(info.st_mode):
        raise CycleStatusError("symlink", "the export is a symlink; pass the real file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise CycleStatusError("symlink", "the export is a symlink; pass the real file")
        raise CycleStatusError("unreadable", f"cannot open the export ({error.strerror})")
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise CycleStatusError("unreadable", "the export is not a regular file")
        if opened.st_size > CYCLE_STATUS_MAX_BYTES:
            raise CycleStatusError("too_large", f"the export exceeds {CYCLE_STATUS_MAX_BYTES} bytes")
        chunks, size = [], 0
        while size <= CYCLE_STATUS_MAX_BYTES:
            chunk = os.read(fd, min(65536, CYCLE_STATUS_MAX_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > CYCLE_STATUS_MAX_BYTES:
            raise CycleStatusError("too_large", f"the export exceeds {CYCLE_STATUS_MAX_BYTES} bytes")
        return b"".join(chunks)
    except OSError as error:
        raise CycleStatusError("unreadable", f"cannot read the export ({error.strerror})")
    finally:
        os.close(fd)


def _cs_pairs(pairs: list) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise CycleStatusError("not_json", "duplicate object key")
        out[key] = value
    return out


def _cs_constant(name: str):
    raise CycleStatusError("not_json", "non-finite number")


def _cs_too_deep(value, limit: int) -> bool:
    """True when JSON containers nest more than `limit` deep (the top-level container is depth 1); iterative, so
    any depth is measured without recursion."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return False


def parse_cycle_status_json(raw: bytes):
    """Strict JSON: UTF-8, no duplicate keys, no NaN or Infinity, and containers nested at most
    CYCLE_STATUS_MAX_DEPTH deep (deeper JSON is a schema_violation, so no later recursive step can overflow)."""
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_cs_pairs, parse_constant=_cs_constant)
    except CycleStatusError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise CycleStatusError("not_json", "the export is not valid JSON")
    if _cs_too_deep(doc, CYCLE_STATUS_MAX_DEPTH):
        raise CycleStatusError("schema_violation", f"JSON nested deeper than {CYCLE_STATUS_MAX_DEPTH} levels")
    return doc


def _cs_fail(where: str, what: str):
    raise CycleStatusError("schema_violation", f"{where}: {what}")


def _cs_obj(value, where: str, keys, nullable: bool = False):
    if value is None and nullable:
        return None
    if not isinstance(value, dict):
        _cs_fail(where, "must be an object")
    if set(value) != set(keys):
        _cs_fail(where, "keys differ from the closed schema")
    return value


def _cs_enum(value, allowed, where: str, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or value not in allowed:
        _cs_fail(where, "value outside the documented closed set")


def _cs_int(value, where: str, lo=None, hi=None, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if type(value) is not int or (lo is not None and value < lo) or (hi is not None and value > hi):
        _cs_fail(where, "must be an integer in range")


def _cs_bool(value, where: str, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if type(value) is not bool:
        _cs_fail(where, "must be a boolean")


def _cs_text(value, pattern, where: str, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or not pattern.fullmatch(value):
        _cs_fail(where, "does not match the documented pattern")


def _cs_time(value, where: str, nullable: bool = False):
    """The exporter's one timestamp form (UTC isoformat, "+00:00", no or six fractional digits)."""
    if value is None and nullable:
        return None
    _cs_text(value, CS_TIMESTAMP_RE, where)
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        _cs_fail(where, "is not a valid timestamp")


def _cs_list(value, where: str) -> list:
    if not isinstance(value, list):
        _cs_fail(where, "must be a list")
    return value


def _cs_obligation(item, where: str, steps) -> None:
    _cs_obj(item, where, ("step", "required", "status", "reason", "evidence_at", "observed_at"))
    _cs_enum(item["step"], steps, f"{where}.step")
    _cs_bool(item["required"], f"{where}.required")
    _cs_enum(item["status"], CS_OBLIGATION_STATUSES, f"{where}.status")
    _cs_enum(item["reason"], CS_OBLIGATION_REASONS, f"{where}.reason", nullable=True)
    _cs_time(item["evidence_at"], f"{where}.evidence_at", nullable=True)
    _cs_time(item["observed_at"], f"{where}.observed_at", nullable=True)


def _cs_ok_row(row: dict, where: str) -> None:
    _cs_int(row["cycle"], f"{where}.cycle", lo=1)
    _cs_text(row["parent_version"], CS_SEMVER_RE, f"{where}.parent_version")
    _cs_int(row["stage"], f"{where}.stage", lo=0, hi=7)
    _cs_enum(row["stage_key"], CS_STAGE_KEYS, f"{where}.stage_key", nullable=True)
    _cs_int(row["stage_count"], f"{where}.stage_count", lo=4, hi=7)
    _cs_bool(row["mandatory_stage"], f"{where}.mandatory_stage")
    applicability = _cs_obj(row["applicability"], f"{where}.applicability", ("value", "reason_recorded"), nullable=True)
    if applicability is not None:
        _cs_enum(applicability["value"], CS_APPLICABILITY, f"{where}.applicability.value")
        _cs_bool(applicability["reason_recorded"], f"{where}.applicability.reason_recorded")
    for index, entry in enumerate(_cs_list(row["stage_plan"], f"{where}.stage_plan")):
        here = f"{where}.stage_plan[{index}]"
        _cs_obj(entry, here, ("stage", "stage_key", "mandatory", "applicability"))
        _cs_int(entry["stage"], f"{here}.stage", lo=1, hi=7)
        _cs_enum(entry["stage_key"], CS_STAGE_KEYS, f"{here}.stage_key")
        _cs_bool(entry["mandatory"], f"{here}.mandatory")
        _cs_enum(entry["applicability"], CS_APPLICABILITY, f"{here}.applicability")
    status = _cs_obj(row["status"], f"{where}.status",
                     ("phase", "blocker_code", "awaiting_goal", "held", "hold_reasons", "stale", "latest_tick"))
    _cs_enum(status["phase"], CS_PHASES, f"{where}.status.phase")
    _cs_enum(status["blocker_code"], CS_BLOCKER_CODES, f"{where}.status.blocker_code")
    _cs_bool(status["awaiting_goal"], f"{where}.status.awaiting_goal")
    _cs_bool(status["held"], f"{where}.status.held")
    for index, reason in enumerate(_cs_list(status["hold_reasons"], f"{where}.status.hold_reasons")):
        _cs_enum(reason, CS_HOLD_REASONS, f"{where}.status.hold_reasons[{index}]")
    _cs_bool(status["stale"], f"{where}.status.stale")
    tick = _cs_obj(status["latest_tick"], f"{where}.status.latest_tick", ("phase", "blocker", "observed_at"), nullable=True)
    if tick is not None:
        _cs_enum(tick["phase"], CS_PHASES, f"{where}.status.latest_tick.phase")
        _cs_enum(tick["blocker"], CS_TICK_BLOCKERS, f"{where}.status.latest_tick.blocker", nullable=True)
        _cs_time(tick["observed_at"], f"{where}.status.latest_tick.observed_at")
    pinning = _cs_obj(row["pinning"], f"{where}.pinning",
                      ("parent_version", "is_current_parent", "pending_next_profile", "pending_parent_migration"))
    _cs_text(pinning["parent_version"], CS_SEMVER_RE, f"{where}.pinning.parent_version")
    for key in ("is_current_parent", "pending_next_profile", "pending_parent_migration"):
        _cs_bool(pinning[key], f"{where}.pinning.{key}")
    _cs_text(row["effective_profile_hash"], CS_SHA256_RE, f"{where}.effective_profile_hash", nullable=True)
    _cs_text(row["workflow_sha256"], CS_SHA256_RE, f"{where}.workflow_sha256", nullable=True)
    limit = _cs_obj(row["open_pr_limit"], f"{where}.open_pr_limit", ("value", "source", "frozen"))
    _cs_int(limit["value"], f"{where}.open_pr_limit.value", lo=1, hi=1000, nullable=True)
    _cs_enum(limit["source"], CS_PR_LIMIT_SOURCES, f"{where}.open_pr_limit.source")
    _cs_bool(limit["frozen"], f"{where}.open_pr_limit.frozen")
    inventory = _cs_obj(row["stage1_inventory_status"], f"{where}.stage1_inventory_status", ("issues", "prs"))
    for name, keys in (("issues", ("state", "count", "frozen_at", "sha256")),
                       ("prs", ("state", "count", "non_draft_count", "frozen_at", "sha256"))):
        here = f"{where}.stage1_inventory_status.{name}"
        part = _cs_obj(inventory[name], here, keys)
        _cs_enum(part["state"], CS_INVENTORY_STATES, f"{here}.state")
        _cs_int(part["count"], f"{here}.count", lo=0, nullable=True)
        if "non_draft_count" in part:
            _cs_int(part["non_draft_count"], f"{here}.non_draft_count", lo=0, nullable=True)
        _cs_time(part["frozen_at"], f"{here}.frozen_at", nullable=True)
        _cs_text(part["sha256"], CS_SHA256_RE, f"{here}.sha256", nullable=True)
    budget = _cs_obj(row["stage1_budget_state"], f"{where}.stage1_budget_state",
                     ("state", "selected_group_count", "limit_seconds", "started_at", "ended_at", "elapsed_seconds"))
    _cs_enum(budget["state"], CS_BUDGET_STATES, f"{where}.stage1_budget_state.state")
    for key in ("selected_group_count", "limit_seconds", "elapsed_seconds"):
        _cs_int(budget[key], f"{where}.stage1_budget_state.{key}", lo=0, nullable=True)
    for key in ("started_at", "ended_at"):
        _cs_time(budget[key], f"{where}.stage1_budget_state.{key}", nullable=True)
    closure = _cs_obj(row["closure_obligations"], f"{where}.closure_obligations", ("goal", "remote", "local"))
    goal = _cs_obj(closure["goal"], f"{where}.closure_obligations.goal", ("cycle", "stage", "parent_version"), nullable=True)
    if goal is not None:
        _cs_int(goal["cycle"], f"{where}.closure_obligations.goal.cycle", lo=1)
        # Stage 0 is the closure of adopted work before stage 1 (the supervisor accepts initial_stage 0).
        _cs_int(goal["stage"], f"{where}.closure_obligations.goal.stage", lo=0, hi=7)
        _cs_text(goal["parent_version"], CS_SEMVER_RE, f"{where}.closure_obligations.goal.parent_version")
    for side, steps in (("remote", CS_REMOTE_STEPS), ("local", CS_LOCAL_STEPS)):
        for index, item in enumerate(_cs_list(closure[side], f"{where}.closure_obligations.{side}")):
            _cs_obligation(item, f"{where}.closure_obligations.{side}[{index}]", steps)
    revision = _cs_obj(row["revision"], f"{where}.revision",
                       ("parent_revision", "repository_baseline_head", "freshness_fetched_head", "last_verified_head"))
    for key, value in revision.items():
        _cs_text(value, CS_GIT_SHA_RE, f"{where}.revision.{key}", nullable=True)
    _cs_time(row["observed_at"], f"{where}.observed_at")


def _cs_strip_observed_at(value):
    if isinstance(value, dict):
        return {key: _cs_strip_observed_at(item) for key, item in value.items() if key != "observed_at"}
    if isinstance(value, list):
        return [_cs_strip_observed_at(item) for item in value]
    return value


def cycle_state_revision(rows: list) -> str:
    """The producer's state_revision: SHA-256 of the canonical rows with every observed_at key removed."""
    canonical = json.dumps(_cs_strip_observed_at(rows), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _cs_row(row: dict, where: str) -> None:
    """One attributed row's closed shape: its key set, run_key and state, then either the ok-row schema or, for a row
    that is not ok, a closed error_code and no state at all."""
    _cs_obj(row, where, CS_ROW_KEYS)
    _cs_text(row["run_key"], CS_RUN_KEY_RE, f"{where}.run_key")
    _cs_enum(row["state"], CS_ROW_STATES, f"{where}.state")
    if row["state"] == "ok":
        if row["error_code"] is not None:
            _cs_fail(f"{where}.error_code", "must be null on an ok row")
        _cs_ok_row(row, where)
    else:
        _cs_enum(row["error_code"], CS_ERROR_CODES, f"{where}.error_code")
        if any(row[key] is not None for key in CS_ROW_KEYS - {"repository_key", "run_key", "state", "error_code"}):
            _cs_fail(where, "a row that is not ok carries no state")


def _cs_check_observed_at(envelope, rows: list) -> None:
    """The envelope's observed_at is the producer's oldest observation over every row whose state is ok (null without
    one), including ok rows this reader rejects. When a row's state or an ok row's observed_at cannot be read, that row
    may hold the oldest observation, so the envelope then only has to be no later than every readable one."""
    readable, unsure = [], False
    for row in rows:
        state = row.get("state")
        if not isinstance(state, str) or state not in CS_ROW_STATES:
            unsure = True
            continue
        if state != "ok":
            continue
        stamp = row.get("observed_at")
        try:
            if not isinstance(stamp, str) or not CS_TIMESTAMP_RE.fullmatch(stamp):
                raise ValueError(stamp)
            readable.append(datetime.fromisoformat(stamp))
        except ValueError:
            unsure = True
    oldest = min(readable) if readable else None
    claimed = None if envelope is None else datetime.fromisoformat(envelope)
    if unsure:
        consistent = oldest is None or (claimed is not None and claimed <= oldest)
    else:
        consistent = claimed == oldest
    if not consistent:
        _cs_fail("observed_at", "must be the oldest ok row's observation (null without one)")


def validate_cycle_status(doc) -> list:
    """Validate the closed schema_version 1 envelope strictly (CycleStatusError) and each row on its own.

    Returns one entry per row of `repositories`: None, or that row's {"code": "schema_violation", "detail"}, which
    blocks only the row's Mech. The envelope covers the top-level keys, exporter, network, complete, runs,
    unsupervised_repository_keys, the observed_at cross-check and the producer's own state_revision over the raw
    rows. A row that is not an object with a valid repository_key cannot be attributed to a Mech (it could hide a
    duplicate row), so it fails the document. `warnings` must be a list; its items are advisory
    (`classify_cycle_warnings`) and never fail the document."""
    if not isinstance(doc, dict):
        raise CycleStatusError("schema_violation", "the export must be a JSON object")
    version = doc.get("schema_version")
    if type(version) is not int or version != CYCLE_STATUS_SCHEMA_VERSION:
        raise CycleStatusError("unsupported_schema", f"schema_version must be {CYCLE_STATUS_SCHEMA_VERSION}")
    if doc.get("export") != CYCLE_STATUS_EXPORT_NAME:
        raise CycleStatusError("unsupported_schema", f"export must be {CYCLE_STATUS_EXPORT_NAME!r}")
    _cs_obj(doc, "export document", CS_TOP_KEYS)
    _cs_time(doc["exported_at"], "exported_at")
    _cs_time(doc["observed_at"], "observed_at", nullable=True)
    _cs_text(doc["state_revision"], CS_SHA256_RE, "state_revision")
    exporter = _cs_obj(doc["exporter"], "exporter", ("package_version", "known_parent_version", "known_parent_sha256"))
    if not isinstance(exporter["package_version"], str):
        _cs_fail("exporter.package_version", "must be a string")
    _cs_text(exporter["known_parent_version"], CS_SEMVER_RE, "exporter.known_parent_version")
    _cs_text(exporter["known_parent_sha256"], CS_SHA256_RE, "exporter.known_parent_sha256")
    _cs_enum(doc["network"], ("none",), "network")
    _cs_bool(doc["complete"], "complete")
    _cs_list(doc["warnings"], "warnings")
    for index, run in enumerate(_cs_list(doc["runs"], "runs")):
        _cs_obj(run, f"runs[{index}]", ("run_key", "supervisor"))
        _cs_text(run["run_key"], CS_RUN_KEY_RE, f"runs[{index}].run_key")
        sup = _cs_obj(run["supervisor"], f"runs[{index}].supervisor", ("heartbeat_at", "running", "stop_requested", "observation"))
        _cs_time(sup["heartbeat_at"], f"runs[{index}].supervisor.heartbeat_at", nullable=True)
        _cs_bool(sup["running"], f"runs[{index}].supervisor.running", nullable=True)
        _cs_bool(sup["stop_requested"], f"runs[{index}].supervisor.stop_requested")
        _cs_enum(sup["observation"], CS_HEARTBEAT_OBSERVATIONS, f"runs[{index}].supervisor.observation")
    for index, key in enumerate(_cs_list(doc["unsupervised_repository_keys"], "unsupervised_repository_keys")):
        _cs_text(key, CS_REPOSITORY_KEY_RE, f"unsupervised_repository_keys[{index}]")
    rows = _cs_list(doc["repositories"], "repositories")
    problems = []
    for index, row in enumerate(rows):
        where = f"repositories[{index}]"
        if not isinstance(row, dict) or not isinstance(row.get("repository_key"), str) \
                or not CS_REPOSITORY_KEY_RE.fullmatch(row["repository_key"]):
            _cs_fail(where, "a row that is not an object with a valid repository_key cannot be attributed to a Mech")
        try:
            _cs_row(row, where)
        except CycleStatusError as error:
            problems.append({"code": "schema_violation", "detail": error.detail})
        else:
            problems.append(None)
    _cs_check_observed_at(doc["observed_at"], rows)
    if cycle_state_revision(rows) != doc["state_revision"]:
        raise CycleStatusError("revision_mismatch", "state_revision differs from the export's own rows")
    return problems


def cycle_status_freshness(doc: dict, problems: list, now: datetime, max_age_hours: float) -> list:
    """Clock checks after `validate_cycle_status`; returns the per-row problems with stale and future rows added.

    The whole document fails closed (CycleStatusError) when exported_at is older than the bound, when exported_at or
    the envelope's observed_at is more than 60 s in the future, or when it has a stale ok row and no fresh one. A row
    is stale when the producer marks it so (status.stale, its own bound) or its observed_at is older than the bound,
    and future when its observed_at or latest tick is more than 60 s ahead; either blocks only that row's Mech. A
    fresh row is an ok row with neither problem nor a schema problem."""
    limit = max_age_hours * 3600

    def age(value: str) -> float:
        return (now - datetime.fromisoformat(value)).total_seconds()

    for label in ("exported_at", "observed_at"):
        if doc[label] is not None and age(doc[label]) < -CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS:
            raise CycleStatusError("future", f"{label} is in the future")
    if age(doc["exported_at"]) > limit:
        raise CycleStatusError("stale", f"exported_at is older than {max_age_hours:g} h")
    out = list(problems)
    fresh = stale = 0
    for index, row in enumerate(doc["repositories"]):
        if out[index] is not None or row["state"] != "ok":
            continue
        tick = row["status"]["latest_tick"]
        if age(row["observed_at"]) < -CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS or (
                tick is not None and age(tick["observed_at"]) < -CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS):
            out[index] = {"code": "future", "detail": "observed_at or the latest tick is in the future"}
        elif row["status"]["stale"]:
            out[index] = {"code": "stale", "detail": "the producer marks the row stale"}
            stale += 1
        elif age(row["observed_at"]) > limit:
            out[index] = {"code": "stale", "detail": f"observed_at is older than {max_age_hours:g} h"}
            stale += 1
        else:
            fresh += 1
    if stale and not fresh:
        raise CycleStatusError("stale", "no ok row is fresh: every ok row is stale or unusable")
    return out


def cycle_row_evidence_at(row: dict) -> str:
    """The oldest observation time in a validated ok row (#136): its own observed_at (the supervisor's last observation
    of the repository, the ledger's last_observed_at), its latest tick's observed_at (status.json, which the producer
    may report older than the row in the middle of a sweep) and each closure obligation's observed_at (a session
    durability observation). These are the keys state_revision leaves out: the times that age while the reported state
    stays the same. exported_at is not one of them (every export rewrites it without a new observation), nor are the
    event times evidence_at, frozen_at, started_at and ended_at, which say when something happened, not when it was
    last seen."""
    stamps = [row["observed_at"]]
    tick = row["status"]["latest_tick"]
    if tick is not None:
        stamps.append(tick["observed_at"])
    closure = row["closure_obligations"]
    stamps += [item["observed_at"] for side in ("remote", "local") for item in closure[side]
               if item["observed_at"] is not None]
    return min(stamps, key=datetime.fromisoformat)


def cycle_discovery_evidence(doc: dict, problems: list, now: datetime, max_age_minutes: float) -> list:
    """Per row, for add_records discovery (#136): None for a row that is not ok or has a problem, else {"at": its oldest
    observation (`cycle_row_evidence_at`), "fresh": that observation is at most max_age_minutes old at `now`}."""
    out = []
    for index, row in enumerate(doc["repositories"]):
        if problems[index] is not None or row["state"] != "ok":
            out.append(None)
            continue
        at = cycle_row_evidence_at(row)
        out.append({"at": at, "fresh": (now - datetime.fromisoformat(at)).total_seconds() <= max_age_minutes * 60})
    return out


def read_cycle_status(setting: dict, config: dict, now: datetime | None = None) -> dict:
    """Read, validate and age-check the export once. Never raises for its content: an untrustworthy export comes
    back with valid False and a closed error code (every gated Mech is then blocked); a usable one carries
    `row_problems`, one entry per row, each None or the problem that blocks that row's Mech, and `row_evidence`,
    each row's oldest observation and whether it is fresh enough for add_records discovery at `read_at` (#136)."""
    path = setting.get("path")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    state = {"source": Path(path).name if path else None, "valid": False, "error": None, "document": None,
             "row_problems": None, "row_evidence": None, "read_at": now.isoformat()}
    try:
        if setting.get("error"):
            raise CycleStatusError(*setting["error"])
        doc = parse_cycle_status_json(_read_cycle_status_bytes(path))
        problems = validate_cycle_status(doc)
        problems = cycle_status_freshness(doc, problems, now, cycle_status_max_age_hours(config))
        evidence = cycle_discovery_evidence(doc, problems, now, cycle_status_discovery_max_age_minutes(config))
    except CycleStatusError as error:
        state["error"] = {"code": error.code, "detail": error.detail}
        return state
    except RecursionError:  # unreachable after the depth bound; kept so content can never raise (#137)
        state["error"] = {"code": "schema_violation", "detail": "JSON nested too deeply to validate"}
        return state
    state.update(valid=True, document=doc, row_problems=problems, row_evidence=evidence)
    return state


def classify_cycle_warnings(warnings: list) -> dict:
    """Export warnings are advisory: counted by code, never gated on. An item matching none of the documented forms is
    counted as unrecognized under its sanitized code prefix (or "(malformed)"); its text is never echoed."""
    known, unknown = Counter(), Counter()
    for item in warnings:
        if isinstance(item, str) and CS_WARNING_RE.fullmatch(item):
            known[item.split(":", 1)[0]] += 1
            continue
        code = item.split(":", 1)[0] if isinstance(item, str) else ""
        unknown[code if CS_WARNING_CODE_RE.fullmatch(code) else "(malformed)"] += 1
    return {"total": len(warnings), "codes": dict(sorted(known.items())), "unrecognized": dict(sorted(unknown.items()))}


def open_non_draft_bounds(repo_data) -> tuple:
    """(lower, upper) bounds of a repository's open non-draft PRs from the observed backlog, or (None, None)."""
    if not isinstance(repo_data, dict) or repo_data.get("error"):
        return None, None
    prs = [p for p in (repo_data.get("prs") or []) if isinstance(p, dict)]
    total = repo_data.get("open_prs")
    if type(total) is not int or total < 0:
        return None, None
    lower = sum(1 for p in prs if p.get("draft") is False)
    unsure = sum(1 for p in prs if not isinstance(p.get("draft"), bool))
    return lower, lower + unsure + max(total - len(prs), 0)


def _cycle_obligation_label(item: dict) -> str:
    return f"{item['side']}.{item['step']}={item['status']}" + (f" ({item['reason']})" if item.get("reason") else "")


def _cycle_gate(mech: str, entries: list, view: dict, doc: dict | None, unsupervised: set, issues: dict,
                config: dict) -> dict:
    """One Mech's gate. `entries` are its export rows as (row, problem, evidence) triples, the problem being None or the
    row's own schema, stale or future problem (which blocks only this Mech), and the evidence None or the row's oldest
    observation with its add_records discovery freshness (`cycle_discovery_evidence`)."""
    key = mech.casefold()
    rows = [entry[0] for entry in entries]
    gate = {"mech": mech, "repository_key": rows[0]["repository_key"] if rows else None, "export_rows": len(rows),
            "gated": True, "blocked": False, "reason": None, "detail": None, "row_state": None, "stage_key": None,
            "stage": None, "cycle": None, "status": None, "blocker_code": None, "latest_tick": None,
            "tick_unknown": False, "held_by_supervisor": False, "hold_reasons": [], "stale": None,
            "awaiting_goal": None, "mandatory": None, "applicability": None, "open_pr_limit": None,
            "open_non_draft": None, "pr_limit_reached": None, "closure_goal": None, "held_obligations": [],
            "current_goal_pending": 0, "closure_hold": False, "stage1": None, "stage1_evidence": None,
            "new_work": False, "discovery_eligible": False, "discovery_evidence_at": None,
            "discovery_evidence_fresh": None, "discovery": False, "routing": ""}
    row, problem, evidence = entries[0] if len(entries) == 1 else (None, None, None)
    readable = row is not None and (problem or {}).get("code") != "schema_violation"
    if readable:
        gate["row_state"] = row["state"]
    if readable and row["state"] == "ok":
        status = row["status"]
        closure = row["closure_obligations"]
        open_items = [dict(item, side=side) for side in ("remote", "local") for item in closure[side]
                      if item["status"] in ("pending", "unknown")]
        # Before the first verified closure (goal null) the exporter lists the current goal's own steps as plain
        # pending: that is the goal's work, not a blocked closure, so it is reported but holds nothing (otherwise the
        # PR that closes the goal could never start). Unknown steps, pending steps with a reason (a durability alert)
        # and every open step of a verified predecessor closure hold the goal.
        held = [item for item in open_items
                if closure["goal"] is not None or item["status"] == "unknown" or item.get("reason") is not None]
        tick = status["latest_tick"]
        inventory = row["stage1_inventory_status"]
        stage1 = {"budget": row["stage1_budget_state"]["state"], "issues": inventory["issues"]["state"],
                  "prs": inventory["prs"]["state"]}
        gate.update(stage_key=row["stage_key"], stage=row["stage"], cycle=row["cycle"], status=status["phase"],
                    blocker_code=status["blocker_code"],
                    latest_tick=None if tick is None else {"phase": tick["phase"], "blocker": tick["blocker"]},
                    # A latest tick the supervisor could not classify fails closed: no discovery or new work.
                    tick_unknown=tick is not None and (tick["phase"] == "unknown" or tick["blocker"] == "unknown"),
                    held_by_supervisor=status["held"], hold_reasons=list(status["hold_reasons"]),
                    stale=status["stale"], awaiting_goal=status["awaiting_goal"], mandatory=row["mandatory_stage"],
                    applicability=(row["applicability"] or {}).get("value"), open_pr_limit=dict(row["open_pr_limit"]),
                    closure_goal=closure["goal"], closure_hold=bool(held),
                    current_goal_pending=len(open_items) - len(held),
                    held_obligations=[{k: item[k] for k in ("side", "step", "status", "reason")} for item in held],
                    stage1=stage1,
                    discovery_evidence_at=(evidence or {}).get("at"),
                    discovery_evidence_fresh=(evidence or {}).get("fresh"),
                    stage1_evidence=(None if row["stage_key"] in (None, "open_issue_triage") else
                                     stage1["budget"] in CS_STAGE1_BUDGET_OK
                                     and stage1["issues"] not in CS_STAGE1_INVENTORY_INCOMPLETE
                                     and stage1["prs"] not in CS_STAGE1_INVENTORY_INCOMPLETE))
    # Ungating order: a held Mech, then an excluded one, then (with cycle_gated_mechs set) any Mech outside the list.
    if is_held_mech(mech, config):
        gate.update(gated=False, routing="held (config)")
        return gate
    if key in set(view["excluded"]):
        gate.update(gated=False, routing="excluded (config)")
        return gate
    gated_only = view.get("gated_only")
    if gated_only is not None and key not in set(gated_only):
        gate.update(gated=False, routing="not gated (cycle_gated_mechs)")
        return gate

    def blocked(reason: str, detail: str | None = None) -> dict:
        gate.update(blocked=True, reason=reason, detail=detail, routing=f"blocked: {reason}")
        return gate

    if doc is None:
        return blocked("export_unusable", (view.get("error") or {}).get("code"))
    if not rows:
        return blocked("unsupervised" if key in unsupervised else "no_row")
    if len(rows) > 1:
        return blocked("ambiguous_rows", f"{len(rows)} rows share this repository key")
    if not readable:
        return blocked("row_invalid", problem["detail"])
    if row["state"] != "ok":
        return blocked(f"row_{row['state']}", row["error_code"])
    if problem is not None:
        return blocked(f"row_{problem['code']}", problem["detail"])
    if gate["status"] == "unknown":
        return blocked("phase_unknown")
    if gate["stage_key"] is None:
        if row["stage"] == 0:
            return blocked("pre_stage_1", "stage 0: the cycle is closing adopted work before stage 1")
        reasons = ", ".join(gate["hold_reasons"]) or "no hold reason"
        return blocked("no_stage", f"stage {row['stage']} is outside the pinned stage plan ({reasons})")
    limit = row["open_pr_limit"]
    repo_data = issues.get(mech) if mech in issues else next(
        (v for k, v in issues.items() if isinstance(k, str) and k.casefold() == key), None)
    lower, upper = open_non_draft_bounds(repo_data)
    gate["open_non_draft"] = lower if lower is not None and lower == upper else None
    if limit["value"] is not None:
        reached = (True if lower is not None and lower >= limit["value"]
                   else False if upper is not None and upper < limit["value"] else None)
    elif limit["source"] == "not_applicable_parent_version":
        reached = False  # the pinned cycle defines no open-PR limit
    else:
        reached = None  # an invalid frozen scope: the limit is unknown, so fail closed
    stage1_ok = gate["stage1_evidence"] is not False
    new_work = (not gate["closure_hold"] and not gate["held_by_supervisor"] and not gate["tick_unknown"]
                and reached is False)
    discovery = (new_work and gate["stage_key"] == "add_records" and gate["applicability"] == "enabled"
                 and stage1_ok)
    # #136: add_records discovery also needs the row's oldest observation within the discovery bound when it is read,
    # and a refresh command that every discovery dispatch runs first. Neither touches the Mech's other work (new_work).
    eligible = discovery
    fresh = gate["discovery_evidence_fresh"] is True
    refresh_ok = cycle_refresh_command(config) is not None
    discovery = eligible and fresh and refresh_ok
    if discovery:
        routing = "discovery allowed"
    else:
        parts = ["add_records paused" if gate["stage_key"] == "add_records" else f"{gate['stage_key']} work only"]
        if gate["stage_key"] == "add_records" and gate["applicability"] != "enabled":
            parts.append(f"applicability {gate['applicability']}")
        if gate["stage_key"] == "add_records" and not stage1_ok:
            parts.append(f"Stage-1 evidence unverified ({cycle_stage1_text(gate)})")
        if gate["closure_hold"]:
            parts.append("closure held")
        if gate["held_by_supervisor"]:
            parts.append("supervisor hold")
        if gate["tick_unknown"]:
            parts.append("latest supervisor tick unknown")
        if reached is True:
            parts.append("open-PR limit reached")
        elif reached is None:
            parts.append("open-PR limit unknown" if limit["value"] is None else "open non-draft PR count unobserved")
        if eligible and not fresh:
            parts.append(f"cycle evidence older than the {view['discovery_max_age_minutes']:g}-min discovery bound")
        if eligible and not refresh_ok:
            parts.append("no valid cycle_status_refresh_command")
        routing = "; ".join(parts)
    gate.update(pr_limit_reached=reached, new_work=new_work, discovery_eligible=eligible, discovery=discovery,
                routing=routing)
    return gate


def build_cycle_view(state: dict, config: dict, known_mechs, issues: dict | None) -> dict:
    """Per-Mech goal-cycle gates from one read of the export (`read_cycle_status`). The view is JSON-serializable:
    observe keeps it in the run as cycle_status.json, the binding that plan and verify-binding check and recommend
    reuses."""
    doc = state.get("document") if state.get("valid") else None
    warnings = classify_cycle_warnings(doc["warnings"]) if doc else None
    gated_only = cycle_gated_list(config)
    view = {
        "schema_version": 1, "source": state.get("source"), "valid": doc is not None, "error": state.get("error"),
        "state_revision": doc["state_revision"] if doc else None, "config_fingerprint": config_fingerprint(config),
        "exported_at": doc["exported_at"] if doc else None, "observed_at": doc["observed_at"] if doc else None,
        "complete": doc["complete"] if doc else None, "export_warnings": warnings["total"] if warnings else None,
        "warning_codes": warnings["codes"] if warnings else None,
        "unrecognized_warnings": warnings["unrecognized"] if warnings else None,
        "max_age_hours": cycle_status_max_age_hours(config),
        "discovery_max_age_minutes": cycle_status_discovery_max_age_minutes(config), "read_at": state.get("read_at"),
        "refresh_command_configured": cycle_refresh_command(config) is not None,
        "excluded": sorted(cycle_excluded_set(config)),
        "gated_only": None if gated_only is None else sorted({m.casefold() for m in gated_only}),
        "mechs": {}, "unmatched_rows": [],
    }
    problems = state.get("row_problems") or []
    evidence = state.get("row_evidence") or []
    entries = defaultdict(list)
    for index, row in enumerate((doc or {}).get("repositories", [])):
        entries[row["repository_key"]].append((row, problems[index] if index < len(problems) else None,
                                               evidence[index] if index < len(evidence) else None))
    unsupervised = set((doc or {}).get("unsupervised_repository_keys") or ())
    names = ({m.strip() for m in known_mechs if isinstance(m, str) and m.strip()} | set(cycle_excluded_list(config))
             | set(gated_only or ()))
    seen = set()
    for mech in sorted(names, key=lambda m: (m.casefold(), m)):
        if mech.casefold() in seen:
            continue
        seen.add(mech.casefold())
        view["mechs"][mech] = _cycle_gate(mech, entries.get(mech.casefold(), []), view, doc, unsupervised,
                                          issues or {}, config)
    view["unmatched_rows"] = sorted(key for key in entries if key not in seen)
    return view


def known_mech_names(payload: dict, issues: dict | None) -> set:
    """Every Mech the run observed: canonical (manifest) Mechs, backlog repositories and Mech sessions."""
    names = {m for m in (payload.get("canonical_mechs") or []) if isinstance(m, str) and m}
    names |= {m for m in (issues or {}) if isinstance(m, str) and m}
    return names | set(mech_sessions(payload.get("sessions")))


_CYCLE_MISSING_GATE = {"gated": True, "blocked": True, "reason": "no_gate", "discovery": False, "new_work": False,
                       "routing": "blocked: no_gate", "stage_key": None}


def cycle_gate(mech: object, config: dict) -> dict | None:
    """The Mech's goal-cycle gate, or None when no export is active or the view marks the Mech ungated (held,
    excluded, or outside `cycle_gated_mechs`). A Mech the view does not know is blocked unless the view's
    `cycle_gated_mechs` scope leaves it out: routing never assumes a stage it has not read."""
    view = config.get("_cycle")
    if not isinstance(view, dict) or not isinstance(mech, str) or not mech.strip():
        return None
    key = mech.strip().casefold()
    for name, gate in (view.get("mechs") or {}).items():
        if isinstance(name, str) and name.casefold() == key and isinstance(gate, dict):
            return gate if gate.get("gated") else None
    gated_only = view.get("gated_only")
    if isinstance(gated_only, list) and key not in set(gated_only):
        return None
    return dict(_CYCLE_MISSING_GATE, mech=mech.strip())


def cycle_blocks_writer(mech: object, config: dict) -> bool:
    """True when an active export cannot place the Mech in a canonical stage, so writer routing that depends on
    cycle state is blocked for it (fail closed, never an assumed stage 1)."""
    gate = cycle_gate(mech, config)
    return bool(gate and gate.get("blocked"))


def cycle_allows_discovery(mech: object, config: dict) -> bool:
    """True when nothing in the goal cycle keeps the Mech from add_records discovery work now: no gate, or a gate with
    `discovery` (its cycle state allows it, its evidence is within the discovery bound and a refresh command exists)."""
    gate = cycle_gate(mech, config)
    return gate is None or gate.get("discovery") is True


def cycle_allows_discovery_lane(mech: object, config: dict) -> bool:
    """True when the Mech's canonical cycle state allows the `discover` lane (`discovery_eligible`). The discovery
    bound and the refresh command (#136) pause discovery work itself but never move the lane, so the Mech's other
    findings (stale drafts, stalls, watched paths, the issue backlog) route exactly as with fresh evidence."""
    gate = cycle_gate(mech, config)
    return gate is None or gate.get("discovery_eligible", gate.get("discovery")) is True


def cycle_capped_mode(mech: str, issues: dict | None, config: dict) -> str:
    """`mech_mode` capped by the goal cycle: backlog never puts a Mech in the `discover` lane while its canonical
    stage, closure obligations, supervisor hold or open-PR limit rule discovery out; it is `steward` instead."""
    mode = mech_mode(mech, (issues or {}).get(mech), config["thresholds"])
    if mode == "discover" and not cycle_allows_discovery_lane(mech, config):
        return "steward"
    return mode


def cycle_held_obligations_text(gate: dict, open_goal: bool = True) -> str:
    """The obligations that hold the goal, and (open_goal) how many of the current goal's own steps are pending."""
    parts = [_cycle_obligation_label(i) for i in gate.get("held_obligations") or []]
    if open_goal and gate.get("current_goal_pending"):
        parts.insert(0, f"current goal not yet closed ({gate['current_goal_pending']} steps pending, not a hold)")
    return ", ".join(parts) or "none"


def cycle_stage1_text(gate: dict) -> str:
    """The stage-1 evidence the export reports: the budget state and any inventory left invalid or pending."""
    stage1 = gate.get("stage1") or {}
    parts = [f"budget {stage1.get('budget')}"]
    for name, label in (("issues", "issue"), ("prs", "PR")):
        if stage1.get(name) in CS_STAGE1_INVENTORY_INCOMPLETE:
            parts.append(f"{label} inventory {stage1.get(name)}")
    return ", ".join(parts)


def cycle_stage_action(gate: dict) -> str:
    """The action for an idle gated Mech whose canonical state rules out discovery and new goals."""
    key = gate.get("stage_key")
    parts = [f"The canonical goal cycle has this Mech at the `{key}` stage."]
    if key == "open_issue_triage":
        parts.append("Stage 1 first: do only open-issue triage and the open-PR maintenance the pinned cycle includes; "
                     "no source discovery, add_records or new record PRs.")
    elif key != "add_records":
        parts.append("Propose or continue that stage's goal only; no source discovery or add_records.")
    elif gate.get("applicability") != "enabled":
        parts.append(f"Its applicability is `{gate.get('applicability')}`: start no add_records.")
    if key == "add_records" and gate.get("stage1_evidence") is False:
        parts.append(f"Its stage-1 evidence is missing or invalid ({cycle_stage1_text(gate)}): start no add_records "
                     "discovery until the cycle supervisor verifies this cycle's stage-1 closure.")
    if gate.get("discovery_eligible") and gate.get("discovery_evidence_fresh") is not True:
        parts.append(f"Its goal-cycle evidence (oldest observation {gate.get('discovery_evidence_at')}) was older than the "
                     "add_records discovery bound when read: start no add_records discovery until the export is refreshed "
                     "and observe and plan re-run.")
    if gate.get("discovery_eligible") and gate.get("discovery_evidence_fresh") is True and not gate.get("discovery"):
        parts.append("No valid cycle_status_refresh_command is configured, so no dispatch can refresh the export first: "
                     "start no add_records discovery.")
    if gate.get("closure_hold"):
        parts.append(f"Closure obligations hold the goal ({cycle_held_obligations_text(gate, open_goal=False)}): finish and verify "
                     "them, and start no new goal or PR until they are verified.")
    if gate.get("held_by_supervisor"):
        parts.append(f"The cycle supervisor holds it ({', '.join(gate.get('hold_reasons') or ['held'])}): start no new goal.")
    if gate.get("tick_unknown"):
        tick = gate.get("latest_tick") or {}
        parts.append(f"The cycle supervisor's latest tick is unrecognized (phase {tick.get('phase')}, blocker "
                     f"{tick.get('blocker')}): start no new goal, discovery or PR.")
    limit = (gate.get("open_pr_limit") or {}).get("value")
    if gate.get("pr_limit_reached") is True:
        parts.append(f"Open non-draft PRs are at or above the canonical open-PR limit ({limit}): open no new PRs.")
    elif gate.get("pr_limit_reached") is None:
        parts.append("The open-PR limit check is unresolved (unobserved count or unknown limit): open no new PRs.")
    parts.append("Act on stage keys, never stage numbers.")
    return " ".join(parts)


def cycle_backlog_restriction(gate: dict | None) -> tuple | None:
    """(why, until, closing) when a gate that forbids new work leaves a gated Mech's backlog report, triage and close
    actions only (no split or new PR, no issue resolution): the cycle supervisor's hold, an unrecognized latest tick, a
    reached or unresolved open-PR limit, or closure obligations holding the goal, the first that applies in that order.
    These are exactly the gates that set `new_work` False. `closing` is True only for a closure hold, whose obligations
    may still need the failing PR that closes them fixed (such a PR's Mech is never in the `discover` lane, so this is
    never wider than without the export); stale drafts, stalled or paused goals and watched paths get report-only
    actions under every reason. None otherwise, and for an ungated or blocked Mech."""
    if not gate or gate.get("blocked"):
        return None
    if gate.get("held_by_supervisor"):
        return (f"The cycle supervisor holds this Mech ({', '.join(gate.get('hold_reasons') or ['held'])})",
                "until the hold is resolved", False)
    if gate.get("tick_unknown"):
        tick = gate.get("latest_tick") or {}
        return (f"The cycle supervisor's latest tick is unrecognized (phase {tick.get('phase')}, blocker "
                f"{tick.get('blocker')})", "until a tick is recognized again", False)
    limit = (gate.get("open_pr_limit") or {}).get("value")
    if gate.get("pr_limit_reached") is True:
        return (f"Open non-draft PRs are at or above the canonical open-PR limit ({limit})",
                "until the queue is below the limit", False)
    if gate.get("pr_limit_reached") is None:
        return ("The canonical open-PR limit check is unresolved (unobserved count or unknown limit)",
                "until it resolves below the limit", False)
    if gate.get("closure_hold"):
        return (f"Closure obligations hold the goal ({cycle_held_obligations_text(gate, open_goal=False)})",
                "until they are verified", True)
    return None


def _cycle_blocked_finding(name: str, gate: dict, evidence: dict) -> dict:
    reason, detail = gate["reason"], gate.get("detail")
    if reason == "pre_stage_1":
        title = (f"{name}: no canonical stage yet (stage 0, closing adopted work before stage 1); "
                 "cycle-dependent writer routing blocked")
        action = ("Let the cycle supervisor close the adopted work and start stage 1, then re-export and re-run observe; "
                  "no stage is assumed meanwhile.")
    elif reason == "no_stage":
        title = f"{name}: no canonical stage key ({detail}); cycle-dependent writer routing blocked"
        action = ("Resolve it through the cycle supervisor (for legacy_migration_required, migrate the legacy cycle), then "
                  "re-export and re-run observe; no stage is assumed meanwhile.")
    elif reason == "row_stale":
        title = f"{name}: canonical cycle state stale ({detail}); cycle-dependent writer routing blocked"
        action = ("Check that the cycle supervisor still observes this Mech, re-export, then re-run observe; other Mechs' "
                  "fresh rows are unaffected, and no stage is assumed meanwhile.")
    elif reason in ("no_row", "unsupervised"):
        title = f"{name}: canonical cycle state unusable ({reason}); cycle-dependent writer routing blocked"
        action = ("Add this Mech to a cycle supervisor's runtime and re-export, or keep it out of gating: list it in "
                  "cycle_excluded_mechs if it stays outside the goal cycle, or, for a canary, list only the canary Mechs "
                  "in cycle_gated_mechs. Then re-run observe; no stage is assumed meanwhile.")
    else:
        title = f"{name}: canonical cycle state unusable ({reason}); cycle-dependent writer routing blocked"
        action = ("Restore this Mech's row in the canonical export (or list the Mech in cycle_excluded_mechs if it is "
                  "outside the goal cycle), then re-run observe; no stage is assumed meanwhile.")
    return finding("warning", "observation", title, action, owner("user", "cycle-status"), mech=name,
                   evidence=dict(evidence, reason=reason, detail=detail))


def cycle_findings(config: dict, by_mech: dict, live: set | None = None, issues: dict | None = None) -> list:
    """Findings for an active export: an unusable export or row (fail closed), unrecognized (advisory) warnings, an
    excluded Mech the export still reports, closure and supervisor holds, an unrecognized latest tick, missing
    stage-1 evidence and a reached open-PR limit. Nothing when no export is active."""
    view = config.get("_cycle")
    if not isinstance(view, dict):
        return []
    mechs = sorted((view.get("mechs") or {}).items())
    gated = {name: gate for name, gate in mechs if gate.get("gated")}
    out = []
    unrecognized = view.get("unrecognized_warnings") or {}
    if unrecognized:
        out.append(finding("info", "observation",
                           f"goal-cycle export carries {sum(unrecognized.values())} unrecognized warnings "
                           f"({', '.join(sorted(unrecognized))}); advisory, nothing gated",
                           "Export warnings are advisory and never gate routing. Check whether the producer added a warning "
                           "form (then update XMechBay's pinned forms) or the export is damaged.",
                           owner("user", "cycle-status"),
                           evidence={"unrecognized": dict(unrecognized), "source": view.get("source")}))
    for name, gate in mechs:
        if gate.get("routing") == "excluded (config)" and gate.get("export_rows"):
            held = gate.get("held_by_supervisor")
            title = (f"{name}: excluded from goal-cycle gating, but the export reports it"
                     + (f" held by the cycle supervisor ({', '.join(gate.get('hold_reasons') or [])})" if held else ""))
            out.append(finding("warning", "observation", title,
                               "An excluded Mech routes as without an export, so its row (and any supervisor hold) is "
                               "ignored. If the goal cycle supervises this Mech, remove it from cycle_excluded_mechs; "
                               "otherwise stop supervising it there.", owner("user", "config"), mech=name,
                               evidence={"repository_key": gate.get("repository_key"), "rows": gate.get("export_rows"),
                                         "held_by_supervisor": held, "hold_reasons": gate.get("hold_reasons")}))
    if not view.get("valid"):
        error = view.get("error") or {}
        return out + [finding("critical", "observation",
                              f"goal-cycle status unusable ({error.get('code')}): cycle-dependent writer routing blocked "
                              f"for {len(gated)} Mechs",
                              "Fix or re-export the canonical cycle-status JSON (schema_version 1), then re-run observe. No "
                              "Mech is assumed to be at stage 1; list Mechs that stay outside the goal cycle in "
                              "cycle_excluded_mechs.", owner("user", "cycle-status"),
                              evidence={"error": error.get("code"), "detail": error.get("detail"),
                                        "source": view.get("source"), "mechs": sorted(gated)})]
    for name, gate in gated.items():
        evidence = {"repository_key": gate.get("repository_key"), "stage_key": gate.get("stage_key")}
        if gate.get("blocked"):
            out.append(_cycle_blocked_finding(name, gate, evidence))
            continue
        if gate.get("closure_hold") and gate.get("closure_goal") is not None:
            out.append(finding("warning", "cycle",
                               f"{name}: closure obligations hold the goal ({len(gate['held_obligations'])} open)",
                               "Verify each open obligation against the repository and the writer host (local cleanup "
                               "belongs to that host); until all are verified, no new goal, discovery or PR starts here.",
                               owner("user", "cycle-status"), mech=name,
                               evidence=dict(evidence, closure_goal=gate["closure_goal"],
                                             obligations=[_cycle_obligation_label(i) for i in gate["held_obligations"]])))
        if gate.get("held_by_supervisor"):
            out.append(finding("info", "cycle",
                               f"{name}: held by the goal-cycle supervisor ({', '.join(gate.get('hold_reasons') or [])})",
                               "Resolve the hold through the cycle supervisor; XMechBay starts no new goal, discovery or PR "
                               "for this Mech meanwhile, and its backlog gets report and close actions only.",
                               owner("user", "cycle-status"), mech=name,
                               evidence=dict(evidence, status=gate.get("status"), hold_reasons=gate.get("hold_reasons"))))
        if gate.get("tick_unknown"):
            tick = gate.get("latest_tick") or {}
            out.append(finding("warning", "cycle",
                               f"{name}: latest goal-cycle supervisor tick unrecognized (phase {tick.get('phase')}, "
                               f"blocker {tick.get('blocker')}); discovery and new work held",
                               "Check the cycle supervisor's latest tick for this Mech; XMechBay starts no discovery, new "
                               "goal or PR here until a tick is recognized again.", owner("user", "cycle-status"),
                               mech=name, evidence=dict(evidence, latest_tick=tick)))
        if gate.get("discovery_eligible") and gate.get("discovery_evidence_fresh") is not True:
            bound = view.get("discovery_max_age_minutes")
            out.append(finding("warning", "cycle",
                               f"{name}: goal-cycle evidence older than the {bound:g}-min discovery bound (oldest "
                               f"observation {gate.get('discovery_evidence_at')}); discovery paused",
                               "Refresh the export (cycle_status_refresh_command) and check that the cycle supervisor still "
                               "observes this Mech, then re-run observe and plan. Only add_records discovery needs evidence "
                               "this fresh; the Mech's other work keeps the cycle_status_max_age_hours bound.",
                               owner("user", "cycle-status"), mech=name,
                               evidence=dict(evidence, evidence_at=gate.get("discovery_evidence_at"),
                                             discovery_max_age_minutes=bound)))
        if gate.get("stage_key") == "add_records" and gate.get("stage1_evidence") is False:
            out.append(finding("warning", "cycle",
                               f"{name}: Stage-1 evidence missing or invalid ({cycle_stage1_text(gate)}); discovery blocked",
                               "Stage 1 (open_issue_triage) comes first and must close with a verified, budgeted triage "
                               "before add_records discovery. Verify this cycle's stage-1 closure through the cycle "
                               "supervisor; no discovery starts here meanwhile.", owner("user", "cycle-status"),
                               mech=name, evidence=dict(evidence, stage1=gate.get("stage1"))))
        limit = (gate.get("open_pr_limit") or {}).get("value")
        if gate.get("pr_limit_reached") is True:
            out.append(finding("warning", "cycle",
                               f"{name}: open non-draft PRs at or above the canonical open-PR limit {limit}",
                               "Reduce the open non-draft PR queue by closing abandoned PRs and handing green ones to merge "
                               "review; open, split or undraft no PR until it is below the limit. Discovery and new goals "
                               "stay suppressed for this Mech meanwhile.",
                               mech_owner(name, by_mech, config, live=live, issues=issues), mech=name,
                               evidence=dict(evidence, open_pr_limit=limit, open_non_draft=gate.get("open_non_draft"),
                                             limit_source=(gate.get("open_pr_limit") or {}).get("source"))))
    return out


def _md(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _cycle_warning_text(view: dict) -> str:
    total = view.get("export_warnings")
    codes = view.get("warning_codes") or {}
    unrecognized = sum((view.get("unrecognized_warnings") or {}).values())
    detail = [f"{code} {count}" for code, count in codes.items()]
    if unrecognized:
        detail.append(f"{unrecognized} unrecognized")
    return f"{total} export warnings" + (f" ({', '.join(detail)}; advisory, never gated on)" if detail else "")


def render_cycle_section(view: dict) -> list:
    """The REPORT.md "Goal cycle status" section for an active export."""
    lines = ["", "## Goal cycle status", ""]
    fingerprint = str(view.get("config_fingerprint") or "")[:12]
    if view.get("valid"):
        lines.append(f"Canonical export `{_md(view.get('source'))}` (schema_version {CYCLE_STATUS_SCHEMA_VERSION}): "
                     f"state_revision `{str(view.get('state_revision'))[:12]}`, config_fingerprint `{fingerprint}`, "
                     f"exported {view.get('exported_at')}, oldest observation {view.get('observed_at')}, "
                     f"{'complete' if view.get('complete') else 'incomplete'}, {_md(_cycle_warning_text(view))}. "
                     "Plans are bound to this revision and fingerprint.")
        lines += ["", f"add_records discovery needs a Mech's oldest observation (row, latest tick and closure-obligation "
                      f"`observed_at`) at most {view.get('discovery_max_age_minutes'):g} min old when observe, plan and "
                      f"each discovery dispatch read it (read at {view.get('read_at')}), and a refresh command "
                      f"(cycle_status_refresh_command: "
                      f"{'configured' if view.get('refresh_command_configured') else '**not configured**, so no discovery'}) "
                      f"that every discovery dispatch runs first; all other work keeps the "
                      f"{view.get('max_age_hours'):g} h bound."]
    else:
        error = view.get("error") or {}
        lines.append(f"**Canonical export `{_md(view.get('source'))}` is unusable ({_md(error.get('code'))}: "
                     f"{_md(error.get('detail'))}).** Writer routing that depends on cycle state is blocked for every "
                     f"cycle-gated Mech (fail closed; no Mech is assumed to be at stage 1). config_fingerprint `{fingerprint}`.")
    if view.get("gated_only") is not None:
        lines += ["", "Gating is limited to cycle_gated_mechs: " + ", ".join(_md(m) for m in view["gated_only"])
                  + "; every other Mech routes as without an export."]
    lines += ["", "| Mech | Stage key | Status | Mandatory | Open-PR limit | Held obligations | Routing |",
              "|---|---|---|---|---|---|---|"]
    for name, gate in sorted((view.get("mechs") or {}).items(), key=lambda kv: kv[0].casefold()):
        status = gate.get("status") or (gate.get("row_state") or "—")
        notes = []
        if gate.get("held_by_supervisor"):
            notes.append("held: " + ", ".join(gate.get("hold_reasons") or []))
        if gate.get("blocker_code") not in (None, "none"):
            notes.append(f"blocker: {gate.get('blocker_code')}")
        if gate.get("tick_unknown"):
            tick = gate.get("latest_tick") or {}
            notes.append(f"latest tick unknown (phase {tick.get('phase')}, blocker {tick.get('blocker')})")
        if gate.get("stale"):
            notes.append("stale")
        if gate.get("awaiting_goal"):
            notes.append("awaiting goal")
        if notes:
            status = f"{status} ({'; '.join(notes)})"
        limit = gate.get("open_pr_limit")
        if limit:
            value = limit.get("value") if limit.get("value") is not None else "none"
            count = gate.get("open_non_draft")
            limit_text = (f"{value} ({limit.get('source')}{', frozen' if limit.get('frozen') else ''}); "
                          f"open non-draft {count if count is not None else 'unknown'}")
        else:
            limit_text = "—"
        mandatory = "—" if gate.get("mandatory") is None else ("yes" if gate.get("mandatory") else "no")
        stage = f"`{gate['stage_key']}`" if gate.get("stage_key") else "—"
        held = (cycle_held_obligations_text(gate) if gate.get("stage_key") or gate.get("held_obligations")
                or gate.get("current_goal_pending") else "—")
        lines.append(f"| {_md(name)} | {stage} | {_md(status)} | {mandatory} | {_md(limit_text)} | {_md(held)} | "
                     f"{_md(gate.get('routing'))} |")
    lines += ["", CANONICAL_OBLIGATION_NOTE,
              "A supervisor `blocker_code` is shown for information; the hold itself is `status.held` with its "
              "`hold_reasons`. A legacy (ledger schema_version 1) row has applicability `unknown`, so it never gets "
              "add_records discovery."]
    if view.get("unmatched_rows"):
        lines.append("Export rows matching no observed Mech (repository keys match Mech names case-insensitively): "
                     + ", ".join(f"`{_md(k)}`" for k in view["unmatched_rows"]) + ".")
    return lines


def cycle_brief_lines(view: dict, items: list) -> list:
    """The brief's goal-cycle section: the bound revision and each listed Mech's canonical stage key."""
    fingerprint = str(view.get("config_fingerprint"))[:12]
    if view.get("valid"):
        bound = (f"- This brief is bound to goal-cycle state_revision `{str(view.get('state_revision'))[:12]}` and "
                 f"config_fingerprint `{fingerprint}`.")
    else:
        bound = (f"- This brief is bound to a goal-cycle export that was unusable at observe "
                 f"(`{(view.get('error') or {}).get('code')}`) and config_fingerprint `{fingerprint}`: no "
                 "cycle-dependent writer work for any gated Mech.")
    lines = ["", "## Goal cycle (canonical export)", "",
             bound + " Re-read each Mech's cycle state before acting; act on stage keys, never stage numbers."]
    mechs = sorted({f.get("mech") for f in items if isinstance(f.get("mech"), str) and f.get("mech")}, key=str.casefold)
    for mech in mechs:
        gate = next((g for n, g in (view.get("mechs") or {}).items() if n.casefold() == mech.casefold()), None)
        if gate is None:
            lines.append(f"- {mech}: not in the bound goal-cycle view; no cycle-dependent writer work.")
        elif not gate.get("gated"):
            lines.append(f"- {mech}: {gate.get('routing')}; not gated by the goal cycle.")
        elif gate.get("blocked"):
            lines.append(f"- {mech}: cycle state unusable ({gate.get('reason')}); no cycle-dependent writer work.")
        else:
            limit = (gate.get("open_pr_limit") or {}).get("value")
            count = gate.get("open_non_draft")
            limit_text = ("" if limit is None else f"; canonical open-PR limit {limit} "
                          f"(open non-draft {count if count is not None else 'unknown'})")
            lines.append(f"- {mech}: canonical stage `{gate.get('stage_key')}` (status `{gate.get('status')}`"
                         f"{', mandatory' if gate.get('mandatory') else ''}); {gate.get('routing')}{limit_text}.")
    lines.append(f"- {CANONICAL_OBLIGATION_NOTE}")
    return lines


def read_run_cycle_view(run_dir: Path) -> dict | None:
    """The run's goal-cycle binding (cycle_status.json), None when the run was observed without one."""
    path = Path(run_dir) / CYCLE_STATUS_RUN_FILE
    if not os.path.lexists(path):
        return None
    try:
        view = parse_cycle_status_json(_read_cycle_status_bytes(path))
    except CycleStatusError as error:
        raise PlanRefused(f"the run's {CYCLE_STATUS_RUN_FILE} is unusable ({error.code}: {error.detail}); re-run observe")
    if not isinstance(view, dict) or view.get("schema_version") != 1 or not isinstance(view.get("mechs"), dict):
        raise PlanRefused(f"the run's {CYCLE_STATUS_RUN_FILE} is not a goal-cycle binding; re-run observe")
    return view


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_cycle_binding(run_dir: Path, view: dict) -> None:
    """Observe's last goal-cycle write (#133): cycle_binding.json binds findings.json to the run's cycle_status.json
    with the view's state_revision and config_fingerprint and the SHA-256 of both files as written."""
    run_dir = Path(run_dir)
    record = {"schema_version": 1, "state_revision": view.get("state_revision"),
              "config_fingerprint": view.get("config_fingerprint"), "valid": view.get("valid"),
              "cycle_status_sha256": _sha256_bytes(_read_cycle_status_bytes(run_dir / CYCLE_STATUS_RUN_FILE)),
              "findings_sha256": _sha256_bytes((run_dir / "findings.json").read_bytes())}
    write_private_file(run_dir / CYCLE_BINDING_RUN_FILE, json.dumps(record, indent=1) + "\n")


def remove_run_binding(run_dir: Path) -> None:
    """Observe's first goal-cycle step (#133): drop an earlier observe's cycle_status.json and cycle_binding.json from a
    reused run directory, so findings computed now can never pass as bound to that view. With an export active, observe
    writes both again; without one, the run stays unbound."""
    for name in (CYCLE_BINDING_RUN_FILE, CYCLE_STATUS_RUN_FILE):
        path = Path(run_dir) / name
        if os.path.lexists(path):
            if path.is_dir() and not path.is_symlink():
                raise SystemExit(f"refusing to replace a directory: {path}")
            path.unlink()


def check_findings_binding(run_dir: Path, bound: dict | None) -> None:
    """Refuse (PlanRefused) unless findings.json was computed from the run's goal-cycle view (#133): cycle_status.json
    and cycle_binding.json come together, and the binding's state_revision, config_fingerprint and SHA-256 digests match
    the run's view and findings.json. A run observed without an export has neither file."""
    run_dir = Path(run_dir)
    path = run_dir / CYCLE_BINDING_RUN_FILE
    if not os.path.lexists(path):
        if bound is None:
            return
        raise PlanRefused(f"the run's {CYCLE_STATUS_RUN_FILE} has no {CYCLE_BINDING_RUN_FILE}, so findings.json is not "
                          "bound to it; re-run observe")
    if bound is None:
        raise PlanRefused(f"the run has {CYCLE_BINDING_RUN_FILE} but no {CYCLE_STATUS_RUN_FILE}; re-run observe")
    try:
        record = parse_cycle_status_json(_read_cycle_status_bytes(path))
        view_digest = _sha256_bytes(_read_cycle_status_bytes(run_dir / CYCLE_STATUS_RUN_FILE))
    except CycleStatusError as error:
        raise PlanRefused(f"the run's {CYCLE_BINDING_RUN_FILE} is unusable ({error.code}: {error.detail}); re-run observe")
    findings_path = run_dir / "findings.json"
    expected = {"schema_version": 1, "state_revision": bound.get("state_revision"),
                "config_fingerprint": bound.get("config_fingerprint"), "cycle_status_sha256": view_digest,
                "findings_sha256": _sha256_bytes(findings_path.read_bytes()) if findings_path.is_file() else None}
    differ = [key for key, value in expected.items() if not isinstance(record, dict) or record.get(key) != value]
    if differ:
        raise PlanRefused(f"findings.json was not computed from the run's goal-cycle view ({', '.join(differ)} differ "
                          f"from {CYCLE_BINDING_RUN_FILE}); re-run observe")


def rebuild_cycle_view(run_dir: Path, current: dict, config: dict) -> dict:
    """The goal-cycle view rebuilt from the current export read (`read_cycle_status`, with its clock) and the run's own
    sessions and backlog, as JSON (the form observe saved)."""
    run_dir = Path(run_dir)
    payload = json.loads((run_dir / "sessions.json").read_text())
    issues = json.loads((run_dir / "issues.json").read_text()) if (run_dir / "issues.json").exists() else {}
    return json.loads(json.dumps(build_cycle_view(current, config, known_mech_names(payload, issues), issues)))


def _cycle_gate_core(gate):
    """A gate without what the add_records discovery bound derives from the clock and the latest refresh (#136)."""
    if not isinstance(gate, dict):
        return gate
    return {key: value for key, value in gate.items() if key not in CYCLE_DISCOVERY_FRESHNESS_KEYS}


def cycle_gates_changed(bound: dict, rebuilt: dict) -> list:
    """Mechs whose gate in the rebuilt view (`rebuild_cycle_view`) differs from the bound one, compared without the
    add_records discovery freshness (`_cycle_gate_core`), so work other than discovery keeps the
    cycle_status_max_age_hours bound (#136). The state_revision ignores observation times, so this catches a row that
    has gone stale (or future) since observe without any change to its reported state."""
    before, after = bound.get("mechs") or {}, rebuilt["mechs"]
    return sorted((name for name in set(before) | set(after)
                   if _cycle_gate_core(before.get(name)) != _cycle_gate_core(after.get(name))), key=str.casefold)


def cycle_discovery_mechs(findings: list) -> dict:
    """{claw key: sorted Mech names} of the findings that carry add_records discovery work for a cycle-gated Mech
    (evidence `cycle_discovery`, #136); their dispatch blocks refresh the export and check the discovery bound first."""
    out = defaultdict(set)
    for item in findings if isinstance(findings, list) else []:
        if not isinstance(item, dict) or (item.get("evidence") or {}).get("cycle_discovery") is not True:
            continue
        who = item.get("owner") or {}
        if who.get("kind") == "claw" and isinstance(who.get("key"), str) and isinstance(item.get("mech"), str):
            out[who["key"]].add(item["mech"])
    return {key: sorted(names, key=str.casefold) for key, names in out.items()}


def cycle_discovery_problems(rebuilt: dict | None, mechs) -> list:
    """The listed Mechs that no longer get add_records discovery in the view rebuilt from the current export and clock,
    each with the reason (#136). With an unchanged binding (`cycle_gates_changed` empty) only the discovery bound can
    differ: the Mech's oldest observation is now older than it."""
    gates = {name.casefold(): gate for name, gate in ((rebuilt or {}).get("mechs") or {}).items()
             if isinstance(name, str) and isinstance(gate, dict)}
    bound = (rebuilt or {}).get("discovery_max_age_minutes")
    out = []
    for mech in mechs:
        gate = gates.get(mech.casefold())
        if gate is not None and gate.get("discovery") is True:
            continue
        if gate is not None and gate.get("discovery_evidence_fresh") is False:
            out.append(f"{mech} (oldest observation {gate.get('discovery_evidence_at')}, older than {bound:g} min)")
        else:
            out.append(f"{mech} ({(gate or {}).get('routing') or 'not in the current goal-cycle view'})")
    return out


def verify_cycle_binding(run_dir: Path, config: dict, setting: dict | None, now: datetime | None = None) -> dict | None:
    """Refuse (PlanRefused) unless the run's binding still matches the current export and config. Returns the
    bound view, or None for a run observed without an export when none is configured (unchanged behavior).

    A run whose export was unusable at observe still plans while the current export is unusable with the same error
    code: observe's findings already block every gated Mech's cycle-dependent work, and the rest of the plan does not
    depend on the export. A usable binding must keep its state_revision and every per-Mech gate (row freshness is
    re-checked against the clock; the add_records discovery bound is checked separately, #136)."""
    return _verify_cycle_binding(run_dir, config, setting, now=now)[0]


def _verify_cycle_binding(run_dir: Path, config: dict, setting: dict | None, now: datetime | None = None) -> tuple:
    """`verify_cycle_binding` returning (bound view, view rebuilt from the current export and clock); the rebuilt view
    is None unless the binding is usable now, and is what `cycle_discovery_problems` reads (#136)."""
    rebuilt = None
    bound = read_run_cycle_view(run_dir)
    check_findings_binding(run_dir, bound)
    if bound is None and setting is None:
        return None, None
    if bound is None:
        raise PlanRefused("a goal-cycle status export is configured (cycle_status_json or --cycle-status-json), but this "
                          "run was observed without one; re-run observe with it.")
    if setting is None:
        raise PlanRefused(f"this run was observed against goal-cycle state_revision {str(bound.get('state_revision'))[:12]}, "
                          "but no export is configured now; pass --cycle-status-json or set cycle_status_json.")
    current = read_cycle_status(setting, config, now=now)
    problems = []
    bound_code = None if bound.get("valid") else (bound.get("error") or {}).get("code")
    if not current["valid"]:
        code = current["error"]["code"]
        if bound.get("valid") or bound_code != code:
            problems.append(f"the current goal-cycle export is unusable ({code}: {current['error']['detail']})"
                            + ("" if bound.get("valid") else f", unlike at observe ({bound_code})"))
    elif not bound.get("valid"):
        problems.append(f"the goal-cycle export was unusable at observe ({bound_code}) but is usable now")
    elif current["document"]["state_revision"] != bound.get("state_revision"):
        problems.append(f"goal-cycle state_revision changed ({str(bound.get('state_revision'))[:12]} at observe, "
                        f"{current['document']['state_revision'][:12]} now)")
    elif config_fingerprint(config) == bound.get("config_fingerprint"):
        rebuilt = rebuild_cycle_view(run_dir, current, config)
        changed = cycle_gates_changed(bound, rebuilt)
        if changed:
            problems.append("per-Mech goal-cycle gates changed since observe (row freshness against the clock): "
                            + ", ".join(changed[:10]) + (" ..." if len(changed) > 10 else ""))
    if config_fingerprint(config) != bound.get("config_fingerprint"):
        problems.append("config_fingerprint changed (the fleet-ops config differs from the one observe used)")
    if problems:
        raise PlanRefused("; ".join(problems) + ". Re-run observe, then plan.")
    return bound, rebuilt


def mark_plan_stale(run_dir: Path, reason: str) -> None:
    """After a refused plan, invalidate an earlier plan/ of the same run (verify-binding then fails); never creates
    plan/ for a run that has none."""
    out = Path(run_dir) / "plan"
    if out.is_dir() and not out.is_symlink():
        write_private_file(out / PLAN_STALE_FILE,
                           "This plan is stale: a later plan of this run was refused, so verify-binding fails and no "
                           f"command in DISPATCH.md may be run.\nReason: {reason}\nRe-run observe, then plan.\n")


def verify_binding(run_dir: Path, config: dict, setting: dict | None, now: datetime | None = None,
                   discovery_claw: str | None = None) -> str:
    """Read-only check that DISPATCH.md runs before each command block: refuses (PlanRefused) when the run's plan is
    marked stale, was written for another binding, or the run's goal-cycle binding no longer holds.

    Discovery mode (`discovery_claw`, #136), run in a discovery block right after its refresh: the same checks, so the
    refreshed export must keep the bound state_revision, and in addition every Mech of that claw's add_records
    discovery findings must still get discovery from the export read now, that is with its oldest observation at
    most thresholds.cycle_status_discovery_max_age_minutes old."""
    run_dir = Path(run_dir)
    if os.path.lexists(run_dir / "plan" / PLAN_STALE_FILE):
        raise PlanRefused(f"plan/{PLAN_STALE_FILE} marks this run's plan stale (a later plan was refused); re-run observe, "
                          "then plan")
    bound, rebuilt = _verify_cycle_binding(run_dir, config, setting, now=now)
    summary_path = run_dir / "plan" / "summary.json"
    if bound is None and discovery_claw is not None:
        raise PlanRefused("discovery mode needs a run bound to a goal-cycle export; this run has no binding")
    if bound is None:
        if summary_path.is_file() and json.loads(summary_path.read_text()).get("cycle_binding"):
            raise PlanRefused("plan/ was written for a goal-cycle binding this run no longer has (observe re-ran without "
                              "an export); re-run plan")
        return "binding ok: this run has no goal-cycle binding and no export is configured"
    if not summary_path.is_file():
        raise PlanRefused("this run has no plan/summary.json; run plan first")
    planned = json.loads(summary_path.read_text()).get("cycle_binding") or {}
    if (planned.get("state_revision"), planned.get("config_fingerprint")) != (
            bound.get("state_revision"), bound.get("config_fingerprint")):
        raise PlanRefused("plan/ was written for another goal-cycle binding than the run's; re-run plan")
    if planned.get("findings_sha256") != _sha256_bytes((run_dir / "findings.json").read_bytes()):
        raise PlanRefused("plan/ was written from other findings than the run's findings.json (observe re-ran); re-run plan")
    fingerprint = str(bound.get("config_fingerprint"))[:12]
    if discovery_claw is not None:
        return verify_discovery_binding(run_dir, bound, rebuilt, discovery_claw)
    if not bound.get("valid"):
        return (f"binding ok: export unusable at observe and now ({(bound.get('error') or {}).get('code')}), "
                f"config_fingerprint {fingerprint}")
    return f"binding ok: state_revision {str(bound.get('state_revision'))[:12]}, config_fingerprint {fingerprint}"


def verify_discovery_binding(run_dir: Path, bound: dict, rebuilt: dict | None, claw: str) -> str:
    """The discovery half of `verify_binding` (#136), after the binding itself has been verified: the claw must have
    add_records discovery work in the run's findings, and each of its discovery Mechs must still get discovery in the
    view rebuilt from the export read now (its oldest observation within the discovery bound)."""
    if not bound.get("valid") or rebuilt is None:
        raise PlanRefused("discovery mode needs a usable goal-cycle binding; this run's export is unusable")
    mechs = cycle_discovery_mechs(json.loads((Path(run_dir) / "findings.json").read_text())).get(claw)
    if not mechs:
        raise PlanRefused(f"claw {claw!r} has no add_records discovery work in this run's findings; this is not its "
                          "discovery check")
    stale = cycle_discovery_problems(rebuilt, mechs)
    bound_minutes = rebuilt.get("discovery_max_age_minutes")
    if stale:
        raise PlanRefused(f"add_records discovery needs goal-cycle evidence at most {bound_minutes:g} min old, but it no "
                          f"longer holds for: {', '.join(stale)}. Refresh the export (the block's refresh step), or check "
                          "that the cycle supervisor still observes these Mechs; then re-run observe, then plan.")
    return (f"binding ok (discovery, claw {claw}): state_revision {str(bound.get('state_revision'))[:12]}, "
            f"config_fingerprint {str(bound.get('config_fingerprint'))[:12]}, goal-cycle evidence at most "
            f"{bound_minutes:g} min old for {', '.join(mechs)}")


def _cycle_file_signature(path: Path) -> tuple | None:
    """(type, device, inode, size, mtime_ns) of the path itself (a symlink is not followed), or None when it is absent."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    return stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def refresh_cycle_status(run_dir: Path, config: dict, setting: dict | None,
                         timeout: float = CYCLE_REFRESH_TIMEOUT_SECONDS) -> str:
    """The first step of a discovery dispatch block (#136): run cycle_status_refresh_command, so that the export
    `verify-binding --discovery` reads next is regenerated, and refuse (PlanRefused) unless it did.

    It runs nothing unless the run is bound to an export, its plan is not stale, and the config is the one observe
    bound (config_fingerprint), so it runs exactly the command plan saw. The argv runs without a shell, in the config's
    directory, with no input, for at most `timeout` seconds. It succeeds when the command exits 0, 2 or 3 (the
    producer's codes for an export it wrote: ok, partial, with warnings) and the export path that fleet-ops reads
    (cycle_status_json, or --cycle-status-json) now holds a regular file that was replaced or rewritten since the
    command started. Whether that export may be trusted is verify-binding's question. Nothing in the run is written."""
    run_dir = Path(run_dir)
    if os.path.lexists(Path(run_dir, "plan", PLAN_STALE_FILE)):
        raise PlanRefused(f"plan/{PLAN_STALE_FILE} marks this run's plan stale; re-run observe, then plan")
    bound = read_run_cycle_view(run_dir)
    if bound is None:
        raise PlanRefused("this run has no goal-cycle binding, so it has no discovery dispatch to refresh for")
    if bound.get("config_fingerprint") != config_fingerprint(config):
        raise PlanRefused("the fleet-ops config differs from the one observe used (config_fingerprint), so its refresh "
                          "command is not run; re-run observe, then plan")
    argv = cycle_refresh_command(config)
    if argv is None:
        raise PlanRefused("no valid cycle_status_refresh_command is configured")
    if setting is None or setting.get("error") or setting.get("path") is None:
        raise PlanRefused("no usable export path is configured (cycle_status_json or --cycle-status-json)")
    target = Path(setting["path"])
    if not target.is_absolute():
        target = Path.cwd() / target
    before = _cycle_file_signature(target)
    started = time.time_ns()
    try:
        result = subprocess.run(argv, cwd=config["_dir"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PlanRefused(f"the refresh command did not finish within {timeout:g} s")
    except OSError as error:
        raise PlanRefused(f"the refresh command could not be started ({error.strerror or type(error).__name__})")
    if result.returncode not in CYCLE_REFRESH_OK_EXIT_CODES:
        tail = (result.stderr or "").strip()[-400:]
        raise PlanRefused(f"the refresh command exited {result.returncode}" + (f": {tail}" if tail else ""))
    after = _cycle_file_signature(target)
    if after is None or not stat.S_ISREG(after[0]):
        raise PlanRefused(f"after the refresh command, the export path ({target.name}) holds no regular file")
    if after == before or after[4] < started - CYCLE_REFRESH_MTIME_SLACK_NS:
        raise PlanRefused(f"the refresh command did not rewrite the export at the path fleet-ops reads ({target.name}); "
                          "make it write there (cycle_status_json, or the --cycle-status-json path given to plan)")
    return f"export refreshed: {target.name} (refresh command exit {result.returncode})"


# --------------------------------------------------------------------------- rules

def finding(severity, category, title, action, owner_, host=None, mech=None, evidence=None):
    return {"severity": severity, "category": category, "host": host, "mech": mech, "owner": owner_,
            "title": title, "evidence": evidence or {}, "action": action}


def parse_time(value: str) -> datetime:
    """ISO timestamp as an aware datetime; a timestamp without a zone is taken as UTC."""
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def mech_in_path(path: str, mechs) -> str | None:
    """The Mech named by a component of the path (case-insensitive); the longest name wins."""
    parts = {part.lower() for part in Path(path).parts}
    hits = [m for m in mechs if m and m.lower() in parts]
    return max(hits, key=len) if hits else None


def resource_findings(resources: dict, config: dict, by_mech: dict, mechs=(), issues: dict | None = None, live: set | None = None) -> list:
    t, out = config["thresholds"], []
    coord_maint = owner("xmechbay", "maintenance")
    for host, r in sorted(resources.items()):
        if r.get("error"):
            out.append(finding("warning", "observation", f"{host}: resource probe failed", "Fix SSH/probe access; treat the host as unobserved.", coord_maint, host, evidence={"error": r["error"]}))
            continue
        maint = maintenance_owner(config, host=host, live=live)
        free = (r.get("disk") or {}).get("free_gib")
        tmp = {root["path"]: root for root in r.get("tmp_roots", [])}
        if free is None:
            out.append(finding("warning", "observation", f"{host}: free space unknown", "Check df on the host; treat disk as unobserved.", maint, host))
        elif free < t["disk_warn_gib"]:
            sev = "critical" if free < t["disk_critical_gib"] else "warning"
            out.append(finding(sev, "resources", f"{host}: {free} GiB free on the data volume",
                               "Run a read-only space review (fleet-repo-crud-cleanup / disk-usage-report), then delete only approved, verified-regenerable items; pause disk-heavy jobs (KG builds, full-corpus validations) on this host.",
                               maint, host, evidence={"disk": r["disk"], "tmp_roots": [{"path": p, "gib": v.get("gib"), "top": v.get("children", [])[:3]} for p, v in tmp.items()],
                                                       "watched": r.get("watched", []), "local_snapshots": r.get("local_snapshots")}))
            if r.get("local_snapshots"):
                out.append(finding("info", "resources", f"{host}: {r['local_snapshots']} Time Machine local snapshots",
                                   "Deleting files frees space only as these snapshots expire (about 24 h); verify recovery the next day, not right after deletion.", maint, host))
        swap = r.get("swap") or {}
        if swap.get("total_gib") and swap.get("used_gib") is not None:
            if swap["used_gib"] >= t["swap_warn_min_gib"] and swap["used_gib"] / swap["total_gib"] >= t["swap_warn_ratio"]:
                out.append(finding("warning", "resources", f"{host}: swap {swap['used_gib']} of {swap['total_gib']} GiB in use",
                                   "Swap files live on the same disk. Find the memory-heavy job; restart long-lived idle sessions only at an owned idle checkpoint (graceful exit protocol).", maint, host, evidence={"swap": swap, "memory_gib": r.get("memory_gib")}))
        sized = [(p, root, "tmp_root_warn_gib") for p, root in tmp.items()] + [(w.get("path"), w, "watch_warn_gib") for w in r.get("watched", [])]
        codex = r.get("codex_sessions") or {}
        if codex.get("exists", True):
            sized.append((codex.get("path", "~/.codex/sessions"), codex, "codex_sessions_warn_gib"))
        for path, item, limit in sized:
            gib = item.get("gib")
            if gib is None:
                if item.get("exists", True):  # a du timeout is unknown, never zero
                    out.append(finding("warning", "observation", f"{host}: size of {path} unknown ({item.get('error', 'not measured')})",
                                       "Measure it with a longer timeout; a directory too big to size in time is itself suspect.", maint, host, evidence={"path": path}))
                continue
            if gib < t[limit]:
                continue
            if limit == "tmp_root_warn_gib":
                out.append(finding("warning", "hygiene", f"{host}: {gib} GiB in {path}",
                                   "Temporary roots are purged by macOS and hold only scratch: point test basetemps and work dirs at a repository .temp/ or ~/agent-work, then remove verified scratch.", maint, host, evidence={"top": item.get("children", [])}))
            elif limit == "watch_warn_gib":
                mech = mech_in_path(path, set(by_mech) | set(mechs))
                # The owner follows the routing without the goal-cycle export (#139, #145; `cycle_routing_config`).
                watch_routing = cycle_routing_config(mech, config) if mech else config
                mo = mech_owner(mech, by_mech, watch_routing, live=live, issues=issues) if mech else None
                owner_here = bool(mo and mo["kind"] == "claw" and (config["claws"].get(mo["key"]) or {}).get("host") == host)
                watch_owner = mo if owner_here else maint
                # A goal-cycle gate that forbids new work leaves the path reported, never requested from the Mech's
                # sessions or archived (#132).
                restriction = cycle_backlog_restriction(cycle_gate(mech, config))
                # A discover-lane Mech's discovery writer keeps its session: the claw its findings were re-routed to
                # reports the path and hands it back instead of asking that session (see `discover_lane_writer`).
                writer = (discover_lane_writer(mech, by_mech, watch_routing, live=live, issues=issues)
                          if owner_here and restriction is None else None)
                if writer:
                    role, watch_evidence = _writer_handback({"path": path}, writer, mech, config, issues)
                    watch_action = (f"Report the path and its size for {writer}, {role}, or the "
                                    "user to take a retention inventory (what it still needs). Do not archive or delete it, "
                                    "and send no input to its session.")
                elif restriction is not None:
                    watch_action = (f"{restriction[0]}: report the path and its size for the user to take a retention "
                                    "inventory (what it still needs); do not archive or delete it, and send no input to the "
                                    f"Mech's sessions {restriction[1]}.")
                    watch_evidence = {"path": path}
                else:
                    watch_action = "Ask the owning session for a retention inventory (what it still needs), then archive or delete with approval."
                    watch_evidence = {"path": path}
                out.append(finding("warning", "resources", f"{host}: {gib} GiB in a watched path",
                                   watch_action, watch_owner, host, mech, evidence=watch_evidence))
            else:
                out.append(finding("info", "resources", f"{host}: {gib} GiB of Codex session logs",
                                   "Archive closed rollouts older than 14 days into verified per-day tar.zst files, then remove the originals with approval.", maint, host))
        guard = r.get("guard") or {}
        if not guard.get("installed"):
            out.append(finding("warning", "durability", f"{host}: tmp-state guard not installed",
                               "Install it (scripts/install_tmp_state_guard.py --install --notify) so agent work left in temporary roots is copied before macOS purges it.", maint, host))
        elif not guard.get("status"):
            out.append(finding("warning", "durability", f"{host}: tmp-state guard installed but has no report",
                               "Check the LaunchAgent (launchctl print) and launchd-stderr.log; the guard may never have run.", maint, host))
        else:
            skipped, failed = guard.get("skipped") or {}, guard.get("failed") or 0
            if skipped or failed or guard.get("exit_code") == 20 or guard.get("status") == "unrescued":
                out.append(finding("critical", "durability", f"{host}: tmp-state guard left at-risk work unrescued (skipped {sum(skipped.values())}, failed {failed})",
                                   "Unrescued work in temporary roots can be purged at the next cleaner run; free space above the guard floor or rescue the entries by hand.", maint, host, evidence={"skipped": skipped, "failed": failed}))
            elif guard.get("exit_code") == 30 or guard.get("status") == "incomplete":
                out.append(finding("info", "durability", f"{host}: tmp-state guard run incomplete ({guard.get('unknown', 0)} unknown entries)",
                                   "Read latest.json for the unknown entries and check whether their source directories still exist.", maint, host))
            finished = guard.get("finished_at")
            if finished:
                age_h = (datetime.now(timezone.utc) - parse_time(finished)).total_seconds() / 3600
                if age_h > t["guard_stale_hours"]:
                    out.append(finding("warning", "durability", f"{host}: tmp-state guard report is {age_h:.0f} h old",
                                       "Check the LaunchAgent (launchctl print) and launchd-stderr.log.", maint, host))
        retention = r.get("claude_cleanup_period_days") or {}
        short = {k: (v if isinstance(v, int) else "default 30") for k, v in retention.items()
                 if v in (None, "absent") or (isinstance(v, int) and v < 365)}
        if short:
            days = ", ".join(f"{k}: {v} days" for k, v in sorted(short.items()))
            out.append(finding("warning", "durability", f"{host}: Claude Code deletes old transcripts ({days})",
                               "Archive transcripts, then raise cleanupPeriodDays (back up settings.json first).", maint, host, evidence=retention))
    return out


def has_composer_draft(row: dict) -> bool:
    flags = set(row.get("flags") or ())
    return (
        row.get("human_block_kind") in ("draft", "pasted_prompt")
        or bool(row.get("is_pasted_prompt"))
        or bool(flags & {"draft", "pasted-prompt"})
    )


def is_pasted_prompt_row(row: dict) -> bool:
    return bool(row.get("is_pasted_prompt")) or "pasted-prompt" in (row.get("flags") or ())


def is_agent_message_row(row: dict) -> bool:
    return (
        row.get("human_block_kind") == "agent_message"
        or "agent-message" in (row.get("flags") or ())
        or bool(str(row.get("agent_message") or "").strip())
    )


def is_keystroke_prompt_row(row: dict) -> bool:
    status = str(row.get("status") or "")
    return (
        status.startswith(HUMAN_PROMPTS)
        or row.get("human_block_kind") in ("keystroke", "prompt")
        or "subagent-approval" in (row.get("flags") or ())
    )


def is_agy_work_fixable_row(row: dict) -> bool:
    status = str(row.get("status") or "")
    return (
        bool(row.get("agy_work_fixable"))
        or "agy-work-fixable" in (row.get("flags") or ())
        or (row.get("agent") == "agy" and status.startswith("APPROVAL") and row.get("skip_permissions") is False)
    )


def human_block_category(row: dict) -> str | None:
    if is_keystroke_prompt_row(row):
        return "keystroke"
    if is_agent_message_row(row):
        return "agent_message"
    if has_composer_draft(row):
        return "pasted_prompt"
    return None


def compact_snippet(value: object, limit: int = 140) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"\s+", " ", value).strip()
    if not cleaned:
        return ""
    return cleaned if len(cleaned) <= limit else cleaned[:limit - 1].rstrip() + "…"


def target_display(row: dict) -> str:
    target = str(row.get("target_short") or "?")
    t_sess = row.get("tmux_session")
    t_win = row.get("tmux_window")
    if isinstance(t_sess, str) and t_sess:
        win_part = f":{t_win}" if isinstance(t_win, str) and t_win else ""
        return f"{target} (tmux {t_sess}{win_part})"
    return target


def blocker_evidence(row: dict, base_where: dict, category: str) -> dict:
    ev = dict(base_where)
    ev["human_block_kind"] = category
    if row.get("tmux_session"):
        ev["tmux_session"] = row["tmux_session"]
    if row.get("tmux_window"):
        ev["tmux_window"] = row["tmux_window"]
    wait_sec = row.get("wait_seconds")
    if isinstance(wait_sec, (int, float)) and not isinstance(wait_sec, bool) and wait_sec >= 0:
        ev["wait_seconds"] = int(wait_sec)
    if category == "keystroke":
        ks = compact_snippet(row.get("keystroke_hint"), 80)
        if ks:
            ev["keystroke_hint"] = ks
        if is_agy_work_fixable_row(row):
            ev["agy_work_fixable"] = True
            ev["agy_work_status"] = "fixable"
        elif row.get("agy_work_status") and row.get("agy_work_status") != "not_applicable":
            ev["agy_work_status"] = row["agy_work_status"]
        elif row.get("agent") == "agy" and row.get("skip_permissions") is True:
            ev["agy_work_status"] = "already_enabled"
        preview = compact_snippet(row.get("activity"), 140)
        if preview:
            ev["prompt_preview"] = preview
    elif category == "agent_message":
        msg = compact_snippet(row.get("agent_message") or row.get("activity"), 160)
        if msg:
            ev["agent_message"] = msg
    elif category == "pasted_prompt":
        ev["is_pasted_prompt"] = is_pasted_prompt_row(row)
        comp = compact_snippet(row.get("composer_text"), 140)
        if comp:
            ev["composer_text"] = comp
    return ev


def build_human_blocker_finding(row: dict, subject: str, role: str | None, host: str | None,
                                mech: str | None, base_where: dict, category: str) -> dict:
    status = str(row.get("status") or "")
    loc = target_display(row)
    ev = blocker_evidence(row, base_where, category)
    if category == "keystroke":
        flags = set(row.get("flags") or ())
        prompt_label = status if status.startswith(HUMAN_PROMPTS) else ("subagent-approval" if "subagent-approval" in flags else (status or "PROMPT"))
        ks = ev.get("keystroke_hint")
        preview = ev.get("prompt_preview")
        suffix = f" Prompt: {preview}" if preview else ""
        if ev.get("agy_work_fixable"):
            action = (
                f"Plain agy without skip-permissions at {loc}: answer in TUI ({ks or '1 / Enter'}) "
                f"or exit cleanly and relaunch with `agy-work -c` so routine approvals stop blocking.{suffix}"
            )
        elif ev.get("agy_work_status") == "already_enabled":
            ks_part = f"; keys: {ks}" if ks else ""
            action = (
                f"Only the user answers approval, question, sign-in, trust or update prompts "
                f"({loc}{ks_part}; already running agy-work, stopped on a standing Ask rule).{suffix}"
            )
        else:
            ks_part = f"; keys: {ks}" if ks else ""
            loc_part = f" ({loc}{ks_part})" if loc and loc != "?" else ""
            action = f"Only the user answers approval, question, sign-in, trust or update prompts{loc_part}.{suffix}"
        return finding("warning", "activity", f"{subject} on {host} waits for a human ({prompt_label})",
                       action, owner("user", "prompt"), host, mech, ev)
    if category == "agent_message":
        msg = ev.get("agent_message")
        suffix = f" Message: {msg}" if msg else ""
        action = f"Agent finished its turn at {loc} with a plain-text question or approval request; read the message and type your reply + Enter.{suffix}"
        return finding("warning", "activity", f"{subject} on {host} awaits a user reply ({row.get('target_short')})",
                       action, owner("user", "agent-message"), host, mech, ev)
    is_pasted = bool(ev.get("is_pasted_prompt"))
    comp = ev.get("composer_text")
    suffix = f" Composer: {comp}" if comp else ""
    title_kind = "has a pasted prompt not running" if is_pasted else "has an unsent composer draft"
    if role in ("claw", "mechbay"):
        action = f"Send or clear the unsent text in the composer at {loc} (press Enter to run or clear to discard) before pasting a fleet-ops goal.{suffix}"
        cat_name = "delegation"
    else:
        action = f"Prompt text sits unsubmitted in the composer at {loc} and is NOT running: inspect the prompt and press Enter to submit or clear to discard.{suffix}"
        cat_name = "activity"
    return finding("warning", cat_name, f"{subject} on {host} {title_kind} ({row.get('target_short')})",
                   action, owner("user", "draft"), host, mech, ev)


def is_blind_process_row(row: dict) -> bool:
    target = str(row.get("target_short") or "")
    return (row.get("transport") == "process" or target.startswith("P")) and not row.get("tmux_session")


def is_live_host_observation(payload: dict, host: dict) -> bool:
    return payload.get("mode") != "snapshot" and not bool(host.get("snapshot_stale"))


def parked_achieved_seconds(row: dict) -> float:
    """Seconds a session screen has remained unchanged at Goal achieved (-1 when unknown or freshly changed)."""
    wait = row.get("wait_seconds")
    if isinstance(wait, (int, float)) and not isinstance(wait, bool):
        return float(wait)
    delta = row.get("delta")
    if isinstance(delta, dict) and delta.get("kind") == "unchanged":
        sec = delta.get("seconds")
        if isinstance(sec, (int, float)) and not isinstance(sec, bool):
            return float(sec)
    return -1.0


def host_observation_findings(payload: dict, config: dict, live: set | None = None) -> list:
    t, out = config["thresholds"], []
    if live is None and "sessions" in payload:
        live = live_claws(payload.get("sessions"), config)
    coord_maint = owner("xmechbay", "maintenance")
    raw_hosts = [h for h in (payload.get("hosts") or []) if isinstance(h, dict)]
    unreachable_hosts = {h.get("key") for h in raw_hosts if isinstance(h.get("key"), str) and h.get("reachable") is False}
    for host in sorted(raw_hosts, key=lambda h: str(h.get("key") or "")):
        key = host.get("key")
        if not isinstance(key, str) or not key:
            continue
        if host.get("reachable") is False:
            out.append(finding("critical", "observation", f"{key}: session collection unreachable",
                               "Restore SSH or local probe access; cached rows are not live state.", coord_maint, key,
                               evidence={"errors": host.get("errors") or [], "last_reachable": host.get("last_reachable")}))
            continue
        maint = maintenance_owner(config, host=key, live=live)
        errors = list(host.get("errors") or [])
        inv = host.get("inventory_state")
        if errors or inv == "partial":
            codes = ", ".join(str(e) for e in (errors or [inv]))
            out.append(finding("warning", "observation", f"{key}: session collection partial ({codes})",
                               "Inspect collector errors (tmux server/named sockets, Terminal window readability, process argv discovery); blind sessions cannot be supervised safely.",
                               maint, key, evidence={"errors": errors, "inventory_state": inv, "screens": host.get("screens_text")}))
        health = host.get("health")
        if isinstance(health, dict) and health:
            h_status, p_status = health.get("status"), health.get("process_status")
            if h_status in ("critical", "warning") or p_status in ("critical", "warning"):
                sev = "critical" if "critical" in (h_status, p_status) else "warning"
                occ = f"{health.get('occupancy_pct')}%" if health.get("occupancy_pct") is not None else "?"
                out.append(finding(sev, "resources", f"{key}: port-watch health {sev} (TCP {occ}, process {p_status})",
                                   "Inspect high-listener processes from the port-watch report and restart runaway listeners at an owned idle checkpoint.",
                                   maint, key, evidence=health))
            elif h_status in (None, "unknown"):
                out.append(finding("warning", "observation", f"{key}: port-watch health report missing or unknown",
                                   "Install or repair the ephemeral-port watch LaunchAgent on this host so TCP port pressure is observed.",
                                   maint, key, evidence=health))
            elif h_status == "stale" and is_live_host_observation(payload, host):
                out.append(finding("warning", "observation", f"{key}: port-watch health report is stale",
                                   "Check the ephemeral-port watch LaunchAgent on this host; its health report has stopped updating.",
                                   maint, key, evidence=health))
    by_blind = defaultdict(list)
    for row in (payload.get("sessions") or []):
        if not isinstance(row, dict):
            continue
        hk = row.get("host_key")
        if isinstance(hk, str) and hk and not row.get("stale_cached") and is_blind_process_row(row):
            by_blind[hk].append(row)
    for key, rows in sorted(by_blind.items()):
        if len(rows) >= t["blind_sessions_warn"]:
            maint = coord_maint if key in unreachable_hosts else maintenance_owner(config, host=key, live=live)
            out.append(finding("warning", "observation", f"{key}: {len(rows)} agent sessions have no readable screen",
                               "Launch worker loops inside an observable tmux server instead of detached processes, and verify collector socket coverage.",
                               maint, key, evidence={"count": len(rows), "projects": sorted({str(r.get("project_label") or "?") for r in rows})[:20],
                                                     "targets": [r.get("target_short") for r in rows[:15]]}))
    return out


def activity_findings(payload: dict, config: dict, by_mech: dict, issues: dict | None = None, live: set | None = None) -> list:
    t, out = config["thresholds"], []
    if live is None:
        live = live_claws(payload.get("sessions"), config)
    sessions = [r for r in (payload.get("sessions") or []) if isinstance(r, dict) and not r.get("stale_cached")]
    for row in sessions:  # prompts, stalls, usage stops, agent messages and composer drafts on supervisor or non-Mech sessions need direct attention
        status, role, host = str(row.get("status", "")), row.get("role"), row.get("host_key")
        if role not in ("claw", "mechbay", "other"):
            continue
        where = {"target": row.get("target_short"), "agent": row.get("agent")}
        role_subj = f"{role} session {row.get('project_label')}"
        if is_keystroke_prompt_row(row):
            out.append(build_human_blocker_finding(row, role_subj, role, host, None, where, "keystroke"))
        elif status.startswith("Goal stalled"):
            label = f"non-Mech session {row.get('project_label')}" if role == "other" else role_subj
            action = ("Inspect the session directly or register the repository in the fleet manifest if it is a fleet Mech."
                      if role == "other" else "Inspect the supervisor session directly and clear or restart the stalled goal before delegating.")
            out.append(finding("warning", "activity", f"{label} on {host}: goal stalled",
                               action, owner("user", "stalled-other" if role == "other" else "stalled-supervisor"), host, evidence=where))
        elif status.startswith("Goal hit usage limits"):
            label = f"non-Mech session {row.get('project_label')}" if role == "other" else role_subj
            out.append(finding("warning", "activity", f"{label} on {host} hit usage limits",
                               "Decide whether and when to resume; resumes spend usage.", owner("user", "usage"), host, evidence=where))
        if not is_keystroke_prompt_row(row):
            if is_agent_message_row(row):
                out.append(build_human_blocker_finding(row, role_subj, role, host, None, where, "agent_message"))
            elif has_composer_draft(row):
                out.append(build_human_blocker_finding(row, role_subj, role, host, None, where, "pasted_prompt"))
    for mech, rows in sorted(by_mech.items()):
        # A held Mech, or one whose goal-cycle state is unusable (fail closed), gets no writer findings.
        is_held = is_held_mech(mech, config) or cycle_blocks_writer(mech, config)
        for row in rows:
            status, host = str(row.get("status", "")), row.get("host_key")
            where = {"host": host, "target": row.get("target_short"), "agent": row.get("agent")}
            if is_keystroke_prompt_row(row):
                out.append(build_human_blocker_finding(row, mech, "mech", host, mech, where, "keystroke"))
            elif status.startswith("Goal hit usage limits"):
                out.append(finding("warning", "activity", f"{mech} on {host} hit usage limits", "Decide whether and when to resume; resumes spend usage.", owner("user", "usage"), host, mech, where))
            elif not is_held and status.startswith(("Goal stalled", "Goal paused")):
                stalled = status.startswith("Goal stalled")
                # A goal-cycle gate that forbids new work leaves a stalled or paused goal reported, never repaired,
                # resumed or closed (#132). Its owner, and otherwise any hand-back, follow the routing without the export
                # (#139, #145).
                goal_routing = cycle_routing_config(mech, config)
                restriction = cycle_backlog_restriction(cycle_gate(mech, config))
                writer = (None if restriction is not None
                          else discover_lane_writer(mech, by_mech, goal_routing, live=live, issues=issues))
                evidence = where
                if writer:
                    role, evidence = _writer_handback(where, writer, mech, config, issues)
                if writer and stalled:
                    action = (f"Diagnose the stall read-only from authoritative state (ledger, receipts, GitHub) and report the "
                              f"blocker for {writer}, {role}, or the user. Do not repair, edit "
                              "records, push or open PRs, and send no input to its session.")
                elif writer:
                    action = (f"Report whether to resume or close the paused goal, with the reason. Do not resume or close it "
                              f"or send input to its session: {writer} remains {role}.")
                elif restriction is not None and stalled:
                    action = (f"{restriction[0]}: diagnose the stall read-only from authoritative state (ledger, receipts, "
                              "GitHub) and report the blocker; do not repair, edit records, push or open PRs, and send no "
                              f"input to its session {restriction[1]}.")
                elif restriction is not None:
                    action = (f"{restriction[0]}: report whether to resume or close the paused goal, with the reason; do not "
                              f"resume or close it, and send no input to its session {restriction[1]}.")
                elif stalled:
                    action = "Diagnose the stall from authoritative state (ledger, receipts, GitHub); repair with verified facts or report the blocker."
                else:
                    action = "Propose resume or close with the reason; do not resume without approval."
                out.append(finding("warning" if stalled else "info", "activity",
                                   f"{mech} on {host}: goal {'stalled' if stalled else 'paused'}", action,
                                   mech_owner(mech, by_mech, goal_routing, live=live, issues=issues), host, mech, evidence))
            if not is_keystroke_prompt_row(row):
                if is_agent_message_row(row):
                    out.append(build_human_blocker_finding(row, mech, "mech", host, mech, where, "agent_message"))
                elif has_composer_draft(row):
                    out.append(build_human_blocker_finding(row, mech, "mech", host, mech, where, "pasted_prompt"))
        if is_held:
            continue
        states = [str(r.get("status", "")) for r in rows]
        flagged = any(
            s.startswith(("Goal stalled", "Goal paused", "Goal hit usage limits") + HUMAN_PROMPTS)
            or human_block_category(r) is not None
            for r, s in zip(rows, states)
        )
        unknown = any(
            s.upper().startswith("UNKNOWN") and human_block_category(r) is None
            for r, s in zip(rows, states)
        )  # an unreadable screen is not "not working"
        if rows and not flagged and not unknown and not any(s.startswith(("Pursuing goal", "Working")) for s in states):
            lane = mech_lane_label(mech, config, issues=issues) if has_role_routing(config) else "unknown"
            # Classify against the primary writer first: only discovery work may stay with a discovery-only claw.
            primary = claw_for_mech(mech, by_mech, config, live, issues=issues)
            is_discovery_lane = lane == "discover" and "discovery_supervisor" in claw_roles(config["claws"].get(primary))
            m_owner = mech_owner(mech, by_mech, config, live=live, issues=issues, discovery=is_discovery_lane)
            action = ("Run bounded source discovery and add_records up to the open-PR WIP cap, recording the discovery saturation ledger."
                      if is_discovery_lane else "Check the backlog and propose the next goal for this Mech.")
            evidence = {"states": dict(Counter(states))}
            if lane != "unknown":
                evidence["mode"] = lane
            gate = cycle_gate(mech, config)
            if gate is not None:
                evidence["stage_key"] = gate.get("stage_key")
                if not gate.get("discovery"):
                    # The canonical stage, a closure or supervisor hold, or the open-PR limit rules out discovery and a
                    # new goal: only the current stage's work, never a discovery claw (the lane is already capped).
                    # #145, #147: that work keeps the owner that the routing without the export (`idle_base`) gives the
                    # Mech's non-discovery work, so the cap never moves it to another claw.
                    m_owner = mech_owner(mech, by_mech, config, live=live, issues=issues)
                    action = cycle_stage_action(gate)
                    restriction = cycle_backlog_restriction(gate)
                    idle_base = without_cycle(config)
                    writer = (discover_lane_writer(mech, by_mech, idle_base, live=live, issues=issues)
                              if restriction is not None else None)
                    base_key = claw_for_mech(mech, by_mech, idle_base, live, issues=issues)
                    if restriction is not None or base_key:
                        # The owner that the routing without the export gives the Mech's non-discovery work (#145,
                        # #147): its writer claw when that claw may own such work; for a discovery-only writer, the
                        # stewardship or cycle claw that triages the Mech's issues without the export (and has its stale
                        # drafts unless a closure steward takes them), chosen without the capped routing's preference
                        # for the host of the Mech's sessions, so that one stewardship claw per host never splits a
                        # Mech's work. It gets the stage action under the lane cap alone and the hand-back below under a
                        # gate that forbids new work, under which a Mech that no claw writes without the export goes to
                        # user:unassigned-mech.
                        m_owner = mech_owner(mech, by_mech, idle_base, live=live, issues=issues)
                    # Otherwise (the lane cap alone, and no claw writes the Mech without the export) the capped routing
                    # keeps the stage action, so that the Mech's Stage-1 work has a claw (#148).
                    if writer:
                        # #142: with an active export no claw gets wider work than without it. Under a gate that forbids
                        # new work, a Mech whose only writer without the export is a discovery-only claw is handed back
                        # to it: whoever gets the finding reports and finishes, continues or starts nothing (the
                        # brief's Triage-only Mechs rule). Under the lane cap alone it is not handed back (see above).
                        action = (f"{restriction[0]}, at the `{gate.get('stage_key')}` stage: report the held obligations "
                                  f"and the stage state for {writer}, this Mech's only writer without the goal-cycle "
                                  "export, or the user. Do not finish, continue or start a goal, push, or delete a branch "
                                  f"or worktree, and send no input to its sessions {restriction[1]}.")
                        evidence = dict(_handback_evidence(evidence, writer), mode=evidence.get("mode"),
                                        lane_without_cycle="discover")
                else:
                    # add_records discovery (or the next goal at that stage) for a gated Mech: its dispatch block
                    # refreshes the export and re-checks the discovery bound first (#136).
                    evidence["cycle_discovery"] = True
            out.append(finding("info", "activity", f"{mech}: no session is working", action, m_owner, None, mech, evidence))
    absent = [mech for mech in (payload.get("canonical_mechs") or []) if isinstance(mech, str) and mech and mech not in by_mech and not is_held_mech(mech, config)]
    observed_hosts = [h for h in (payload.get("hosts") or ()) if isinstance(h, dict)]
    observed_host_keys = {h.get("key") for h in observed_hosts if isinstance(h.get("key"), str) and h.get("key")}
    expected_hosts = (
        {k for k in (config.get("hosts") or {}) if isinstance(k, str) and k}
        | {c.get("host") for c in (config.get("claws") or {}).values()
           if isinstance(c, dict) and isinstance(c.get("host"), str) and c.get("host")}
    )
    unobserved_error_codes = {
        "session_inventory_truncated", "runtime_candidates_truncated",
        "terminal_probe_failed", "terminal_tabs_truncated",
        "tmux_probe_failed", "tmux_probe_timed_out",
        "tmux_panes_truncated", "tmux_sockets_truncated",
        "collection_error",
    }
    any_host_unobserved = (
        not observed_hosts
        or not (expected_hosts <= observed_host_keys)
        or any(
            h.get("reachable") is False
            or h.get("snapshot_stale") is True
            or h.get("inventory_state") == "unknown"
            or any(
                isinstance(e, str) and (
                    (e.startswith("process_") and e != "process_start_unparsed")
                    or e.startswith("agent_identity_")
                    or e in unobserved_error_codes
                )
                for e in (h.get("errors") or ())
            )
            for h in observed_hosts
        )
    )
    stale_mechs = {
        r.get("project_label") for r in (payload.get("sessions") or ())
        if isinstance(r, dict) and r.get("stale_cached") and r.get("role") == "mech"
    }
    role_mode = has_role_routing(config)
    dormant = []
    for mech in absent:
        if role_mode and not any_host_unobserved and mech not in stale_mechs:
            lane = mech_lane_label(mech, config, issues=issues)
            if lane == "discover":
                primary = claw_for_mech(mech, by_mech, config, live, issues=issues)
                # A gated Mech in the discover lane whose discovery is paused (#136: evidence beyond the discovery
                # bound, or no refresh command) is not ready for discovery; it is listed as dormant instead.
                if (primary and live is not None and primary in live
                        and "discovery_supervisor" in claw_roles(config["claws"].get(primary))
                        and cycle_allows_discovery(mech, config)):
                    m_owner = mech_owner(mech, by_mech, config, live=live, issues=issues, discovery=True)
                    absent_evidence = {"mode": "discover", "states": {}}
                    gate = cycle_gate(mech, config)
                    if gate is not None and gate.get("discovery") is True:
                        # A gated Mech's discovery: its dispatch block refreshes and re-checks the export first (#136).
                        absent_evidence.update(stage_key=gate.get("stage_key"), cycle_discovery=True)
                    out.append(finding(
                        "info", "activity", f"{mech}: no active session (ready for discovery)",
                        "Run bounded source discovery and add_records up to the open-PR WIP cap, recording the discovery saturation ledger.",
                        m_owner, None, mech, absent_evidence,
                    ))
                    continue
        dormant.append(mech)
    if dormant:
        out.append(finding("info", "activity", f"{len(dormant)} fleet Mechs have no session on any observed host",
                           "Confirm each is intentionally dormant, or assign it to a claw (mech_owner) and start a supervised loop.",
                           owner("user", "dormant-mechs"), evidence={"mechs": dormant}))
    for key, claw in sorted(config["claws"].items()):
        c_host = claw.get("host") if isinstance(claw, dict) else None
        if not claw_matching_targets(payload, claw):
            host_candidates = claw_targets(payload, claw)
            non_default_matches = [
                t for t in host_candidates
                if t["transport"] == "tmux" and t.get("tmux_socket")
                and (claw.get("tmux_session") is None or t.get("tmux_session") == valid_tmux_session_name(claw.get("tmux_session")))
                and (claw.get("target_hint") is None or hint_matches(str(claw.get("target_hint")), t))
            ]
            if non_default_matches:
                sock = non_default_matches[0]["tmux_socket"]
                action = (f"Matching live claw on {c_host} runs on non-default tmux socket {sock!r}; "
                          f"move it to the default tmux server or deliver manually via tmux -L {shlex.quote(str(sock))}.")
            elif host_candidates:
                action = "No live claw session on that host matches this claw's tmux_session/target_hint; start the missing claw or update its binding."
            else:
                action = "Delegation to this claw is impossible until it runs; start it on that host (user-authorized)."
            out.append(finding("critical", "delegation", f"claw {key} has no live session on {c_host}",
                               action, owner("user", "claws"), c_host))
    host_sessions = [r for r in sessions if isinstance(r.get("host_key"), str) and r.get("host_key")]
    idle = Counter(r["host_key"] for r in host_sessions if str(r.get("status")) == "idle" and human_block_category(r) is None and r.get("role") in ("mech", "claw"))
    for host, count in sorted(idle.items()):
        if count >= t["idle_sessions_warn"]:
            out.append(finding("info", "hygiene", f"{host}: {count} idle Mech/claw sessions",
                               "Idle agent processes keep memory, swap and ports; close duplicates at an owned idle checkpoint (graceful exit).", maintenance_owner(config, host=host, live=live), host))
    non_working = Counter(r["host_key"] for r in host_sessions if not str(r.get("status", "")).startswith(("Pursuing goal", "Working")))
    totals = Counter(r["host_key"] for r in host_sessions)
    for host, count in sorted(non_working.items()):
        if count >= t["non_working_sessions_warn"]:
            out.append(finding("warning", "hygiene", f"{host}: {count} non-working agent sessions across all roles",
                               "Retire finished or duplicate sessions at an owned idle checkpoint to reclaim memory, swap and Terminal windows.",
                               maintenance_owner(config, host=host, live=live), host, evidence={"non_working": count, "total": totals[host]}))
    by_achieved = defaultdict(list)
    for r in host_sessions:
        if str(r.get("status", "")).startswith("Goal achieved") and parked_achieved_seconds(r) >= t["achieved_goal_age_hours"] * 3600:
            by_achieved[r["host_key"]].append(r)
    for host, rows in sorted(by_achieved.items()):
        if len(rows) >= 2:
            out.append(finding("info", "hygiene", f"{host}: {len(rows)} sessions parked at Goal achieved for {t['achieved_goal_age_hours']}h+",
                               "Record their outputs and close or assign the next goal so finished loops stop holding memory and swap.",
                               maintenance_owner(config, host=host, live=live), host,
                               evidence={"projects": [r.get("project_label") for r in rows[:15]], "targets": [r.get("target_short") for r in rows[:15]]}))
    multi = {mech: sorted({r["host_key"] for r in rows if isinstance(r.get("host_key"), str) and r.get("host_key")}) for mech, rows in sorted(by_mech.items())}
    multi = {m: hs for m, hs in multi.items() if len(hs) >= 2}
    if multi:
        out.append(finding("info", "hygiene", f"{len(multi)} Mechs have live sessions on multiple hosts",
                           "Keep one primary loop per Mech and retire duplicate sessions at an owned idle checkpoint.",
                           owner("xmechbay", "maintenance"), evidence={"mechs": multi}))
    return out


def backlog_findings(issues: dict, config: dict, by_mech: dict, live: set | None = None) -> list:
    t, out = config["thresholds"], []
    now = datetime.now(timezone.utc)
    coord_maint = owner("xmechbay", "maintenance")
    for mech, repo in sorted(issues.items()):
        if repo.get("error"):
            out.append(finding("warning", "observation", f"{mech}: GitHub query failed", "Check gh authentication and the repository name.", coord_maint, mech=mech, evidence={"error": repo["error"]}))
            continue
        if is_held_mech(mech, config):
            continue
        # Fail closed: an active goal-cycle export that cannot place this Mech in a canonical stage blocks its writer
        # findings (repairs, backlogs, triage). Read-only closure review and merge decisions do not depend on it.
        cycle_blocked = cycle_blocks_writer(mech, config)
        prs = repo.get("prs", [])
        open_ready = [p for p in prs if not p["draft"] and p["mergeable"] == "MERGEABLE" and p.get("review") != "CHANGES_REQUESTED"]
        ready = [p["number"] for p in open_ready if p["checks"] == "SUCCESS"]
        unreviewed_ready = [p["number"] for p in open_ready if p["checks"] == "SUCCESS" and p.get("review") != "APPROVED"]
        unchecked = [p["number"] for p in open_ready if p["checks"] is None]  # no checks ran: not "green"
        failing = [p["number"] for p in prs if p["checks"] in ("FAILURE", "ERROR")]
        stale = [p["number"] for p in prs if p["draft"] and (now - parse_time(p["updated_at"])).days >= t["pr_stale_days"]]
        reviewed_draft_heads = {
            h.strip() for h in (repo.get("reviewed_draft_heads") or ())
            if isinstance(h, str) and h.strip()
        }
        green_drafts = []
        green_draft_heads = []
        wip_drafts_skipped = []
        seen_draft_keys = set()
        for p in prs:
            if not (p.get("draft") and p.get("mergeable") == "MERGEABLE"
                    and p.get("checks") == "SUCCESS" and p.get("review") != "CHANGES_REQUESTED"):
                continue
            title = str(p.get("title") or "")
            if p.get("intentional_wip") is True or INTENTIONAL_WIP_RE.search(title):
                wip_drafts_skipped.append(p["number"])
                continue
            raw_sha = p.get("head_sha")
            head_sha = raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else None
            if head_sha and (p.get("reviewed_head_sha") == head_sha or head_sha in reviewed_draft_heads):
                continue
            dedup_key = (p["number"], head_sha)
            if dedup_key in seen_draft_keys:
                continue
            seen_draft_keys.add(dedup_key)
            green_drafts.append(p["number"])
            green_draft_heads.append({"number": p["number"], "head_sha": head_sha})
        closure_key = closure_claw_for_mech(mech, config, by_mech=by_mech, live=live)
        merging_key = (closure_key if closure_key and has_merge_authority(config["claws"].get(closure_key))
                       and not is_infra_repo(config, repo.get("repo")) else None)
        if ready and merging_key:
            out.append(finding("info", "backlog", f"{mech}: {len(ready)} PRs mergeable with green checks",
                               "Under your merge authority: review each exact PR head adversarially via gh, merge only those that pass "
                               "(pinned with --match-head-commit) and log each; list doubtful PRs for the user instead of merging them.",
                               owner("claw", merging_key), mech=mech,
                               evidence={"repo": repo["repo"], "prs": ready[:30], "mergeable_without_checks": unchecked[:30]}))
        elif ready:
            out.append(finding("info", "backlog", f"{mech}: {len(ready)} PRs mergeable with green checks",
                               "Review each PR adversarially before any merge proposal; merging stays the user's decision.", owner("user", "merges"), mech=mech,
                               evidence={"repo": repo["repo"], "prs": ready[:30], "mergeable_without_checks": unchecked[:30]}))
        if closure_key and unreviewed_ready and not merging_key:
            out.append(finding("info", "backlog", f"{mech}: {len(unreviewed_ready)} green PRs awaiting closure-steward diff review",
                               "Review each exact PR head read-only via gh, file issues for any defects, and record verified merge candidates without merging or editing branches.",
                               owner("claw", closure_key), mech=mech,
                               evidence={"repo": repo["repo"], "prs": unreviewed_ready[:30], "mergeable_without_checks": unchecked[:30]}))
        if green_drafts:
            gd_owner = owner("claw", closure_key) if closure_key else owner("user", "merges")
            gd_action = (
                "Inspect each green draft PR head read-only via gh, classify intentional_wip vs ready_for_undraft_review, "
                "record exact head SHA and findings, and leave undraft/merge decisions to the owner (never undraft or merge automatically)."
                if closure_key else
                "No live closure_steward in scope: inspect each green draft PR head to classify intentional_wip vs "
                "ready_for_undraft_review before undrafting; undrafting and merging stay separate owner decisions."
            )
            out.append(finding(
                "info", "backlog", f"{mech}: {len(green_drafts)} green draft PRs awaiting pre-undraft classification",
                gd_action, gd_owner, mech=mech,
                evidence={
                    "repo": repo["repo"],
                    "prs": green_drafts[:30],
                    "draft_heads": green_draft_heads[:30],
                    "classification": "pre_undraft_readiness",
                    "intentional_wip_skipped": wip_drafts_skipped[:30],
                },
            ))
        # A gate that forbids new work (supervisor hold, unrecognized tick, open-PR limit, closure hold) leaves report,
        # triage and close actions only.
        restriction = cycle_backlog_restriction(cycle_gate(mech, config))
        if failing and not cycle_blocked:
            if restriction is None:
                failing_action = "Fix or close each failing PR; file an issue for any infrastructure cause."
            elif restriction[2]:
                failing_action = (f"{restriction[0]}: report each failing PR's cause (file an issue for an infrastructure "
                                  "cause) and close abandoned ones; fix only a PR that closes a held obligation, and split "
                                  f"or open no PR {restriction[1]}.")
            else:
                failing_action = (f"{restriction[0]}: report each failing PR's cause (file an issue for an infrastructure "
                                  f"cause) and close abandoned ones; fix, advance, split or open no PR {restriction[1]}.")
            out.append(finding("warning", "backlog", f"{mech}: {len(failing)} PRs with failing checks",
                               failing_action, mech_owner(mech, by_mech, config, live=live, issues=issues), mech=mech, evidence={"repo": repo["repo"], "prs": failing[:30]}))
        if stale and (closure_key or not cycle_blocked):
            # Without a closure steward, the owner and otherwise any hand-back follow the routing without the export
            # (#139, #145); a gate that forbids new work leaves report and close actions (#132).
            stale_routing = cycle_routing_config(mech, config)
            stale_owner = owner("claw", closure_key) if closure_key else mech_owner(mech, by_mech, stale_routing, live=live, issues=issues)
            stale_evidence = {"repo": repo["repo"], "prs": stale[:30]}
            writer = (None if closure_key or restriction is not None
                      else discover_lane_writer(mech, by_mech, stale_routing, live=live, issues=issues))
            if closure_key:
                stale_action = "Inspect stale drafts read-only via gh, classify obsolete vs salvageable drafts, and route closure or handoff actions without pushing to another writer's branch."
            elif writer:
                role, stale_evidence = _writer_handback(stale_evidence, writer, mech, config, issues)
                stale_action = ("Inspect each stale draft via gh without writing to the repository: close an obsolete one "
                                f"with a reason, and report a salvageable one to hand back to {writer}, {role}. Never "
                                "advance, rebase or push to another session's branch.")
            elif restriction is not None:
                stale_action = (f"{restriction[0]}: report each stale draft and close obsolete ones with a reason; advance "
                                f"(undraft), split or open no PR {restriction[1]}.")
            else:
                stale_action = "Advance, split or close each stale draft with a reason."
            out.append(finding("info", "backlog", f"{mech}: {len(stale)} draft PRs untouched for {t['pr_stale_days']}+ days",
                               stale_action, stale_owner, mech=mech, evidence=stale_evidence))
        open_prs = repo.get("open_prs") or 0
        if cycle_blocked:
            pass  # cycle_findings reports why this Mech's writer routing is blocked
        elif open_prs >= t["pr_backlog_warn"]:
            out.append(finding("warning", "backlog", f"{mech}: {open_prs} open PRs, {repo.get('open_issues')} open issues",
                               "Batch the review queue by theme (fleet-issue-review) and stop opening new PRs until it shrinks.", mech_owner(mech, by_mech, config, live=live, issues=issues), mech=mech, evidence={"repo": repo["repo"]}))
        elif (repo.get("open_issues") or 0) >= t["issue_steward_warn"]:
            out.append(issue_backlog_finding(mech, repo, open_prs, config, by_mech, live, issues, restriction))
    return out


def without_cycle(config: dict) -> dict:
    """The config as routing reads it without a goal-cycle export: the baseline that an active export may only narrow."""
    return {key: value for key, value in config.items() if key != "_cycle"}


def issue_backlog_finding(mech: str, repo: dict, open_prs: int, config: dict, by_mech: dict, live: set | None,
                          issues: dict | None, restriction: tuple | None) -> dict:
    """The finding for an open-issue backlog at or above issue_steward_warn. An active goal-cycle export only narrows
    it (#132). Whether the issues are resolved or only triaged, and by which claw, follows the routing without the
    export (`without_cycle`), so the cycle's lane cap (`cycle_capped_mode`) never turns a `discover`-lane
    triage-only finding into resolve work, in any gate state. A gate that forbids new work
    (`cycle_backlog_restriction`) then leaves triage and close actions only, whoever owns the finding. A finding made
    triage-only by the export is marked `cycle_triage_only`, which the brief's role boundaries list."""
    title = f"{mech}: {repo.get('open_issues')} open issues, {open_prs} open PRs"
    base = without_cycle(config)
    discover_lane = has_role_routing(config) and mech_lane_label(mech, base, issues=issues) == "discover"
    lane_now = mech_lane_label(mech, config, issues=issues) if discover_lane else None
    capped = discover_lane and lane_now != "discover"
    evidence = {"repo": repo["repo"], "mode": "discover"} if discover_lane else {"repo": repo["repo"]}
    if capped:
        evidence.update(mode=lane_now, lane_without_cycle="discover")
    triage = "open issues only (label, deduplicate, close obsolete ones with a reason) via gh"
    restricted = (None if restriction is None else
                  f"{restriction[0]}: triage {triage}; resolve none, edit no record files and open no PR {restriction[1]}.")
    cycle_triage_only = restricted is not None
    triage_key = issue_triage_claw_for_mech(mech, config, live=live) if discover_lane else None
    if discover_lane and not triage_key:
        # The opt-in keeps the Mech in the discover lane but no claw can triage its issues: never hand issue
        # resolution to the discovery claw (it must not edit existing records).
        return finding("warning", "observation", f"{mech}: {repo.get('open_issues')} open issues and no claw to triage them",
                       "Give a stewardship or cycle supervisor claw this Mech in its scope, or set "
                       "discover_ignores_issue_backlog to false.", owner("user", "config"), mech=mech, evidence=evidence)
    if triage_key and triage_key == claw_for_mech(mech, by_mech, base, live, issues=issues):
        # The triage claw is this discover-lane Mech's own writer (a claw that is not discovery-only, such as a cycle
        # supervisor), so it resolves the issues itself; the opt-in only keeps them from pausing discovery.
        if restricted:
            action = restricted
        elif capped:
            action = ("Triage and resolve open review/curation issues by theme (fleet-issue-review) as this Mech's writer; "
                      "the goal cycle keeps it out of discovery meanwhile.")
        else:
            action = ("Triage and resolve open review/curation issues by theme (fleet-issue-review) as this Mech's "
                      "writer; discover_ignores_issue_backlog keeps it in the discover lane, so they do not pause "
                      "discovery.")
        key = owner("claw", triage_key)
    elif triage_key:
        # Without the export the Mech is in the discover lane (discover_ignores_issue_backlog) with another writer, or
        # none, so the stewardship or cycle claw triages issues without editing records, also under the cycle's lane
        # cap. The Mech is triage-only for that claw only while a discovery-only claw is its writer
        # (`discover_lane_writer`), which the cap rules out.
        if not capped and discover_lane_writer(mech, by_mech, config, live=live, issues=issues):
            evidence["triage_only"] = True
        if restricted:
            action = restricted
        elif capped:
            action = (f"Triage {triage}; resolve none, edit no record files and open no PR for them: without the goal "
                      "cycle this Mech is in the discover lane, where its issues are triage-only, and the cycle's lane cap "
                      "does not change that.")
            cycle_triage_only = True
        else:
            action = f"Triage {triage}; do not edit record files or open PRs while this Mech is in the discover lane."
        key = owner("claw", triage_key)
    else:
        action = restricted or ("Triage and resolve open review/curation issues by theme (fleet-issue-review) before "
                                "starting new record discovery.")
        key = mech_owner(mech, by_mech, config, live=live, issues=issues)
    if cycle_triage_only:
        evidence["cycle_triage_only"] = True
    return finding("info", "backlog", title, action, key, mech=mech, evidence=evidence)


def configured_mech_names(config: dict) -> set:
    """Mech names the config itself mentions: `mech_owner` and `repos` keys and explicit claw scopes."""
    names = {m for m in list(config.get("mech_owner") or {}) + list(config.get("repos") or {}) if isinstance(m, str)}
    for claw in (config.get("claws") or {}).values():
        if not isinstance(claw, dict):
            continue
        for field in ("mechs", "cohort_mechs", "closure_mechs"):
            raw = claw.get(field)
            if isinstance(raw, list):
                names.update(m.strip() for m in raw if isinstance(m, str) and m.strip() and m.strip() != "*")
    return names


def held_mechs_findings(config: dict, known_mechs) -> list:
    """Held names matching no observed or configured Mech (case-insensitively): the intended Mech is not held."""
    known = {m.strip().casefold() for m in known_mechs if isinstance(m, str) and m.strip()}
    known |= {m.casefold() for m in configured_mech_names(config)}
    return [finding("warning", "observation", f"held_mechs names {name!r}, which matches no known Mech",
                    "Check the name against the fleet manifest; until it matches, the intended Mech is not held.",
                    owner("user", "config"))
            for name in held_mechs_list(config) if name.casefold() not in known]


def rank(findings: list) -> list:
    return sorted(findings, key=lambda f: (SEVERITY_ORDER[f["severity"]], f["category"], f.get("host") or "", f.get("mech") or "", f["title"]))


def analyze(payload: dict, resources: dict, issues: dict, config: dict) -> list:
    sessions = payload.get("sessions") or []
    by_mech = mech_sessions(sessions)
    live = live_claws(sessions, config)
    mechs = {m for m in (payload.get("canonical_mechs") or []) if isinstance(m, str) and m} | set(issues or {})
    _, report_findings = reconcile_payload_reports(payload, config)
    findings = (config_findings(config) + held_mechs_findings(config, mechs | set(by_mech))
                + cycle_config_findings(config, mechs | set(by_mech))
                + cycle_findings(config, by_mech, live=live, issues=issues)
                + host_observation_findings(payload, config, live=live)
                + resource_findings(resources or {}, config, by_mech, mechs, issues=issues, live=live)
                + activity_findings(payload, config, by_mech, issues=issues, live=live)
                + backlog_findings(issues or {}, config, by_mech, live=live)
                + report_findings)
    ranked = rank(findings)
    for number, item in enumerate(ranked, 1):
        item["id"] = f"F{number:03d}"
    return ranked


# --------------------------------------------------------------------------- report

def owner_label(o: dict) -> str:
    return {"user": "user", "claw": "claw", "xmechbay": "XMechBay"}[o["kind"]] + (f":{o['key']}" if o.get("key") else "")


def mech_lane_label(mech: str, config: dict, issues: dict | None = None) -> str:
    if is_held_mech(mech, config):
        return "held"
    if cycle_blocks_writer(mech, config):
        return "cycle-blocked"
    explicit = config["mech_owner"].get(mech)
    if explicit in config["claws"] and is_writer_claw(config["claws"][explicit]):
        return "pinned"
    if any(is_writer_claw(claw) and mech in claw_mechs(claw) for claw in config["claws"].values()):
        return "pinned"
    return cycle_capped_mode(mech, issues, config)


def session_state_cell(row: dict) -> str:
    host = row.get("host_key")
    status = row.get("status")
    cat = human_block_category(row)
    if cat == "keystroke" and is_agy_work_fixable_row(row):
        return f"{host}: {status} [agy-work fixable]"
    if cat == "agent_message":
        return f"{host}: {status} [awaiting reply]"
    if cat == "pasted_prompt":
        tag = "pasted not running" if is_pasted_prompt_row(row) else "draft"
        return f"{host}: {status} [{tag}]"
    return f"{host}: {status}"


def render_report(run_id: str, payload: dict, resources: dict, issues: dict, findings: list, config: dict) -> str:
    lines = [f"# Fleet operations report {run_id}", "",
             f"Sessions observed {payload.get('generated_at')} ({payload.get('mode')}); resources and backlog collected for this run. "
             "Screen-derived states are observations, not verified completion.", "", "## Hosts", "",
             "| Host | Free GiB | Swap used/total GiB | Load (1m) | /tmp GiB | user temp GiB | Codex logs GiB | Guard | Sessions |",
             "|---|---:|---|---:|---:|---:|---:|---|---:|"]
    live_rows = [r for r in (payload.get("sessions") or []) if isinstance(r, dict) and not r.get("stale_cached")]
    counts = Counter(r["host_key"] for r in live_rows if isinstance(r.get("host_key"), str) and r["host_key"])
    payload_hosts = {h["key"] for h in (payload.get("hosts") or []) if isinstance(h, dict) and isinstance(h.get("key"), str) and h["key"]}
    for host in sorted({k for k in (resources or {}) if isinstance(k, str) and k} | payload_hosts | set(counts)):
        r = (resources or {}).get(host) or {}
        if r.get("error"):
            lines.append(f"| {host} | probe failed: {r['error'][:60]} | | | | | | | {counts.get(host, 0)} |")
            continue
        tmp = [t.get("gib") for t in (r.get("tmp_roots") or []) if isinstance(t, dict)] + [None, None]
        g = r.get("guard") or {}
        guard = "not installed" if not g.get("installed") else f"{g.get('status')} (exit {g.get('exit_code')}, skipped {sum((g.get('skipped') or {}).values())})"
        swap = r.get("swap") or {}
        lines.append(f"| {host} | {(r.get('disk') or {}).get('free_gib')} | {swap.get('used_gib')}/{swap.get('total_gib')} | {round((r.get('loadavg') or [0])[0], 1)} | {tmp[0]} | {tmp[1]} | {(r.get('codex_sessions') or {}).get('gib')} | {guard} | {counts.get(host, 0)} |")
    tones = ((payload.get("stats") or {}).get("tone_counts")) or {}
    by_mech = mech_sessions(live_rows)
    live = live_claws(live_rows, config)
    role_mode = has_role_routing(config)
    lines += ["", "## Activity", "", f"Session tones: {', '.join(f'{k} {v}' for k, v in sorted(tones.items()))}."]
    hb_counts = Counter(human_block_category(r) for r in live_rows if human_block_category(r) is not None)
    agy_fixable_total = sum(1 for r in live_rows if human_block_category(r) == "keystroke" and is_agy_work_fixable_row(r))
    hb_total = sum(hb_counts.values())
    if hb_total:
        agy_note = f" [{agy_fixable_total} fixable via agy-work -c]" if agy_fixable_total else ""
        lines.append(
            f"Human blockers: {hb_total} ({hb_counts['keystroke']} keystroke/TUI prompts{agy_note}, "
            f"{hb_counts['agent_message']} agent messages awaiting reply, "
            f"{hb_counts['pasted_prompt']} pasted/unsent composer prompts)."
        )
    if role_mode:
        lines += ["", "### Claw roles", ""]
        for key, claw in sorted(config["claws"].items()):
            if isinstance(claw, dict):
                roles_txt = ", ".join(claw_roles(claw)) or "untyped"
                lines.append(f"- `{key}` ({claw.get('host')}): {roles_txt}")
        lines += ["", "| Mech | Lane | Sessions (host: state) | Responsible claw |", "|---|---|---|---|"]
        for mech in sorted(set(by_mech) | {m for m in (payload.get("canonical_mechs") or []) if isinstance(m, str) and m}):
            states = ", ".join(session_state_cell(r) for r in by_mech.get(mech, [])) or "none"
            lane = mech_lane_label(mech, config, issues=issues)
            # The claw that gets the Mech's findings: a discovery-only primary writer keeps only discover-lane work.
            m_owner = mech_owner(mech, by_mech, config, live=live, issues=issues, discovery=(lane == "discover"))
            resp = ("held" if is_held_mech(mech, config) else "cycle-blocked" if cycle_blocks_writer(mech, config)
                    else (m_owner["key"] if m_owner["kind"] == "claw" else "unassigned"))
            lines.append(f"| {mech} | {lane} | {states} | {resp} |")
    else:
        lines += ["", "| Mech | Sessions (host: state) | Responsible claw |", "|---|---|---|"]
        for mech in sorted(set(by_mech) | {m for m in (payload.get("canonical_mechs") or []) if isinstance(m, str) and m}):
            states = ", ".join(session_state_cell(r) for r in by_mech.get(mech, [])) or "none"
            resp = ("held" if is_held_mech(mech, config) else "cycle-blocked" if cycle_blocks_writer(mech, config)
                    else (claw_for_mech(mech, by_mech, config, live, issues=issues) or "unassigned"))
            lines.append(f"| {mech} | {states} | {resp} |")
    if issues:
        lines += ["", "## Backlog", "", "| Mech | Repository | Open issues | Open PRs | Drafts | Failing checks |", "|---|---|---:|---:|---:|---:|"]
        for mech, repo in sorted(issues.items()):
            prs = repo.get("prs", [])
            lines.append(f"| {mech} | {repo.get('repo')} | {repo.get('open_issues', '?')} | {repo.get('open_prs', '?')} | "
                         f"{sum(p['draft'] for p in prs)} | {sum(p['checks'] in ('FAILURE', 'ERROR') for p in prs)} |")
    report_rows, _ = reconcile_payload_reports(payload, config)
    if report_rows:
        lines += [
            "", "## Claw reports & session bindings", "",
            "| Host | Claw | Run | Session | Visible | Artifacts |",
            "|---|---|---|---|---|---|",
        ]
        def _md_cell(val: object) -> str:
            return str(val).replace("|", "\\|").replace("\r", " ").replace("\n", " ")

        for rr in report_rows:
            arts = [
                name for flag, name in (
                    ("has_canary_json", "canary"),
                    ("has_report_md", "report"),
                    ("has_summary_json", "summary"),
                )
                if rr.get(flag)
            ]
            art_str = ",".join(arts) if arts else "brief-only"
            sess_str = rr.get("visible_session") or rr.get("tmux_session") or "unmapped"
            vis_str = "yes" if rr.get("session_visible") else "NO (hidden)"
            lines.append(
                f"| {_md_cell(rr.get('host') or '—')} | {_md_cell(rr.get('claw'))} | {_md_cell(rr.get('run'))} "
                f"| {_md_cell(sess_str)} | {vis_str} | {art_str} |"
            )
    if isinstance(config.get("_cycle"), dict):
        lines += render_cycle_section(config["_cycle"])
    lines += ["", "## Findings", "", "| ID | Severity | Category | Owner | Finding | Action |", "|---|---|---|---|---|---|"]
    for f in findings:
        lines.append(f"| {f['id']} | {f['severity']} | {f['category']} | {owner_label(f['owner'])} | {f['title']} | {f['action']} |")
    by_owner = Counter(owner_label(f["owner"]) for f in findings)
    lines += ["", "## Delegation summary", ""] + [f"- {k}: {v} findings" for k, v in sorted(by_owner.items())]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- plan

def _ticked(names, sep: str = ", ") -> str:
    return sep.join(f"`{n}`" for n in names)


# Brief text names goal-cycle stages by key only: stage numbers differ between goal-cycle versions.
_CLOSURE_STEPS_TEXT = _ticked(CLOSURE_POLICY_STEPS)
_CLOSURE_EVIDENCE_TEXT = _ticked(CLOSURE_EVIDENCE_FIELDS)
_OBLIGATION_STATES_TEXT = _ticked(CLOSURE_OBLIGATION_STATES, "/")
_OPEN_OBLIGATION_TEXT = _ticked([s for s in CLOSURE_OBLIGATION_STATES if s != "verified"], " or ")
# `blocked_closure_holds_goal` is a canonical `pr_maintenance_policy` flag (in goal-cycle versions that define it):
# a PR marked `blocked`, a blocked shared-check fix or an exceeded open-PR limit holds the goal. An open
# cleanup obligation is one more case that XMechBay adds, not the flag's definition.
_BLOCKED_CLOSURE_TEXT = (
    "Where the goal cycle's `pr_maintenance_policy` sets `blocked_closure_holds_goal`, a PR marked `blocked`, a "
    "blocked shared-check fix or more open non-draft PRs than the open-PR limit holds the goal. XMechBay adds one "
    f"closure rule: a cleanup obligation still {_OPEN_OBLIGATION_TEXT} also holds the goal open."
)
_CLOSURE_RECORD_TEXT = (
    f"Record per-PR closure evidence ({_CLOSURE_EVIDENCE_TEXT}), with each cleanup obligation in one of XMechBay's "
    f"states {_OBLIGATION_STATES_TEXT}. {_BLOCKED_CLOSURE_TEXT}"
)
STAGE_KEY_NOTE = "- Stages are named by goal-cycle key; stage numbers differ between goal-cycle versions, so never act on a stage number."

ROLE_BRIEF_RULES = {
    "discovery_supervisor": (
        "- Discovery lane (the `add_records` stage only): create net-new record files and source saturation ledgers "
        "only (`add/...` branches under `~/agent-work/<Mech>-discovery/`). Do not edit existing records (the "
        "`causal_graphs` and `protein_examples` stages edit existing records and belong to `stewardship_supervisor`), "
        "schemas or workflows, and stop opening new PRs on any Mech that reaches {pr_cap} open PRs or a failing check."
    ),
    "stewardship_supervisor": (
        "- Stewardship lane (the `open_issue_triage` stage, the `causal_graphs` and `protein_examples` stages that "
        "edit existing records, the `record_review` and `resolve_review_findings` stages, and failing-PR repairs "
        "outside a systemic CI-failure cohort): work under `~/agent-work/<Mech>-steward/`. Pause new record additions "
        "on these Mechs until open PRs drop below {pr_cap} and status checks pass."
    ),
    "infrastructure_supervisor": (
        "- Infrastructure lane (the `infrastructure` stage, tracked in the `INFRA_TASKS.md` notebook): fix shared "
        "CI/workflow/schema causes once on `main`, advance `INFRA_TASKS.md` and shared exporters, and bootstrap "
        "explicitly assigned repositories."
    ),
    "closure_steward": (
        "- Closure lane (read-only): hold each PR to the canonical `closure_policy`, whose steps run in order "
        f"({_CLOSURE_STEPS_TEXT}) and none may be skipped. Your part is the read-only review, issues and evidence; the "
        "merge and cleanup steps belong to others. Inspect PR diffs and checks on each exact head SHA via `gh`, classify green drafts "
        "(`intentional_wip` vs `ready_for_undraft_review`) without undrafting, and file an issue for every review "
        "defect. Fixes change the head: under `rereview_after_fixes`, the new head needs an independent re-review, and "
        "only that re-reviewed head, with green checks, can become a merge candidate. "
        f"{_CLOSURE_RECORD_TEXT} Distinguish merge-queue submission from an actual remote merge. "
        "Never merge, push to another session's branch, undraft automatically, or edit Mech checkouts."
    ),
    "closure_steward_merge": (
        "- Closure lane with owner-granted merge authority (`after_per_pr_review`): for non-draft Mech repositories "
        f"in your scope only, follow the canonical `closure_policy` steps in order ({_CLOSURE_STEPS_TEXT}); no step "
        "may be skipped. Merge a PR only when your own independent adversarial review finds no unresolved defect, every "
        "defect has an issue and has been addressed, and, when fixes changed the head (`rereview_after_fixes`), an "
        "independent re-review of the new head passes; every check on that re-reviewed head must be green, and nothing "
        "in the PR or its issues may ask for the owner's decision. Never auto-undraft green drafts (classify "
        "`intentional_wip` vs `ready_for_undraft_review` only). Merge with "
        "`gh pr merge <n> --repo <owner/repo> --match-head-commit <sha>` (the repository's merge method), where "
        "`<sha>` is the re-reviewed head that the last independent review and checks passed, never an earlier "
        "reviewed head. Verify the actual remote merge (not just merge-queue submission) and delete the remote branch. "
        f"{_CLOSURE_RECORD_TEXT} Route the writer host's local branch and worktree cleanup to that host when it is "
        "reachable. Put anything doubtful on the owner's decision list instead. Never merge XMechBay, claw or other "
        "infrastructure repositories, never push to another session's branch, and never edit Mech checkouts."
    ),
    "fleet_maintainer": (
        "- Maintainer lane: run read-only inventories first (`fleet-repo-crud-cleanup`, `disk-usage-report`), clean only "
        "approved regenerable scratch on this host, refresh checkouts at idle checkpoints, and retire duplicate/completed "
        "loops only via the graceful exit protocol."
    ),
    "cycle_supervisor": (
        "- Cycle supervisor lane: before advancing stages, verify each PR's `closure_policy` receipt against the "
        f"actual repository state: every step in order ({_CLOSURE_STEPS_TEXT}), none skipped, and the evidence fields "
        f"{_CLOSURE_EVIDENCE_TEXT}. The merged head must be the independently re-reviewed head "
        "(`rereview_after_fixes`), and a merge-queue submission is not a remote merge. "
        f"{_BLOCKED_CLOSURE_TEXT} Keep at most one primary loop per Mech."
    ),
}

BRIEF_EVIDENCE_LIMIT = 600
BRIEF_DRAFT_HEADS_SHOWN = 3


def _brief_scalar_list(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(
        isinstance(x, (int, str)) and not isinstance(x, bool) for x in value)


def brief_evidence_text(evidence: object, limit: int = BRIEF_EVIDENCE_LIMIT) -> str:
    """Compact evidence JSON for one brief line, never cut mid-value. Draft heads come first, summarized as a
    count plus a PR-number-to-full-SHA map of the first few (null for a missing SHA); other keys follow, shortest
    first. A list of numbers or strings that does not fit keeps its leading whole items (its full length goes
    under `shortened_lists`); any other value that does not fit is left out and named under `omitted_keys`."""
    if not isinstance(evidence, dict) or not evidence:
        return ""
    ev = dict(evidence)
    heads = ev.get("draft_heads")
    if isinstance(heads, list):
        first = {}
        for h in heads[:BRIEF_DRAFT_HEADS_SHOWN]:
            if isinstance(h, dict):
                sha = h.get("head_sha")
                first[str(h.get("number"))] = sha if isinstance(sha, str) and sha else None
        ev["draft_heads"] = {"count": len(heads), "first": first}
    items = sorted(((str(k), v) for k, v in ev.items()),
                   key=lambda kv: (kv[0] != "draft_heads", len(json.dumps(kv[1], sort_keys=True)), kv[0]))
    parts, omitted, shortened, size = [], [], {}, 2
    for key, value in items:
        prefix = f"{json.dumps(key)}: "
        room = limit - size - (2 if parts else 0) - len(prefix)
        encoded = json.dumps(value, sort_keys=True)
        if len(encoded) > room and _brief_scalar_list(value):
            kept = []
            for item in value:
                if len(json.dumps(kept + [item])) > room:
                    break
                kept.append(item)
            if kept:
                encoded = json.dumps(kept)
                shortened[key] = len(value)
        if len(encoded) <= room:
            parts.append(prefix + encoded)
            size += len(prefix) + len(encoded) + (2 if len(parts) > 1 else 0)
        else:
            shortened.pop(key, None)
            omitted.append(key)
    if shortened:
        parts.append(f"\"shortened_lists\": {json.dumps(shortened, sort_keys=True)}")
    if omitted:
        parts.append(f"\"omitted_keys\": {json.dumps(sorted(omitted))}")
    return "{" + ", ".join(parts) + "}"

BRIEF_RULES = """## Rules for this brief
- Re-read live state first; this brief was prepared from a read-only snapshot and can be stale.
- Assess, then act on one Mech end to end (the canary) before fanning out to the rest.
- {merge_rule}, no answering approval, question, sign-in, trust or update prompts, no paid provider credits, no mentions of people or accounts.
- Never reset or rewrite ledgers, receipts or status; repair only with verified facts.
- Keep all work in ~/agent-work/ or a repository's .temp/, never in /tmp or $TMPDIR; point test basetemps there too.
- Resuming goals spends usage: propose resumes in the report instead of resuming many sessions.
- Do not start disk-heavy work (KG builds, full-corpus validations, large fixtures) while the host has less than {disk_floor} GiB free; delete only regenerable scratch you created.
"""


def render_brief(run_id: str, claw_key: str, claw: dict, items: list, report_dir: str, thresholds: dict,
                 cycle_view: dict | None = None) -> str:
    lines = [f"# XMechBay fleet-ops brief {run_id} for {claw.get('label', claw_key)}", "",
             "Prepared by the XMechBay fleet-ops skill from read-only observation of sessions, host resources and GitHub.", "",
             "## Your Mechs needing attention", ""]
    for f in items:
        evidence = brief_evidence_text(f["evidence"])
        lines.append(f"- [{f['severity']}] {f['id']} {f['title']}. Action: {f['action']}" + (f" Evidence: {evidence}" if evidence else ""))
    if cycle_view is not None:
        lines += cycle_brief_lines(cycle_view, items)
    merges = has_merge_authority(claw)
    role_keys = ["closure_steward_merge" if (r == "closure_steward" and merges) else r for r in claw_roles(claw)]
    role_lines = [ROLE_BRIEF_RULES[r].format(pr_cap=thresholds["pr_backlog_warn"]) for r in role_keys if r in ROLE_BRIEF_RULES]
    triage_only = sorted({f.get("mech") for f in items if (f.get("evidence") or {}).get("triage_only") and f.get("mech")})
    if triage_only:
        role_lines.append(
            f"- Triage-only Mechs ({', '.join(triage_only)}): another claw is their only writer while they are in the discover "
            "lane. For these, work through gh without writing to the repository: label, deduplicate and close obsolete issues, "
            "and close obsolete stale drafts, each with a reason; report stalls, paused goals, salvageable drafts and large "
            "watched paths for that claw or the user. Do not "
            "run record_review, resolve_review_findings or repairs, edit record files, advance or push to any branch, open "
            "PRs, or resume goals or send input to their sessions.")
    cycle_triage = sorted({f.get("mech") for f in items
                           if (f.get("evidence") or {}).get("cycle_triage_only") and f.get("mech")})
    if cycle_triage:
        role_lines.append(
            f"- Goal-cycle triage-only issue backlogs ({', '.join(cycle_triage)}): each finding names why (a goal-cycle "
            "gate that forbids new work, or the cycle's lane cap on a Mech whose issues are triage-only in the discover "
            "lane). For these backlogs, label, deduplicate and close obsolete issues with a reason via gh; resolve none, "
            "edit no record files and open no PR for them.")
    if set(claw_roles(claw)) & SUPERVISOR_ROLES:
        role_lines.append(STAGE_KEY_NOTE)
    if role_lines:
        lines += ["", "## Role boundaries", ""] + role_lines
    merge_rule = "No merges except under the closure lane's merge authority above" if merges else "No merges"
    lines += ["", BRIEF_RULES.format(disk_floor=thresholds["disk_critical_gib"], merge_rule=merge_rule).rstrip(), "", "## Report", "",
              f"Write {report_dir}/report.md and summary.json: one row per Mech (state, action taken, PRs, remaining blockers, decision needed from the user), then stop."]
    return "\n".join(lines) + "\n"


def has_merge_authority(claw: object) -> bool:
    """True only for a closure_steward claw whose config grants a known merge scope."""
    return (isinstance(claw, dict) and claw.get("merge_authority") in MERGE_AUTHORITY_VALUES
            and "closure_steward" in claw_roles(claw) and not (set(claw_roles(claw)) & SUPERVISOR_ROLES))


def is_infra_repo(config: dict, repo: object) -> bool:
    """True when `repo` (OWNER/REPO) is one of the configured infrastructure repositories."""
    return isinstance(repo, str) and repo.lower() in {str(v).lower() for v in config.get("infra_repos", {}).values()}


def render_goal(run_id: str, brief_path: str, report_dir: str, merge_authority: bool = False) -> str:
    merge_rule = "merges only as the brief's merge authority allows" if merge_authority else "no merges"
    text = (f"XMechBay fleet-ops {run_id}: read {brief_path} and carry it out for the Mechs it lists. "
            f"Follow its rules: re-read live state, one canary Mech end to end before the rest, {merge_rule}, "
            "no answering prompts, no paid credits, nothing in /tmp. "
            f"Write the report it names under {report_dir}, then stop.")
    if len(text) > GOAL_LIMIT:
        raise ValueError("goal text over the 1000-character limit")
    return text


def claw_targets(payload: dict, claw: dict) -> list:
    """Live, controllable claw sessions for a claw config (cached rows and process-only rows excluded)."""
    if not isinstance(claw, dict):
        return []
    claw_host = claw.get("host")
    if not isinstance(claw_host, str) or not claw_host:
        return []
    out = []
    for r in (payload.get("sessions") or []):
        if not isinstance(r, dict) or r.get("role") != "claw" or r.get("host_key") != claw_host or r.get("stale_cached"):
            continue
        if claw.get("repo") and r.get("repo_label") != claw["repo"]:
            continue
        target = str(r.get("target_short") or "")
        match = re.fullmatch(r"T(\d+)/(\d+)", target)
        if r.get("tmux_session"):
            transport = "tmux"
        elif match:
            transport = "terminal"
        else:
            continue  # process-only rows (P123) cannot receive guarded input
        status_str = str(r.get("status") or "")
        flags_set = set(r.get("flags") or ())
        prompt_label = (
            status_str
            if status_str.startswith(HUMAN_PROMPTS)
            else ("subagent-approval" if "subagent-approval" in flags_set else (status_str or "PROMPT"))
        )
        out.append({"target": target, "transport": transport,
                    "window": int(match.group(1)) if match else None, "tab": int(match.group(2)) if match else None,
                    "tmux_socket": r.get("tmux_socket") if transport == "tmux" else None,
                    "tmux_session": r.get("tmux_session"), "tmux_window": r.get("tmux_window"),
                    "tty": r.get("tty"), "pid": r.get("pid"), "status": r.get("status"),
                    "has_draft": has_composer_draft(r),
                    "is_pasted_prompt": is_pasted_prompt_row(r),
                    "has_agent_message": is_agent_message_row(r),
                    "is_keystroke_prompt": is_keystroke_prompt_row(r),
                    "keystroke_prompt_label": prompt_label})
    return out


def hint_matches(hint: str, t: dict) -> bool:
    hint = str(hint).strip()
    forms = {t["target"], t.get("tty") or ""}
    if t.get("tty"):
        forms.add("/dev/" + t["tty"])
    if t["window"] is not None:
        forms |= {str(t["window"]), f"T{t['window']}"}
    if t.get("tmux_session"):
        forms |= {t["tmux_session"], t["tmux_window"] or "", f"{t['tmux_session']}:{t['tmux_window']}"}
    return hint in forms - {""}


def claw_matching_targets(payload: dict, claw: dict) -> list:
    """Controllable claw sessions matching this claw's host, repo, tmux_session and target_hint."""
    targets = [t for t in claw_targets(payload, claw) if not (t["transport"] == "tmux" and t.get("tmux_socket"))]
    if not targets or not isinstance(claw, dict):
        return []
    if claw.get("tmux_session") is not None:
        sess = valid_tmux_session_name(claw.get("tmux_session"))
        if not sess:
            return []
        targets = [t for t in targets if t["transport"] == "tmux" and t["tmux_session"] == sess]
    raw_hint = claw.get("target_hint")
    if raw_hint is not None:
        hint = str(raw_hint).strip()
        if not hint:
            return []
        targets = [t for t in targets if hint_matches(hint, t)]
    return targets


def controller_tmux_for_claw(claw: dict, config: dict) -> str:
    sess = valid_tmux_session_name(claw.get("tmux_session") if isinstance(claw, dict) else None)
    if sess:
        return sess
    host_cfg = (config.get("hosts") or {}).get(claw.get("host") if isinstance(claw, dict) else None) or {}
    host_tmux = valid_tmux_session_name(host_cfg.get("tmux_session"))
    if host_tmux:
        return host_tmux
    default_tmux = valid_tmux_session_name(config.get("controller_tmux_session"))
    return default_tmux or "fleet"


def choose_target(targets: list, claw: dict, controller_session: str):
    """Return (target or None, reason). Never guesses: a hint must match exactly one candidate."""
    if not targets:
        return None, "no live controllable claw session on this host"
    pool = targets
    if isinstance(claw, dict) and claw.get("tmux_session") is not None:
        claw_tmux = valid_tmux_session_name(claw.get("tmux_session"))
        if not claw_tmux:
            return None, f"configured tmux_session {claw.get('tmux_session')!r} is invalid"
        pool = [t for t in targets if t["transport"] == "tmux" and t["tmux_session"] == claw_tmux]
        if not pool:
            return None, f"no live claw session in configured tmux_session {claw_tmux!r} ({len(targets)} other session(s) on this host)"
    default_pool = [t for t in pool if not t.get("tmux_socket")]
    if default_pool:
        pool = default_pool
    hint = claw.get("target_hint") if isinstance(claw, dict) else None
    if hint is not None:
        hint_str = str(hint).strip()
        if not hint_str:
            return None, "configured target_hint is empty"
        matches = [t for t in pool if hint_matches(hint_str, t)]
        if len(matches) != 1:
            return None, f"target_hint {hint!r} matches {len(matches)} of {len(pool)} live claw sessions"
        chosen = matches[0]
    elif len(pool) == 1:
        chosen = pool[0]
    else:
        return None, f"{len(pool)} live claw sessions on this host; set target_hint after confirming which claw owns these Mechs"
    if chosen["transport"] == "tmux" and chosen.get("tmux_socket"):
        return None, (f"claw runs on non-default tmux socket {chosen['tmux_socket']!r}; "
                      f"deliver via tmux -L {shlex.quote(str(chosen['tmux_socket']))} or move to the default tmux server")
    if chosen["transport"] == "tmux" and chosen["tmux_session"] != controller_session:
        return None, (f"claw runs in tmux session {chosen['tmux_session']!r}, not the controller's owned session "
                      f"{controller_session!r}; that session's owner must deliver the goal")
    if chosen["transport"] == "tmux" and not chosen.get("tmux_window"):
        return None, f"claw {chosen['target']} has no tmux window name; inspect tmux windows before pasting"
    if chosen["transport"] == "terminal" and chosen["tab"] != 1:
        return None, f"claw is in tab {chosen['tab']} of window {chosen['window']}; mac-term pastes into the selected tab, so deliver by hand"
    if chosen.get("has_draft"):
        if chosen.get("is_pasted_prompt"):
            return None, f"claw {chosen['target']} has a pasted prompt not running; send or clear it before pasting"
        return None, f"claw {chosen['target']} has an unsent composer draft; send or clear it before pasting"
    c_status = str(chosen.get("status") or "")
    if chosen.get("is_keystroke_prompt") or c_status.startswith(HUMAN_PROMPTS):
        prompt_name = chosen.get("keystroke_prompt_label") or (
            c_status if c_status.startswith(HUMAN_PROMPTS) else (c_status or "PROMPT")
        )
        return None, f"claw {chosen['target']} waits for a human ({prompt_name}); answer or clear the prompt before pasting"
    if chosen.get("has_agent_message"):
        return None, f"claw {chosen['target']} awaits a user reply to its last message; reply before pasting a new goal"
    if c_status.startswith("Goal hit usage limits"):
        return None, f"claw {chosen['target']} hit usage limits; decide whether to resume before pasting"
    return chosen, "resolved"


def render_decisions_md(decisions: list, claw_summary: dict) -> str:
    lines = ["# Decisions for the user", ""]
    if not decisions:
        # #136: a discovery block withheld at plan (goal-cycle export only) is still reported when nothing else is, and
        # it needs the user (#144), so the run is never called free of user decisions then.
        withheld = [k for k, v in sorted((claw_summary or {}).items()) if str(v.get("reason", "")).startswith("withheld:")]
        if not withheld:
            lines.append("No user decisions required in this run.")
        else:
            lines.append("No other user decisions in this run, but the withheld claw blocks below need you: refresh the "
                         "goal-cycle export, then re-run observe and plan. Until then their briefs and goals are marked "
                         "WITHHELD and must not be sent.")
            lines += ["", "## Prepared claw briefs (`DISPATCH.md`)", "",
                      "- Waiting on target resolution or blocker clearance before dispatch: "
                      + ", ".join(f"`{k}` ({claw_summary[k]['reason']})" for k in withheld) + "."]
        return "\n".join(lines) + "\n"
    lines += [
        "Recommended continuation order: (1) submit or clear pasted prompts that are not running, "
        "(2) relaunch plain `agy` approval stalls with `agy-work -c`, (3) answer remaining TUI prompts and agent messages, "
        "(4) restore any missing/stalled claws, then (5) canary-dispatch prepared claw briefs in `DISPATCH.md` and review merge candidates.",
        "",
    ]
    buckets = [
        ("Pasted / unsent prompts not running (press Enter or clear)",
         lambda f: f["owner"].get("key") == "draft"),
        ("Antigravity approvals fixable via agy-work -c",
         lambda f: f["owner"].get("key") == "prompt" and bool((f.get("evidence") or {}).get("agy_work_fixable"))),
        ("Interactive TUI prompts & keystrokes",
         lambda f: f["owner"].get("key") == "prompt" and not bool((f.get("evidence") or {}).get("agy_work_fixable"))),
        ("Agent messages awaiting your plain-text reply",
         lambda f: f["owner"].get("key") == "agent-message"),
        ("Supervisor stalls, missing claws & usage limits",
         lambda f: f["owner"].get("key") in ("claws", "stalled-supervisor", "stalled-other", "usage")),
        ("PR merges & fleet scope",
         lambda _: True),
    ]
    remaining = list(decisions)
    section_num = 0
    for heading, predicate in buckets:
        matched = [f for f in remaining if predicate(f)]
        if not matched:
            continue
        matched_ids = {f["id"] for f in matched}
        remaining = [f for f in remaining if f["id"] not in matched_ids]
        section_num += 1
        lines.append(f"## {section_num}. {heading}")
        lines.append("")
        for f in matched:
            lines.append(f"- [{f['severity']}] {f['id']} {f['title']}. {f['action']}")
        lines.append("")
    if claw_summary:
        ready = [k for k, v in sorted(claw_summary.items()) if v.get("target_resolved")]
        blocked = [k for k, v in sorted(claw_summary.items()) if not v.get("target_resolved")]
        lines.append("## Prepared claw briefs (`DISPATCH.md`)")
        lines.append("")
        if ready:
            ready_text = ", ".join(
                f"`{k}` ({claw_summary[k]['findings']} findings)" for k in ready
            )
            lines.append(f"- Ready for canary-first dispatch after approval: {ready_text}.")
        if blocked:
            blocked_text = ", ".join(
                f"`{k}` ({claw_summary[k]['reason']})" for k in blocked
            )
            lines.append(f"- Waiting on target resolution or blocker clearance before dispatch: {blocked_text}.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def plan(run_dir: Path, config: dict, cycle_setting: dict | None = None, config_path: Path | None = None) -> dict:
    run_dir = ensure_private_dir(run_dir, enforce_leaf_mode=False, create=False)
    # Before anything is written: a run bound to a goal-cycle export plans only while its binding still holds
    # (PlanRefused otherwise, and an earlier plan/ of the run is marked stale); an unbound run with no export
    # configured is unchanged.
    try:
        bound, rebuilt = _verify_cycle_binding(run_dir, config, cycle_setting)
    except PlanRefused as refused:
        mark_plan_stale(run_dir, str(refused))
        raise PlanRefused(f"{refused} No dispatch commands were written.") from None
    findings_raw = (run_dir / "findings.json").read_bytes()
    findings = json.loads(findings_raw)
    payload = json.loads((run_dir / "sessions.json").read_text())
    run_id = run_dir.name
    out = ensure_private_dir(run_dir / "plan", enforce_leaf_mode=True)
    ensure_private_dir(out / "briefs", enforce_leaf_mode=True)
    ensure_private_dir(out / "goals", enforce_leaf_mode=True)
    raw_status = status_config_raw(config)
    hosts = raw_status.get("hosts") if isinstance(raw_status.get("hosts"), dict) else {}
    aliases = raw_status.get("aliases") if isinstance(raw_status.get("aliases"), dict) else {}
    sys.path.insert(0, str(STATUS_SCRIPTS))
    import fleet_status as fs_mod  # noqa: E402

    need_auto_ts = any(
        isinstance(h, dict)
        and h.get("route") == "tailscale"
        and not (hosts.get(h.get("key")) or {}).get("tailscale_host")
        for h in (payload.get("hosts") or [])
    )
    ts_status = fs_mod.discover_tailscale_status() if need_auto_ts else None
    groups = defaultdict(list)
    for f in findings:
        groups[(f["owner"]["kind"], f["owner"]["key"])].append(f)
    dispatch = [f"# Dispatch plan {run_id}", "",
                "Nothing here has been sent. Dispatch needs the user's approval for this batch; send to ONE claw first (the canary), "
                "verify it accepted the goal and is working, then the rest. Each command is guarded by mac-term.sh: it refuses "
                "unreadable screens and screens showing a prompt. Re-check the target's tty and screen first; window ids are transient.", ""]
    summary = {"run": run_id, "claws": {}, "user_decisions": 0, "maintenance": 0}
    verify_line = refresh_line = None
    # #136: claws whose findings carry add_records discovery work for a cycle-gated Mech (none without an export)
    discovery_by_claw = cycle_discovery_mechs(findings) if bound is not None else {}
    if bound is not None:
        if bound.get("valid"):
            dispatch.append(f"Bound to goal-cycle state_revision `{bound.get('state_revision')}` and config_fingerprint "
                            f"`{bound.get('config_fingerprint')}`.")
        else:
            dispatch.append(f"Bound to a goal-cycle export that was unusable at observe "
                            f"(`{(bound.get('error') or {}).get('code')}`) and still was at plan, with config_fingerprint "
                            f"`{bound.get('config_fingerprint')}`: cycle-dependent writer work is blocked for every gated "
                            "Mech (REPORT.md); the rest of this plan does not depend on the export.")
        dispatch += ["Each command block is one shell command list, `verify-binding ... && { ... }`: its commands run only "
                     "if the read-only `verify-binding` check exits 0, and the block exits 2 when the check fails (this "
                     "plan is stale, or the binding no longer matches the current export, config and findings).", ""]
        verify_line = f"python3 {shlex.quote(str(Path(__file__).resolve()))}"
        if config_path is not None:
            verify_line += f" --config {shlex.quote(str(Path(config_path).expanduser().resolve()))}"
        flag = ""
        if (cycle_setting or {}).get("from_flag") and cycle_setting.get("path") is not None:
            flag = f" --cycle-status-json {shlex.quote(str(Path(cycle_setting['path']).expanduser().resolve()))}"
        refresh_line = f"{verify_line} refresh-cycle-status {shlex.quote(str(run_dir))}{flag}"
        verify_line += f" verify-binding {shlex.quote(str(run_dir))}{flag}"
        summary["cycle_binding"] = {"state_revision": bound.get("state_revision"),
                                    "config_fingerprint": bound.get("config_fingerprint"), "valid": bound.get("valid"),
                                    "findings_sha256": _sha256_bytes(findings_raw)}
        if discovery_by_claw:
            refresh_argv = cycle_refresh_command(config)
            dispatch += [f"A block whose brief carries add_records discovery work for a goal-cycle-gated Mech is "
                         f"`refresh-cycle-status ... && verify-binding ... --discovery CLAW && {{ ... }}` (#136): the refresh "
                         f"step runs cycle_status_refresh_command and exits 2 unless it rewrote the export; the discovery "
                         f"check then also needs the refreshed export's state_revision unchanged and those Mechs' oldest "
                         f"observations at most {bound.get('discovery_max_age_minutes'):g} min old. A changed state "
                         f"means: re-run observe, then plan.",
                         "Refresh command (no shell, run in the config's directory): "
                         + (f"`{shlex.join(refresh_argv)}`." if refresh_argv else "**none configured**."),
                         # #143: the producer's own staleness bound, and why discovery blocks come last
                         f"The producer's `--max-age-seconds`, in this refresh command and in whatever wrote the export "
                         f"observe read, must be at least the discovery bound "
                         f"({bound.get('discovery_max_age_minutes') * 60:g} s for "
                         f"{bound.get('discovery_max_age_minutes'):g} min); otherwise the effective bound is the "
                         f"producer's (900 s by default): it marks an older row `stale`, which blocks that Mech and "
                         f"changes state_revision.",
                         "Discovery blocks come after every plain block, and must be run after them: a discovery block's "
                         "refresh replaces the export that every later block verifies against, so a row that crossed "
                         "the producer's bound since observe (or any other change) makes every later block refuse.", ""]
    shared_brief_dirs = Counter(
        (c.get("host"), (c.get("brief_dir") or "~/agent-work/claw/fleet-ops").rstrip("/"))
        for c in config["claws"].values() if isinstance(c, dict) and c.get("host")
    )
    # #143: claws whose block carries discovery come after every plain block (none without an export, so the order is
    # then unchanged): a discovery block's refresh replaces the export that every later block verifies against.
    for (kind, key), items in sorted(groups.items(), key=lambda kv: (kv[0][0], bool(discovery_by_claw.get(kv[0][1])),
                                                                     str(kv[0][1]))):
        if kind != "claw":
            continue
        claw = config["claws"].get(key) or {}
        brief_dir = (claw.get("brief_dir") or "~/agent-work/claw/fleet-ops").rstrip("/")
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(key))
        remote_dir = f"{brief_dir}/{safe_key}/{run_id}" if shared_brief_dirs[(claw.get("host"), brief_dir)] >= 2 else f"{brief_dir}/{run_id}"
        brief = render_brief(run_id, key, claw, items, remote_dir, config["thresholds"], cycle_view=bound)
        goal = render_goal(run_id, f"{remote_dir}/brief.md", remote_dir, merge_authority=has_merge_authority(claw))
        discovery_mechs = discovery_by_claw.get(key) or []
        withheld = None
        if discovery_mechs:
            # #136: at plan too, every discovery Mech's oldest observation must be within the discovery bound (observe
            # routes no discovery without a refresh command, and the config fingerprint keeps that command); otherwise
            # the whole block, which carries that discovery work, is withheld and the other claws' blocks are unaffected.
            stale = cycle_discovery_problems(rebuilt, discovery_mechs)
            withheld = f"at plan, add_records discovery no longer holds for: {', '.join(stale)}" if stale else None
        if withheld:
            # #144: the withheld claw's brief and goal are still written (so a re-plan overwrites an earlier sendable
            # pair), but marked so that neither is sent; the goal carries no instructions at all.
            mark = (f"WITHHELD, do not send: XMechBay fleet-ops {run_id} withheld this claw's block ({withheld}). "
                    "Refresh the goal-cycle export, then re-run observe and plan.")
            brief, goal = f"{mark}\n\n{brief}", mark
        write_private_file(out / "briefs" / f"{key}.md", brief)
        write_private_file(out / "goals" / f"{key}.txt", goal)
        host_cfg = hosts.get(claw.get("host")) or {}
        host_card = next((h for h in (payload.get("hosts") or []) if isinstance(h, dict) and h.get("key") == claw.get("host")), {})
        if host_cfg.get("transport") == "local":
            dest = "local"
            ssh_alias = None
        elif host_card.get("route") == "tailscale":
            enriched = fs_mod.enrich_host_with_tailscale(
                claw.get("host"), host_cfg, aliases=aliases, ts_status=ts_status
            )
            candidates, _ = fs_mod.resolve_ssh_candidates(enriched)
            ts_cand = next((c for c in candidates if c[1] == "tailscale"), None)
            if ts_cand is not None:
                dest, _, ssh_alias = ts_cand
            else:
                dest = host_cfg.get("host", "<ssh-host>")
                ssh_alias = host_cfg.get("host_key_alias")
        else:
            dest = host_cfg.get("host", "<ssh-host>")
            ssh_alias = host_cfg.get("host_key_alias")
        q_dest = dest if dest == "<ssh-host>" else shlex.quote(dest)
        raw_scp_host = f"[{dest}]" if (":" in dest and not dest.startswith("[")) else dest
        scp_remote_target = f"{raw_scp_host}:{remote_dir.replace('~/', '')}/brief.md"
        q_scp_target = scp_remote_target if raw_scp_host == "<ssh-host>" else shlex.quote(scp_remote_target)
        ssh_opt_str = f"-o HostKeyAlias={shlex.quote(ssh_alias)} " if (ssh_alias and ssh_alias != dest) else ""
        mt_alias_str = f"--host-key-alias {shlex.quote(ssh_alias)} " if (ssh_alias and ssh_alias != dest) else ""
        targets = claw_targets(payload, claw)
        controller = controller_tmux_for_claw(claw, config)
        chosen, reason = choose_target(targets, claw, controller)
        brief_file, goal_file = (out / "briefs" / f"{key}.md").resolve(), (out / "goals" / f"{key}.txt").resolve()
        mt = (ROOT / ".agents/skills/mac-orchestration/scripts/mac-term.sh").resolve()
        if withheld:
            dispatch += [f"## {key} ({len(items)} findings, host {claw.get('host')})", "",
                         f"**Withheld: this claw's brief carries add_records discovery work ({', '.join(discovery_mechs)}), "
                         f"and {withheld}. No command is given for it: refresh the export, then re-run observe and "
                         "plan.**", ""]
            summary["claws"][key] = {"findings": len(items), "targets": len(targets),
                                     "target_resolved": False, "reason": "withheld: " + withheld,
                                     "discovery_mechs": discovery_mechs}
            continue
        dispatch += [f"## {key} ({len(items)} findings, host {claw.get('host')})", "",
                     f"Live claw candidates: {json.dumps(targets)}",
                     ("Chosen target: " + json.dumps(chosen)) if chosen else f"**Not resolved: {reason}. Confirm the claw session before sending.**",
                     "", "```bash"]
        commands = [f"mkdir -p {remote_dir} && cp {shlex.quote(str(brief_file))} {remote_dir}/brief.md" if dest == "local"
                    else f"ssh {ssh_opt_str}{q_dest} 'mkdir -p {remote_dir}' && scp {ssh_opt_str}{shlex.quote(str(brief_file))} {q_scp_target}"]
        if chosen and chosen["transport"] == "tmux" and chosen.get("tmux_window"):
            commands.append(f"XMECHBAY_TMUX_SESSION={shlex.quote(controller)} bash {shlex.quote(str(mt))} {mt_alias_str}-H {q_dest} tmux-paste "
                            f"{shlex.quote(str(chosen['tmux_window']))} {shlex.quote(str(goal_file))}")
        else:
            window = chosen["window"] if chosen else "<window-id>"
            tty = chosen["tty"] if chosen else "<claw tty>"
            commands += [f"# Proceed only if this line shows tty {tty} (the selected tab must be the claw):",
                         f"bash {shlex.quote(str(mt))} {mt_alias_str}-H {q_dest} windows | grep '|{window}|'",
                         f"bash {shlex.quote(str(mt))} {mt_alias_str}-H {q_dest} screen {window} 40",
                         f"bash {shlex.quote(str(mt))} {mt_alias_str}-H {q_dest} paste {window} {shlex.quote(str(goal_file))}",
                         f"bash {shlex.quote(str(mt))} {mt_alias_str}-H {q_dest} screen {window} 40"]
        if verify_line is not None and discovery_mechs:
            # A discovery block (#136): refresh the export, then the discovery check, then the commands, as one command
            # list; a failed refresh or check leaves the block's exit status 2 and runs nothing after it.
            commands = ([f"{refresh_line} &&", f"{verify_line} --discovery {shlex.quote(str(key))} && {{"]
                        + [f"  {line}" for line in commands] + ["}"])
        elif verify_line is not None:
            # A bound block is one command list: nothing in it runs unless verify-binding exits 0, and a failed check
            # leaves the block's exit status 2 (#134).
            commands = [f"{verify_line} && {{"] + [f"  {line}" for line in commands] + ["}"]
        dispatch += commands + ["```", ""]
        summary["claws"][key] = {"findings": len(items), "targets": len(targets), "target_resolved": chosen is not None, "reason": reason}
        if discovery_mechs:
            summary["claws"][key]["discovery_mechs"] = discovery_mechs
    decisions = [f for f in findings if f["owner"]["kind"] == "user"]
    maintenance = [f for f in findings if f["owner"]["kind"] == "xmechbay"]
    write_private_file(out / "DECISIONS.md", render_decisions_md(decisions, summary["claws"]))
    write_private_file(out / "MAINTENANCE.md", "# XMechBay maintenance\n\n" + "".join(f"- [{f['severity']}] {f['id']} {f['title']}. {f['action']}\n" for f in maintenance))
    write_private_file(out / "DISPATCH.md", "\n".join(dispatch) + "\n")
    summary.update(user_decisions=len(decisions), maintenance=len(maintenance))
    write_private_file(out / "summary.json", json.dumps(summary, indent=1) + "\n")
    if os.path.lexists(out / PLAN_STALE_FILE):
        (out / PLAN_STALE_FILE).unlink()  # this plan replaced the stale one in full
    return summary


# --------------------------------------------------------------------------- recommend

def ensure_private_dir(directory: Path, enforce_leaf_mode: bool = True, create: bool = True) -> Path:
    target = Path(directory).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    if target.is_symlink() and target not in MACOS_ROOT_SYMLINKS:
        raise ValueError(f"refusing symlink directory: {target}")
    current = Path(target.anchor)
    for part in target.parts[1:]:
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if not create:
                raise SystemExit(f"run directory not found: {target}")
            os.mkdir(current, 0o700)
            os.chmod(current, 0o700)
            info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            if current in MACOS_ROOT_SYMLINKS and info.st_uid == 0:
                current = current.resolve(strict=True)
                res_info = current.lstat()
                if not stat.S_ISDIR(res_info.st_mode):
                    raise ValueError(f"not a directory: {current}")
                continue
            raise ValueError(f"refusing symlink directory: {current}")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"not a directory: {current}")
    if enforce_leaf_mode:
        os.chmod(current, 0o700)
    return current


def write_private_file(path: Path, content: str) -> Path:
    expanded = Path(path).expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    if expanded.is_symlink():
        raise ValueError(f"refusing symlink output path: {path}")
    parent = ensure_private_dir(expanded.parent, enforce_leaf_mode=False)
    dest = parent / expanded.name
    if dest.is_symlink():
        raise ValueError(f"refusing symlink output path: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(parent))
    fd_open = True
    try:
        os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd_open = False
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if dest.is_symlink():
            raise ValueError(f"refusing symlink output path: {path}")
        os.replace(tmp_name, dest)
    finally:
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.lexists(tmp_name):
            os.unlink(tmp_name)
    return dest


def collect_private_host_terms(config: dict, payload: dict | None = None, resources: dict | None = None) -> set:
    out = set()

    def _add(raw_val: object) -> None:
        if not isinstance(raw_val, str):
            return
        term = raw_val.strip()
        if "@" in term:
            term = term.rpartition("@")[2].strip()
        low = term.lower()
        if len(term) < 2 or low in GENERIC_HOST_TOKENS or low in ("127.0.0.1", "::1") or low.endswith(".invalid"):
            return
        out.add(term)
        if "." in term and not re.fullmatch(r"[\d.]+", term):
            short = term.split(".", 1)[0]
            if len(short) >= 3 and short.lower() not in GENERIC_HOST_TOKENS:
                out.add(short)

    for key in (config.get("hosts") or {}):
        _add(key)
    for claw in (config.get("claws") or {}).values():
        if isinstance(claw, dict):
            _add(claw.get("host"))
    for host in ((payload or {}).get("hosts") or []):
        if isinstance(host, dict):
            _add(host.get("key"))
    for row in ((payload or {}).get("sessions") or []):
        if isinstance(row, dict):
            _add(row.get("host_key"))
    for key, rdata in (resources or {}).items():
        _add(key)
        if isinstance(rdata, dict):
            _add(rdata.get("hostname"))
    for key, cfg in status_hosts(config).items():
        _add(key)
        if isinstance(cfg, dict):
            _add(cfg.get("host"))
            _add(cfg.get("tailscale_host"))
            _add(cfg.get("host_key_alias"))
            for fb in (cfg.get("fallback_hosts") or ()):
                _add(fb)
    return out


def sanitize_public_text(text: str, private_terms=()) -> str:
    """Scrub mentions, emails, local paths, private network names/IPs, tokens and host keys from public drafts."""
    cleaned = CREDENTIAL_TOKEN_RE.sub("<redacted-token>", str(text))
    cleaned = PRIVATE_KEY_HEADER_RE.sub("<redacted-private-key>", cleaned)
    cleaned = CREDENTIAL_ASSIGNMENT_RE.sub(r"\1<redacted-secret>", cleaned)

    def _scrub_email(match: re.Match) -> str:
        addr = match.group("email")
        return addr if addr.lower().endswith(".invalid") else "<redacted-email>"

    cleaned = EMAIL_OR_MENTION_RE.sub(_scrub_email, cleaned)
    cleaned = re.sub(r"(?<!\w)@+(?=[A-Za-z0-9_])", "", cleaned)
    cleaned = UNIX_LOCAL_PATH_RE.sub("<local-path>", cleaned)
    cleaned = WIN_LOCAL_PATH_RE.sub("<local-path>", cleaned)
    cleaned = LOCAL_HOSTNAME_RE.sub("<redacted-host>", cleaned)
    cleaned = TAILSCALE_HOSTNAME_RE.sub("<redacted-host>", cleaned)
    cleaned = PRIVATE_IP_RE.sub("<redacted-ip>", cleaned)
    for term in sorted({str(t) for t in (private_terms or ()) if t}, key=len, reverse=True):
        if len(term) < 2 or term.lower() in GENERIC_HOST_TOKENS:
            continue
        cleaned = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])", "<host>", cleaned, flags=re.IGNORECASE)
    return cleaned


def _parse_json_pages(stdout: str) -> list:
    if not stdout or not stdout.strip():
        raise ValueError("empty gh api response")
    decoder = json.JSONDecoder()
    idx, length, items = 0, len(stdout), []
    while idx < length:
        while idx < length and stdout[idx].isspace():
            idx += 1
        if idx >= length:
            break
        page, idx = decoder.raw_decode(stdout, idx)
        if not isinstance(page, list):
            raise ValueError("expected JSON array page from gh api")
        for elem in page:
            if isinstance(elem, list):
                items.extend(elem)
            else:
                items.append(elem)
    return items


def fetch_open_issues_for_repo(repo: str) -> tuple:
    if not is_valid_repo_slug(repo):
        return [], f"invalid repository slug: {repo!r}"
    owner_name, _, repo_name = repo.partition("/")
    try:
        proc = subprocess.run(
            ["gh", "api", "--paginate", f"repos/{owner_name}/{repo_name}/issues?state=open&per_page=100"],
            capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], str(exc)
    if proc.returncode != 0:
        return [], (proc.stderr or proc.stdout or f"gh exit {proc.returncode}").strip()[-200:]
    try:
        raw_items = _parse_json_pages(proc.stdout)
    except ValueError as exc:
        return [], f"unparseable gh api JSON: {exc}"
    rows = []
    for item in raw_items:
        if not isinstance(item, dict) or item.get("pull_request") is not None:
            continue
        num = item.get("number")
        if isinstance(num, bool) or not isinstance(num, int):
            continue
        rows.append({
            "number": num,
            "title": str(item.get("title") or ""),
            "url": str(item.get("html_url") or item.get("url") or f"https://github.com/{repo}/issues/{num}"),
        })
    return rows, None


def load_open_issue_index(repos_needed: set, open_issues_json: Path | None = None, no_github: bool = False) -> tuple:
    if open_issues_json and no_github:
        raise ValueError("--open-issues-json and --no-github are mutually exclusive")
    needed = sorted({str(r) for r in repos_needed if isinstance(r, str) and r})
    if open_issues_json:
        try:
            raw = json.loads(Path(open_issues_json).read_text())
        except (OSError, ValueError) as exc:
            err = f"failed to read --open-issues-json: {exc}"
            return {}, {r: err for r in needed}, "file"
        if not isinstance(raw, dict):
            err = "--open-issues-json must be a JSON object mapping OWNER/REPO to issue lists"
            return {}, {r: err for r in needed}, "file"
        index, errors = {}, {}
        for repo, rows in raw.items():
            key = str(repo)
            if isinstance(rows, list):
                index[key] = rows
            else:
                errors[key] = "entry in --open-issues-json is not a list"
        for repo in needed:
            if not is_valid_repo_slug(repo):
                errors[repo] = f"invalid repository slug: {repo!r}"
            elif repo not in index and repo not in errors:
                errors[repo] = "repository missing from --open-issues-json"
        return index, errors, "file"
    if no_github:
        return {}, {}, "disabled"
    index, errors = {}, {}
    for repo in needed:
        rows, err = fetch_open_issues_for_repo(repo)
        if err:
            errors[repo] = err
        else:
            index[repo] = rows
    return index, errors, "github"


def _keyword_matches(kw: str, title_l: str) -> bool:
    token = str(kw).strip().lower()
    if not token:
        return False
    prefix_mode = token.endswith("*")
    if prefix_mode:
        token = token[:-1]
    if not token:
        return False
    pattern = re.escape(token)
    if re.match(r"[a-z0-9_]", token[0]):
        pattern = r"(?<![a-z0-9_])" + pattern
    if prefix_mode:
        pattern = pattern + r"[a-z0-9_]*"
    elif re.match(r"[a-z0-9_]", token[-1]):
        pattern = pattern + r"(?![a-z0-9_])"
    return re.search(pattern, title_l) is not None


def match_open_issues(index: dict, repos: list, keyword_groups: list) -> list:
    hits, seen = [], set()
    if not keyword_groups:
        return []
    for repo in repos:
        rows = index.get(repo, [])
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, dict) or item.get("pull_request") is not None:
                continue
            raw_num = item.get("number")
            if isinstance(raw_num, bool):
                continue
            try:
                number = int(raw_num)
            except (TypeError, ValueError):
                continue
            title = str(item.get("title") or "")
            title_l = title.lower()
            if (repo, number) in seen:
                continue
            if any(all(_keyword_matches(kw, title_l) for kw in group) for group in keyword_groups if group):
                seen.add((repo, number))
                hits.append({"repo": repo, "number": number, "title": title,
                             "url": str(item.get("url") or f"https://github.com/{repo}/issues/{number}")})
    return sorted(hits, key=lambda h: (h["repo"], h["number"]))


def build_recommendation(rule_key: str, priority: str, theme: str, title: str, conclusion: str,
                         recommendation: str, evidence: dict, check_repos: list, match_groups: list,
                         draft_repo: str, draft_title: str, draft_body: str,
                         open_index: dict, open_errors: dict, source_mode: str,
                         related_groups: list | None = None, private_terms=()) -> dict:
    matched = match_open_issues(open_index, check_repos, match_groups)
    related = [h for h in match_open_issues(open_index, check_repos, related_groups or [])
               if (h["repo"], h["number"]) not in {(m["repo"], m["number"]) for m in matched}]
    repo_errs = {r: open_errors[r] for r in check_repos if r in open_errors}
    if not is_valid_repo_slug(draft_repo):
        repo_errs.setdefault(str(draft_repo), f"invalid repository slug: {draft_repo!r}")
    if matched:
        status = "tracked"
    elif source_mode == "disabled":
        status = "unverified_offline"
    elif repo_errs:
        status = "lookup_failed"
    else:
        status = "new_issue"
    draft = None
    if status != "tracked":
        body = sanitize_public_text(draft_body.rstrip(), private_terms=private_terms)
        if related:
            rel_lines = ", ".join(f"{r['repo']}#{r['number']}" for r in related)
            body += f"\n\n### Related issues\n- {sanitize_public_text(rel_lines, private_terms=private_terms)}"
        draft = {
            "repo": sanitize_public_text(draft_repo, private_terms=private_terms),
            "title": sanitize_public_text(draft_title, private_terms=private_terms),
            "body": body + "\n",
        }
    return {
        "rule": rule_key,
        "priority": priority,
        "theme": theme,
        "title": title,
        "conclusion": conclusion,
        "recommendation": recommendation,
        "evidence": evidence,
        "tracking": {
            "status": status,
            "checked_repos": check_repos,
            "matched_issues": matched,
            "related_issues": related,
            "lookup_errors": repo_errs,
            "issue_draft": draft,
        },
    }


def synthesize_recommendations(payload: dict, resources: dict, issues: dict, findings: list, config: dict,
                               open_index: dict | None = None, open_errors: dict | None = None,
                               source_mode: str = "disabled", private_terms=None) -> list:
    t = config["thresholds"]
    infra = config["infra_repos"]
    xmb, claw_repo = infra["xmechbay"], infra["claw"]
    open_index, open_errors = open_index or {}, open_errors or {}
    if private_terms is None:
        private_terms = collect_private_host_terms(config, payload, resources)
    hosts = [h for h in (payload.get("hosts") or []) if isinstance(h, dict) and isinstance(h.get("key"), str) and h.get("key")]
    reachable_hosts = [h for h in hosts if h.get("reachable") is not False]
    live_sessions = [r for r in (payload.get("sessions") or []) if isinstance(r, dict) and not r.get("stale_cached")]
    by_mech = mech_sessions(live_sessions)
    recs = []

    # 1. Tmux collector false probe failure & named-socket blindness
    tmux_err_hosts = [h["key"] for h in reachable_hosts if "tmux_probe_failed" in (h.get("errors") or ())]
    blind_by_host = defaultdict(list)
    tty_blind_rows = []
    headless_blind_rows = []
    for row in live_sessions:
        hk = row.get("host_key")
        if isinstance(hk, str) and hk and is_blind_process_row(row):
            blind_by_host[hk].append(row)
            tty_val = str(row.get("tty") or "").strip()
            if tty_val and tty_val not in ("?", "??"):
                tty_blind_rows.append(row)
            else:
                headless_blind_rows.append(row)
    total_blind = sum(len(v) for v in blind_by_host.values())
    if tmux_err_hosts or len(tty_blind_rows) >= t["blind_sessions_warn"]:
        parts = []
        if tmux_err_hosts:
            parts.append(f"`tmux_probe_failed` fired on {len(tmux_err_hosts)} of {max(len(reachable_hosts), 1)} reachable host(s)")
        if tty_blind_rows:
            parts.append(f"{len(tty_blind_rows)} PTY-backed session(s) resolved only as process-only `P*` (`screen_unavailable`) rows")
        signal_summary = " and ".join(parts)
        recs.append(build_recommendation(
            "R-TMUX-COLLECT", "P1", "observability",
            "Tmux probe false errors on absent default server and named-socket blindness",
            (f"{signal_summary}. `fleet_collect.py` runs `tmux list-panes -a` solely against the default socket with `check=True`, "
             "conflating an absent default server with a collector error and missing panes hosted on named `-L`/`-S` tmux sockets."),
            "Update `fleet_collect.py` to classify an absent default tmux server as `not_running` (zero errors) and enumerate accessible sockets in the user tmux socket directory or host config.",
            {"tmux_probe_failed_hosts": tmux_err_hosts, "tty_blind_sessions": len(tty_blind_rows),
             "blind_counts": {k: len(v) for k, v in sorted(blind_by_host.items())}},
            [xmb], [("tmux_probe_failed",), ("fleet_collect", "tmux"), ("named", "socket*", "tmux"), ("absent", "default", "tmux")],
            xmb,
            "fleet-session-status: distinguish absent default tmux server from probe failure and discover named sockets",
            (f"### Problem\n"
             f"In live fleet status collection, {signal_summary}.\n\n"
             f"### Root cause\n"
             f"1. `fleet_collect.py` invokes `tmux list-panes -a` with `stderr=DEVNULL` and `check=True` against only the default socket, "
             f"turning normal `no server running` exit codes into `tmux_probe_failed` (`collection partial`).\n"
             f"2. Sessions hosted on explicit named tmux servers (`tmux -L <name>` or `-S <path>`) are never enumerated by the collector.\n\n"
             f"### Proposed fix\n"
             f"- Distinguish `no server running` / missing default socket (`coverage.tmux = \"not_running\"`, no error) from real `tmux` failures.\n"
             f"- Discover accessible sockets under the user tmux socket directory (plus optional configured socket names) and record socket identity on pane targets.\n"
             f"- Add offline unit tests in `tests/test_fleet_collect.py` covering absent default server, named sockets, and permission/error isolation."),
            open_index, open_errors, source_mode, related_groups=[("tmux", "standard session transport")], private_terms=private_terms,
        ))

    # 2. Detached / unreadable worker batch spawns & partial host discovery
    max_blind_host, max_blind = max(((k, len(v)) for k, v in blind_by_host.items()), key=lambda kv: kv[1], default=(None, 0))
    partial_hosts = [h["key"] for h in reachable_hosts
                     if h.get("inventory_state") == "partial" or any(e in ("agent_discovery_partial", "terminal_window_unreadable", "terminal_probe_failed") for e in (h.get("errors") or ()))]
    if max_blind >= 5 or (partial_hosts and total_blind >= t["blind_sessions_warn"]) or len(headless_blind_rows) >= t["blind_sessions_warn"]:
        host_total = sum(1 for r in live_sessions if r.get("host_key") == max_blind_host) or max_blind
        parts = []
        if max_blind:
            parts.append(f"up to {max_blind} of {host_total} live sessions on one worker host lack a readable Terminal or tmux screen")
        if partial_hosts:
            parts.append(f"{len(partial_hosts)} host(s) reported partial process discovery or unreadable Terminal windows")
        signal_summary = "; ".join(parts)
        recs.append(build_recommendation(
            "R-BLIND-SPAWN", "P1", "observability",
            "Detached worker processes and partial host discovery prevent safe supervision",
            (f"Observed blind worker state: {signal_summary}. Process-only (`P*`) sessions "
             "cannot be inspected or given guarded input (`mac-term.sh` rightly refuses them), and partial inventory suppresses departure tracking."),
            "Audit worker-launch helpers and supervisor briefs so every supervised Mech loop starts inside an observable tmux window rather than a detached background process, and diagnose `agent_discovery_partial` / `terminal_window_unreadable` on degraded hosts.",
            {"max_blind_host": max_blind_host, "max_blind_sessions": max_blind, "headless_blind_sessions": len(headless_blind_rows),
             "partial_hosts": partial_hosts,
             "blind_projects": sorted({str(r.get("project_label") or "?") for rows in blind_by_host.values() for r in rows})[:20]},
            [xmb, claw_repo],
            [("no readable screen",), ("detached", "worker*"), ("agent_discovery_partial",), ("terminal_window_unreadable",)],
            xmb,
            "fleet-ops / session contract: guard against detached worker spawns without readable Terminal or tmux panes",
            (f"### Problem\n"
             f"Fleet observation recorded blind worker state ({signal_summary}).\n\n"
             f"### Impact\n"
             f"- Process-only agent loops have no readable screen evidence and cannot receive guarded `mac-term.sh` control.\n"
             f"- `agent_discovery_partial` suppresses host departure counting so silent crashes go unnoticed.\n\n"
             f"### Proposed fix\n"
             f"- Require worker launch helpers and supervisor briefs to spawn loops inside named tmux windows rather than detached background processes, and refuse headless worker launches in preflight checks.\n"
             f"- Document remediation steps for `terminal_window_unreadable` and `agent_discovery_partial` in the fleet operations playbook."),
            open_index, open_errors, source_mode, related_groups=[("tmux", "standard session transport"), ("role and status file",)],
            private_terms=private_terms,
        ))

    # 3. Missing, stale, or degraded ephemeral-port health watch
    missing_health = [h["key"] for h in reachable_hosts if (h.get("health") or {}).get("status") in (None, "unknown")]
    stale_health = [h["key"] for h in reachable_hosts
                    if (h.get("health") or {}).get("status") == "stale" and is_live_host_observation(payload, h)]
    degraded_health = [h["key"] for h in reachable_hosts
                       if (h.get("health") or {}).get("status") in ("warning", "critical")
                       or (h.get("health") or {}).get("process_status") in ("warning", "critical")]
    if missing_health or stale_health or degraded_health:
        prio = "P1" if degraded_health else "P2"
        parts = []
        if missing_health:
            parts.append(f"{len(missing_health)} of {max(len(reachable_hosts), 1)} reachable host(s) have `health.status = unknown` (port-watch LaunchAgent not reporting)")
        if stale_health:
            parts.append(f"{len(stale_health)} host(s) report stale `port-watch` telemetry")
        if degraded_health:
            parts.append(f"{len(degraded_health)} host(s) report warning/critical listener socket pressure")
        signal_summary = "; ".join(parts)
        recs.append(build_recommendation(
            "R-PORT-WATCH", prio, "observability",
            "Ephemeral TCP port-watch telemetry is missing, stale, or degraded on observed hosts",
            f"{signal_summary}. High-session hosts without fresh `port-watch` reports cannot detect runaway localhost listeners before macOS ephemeral port exhaustion.",
            "Install or repair the `port-watch` LaunchAgent on every configured host and add a fleet-wide readiness/install check in `XMechBay`.",
            {"missing_health_hosts": missing_health, "stale_health_hosts": stale_health, "degraded_health_hosts": degraded_health},
            [xmb], [("port-watch", "missing"), ("port-watch", "install*"), ("port-watch", "launchagent"), ("port-watch", "fleet"), ("port-watch", "stale")],
            xmb,
            "port-watch: audit and enforce LaunchAgent health reporting across all configured fleet hosts",
            (f"### Problem\n"
             f"In multi-host fleet observation, {signal_summary}.\n\n"
             f"### Proposed fix\n"
             f"- Add a read-only verification / install helper across all hosts in `fleet-status` config confirming that the `port-watch` LaunchAgent is loaded and writing fresh health reports.\n"
             f"- Remediate runaway localhost listeners at owned idle checkpoints on hosts reporting warning/critical socket occupancy."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 4. Claw dispatch readiness: composer drafts, awaiting replies, multi-claw ambiguity, missing claws
    draft_claws = [f"{r.get('host_key')}:{r.get('target_short')}" for r in live_sessions
                   if r.get("role") == "claw" and isinstance(r.get("host_key"), str) and r.get("host_key") and has_composer_draft(r)]
    reply_claws = [f"{r.get('host_key')}:{r.get('target_short')}" for r in live_sessions
                   if r.get("role") == "claw" and isinstance(r.get("host_key"), str) and r.get("host_key") and is_agent_message_row(r)]
    claws_per_host = Counter(r["host_key"] for r in live_sessions
                             if r.get("role") == "claw" and isinstance(r.get("host_key"), str) and r.get("host_key"))
    multi_claw_hosts = {h: c for h, c in sorted(claws_per_host.items()) if c >= 2}
    dead_claws = [k for k, c in sorted(config["claws"].items()) if not claw_matching_targets(payload, c)]
    if draft_claws or reply_claws or multi_claw_hosts or dead_claws:
        parts = []
        if draft_claws:
            parts.append(f"{len(draft_claws)} live claw session(s) hold unsent composer drafts")
        if reply_claws:
            parts.append(f"{len(reply_claws)} live claw session(s) await a user reply")
        if multi_claw_hosts:
            parts.append(f"{len(multi_claw_hosts)} host(s) run multiple concurrent claw sessions")
        if dead_claws:
            parts.append(f"{len(dead_claws)} configured claw(s) have no live controllable session")
        signal_summary = "; ".join(parts)
        recs.append(build_recommendation(
            "R-CLAW-DISPATCH", "P1", "supervision",
            "Claw dispatch requires role-status identity and live controllable supervisor sessions",
            (f"{signal_summary}. Static window `target_hint` IDs drift when Terminal or tmux restarts, "
             "and missing, blocked or ambiguous supervisor sessions block automated delegation."),
            "Publish machine-readable claw role/status files so `fleet-ops` can route findings and resolve targets by role rather than static window hints, retire duplicate coordinator claws, and ensure configured claws run in named tmux sessions.",
            {"draft_claws": draft_claws, "reply_claws": reply_claws, "multi_claw_hosts": multi_claw_hosts, "dead_claws": dead_claws},
            [xmb, claw_repo],
            [("label claw sessions by role",), ("route findings by claw role",), ("role and status file",), ("claw", "status file*")],
            xmb,
            "Delegation: resolve claw roles and dispatch targets from machine-readable claw status files",
            (f"### Problem\n"
             f"Fleet delegation check observed: {signal_summary}.\n\n"
             f"### Proposed fix\n"
             f"- Publish machine-readable claw role/status files per supervisor checkout and route `fleet-ops` findings by role instead of host catch-alls.\n"
             f"- Ensure every configured claw runs inside a persistent named tmux session and retire leftover duplicate coordinator claws."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 5. Manifest vs CANONICAL_MECHS drift
    untracked_mechs = sorted(set(by_mech) - set(issues)) if issues else []
    if untracked_mechs:
        recs.append(build_recommendation(
            "R-MANIFEST-CLASSIFICATION", "P2", "observability",
            "Canonical Mech list drift between live sessions and fleet manifest backlog",
            f"{len(untracked_mechs)} active Mech loop(s) ({', '.join(untracked_mechs)}) are absent from the backlog manifest query.",
            "Derive `fleet-session-status` Mech membership directly from the claw fleet manifest and complete manifest onboarding for active Mechs.",
            {"mechs_missing_from_manifest_backlog": untracked_mechs},
            [xmb, claw_repo],
            [("derive the mech list", "manifest"), ("canonical_mechs",), ("mech membership", "manifest"), ("not a declared fleet member",)],
            xmb,
            "fleet-session-status: derive canonical Mech membership from the claw fleet manifest",
            (f"### Problem\n"
             f"`CANONICAL_MECHS` in `fleet_view.py` and the claw fleet manifest can drift, leaving {len(untracked_mechs)} active Mech repository loop(s) omitted from backlog queries or misclassified.\n\n"
             f"### Proposed fix\n"
             f"- Read canonical Mech membership from the fleet manifest with a static fallback for standalone use."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 6. Per-repository systemic CI check-failure cohorts
    for mech, repo_data in sorted(issues.items()):
        if not isinstance(repo_data, dict) or repo_data.get("error"):
            continue
        prs = repo_data.get("prs", [])
        failing = [p["number"] for p in prs if isinstance(p, dict) and p.get("checks") in ("FAILURE", "ERROR")]
        if len(failing) >= t["pr_ci_cohort_min"] and len(failing) / max(len(prs), 1) >= t["pr_ci_cohort_ratio"]:
            repo_slug = repo_data.get("repo") or xmb
            drafts = sum(1 for p in prs if isinstance(p, dict) and p.get("draft"))
            recs.append(build_recommendation(
                f"R-CI-COHORT-{mech.upper()}", "P1", "workflow",
                f"{mech}: systemic CI failure across {len(failing)} of {len(prs)} sampled open PRs",
                (f"{len(failing)} of {len(prs)} sampled open PRs ({round(100 * len(failing) / len(prs))}%) in `{repo_slug}` fail status checks "
                 f"({drafts} drafts). Per the fleet operations playbook, mass check failures indicate one shared base-branch, pin, or workflow cause rather than independent PR defects."),
                f"Pause new PR creation in `{repo_slug}`, isolate the shared failing check from 2-3 representative runs, fix it once on `main`, and batch-revalidate.",
                {"mech": mech, "repo": repo_slug, "failing_prs": len(failing), "sampled_prs": len(prs), "sample_numbers": failing[:15]},
                [repo_slug],
                [("open prs", "fail*"), ("prs", "failing checks"), ("prs", "fail*", "check*"), ("shared", "ci", "fail*")],
                repo_slug,
                f"CI: {len(failing)} of {len(prs)} sampled open PRs fail checks (shared root-cause fix)",
                (f"### Problem\n"
                 f"`fleet-ops` observed {len(failing)} of {len(prs)} sampled open PRs ({drafts} drafts) failing checks in `{repo_slug}` "
                 f"(sample PRs: {', '.join(f'#{n}' for n in failing[:10])}).\n\n"
                 f"### Proposed fix\n"
                 f"- Inspect 2-3 representative failing workflow runs to identify the shared root cause (e.g., pinned source/site check, schema/dependency drift).\n"
                 f"- Fix the shared cause once on `main` before rebasing or rerunning open PRs."),
                open_index, open_errors, source_mode, private_terms=private_terms,
            ))

    # 7. Fleet-wide PR backlog accumulation, >100 PR truncation, and publication stalls
    stalled_mechs = sorted({f["mech"] for f in findings if f.get("mech") and "goal stalled" in f["title"]})
    over_wip = {m: d["open_prs"] for m, d in sorted(issues.items()) if isinstance(d, dict) and not d.get("error") and d.get("open_prs", 0) >= t["pr_backlog_warn"]}
    truncated_100 = {m: d["open_prs"] for m, d in sorted(issues.items()) if isinstance(d, dict) and not d.get("error") and d.get("open_prs", 0) > 100}
    if len(stalled_mechs) >= 3 or len(over_wip) >= 3 or truncated_100:
        parts = []
        if stalled_mechs:
            parts.append(f"{len(stalled_mechs)} Mech(s) are in `Goal stalled`")
        if over_wip:
            parts.append(f"{len(over_wip)} Mech(s) exceed the {t['pr_backlog_warn']}-PR backlog warning ({sum(over_wip.values())} open PRs across those queues)")
        if truncated_100:
            parts.append(f"{len(truncated_100)} repository queue(s) exceed the 100-PR single-page GraphQL window")
        signal_summary = "; ".join(parts)
        recs.append(build_recommendation(
            "R-CLOSURE-THROUGHPUT", "P1", "workflow",
            "PR generation outpaces closure, stalling Mech loops and truncating >100-PR queries",
            f"{signal_summary}.",
            "Enforce per-Mech open-PR WIP caps before new discovery stages, route green PR cohorts to a dedicated closure steward, paginate `collect_issues` past 100 PRs, and align automatic-approval scope for routine PR publication.",
            {"stalled_mechs": stalled_mechs, "over_wip_open_prs": over_wip, "over_100_open_prs": truncated_100},
            [claw_repo, xmb],
            [("pr production outpaces review",), ("open-pr", "limit*"), ("open-pr", "wip"), ("automatic approval review refuses publication",), ("first 100 open prs",)],
            claw_repo,
            "Fleet workflow: enforce per-Mech open-PR WIP limits and unblock publication closure stalls",
            (f"### Problem\n"
             f"Fleet backlog analysis observed: {signal_summary}.\n\n"
             f"### Proposed fix\n"
             f"- Gate new record-production cycles when a Mech exceeds its open-PR WIP cap.\n"
             f"- Batch adversarial review and stale-draft triage via the closure steward role, and paginate backlog queries past 100 PRs."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 8. Swap saturation, multi-host duplicate Mech loops, and session sprawl
    swap_hosts = [h for h, r in sorted(resources.items())
                  if isinstance(h, str) and h and isinstance(r, dict) and not r.get("error") and (r.get("swap") or {}).get("total_gib")
                  and ((r["swap"].get("used_gib") or 0) >= t["swap_warn_min_gib"])
                  and ((r["swap"].get("used_gib") or 0) / r["swap"]["total_gib"] >= t["swap_warn_ratio"])]
    multi_mechs = {m: sorted({r["host_key"] for r in rows if isinstance(r.get("host_key"), str) and r.get("host_key")}) for m, rows in sorted(by_mech.items())}
    multi_mechs = {m: hs for m, hs in multi_mechs.items() if len(hs) >= 2}
    sprawl_hosts = {f["host"]: f["evidence"].get("non_working") for f in findings if f.get("host") and "non-working agent sessions across all roles" in f["title"]}
    achieved_hosts = {f["host"]: len(f["evidence"].get("projects", [])) for f in findings if f.get("host") and "parked at Goal achieved" in f["title"]}
    if len(swap_hosts) >= 2 or len(multi_mechs) >= 2 or sprawl_hosts or achieved_hosts:
        parts = []
        if swap_hosts:
            parts.append(f"{len(swap_hosts)} host(s) exceed {int(t['swap_warn_ratio'] * 100)}% swap usage")
        if multi_mechs:
            parts.append(f"{len(multi_mechs)} Mech(s) have concurrent sessions across multiple hosts")
        if sprawl_hosts:
            parts.append(f"{len(sprawl_hosts)} host(s) exceed {t['non_working_sessions_warn']} non-working sessions across all roles")
        if achieved_hosts:
            parts.append(f"{len(achieved_hosts)} host(s) keep long-parked `Goal achieved` loops open")
        signal_summary = "; ".join(parts)
        sprawl_title = ("Fleet-wide swap saturation and idle/duplicate session sprawl"
                        if swap_hosts else "Duplicate multi-host Mech loops and idle/completed session sprawl")
        recs.append(build_recommendation(
            "R-SWAP-SESSION-SPRAWL", "P1", "capacity",
            sprawl_title,
            f"{signal_summary}.",
            "Assign each active Mech to a single primary host/loop, gracefully exit duplicate idle and parked `Goal achieved` sessions at owned checkpoints, and cap concurrent sessions per host.",
            {"swap_hosts": swap_hosts, "multi_host_mechs": multi_mechs, "sprawl_hosts": sprawl_hosts, "achieved_hosts": achieved_hosts},
            [xmb],
            [("one primary loop per mech",), ("retire duplicate idle sessions",), ("swap near full",), ("session sprawl",)],
            xmb,
            "Fleet memory: enforce one primary loop per Mech and retire idle/completed session sprawl",
            (f"### Problem\n"
             f"Fleet session and memory audit observed: {signal_summary}.\n\n"
             f"### Proposed fix\n"
             f"- Enforce one primary host/session per Mech and retire duplicate idle or long-achieved sessions via the graceful exit protocol."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 9a. Codex rollout log growth
    codex_hosts = {h: (r.get("codex_sessions") or {}).get("gib") for h, r in sorted(resources.items())
                   if isinstance(h, str) and h and isinstance(r, dict) and not r.get("error")
                   and ((r.get("codex_sessions") or {}).get("gib") or 0) >= t["codex_sessions_warn_gib"]}
    low_disk = {h: (r.get("disk") or {}).get("free_gib") for h, r in sorted(resources.items())
                if isinstance(h, str) and h and isinstance(r, dict) and not r.get("error")
                and (r.get("disk") or {}).get("free_gib") is not None and r["disk"]["free_gib"] < t["disk_warn_gib"]}
    if codex_hosts:
        total_codex_gib = round(sum(codex_hosts.values()), 1)
        disk_note = f" while {len(low_disk)} host(s) also have < {t['disk_warn_gib']} GiB free disk" if low_disk else ""
        recs.append(build_recommendation(
            "R-CODEX-LOG-ARCHIVE", "P1", "capacity",
            "Unarchived Codex session rollouts accumulate significant host disk usage",
            f"{len(codex_hosts)} host(s) hold >= {t['codex_sessions_warn_gib']} GiB in `.codex/sessions` ({total_codex_gib} GiB combined){disk_note}.",
            "Deploy verified archiving of closed Codex rollouts older than 14 days into checksummed `tar.zst` bundles before removing originals.",
            {"codex_sessions_gib": codex_hosts, "low_disk_free_gib": low_disk},
            [xmb],
            [("archiving of closed codex session logs",), ("codex session logs", "archiv*")],
            xmb,
            "Maintained, verified archiving of closed Codex session logs",
            (f"### Problem\n"
             f"{len(codex_hosts)} host(s) hold >= {t['codex_sessions_warn_gib']} GiB in `.codex/sessions` ({total_codex_gib} GiB combined){disk_note}.\n\n"
             f"### Proposed fix\n"
             f"- Archive closed Codex session rollouts older than 14 days into verified per-day `tar.zst` archives before removing originals."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 9b. Low free disk headroom
    if low_disk:
        crit_disk = {h: v for h, v in low_disk.items() if v < t["disk_critical_gib"]}
        prio = "P0" if crit_disk else "P1"
        crit_note = f" ({len(crit_disk)} below critical {t['disk_critical_gib']} GiB floor)" if crit_disk else ""
        recs.append(build_recommendation(
            "R-DISK-HEADROOM", prio, "capacity",
            "Low free disk headroom threatens builds and tmp-state guard rescues",
            f"{len(low_disk)} host(s) have less than {t['disk_warn_gib']} GiB free disk{crit_note} (minimum observed: {min(low_disk.values())} GiB).",
            "Run a read-only space inventory (`disk-usage-report` / `fleet-repo-crud-cleanup`), pause disk-heavy KG/corpus builds below the critical floor, and remove only approved, verified-regenerable artifacts.",
            {"low_disk_free_gib": low_disk, "critical_disk_hosts": crit_disk},
            [xmb],
            [("free disk", "headroom"), ("free-disk", "gates"), ("low-disk", "hosts"), ("low free disk", "fleet"), ("disk-heavy", "floor")],
            xmb,
            "Fleet capacity: enforce preflight free-disk gates and reclaim regenerable build scratch on low-disk hosts",
            (f"### Problem\n"
             f"{len(low_disk)} observed host(s) have < {t['disk_warn_gib']} GiB free disk{crit_note}, risking failed builds and skipped `tmp-state` rescues.\n\n"
             f"### Proposed fix\n"
             f"- Gate disk-heavy workflows when host free space is below {t['disk_critical_gib']} GiB and run reviewed `fleet-repo-crud-cleanup` passes."),
            open_index, open_errors, source_mode,
            related_groups=[("nearly full disk",), ("disk-proposal",), ("disk-audit",)],
            private_terms=private_terms,
        ))

    # 10. tmp-state guard incomplete / unrescued / missing entries
    guard_hosts = {f["host"]: f["title"] for f in findings if "tmp-state guard" in f["title"] and f.get("host")}
    if guard_hosts:
        has_unrescued = any("unrescued" in v for v in guard_hosts.values())
        has_incomplete = any("incomplete" in v for v in guard_hosts.values())
        prio = "P0" if has_unrescued else "P2"
        if has_unrescued:
            guard_match = [("tmp-state guard", "unrescued"), ("tmp-state guard", "skip*"), ("tmp-state guard", "entry cap")]
            guard_draft_title = "tmp-state guard: resolve unrescued temporary-root work across fleet hosts"
        elif has_incomplete:
            guard_match = [("tmp-state guard", "incomplete"), ("tmp-state guard", "unknown")]
            guard_draft_title = "tmp-state guard: resolve incomplete durability status and unknown entries"
        else:
            guard_match = [("tmp-state guard", "not installed"), ("tmp-state guard", "no report"), ("tmp-state guard", "stale")]
            guard_draft_title = "tmp-state guard: install or repair stale LaunchAgent reporting across fleet hosts"
        recs.append(build_recommendation(
            "R-TMP-GUARD", prio, "capacity",
            "tmp-state guard runs report non-clean durability status",
            f"`tmp-state` guard flagged {len(guard_hosts)} host(s), preventing clean exit-0 durability verification across `/tmp` and `$TMPDIR`.",
            "Install/verify the `tmp-state` LaunchAgent, classify gutted empty clones cleanly, exclude regenerable ignored build outputs from rescue sizing, and rescue small high-risk entries before hitting disk-floor caps.",
            {"guard_findings": guard_hosts},
            [xmb],
            guard_match,
            xmb,
            guard_draft_title,
            (f"### Problem\n"
             f"`tmp-state` guard reported non-clean status across {len(guard_hosts)} observed host(s).\n\n"
             f"### Proposed fix\n"
             f"- Ensure the LaunchAgent runs cleanly on every host, handle already-cleaned clones without failing as unknown, and prioritize small real-work rescues near the free-space floor."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 11. Claude Code 30-day transcript auto-deletion
    claude_hosts = {f["host"]: f["evidence"] for f in findings if "Claude Code deletes old transcripts" in f["title"] and f.get("host")}
    if claude_hosts:
        recs.append(build_recommendation(
            "R-CLAUDE-RETENTION", "P1", "capacity",
            "Claude Code config directories retain the 30-day transcript auto-deletion default",
            (f"{len(claude_hosts)} host(s) have Claude Code configuration directories (`.claude*`) with unset or <365-day `cleanupPeriodDays`, "
             "causing Claude Code to silently delete local transcripts older than 30 days and lose session provenance."),
            "Add an idempotent XMechBay helper/check that archives existing Claude transcripts, backs up each `settings.json`, and sets `cleanupPeriodDays` >= 3650 across all `.claude*` profiles.",
            {"hosts": claude_hosts},
            [xmb],
            [("cleanupperioddays",), ("claude", "transcript*", "delet*"), ("claude", "transcript*", "archiv*"), ("claude", "retention")],
            xmb,
            "durability: archive Claude Code transcripts and enforce cleanupPeriodDays across fleet config dirs",
            (f"### Problem\n"
             f"`host_resources_probe.py` detected {len(claude_hosts)} host(s) where Claude Code config directories (`.claude`, `.claude-work`, etc.) "
             f"leave `cleanupPeriodDays` unset (default 30 days) or below 365 days, risking silent deletion of session transcripts and research provenance.\n\n"
             f"### Proposed fix\n"
             f"- Provide an idempotent durability script (with `--check` and `--apply`) that archives existing transcripts, backs up each `<dir>/settings.json` as `settings.json.bak-cleanupPeriodDays-<YYYYMMDD>`, and sets `cleanupPeriodDays` to `3650`.\n"
             f"- Verify the setting across all `.claude*` config directories on every fleet host."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    # 12. Antigravity sessions launched without agy-work stalling on routine approvals
    agy_fixable_rows = [r for r in live_sessions if is_agy_work_fixable_row(r)]
    if agy_fixable_rows:
        agy_targets = [f"{r.get('host_key')}:{r.get('target_short')}" for r in agy_fixable_rows]
        agy_hosts = sorted({str(r.get("host_key") or "") for r in agy_fixable_rows if r.get("host_key")})
        agy_projects = sorted({str(r.get("project_label") or "?") for r in agy_fixable_rows})[:20]
        recs.append(build_recommendation(
            "R-AGY-WORK-PERMISSIONS", "P1", "supervision",
            "Antigravity sessions launched without agy-work stall on routine tool approvals",
            (f"{len(agy_fixable_rows)} live Antigravity session(s) across {max(len(agy_hosts), 1)} host(s) are blocked on `APPROVAL` "
             "with `skip_permissions = false` (`agy_work_fixable`). Plain `agy` launches stop on routine approved tool calls that "
             "`agy-work` (`--dangerously-skip-permissions` paired with standing Ask rules) handles cleanly."),
            "Launch and resume supervised Antigravity working loops via `agy-work` / `agy-work -c` while keeping destructive and outbound operations on standing Ask rules.",
            {"count": len(agy_fixable_rows), "hosts": agy_hosts, "targets": agy_targets[:20], "projects": agy_projects},
            [xmb],
            [("agy-work", "approval*"), ("agy-work", "permission*"), ("skip-permissions", "agy"), ("plain agy", "approval*")],
            xmb,
            "agy-permissions / fleet-ops: launch working Antigravity loops via agy-work to avoid routine approval stalls",
            (f"### Problem\n"
             f"`fleet-ops` observed {len(agy_fixable_rows)} live Antigravity session(s) across {max(len(agy_hosts), 1)} host(s) "
             f"blocked on `APPROVAL` prompts with `skip_permissions = false` (`agy_work_fixable`).\n\n"
             f"### Proposed fix\n"
             f"- Ensure launcher helpers and operator runbooks start or resume supervised Antigravity working loops via `agy-work` / `agy-work -c`.\n"
             f"- Preserve standing Ask rules for destructive filesystem/Git operations and outbound communications while eliminating routine read/test approval stalls."),
            open_index, open_errors, source_mode, private_terms=private_terms,
        ))

    recs.sort(key=lambda r: (PRIORITY_ORDER.get(r["priority"], 9), r["theme"], r["rule"]))
    for idx, rec in enumerate(recs, 1):
        rec["id"] = f"R{idx:02d}"
    return recs


def render_recommendations_md(run_id: str, recs: list, source_mode: str, open_errors: dict) -> str:
    lines = [
        f"# Fleet systemic conclusions & recommendations ({run_id})", "",
        f"Open-issue reconciliation mode: `{source_mode}`."
        + (f" Lookup warnings: `{json.dumps(open_errors, sort_keys=True)}`." if open_errors else "")
        + " Nothing has been filed on GitHub; creating any issue requires explicit user approval.", "",
        "## Summary table", "",
        "| ID | Priority | Theme | Status | Tracked / Target | Title |",
        "|---|---|---|---|---|---|",
    ]
    for r in recs:
        tr = r["tracking"]
        rid = r.get("id") or r.get("rule", "R00")
        if tr["matched_issues"]:
            ref = ", ".join(f"{m['repo']}#{m['number']}" for m in tr["matched_issues"][:4])
        else:
            ref = (tr["issue_draft"] or {}).get("repo", "—")
        lines.append(f"| {rid} | {r['priority']} | {r['theme']} | `{tr['status']}` | {ref} | {r['title']} |")
    lines += ["", "## Detailed conclusions & recommendations", ""]
    for r in recs:
        tr = r["tracking"]
        rid = r.get("id") or r.get("rule", "R00")
        lines += [
            f"### {rid} [{r['priority']} · {r['theme']}] {r['title']}", "",
            f"- **Conclusion:** {r['conclusion']}",
            f"- **Recommendation:** {r['recommendation']}",
            f"- **Tracking (`{tr['status']}`):** " + (
                ", ".join(f"[{m['repo']}#{m['number']}]({m['url']}) ({m['title']})" for m in tr["matched_issues"])
                if tr["matched_issues"] else f"Candidate issue for `{(tr.get('issue_draft') or {}).get('repo', '—')}` — `{(tr.get('issue_draft') or {}).get('title', '—')}`"
            ),
            f"- **Evidence:** `{json.dumps(r['evidence'], sort_keys=True)}`", "",
        ]
    return "\n".join(lines) + "\n"


def render_issue_drafts_md(run_id: str, recs: list, private_terms=()) -> str:
    safe_run_id = sanitize_public_text(str(run_id), private_terms=private_terms)
    drafts = [r for r in recs if r["tracking"].get("issue_draft")]
    lines = [
        f"# Candidate GitHub issue drafts ({safe_run_id})", "",
        "Prepared read-only by `fleet_ops.py recommend`. **Do not run `gh issue create` without explicit per-issue human permission** "
        "naming the destination repository and title. Draft bodies omit hostnames, local paths and account mentions.", "",
    ]
    if not recs:
        lines.append("No systemic recommendations were triggered by this run.")
        return "\n".join(lines) + "\n"
    if not drafts:
        lines.append("All synthesized systemic recommendations are already tracked by open GitHub issues.")
        return "\n".join(lines) + "\n"
    for r in drafts:
        tr = r["tracking"]
        d = tr["issue_draft"]
        rid = r.get("id") or r.get("rule", "R00")
        safe_repo = sanitize_public_text(str(d.get("repo") or ""), private_terms=private_terms)
        safe_title = sanitize_public_text(str(d.get("title") or ""), private_terms=private_terms)
        safe_body = sanitize_public_text(str(d.get("body") or "").rstrip(), private_terms=private_terms)
        badge = "" if tr["status"] == "new_issue" else f" ({tr['status']} — verify open issues before filing)"
        lines += [
            f"## {rid} [{r['priority']}] `{safe_repo}` — {safe_title}{badge}", "",
            "```markdown",
            safe_body,
            "```", "",
        ]
    return "\n".join(lines) + "\n"


def recommend(run_dir: Path, config: dict, open_issues_json: Path | None = None,
              no_github: bool = False, infra_overrides: list | None = None) -> dict:
    if open_issues_json and no_github:
        raise SystemExit("--open-issues-json and --no-github are mutually exclusive")
    for item in infra_overrides or []:
        key, sep, val = str(item).partition("=")
        if not sep or not key:
            raise SystemExit(f"--infra-repo must be KEY=OWNER/REPO, got {item!r}")
        if key not in DEFAULT_INFRA_REPOS:
            raise SystemExit(f"--infra-repo key must be one of {sorted(DEFAULT_INFRA_REPOS)}, got {key!r}")
        if not is_valid_repo_slug(val):
            raise SystemExit(f"--infra-repo value must be OWNER/REPO, got {val!r}")
        config["infra_repos"][key] = val
    run_dir = ensure_private_dir(run_dir, enforce_leaf_mode=False, create=False)
    try:
        bound = read_run_cycle_view(run_dir)
    except PlanRefused as error:
        raise SystemExit(f"recommend: {error}")
    if bound is not None:
        config["_cycle"] = bound  # recompute findings with the run's own goal-cycle gates
    payload = json.loads((run_dir / "sessions.json").read_text())
    resources = json.loads((run_dir / "resources.json").read_text()) if (run_dir / "resources.json").exists() else {}
    issues = json.loads((run_dir / "issues.json").read_text()) if (run_dir / "issues.json").exists() else {}
    findings = analyze(payload, resources, issues, config)

    t = config["thresholds"]
    repos_needed = {config["infra_repos"]["xmechbay"], config["infra_repos"]["claw"]}
    for repo_data in issues.values():
        if not isinstance(repo_data, dict) or repo_data.get("error"):
            continue
        prs = repo_data.get("prs", [])
        failing = [p for p in prs if isinstance(p, dict) and p.get("checks") in ("FAILURE", "ERROR")]
        if len(failing) >= t["pr_ci_cohort_min"] and len(failing) / max(len(prs), 1) >= t["pr_ci_cohort_ratio"] and repo_data.get("repo"):
            repos_needed.add(repo_data["repo"])

    private_terms = collect_private_host_terms(config, payload, resources)
    open_index, open_errors, source_mode = load_open_issue_index(repos_needed, open_issues_json=open_issues_json, no_github=no_github)
    recs = synthesize_recommendations(payload, resources, issues, findings, config,
                                      open_index=open_index, open_errors=open_errors,
                                      source_mode=source_mode, private_terms=private_terms)
    out = ensure_private_dir(run_dir / "recommendations", enforce_leaf_mode=True)
    if source_mode == "github":
        write_private_file(out / "open_issues_snapshot.json", json.dumps(open_index, indent=1) + "\n")
    summary = {
        "run": run_dir.name,
        "source_mode": source_mode,
        "total": len(recs),
        "by_status": dict(Counter(r["tracking"]["status"] for r in recs)),
        "new_issue_drafts": [
            {"id": r["id"], "priority": r["priority"], "repo": r["tracking"]["issue_draft"]["repo"], "title": r["tracking"]["issue_draft"]["title"]}
            for r in recs if r["tracking"]["status"] == "new_issue" and r["tracking"].get("issue_draft")
        ],
        "tracked": [
            {"id": r["id"], "issues": [f"{m['repo']}#{m['number']}" for m in r["tracking"]["matched_issues"]]}
            for r in recs if r["tracking"]["status"] == "tracked"
        ],
        "lookup_errors": open_errors,
        "recommendations": recs,
    }
    write_private_file(out / "recommendations.json", json.dumps(summary, indent=1) + "\n")
    write_private_file(out / "RECOMMENDATIONS.md", render_recommendations_md(run_dir.name, recs, source_mode, open_errors))
    write_private_file(out / "ISSUE_DRAFTS.md", render_issue_drafts_md(run_dir.name, recs, private_terms=private_terms))
    return {k: v for k, v in summary.items() if k != "recommendations"}


# --------------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path(os.environ.get("XMECHBAY_FLEET_OPS_CONFIG", ROOT / ".local/fleet-ops.json")))
    sub = parser.add_subparsers(dest="command", required=True)
    obs = sub.add_parser("observe", help="collect sessions, resources and backlog; write findings and REPORT.md")
    obs.add_argument("--out", type=Path, help="run directory (default .local/fleet-ops/runs/<UTC>)")
    obs_src = obs.add_mutually_exclusive_group()
    obs_src.add_argument("--snapshot", type=Path, help="offline fleet-session-status fixture instead of live collection")
    obs_src.add_argument("--status-json", type=Path, help="use a saved /api/status payload")
    obs_src.add_argument("--dashboard-html", type=Path, help="extract sessions from a rendered dashboard HTML file (e.g. dashboard-latest.html)")
    obs_src.add_argument("--dashboard-url", help="read sessions from a running dashboard, e.g. http://127.0.0.1:8765")
    obs.add_argument("--resources-json", type=Path, help="use saved probe results {host: probe} instead of probing")
    obs.add_argument("--issues-json", type=Path, help="use saved backlog data instead of querying GitHub")
    obs.add_argument("--no-issues", action="store_true", help="skip the GitHub backlog")
    obs.add_argument("--heartbeat-json", type=Path, action="append", default=[],
                     help="merge sanitized VPN heartbeat JSON (recent_reports + sessions) into report reconciliation")
    obs.add_argument("--cycle-status-json", type=Path,
                     help="canonical goal-cycle status export (schema_version 1) to gate cycle-dependent writer routing on, "
                          "failing closed; overrides config cycle_status_json")
    pl = sub.add_parser("plan", help="write claw briefs, goals, decisions and dispatch commands for a run")
    pl.add_argument("run_dir", type=Path)
    pl.add_argument("--cycle-status-json", type=Path,
                    help="the goal-cycle status export to verify the run's binding against; overrides config cycle_status_json")
    vb = sub.add_parser("verify-binding", help="read-only: exit 2 unless the run's plan is current and its goal-cycle "
                                               "binding still holds (DISPATCH.md runs it before each command block)")
    vb.add_argument("run_dir", type=Path)
    vb.add_argument("--cycle-status-json", type=Path,
                    help="the goal-cycle status export to verify the run's binding against; overrides config cycle_status_json")
    vb.add_argument("--discovery", metavar="CLAW",
                    help="discovery mode for CLAW's dispatch block (after refresh-cycle-status): also require each of its "
                         "add_records discovery Mechs' goal-cycle evidence within the discovery bound now")
    rf = sub.add_parser("refresh-cycle-status",
                        help="run cycle_status_refresh_command for a bound run's discovery dispatch and exit 2 unless it "
                             "rewrote the export (DISPATCH.md runs it first in each discovery block); writes nothing in the run")
    rf.add_argument("run_dir", type=Path)
    rf.add_argument("--cycle-status-json", type=Path,
                    help="the export path the refresh must rewrite; overrides config cycle_status_json")
    rc = sub.add_parser("recommend", help="synthesize systemic conclusions, reconcile open issues and draft non-duplicate GitHub issues")
    rc.add_argument("run_dir", type=Path)
    rc_src = rc.add_mutually_exclusive_group()
    rc_src.add_argument("--open-issues-json", type=Path, help="offline {owner/repo: [{number, title, url}]} snapshot instead of querying gh")
    rc_src.add_argument("--no-github", action="store_true", help="skip gh open-issue queries (marks drafts unverified_offline)")
    rc.add_argument("--infra-repo", action="append", default=[], metavar="KEY=OWNER/REPO",
                    help="override infra_repos entry (xmechbay or claw)")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    if args.command == "plan":
        try:
            summary = plan(args.run_dir, config, cycle_setting=cycle_status_setting(args.cycle_status_json, config),
                           config_path=args.config)
        except PlanRefused as refused:
            print(f"plan refused: {refused}", file=sys.stderr)
            return 2
        print(json.dumps(summary, indent=1))
        return 0
    if args.command == "verify-binding":
        try:
            message = verify_binding(args.run_dir, config, cycle_status_setting(args.cycle_status_json, config),
                                     discovery_claw=args.discovery)
        except PlanRefused as refused:
            print(f"binding check failed, do not dispatch: {refused}", file=sys.stderr)
            return 2
        print(message)
        return 0
    if args.command == "refresh-cycle-status":
        try:
            message = refresh_cycle_status(args.run_dir, config, cycle_status_setting(args.cycle_status_json, config))
        except PlanRefused as refused:
            print(f"refresh failed, do not dispatch discovery: {refused}", file=sys.stderr)
            return 2
        print(message)
        return 0
    if args.command == "recommend":
        summary = recommend(args.run_dir, config, open_issues_json=args.open_issues_json,
                            no_github=args.no_github, infra_overrides=args.infra_repo)
        print(json.dumps(summary, indent=1))
        return 0
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = ensure_private_dir(args.out or (ROOT / ".local/fleet-ops/runs" / run_id), enforce_leaf_mode=True)
    remove_run_binding(run_dir)  # a reused --out keeps no earlier goal-cycle binding (#133)
    started = time.time()

    def save(name, data):  # each part is kept as soon as it exists, so a later failure loses nothing
        write_private_file(run_dir / name, json.dumps(data, indent=1) + "\n")
        return data

    payload_raw = collect_sessions(args, config)
    if args.heartbeat_json:
        heartbeats = list(payload_raw.get("heartbeats") or [])
        for hb_path in args.heartbeat_json:
            hb_data = json.loads(hb_path.read_text())
            if not isinstance(hb_data, dict):
                raise SystemExit(f"heartbeat JSON {hb_path} must be a JSON object")
            heartbeats.append(hb_data)
        payload_raw = dict(payload_raw)
        payload_raw["heartbeats"] = heartbeats
    payload = save("sessions.json", payload_raw)
    host_keys = [h["key"] for h in (payload.get("hosts") or []) if isinstance(h, dict) and isinstance(h.get("key"), str) and h["key"]]
    resources = save("resources.json", json.loads(args.resources_json.read_text()) if args.resources_json
                     else collect_resources(config, host_keys))
    if args.issues_json:
        issues = json.loads(args.issues_json.read_text())
    elif args.no_issues:
        issues = {}
    else:
        issues = collect_issues(fleet_repos(config))
    save("issues.json", issues)
    cycle_setting = cycle_status_setting(args.cycle_status_json, config)
    if cycle_setting is not None:
        cycle_state = read_cycle_status(cycle_setting, config)
        config["_cycle"] = save(CYCLE_STATUS_RUN_FILE, build_cycle_view(cycle_state, config,
                                                                         known_mech_names(payload, issues), issues))
    findings = save("findings.json", analyze(payload, resources, issues, config))
    if cycle_setting is not None:
        write_cycle_binding(run_dir, config["_cycle"])  # last: binds these findings to this view (#133)
    report = render_report(run_dir.name, payload, resources, issues, findings, config)
    write_private_file(run_dir / "REPORT.md", report)
    print(report)
    print(f"run: {run_dir} ({time.time() - started:.0f} s); next: fleet_ops.py plan {run_dir}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
