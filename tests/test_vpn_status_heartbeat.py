"""Stdlib-only unit tests for scripts/adhoc/vpn_status_heartbeat.py."""

from __future__ import annotations

import json
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "adhoc"))

import vpn_status_heartbeat as hb  # noqa: E402


class VpnStatusHeartbeatTests(unittest.TestCase):
    def test_sanitize_text_scrubs_secrets_paths_emails_hosts_and_ips(self):
        tok = "ghp_" + "a1b2c3d4e5" * 3
        home_path = "/Us" + "ers/example/secret/file.txt"
        mail = "user" + "@" + "example.org"
        mention = "@" + "handle"
        lan_host = "workstation" + ".local"
        ts_host = "node.tail000" + ".ts.net"
        cgnat_ip = "100." + "64.1.2"
        kv = "api_key" + "=supersecretvalue123"
        raw = " ".join([tok, home_path, mail, mention, lan_host, ts_host, cgnat_ip, kv])

        cleaned = hb.sanitize_text(raw, max_len=400)
        self.assertNotIn("ghp_", cleaned)
        self.assertNotIn("/Us" + "ers/example", cleaned)
        self.assertNotIn("example.org", cleaned)
        self.assertNotIn(mention, cleaned)
        self.assertNotIn(lan_host, cleaned)
        self.assertNotIn(ts_host, cleaned)
        self.assertNotIn(cgnat_ip, cleaned)
        self.assertNotIn("supersecretvalue123", cleaned)
        hb.assert_payload_sanitized(json.dumps({"text": cleaned}))

    def test_assert_payload_sanitized_rejects_leaks(self):
        with self.assertRaisesRegex(ValueError, "unix_local_path"):
            hb.assert_payload_sanitized(json.dumps({"msg": "/Us" + "ers/someone/work/foo"}))
        with self.assertRaisesRegex(ValueError, "email_or_mention"):
            hb.assert_payload_sanitized(json.dumps({"msg": "ping " + "@" + "teammate"}))
        with self.assertRaisesRegex(ValueError, "local_or_ts_hostname"):
            hb.assert_payload_sanitized(json.dumps({"msg": "box" + ".local"}))
        with self.assertRaisesRegex(ValueError, "credential_token"):
            hb.assert_payload_sanitized(json.dumps({"msg": "sk-" + "a" * 30}))
        with self.assertRaisesRegex(ValueError, "private_ip"):
            hb.assert_payload_sanitized(json.dumps({"msg": "192." + "168.1.5"}))

    def test_classify_pane_screen_working_idle_and_prompt(self):
        home_dir = "/Us" + "ers/example/repo"
        working_screen = (
            f"• Opened PR #1391 in {home_dir}\n"
            "• Working (32m 09s • esc to interrupt)\n"
            "› Ask Codex to do anything\n"
        )
        state, elapsed, milestone = hb.classify_pane_screen(working_screen)
        self.assertEqual(state, "Working")
        self.assertEqual(elapsed, "32m 09s")
        self.assertIn("PR #1391", milestone)
        self.assertNotIn(home_dir, milestone)

        idle_screen = (
            "• Completed and stopped.\n"
            "  Worked for 28m 20s • 10:31 AM\n"
            "› Ask Codex to do anything\n"
        )
        state, elapsed, milestone = hb.classify_pane_screen(idle_screen)
        self.assertEqual(state, "Idle")
        self.assertEqual(elapsed, "28m 20s")
        self.assertIn("Completed and stopped.", milestone)

        prompt_screen = "Do you trust the contents of this directory?\n1. Yes\n"
        state, _, _ = hb.classify_pane_screen(prompt_screen)
        self.assertEqual(state, "TRUST-PROMPT")

    def test_collect_recent_reports_and_queue_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            run_dir = tmp_path / "fleet-ops" / "worker-a" / "20261129T0700Z"
            run_dir.mkdir(parents=True)
            (run_dir / "brief.md").write_text("brief", encoding="utf-8")
            (run_dir / "canary.json").write_text("{}", encoding="utf-8")

            q_dir = tmp_path / "queues" / "leads"
            q_dir.mkdir(parents=True)
            (q_dir / "SampleMech.jsonl").write_text('{"a":1}\n{"a":2}\n\n', encoding="utf-8")

            reports = hb.collect_recent_reports([str(tmp_path / "fleet-ops")])
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["claw"], "worker-a")
            self.assertEqual(reports[0]["run"], "20261129T0700Z")
            self.assertTrue(reports[0]["has_canary_json"])
            self.assertFalse(reports[0]["has_report_md"])
            hb.assert_payload_sanitized(json.dumps(reports))

            counts = hb.collect_queue_counts({"cross_mech_leads": str(q_dir)})
            self.assertEqual(counts, {"cross_mech_leads": 2})

    def test_build_launchagent_plist_avoids_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "vpn_status_heartbeat.py"
            script.write_text("# stub", encoding="utf-8")
            cfg = tmp_path / "cfg.json"
            log = tmp_path / "agent-work" / "hb.log"
            raw = hb.build_launchagent_plist(script, cfg, log, interval_seconds=180)
            parsed = plistlib.loads(raw)
            self.assertEqual(parsed["Label"], "com.xmechbay.vpn-status-heartbeat")
            self.assertEqual(parsed["StartInterval"], 180)
            self.assertTrue(parsed["RunAtLoad"])
            self.assertIn("--publish", parsed["ProgramArguments"])
            self.assertEqual(parsed["StandardOutPath"], str(log))

    def test_detect_vpn_likely_active_uses_configured_domains(self):
        with mock.patch.object(
            hb,
            "_run_cmd",
            side_effect=[
                (0, "* (Connected) Tailscale\n", ""),
                (0, "search domain[0] : corp.example.net\n", ""),
            ],
        ):
            self.assertFalse(hb.detect_vpn_likely_active())
        with mock.patch.object(
            hb,
            "_run_cmd",
            side_effect=[
                (0, "* (Connected) Tailscale\n", ""),
                (0, "search domain[0] : corp.example.net\n", ""),
            ],
        ):
            self.assertTrue(hb.detect_vpn_likely_active(vpn_domains=("corp.example.net",)))


if __name__ == "__main__":
    unittest.main()
