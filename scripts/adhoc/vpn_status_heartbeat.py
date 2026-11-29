#!/usr/bin/env python3
"""Outbound-only sanitized metadata heartbeat for VPN-isolated fleet hosts.

Purpose:
    Collect strictly sanitized, metadata-only tmux claw session status, host
    resource headroom, and recent fleet-ops report markers on a host behind a
    full-tunnel VPN, and publish them over standard outbound HTTPS to a secret
    GitHub Gist (via `gh api PATCH /gists/<id>`) so an orchestrator host can
    read live status (`--read`) without inbound SSH or VPN policy changes.

Inputs:
    - Local read-only tmux state (`tmux -u list-panes` / visible `capture-pane`
      for sessions matching `--session-prefix`, default `claw-`).
    - Local disk/load/VPN-indicator checks (`os.statvfs`, `os.getloadavg`,
      `scutil --nc list` non-Tailscale connected tunnels, and optional
      configured DNS domain markers via `scutil --dns`).
    - Relative report directory markers (`canary.json`, `report.md`,
      `summary.json`) and regular-file line counts of lead/VPN queues.
    - Mode-0600 JSON config (`~/.config/xmechbay-heartbeat.json`) or CLI flags
      supplying `gist_id`, `host_label`, and `filename`.

Outputs:
    - `--dry-run`: prints sanitized JSON payload to stdout (zero network/writes).
    - `--publish`: PATCHes the secret GitHub Gist via stdin (zero temp files).
    - `--read`: fetches the Gist via `gh api /gists/<id>` and prints a table or JSON.
    - `--print-launchagent` / `--install-launchagent`: emits or installs a user
      macOS LaunchAgent (`StartInterval >= 30`, default `180`) logging under
      `~/agent-work/` (refuses `/tmp` / `/private/tmp`).

Provenance:
    Created 2026-11-28 for CultureBotAI/XMechBay PR #36 (VPN-isolated host
    observability). Zero personal hostnames, usernames, local paths, emails,
    or tokens are emitted in the published JSON payload.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
MIN_INTERVAL_SECONDS = 30
DEFAULT_MAX_LOG_BYTES = 256 * 1024
DEFAULT_CONFIG_PATH = Path("~/.config/xmechbay-heartbeat.json")
DEFAULT_LOG_PATH = Path("~/agent-work/XMechBay/.temp/vpn-status-heartbeat.log")
DEFAULT_PLIST_PATH = Path("~/Library/LaunchAgents/com.xmechbay.vpn-status-heartbeat.plist")
DEFAULT_REPORT_ROOTS = (
    "~/agent-work/claw/fleet-ops",
)
DEFAULT_QUEUE_DIRS = {
    "cross_mech_leads": "~/agent-work/claw/cross-mech-leads",
    "vpn_needed_queue": "~/agent-work/claw/vpn-needed-queue",
}

GIST_ID_RE = re.compile(r"^[0-9a-f]{20,64}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TMUX_SESSION_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")

CREDENTIAL_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{16,}|"
    r"AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{20,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
AUTH_HEADER_RE = re.compile(
    r"(?i)\b(?:authorization\s*:\s*)?(?:bearer|basic)\s+[A-Za-z0-9._+/=-]{8,}"
)
SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"password|passwd|secret|token)(?:\\?['\"])?\s*[:=]\s*(?:\\?['\"])?[A-Za-z0-9_+/=.-]{8,}(?:\\?['\"])?"
)
URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s@]+)@")
EMAIL_OR_USERHOST_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:@[A-Za-z0-9_-]+|[A-Za-z0-9_][\w.+-]*@[A-Za-z0-9][A-Za-z0-9._-]*)"
)
UNIX_PATH_RE = re.compile(
    r"(?i)(?:~[A-Za-z0-9_.-]*/|/(?:Users|home|Volumes|private/var|private/tmp|var/folders|tmp)/)"
    r"[^\s)\]>\"'`,;]+"
)
WIN_PATH_RE = re.compile(r"(?i)\b[A-Z]:[\\/][^\s)\]>\"'`,;]+")
HOST_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9.-])[A-Za-z0-9][A-Za-z0-9.-]*\.(?:local|ts\.net)(?![.-]?[A-Za-z0-9])"
)
FILENAME_HOST_RE = re.compile(r"(?i)(?:\.local|\.ts\.net)(?:$|[-_.])")
IPV4_RE = re.compile(
    r"(?<!\d)(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?!\d)"
)
IPV6_RE = re.compile(
    r"(?i)(?<![0-9a-z:])(?:"
    r"(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|"
    r"(?:[0-9a-f]{1,4}:){1,6}:(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?|"
    r"(?:fd[0-9a-f]{2}|fc[0-9a-f]{2}|fe80):[0-9a-f:]{2,}|"
    r"::(?:[0-9a-f]{1,4}:){1,5}[0-9a-f]{1,4}"
    r")(?![0-9a-z:])"
)
ANSI_RE = re.compile(
    r"\x1b(?:\[[0-9:;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)

WORKING_RE = re.compile(r"Working\s*\(([^)•]+)")
WORKED_RE = re.compile(r"Worked for\s+([^•\n]+)")
PROMPT_PATTERNS = (
    ("TRUST-PROMPT", re.compile(r"(?i)do you trust the contents of this directory")),
    ("UPDATE-PROMPT", re.compile(r"(?i)update available|skip until next version")),
    ("SIGN-IN", re.compile(r"(?i)sign in to|please log in|authentication required")),
    ("APPROVAL", re.compile(r"(?i)would you like to run|allow once|yes,\s*proceed")),
    ("QUESTION", re.compile(r"(?i)press enter to submit|select an option")),
)


def _domain_regexes(vpn_domains: tuple[str, ...]) -> list[re.Pattern[str]]:
    out = []
    for domain in vpn_domains:
        token = (domain or "").strip()
        if token:
            out.append(
                re.compile(
                    r"(?i)(?<![A-Za-z0-9-])(?:[A-Za-z0-9-]+\.)*"
                    + re.escape(token)
                    + r"(?![A-Za-z0-9])"
                )
            )
    return out


def sanitize_text(
    text: str,
    max_len: int = 120,
    vpn_domains: tuple[str, ...] = (),
    redact_literals: tuple[str, ...] = (),
) -> str:
    """Scrub secrets, emails, mentions, local paths, hostnames, IPs, and VPN domains."""
    cleaned = ANSI_RE.sub("", text or "")
    for literal in redact_literals:
        if literal:
            cleaned = cleaned.replace(literal, "[REDACTED]")
    cleaned = URL_USERINFO_RE.sub(r"\1[REDACTED_CREDS]-at-", cleaned)
    for pattern, repl in (
        (PRIVATE_KEY_RE, "[REDACTED_KEY]"),
        (CREDENTIAL_TOKEN_RE, "[REDACTED_TOKEN]"),
        (AUTH_HEADER_RE, "[REDACTED_AUTH]"),
        (SECRET_ASSIGN_RE, r"\1=[REDACTED]"),
        (EMAIL_OR_USERHOST_RE, "[REDACTED_ID]"),
        (UNIX_PATH_RE, "[PATH]"),
        (WIN_PATH_RE, "[PATH]"),
        (HOST_RE, "[HOST]"),
        (IPV6_RE, "[IP]"),
        (IPV4_RE, "[IP]"),
    ):
        cleaned = pattern.sub(repl, cleaned)
    for dom_re in _domain_regexes(vpn_domains):
        cleaned = dom_re.sub("[DOMAIN]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def assert_payload_sanitized(
    payload_json: str,
    vpn_domains: tuple[str, ...] = (),
    forbidden_literals: tuple[str, ...] = (),
) -> None:
    """Fail closed if any sensitive pattern remains anywhere in serialized output."""
    for literal in forbidden_literals:
        if literal and literal in payload_json:
            raise ValueError("Refusing to publish unsanitized payload (matched forbidden_literal)")
    checks: list[tuple[str, re.Pattern[str]]] = [
        ("private_key", PRIVATE_KEY_RE),
        ("credential_token", CREDENTIAL_TOKEN_RE),
        ("auth_header", AUTH_HEADER_RE),
        ("secret_assignment", SECRET_ASSIGN_RE),
        ("url_userinfo", URL_USERINFO_RE),
        ("unix_local_path", UNIX_PATH_RE),
        ("win_local_path", WIN_PATH_RE),
        ("local_or_ts_hostname", HOST_RE),
        ("ipv6_address", IPV6_RE),
        ("ipv4_address", IPV4_RE),
        ("email_or_userhost", EMAIL_OR_USERHOST_RE),
    ]
    for dom_re in _domain_regexes(vpn_domains):
        checks.append(("vpn_domain", dom_re))
    for name, regex in checks:
        if regex.search(payload_json):
            raise ValueError(f"Refusing to publish unsanitized payload (matched {name})")


def validate_gist_id(gist_id: str) -> str:
    if not GIST_ID_RE.fullmatch(gist_id or ""):
        raise ValueError("Invalid GitHub Gist ID format")
    return gist_id


def validate_filename(filename: str, vpn_domains: tuple[str, ...] = ()) -> str:
    if (
        not FILENAME_RE.fullmatch(filename or "")
        or ".." in filename
        or FILENAME_HOST_RE.search(filename)
    ):
        raise ValueError(
            "Invalid Gist filename; must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ without '..' or local hostnames"
        )
    assert_payload_sanitized(filename, vpn_domains=vpn_domains)
    return filename


def classify_pane_screen(screen: str, vpn_domains: tuple[str, ...] = ()) -> tuple[str, str | None, str]:
    """Classify a visible tmux pane into (state, elapsed, sanitized_milestone)."""
    lines = [ANSI_RE.sub("", line).rstrip() for line in (screen or "").splitlines()]
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    bottom_status = non_empty[-8:]
    bottom_text = "\n".join(bottom_status)

    # Active working status in the bottom lines takes precedence over older scrollback.
    for ln in reversed(bottom_status):
        m = WORKING_RE.search(ln)
        if m:
            elapsed = sanitize_text(m.group(1), max_len=32, vpn_domains=vpn_domains)
            return "Working", elapsed, _pick_milestone(non_empty, vpn_domains=vpn_domains)

    for label, pattern in PROMPT_PATTERNS:
        if pattern.search(bottom_text):
            return label, None, sanitize_text(
                bottom_status[-1] if bottom_status else label, vpn_domains=vpn_domains
            )

    has_idle_prompt = any("Ask Codex to do anything" in ln for ln in bottom_status)
    if has_idle_prompt:
        worked_match = None
        for ln in reversed(non_empty[-12:]):
            m = WORKED_RE.search(ln)
            if m:
                worked_match = m
                break
        elapsed = sanitize_text(worked_match.group(1), max_len=32, vpn_domains=vpn_domains) if worked_match else None
        return "idle", elapsed, _pick_milestone(non_empty, vpn_domains=vpn_domains)

    return "Unknown", None, _pick_milestone(non_empty, vpn_domains=vpn_domains)


def _pick_milestone(non_empty_lines: list[str], vpn_domains: tuple[str, ...] = ()) -> str:
    """Extract the most informative recent assistant/status line (never raw `›` user prompts)."""
    skip_markers = (
        "Ask Codex to do anything",
        "for agents",
        "for shortcuts",
        "Tip:",
        "Working (",
        "Worked for ",
        "GPT-",
    )
    for ln in reversed(non_empty_lines[-15:]):
        if ln.startswith("›") or any(marker in ln for marker in skip_markers):
            continue
        if ln.startswith(("•", "✓", "PR #", "Opened", "Completed", "Stopped")):
            return sanitize_text(ln.lstrip("• ").strip(), max_len=120, vpn_domains=vpn_domains)
    for ln in reversed(non_empty_lines[-15:]):
        if not ln.startswith("›") and not any(marker in ln for marker in skip_markers):
            return sanitize_text(ln, max_len=120, vpn_domains=vpn_domains)
    return ""


def _find_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found and os.access(found, os.X_OK):
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _run_cmd(args: list[str], timeout: int = 15, stdin_text: str | None = None) -> tuple[int, str, str]:
    env = dict(os.environ)
    env.pop("TMUX", None)
    try:
        proc = subprocess.run(
            args,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def collect_tmux_sessions(
    session_prefix: str = "claw-",
    vpn_domains: tuple[str, ...] = (),
    extra_sessions: set[str] | None = None,
) -> tuple[str, list[dict]]:
    """Read local tmux visible panes matching session_prefix or extra_sessions."""
    tmux_bin = _find_binary("tmux")
    if not tmux_bin:
        return "unavailable", []
    rc, out, err = _run_cmd(
        [
            tmux_bin,
            "-u",
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{window_name}\t#{pane_id}\t#{pane_current_command}",
        ]
    )
    if rc != 0:
        if "no server running" in (err or "").lower():
            return "not_running", []
        return "error", []
    if not out.strip():
        return "ok", []
    allowed_extra = set(extra_sessions or ())
    sessions = []
    for row in out.splitlines():
        parts = row.split("\t")
        if len(parts) != 4:
            continue
        sess, win, pane_id, cmd = parts
        if (session_prefix or allowed_extra) and not (
            (session_prefix and sess.startswith(session_prefix)) or sess in allowed_extra
        ):
            continue
        # Capture visible pane only (no deep scrollback) so stale lines cannot mask live state.
        cap_rc, screen, _ = _run_cmd([tmux_bin, "-u", "capture-pane", "-p", "-t", pane_id])
        state, elapsed, milestone = classify_pane_screen(
            screen if cap_rc == 0 else "", vpn_domains=vpn_domains
        )
        sessions.append(
            {
                "session": sanitize_text(sess, max_len=48, vpn_domains=vpn_domains),
                "window": sanitize_text(win, max_len=32, vpn_domains=vpn_domains),
                "pane_id": sanitize_text(pane_id, max_len=16, vpn_domains=vpn_domains),
                "command": sanitize_text(cmd, max_len=32, vpn_domains=vpn_domains),
                "state": state,
                "elapsed": elapsed,
                "last_milestone": milestone,
            }
        )
    sessions.sort(key=lambda item: (item["session"], item["window"], item["pane_id"]))
    return "ok", sessions


def detect_vpn_likely_active(vpn_domains: tuple[str, ...] = ()) -> bool | None:
    """Best-effort non-sensitive check for non-Tailscale VPN tunnel presence on macOS."""
    rc_nc, out_nc, _ = _run_cmd(["scutil", "--nc", "list"], timeout=5)
    if rc_nc == 0:
        for line in out_nc.splitlines():
            if "(Connected)" in line and "Tailscale" not in line:
                return True
    rc, out, _ = _run_cmd(["scutil", "--dns"], timeout=5)
    if rc != 0:
        return None
    lower = out.lower()
    if "cisco" in lower:
        return True
    for domain in vpn_domains:
        token = (domain or "").strip().lower()
        if token and token in lower:
            return True
    return False


def collect_recent_reports(
    report_roots: list[str] | dict[str, str],
    limit: int | None = 12,
    vpn_domains: tuple[str, ...] = (),
) -> list[dict]:
    """Scan fleet-ops report directories and emit relative run markers only.

    Accepts either a list of root paths (`<root>/<claw>/<run>/` or flat
    `<root>/<run>/`) or a mapping `{explicit_claw_key: path}` so flat report
    roots bind cleanly to their canonical claw key without reading parent dirs.
    """
    deduped: dict[tuple[str, str], tuple[float, dict]] = {}
    markers = ("brief.md", "report.md", "summary.json", "canary.json")
    root_items: list[tuple[str | None, str]] = (
        [(k, v) for k, v in report_roots.items()]
        if isinstance(report_roots, dict)
        else [(None, r) for r in report_roots]
    )
    for explicit_claw, raw_root in root_items:
        root = Path(raw_root).expanduser()
        try:
            if not root.is_dir():
                continue
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if not child.is_dir():
                    continue
                candidates = []
                if any((child / m).is_file() for m in markers):
                    # Use explicit claw key if mapped, else root.name (never root.parent.name).
                    label = explicit_claw if explicit_claw else root.name
                    candidates.append((label, child.name, child))
                elif not explicit_claw:
                    for run_dir in child.iterdir():
                        if run_dir.is_dir() and any((run_dir / m).is_file() for m in markers):
                            candidates.append((child.name, run_dir.name, run_dir))
            except OSError:
                continue
            for claw_name, run_name, rdir in candidates:
                try:
                    mtimes = [(rdir / f).stat().st_mtime for f in markers if (rdir / f).is_file()]
                    latest = max(mtimes) if mtimes else rdir.stat().st_mtime
                    safe_claw = sanitize_text(claw_name, max_len=40, vpn_domains=vpn_domains)
                    safe_run = sanitize_text(run_name, max_len=48, vpn_domains=vpn_domains)
                    entry = {
                        "claw": safe_claw,
                        "run": safe_run,
                        "has_canary_json": (rdir / "canary.json").is_file(),
                        "has_report_md": (rdir / "report.md").is_file(),
                        "has_summary_json": (rdir / "summary.json").is_file(),
                        "updated_at_utc": datetime.fromtimestamp(latest, tz=timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                    key = (safe_claw, safe_run)
                    prev = deduped.get(key)
                    if prev is None or latest > prev[0]:
                        deduped[key] = (latest, entry)
                except OSError:
                    continue
    found = sorted(deduped.values(), key=lambda pair: pair[0], reverse=True)
    items = [item for _, item in found]
    return items[:limit] if limit is not None else items


def _select_bounded_reports(reports: list[dict], limit: int = 12) -> list[dict]:
    """Keep up to `limit` newest reports while prioritizing unmapped runs and each claw's latest run."""
    if len(reports) <= limit:
        return reports
    chosen_indices: list[int] = []
    chosen_set: set[int] = set()
    # 1. Preserve unmapped/hidden reports first so active claws cannot evict them.
    for idx, rep in enumerate(reports):
        if not rep.get("session_visible", True) and len(chosen_indices) < limit:
            chosen_indices.append(idx)
            chosen_set.add(idx)
    # 2. Preserve the newest report per claw.
    seen_claws: set[str] = {reports[i].get("claw", "") for i in chosen_indices}
    for idx, rep in enumerate(reports):
        cname = rep.get("claw", "")
        if idx not in chosen_set and cname not in seen_claws and len(chosen_indices) < limit:
            chosen_indices.append(idx)
            chosen_set.add(idx)
            seen_claws.add(cname)
    # 3. Fill remaining slots by recency.
    for idx in range(len(reports)):
        if idx not in chosen_set and len(chosen_indices) < limit:
            chosen_indices.append(idx)
            chosen_set.add(idx)
    chosen_indices.sort()
    return [reports[i] for i in chosen_indices]


def reconcile_reports_with_sessions(
    sessions: list[dict],
    recent_reports: list[dict],
    claw_sessions: dict[str, str] | None = None,
    vpn_domains: tuple[str, ...] = (),
) -> tuple[list[dict], list[dict], list[str], list[str]]:
    """Bind sessions and reports via explicit claw_sessions map and flag hidden/missing runs."""
    clean_map: dict[str, str] = {}
    for claw_key, sess_name in (claw_sessions or {}).items():
        ck = sanitize_text(str(claw_key), max_len=40, vpn_domains=vpn_domains)
        sn = sanitize_text(str(sess_name), max_len=48, vpn_domains=vpn_domains)
        if ck and sn:
            clean_map[ck] = sn
    session_to_claws: dict[str, list[str]] = {}
    for ck, sn in sorted(clean_map.items()):
        session_to_claws.setdefault(sn, []).append(ck)

    visible_by_session: dict[str, str] = {}
    annotated_sessions: list[dict] = []
    for sess in sessions:
        row = dict(sess)
        sname = row.get("session", "")
        wname = row.get("window", "")
        display = f"{sname}:{wname}" if wname else sname
        visible_by_session.setdefault(sname, display)
        mapped = session_to_claws.get(sname) or []
        raw_claw_label = mapped[0] if len(mapped) == 1 else (",".join(mapped) if mapped else None)
        row["claw"] = (
            sanitize_text(raw_claw_label, max_len=64, vpn_domains=vpn_domains)
            if raw_claw_label
            else None
        )
        annotated_sessions.append(row)

    missing_sessions = [
        f"{ck}->{sn}"
        for ck, sn in sorted(clean_map.items())
        if sn not in visible_by_session
    ]

    annotated_reports: list[dict] = []
    unmapped_reports: list[str] = []
    for rep in recent_reports:
        row = dict(rep)
        claw_name = row.get("claw", "")
        target_session = clean_map.get(claw_name)
        if not target_session and claw_name in visible_by_session:
            target_session = claw_name
        mapped_display = visible_by_session.get(target_session) if target_session else None
        row["mapped_session"] = mapped_display
        row["session_visible"] = mapped_display is not None
        if not row["session_visible"]:
            unmapped_reports.append(f"{claw_name}/{row.get('run', '')}")
        annotated_reports.append(row)

    return annotated_sessions, annotated_reports, unmapped_reports, missing_sessions


def collect_queue_counts(
    queue_dirs: dict[str, str],
    vpn_domains: tuple[str, ...] = (),
) -> dict[str, int]:
    """Count non-empty JSONL lines in regular files inside shared lead/VPN queues."""
    counts: dict[str, int] = {}
    for label, raw_dir in queue_dirs.items():
        safe_label = sanitize_text(str(label), max_len=40, vpn_domains=vpn_domains) or "queue"
        qdir = Path(raw_dir).expanduser()
        total = 0
        try:
            if qdir.is_dir():
                for path in qdir.glob("*.jsonl"):
                    try:
                        st = path.stat()
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        with path.open("r", encoding="utf-8", errors="replace") as fh:
                            total += sum(1 for ln in fh if ln.strip())
                    except OSError:
                        continue
        except OSError:
            pass
        counts[safe_label] = total
    return counts


def collect_heartbeat(
    host_label: str,
    session_prefix: str = "claw-",
    report_roots: list[str] | dict[str, str] | None = None,
    queue_dirs: dict[str, str] | None = None,
    vpn_domains: tuple[str, ...] = (),
    claw_sessions: dict[str, str] | None = None,
) -> dict:
    """Build the complete, allowlisted, sanitized heartbeat payload."""
    try:
        vfs = os.statvfs(str(Path.home()))
        disk_free_gib: float | None = round((vfs.f_bavail * vfs.f_frsize) / (1024**3), 2)
    except (AttributeError, OSError):
        disk_free_gib = None
    try:
        load_1m: float | None = round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        load_1m = None
    extra_sessions = {str(v) for v in (claw_sessions or {}).values() if isinstance(v, str) and v}
    tmux_status, raw_sessions = collect_tmux_sessions(
        session_prefix=session_prefix,
        vpn_domains=vpn_domains,
        extra_sessions=extra_sessions or None,
    )
    raw_reports = collect_recent_reports(
        report_roots if report_roots is not None else list(DEFAULT_REPORT_ROOTS),
        limit=None,
        vpn_domains=vpn_domains,
    )
    sessions, all_recent_reports, unmapped_reports, missing_sessions = reconcile_reports_with_sessions(
        raw_sessions,
        raw_reports,
        claw_sessions=claw_sessions,
        vpn_domains=vpn_domains,
    )
    recent_reports = _select_bounded_reports(all_recent_reports, limit=12)
    return {
        "schema_version": SCHEMA_VERSION,
        "host_label": sanitize_text(host_label, max_len=32, vpn_domains=vpn_domains),
        "collected_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "vpn_likely_active": detect_vpn_likely_active(vpn_domains=vpn_domains),
        "disk_free_gib": disk_free_gib,
        "load_avg_1m": load_1m,
        "tmux_status": tmux_status,
        "sessions": sessions,
        "recent_reports": recent_reports,
        "unmapped_reports": unmapped_reports,
        "hidden_report_count": len(unmapped_reports),
        "missing_sessions": missing_sessions,
        "queues": collect_queue_counts(
            queue_dirs if queue_dirs is not None else dict(DEFAULT_QUEUE_DIRS),
            vpn_domains=vpn_domains,
        ),
    }


def trim_log_file(log_path: Path, max_bytes: int = DEFAULT_MAX_LOG_BYTES) -> None:
    """Keep the LaunchAgent log bounded by retaining its trailing half when over max_bytes."""
    if max_bytes <= 0:
        return
    try:
        resolved = log_path.expanduser().resolve()
        if not resolved.is_file() or not stat.S_ISREG(resolved.stat().st_mode):
            return
        size = resolved.stat().st_size
        if size <= max_bytes:
            return
        keep = max(1024, max_bytes // 2)
        with resolved.open("rb") as fh:
            fh.seek(max(0, size - keep))
            tail = fh.read()
        nl = tail.find(b"\n")
        if nl != -1 and nl + 1 < len(tail):
            tail = tail[nl + 1 :]
        with resolved.open("wb") as fh:
            fh.write(tail)
        os.chmod(resolved, 0o600)
    except OSError:
        return


def _validate_config(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Heartbeat config must be a JSON object")
    for key in ("gist_id", "host_label", "filename", "session_prefix", "log_path"):
        if key in data and not isinstance(data[key], str):
            raise ValueError(f"Config field {key!r} must be a string")
    if "report_roots" in data:
        rr = data["report_roots"]
        valid_list = isinstance(rr, list) and all(isinstance(x, str) and x.strip() for x in rr)
        valid_dict = isinstance(rr, dict) and all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in rr.items()
        )
        if not (valid_list or valid_dict):
            raise ValueError(
                "Config field 'report_roots' must be a list of non-empty strings or a {claw: path} mapping"
            )
    if "claw_sessions" in data:
        cs = data["claw_sessions"]
        if not isinstance(cs, dict) or not all(
            isinstance(k, str) and k.strip() and k == k.strip()
            and isinstance(v, str) and TMUX_SESSION_RE.fullmatch(v)
            for k, v in cs.items()
        ):
            raise ValueError(
                "Config field 'claw_sessions' must map non-empty claw names to valid tmux session names"
            )
        if len(set(cs.values())) != len(cs):
            raise ValueError(
                "Config field 'claw_sessions' must map each claw to a distinct tmux session name"
            )
    if "vpn_domains" in data:
        vd = data["vpn_domains"]
        if not isinstance(vd, list) or not all(isinstance(x, str) and x.strip() for x in vd):
            raise ValueError("Config field 'vpn_domains' must be a list of non-empty strings")
    if "queue_dirs" in data:
        qd = data["queue_dirs"]
        if not isinstance(qd, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in qd.items()
        ):
            raise ValueError("Config field 'queue_dirs' must map non-empty strings to directory paths")
    if "interval_seconds" in data:
        iv = data["interval_seconds"]
        if isinstance(iv, bool) or not isinstance(iv, int) or iv < MIN_INTERVAL_SECONDS:
            raise ValueError(f"Config field 'interval_seconds' must be an integer >= {MIN_INTERVAL_SECONDS}")
    if "max_log_bytes" in data:
        ml = data["max_log_bytes"]
        if isinstance(ml, bool) or not isinstance(ml, int) or ml < 4096:
            raise ValueError("Config field 'max_log_bytes' must be an integer >= 4096")
    return data


def load_config(config_path: Path, check_permissions: bool = True) -> dict:
    expanded = config_path.expanduser()
    if not expanded.is_file():
        return {}
    if check_permissions and os.name == "posix":
        mode = stat.S_IMODE(expanded.stat().st_mode)
        if mode & 0o077:
            raise PermissionError(
                f"Config file permissions are too open ({oct(mode)}); run chmod 600 on the config file"
            )
    with expanded.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return _validate_config(data)


def publish_to_gist(
    gist_id: str,
    filename: str,
    payload: dict,
    vpn_domains: tuple[str, ...] = (),
) -> None:
    """Publish sanitized JSON payload to a secret GitHub Gist via stdin PATCH."""
    validate_gist_id(gist_id)
    validate_filename(filename, vpn_domains=vpn_domains)
    content = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    assert_payload_sanitized(content, vpn_domains=vpn_domains, forbidden_literals=(gist_id,))
    gh_bin = _find_binary("gh")
    if not gh_bin:
        raise RuntimeError("gh CLI binary not found in PATH or standard locations")
    body = json.dumps({"files": {filename: {"content": content}}})
    rc, _, err = _run_cmd(
        [gh_bin, "api", "-X", "PATCH", f"/gists/{gist_id}", "--input", "-"],
        timeout=30,
        stdin_text=body,
    )
    if rc != 0:
        safe_err = sanitize_text(err, max_len=200, vpn_domains=vpn_domains, redact_literals=(gist_id,))
        raise RuntimeError(f"gh api PATCH /gists failed (exit {rc}): {safe_err}")


def read_from_gist(gist_id: str, filename: str, vpn_domains: tuple[str, ...] = ()) -> dict:
    """Fetch the sanitized heartbeat JSON from the secret GitHub Gist."""
    validate_gist_id(gist_id)
    validate_filename(filename, vpn_domains=vpn_domains)
    gh_bin = _find_binary("gh")
    if not gh_bin:
        raise RuntimeError("gh CLI binary not found in PATH or standard locations")
    rc, out, err = _run_cmd([gh_bin, "api", f"/gists/{gist_id}"], timeout=30)
    if rc != 0:
        safe_err = sanitize_text(err, max_len=200, vpn_domains=vpn_domains, redact_literals=(gist_id,))
        raise RuntimeError(f"gh api GET /gists failed (exit {rc}): {safe_err}")
    gist = json.loads(out)
    files = gist.get("files") or {}
    entry = files.get(filename)
    if not entry:
        raise KeyError(f"File {filename!r} not found in gist")
    return json.loads(entry["content"])


def format_read_report(payload: dict) -> str:
    """Format a compact human-readable status summary from a heartbeat payload."""
    collected = payload.get("collected_at_utc")
    collected_str = collected if isinstance(collected, str) and collected else "unknown"
    age_note = ""
    if isinstance(collected, str) and collected:
        try:
            ts = datetime.fromisoformat(collected.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age_sec = int((datetime.now(timezone.utc) - ts).total_seconds())
            age_note = f" ({age_sec // 60}m {age_sec % 60}s ago)" if age_sec >= 0 else ""
        except (TypeError, ValueError):
            pass
    lines = [
        f"Host: {payload.get('host_label', 'unknown')} | Collected: {collected_str}{age_note}",
        f"VPN likely active: {payload.get('vpn_likely_active')} | "
        f"Free disk: {payload.get('disk_free_gib')} GiB | Load(1m): {payload.get('load_avg_1m')} | "
        f"tmux: {payload.get('tmux_status', 'unknown')}",
        "",
        "Sessions:",
    ]
    for sess in payload.get("sessions") or []:
        el = f" ({sess['elapsed']})" if sess.get("elapsed") else ""
        claw_tag = f", claw={sess['claw']}" if sess.get("claw") else ""
        ms = f" — {sess['last_milestone']}" if sess.get("last_milestone") else ""
        lines.append(
            f"  - {sess['session']}:{sess['window']} ({sess['pane_id']}, {sess['command']}{claw_tag}): "
            f"{sess['state']}{el}{ms}"
        )
    if not payload.get("sessions"):
        lines.append("  (none)")
    reports = payload.get("recent_reports") or []
    if reports:
        lines.append("")
        lines.append("Recent reports:")
        for rep in reports[:12]:
            flags = []
            if rep.get("has_canary_json"):
                flags.append("canary")
            if rep.get("has_report_md"):
                flags.append("report")
            if rep.get("has_summary_json"):
                flags.append("summary")
            flag_str = ",".join(flags) if flags else "brief-only"
            if "session_visible" in rep:
                sess_note = f" -> {rep['mapped_session']}" if rep.get("session_visible") else " -> UNMAPPED (no visible session)"
            else:
                sess_note = ""
            lines.append(f"  - {rep['claw']}/{rep['run']} [{flag_str}]{sess_note} @ {rep['updated_at_utc']}")
    unmapped = payload.get("unmapped_reports") or []
    if unmapped:
        lines.append("")
        lines.append(f"WARNING: {len(unmapped)} unmapped/hidden report(s) have no visible session: {', '.join(unmapped)}")
    missing = payload.get("missing_sessions") or []
    if missing:
        lines.append("")
        lines.append(f"WARNING: {len(missing)} configured claw session(s) not visible in tmux: {', '.join(missing)}")
    queues = payload.get("queues") or {}
    if queues:
        q_str = ", ".join(f"{k}={v}" for k, v in sorted(queues.items()))
        lines.append("")
        lines.append(f"Queues: {q_str}")
    return "\n".join(lines)


def _is_tmp_path(path: Path) -> bool:
    resolved = str(path.expanduser().resolve())
    return resolved == "/tmp" or resolved.startswith("/tmp/") or resolved == "/private/tmp" or resolved.startswith("/private/tmp/")


def build_launchagent_plist(
    script_path: Path,
    config_path: Path,
    log_path: Path,
    interval_seconds: int = 180,
) -> bytes:
    """Build macOS LaunchAgent plist bytes (absolute paths; refuses /tmp log paths)."""
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int) or interval_seconds < MIN_INTERVAL_SECONDS:
        raise ValueError(f"interval_seconds must be an integer >= {MIN_INTERVAL_SECONDS}")
    resolved_script = script_path.expanduser().resolve()
    resolved_config = config_path.expanduser().resolve()
    resolved_log = log_path.expanduser().resolve()
    if _is_tmp_path(resolved_log):
        raise ValueError("LaunchAgent log_path must not be under /tmp or /private/tmp")
    data = {
        "Label": "com.xmechbay.vpn-status-heartbeat",
        "ProgramArguments": [
            "/usr/bin/python3",
            str(resolved_script),
            "--config",
            str(resolved_config),
            "--publish",
        ],
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
        "StartInterval": interval_seconds,
        "RunAtLoad": True,
        "StandardOutPath": str(resolved_log),
        "StandardErrorPath": str(resolved_log),
    }
    return plistlib.dumps(data)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--gist-id", default="")
    parser.add_argument("--host-label", default="")
    parser.add_argument("--filename", default="")
    parser.add_argument("--session-prefix", default=None)
    parser.add_argument("--interval", type=int, default=None)
    parser.add_argument("--json", action="store_true", help="Output raw JSON with --read")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Print sanitized heartbeat JSON without publishing")
    mode.add_argument("--publish", action="store_true", help="Collect, sanitize, and publish to secret Gist")
    mode.add_argument("--read", action="store_true", help="Read latest heartbeat from secret Gist")
    mode.add_argument("--print-launchagent", action="store_true", help="Print LaunchAgent plist to stdout")
    mode.add_argument("--install-launchagent", action="store_true", help="Write LaunchAgent plist on this host")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = load_config(args.config)
    gist_id = (args.gist_id or cfg.get("gist_id") or "").strip()
    host_label = (args.host_label or cfg.get("host_label") or "host").strip()
    filename = (args.filename or cfg.get("filename") or f"{host_label}-status.json").strip()
    session_prefix = args.session_prefix if args.session_prefix is not None else cfg.get("session_prefix", "claw-")
    interval_seconds = args.interval if args.interval is not None else cfg.get("interval_seconds", 180)
    report_roots = cfg.get("report_roots")
    queue_dirs = cfg.get("queue_dirs")
    vpn_domains = tuple(cfg.get("vpn_domains") or ())
    claw_sessions = cfg.get("claw_sessions")

    if args.print_launchagent or args.install_launchagent:
        log_path = Path(cfg.get("log_path", str(DEFAULT_LOG_PATH))).expanduser()
        plist_bytes = build_launchagent_plist(
            script_path=Path(__file__),
            config_path=args.config,
            log_path=log_path,
            interval_seconds=interval_seconds,
        )
        if args.print_launchagent:
            sys.stdout.write(plist_bytes.decode("utf-8"))
            return 0
        resolved_log = log_path.resolve()
        resolved_log.parent.mkdir(parents=True, exist_ok=True)
        if not resolved_log.exists():
            resolved_log.touch(mode=0o600)
        os.chmod(resolved_log, 0o600)
        plist_path = DEFAULT_PLIST_PATH.expanduser()
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(plist_bytes)
        os.chmod(plist_path, 0o600)
        print(f"Wrote {plist_path} (interval={interval_seconds}s)")
        return 0

    if args.read:
        if not gist_id:
            raise SystemExit("ERROR: --gist-id or config gist_id is required for --read")
        payload = read_from_gist(gist_id, filename, vpn_domains=vpn_domains)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(format_read_report(payload))
        return 0

    payload = collect_heartbeat(
        host_label=host_label,
        session_prefix=session_prefix,
        report_roots=report_roots,
        queue_dirs=queue_dirs,
        vpn_domains=vpn_domains,
        claw_sessions=claw_sessions,
    )
    serialized = json.dumps(payload, indent=2) + "\n"
    assert_payload_sanitized(
        serialized,
        vpn_domains=vpn_domains,
        forbidden_literals=(gist_id,) if gist_id else (),
    )

    if args.dry_run:
        sys.stdout.write(serialized)
        return 0

    if not gist_id:
        raise SystemExit("ERROR: --gist-id or config gist_id is required for --publish")
    log_path = Path(cfg.get("log_path", str(DEFAULT_LOG_PATH))).expanduser()
    max_log_bytes = cfg.get("max_log_bytes", DEFAULT_MAX_LOG_BYTES)
    trim_log_file(log_path, max_bytes=max_log_bytes)
    publish_to_gist(gist_id, filename, payload, vpn_domains=vpn_domains)
    print(
        f"Published sanitized heartbeat for {payload['host_label']} "
        f"({len(payload['sessions'])} sessions) at {payload['collected_at_utc']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
