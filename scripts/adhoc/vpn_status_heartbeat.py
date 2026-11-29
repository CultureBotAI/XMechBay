#!/usr/bin/env python3
"""Outbound-only sanitized metadata heartbeat for VPN-isolated fleet hosts.

Purpose:
    Collect strictly sanitized, metadata-only tmux claw session status, host
    resource headroom, and recent fleet-ops report markers on a host behind a
    full-tunnel VPN, and publish them over standard outbound HTTPS to a secret
    GitHub Gist (via `gh api PATCH /gists/<id>`) so an orchestrator host can
    read live status (`--read`) without inbound SSH or VPN policy changes.

Inputs:
    - Local read-only tmux state (`tmux -u list-panes` / `capture-pane` for
      sessions matching `--session-prefix`, default `claw-`).
    - Local disk/load/VPN-indicator checks (`os.statvfs`, `os.getloadavg`,
      `scutil --dns` search-domain count).
    - Relative report directory markers (`canary.json`, `report.md`,
      `summary.json`) and line counts of lead/VPN queues (no file contents).
    - Config file (`~/.config/xmechbay-heartbeat.json`, mode 0600) or CLI flags
      supplying `gist_id`, `host_label`, and `filename`.

Outputs:
    - `--dry-run`: prints sanitized JSON payload to stdout (zero network/writes).
    - `--publish`: PATCHes the secret GitHub Gist via stdin (zero temp files).
    - `--read`: fetches the Gist via `gh api /gists/<id>` and prints a table or JSON.
    - `--print-launchagent` / `--install-launchagent`: emits or installs a user
      macOS LaunchAgent (`StartInterval: 180`) logging under `~/agent-work/`.

Provenance:
    Created 2026-11-28 for XMechBay VPN-isolated host observability.
    Zero personal hostnames, usernames, local paths, emails, or tokens are
    emitted in the published JSON payload.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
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

CREDENTIAL_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"password|bearer|token)\s*[:=]\s*['\"]?[A-Za-z0-9_+/=.-]{8,}['\"]?"
)
EMAIL_OR_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:@[A-Za-z0-9_-]+|[A-Za-z0-9_][\w.+-]*@(?:[\w-]+\.)+[A-Za-z]{2,})"
)
UNIX_PATH_RE = re.compile(
    r"(?i)(?:~[A-Za-z0-9_.-]*/|/(?:Users|home|Volumes|private/var|private/tmp|var/folders|tmp)/)"
    r"[^\s)\]>\"'`,;]+"
)
WIN_PATH_RE = re.compile(r"(?i)\b[A-Z]:[\\/][^\s)\]>\"'`,;]+")
HOST_RE = re.compile(
    r"(?i)\b[A-Za-z0-9][A-Za-z0-9.-]*\.(?:local|ts\.net)\b"
)
PRIVATE_IP_RE = re.compile(
    r"(?<!\d)(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})(?!\d)"
)
WORKING_RE = re.compile(r"Working\s*\(([^)•]+)")
WORKED_RE = re.compile(r"Worked for\s+([^•\n]+)")
PROMPT_PATTERNS = (
    ("APPROVAL", re.compile(r"(?i)would you like to run|approve\?|allow once|yes,\s*proceed")),
    ("QUESTION", re.compile(r"(?i)press enter to submit|select an option")),
    ("TRUST-PROMPT", re.compile(r"(?i)do you trust the contents of this directory")),
    ("UPDATE-PROMPT", re.compile(r"(?i)update available|skip until next version")),
    ("SIGN-IN", re.compile(r"(?i)sign in to|please log in|authentication required")),
)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def sanitize_text(text: str, max_len: int = 120) -> str:
    """Scrub tokens, emails, mentions, local paths, hostnames, and private IPs."""
    cleaned = ANSI_RE.sub("", text or "")
    for pattern, repl in (
        (PRIVATE_KEY_RE, "[REDACTED_KEY]"),
        (CREDENTIAL_TOKEN_RE, "[REDACTED_TOKEN]"),
        (SECRET_ASSIGN_RE, r"\1=[REDACTED]"),
        (EMAIL_OR_MENTION_RE, "[REDACTED_ID]"),
        (UNIX_PATH_RE, "[PATH]"),
        (WIN_PATH_RE, "[PATH]"),
        (HOST_RE, "[HOST]"),
        (PRIVATE_IP_RE, "[IP]"),
    ):
        cleaned = pattern.sub(repl, cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def assert_payload_sanitized(payload_json: str) -> None:
    """Fail closed if any sensitive pattern remains anywhere in serialized JSON."""
    checks = (
        ("private_key", PRIVATE_KEY_RE),
        ("credential_token", CREDENTIAL_TOKEN_RE),
        ("unix_local_path", UNIX_PATH_RE),
        ("local_or_ts_hostname", HOST_RE),
        ("private_ip", PRIVATE_IP_RE),
        ("email_or_mention", EMAIL_OR_MENTION_RE),
    )
    for name, regex in checks:
        if regex.search(payload_json):
            raise ValueError(f"Refusing to publish unsanitized payload (matched {name})")


def classify_pane_screen(screen: str) -> tuple[str, str | None, str]:
    """Classify a captured tmux pane tail into (state, elapsed, sanitized_milestone)."""
    lines = [ANSI_RE.sub("", line).rstrip() for line in (screen or "").splitlines()]
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    tail_text = "\n".join(non_empty[-20:])

    for label, pattern in PROMPT_PATTERNS:
        if pattern.search(tail_text):
            return label, None, sanitize_text(non_empty[-1] if non_empty else label)

    working_match = None
    for ln in reversed(non_empty):
        m = WORKING_RE.search(ln)
        if m:
            working_match = m
            break
    if working_match:
        elapsed = sanitize_text(working_match.group(1), max_len=32)
        milestone = _pick_milestone(non_empty)
        return "Working", elapsed, milestone

    worked_match = None
    for ln in reversed(non_empty):
        m = WORKED_RE.search(ln)
        if m:
            worked_match = m
            break

    has_idle_prompt = any("Ask Codex to do anything" in ln for ln in non_empty[-8:])
    if has_idle_prompt:
        elapsed = sanitize_text(worked_match.group(1), max_len=32) if worked_match else None
        milestone = _pick_milestone(non_empty)
        return "Idle", elapsed, milestone

    return "Unknown", None, _pick_milestone(non_empty)


def _pick_milestone(non_empty_lines: list[str]) -> str:
    """Extract the most informative recent bullet/status line and sanitize it."""
    skip_markers = (
        "Ask Codex to do anything",
        "for agents",
        "for shortcuts",
        "Tip:",
        "Working (",
        "Worked for ",
        "GPT-",
    )
    for ln in reversed(non_empty_lines):
        if any(marker in ln for marker in skip_markers):
            continue
        if ln.startswith(("•", "›", "✓", "PR #", "Opened", "Completed", "Stopped")):
            return sanitize_text(ln.lstrip("•› ").strip(), max_len=120)
    for ln in reversed(non_empty_lines):
        if not any(marker in ln for marker in skip_markers):
            return sanitize_text(ln, max_len=120)
    return ""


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


def collect_tmux_sessions(session_prefix: str = "claw-") -> list[dict]:
    """Read local tmux panes matching session_prefix without exposing local paths."""
    rc, out, _ = _run_cmd(
        [
            "tmux",
            "-u",
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{window_name}\t#{pane_id}\t#{pane_current_command}",
        ]
    )
    if rc != 0 or not out.strip():
        return []
    sessions = []
    for row in out.splitlines():
        parts = row.split("\t")
        if len(parts) != 4:
            continue
        sess, win, pane_id, cmd = parts
        if session_prefix and not sess.startswith(session_prefix):
            continue
        cap_rc, screen, _ = _run_cmd(["tmux", "-u", "capture-pane", "-p", "-t", pane_id, "-S", "-25"])
        state, elapsed, milestone = classify_pane_screen(screen if cap_rc == 0 else "")
        sessions.append(
            {
                "session": sanitize_text(sess, max_len=48),
                "window": sanitize_text(win, max_len=32),
                "pane_id": sanitize_text(pane_id, max_len=16),
                "command": sanitize_text(cmd, max_len=32),
                "state": state,
                "elapsed": elapsed,
                "last_milestone": milestone,
            }
        )
    sessions.sort(key=lambda item: (item["session"], item["window"], item["pane_id"]))
    return sessions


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


def collect_recent_reports(report_roots: list[str], limit: int = 12) -> list[dict]:
    """Scan fleet-ops report directories and emit relative run markers only."""
    found: list[tuple[float, dict]] = []
    for raw_root in report_roots:
        root = Path(raw_root).expanduser()
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if not child.is_dir():
                continue
            # Support either <root>/<claw>/<run>/ or <root>/<run>/
            candidates = []
            if any((child / marker).exists() for marker in ("brief.md", "report.md", "summary.json", "canary.json")):
                candidates.append((root.parent.name, child.name, child))
            else:
                for run_dir in child.iterdir():
                    if run_dir.is_dir() and any(
                        (run_dir / marker).exists()
                        for marker in ("brief.md", "report.md", "summary.json", "canary.json")
                    ):
                        candidates.append((child.name, run_dir.name, run_dir))
            for claw_name, run_name, rdir in candidates:
                mtimes = [
                    (rdir / f).stat().st_mtime
                    for f in ("brief.md", "canary.json", "report.md", "summary.json")
                    if (rdir / f).exists()
                ]
                latest = max(mtimes) if mtimes else rdir.stat().st_mtime
                found.append(
                    (
                        latest,
                        {
                            "claw": sanitize_text(claw_name, max_len=40),
                            "run": sanitize_text(run_name, max_len=48),
                            "has_canary_json": (rdir / "canary.json").is_file(),
                            "has_report_md": (rdir / "report.md").is_file(),
                            "has_summary_json": (rdir / "summary.json").is_file(),
                            "updated_at_utc": datetime.fromtimestamp(latest, tz=timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            ),
                        },
                    )
                )
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in found[:limit]]


def collect_queue_counts(queue_dirs: dict[str, str]) -> dict[str, int]:
    """Count non-empty JSONL lines in shared lead/VPN queues without reading text."""
    counts: dict[str, int] = {}
    for label, raw_dir in queue_dirs.items():
        qdir = Path(raw_dir).expanduser()
        total = 0
        if qdir.is_dir():
            for path in qdir.glob("*.jsonl"):
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as fh:
                        total += sum(1 for ln in fh if ln.strip())
                except OSError:
                    continue
        counts[label] = total
    return counts


def collect_heartbeat(
    host_label: str,
    session_prefix: str = "claw-",
    report_roots: list[str] | None = None,
    queue_dirs: dict[str, str] | None = None,
    vpn_domains: tuple[str, ...] = (),
) -> dict:
    """Build the complete, allowlisted, sanitized heartbeat payload."""
    vfs = os.statvfs("/")
    disk_free_gib = round((vfs.f_bavail * vfs.f_frsize) / (1024**3), 2)
    try:
        load_1m = round(os.getloadavg()[0], 2)
    except OSError:
        load_1m = None
    payload = {
        "schema_version": SCHEMA_VERSION,
        "host_label": sanitize_text(host_label, max_len=32),
        "collected_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "vpn_likely_active": detect_vpn_likely_active(vpn_domains=vpn_domains),
        "disk_free_gib": disk_free_gib,
        "load_avg_1m": load_1m,
        "sessions": collect_tmux_sessions(session_prefix=session_prefix),
        "recent_reports": collect_recent_reports(
            report_roots if report_roots is not None else list(DEFAULT_REPORT_ROOTS)
        ),
        "queues": collect_queue_counts(
            queue_dirs if queue_dirs is not None else dict(DEFAULT_QUEUE_DIRS)
        ),
    }
    return payload


def load_config(config_path: Path) -> dict:
    expanded = config_path.expanduser()
    if not expanded.is_file():
        return {}
    with expanded.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("Heartbeat config must be a JSON object")
    return data


def publish_to_gist(gist_id: str, filename: str, payload: dict) -> None:
    """Publish sanitized JSON payload to a secret GitHub Gist via stdin PATCH."""
    if not re.fullmatch(r"[0-9a-f]{20,64}", gist_id):
        raise ValueError("Invalid GitHub Gist ID format")
    content = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    assert_payload_sanitized(content)
    gh_bin = shutil.which("gh") or "/opt/homebrew/bin/gh"
    if not Path(gh_bin).exists():
        gh_bin = "/usr/local/bin/gh"
    body = json.dumps({"files": {filename: {"content": content}}})
    rc, _, err = _run_cmd(
        [gh_bin, "api", "-X", "PATCH", f"/gists/{gist_id}", "--input", "-"],
        timeout=30,
        stdin_text=body,
    )
    if rc != 0:
        raise RuntimeError(f"gh api PATCH /gists failed (exit {rc}): {sanitize_text(err, max_len=200)}")


def read_from_gist(gist_id: str, filename: str) -> dict:
    """Fetch the sanitized heartbeat JSON from the secret GitHub Gist."""
    if not re.fullmatch(r"[0-9a-f]{20,64}", gist_id):
        raise ValueError("Invalid GitHub Gist ID format")
    gh_bin = shutil.which("gh") or "/opt/homebrew/bin/gh"
    if not Path(gh_bin).exists():
        gh_bin = "/usr/local/bin/gh"
    rc, out, err = _run_cmd([gh_bin, "api", f"/gists/{gist_id}"], timeout=30)
    if rc != 0:
        raise RuntimeError(f"gh api GET /gists failed (exit {rc}): {sanitize_text(err, max_len=200)}")
    gist = json.loads(out)
    files = gist.get("files") or {}
    entry = files.get(filename)
    if not entry:
        raise KeyError(f"File {filename!r} not found in gist")
    return json.loads(entry["content"])


def format_read_report(payload: dict) -> str:
    """Format a compact human-readable status summary from a heartbeat payload."""
    collected = payload.get("collected_at_utc", "unknown")
    age_note = ""
    try:
        ts = datetime.fromisoformat(collected.replace("Z", "+00:00"))
        age_sec = int((datetime.now(timezone.utc) - ts).total_seconds())
        age_note = f" ({age_sec // 60}m {age_sec % 60}s ago)" if age_sec >= 0 else ""
    except ValueError:
        pass
    lines = [
        f"Host: {payload.get('host_label', 'unknown')} | Collected: {collected}{age_note}",
        f"VPN likely active: {payload.get('vpn_likely_active')} | "
        f"Free disk: {payload.get('disk_free_gib')} GiB | Load(1m): {payload.get('load_avg_1m')}",
        "",
        "Sessions:",
    ]
    for sess in payload.get("sessions") or []:
        el = f" ({sess['elapsed']})" if sess.get("elapsed") else ""
        ms = f" — {sess['last_milestone']}" if sess.get("last_milestone") else ""
        lines.append(
            f"  - {sess['session']}:{sess['window']} ({sess['pane_id']}, {sess['command']}): "
            f"{sess['state']}{el}{ms}"
        )
    if not payload.get("sessions"):
        lines.append("  (none)")
    reports = payload.get("recent_reports") or []
    if reports:
        lines.append("")
        lines.append("Recent reports:")
        for rep in reports[:8]:
            flags = []
            if rep.get("has_canary_json"):
                flags.append("canary")
            if rep.get("has_report_md"):
                flags.append("report")
            if rep.get("has_summary_json"):
                flags.append("summary")
            flag_str = ",".join(flags) if flags else "brief-only"
            lines.append(f"  - {rep['claw']}/{rep['run']} [{flag_str}] @ {rep['updated_at_utc']}")
    queues = payload.get("queues") or {}
    if queues:
        q_str = ", ".join(f"{k}={v}" for k, v in sorted(queues.items()))
        lines.append("")
        lines.append(f"Queues: {q_str}")
    return "\n".join(lines)


def build_launchagent_plist(
    script_path: Path,
    config_path: Path,
    log_path: Path,
    interval_seconds: int = 180,
) -> bytes:
    """Build macOS LaunchAgent plist bytes (logs under ~/agent-work/, never /tmp)."""
    data = {
        "Label": "com.xmechbay.vpn-status-heartbeat",
        "ProgramArguments": [
            "/usr/bin/python3",
            str(script_path.expanduser().resolve()),
            "--config",
            str(config_path.expanduser()),
            "--publish",
        ],
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
        "StartInterval": int(interval_seconds),
        "RunAtLoad": True,
        "StandardOutPath": str(log_path.expanduser()),
        "StandardErrorPath": str(log_path.expanduser()),
    }
    return plistlib.dumps(data)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--gist-id", default="")
    parser.add_argument("--host-label", default="")
    parser.add_argument("--filename", default="")
    parser.add_argument("--session-prefix", default="claw-")
    parser.add_argument("--interval", type=int, default=180)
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
    session_prefix = cfg.get("session_prefix", args.session_prefix)
    report_roots = cfg.get("report_roots")
    queue_dirs = cfg.get("queue_dirs")
    vpn_domains = tuple(cfg.get("vpn_domains") or ())

    if args.print_launchagent or args.install_launchagent:
        log_path = Path(cfg.get("log_path", str(DEFAULT_LOG_PATH))).expanduser()
        plist_bytes = build_launchagent_plist(
            script_path=Path(__file__),
            config_path=args.config,
            log_path=log_path,
            interval_seconds=args.interval,
        )
        if args.print_launchagent:
            sys.stdout.write(plist_bytes.decode("utf-8"))
            return 0
        log_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path = DEFAULT_PLIST_PATH.expanduser()
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(plist_bytes)
        os.chmod(plist_path, 0o600)
        print(f"Wrote {plist_path} (interval={args.interval}s)")
        return 0

    if args.read:
        if not gist_id:
            raise SystemExit("ERROR: --gist-id or config gist_id is required for --read")
        payload = read_from_gist(gist_id, filename)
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
    )
    serialized = json.dumps(payload, indent=2) + "\n"
    assert_payload_sanitized(serialized)

    if args.dry_run:
        sys.stdout.write(serialized)
        return 0

    if not gist_id:
        raise SystemExit("ERROR: --gist-id or config gist_id is required for --publish")
    publish_to_gist(gist_id, filename, payload)
    print(f"Published sanitized heartbeat for {host_label} ({len(payload['sessions'])} sessions) at {payload['collected_at_utc']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
