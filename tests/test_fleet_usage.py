"""Unit tests for local CLI account usage, limit, and reset collectors; 2026-12-29."""

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest


ROOT = Path(__file__).parents[1]
SCRIPTS = ROOT / ".agents/skills/fleet-session-status/scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("fleet_usage_test", SCRIPTS / "fleet_usage.py")
USAGE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(USAGE)

STATUS_SPEC = importlib.util.spec_from_file_location("fleet_status_usage_test", SCRIPTS / "fleet_status.py")
STATUS = importlib.util.module_from_spec(STATUS_SPEC)
STATUS_SPEC.loader.exec_module(STATUS)


class FleetUsageValidationTests(unittest.TestCase):
    def test_fleet_usage_parses_as_python39(self):
        ast.parse((SCRIPTS / "fleet_usage.py").read_text(encoding="utf-8"), feature_version=(3, 9))

    def test_validate_usage_accounts_accepts_valid_and_rejects_invalid(self):
        valid = [
            {"id": "claude-work", "label": "claude-work", "provider": "claude", "config_dir": "~/.claude-work"},
            {"id": "claude-personal", "provider": "claude", "config_file": "~/.claude.json"},
            {"id": "agy-work", "provider": "agy", "binary": "/usr/local/bin/agy", "timeout_seconds": 5},
            {"id": "codex-work", "provider": "codex", "codex_home": "~/.codex", "mode": "auto"},
        ]
        USAGE.validate_usage_accounts(valid)
        USAGE.validate_usage_accounts([])

        bad_cases = [
            "not-a-list",
            [{"id": "bad id!", "provider": "claude"}],
            [{"id": "dup", "provider": "claude"}, {"id": "dup", "provider": "agy"}],
            [{"id": "a", "provider": "unknown-cli"}],
            [{"id": "a", "provider": "agy", "binary": "relative/agy"}],
            [{"id": "a", "provider": "claude", "mode": "rollout"}],
            [{"id": "a", "provider": "codex", "mode": "bogus"}],
            [{"id": "a", "provider": "codex", "mode": None}],
            [{"id": "a", "provider": "agy", "timeout_seconds": None}],
            [{"id": "a", "provider": "claude", "config_dir": None}],
            [{"id": "a", "provider": "agy", "timeout_seconds": 0.2}],
            [{"id": "a", "provider": "agy", "timeout_seconds": 99}],
            [{"id": "a", "provider": "claude", "enabled": "yes"}],
            [{"id": "a", "provider": "claude", "label": "bad\nlabel"}],
            [{"id": f"acc-{i}", "provider": "agy"} for i in range(17)],
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    USAGE.validate_usage_accounts(bad)

    def test_fleet_status_load_config_validates_usage_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "fleet-status.json"
            base = {
                "schema_version": 1,
                "hosts": {"local-a": {"transport": "local", "label": "Local A"}},
                "usage_accounts": [{"id": "claude-work", "provider": "claude", "config_dir": "~/.claude-work"}],
            }
            cfg.write_text(json.dumps(base), encoding="utf-8")
            loaded = STATUS.load_config(cfg)
            self.assertEqual(len(loaded["usage_accounts"]), 1)

            base["usage_accounts"] = [{"id": "bad", "provider": "invalid"}]
            cfg.write_text(json.dumps(base), encoding="utf-8")
            with self.assertRaises(ValueError):
                STATUS.load_config(cfg)


class ClaudeUsageParserTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    def test_parses_limits_extra_usage_and_strips_account_identifiers(self):
        raw = {
            "oauthAccount": {
                "accountUuid": "secret-uuid-1234",
                "emailAddress": "person@example.invalid",
                "billingType": "Max",
            },
            "secretToken": "do-not-leak-me",
            "cachedUsageUtilization": {
                "accountUuid": "secret-uuid-1234",
                "fetchedAtMs": (self.now - timedelta(minutes=2)).timestamp() * 1000,
                "utilization": {
                    "limits": [
                        {
                            "kind": "weekly_scoped",
                            "is_active": True,
                            "scope": {"model": {"display_name": "Fable"}, "surface": None},
                            "percent": 75,
                            "resets_at": (self.now + timedelta(days=2, hours=4)).isoformat(),
                        },
                        {
                            "kind": "session",
                            "is_active": True,
                            "percent": 40,
                            "resets_at": (self.now + timedelta(hours=3, minutes=15)).isoformat(),
                        },
                        {
                            "kind": "weekly_all",
                            "is_active": True,
                            "percent": 55,
                            "resets_at": (self.now + timedelta(days=4)).isoformat(),
                        },
                        {
                            "kind": "weekly_scoped",
                            "is_active": False,
                            "scope": {"model": {"display_name": "InactiveModel"}},
                            "percent": 99,
                            "resets_at": (self.now + timedelta(hours=1)).isoformat(),
                        },
                    ],
                    "extra_usage": {
                        "is_enabled": True,
                        "used_credits": 1250,
                        "monthly_limit": 5000,
                        "spend_limit_reached": False,
                        "credits_can_pay": "yes",
                    },
                },
            },
        }
        card = USAGE.parse_claude_usage_payload(raw, account_id="claude-work", label="claude-work", now=self.now)
        serialized = json.dumps(card)
        self.assertNotIn("secret-uuid-1234", serialized)
        self.assertNotIn("person@example.invalid", serialized)
        self.assertNotIn("do-not-leak-me", serialized)
        self.assertNotIn("InactiveModel", serialized)

        self.assertEqual(card["status"], "ok")
        self.assertEqual(card["tone"], "yellow")  # max used is 75% (60-84% band)
        self.assertEqual(card["freshness"], "fresh")
        self.assertEqual(card["plan"], "Max")
        self.assertEqual([w["label"] for w in card["windows"]], ["5h Session", "7d All Models", "7d Fable"])
        self.assertEqual(card["windows"][0]["used_pct"], 40.0)
        self.assertEqual(card["windows"][0]["remaining_pct"], 60.0)
        self.assertEqual(card["windows"][0]["resets_in_text"], "3h 15m")
        self.assertFalse(card["windows"][0]["reset_elapsed"])
        self.assertEqual(card["credits"]["used_pct"], 25.0)
        self.assertIn("25%", card["credits"]["summary"])

    def test_stale_cache_with_elapsed_reset_does_not_claim_at_limit(self):
        raw = {
            "oauthAccount": {"accountUuid": "acct-1"},
            "cachedUsageUtilization": {
                "accountUuid": "acct-1",
                "fetchedAtMs": (self.now - timedelta(hours=6)).timestamp() * 1000,
                "utilization": {
                    "limits": [
                        {
                            "kind": "session",
                            "is_active": True,
                            "percent": 100,
                            "resets_at": (self.now - timedelta(hours=1)).isoformat(),
                        }
                    ],
                    "extra_usage": {"is_enabled": False},
                },
            },
        }
        card = USAGE.parse_claude_usage_payload(raw, account_id="claude-personal", label="claude-personal", now=self.now)
        self.assertEqual(card["freshness"], "stale")
        self.assertEqual(card["status"], "stale")
        self.assertEqual(card["tone"], "slate")
        self.assertTrue(card["windows"][0]["reset_elapsed"])
        self.assertFalse(card["windows"][0]["at_limit"])
        self.assertEqual(card["windows"][0]["resets_in_text"], "reset elapsed")

    def test_active_100_percent_limit_and_out_of_credits_flags_at_limit(self):
        raw = {
            "cachedUsageUtilization": {
                "fetchedAtMs": (self.now - timedelta(seconds=30)).timestamp() * 1000,
                "utilization": {
                    "five_hour": {"utilization": 100, "resets_at": (self.now + timedelta(hours=2)).isoformat()},
                    "seven_day": {"utilization": 48, "resets_at": (self.now + timedelta(days=3)).isoformat()},
                    "extra_usage": {"is_enabled": True, "spend_limit_reached": True, "credits_can_pay": "no"},
                },
            }
        }
        card = USAGE.parse_claude_usage_payload(raw, account_id="claude-work", label="claude-work", now=self.now)
        self.assertEqual(card["status"], "at_limit")
        self.assertEqual(card["tone"], "red")
        self.assertTrue(card["windows"][0]["at_limit"])
        self.assertTrue(card["credits"]["limit_reached"])

    def test_account_uuid_mismatch_and_default_home_fallback(self):
        mismatch = {
            "oauthAccount": {"accountUuid": "acct-current"},
            "cachedUsageUtilization": {
                "accountUuid": "acct-previous",
                "fetchedAtMs": self.now.timestamp() * 1000,
                "utilization": {"limits": []},
            },
        }
        card = USAGE.parse_claude_usage_payload(mismatch, account_id="claude-work", label="claude-work", now=self.now)
        self.assertEqual(card["status"], "unavailable")
        self.assertEqual(card["error"], "claude_usage_account_mismatch")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude").mkdir()
            (home / ".claude.json").write_text(json.dumps({
                "cachedUsageUtilization": {
                    "fetchedAtMs": self.now.timestamp() * 1000,
                    "utilization": {
                        "limits": [
                            {"kind": "session", "is_active": True, "percent": 18, "resets_at": (self.now + timedelta(hours=4)).isoformat()}
                        ]
                    },
                }
            }), encoding="utf-8")
            spec = {"id": "claude-personal", "label": "claude-personal", "provider": "claude", "config_dir": str(home / ".claude")}
            found = USAGE.collect_claude_usage(spec, now=self.now, home=home)
            self.assertEqual(found["status"], "ok")
            self.assertEqual(found["windows"][0]["used_pct"], 18.0)


class AgyUsageParserTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    def test_parses_groups_buckets_credits_and_banked_resets(self):
        sample = {
            "plan_name": "Team Standard",
            "groups": [
                {
                    "display_name": "Gemini",
                    "buckets": [
                        {
                            "bucket_id": "gemini_5h",
                            "display_name": "5-hour",
                            "used_percentage": 35,
                            "reset_time": (self.now + timedelta(hours=2, minutes=30)).isoformat(),
                        },
                        {
                            "bucket_id": "gemini_weekly",
                            "display_name": "Weekly",
                            "remaining_fraction": 0.12,
                            "reset_time": (self.now + timedelta(days=5)).isoformat(),
                        },
                    ],
                }
            ],
            "credits": {"total_remaining": 250},
            "banked_resets": {"claimable_count": 2},
        }
        card = USAGE.parse_agy_usage_output(json.dumps(sample), "", 0, account_id="agy-work", label="agy-work", now=self.now)
        self.assertEqual(card["status"], "near_limit")
        self.assertEqual(card["tone"], "orange")
        self.assertEqual(card["plan"], "Team Standard")
        self.assertEqual(len(card["windows"]), 2)
        self.assertEqual(card["windows"][0]["used_pct"], 35.0)
        self.assertEqual(card["windows"][0]["resets_in_text"], "2h 30m")
        self.assertEqual(card["windows"][1]["used_pct"], 88.0)
        self.assertEqual(card["windows"][1]["remaining_pct"], 12.0)
        self.assertEqual(card["credits"]["balance"], "250")
        self.assertEqual(card["credits"]["reset_credits"], 2)
        self.assertIn("AI credits: 250", card["credits"]["summary"])
        self.assertIn("2 banked resets", card["credits"]["summary"])

    def test_handles_no_quota_summary_and_signed_out_gracefully(self):
        no_q = USAGE.parse_agy_usage_output("", "Error: no quota summary is available for this account\n", 1, now=self.now)
        self.assertEqual(no_q["status"], "unavailable")
        self.assertEqual(no_q["status_label"], "No Quota Summary")
        self.assertEqual(no_q["tone"], "blue")
        self.assertEqual(no_q["error"], "agy_no_quota_summary")

        signed_out = USAGE.parse_agy_usage_output("", "Not currently signed in.\n", 1, now=self.now)
        self.assertEqual(signed_out["status"], "unavailable")
        self.assertEqual(signed_out["status_label"], "Signed Out")
        self.assertEqual(signed_out["tone"], "yellow")
        self.assertEqual(signed_out["error"], "agy_not_signed_in")

    def test_collect_agy_usage_executes_configured_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_agy = Path(tmp) / "agy"
            fake_agy.write_text(
                "#!/bin/sh\n"
                'printf \'{"plan_name":"Pro","groups":[{"display_name":"Gemini","buckets":[{"bucket_id":"b1","display_name":"5h","remaining_percentage":80,"reset_time":"2026-06-15T16:00:00Z"}]}]}\'\n',
                encoding="utf-8",
            )
            fake_agy.chmod(stat.S_IRWXU)
            card = USAGE.collect_agy_usage(
                {"id": "agy-work", "label": "agy-work", "provider": "agy", "binary": str(fake_agy)},
                now=self.now,
            )
            self.assertEqual(card["status"], "ok")
            self.assertEqual(card["windows"][0]["used_pct"], 20.0)
            self.assertEqual(card["windows"][0]["resets_in_text"], "4h")


class CodexUsageParserAndCollectorTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    def test_parses_primary_secondary_multi_bucket_and_strips_account_id(self):
        res = {
            "accountId": "acct-secret-999",
            "ordinaryUsageAllowed": True,
            "rateLimitResetCredits": {"availableCount": 1, "credits": None},
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "limitName": "Codex",
                    "planType": "pro",
                    "primary": {
                        "usedPercent": 62,
                        "windowDurationMins": 300,
                        "resetsAt": int((self.now + timedelta(hours=1, minutes=40)).timestamp()),
                    },
                    "secondary": {
                        "usedPercent": 28,
                        "windowDurationMins": 10080,
                        "resetsAt": int((self.now + timedelta(days=4, hours=2)).timestamp()),
                    },
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "42"},
                    "spendControlReached": False,
                    "rateLimitReachedType": None,
                },
            },
        }
        card = USAGE.parse_codex_rate_limits_response(res, account_id="codex-work", label="codex-work", now=self.now)
        self.assertNotIn("acct-secret-999", json.dumps(card))
        self.assertEqual(card["status"], "ok")
        self.assertEqual(card["tone"], "yellow")
        self.assertEqual(card["plan"], "Pro")
        self.assertEqual([w["label"] for w in card["windows"]], ["5h Limit", "7d Weekly"])
        self.assertEqual(card["windows"][0]["used_pct"], 62.0)
        self.assertEqual(card["windows"][0]["resets_in_text"], "1h 40m")
        self.assertEqual(card["credits"]["balance"], "42")
        self.assertEqual(card["credits"]["reset_credits"], 1)

    def test_business_unlimited_credits_without_windows_renders_unlimited(self):
        res = {
            "ordinaryUsageAllowed": None,
            "rateLimits": {
                "limitId": "codex",
                "primary": None,
                "secondary": None,
                "credits": {"hasCredits": True, "unlimited": True, "balance": None},
                "spendControlReached": False,
                "planType": "business",
                "rateLimitReachedType": None,
            },
            "rateLimitResetCredits": {"availableCount": 0, "credits": None},
        }
        card = USAGE.parse_codex_rate_limits_response(res, now=self.now)
        self.assertEqual(card["status"], "unlimited")
        self.assertEqual(card["status_label"], "Unlimited")
        self.assertEqual(card["tone"], "teal")
        self.assertEqual(card["plan"], "Business")
        self.assertTrue(card["credits"]["unlimited"])

    def test_spend_control_or_ordinary_usage_blocked_flags_at_limit(self):
        res = {
            "ordinaryUsageAllowed": False,
            "rateLimits": {
                "limitId": "codex",
                "primary": None,
                "secondary": None,
                "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                "spendControlReached": True,
                "planType": "business",
                "rateLimitReachedType": "workspace_member_usage_limit_reached",
            },
        }
        card = USAGE.parse_codex_rate_limits_response(res, now=self.now)
        self.assertEqual(card["status"], "at_limit")
        self.assertEqual(card["tone"], "red")

        norm = USAGE.normalize_usage_account(card, now=self.now)
        self.assertEqual(norm["status"], "at_limit")
        self.assertEqual(norm["tone"], "red")

    def test_collect_codex_usage_rpc_handshake_and_rollout_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home = tmp_path / ".codex"
            day_dir = codex_home / "sessions/2026/06/15"
            day_dir.mkdir(parents=True)
            rollout = day_dir / "rollout-2026-06-15T11-50-00-sample.jsonl"
            rollout.write_text(
                json.dumps({
                    "timestamp": (self.now - timedelta(minutes=10)).isoformat(),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "plan_type": "plus",
                            "primary": {
                                "used_percent": 33,
                                "window_minutes": 300,
                                "resets_at": int((self.now + timedelta(hours=4)).timestamp()),
                            },
                            "secondary": {
                                "used_percent": 15,
                                "window_minutes": 10080,
                                "resets_at": int((self.now + timedelta(days=6)).timestamp()),
                            },
                            "credits": {"has_credits": False, "unlimited": False, "balance": None},
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )

            # 1. Mock stdio JSON-RPC app-server succeeds live
            fake_codex = tmp_path / "codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    if msg.get('id') == 1:\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':1,'result':{}}), flush=True)\n"
                "    elif msg.get('id') == 2:\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':2,'result':{'rateLimits':{'limitId':'codex','planType':'business','primary':{'usedPercent':19,'windowDurationMins':300,'resetsAt':1781539200},'credits':{'hasCredits':True,'unlimited':True,'balance':None}}}}), flush=True)\n"
                "        break\n",
                encoding="utf-8",
            )
            fake_codex.chmod(stat.S_IRWXU)
            live_card = USAGE.collect_codex_usage(
                {"id": "codex-work", "label": "codex-work", "provider": "codex", "binary": str(fake_codex), "codex_home": str(codex_home)},
                now=self.now,
            )
            self.assertEqual(live_card["source"], "cli_live")
            self.assertEqual(live_card["windows"][0]["used_pct"], 19.0)

            # 2. Failing RPC automatically falls back to local rollout cache
            broken_codex = tmp_path / "broken-codex"
            broken_codex.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            broken_codex.chmod(stat.S_IRWXU)
            fb_card = USAGE.collect_codex_usage(
                {"id": "codex-work", "label": "codex-work", "provider": "codex", "binary": str(broken_codex), "codex_home": str(codex_home)},
                now=self.now,
            )
            self.assertEqual(fb_card["source"], "rollout_cache")
            self.assertEqual(fb_card["freshness"], "aging")
            self.assertEqual(fb_card["windows"][0]["used_pct"], 33.0)

    def test_default_usage_accounts_discovery_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude-work").mkdir()
            (home / ".claude.json").write_text("{}", encoding="utf-8")
            (home / ".local/bin").mkdir(parents=True)
            agy_stub = home / ".local/bin/agy"
            agy_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            agy_stub.chmod(stat.S_IRWXU)
            (home / ".codex").mkdir()

            old_path = os.environ.get("PATH")
            try:
                os.environ["PATH"] = "/nonexistent"
                specs = USAGE.default_usage_accounts(home=home)
            finally:
                if old_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old_path
            self.assertEqual([s["id"] for s in specs], ["claude-work", "claude-personal", "agy-work", "codex-work"])

    def test_pr283_review_regressions_iso_claude_extra_agy_zero_codex_precedence_and_rollouts(self):
        # #290: Python 3.9 ISO-8601 parser handles RFC3339Nano, 1-2 digit fractions, lowercase z, compact offsets
        expected = datetime(2026, 6, 15, 16, 0, 0, 123456, tzinfo=timezone.utc)
        self.assertEqual(USAGE.parse_iso_utc("2026-06-15T16:00:00.123456789Z"), expected)
        self.assertEqual(
            USAGE.parse_iso_utc("2026-06-15T16:00:00.5z"),
            datetime(2026, 6, 15, 16, 0, 0, 500000, tzinfo=timezone.utc),
        )
        self.assertEqual(
            USAGE.parse_iso_utc("2026-06-15T09:00:00-0700"),
            datetime(2026, 6, 15, 16, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(USAGE.parse_iso_utc("2026-06-15T16:00:00"))  # naive rejected

        # #293: disabled or exhausted Claude extra_usage must NOT promote healthy or elapsed accounts to at_limit
        disabled_extra = {
            "cachedUsageUtilization": {
                "fetchedAtMs": (self.now - timedelta(minutes=1)).timestamp() * 1000,
                "utilization": {
                    "limits": [
                        {"kind": "session", "is_active": True, "percent": 10, "resets_at": (self.now + timedelta(hours=4)).isoformat()}
                    ],
                    "extra_usage": {"is_enabled": False, "disabled_reason": "out_of_credits"},
                },
            }
        }
        card_dis = USAGE.parse_claude_usage_payload(disabled_extra, account_id="claude-work", label="claude-work", now=self.now)
        self.assertEqual(card_dis["status"], "ok")
        self.assertEqual(card_dis["tone"], "green")
        self.assertFalse(card_dis["credits"]["limit_reached"])
        self.assertEqual(card_dis["credits"]["summary"], "Extra usage: off · out of credits")

        plain_disabled_extra = {
            "cachedUsageUtilization": {
                "fetchedAtMs": (self.now - timedelta(minutes=1)).timestamp() * 1000,
                "utilization": {
                    "limits": [
                        {"kind": "session", "is_active": True, "percent": 10, "resets_at": (self.now + timedelta(hours=4)).isoformat()}
                    ],
                    "extra_usage": {"is_enabled": False},
                },
            }
        }
        card_plain_dis = USAGE.parse_claude_usage_payload(plain_disabled_extra, account_id="claude-work", label="claude-work", now=self.now)
        self.assertEqual(card_plain_dis["credits"]["summary"], "Extra usage: off")

        enabled_exhausted_with_headroom = {
            "cachedUsageUtilization": {
                "fetchedAtMs": (self.now - timedelta(minutes=1)).timestamp() * 1000,
                "utilization": {
                    "limits": [
                        {"kind": "session", "is_active": True, "percent": 15, "resets_at": (self.now + timedelta(hours=4)).isoformat()}
                    ],
                    "extra_usage": {"is_enabled": True, "spend_limit_reached": True, "credits_can_pay": "no"},
                },
            }
        }
        card_head = USAGE.parse_claude_usage_payload(enabled_exhausted_with_headroom, account_id="claude-work", label="claude-work", now=self.now)
        self.assertEqual(card_head["status"], "ok")
        self.assertEqual(card_head["tone"], "green")
        self.assertTrue(card_head["credits"]["limit_reached"])

        # #286: /usage in missing-cache guidance note must not be redacted to [path]
        missing_cache = USAGE.parse_claude_usage_payload({}, account_id="claude-work", label="claude-work", now=self.now)
        self.assertIn("/usage", missing_cache["note"])
        self.assertNotIn("[path]", missing_cache["note"])

        # #294: AGY zero credit_amount preserved; empty quota + claimable_count 0 stays No Quota Summary
        agy_zero_cred = USAGE.parse_agy_usage_output(
            json.dumps({"plan_name": "Pro", "groups": [], "credits": {"credit_amount": 0}}),
            "", 0, now=self.now,
        )
        self.assertEqual(agy_zero_cred["credits"]["balance"], "0")
        self.assertFalse(agy_zero_cred["credits"]["has_credits"])
        self.assertIn("AI credits: 0", agy_zero_cred["credits"]["summary"])

        agy_empty_zero_resets = USAGE.parse_agy_usage_output(
            json.dumps({"plan_name": "Enterprise", "groups": [], "banked_resets": {"claimable_count": 0}}),
            "", 0, now=self.now,
        )
        self.assertEqual(agy_empty_zero_resets["status"], "unavailable")
        self.assertEqual(agy_empty_zero_resets["status_label"], "No Quota Summary")
        self.assertEqual(agy_empty_zero_resets["tone"], "blue")

        # #297: normalize_usage_account handles non-list windows and clears elapsed at_limit cards
        bad_wins = USAGE.normalize_usage_account(
            {"id": "claude-work", "provider": "claude", "windows": 123, "source": "snapshot"},
            now=self.now,
        )
        self.assertEqual(bad_wins["windows"], [])
        elapsed_at_limit = USAGE.normalize_usage_account(
            {
                "id": "claude-work",
                "provider": "claude",
                "status": "at_limit",
                "source": "local_cache",
                "observed_at": (self.now - timedelta(hours=3)).isoformat(),
                "windows": [
                    {"id": "session", "label": "5h Session", "kind": "session", "used_pct": 100, "resets_at": (self.now - timedelta(minutes=10)).isoformat()}
                ],
            },
            now=self.now,
        )
        self.assertEqual(elapsed_at_limit["status"], "stale")
        self.assertEqual(elapsed_at_limit["status_label"], "Reset Elapsed")
        self.assertEqual(elapsed_at_limit["tone"], "slate")

        # #287 & #288 & #285: Codex live at_limit RPC is NOT overwritten by stale rollout cache;
        # rollout fallback finds active multi-day session sorted globally by mtime
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home = tmp_path / ".codex"
            old_day = codex_home / "sessions/2026/06/10"
            new_day = codex_home / "sessions/2026/06/15"
            old_day.mkdir(parents=True)
            new_day.mkdir(parents=True)

            # Active multi-day rollout started 5 days ago, updated most recently (highest mtime)
            active_old = old_day / "rollout-2026-06-10T08-00-00-active.jsonl"
            active_old.write_text(
                json.dumps({
                    "timestamp": "2026-06-15T11:58:00.123456789Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "plan_type": "plus",
                            "primary": {"used_percent": 44, "window_minutes": 300, "resets_at": int((self.now + timedelta(hours=3)).timestamp())},
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )
            # 10 newer-day empty sessions with older mtimes than active_old
            t_older = self.now.timestamp() - 600
            for idx in range(10):
                empty_r = new_day / f"rollout-2026-06-15T11-0{idx % 10}-00-empty-{idx}.jsonl"
                empty_r.write_text(json.dumps({"type": "session_meta", "payload": {}}) + "\n", encoding="utf-8")
                os.utime(empty_r, (t_older - idx, t_older - idx))
            os.utime(active_old, (self.now.timestamp() - 10, self.now.timestamp() - 10))

            fb = USAGE.collect_codex_rollout_usage(codex_home, now=self.now)
            self.assertIsNotNone(fb)
            self.assertEqual(fb["windows"][0]["used_pct"], 44.0)

            # Live at_limit RPC (no windows, spendControlReached=True) must NOT be overwritten by active_old rollout
            fake_codex_limit = tmp_path / "codex-limit"
            fake_codex_limit.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    if msg.get('id') == 1:\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':1,'result':{}}), flush=True)\n"
                "    elif msg.get('id') == 2:\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':2,'result':{'ordinaryUsageAllowed':False,'rateLimits':{'limitId':'codex','planType':'business','primary':None,'secondary':None,'credits':{'hasCredits':False,'unlimited':False,'balance':'0'},'spendControlReached':True,'rateLimitReachedType':'workspace_member_usage_limit_reached'}}}), flush=True)\n"
                "        break\n",
                encoding="utf-8",
            )
            fake_codex_limit.chmod(stat.S_IRWXU)
            live_lim = USAGE.collect_codex_usage(
                {"id": "codex-work", "label": "codex-work", "provider": "codex", "binary": str(fake_codex_limit), "codex_home": str(codex_home), "mode": "auto"},
                now=self.now,
            )
            self.assertEqual(live_lim["source"], "cli_live")
            self.assertEqual(live_lim["status"], "at_limit")
            self.assertEqual(live_lim["tone"], "red")
            self.assertTrue(live_lim["account_limit_reached"])

    def test_claude_merges_limits_with_top_level_windows_and_deduplicates(self):
        # Hybrid Claude Code v2.1+ payload: limits[] has scoped Fable, top-level has seven_day & five_hour
        hybrid = {
            "oauthAccount": {"accountUuid": "acct-1", "billingType": "stripe_subscription"},
            "cachedUsageUtilization": {
                "accountUuid": "acct-1",
                "fetchedAtMs": (self.now - timedelta(minutes=1)).timestamp() * 1000,
                "utilization": {
                    "five_hour": {"utilization": 8, "resets_at": (self.now + timedelta(hours=4)).isoformat()},
                    "seven_day": {"utilization": 15, "resets_at": (self.now + timedelta(days=6)).isoformat()},
                    "limits": [
                        {
                            "kind": "weekly_scoped",
                            "is_active": True,
                            "scope": {"model": {"display_name": "Fable"}, "surface": None},
                            "percent": 21,
                            "resets_at": (self.now + timedelta(days=6)).isoformat(),
                        }
                    ],
                    "extra_usage": {"is_enabled": False},
                },
            },
        }
        card = USAGE.parse_claude_usage_payload(hybrid, account_id="claude-work", label="claude-work", now=self.now)
        self.assertIsNone(card["plan"])  # raw stripe_subscription suppressed
        self.assertEqual([w["label"] for w in card["windows"]], ["5h Session", "7d All Models", "7d Fable"])
        self.assertEqual([w["used_pct"] for w in card["windows"]], [8.0, 15.0, 21.0])

        # Overlapping payload: limits[] wins and top-level buckets are NOT duplicated
        overlapping = {
            "oauthAccount": {"planTier": "max_20x"},
            "cachedUsageUtilization": {
                "fetchedAtMs": (self.now - timedelta(minutes=1)).timestamp() * 1000,
                "utilization": {
                    "five_hour": {"utilization": 99, "resets_at": (self.now + timedelta(hours=1)).isoformat()},
                    "seven_day": {"utilization": 99, "resets_at": (self.now + timedelta(days=2)).isoformat()},
                    "seven_day_sonnet": {"utilization": 99, "resets_at": (self.now + timedelta(days=2)).isoformat()},
                    "limits": [
                        {"kind": "session", "is_active": True, "percent": 40, "resets_at": (self.now + timedelta(hours=3)).isoformat()},
                        {"kind": "weekly_all", "is_active": True, "percent": 55, "resets_at": (self.now + timedelta(days=4)).isoformat()},
                        {"kind": "weekly_scoped", "is_active": True, "scope": {"model": {"display_name": "Sonnet"}}, "percent": 70, "resets_at": (self.now + timedelta(days=4)).isoformat()},
                    ],
                },
            },
        }
        dedup = USAGE.parse_claude_usage_payload(overlapping, account_id="claude-work", label="claude-work", now=self.now)
        self.assertEqual(dedup["plan"], "Max 20x")
        self.assertEqual([w["label"] for w in dedup["windows"]], ["5h Session", "7d All Models", "7d Sonnet"])
        self.assertEqual([w["used_pct"] for w in dedup["windows"]], [40.0, 55.0, 70.0])

    def test_claude_auth_status_plan_fallback_and_cli_env_scoping(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            work_dir = home / ".claude-work"
            work_dir.mkdir()
            (home / ".claude").mkdir()
            (work_dir / ".claude.json").write_text(
                json.dumps({"oauthAccount": {"billingType": "stripe_subscription"}}),
                encoding="utf-8",
            )
            (home / ".claude.json").write_text(
                json.dumps({"oauthAccount": {"billingType": "stripe_subscription"}}),
                encoding="utf-8",
            )
            fake_claude = home / ".local/bin/claude"
            fake_claude.parent.mkdir(parents=True)
            fake_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "if sys.argv[1:4] == ['auth', 'status', '--json']:\n"
                "    cfg = os.environ.get('CLAUDE_CONFIG_DIR', '')\n"
                "    tier = 'max_20x' if cfg.endswith('.claude-work') else 'max_5x'\n"
                "    print(json.dumps({'loggedIn': True, 'email': 'secret@example.invalid', 'orgName': 'SecretOrg', 'planTier': tier, 'subscriptionType': 'max'}))\n",
                encoding="utf-8",
            )
            fake_claude.chmod(stat.S_IRWXU)

            work_spec = {"id": "claude-work", "provider": "claude", "config_dir": str(work_dir)}
            pers_spec = {"id": "claude-personal", "provider": "claude", "config_dir": str(home / ".claude"), "config_file": str(home / ".claude.json")}

            work_card = USAGE.collect_claude_usage(work_spec, now=self.now, home=home)
            pers_card = USAGE.collect_claude_usage(pers_spec, now=self.now, home=home)

            self.assertEqual(work_card["plan"], "Max 20x")
            self.assertEqual(pers_card["plan"], "Max 5x")
            self.assertNotIn("secret@example.invalid", json.dumps(work_card))
            self.assertNotIn("SecretOrg", json.dumps(work_card))

    def test_agy_login_status_enriches_no_quota_summary_without_pii(self):
        plan, note = USAGE.parse_agy_login_status(
            "Signed in as person@secret.invalid (Google Cloud / Enterprise, project: my-org-gcp-proj, tier: gcp-ge-standard-tier).\n"
        )
        self.assertEqual(plan, "Gemini Enterprise Standard")
        self.assertIn("Google Cloud Console", note)
        self.assertNotIn("person@secret.invalid", plan + note)
        self.assertNotIn("my-org-gcp-proj", plan + note)

        self.assertEqual(USAGE.parse_agy_login_status("Signed in as a@b.invalid (unknown-mode, project: leak).\n"), (None, None))
        self.assertEqual(USAGE.parse_agy_login_status("Not currently signed in.\n"), (None, None))

        with tempfile.TemporaryDirectory() as tmp:
            fake_agy = Path(tmp) / "agy"
            fake_agy.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "usage" ]; then\n'
                '  echo "Error: no quota summary is available for this account" >&2\n'
                "  exit 1\n"
                'elif [ "$1" = "login" ] && [ "$2" = "--status" ]; then\n'
                '  echo "Signed in as user@secret.invalid (Google Cloud / Enterprise, project: secret-proj-42, tier: gcp-ge-standard-tier)."\n'
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            fake_agy.chmod(stat.S_IRWXU)
            card = USAGE.collect_agy_usage(
                {"id": "agy-work", "label": "agy-work", "provider": "agy", "binary": str(fake_agy)},
                now=self.now,
            )
            serialized = json.dumps(card)
            self.assertEqual(card["status"], "unavailable")
            self.assertEqual(card["status_label"], "No Quota Summary")
            self.assertEqual(card["tone"], "blue")
            self.assertEqual(card["error"], "agy_no_quota_summary")
            self.assertEqual(card["plan"], "Gemini Enterprise Standard")
            self.assertIn("Google Cloud Console", card["note"])
            self.assertNotIn("user@secret.invalid", serialized)
            self.assertNotIn("secret-proj-42", serialized)

    def test_refresh_claude_usage_cache_updates_and_aborts_on_trust_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            work_dir = home / ".claude-work"
            work_dir.mkdir()
            profile_json = work_dir / ".claude.json"
            profile_json.write_text(json.dumps({"oauthAccount": {"planTier": "max_20x"}}), encoding="utf-8")

            # 1. Stub that populates cachedUsageUtilization on /usage
            ok_stub = home / "claude-ok"
            ok_stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys, time\n"
                "if sys.argv[1:4] == ['auth', 'status', '--json']:\n"
                "    print(json.dumps({'loggedIn': True, 'planTier': 'max_20x'}))\n"
                "    sys.exit(0)\n"
                "print('Claude Code stub ready', flush=True)\n"
                "for line in sys.stdin:\n"
                "    if '/usage' in line:\n"
                "        p = os.path.join(os.environ['CLAUDE_CONFIG_DIR'], '.claude.json')\n"
                "        with open(p, 'w', encoding='utf-8') as f:\n"
                "            json.dump({\n"
                "                'oauthAccount': {'planTier': 'max_20x'},\n"
                "                'cachedUsageUtilization': {\n"
                "                    'fetchedAtMs': time.time() * 1000,\n"
                "                    'utilization': {\n"
                "                        'seven_day': {'utilization': 15, 'resets_at': '2099-01-05T07:00:00Z'},\n"
                "                        'limits': [{'kind': 'weekly_scoped', 'is_active': True, 'scope': {'model': {'display_name': 'Fable'}}, 'percent': 21, 'resets_at': '2099-01-05T07:00:00Z'}]\n"
                "                    }\n"
                "                }\n"
                "            }, f)\n"
                "        print('Usage refreshed', flush=True)\n"
                "        time.sleep(2)\n"
                "        break\n",
                encoding="utf-8",
            )
            ok_stub.chmod(stat.S_IRWXU)
            spec = {"id": "claude-work", "provider": "claude", "config_dir": str(work_dir), "binary": str(ok_stub)}
            res = USAGE.refresh_claude_usage_cache(spec, cwd=str(home), timeout=10.0, home=home)
            self.assertTrue(res["ok"])
            self.assertTrue(res["updated"])
            self.assertEqual([w["label"] for w in res["card"]["windows"]], ["7d All Models", "7d Fable"])
            self.assertEqual(res["card"]["plan"], "Max 20x")

            # 2. Stub that shows a workspace trust prompt -> must abort without answering
            trust_stub = home / "claude-trust"
            trust_stub.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "print('Do you trust the files in this folder? Yes, I trust this folder', flush=True)\n"
                "time.sleep(10)\n",
                encoding="utf-8",
            )
            trust_stub.chmod(stat.S_IRWXU)
            trust_spec = {"id": "claude-work", "provider": "claude", "config_dir": str(work_dir), "binary": str(trust_stub)}
            trust_res = USAGE.refresh_claude_usage_cache(trust_spec, cwd=str(home), timeout=6.0, home=home)
            self.assertFalse(trust_res["ok"])
            self.assertEqual(trust_res["error"], "claude_trust_prompt_required")

            # 3. Invalid cwd rejected before spawning PTY
            bad_cwd = USAGE.refresh_claude_usage_cache(spec, cwd=str(home / "no-such-dir"), timeout=6.0, home=home)
            self.assertFalse(bad_cwd["ok"])
            self.assertEqual(bad_cwd["error"], "invalid_cwd")


if __name__ == "__main__":
    unittest.main()
