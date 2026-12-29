#!/usr/bin/env python3
"""Collect read-only local account usage, limit, and reset metadata for CLI agents.

Purpose: top-of-dashboard account usage strip for Claude Code, Antigravity (agy),
and Codex CLI profiles; 2026-12-29.
Inputs: explicit usage_accounts config entries or local profile discovery.
Outputs: sanitized, normalized account usage dicts without credentials, tokens,
emails, or account UUIDs.
No model calls, session input, keychain reads, or credential extraction.
Python 3.9+ standard library only.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fleet_view import duration, private_text

USAGE_PROVIDERS = ("claude", "agy", "codex")
CODEX_MODES = ("auto", "rpc", "rollout")
ACCOUNT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
SAFE_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}$")
MAX_USAGE_BYTES = 16 * 1024 * 1024
MAX_CLI_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_ROLLOUT_TAIL_BYTES = 512 * 1024
MAX_ROLLOUT_FILES = 24
MAX_ROLLOUT_DAY_DIRS = 14
DEFAULT_TIMEOUT_SECONDS = 8.0
AGING_AFTER_SECONDS = 300
STALE_AFTER_SECONDS = 3600
ISO_UTC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(?:([Zz])|([+-]\d{2}):?(\d{2}))$"
)


def _now_utc(now=None):
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def parse_iso_utc(value):
    """Parse ISO-8601/RFC3339 timestamps (including nanosecond/1-digit fractions & compact offsets) on Python 3.9+."""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    text = value.strip()
    match = ISO_UTC_RE.fullmatch(text)
    if match:
        date_part, time_part, frac_digits, z_flag, tz_h, tz_m = match.groups()
        frac = ("." + frac_digits[:6].ljust(6, "0")) if frac_digits else ""
        tz = "+00:00" if z_flag else (tz_h + ":" + tz_m)
        normalized = date_part + "T" + time_part + frac + tz
        try:
            return datetime.fromisoformat(normalized).astimezone(timezone.utc)
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


_parse_iso_utc = parse_iso_utc


def _parse_epoch_utc(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        return None
    sec = float(value)
    if sec > 1e11:  # milliseconds -> seconds
        sec /= 1000.0
    if not 946684800 <= sec <= 4102444800:  # 2000-01-01 .. 2100-01-01
        return None
    try:
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _finite_number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return float(value)


def _clean_error_code(code, fallback="usage_unavailable"):
    text = str(code or "").strip().lower()
    return text if SAFE_ERROR_CODE.fullmatch(text) else fallback


def _clean_text(value, limit=80):
    if not isinstance(value, str):
        return None
    cleaned = private_text(value, limit)
    return cleaned or None


def format_countdown(seconds):
    if type(seconds) not in (int, float) or not math.isfinite(seconds):
        return None
    total = int(seconds)
    if total <= 0:
        return "reset elapsed"
    if total < 60:
        return "<1m"
    minutes = total // 60
    if minutes < 60:
        return str(minutes) + "m"
    hours, rem_m = divmod(minutes, 60)
    if hours < 24:
        return str(hours) + "h" + ((" " + str(rem_m) + "m") if rem_m else "")
    days, rem_h = divmod(hours, 24)
    return str(days) + "d" + ((" " + str(rem_h) + "h") if rem_h else "")


def format_window_span(minutes):
    if type(minutes) not in (int, float) or not math.isfinite(minutes) or minutes <= 0:
        return None
    mins = int(round(minutes))
    if mins == 300:
        return "5h"
    if mins == 1440:
        return "24h"
    if mins == 10080:
        return "7d"
    if mins < 60:
        return str(mins) + "m"
    if mins % 1440 == 0:
        return str(mins // 1440) + "d"
    if mins % 60 == 0:
        return str(mins // 60) + "h"
    return str(mins // 60) + "h" + str(mins % 60) + "m"


def _round_pct(value):
    num = _finite_number(value)
    if num is None:
        return None
    clamped = max(0.0, min(100.0, num))
    rounded = round(clamped, 1)
    if rounded == int(rounded):
        return float(int(rounded))
    return rounded


def _window_tone(used_pct, reset_elapsed=False, disabled=False, at_limit=False):
    if disabled or reset_elapsed:
        return "slate"
    if at_limit:
        return "red"
    if used_pct is None:
        return "slate"
    if used_pct >= 100.0:
        return "red"
    if used_pct >= 85.0:
        return "orange"
    if used_pct >= 60.0:
        return "yellow"
    return "green"


def _build_window(
    window_id,
    label,
    kind="other",
    used_pct=None,
    remaining_pct=None,
    window_minutes=None,
    reset_dt=None,
    now=None,
    at_limit=False,
    disabled=False,
):
    ref_now = _now_utc(now)
    u_pct = _round_pct(used_pct)
    r_pct = _round_pct(remaining_pct)
    if u_pct is None and r_pct is not None:
        u_pct = _round_pct(100.0 - r_pct)
    elif r_pct is None and u_pct is not None:
        r_pct = _round_pct(100.0 - u_pct)

    resets_at_iso = None
    resets_in_seconds = None
    resets_in_text = None
    reset_elapsed = False
    if isinstance(reset_dt, datetime):
        reset_utc = reset_dt.astimezone(timezone.utc) if reset_dt.tzinfo else reset_dt.replace(tzinfo=timezone.utc)
        resets_at_iso = reset_utc.isoformat()
        delta_s = int((reset_utc - ref_now).total_seconds())
        if delta_s <= 0:
            reset_elapsed = True
            resets_in_seconds = 0
            resets_in_text = "reset elapsed"
        else:
            resets_in_seconds = delta_s
            resets_in_text = format_countdown(delta_s)

    eff_at_limit = bool((at_limit or (u_pct is not None and u_pct >= 100.0)) and not reset_elapsed and not disabled)
    tone = _window_tone(u_pct, reset_elapsed=reset_elapsed, disabled=disabled, at_limit=eff_at_limit)

    win_mins = None
    if type(window_minutes) in (int, float) and math.isfinite(window_minutes) and window_minutes > 0:
        win_mins = int(round(window_minutes))

    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(window_id or "window")).strip("-")[:48] or "window"
    safe_label = _clean_text(str(label or safe_id), 64) or safe_id
    return {
        "id": safe_id,
        "label": safe_label,
        "kind": kind if kind in {"session", "weekly", "weekly_scoped", "bucket", "other"} else "other",
        "used_pct": u_pct,
        "remaining_pct": r_pct,
        "window_minutes": win_mins,
        "resets_at": resets_at_iso,
        "resets_in_seconds": resets_in_seconds,
        "resets_in_text": resets_in_text,
        "reset_elapsed": reset_elapsed,
        "at_limit": eff_at_limit,
        "disabled": bool(disabled),
        "tone": tone,
    }


def _freshness_for_age(age_seconds, is_live=False):
    if is_live:
        return "live"
    if type(age_seconds) not in (int, float) or not math.isfinite(age_seconds) or age_seconds < 0:
        return "unknown"
    if age_seconds < AGING_AFTER_SECONDS:
        return "fresh"
    if age_seconds < STALE_AFTER_SECONDS:
        return "aging"
    return "stale"


def _compute_card_status(windows, credits, freshness, explicit_at_limit=False, explicit_status=None):
    if explicit_status in {"unavailable", "error"}:
        return explicit_status, ("Unavailable" if explicit_status == "unavailable" else "Error"), "slate"

    active_windows = [w for w in windows if not w.get("disabled") and not w.get("reset_elapsed")]
    any_at_limit = explicit_at_limit or any(w.get("at_limit") for w in active_windows)
    # Only escalate credit/spend exhaustion to card-level At Limit when no active
    # subscription windows have headroom (and not when every cached window has elapsed).
    if isinstance(credits, dict) and credits.get("limit_reached") is True and not windows:
        any_at_limit = True
    if any_at_limit:
        return "at_limit", "At Limit", "red"

    if active_windows:
        max_used = max((w["used_pct"] for w in active_windows if w.get("used_pct") is not None), default=None)
        if max_used is not None:
            if max_used >= 85.0:
                return "near_limit", "Near Limit", "orange"
            if max_used >= 60.0:
                return "ok", "Moderate", "yellow"
            if freshness == "stale":
                return "stale", "Stale", "slate"
            return "ok", "OK", "green"

    if isinstance(credits, dict) and credits.get("unlimited") is True:
        return "unlimited", "Unlimited", "teal"

    if windows and all(w.get("reset_elapsed") for w in windows):
        return "stale", "Reset Elapsed", "slate"

    if freshness == "stale":
        return "stale", "Stale", "slate"
    return "ok", "OK", "green"


def validate_usage_accounts(accounts):
    """Validate optional usage_accounts configuration list from fleet-status.json."""
    if not isinstance(accounts, list) or len(accounts) > 16:
        raise ValueError("configuration_usage_accounts_invalid")
    seen = set()
    for item in accounts:
        if not isinstance(item, dict):
            raise ValueError("configuration_usage_accounts_invalid")
        acc_id = item.get("id")
        if not isinstance(acc_id, str) or not ACCOUNT_ID.fullmatch(acc_id) or acc_id in seen:
            raise ValueError("configuration_usage_account_id_invalid")
        seen.add(acc_id)
        provider = item.get("provider")
        if provider not in USAGE_PROVIDERS:
            raise ValueError("configuration_usage_provider_invalid")
        label = item.get("label", acc_id)
        if not isinstance(label, str) or not 0 < len(label) <= 64 or any(ord(c) < 32 for c in label):
            raise ValueError("configuration_usage_label_invalid")
        if "enabled" in item and type(item["enabled"]) is not bool:
            raise ValueError("configuration_usage_accounts_invalid")
        for field in ("config_file", "config_dir", "codex_home", "binary"):
            if field in item:
                val = item[field]
                if not isinstance(val, str) or not val.strip() or len(val) > 2048 or any(ord(c) < 32 for c in val):
                    raise ValueError("configuration_usage_path_invalid")
        binary = item.get("binary")
        if binary is not None and not (binary.startswith("/") or binary.startswith("~/")):
            raise ValueError("configuration_usage_binary_requires_path")
        if "mode" in item:
            mode = item["mode"]
            if provider != "codex" or mode not in CODEX_MODES:
                raise ValueError("configuration_usage_mode_invalid")
        if "timeout_seconds" in item:
            timeout = item["timeout_seconds"]
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1.0 <= float(timeout) <= 30.0:
                raise ValueError("configuration_usage_timeout_invalid")


def _is_executable_file(path_str):
    try:
        return bool(path_str) and os.path.isfile(path_str) and os.access(path_str, os.X_OK)
    except OSError:
        return False


def _find_agy_bin(explicit=None, home=None):
    if explicit:
        expanded = str(Path(explicit).expanduser())
        return expanded if _is_executable_file(expanded) else None
    home_dir = Path(home) if home is not None else Path.home()
    for candidate in (
        shutil.which("agy"),
        str(home_dir / ".local/bin/agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ):
        if candidate and _is_executable_file(candidate):
            return candidate
    return None


def _version_sort_key(name):
    parts = [int(tok) for tok in re.findall(r"\d+", name)]
    return tuple(parts) if parts else (0,)


def _find_codex_bin(explicit=None, home=None):
    if explicit:
        expanded = str(Path(explicit).expanduser())
        return expanded if _is_executable_file(expanded) else None
    home_dir = Path(home) if home is not None else Path.home()
    candidates = [
        shutil.which("codex"),
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
        str(home_dir / ".local/bin/codex"),
    ]
    nvm_versions = home_dir / ".nvm/versions/node"
    try:
        if nvm_versions.is_dir():
            dirs = sorted(nvm_versions.iterdir(), key=lambda p: _version_sort_key(p.name), reverse=True)
            for node_dir in dirs[:12]:
                candidates.append(str(node_dir / "bin/codex"))
    except OSError:
        pass
    for candidate in candidates:
        if candidate and _is_executable_file(candidate):
            return candidate
    return None


def default_usage_accounts(home=None):
    """Discover standard local CLI profiles when usage_accounts is omitted from config."""
    home_dir = Path(home).expanduser() if home is not None else Path.home()
    specs = []
    if (home_dir / ".claude-work").is_dir():
        specs.append({
            "id": "claude-work",
            "label": "claude-work",
            "provider": "claude",
            "config_dir": str(home_dir / ".claude-work"),
        })
    if (home_dir / ".claude.json").is_file() or (home_dir / ".claude").is_dir():
        specs.append({
            "id": "claude-personal",
            "label": "claude-personal",
            "provider": "claude",
            "config_file": str(home_dir / ".claude.json"),
            "config_dir": str(home_dir / ".claude"),
        })
    if _find_agy_bin(home=home_dir):
        specs.append({
            "id": "agy-work",
            "label": "agy-work",
            "provider": "agy",
        })
    if (home_dir / ".codex").is_dir() or _find_codex_bin(home=home_dir):
        specs.append({
            "id": "codex-work",
            "label": "codex-work",
            "provider": "codex",
            "codex_home": str(home_dir / ".codex"),
        })
    return specs


def _read_bounded_json(path, max_bytes=MAX_USAGE_BYTES):
    target = Path(path).expanduser()
    with target.open("rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("usage_file_too_large")
    return json.loads(data.decode("utf-8"))


# ---------------------------------------------------------------------------
# Claude Code local cache parser (strictly cachedUsageUtilization, zero secrets)
# ---------------------------------------------------------------------------

def _claude_limit_sort_key(window):
    order = {"session": 0, "weekly": 1, "weekly_scoped": 2, "bucket": 3, "other": 4}
    return (order.get(window.get("kind"), 9), window.get("label", "").lower())


def parse_claude_usage_payload(raw_config, account_id="claude", label="claude", now=None):
    """Extract sanitized usage/limits/reset metadata from a Claude profile JSON object."""
    ref_now = _now_utc(now)
    safe_label = _clean_text(label, 64) or account_id
    if not isinstance(raw_config, dict):
        return _unavailable_card(account_id, safe_label, "claude", "claude_profile_invalid", "Profile JSON is not an object")

    snapshot = raw_config.get("cachedUsageUtilization")
    if not isinstance(snapshot, dict):
        return _unavailable_card(
            account_id,
            safe_label,
            "claude",
            "claude_usage_cache_absent",
            "No cachedUsageUtilization in profile JSON (run /usage in a Claude session to populate)",
            source="local_cache",
        )

    # Verify cache belongs to active account strictly in memory; never emit accountUuid.
    oauth = raw_config.get("oauthAccount")
    active_uuid = oauth.get("accountUuid") if isinstance(oauth, dict) else None
    snap_uuid = snapshot.get("accountUuid")
    if (
        isinstance(active_uuid, str)
        and active_uuid
        and isinstance(snap_uuid, str)
        and snap_uuid
        and active_uuid != snap_uuid
    ):
        return _unavailable_card(
            account_id,
            safe_label,
            "claude",
            "claude_usage_account_mismatch",
            "Cached usage belongs to a different signed-in account",
            source="local_cache",
        )

    observed_dt = _parse_epoch_utc(snapshot.get("fetchedAtMs")) or _parse_epoch_utc(snapshot.get("observedAtMs"))
    age_seconds = max(0, int((ref_now - observed_dt).total_seconds())) if observed_dt else None
    freshness = _freshness_for_age(age_seconds, is_live=False)

    utilization = snapshot.get("utilization")
    if not isinstance(utilization, dict):
        return _unavailable_card(
            account_id,
            safe_label,
            "claude",
            "claude_usage_payload_empty",
            "Cached usage snapshot has no utilization data",
            source="local_cache",
            observed_dt=observed_dt,
            age_seconds=age_seconds,
            freshness=freshness,
        )

    windows = []
    raw_limits = utilization.get("limits")
    if isinstance(raw_limits, list):
        for idx, lim in enumerate(raw_limits[:16]):
            if not isinstance(lim, dict):
                continue
            if lim.get("is_active") is False:
                continue
            raw_kind = str(lim.get("kind") or "").strip().lower()
            scope = lim.get("scope") if isinstance(lim.get("scope"), dict) else {}
            model_obj = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            model_name = _clean_text(model_obj.get("display_name") or model_obj.get("name"), 32)
            surface = _clean_text(scope.get("surface"), 32)
            raw_label = _clean_text(lim.get("label") or lim.get("display_name"), 48)

            if raw_kind == "session":
                norm_kind, w_label, w_mins = "session", "5h Session", 300
                w_id = "session"
            elif raw_kind == "weekly_all":
                norm_kind, w_label, w_mins = "weekly", "7d All Models", 10080
                w_id = "weekly-all"
            elif raw_kind == "weekly_scoped":
                scope_label = model_name or surface or raw_label or ("Scope " + str(idx + 1))
                norm_kind, w_label, w_mins = "weekly_scoped", "7d " + scope_label, 10080
                w_id = "weekly-" + re.sub(r"[^a-z0-9]+", "-", scope_label.lower()).strip("-")
            else:
                norm_kind = "other"
                w_label = raw_label or (raw_kind.replace("_", " ").title() if raw_kind else ("Limit " + str(idx + 1)))
                w_mins = None
                w_id = raw_kind or ("limit-" + str(idx + 1))

            pct = _finite_number(lim.get("percent"))
            if pct is None:
                pct = _finite_number(lim.get("utilization"))
            reset_dt = _parse_iso_utc(lim.get("resets_at") or lim.get("resetsAt"))
            windows.append(
                _build_window(
                    window_id=w_id,
                    label=w_label,
                    kind=norm_kind,
                    used_pct=pct,
                    window_minutes=w_mins,
                    reset_dt=reset_dt,
                    now=ref_now,
                    at_limit=bool(lim.get("at_limit") is True),
                )
            )
    else:
        legacy_specs = (
            ("five_hour", "session", "5h Session", "session", 300),
            ("seven_day", "weekly-all", "7d All Models", "weekly", 10080),
            ("seven_day_opus", "weekly-opus", "7d Opus", "weekly_scoped", 10080),
            ("seven_day_sonnet", "weekly-sonnet", "7d Sonnet", "weekly_scoped", 10080),
            ("seven_day_oauth_apps", "weekly-oauth", "7d OAuth Apps", "weekly_scoped", 10080),
        )
        for key, w_id, w_label, norm_kind, w_mins in legacy_specs:
            bucket = utilization.get(key)
            if not isinstance(bucket, dict):
                continue
            pct = _finite_number(bucket.get("percent"))
            if pct is None:
                pct = _finite_number(bucket.get("utilization"))
            reset_dt = _parse_iso_utc(bucket.get("resets_at") or bucket.get("resetsAt"))
            if pct is None and reset_dt is None:
                continue
            windows.append(
                _build_window(
                    window_id=w_id,
                    label=w_label,
                    kind=norm_kind,
                    used_pct=pct,
                    window_minutes=w_mins,
                    reset_dt=reset_dt,
                    now=ref_now,
                    at_limit=bool(bucket.get("at_limit") is True),
                )
            )

    windows.sort(key=_claude_limit_sort_key)

    credits = None
    extra = utilization.get("extra_usage")
    if isinstance(extra, dict):
        is_enabled = extra.get("is_enabled") if type(extra.get("is_enabled")) is bool else None
        spend_reached = bool(extra.get("spend_limit_reached") is True)
        can_pay = extra.get("credits_can_pay") if extra.get("credits_can_pay") in {"yes", "no"} else None
        disabled_reason = _clean_text(extra.get("disabled_reason"), 48)
        used_val = _finite_number(extra.get("used_credits"))
        limit_val = _finite_number(extra.get("monthly_limit"))
        extra_pct = _round_pct(extra.get("utilization"))
        if extra_pct is None and used_val is not None and limit_val is not None and limit_val > 0:
            extra_pct = _round_pct((used_val / limit_val) * 100.0)

        parts = []
        overage_exhausted = bool(is_enabled is True and (spend_reached or disabled_reason == "out_of_credits"))
        if is_enabled is False:
            parts.append("Extra usage: off")
        elif overage_exhausted:
            parts.append("Extra usage: exhausted")
        elif is_enabled is True:
            if extra_pct is not None:
                parts.append("Extra usage: on (" + _fmt_pct_str(extra_pct) + "%)")
            else:
                parts.append("Extra usage: on")
        elif spend_reached or disabled_reason == "out_of_credits":
            overage_exhausted = True
            parts.append("Extra usage: exhausted")
        if is_enabled is not False and can_pay == "no" and "exhausted" not in " ".join(parts):
            parts.append("credits cannot pay")
        elif can_pay == "yes" and not parts:
            parts.append("Extra usage credits available")

        if parts or is_enabled is not None or extra_pct is not None:
            credits = {
                "unlimited": False,
                "has_credits": True if can_pay == "yes" else (False if can_pay == "no" else None),
                "enabled": is_enabled,
                "used_pct": extra_pct,
                "balance": None,
                "limit_reached": overage_exhausted,
                "can_pay": can_pay,
                "reset_credits": None,
                "summary": " · ".join(parts) if parts else None,
            }

    if not windows and credits is None:
        return _unavailable_card(
            account_id,
            safe_label,
            "claude",
            "claude_usage_windows_empty",
            "No active limit buckets in cachedUsageUtilization",
            source="local_cache",
            observed_dt=observed_dt,
            age_seconds=age_seconds,
            freshness=freshness,
        )

    plan = None
    if isinstance(oauth, dict):
        plan = _clean_text(oauth.get("billingType") or oauth.get("plan_display_name"), 32)
        if plan and "@" in plan:
            plan = None

    status, status_label, tone = _compute_card_status(windows, credits, freshness)
    note = None
    if windows and all(w.get("reset_elapsed") for w in windows):
        note = "All cached reset windows have elapsed since last observation"
    elif freshness == "stale":
        note = "Updates when a Claude session polls /usage"

    return {
        "id": account_id,
        "label": safe_label,
        "provider": "claude",
        "status": status,
        "status_label": status_label,
        "tone": tone,
        "source": "local_cache",
        "plan": plan,
        "observed_at": observed_dt.isoformat() if observed_dt else None,
        "age_seconds": age_seconds,
        "age_text": duration(age_seconds) if age_seconds is not None else None,
        "freshness": freshness,
        "account_limit_reached": False,
        "windows": windows[:8],
        "credits": credits,
        "note": note,
        "error": None,
    }


def _resolve_claude_profile_json(spec, home=None):
    home_dir = Path(home).expanduser() if home is not None else Path.home()
    candidates = []
    if spec.get("config_file"):
        candidates.append(Path(spec["config_file"]).expanduser())
    if spec.get("config_dir"):
        cfg_dir = Path(spec["config_dir"]).expanduser()
        candidates.append(cfg_dir / ".claude.json")
        # Default Claude Code (CLAUDE_CONFIG_DIR unset) writes ~/.claude.json, not ~/.claude/.claude.json.
        try:
            if cfg_dir.resolve() == (home_dir / ".claude").resolve():
                candidates.append(home_dir / ".claude.json")
        except OSError:
            if cfg_dir.name == ".claude":
                candidates.append(home_dir / ".claude.json")
    if not candidates:
        candidates.append(home_dir / ".claude.json")

    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return candidates[0]


def collect_claude_usage(spec, now=None, home=None):
    acc_id = spec["id"]
    label = spec.get("label", acc_id)
    path = _resolve_claude_profile_json(spec, home=home)
    try:
        raw = _read_bounded_json(path, max_bytes=MAX_USAGE_BYTES)
    except FileNotFoundError:
        return _unavailable_card(acc_id, label, "claude", "claude_profile_missing", "Profile .claude.json not found", source="local_cache")
    except ValueError as err:
        return _unavailable_card(acc_id, label, "claude", _clean_error_code(str(err), "claude_profile_invalid"), "Could not parse profile JSON", source="local_cache")
    except (OSError, UnicodeDecodeError):
        return _unavailable_card(acc_id, label, "claude", "claude_profile_unreadable", "Could not read profile JSON", source="local_cache")
    return parse_claude_usage_payload(raw, account_id=acc_id, label=label, now=now)


# ---------------------------------------------------------------------------
# Antigravity (agy) CLI usage parser (`agy usage --json`)
# ---------------------------------------------------------------------------

def _extract_agy_buckets(data, now):
    windows = []
    if not isinstance(data, dict):
        return windows

    summary = data.get("quota_summary") or data.get("quotaSummary") or data
    groups = summary.get("groups") if isinstance(summary, dict) else None
    flat_buckets = summary.get("buckets") if isinstance(summary, dict) else None

    def _consume_bucket(bucket, group_name, idx):
        if not isinstance(bucket, dict):
            return
        b_id = bucket.get("bucket_id") or bucket.get("bucketId") or bucket.get("id") or ("bucket-" + str(idx + 1))
        b_name = _clean_text(bucket.get("display_name") or bucket.get("displayName") or bucket.get("name"), 44)
        win_lbl = _clean_text(
            bucket.get("refresh_window_label") or bucket.get("refreshWindowLabel") or bucket.get("window"),
            24,
        )
        label_parts = []
        if group_name and (not b_name or group_name.lower() not in b_name.lower()):
            label_parts.append(group_name)
        if b_name:
            label_parts.append(b_name)
        base_label = " · ".join(label_parts) if label_parts else str(b_id)
        if win_lbl and win_lbl.lower() not in base_label.lower():
            full_label = base_label + " (" + win_lbl + ")"
        else:
            full_label = base_label

        used_pct = _finite_number(bucket.get("used_percentage"))
        if used_pct is None:
            used_pct = _finite_number(bucket.get("usedPercentage"))
        rem_pct = _finite_number(bucket.get("remaining_percentage"))
        if rem_pct is None:
            rem_pct = _finite_number(bucket.get("remainingPercentage"))
        if used_pct is None and rem_pct is None:
            frac = _finite_number(bucket.get("remaining_fraction"))
            if frac is None:
                frac = _finite_number(bucket.get("remainingFraction"))
            if frac is not None:
                rem_pct = frac * 100.0 if frac <= 1.0 else frac

        reset_raw = bucket.get("reset_time") or bucket.get("resetTime") or bucket.get("resets_at") or bucket.get("resetsAt")
        reset_dt = _parse_iso_utc(reset_raw) if isinstance(reset_raw, str) else _parse_epoch_utc(reset_raw)
        disabled = bool(bucket.get("disabled") is True)
        kind = "bucket"
        low = full_label.lower()
        if "5-hour" in low or "5h" in low or "session" in low:
            kind = "session"
        elif "week" in low or "7d" in low or "7-day" in low:
            kind = "weekly"
        windows.append(
            _build_window(
                window_id=str(b_id),
                label=full_label,
                kind=kind,
                used_pct=used_pct,
                remaining_pct=rem_pct,
                reset_dt=reset_dt,
                now=now,
                disabled=disabled,
            )
        )

    if isinstance(groups, list):
        for g_idx, grp in enumerate(groups[:12]):
            if not isinstance(grp, dict):
                continue
            g_name = _clean_text(grp.get("display_name") or grp.get("displayName") or grp.get("name"), 36)
            buckets = grp.get("buckets")
            if isinstance(buckets, list):
                for b_idx, b in enumerate(buckets[:12]):
                    _consume_bucket(b, g_name, g_idx * 10 + b_idx)
    elif isinstance(flat_buckets, list):
        for b_idx, b in enumerate(flat_buckets[:16]):
            _consume_bucket(b, None, b_idx)

    return windows


def parse_agy_usage_output(stdout, stderr="", returncode=0, account_id="agy-work", label="agy-work", now=None):
    """Parse `agy usage --json` output into a sanitized usage card."""
    ref_now = _now_utc(now)
    safe_label = _clean_text(label, 64) or account_id
    combined = ((stderr or "") + "\n" + (stdout or "")).lower()

    if "no quota summary is available" in combined:
        return {
            "id": account_id,
            "label": safe_label,
            "provider": "agy",
            "status": "unavailable",
            "status_label": "No Quota Summary",
            "tone": "blue",
            "source": "cli_live",
            "plan": None,
            "observed_at": ref_now.isoformat(),
            "age_seconds": 0,
            "age_text": "0s",
            "freshness": "live",
            "account_limit_reached": False,
            "windows": [],
            "credits": None,
            "note": "No quota summary reported by agy (e.g. PAYG, Enterprise, or unlicensed plan)",
            "error": "agy_no_quota_summary",
        }

    if "not currently signed in" in combined:
        return _unavailable_card(
            account_id,
            safe_label,
            "agy",
            "agy_not_signed_in",
            "agy CLI is not signed in",
            source="cli_live",
            observed_dt=ref_now,
            age_seconds=0,
            freshness="live",
            tone="yellow",
            status_label="Signed Out",
        )

    if returncode != 0 and not (stdout or "").strip():
        return _unavailable_card(
            account_id,
            safe_label,
            "agy",
            "agy_usage_failed",
            "agy usage command returned exit " + str(returncode),
            source="cli_live",
            observed_dt=ref_now,
            age_seconds=0,
            freshness="live",
        )

    raw_text = (stdout or "").strip()
    if not raw_text:
        return _unavailable_card(
            account_id,
            safe_label,
            "agy",
            "agy_usage_empty",
            "agy usage returned empty output",
            source="cli_live",
            observed_dt=ref_now,
            age_seconds=0,
            freshness="live",
        )

    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return _unavailable_card(
            account_id,
            safe_label,
            "agy",
            "agy_usage_invalid_json",
            "agy usage did not return valid JSON",
            source="cli_live",
            observed_dt=ref_now,
            age_seconds=0,
            freshness="live",
        )

    if not isinstance(parsed, dict):
        return _unavailable_card(
            account_id,
            safe_label,
            "agy",
            "agy_usage_invalid_json",
            "agy usage JSON root is not an object",
            source="cli_live",
            observed_dt=ref_now,
            age_seconds=0,
            freshness="live",
        )

    windows = _extract_agy_buckets(parsed, ref_now)
    plan = _clean_text(parsed.get("plan_name") or parsed.get("planName"), 40)
    if plan and "@" in plan:
        plan = None

    summary = parsed.get("quota_summary") or parsed.get("quotaSummary") or parsed
    credits_raw = parsed.get("credits") or (summary.get("credits") if isinstance(summary, dict) else None)
    banked_raw = parsed.get("banked_resets") or (summary.get("banked_resets") if isinstance(summary, dict) else None)
    if banked_raw is None and isinstance(summary, dict):
        banked_raw = summary.get("bankedResets")

    reset_credits = None
    if isinstance(banked_raw, dict):
        cc = banked_raw.get("claimable_count")
        if cc is None:
            cc = banked_raw.get("total_remaining")
        if type(cc) is int and cc >= 0:
            reset_credits = cc
    elif isinstance(banked_raw, list):
        total_claim = 0
        saw = False
        for item in banked_raw:
            if not isinstance(item, dict):
                continue
            rem = item.get("remaining_count")
            if rem is None:
                rem = item.get("remainingCount")
            if type(rem) is int and rem >= 0:
                total_claim += rem
                saw = True
        if saw:
            reset_credits = total_claim

    credits = None
    credit_parts = []
    balance_str = None
    has_credits = None
    if isinstance(credits_raw, dict):
        tot = credits_raw.get("total_remaining")
        if tot is None:
            tot = credits_raw.get("credit_amount")
        if tot is None:
            tot = credits_raw.get("creditAmount")
        if type(tot) in (int, float) and math.isfinite(tot):
            balance_str = str(int(tot)) if tot == int(tot) else f"{tot:.2f}"
            has_credits = tot > 0
            credit_parts.append("AI credits: " + balance_str)
    elif isinstance(credits_raw, list) and credits_raw:
        total_amt = 0.0
        saw_amt = False
        for item in credits_raw:
            if not isinstance(item, dict):
                continue
            raw_amt = item.get("credit_amount")
            if raw_amt is None:
                raw_amt = item.get("creditAmount")
            amt = _finite_number(raw_amt)
            if amt is not None:
                total_amt += amt
                saw_amt = True
        if saw_amt:
            balance_str = str(int(total_amt)) if total_amt == int(total_amt) else f"{total_amt:.2f}"
            has_credits = total_amt > 0
            credit_parts.append("AI credits: " + balance_str)
    if reset_credits is not None and reset_credits > 0:
        credit_parts.append(str(reset_credits) + " banked reset" + ("" if reset_credits == 1 else "s"))
    if credit_parts or balance_str is not None or (reset_credits is not None and reset_credits > 0):
        credits = {
            "unlimited": False,
            "has_credits": has_credits,
            "enabled": None,
            "used_pct": None,
            "balance": balance_str,
            "limit_reached": False,
            "can_pay": None,
            "reset_credits": reset_credits,
            "summary": " · ".join(credit_parts) if credit_parts else None,
        }

    note = _clean_text(parsed.get("description") or (summary.get("description") if isinstance(summary, dict) else None), 100)
    if note and "@" in note:
        note = None
    if not windows and credits is None:
        return {
            "id": account_id,
            "label": safe_label,
            "provider": "agy",
            "status": "unavailable",
            "status_label": "No Quota Summary",
            "tone": "blue",
            "source": "cli_live",
            "plan": plan,
            "observed_at": ref_now.isoformat(),
            "age_seconds": 0,
            "age_text": "0s",
            "freshness": "live",
            "account_limit_reached": False,
            "windows": [],
            "credits": None,
            "note": note or "No quota buckets reported by agy",
            "error": "agy_no_quota_summary",
        }

    status, status_label, tone = _compute_card_status(windows, credits, "live")
    return {
        "id": account_id,
        "label": safe_label,
        "provider": "agy",
        "status": status,
        "status_label": status_label,
        "tone": tone,
        "source": "cli_live",
        "plan": plan,
        "observed_at": ref_now.isoformat(),
        "age_seconds": 0,
        "age_text": "0s",
        "freshness": "live",
        "account_limit_reached": False,
        "windows": windows[:8],
        "credits": credits,
        "note": note,
        "error": None,
    }


def collect_agy_usage(spec, now=None, home=None):
    acc_id = spec["id"]
    label = spec.get("label", acc_id)
    raw_timeout = spec.get("timeout_seconds")
    timeout = DEFAULT_TIMEOUT_SECONDS if raw_timeout is None else float(raw_timeout)
    agy_bin = _find_agy_bin(explicit=spec.get("binary"), home=home)
    if not agy_bin:
        return _unavailable_card(acc_id, label, "agy", "agy_binary_not_found", "agy binary not found", source="cli_live")
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _unavailable_card(acc_id, label, "agy", "agy_usage_timed_out", "agy usage timed out after " + str(int(timeout)) + "s", source="cli_live")
    except (OSError, subprocess.SubprocessError):
        return _unavailable_card(acc_id, label, "agy", "agy_usage_exec_failed", "Failed to execute agy usage", source="cli_live")

    stdout = (proc.stdout or "")[:MAX_CLI_OUTPUT_BYTES]
    stderr = (proc.stderr or "")[:4096]
    return parse_agy_usage_output(stdout, stderr, proc.returncode, account_id=acc_id, label=label, now=now)


# ---------------------------------------------------------------------------
# Codex CLI usage parser (`codex app-server` RPC + local rollout cache fallback)
# ---------------------------------------------------------------------------

def _parse_codex_window(raw_win, fallback_label, kind, bucket_prefix, now):
    if not isinstance(raw_win, dict):
        return None
    used = _finite_number(raw_win.get("usedPercent"))
    if used is None:
        used = _finite_number(raw_win.get("used_percent"))
    mins = raw_win.get("windowDurationMins")
    if mins is None:
        mins = raw_win.get("window_minutes")
    reset_raw = raw_win.get("resetsAt")
    if reset_raw is None:
        reset_raw = raw_win.get("resets_at")
    reset_dt = _parse_iso_utc(reset_raw) if isinstance(reset_raw, str) else _parse_epoch_utc(reset_raw)
    if used is None and reset_dt is None:
        return None
    span = format_window_span(mins)
    base_label = (span + " " + fallback_label) if span else fallback_label
    full_label = (bucket_prefix + " · " + base_label) if bucket_prefix else base_label
    w_id = ((bucket_prefix + "-") if bucket_prefix else "") + kind
    return _build_window(
        window_id=w_id,
        label=full_label,
        kind=kind,
        used_pct=used,
        window_minutes=mins,
        reset_dt=reset_dt,
        now=now,
    )


def _format_plan_name(raw_plan):
    cleaned = _clean_text(raw_plan, 32)
    if not cleaned or "@" in cleaned:
        return None
    mapping = {
        "business": "Business",
        "enterprise": "Enterprise",
        "team": "Team",
        "pro": "Pro",
        "plus": "Plus",
        "free": "Free",
        "go": "Go",
        "edu": "Edu",
    }
    return mapping.get(cleaned.lower(), cleaned)


def parse_codex_rate_limits_response(
    result,
    account_id="codex-work",
    label="codex-work",
    now=None,
    source="cli_live",
    observed_dt=None,
):
    """Parse Codex `account/rateLimits/read` or rollout `rate_limits` payload."""
    ref_now = _now_utc(now)
    obs_dt = observed_dt if isinstance(observed_dt, datetime) else ref_now
    age_seconds = max(0, int((ref_now - obs_dt).total_seconds()))
    is_live = source == "cli_live"
    freshness = _freshness_for_age(age_seconds, is_live=is_live)
    safe_label = _clean_text(label, 64) or account_id

    if not isinstance(result, dict):
        return _unavailable_card(account_id, safe_label, "codex", "codex_usage_invalid", "Invalid rate-limit payload", source=source)

    # Accept either full GetAccountRateLimitsResponse or a bare RateLimitSnapshot (rollout).
    snapshots = []
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict) and by_id:
        for lim_key, snap in list(by_id.items())[:8]:
            if isinstance(snap, dict):
                snapshots.append((str(lim_key), snap))
    elif isinstance(result.get("rateLimits"), dict):
        snap = result["rateLimits"]
        snapshots.append((str(snap.get("limitId") or "codex"), snap))
    elif any(k in result for k in ("primary", "secondary", "credits", "plan_type", "planType", "limit_id", "limitId")):
        snapshots.append((str(result.get("limitId") or result.get("limit_id") or "codex"), result))

    if not snapshots:
        return _unavailable_card(
            account_id,
            safe_label,
            "codex",
            "codex_rate_limits_absent",
            "No rate-limit data returned by Codex",
            source=source,
            observed_dt=obs_dt,
            age_seconds=age_seconds,
            freshness=freshness,
        )

    multiple_buckets = len(snapshots) > 1
    windows = []
    plan = None
    unlimited = False
    has_credits = None
    balance = None
    spend_reached = False
    reached_type = None

    for lim_key, snap in snapshots:
        if plan is None:
            plan = _format_plan_name(snap.get("planType") or snap.get("plan_type"))
        prefix = None
        if multiple_buckets:
            prefix = _clean_text(snap.get("limitName") or snap.get("limit_name") or snap.get("limitId") or snap.get("limit_id") or lim_key, 24)
        p_win = _parse_codex_window(snap.get("primary"), "Limit", "session", prefix, ref_now)
        if p_win:
            windows.append(p_win)
        s_win = _parse_codex_window(snap.get("secondary"), "Weekly", "weekly", prefix, ref_now)
        if s_win:
            windows.append(s_win)

        raw_cred = snap.get("credits")
        if isinstance(raw_cred, dict):
            if raw_cred.get("unlimited") is True:
                unlimited = True
            if type(raw_cred.get("hasCredits")) is bool:
                has_credits = raw_cred["hasCredits"]
            elif type(raw_cred.get("has_credits")) is bool:
                has_credits = raw_cred["has_credits"]
            raw_bal = raw_cred.get("balance")
            if isinstance(raw_bal, str) and raw_bal.strip():
                balance = _clean_text(raw_bal, 24)
            elif type(raw_bal) in (int, float) and math.isfinite(raw_bal):
                balance = str(int(raw_bal)) if raw_bal == int(raw_bal) else f"{raw_bal:.2f}"

        if snap.get("spendControlReached") is True or snap.get("spend_control_reached") is True:
            spend_reached = True
        rt = snap.get("rateLimitReachedType") or snap.get("rate_limit_reached_type")
        if isinstance(rt, str) and rt.strip() and reached_type is None:
            reached_type = _clean_text(rt, 48)

    ordinary_allowed = result.get("ordinaryUsageAllowed")
    reset_credits = None
    raw_rc = result.get("rateLimitResetCredits")
    if isinstance(raw_rc, dict) and type(raw_rc.get("availableCount")) is int and raw_rc["availableCount"] >= 0:
        reset_credits = raw_rc["availableCount"]

    credit_parts = []
    if unlimited:
        credit_parts.append("Unlimited credits")
    elif balance is not None:
        credit_parts.append("Credits balance: " + balance)
    elif has_credits is True:
        credit_parts.append("Credits enabled")
    elif has_credits is False:
        credit_parts.append("No extra credits")
    if spend_reached:
        credit_parts.append("Spend limit reached")
    if reset_credits is not None and reset_credits > 0:
        credit_parts.append(str(reset_credits) + " reset credit" + ("" if reset_credits == 1 else "s"))

    credits = None
    if credit_parts or unlimited or has_credits is not None or reset_credits is not None:
        credits = {
            "unlimited": unlimited,
            "has_credits": has_credits,
            "enabled": has_credits,
            "used_pct": None,
            "balance": balance,
            "limit_reached": spend_reached,
            "can_pay": None,
            "reset_credits": reset_credits,
            "summary": " · ".join(credit_parts) if credit_parts else None,
        }

    explicit_at_limit = bool(spend_reached or ordinary_allowed is False or reached_type)
    status, status_label, tone = _compute_card_status(
        windows,
        credits,
        freshness,
        explicit_at_limit=explicit_at_limit,
    )

    note = None
    if reached_type:
        note = "Limit state: " + reached_type.replace("_", " ")
    elif not windows and unlimited:
        note = (plan + " plan · " if plan else "") + "Unlimited credits (no fixed window cap reported)"
    elif not windows:
        note = "No active 5h/7d rate-limit windows reported yet"
    elif freshness == "stale":
        note = "Updates when a Codex session runs"

    return {
        "id": account_id,
        "label": safe_label,
        "provider": "codex",
        "status": status,
        "status_label": status_label,
        "tone": tone,
        "source": source,
        "plan": plan,
        "observed_at": obs_dt.isoformat(),
        "age_seconds": age_seconds,
        "age_text": duration(age_seconds),
        "freshness": freshness,
        "account_limit_reached": explicit_at_limit,
        "windows": windows[:8],
        "credits": credits,
        "note": note,
        "error": None,
    }


def _terminate_process_group(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.5)
        return
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.5)
    except (OSError, subprocess.SubprocessError):
        pass


def _query_codex_app_server(codex_bin, codex_home, timeout=DEFAULT_TIMEOUT_SECONDS):
    env = dict(os.environ)
    if codex_home:
        env["CODEX_HOME"] = str(Path(codex_home).expanduser())
    bin_dir = str(Path(codex_bin).parent)
    cur_path = env.get("PATH", "")
    if bin_dir not in cur_path.split(os.pathsep):
        env["PATH"] = bin_dir + (os.pathsep + cur_path if cur_path else "")

    proc = subprocess.Popen(
        [codex_bin, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    try:
        payload_lines = [
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "xmechbay-dashboard", "version": "1.0"}, "capabilities": {}},
            }),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/rateLimits/read",
                "params": {"excludeResetCreditDetails": True},
            }),
        ]
        raw_in = ("\n".join(payload_lines) + "\n").encode("utf-8")
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(raw_in)
        proc.stdin.flush()

        fd = proc.stdout.fileno()
        deadline = time.monotonic() + float(timeout)
        buf = b""
        total_bytes = 0
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                remaining = max(0.05, deadline - time.monotonic())
                events = sel.select(timeout=min(0.5, remaining))
                if not events:
                    if proc.poll() is not None:
                        # Process exited: drain any bytes still buffered in pipe before breaking.
                        if not sel.select(timeout=0):
                            break
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_CLI_OUTPUT_BYTES:
                    return None, "codex_rpc_output_too_large"
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == 2:
                        if isinstance(msg.get("result"), dict):
                            return msg["result"], None
                        if isinstance(msg.get("error"), dict):
                            return None, "codex_rpc_error"
                        return None, "codex_rpc_empty"
        if time.monotonic() >= deadline:
            return None, "codex_rpc_timed_out"
        return None, "codex_rpc_closed"
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        _terminate_process_group(proc)


def _find_recent_codex_rollouts(codex_home, limit=MAX_ROLLOUT_FILES):
    sessions_root = Path(codex_home).expanduser() / "sessions"
    if not sessions_root.is_dir():
        return []
    day_dirs = []
    try:
        years = sorted(
            (p for p in sessions_root.iterdir() if p.is_dir() and p.name.isdigit()),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return []
    for year_dir in years[:3]:
        try:
            months = sorted(
                (p for p in year_dir.iterdir() if p.is_dir() and p.name.isdigit()),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            continue
        for month_dir in months[:12]:
            try:
                days = sorted(
                    (p for p in month_dir.iterdir() if p.is_dir() and p.name.isdigit()),
                    key=lambda p: p.name,
                    reverse=True,
                )
            except OSError:
                continue
            for day_dir in days:
                day_dirs.append(day_dir)
                if len(day_dirs) >= MAX_ROLLOUT_DAY_DIRS:
                    break
            if len(day_dirs) >= MAX_ROLLOUT_DAY_DIRS:
                break
        if len(day_dirs) >= MAX_ROLLOUT_DAY_DIRS:
            break

    candidates = []
    for day_dir in day_dirs:
        try:
            entries = list(day_dir.iterdir())
        except OSError:
            continue
        for fp in entries:
            if not (fp.name.startswith("rollout-") and fp.name.endswith(".jsonl")):
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                candidates.append((st.st_mtime, fp))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[:limit]


def collect_codex_rollout_usage(codex_home, account_id="codex-work", label="codex-work", now=None):
    """Fallback: read newest token_count rate_limits snapshot from local Codex rollouts."""
    ref_now = _now_utc(now)
    candidates = _find_recent_codex_rollouts(codex_home)
    best_ts = None
    best_limits = None

    for file_mtime, path in candidates:
        if best_ts is not None and file_mtime < best_ts.timestamp():
            break
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                if size > MAX_ROLLOUT_TAIL_BYTES:
                    stream.seek(size - MAX_ROLLOUT_TAIL_BYTES)
                    stream.readline()  # discard partial line
                lines = stream.read().splitlines()
        except OSError:
            continue
        for raw_line in reversed(lines):
            if b"rate_limits" not in raw_line or b"token_count" not in raw_line:
                continue
            try:
                event = json.loads(raw_line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "event_msg":
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            rl = payload.get("rate_limits")
            if not isinstance(rl, dict) or not any(
                rl.get(k) is not None for k in ("primary", "secondary", "credits", "plan_type", "planType")
            ):
                continue
            ev_ts = _parse_iso_utc(event.get("timestamp"))
            if ev_ts is None:
                ev_ts = datetime.fromtimestamp(file_mtime, tz=timezone.utc)
            if best_ts is None or ev_ts > best_ts:
                best_ts = ev_ts
                best_limits = rl
            break

    if best_limits is None:
        return None
    return parse_codex_rate_limits_response(
        best_limits,
        account_id=account_id,
        label=label,
        now=ref_now,
        source="rollout_cache",
        observed_dt=best_ts,
    )


def collect_codex_usage(spec, now=None, home=None):
    acc_id = spec["id"]
    label = spec.get("label", acc_id)
    home_dir = Path(home).expanduser() if home is not None else Path.home()
    codex_home = str(Path(spec["codex_home"]).expanduser()) if spec.get("codex_home") else str(home_dir / ".codex")
    mode = spec.get("mode") or "auto"
    raw_timeout = spec.get("timeout_seconds")
    timeout = DEFAULT_TIMEOUT_SECONDS if raw_timeout is None else float(raw_timeout)

    rpc_error = None
    if mode in ("auto", "rpc"):
        codex_bin = _find_codex_bin(explicit=spec.get("binary"), home=home_dir)
        if codex_bin:
            try:
                result, rpc_error = _query_codex_app_server(codex_bin, codex_home, timeout=timeout)
            except (OSError, ValueError, subprocess.SubprocessError):
                result, rpc_error = None, "codex_rpc_failed"
            if isinstance(result, dict):
                card = parse_codex_rate_limits_response(
                    result,
                    account_id=acc_id,
                    label=label,
                    now=now,
                    source="cli_live",
                )
                # Return live RPC directly when it reports windows, unlimited credits, or a live limit-reached state.
                if card.get("windows") or (card.get("credits") or {}).get("unlimited") or card.get("status") == "at_limit":
                    return card
                if mode == "rpc":
                    return card
                # In auto mode, check if local rollout cache has recent window percentages.
                fallback = collect_codex_rollout_usage(codex_home, account_id=acc_id, label=label, now=now)
                if fallback is not None and fallback.get("windows"):
                    return fallback
                return card
        else:
            rpc_error = "codex_binary_not_found"

    if mode in ("auto", "rollout"):
        fallback = collect_codex_rollout_usage(codex_home, account_id=acc_id, label=label, now=now)
        if fallback is not None:
            return fallback

    return _unavailable_card(
        acc_id,
        label,
        "codex",
        rpc_error or "codex_usage_unavailable",
        "Could not read Codex rate limits via app-server or local rollouts",
        source="cli_live" if mode == "rpc" else "unavailable",
    )


# ---------------------------------------------------------------------------
# Shared card builders, snapshot normalizer, and parallel orchestrator
# ---------------------------------------------------------------------------

def _fmt_pct_str(value):
    num = _finite_number(value)
    if num is None:
        return "?"
    if num == int(num):
        return str(int(num))
    return f"{num:.1f}"


def _unavailable_card(
    account_id,
    label,
    provider,
    error_code,
    note,
    source="unavailable",
    observed_dt=None,
    age_seconds=None,
    freshness="unknown",
    tone="slate",
    status_label="Unavailable",
):
    return {
        "id": account_id,
        "label": _clean_text(label, 64) or account_id,
        "provider": provider if provider in USAGE_PROVIDERS else "claude",
        "status": "unavailable",
        "status_label": status_label,
        "tone": tone,
        "source": source,
        "plan": None,
        "observed_at": observed_dt.isoformat() if isinstance(observed_dt, datetime) else None,
        "age_seconds": age_seconds,
        "age_text": duration(age_seconds) if age_seconds is not None else None,
        "freshness": freshness,
        "account_limit_reached": False,
        "windows": [],
        "credits": None,
        "note": _clean_text(note, 140),
        "error": _clean_error_code(error_code),
    }


def normalize_usage_account(raw, now=None):
    """Sanitize and normalize a pre-collected or synthetic snapshot usage account dict."""
    if not isinstance(raw, dict):
        return None
    acc_id = str(raw.get("id") or "").strip()
    if not ACCOUNT_ID.fullmatch(acc_id):
        return None
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in USAGE_PROVIDERS:
        return None
    ref_now = _now_utc(now)
    label = _clean_text(raw.get("label") or acc_id, 64) or acc_id
    source = str(raw.get("source") or "snapshot").strip()
    if source not in {"local_cache", "cli_live", "rollout_cache", "snapshot", "unavailable"}:
        source = "snapshot"

    obs_dt = _parse_iso_utc(raw.get("observed_at"))
    age_seconds = None
    if obs_dt is not None:
        age_seconds = max(0, int((ref_now - obs_dt).total_seconds()))
    elif type(raw.get("age_seconds")) in (int, float) and math.isfinite(raw["age_seconds"]) and raw["age_seconds"] >= 0:
        age_seconds = int(raw["age_seconds"])

    raw_fresh = raw.get("freshness")
    if raw_fresh in {"live", "fresh", "aging", "stale", "unknown"}:
        freshness = raw_fresh
    else:
        freshness = _freshness_for_age(age_seconds, is_live=(source == "cli_live"))

    raw_windows = raw.get("windows") if isinstance(raw.get("windows"), list) else []
    windows = []
    for idx, w in enumerate(raw_windows[:8]):
        if not isinstance(w, dict):
            continue
        reset_dt = _parse_iso_utc(w.get("resets_at"))
        windows.append(
            _build_window(
                window_id=w.get("id") or ("w-" + str(idx + 1)),
                label=w.get("label") or ("Window " + str(idx + 1)),
                kind=str(w.get("kind") or "other"),
                used_pct=w.get("used_pct"),
                remaining_pct=w.get("remaining_pct"),
                window_minutes=w.get("window_minutes"),
                reset_dt=reset_dt,
                now=ref_now,
                at_limit=bool(w.get("at_limit") is True),
                disabled=bool(w.get("disabled") is True),
            )
        )

    credits = None
    raw_cred = raw.get("credits")
    if isinstance(raw_cred, dict):
        credits = {
            "unlimited": bool(raw_cred.get("unlimited") is True),
            "has_credits": raw_cred.get("has_credits") if type(raw_cred.get("has_credits")) is bool else None,
            "enabled": raw_cred.get("enabled") if type(raw_cred.get("enabled")) is bool else None,
            "used_pct": _round_pct(raw_cred.get("used_pct")),
            "balance": _clean_text(str(raw_cred["balance"]), 24) if raw_cred.get("balance") is not None else None,
            "limit_reached": bool(raw_cred.get("limit_reached") is True),
            "can_pay": raw_cred.get("can_pay") if raw_cred.get("can_pay") in {"yes", "no"} else None,
            "reset_credits": raw_cred["reset_credits"] if type(raw_cred.get("reset_credits")) is int and raw_cred["reset_credits"] >= 0 else None,
            "summary": _clean_text(raw_cred.get("summary"), 96),
        }

    plan = _clean_text(raw.get("plan"), 32)
    if plan and "@" in plan:
        plan = None
    note = _clean_text(raw.get("note"), 140)
    if note and "@" in note:
        note = None
    err = _clean_error_code(raw.get("error")) if raw.get("error") else None

    explicit_status = raw.get("status") if raw.get("status") in {"unavailable", "error"} else None
    account_limit_reached = bool(raw.get("account_limit_reached") is True) or (
        raw.get("status") == "at_limit" and not windows
    )
    status, status_label, tone = _compute_card_status(
        windows,
        credits,
        freshness,
        explicit_at_limit=account_limit_reached,
        explicit_status=explicit_status,
    )
    if explicit_status == "unavailable" and raw.get("tone") in {"blue", "yellow", "slate"}:
        tone = raw["tone"]
    if explicit_status == "unavailable" and isinstance(raw.get("status_label"), str) and raw["status_label"].strip():
        status_label = _clean_text(raw["status_label"], 24) or status_label

    return {
        "id": acc_id,
        "label": label,
        "provider": provider,
        "status": status,
        "status_label": status_label,
        "tone": tone,
        "source": source,
        "plan": plan,
        "observed_at": obs_dt.isoformat() if obs_dt else None,
        "age_seconds": age_seconds,
        "age_text": duration(age_seconds) if age_seconds is not None else None,
        "freshness": freshness,
        "account_limit_reached": account_limit_reached,
        "windows": windows,
        "credits": credits,
        "note": note,
        "error": err,
    }


def collect_account_usage(spec, now=None, home=None):
    provider = spec.get("provider")
    acc_id = spec.get("id", "unknown")
    label = spec.get("label", acc_id)
    try:
        if provider == "claude":
            return collect_claude_usage(spec, now=now, home=home)
        if provider == "agy":
            return collect_agy_usage(spec, now=now, home=home)
        if provider == "codex":
            return collect_codex_usage(spec, now=now, home=home)
        return _unavailable_card(acc_id, label, "claude", "unsupported_provider", "Unsupported usage provider")
    except Exception:
        return _unavailable_card(acc_id, label, provider if provider in USAGE_PROVIDERS else "claude", "usage_probe_failed", "Unexpected error collecting usage")


def collect_usage_accounts(specs, now=None, home=None, max_workers=4):
    """Collect normalized usage cards for all enabled specs in parallel, preserving order."""
    if not specs:
        return []
    validate_usage_accounts(specs)
    enabled = [spec for spec in specs if spec.get("enabled", True) is True]
    if not enabled:
        return []
    ref_now = _now_utc(now)
    if len(enabled) == 1:
        return [collect_account_usage(enabled[0], now=ref_now, home=home)]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(enabled))) as executor:
        futures = [executor.submit(collect_account_usage, spec, ref_now, home) for spec in enabled]
        return [future.result() for future in futures]
