"""Stdlib-only unit tests for scripts/adhoc/vpn_status_heartbeat.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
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
    def test_sanitize_text_scrubs_secrets_paths_emails_hosts_ips_and_domains(self):
        tok = "ghp_" + "a1b2c3d4e5" * 3
        jwt = "eyJ" + "abc123def456" + ".eyJ" + "ghi789jkl012" + "." + "sig1234567890"
        auth = "Authorization: Bearer " + "secretTok987654321"
        url_creds = "https://devuser:" + "pass1234" + "@git.example.test/repo"
        ssh_target = "devuser" + "@buildbox"
        home_path = "/Us" + "ers/example/secret/file.txt"
        win_path = "C:\\Us" + "ers\\example\\secret.txt"
        mail = "user" + "@" + "example.org"
        mention = "@" + "handle"
        lan_host = "workstation" + ".local"
        ts_host = "node.tail000" + ".ts.net"
        cgnat_ip = "100." + "64.1.2"
        ipv6_ula = "fd7a:" + "115c:a1e0::1"
        kv = "api_key" + "=supersecretvalue123"
        pgp = "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----"
        ansi = "\x1b[38:2::255:0:0mhello\x1b[0m \x1b]8;;https://example.test\x07link\x1b]8;;\x07"
        raw = " ".join(
            [
                tok,
                jwt,
                auth,
                url_creds,
                ssh_target,
                home_path,
                win_path,
                mail,
                mention,
                lan_host,
                ts_host,
                cgnat_ip,
                ipv6_ula,
                kv,
                pgp,
                ansi,
                "corp.example.net",
            ]
        )

        cleaned = hb.sanitize_text(raw, max_len=1000, vpn_domains=("corp.example.net",))
        for banned in (
            "ghp_",
            "eyJ",
            "secretTok987654321",
            "devuser",
            "pass1234",
            "buildbox",
            "/Us" + "ers/example",
            "C:\\Us" + "ers",
            "example.org",
            mention,
            lan_host,
            ts_host,
            cgnat_ip,
            "fd7a:",
            "supersecretvalue123",
            "PRIVATE KEY",
            "\x1b",
            "corp.example.net",
        ):
            self.assertNotIn(banned, cleaned)
        hb.assert_payload_sanitized(json.dumps({"text": cleaned}), vpn_domains=("corp.example.net",))

    def test_host_regex_preserves_local_dot_json_filenames(self):
        cleaned = hb.sanitize_text("Updated settings.local.json cleanly", max_len=120)
        self.assertIn("settings.local.json", cleaned)
        hb.assert_payload_sanitized(json.dumps({"msg": cleaned}))

    def test_assert_payload_sanitized_rejects_all_leak_classes(self):
        cases = [
            ("unix_local_path", "/Us" + "ers/someone/work/foo"),
            ("win_local_path", "C:\\Us" + "ers\\someone\\foo.txt"),
            ("email_or_userhost", "ping " + "@" + "teammate"),
            ("email_or_userhost", "ssh dev" + "@box1"),
            ("local_or_ts_hostname", "box" + ".local"),
            ("credential_token", "sk-" + "a" * 30),
            ("auth_header", "Bearer " + "mytoken123456"),
            ("secret_assignment", "password" + "=supersecret123"),
            ("ipv4_address", "192." + "168.1.5"),
            ("ipv6_address", "fe80:" + ":1234:5678"),
            ("url_userinfo", "https://user:" + "pw@host/path"),
        ]
        for expected_err, sample in cases:
            with self.assertRaisesRegex(ValueError, expected_err):
                hb.assert_payload_sanitized(json.dumps({"msg": sample}))
        with self.assertRaisesRegex(ValueError, "vpn_domain"):
            hb.assert_payload_sanitized(
                json.dumps({"msg": "corp.example.net"}), vpn_domains=("corp.example.net",)
            )
        with self.assertRaisesRegex(ValueError, "forbidden_literal"):
            hb.assert_payload_sanitized(
                json.dumps({"msg": "abcd1234" * 4}), forbidden_literals=("abcd1234" * 4,)
            )

    def test_validate_filename_rejects_hostnames_and_traversal(self):
        self.assertEqual(hb.validate_filename("intel-status.json"), "intel-status.json")
        for bad in ("", "../evil.json", "dir/file.json", "box" + ".local" + "-status.json", "a..b.json"):
            with self.assertRaises(ValueError):
                hb.validate_filename(bad)

    def test_classify_pane_screen_working_idle_prompt_and_no_user_prompt_echo(self):
        home_dir = "/Us" + "ers/example/repo"
        # Incidental prompt wording earlier in output must not override active Working line.
        working_screen = (
            "diff: added check for authentication required\n"
            f"• Opened PR #42 in {home_dir}\n"
            "• Working (05m 00s • esc to interrupt)\n"
            "› Ask Codex to do anything\n"
        )
        state, elapsed, milestone = hb.classify_pane_screen(working_screen)
        self.assertEqual(state, "Working")
        self.assertEqual(elapsed, "05m 00s")
        self.assertIn("PR #42", milestone)
        self.assertNotIn(home_dir, milestone)

        idle_screen = (
            "› private user prompt text that must not become milestone\n"
            "• Completed and stopped.\n"
            "  Worked for 04m 10s • 09:00 AM\n"
            "› Ask Codex to do anything\n"
        )
        state, elapsed, milestone = hb.classify_pane_screen(idle_screen)
        self.assertEqual(state, "idle")
        self.assertEqual(elapsed, "04m 10s")
        self.assertEqual(milestone, "Completed and stopped.")

        prompt_screen = "Do you trust the contents of this directory?\n1. Yes\n"
        state, _, _ = hb.classify_pane_screen(prompt_screen)
        self.assertEqual(state, "TRUST-PROMPT")

    def test_collect_recent_reports_flat_layout_never_leaks_parent_username(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fake_os_username"
            flat_root = fake_home / "reports"
            run_dir = flat_root / "20261129T0700Z"
            run_dir.mkdir(parents=True)
            (run_dir / "brief.md").write_text("brief", encoding="utf-8")
            (run_dir / "canary.json").write_text("{}", encoding="utf-8")

            reports = hb.collect_recent_reports([str(flat_root)])
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["claw"], "reports")
            self.assertNotIn("fake_os_username", json.dumps(reports))
            self.assertTrue(reports[0]["has_canary_json"])
            self.assertFalse(reports[0]["has_report_md"])
            hb.assert_payload_sanitized(json.dumps(reports))

    def test_collect_queue_counts_sanitizes_keys_and_skips_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            q_dir = Path(tmp) / "queues"
            q_dir.mkdir(parents=True)
            (q_dir / "SampleMech.jsonl").write_text('{"a":1}\n{"a":2}\n\n', encoding="utf-8")
            (q_dir / "dir_named.jsonl").mkdir()

            counts = hb.collect_queue_counts({"leads_for_box" + ".local": str(q_dir)})
            self.assertEqual(counts, {"leads_for_[HOST]": 2})
            hb.assert_payload_sanitized(json.dumps(counts))

    def test_build_launchagent_plist_resolves_paths_and_rejects_tmp_and_bad_interval(self):
        self.assertNotIn("/tmp", str(hb.DEFAULT_LOG_PATH))
        with tempfile.TemporaryDirectory() as tmp:
            # Put test files under a non-/tmp parent by using REPO_ROOT/.temp if needed,
            # or verify rejection of /tmp explicitly and acceptance of a non-/tmp log path.
            non_tmp_log = REPO_ROOT / ".temp" / "test-hb.log"
            script = Path(tmp) / "vpn_status_heartbeat.py"
            cfg = Path(tmp) / "cfg.json"
            raw = hb.build_launchagent_plist(script, cfg, non_tmp_log, interval_seconds=180)
            parsed = plistlib.loads(raw)
            self.assertEqual(parsed["Label"], "com.xmechbay.vpn-status-heartbeat")
            self.assertEqual(parsed["StartInterval"], 180)
            self.assertTrue(Path(parsed["ProgramArguments"][1]).is_absolute())
            self.assertTrue(Path(parsed["ProgramArguments"][3]).is_absolute())
            self.assertEqual(parsed["StandardOutPath"], str(non_tmp_log.resolve()))

            with self.assertRaisesRegex(ValueError, "/tmp"):
                hb.build_launchagent_plist(script, cfg, Path("/tmp/bad.log"), interval_seconds=180)
            with self.assertRaisesRegex(ValueError, "interval_seconds"):
                hb.build_launchagent_plist(script, cfg, non_tmp_log, interval_seconds=0)

    def test_load_config_enforces_0600_and_validates_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "hb.json"
            cfg_path.write_text(json.dumps({"gist_id": "a" * 32}), encoding="utf-8")
            os.chmod(cfg_path, 0o644)
            with self.assertRaises(PermissionError):
                hb.load_config(cfg_path)

            os.chmod(cfg_path, 0o600)
            self.assertEqual(hb.load_config(cfg_path)["gist_id"], "a" * 32)

            cfg_path.write_text(json.dumps({"report_roots": "~/scalar-string"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "report_roots"):
                hb.load_config(cfg_path)

            cfg_path.write_text(json.dumps({"vpn_domains": "corp.example.net"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "vpn_domains"):
                hb.load_config(cfg_path)

    def test_collect_tmux_sessions_reports_unavailable_when_missing(self):
        with mock.patch.object(hb, "_find_binary", return_value=None):
            status, sessions = hb.collect_tmux_sessions()
            self.assertEqual(status, "unavailable")
            self.assertEqual(sessions, [])

    def test_detect_vpn_likely_active_handles_missing_scutil_and_domains(self):
        with mock.patch.object(hb, "_run_cmd", return_value=(127, "", "not found")):
            self.assertIsNone(hb.detect_vpn_likely_active())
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

    def test_format_read_report_handles_malformed_and_naive_timestamps(self):
        out_none = hb.format_read_report({"host_label": "h1", "collected_at_utc": None})
        self.assertIn("Host: h1 | Collected: unknown", out_none)
        out_naive = hb.format_read_report({"host_label": "h1", "collected_at_utc": "2026-11-29T00:00:00"})
        self.assertIn("Host: h1 | Collected: 2026-11-29T00:00:00", out_naive)

    def test_cli_session_prefix_overrides_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "hb.json"
            cfg_path.write_text(json.dumps({"session_prefix": "from-cfg-"}), encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            buf = io.StringIO()
            with mock.patch.object(hb, "collect_heartbeat", return_value={"sessions": []}) as mocked:
                with contextlib.redirect_stdout(buf):
                    rc = hb.main(["--config", str(cfg_path), "--session-prefix", "from-cli-", "--dry-run"])
                self.assertEqual(rc, 0)
                self.assertEqual(mocked.call_args.kwargs["session_prefix"], "from-cli-")
                self.assertEqual(json.loads(buf.getvalue()), {"sessions": []})

    def test_round2_regressions_subdomains_ipv6_url_userinfo_and_json_secret_keys(self):
        # Subdomains and <domain>-status.json filenames must be scrubbed/rejected.
        cleaned_sub = hb.sanitize_text(
            "hit git.corp.example.net cleanly", vpn_domains=("corp.example.net",)
        )
        self.assertNotIn("corp.example.net", cleaned_sub)
        hb.assert_payload_sanitized(json.dumps({"m": cleaned_sub}), vpn_domains=("corp.example.net",))
        with self.assertRaisesRegex(ValueError, "vpn_domain"):
            hb.validate_filename("sub.corp.example.net-status.json", vpn_domains=("corp.example.net",))

        # IPv6 URL credentials and truncated URL credentials must sanitize without self-DoS.
        ipv6_url = "https://devuser:" + "pass1234" + "@[fd7a:" + "115c:a1e0::1]/repo"
        trunc_url = "https://devuser:" + "pass1234" + "@"
        for sample in (ipv6_url, trunc_url):
            cleaned = hb.sanitize_text(sample, max_len=200)
            self.assertNotIn("devuser", cleaned)
            self.assertNotIn("pass1234", cleaned)
            hb.assert_payload_sanitized(json.dumps({"u": cleaned}))

        # Quoted JSON/dict secret keys (both raw and JSON-escaped) must be scrubbed and blocked.
        json_secret = '{"' + "api_key" + '": "supersecretvalue123"}'
        cleaned_json = hb.sanitize_text(json_secret, max_len=200)
        self.assertNotIn("supersecretvalue123", cleaned_json)
        hb.assert_payload_sanitized(json.dumps({"s": cleaned_json}))
        with self.assertRaisesRegex(ValueError, "secret_assignment"):
            hb.assert_payload_sanitized(json_secret)
        with self.assertRaisesRegex(ValueError, "secret_assignment"):
            hb.assert_payload_sanitized(json.dumps({"nested": json_secret}))

        # Compressed global IPv6 with >1 trailing group and trailing :: scrubbed; C++ token kept.
        for addr in ("2001:db8::1:2", "2001:db8::"):
            c = hb.sanitize_text(f"addr {addr}", max_len=120)
            self.assertNotIn("2001:db8", c)
            hb.assert_payload_sanitized(json.dumps({"a": c}))
        self.assertEqual(hb.sanitize_text("std::fade ok", max_len=120), "std::fade ok")

    def test_trim_log_file_caps_oversized_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "hb.log"
            log.write_text(("line-entry-0123456789\n") * 400, encoding="utf-8")
            self.assertGreater(log.stat().st_size, 4096)
            hb.trim_log_file(log, max_bytes=4096)
            self.assertLessEqual(log.stat().st_size, 4096)
            self.assertGreater(log.stat().st_size, 0)

    def test_publish_and_read_gist_mocked_and_error_redaction(self):
        gid = "0123456789abcdef0123456789abcdef"
        payload = {"schema_version": 1, "host_label": "h1", "sessions": []}
        with mock.patch.object(hb, "_find_binary", return_value="/usr/bin/gh"):
            with mock.patch.object(hb, "_run_cmd", return_value=(0, "", "")) as run_mock:
                hb.publish_to_gist(gid, "h1-status.json", payload)
                args, kwargs = run_mock.call_args
                self.assertEqual(args[0][:4], ["/usr/bin/gh", "api", "-X", "PATCH"])
                sent = json.loads(kwargs["stdin_text"])
                self.assertIn("h1-status.json", sent["files"])

            with mock.patch.object(hb, "_run_cmd", return_value=(1, "", f"failed for /gists/{gid}")):
                with self.assertRaises(RuntimeError) as ctx:
                    hb.publish_to_gist(gid, "h1-status.json", payload)
                self.assertNotIn(gid, str(ctx.exception))

            gist_resp = json.dumps({"files": {"h1-status.json": {"content": json.dumps(payload)}}})
            with mock.patch.object(hb, "_run_cmd", return_value=(0, gist_resp, "")):
                self.assertEqual(hb.read_from_gist(gid, "h1-status.json"), payload)
            with mock.patch.object(hb, "_run_cmd", return_value=(0, gist_resp, "")):
                with self.assertRaises(KeyError):
                    hb.read_from_gist(gid, "other.json")

    def test_collect_heartbeat_schema_end_to_end(self):
        with mock.patch.object(hb, "collect_tmux_sessions", return_value=("ok", [])):
            with mock.patch.object(hb, "detect_vpn_likely_active", return_value=False):
                payload = hb.collect_heartbeat("h1", report_roots=[], queue_dirs={})
        self.assertEqual(payload["schema_version"], hb.SCHEMA_VERSION)
        self.assertEqual(payload["host_label"], "h1")
        self.assertEqual(payload["tmux_status"], "ok")
        self.assertEqual(payload["unmapped_reports"], [])
        self.assertEqual(payload["hidden_report_count"], 0)
        self.assertEqual(payload["missing_sessions"], [])
        hb.assert_payload_sanitized(json.dumps(payload))

    def test_reconcile_reports_with_sessions_maps_claws_and_flags_hidden_reports(self):
        sessions = [
            {"session": "claw-discovery", "window": "primary", "pane_id": "%4", "command": "codex", "state": "idle", "elapsed": "1h", "last_milestone": "Stopped."},
            {"session": "claw-ptm-examples", "window": "primary", "pane_id": "%7", "command": "codex", "state": "idle", "elapsed": "50m", "last_milestone": "Opened PR #42."},
        ]
        reports = [
            {"claw": "worker-eco", "run": "20261129T0700Z", "has_canary_json": True, "has_report_md": True, "has_summary_json": True, "updated_at_utc": "2026-11-29T08:30:00Z"},
            {"claw": "worker-ptm", "run": "20261129T0600Z", "has_canary_json": False, "has_report_md": True, "has_summary_json": True, "updated_at_utc": "2026-11-29T07:07:00Z"},
            {"claw": "orphan-worker", "run": "20261129T0700Z", "has_canary_json": False, "has_report_md": True, "has_summary_json": True, "updated_at_utc": "2026-11-29T08:00:00Z"},
        ]
        claw_map = {
            "worker-eco": "claw-discovery",
            "worker-ptm": "claw-ptm-examples",
            "worker-down": "claw-dead",
        }
        ann_sess, ann_rep, unmapped, missing = hb.reconcile_reports_with_sessions(
            sessions, reports, claw_sessions=claw_map
        )

        self.assertEqual(ann_sess[0]["claw"], "worker-eco")
        self.assertEqual(ann_sess[1]["claw"], "worker-ptm")
        self.assertTrue(ann_rep[0]["session_visible"])
        self.assertEqual(ann_rep[0]["mapped_session"], "claw-discovery:primary")
        self.assertTrue(ann_rep[1]["session_visible"])
        self.assertEqual(ann_rep[1]["mapped_session"], "claw-ptm-examples:primary")
        self.assertFalse(ann_rep[2]["session_visible"])
        self.assertIsNone(ann_rep[2]["mapped_session"])
        self.assertEqual(unmapped, ["orphan-worker/20261129T0700Z"])
        self.assertEqual(missing, ["worker-down->claw-dead"])

        rendered = hb.format_read_report(
            {
                "host_label": "h1",
                "collected_at_utc": "2026-11-29T09:00:00Z",
                "sessions": ann_sess,
                "recent_reports": ann_rep,
                "unmapped_reports": unmapped,
                "missing_sessions": missing,
            }
        )
        self.assertIn("claw=worker-eco", rendered)
        self.assertIn("-> claw-discovery:primary", rendered)
        self.assertIn("UNMAPPED (no visible session)", rendered)
        self.assertIn("WARNING: 1 unmapped/hidden report(s)", rendered)
        self.assertIn("WARNING: 1 configured claw session(s) not visible in tmux: worker-down->claw-dead", rendered)

    def test_collect_tmux_sessions_includes_configured_extra_sessions(self):
        panes_out = "claw-a\tprimary\t%1\tcodex\ncustom-worker\tprimary\t%2\tcodex\nother-app\tmain\t%3\tzsh\n"
        with mock.patch.object(hb, "_find_binary", return_value="/usr/bin/tmux"):
            with mock.patch.object(
                hb,
                "_run_cmd",
                side_effect=[
                    (0, panes_out, ""),
                    (0, "› Ask Codex to do anything\n", ""),
                    (0, "› Ask Codex to do anything\n", ""),
                ],
            ):
                status, sessions = hb.collect_tmux_sessions(
                    session_prefix="claw-", extra_sessions={"custom-worker"}
                )
        self.assertEqual(status, "ok")
        self.assertEqual([s["session"] for s in sessions], ["claw-a", "custom-worker"])

    def test_collect_recent_reports_dict_roots_bind_explicit_claw_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            flat_root = Path(tmp) / "reports"
            run_dir = flat_root / "20261129T0600Z"
            run_dir.mkdir(parents=True)
            (run_dir / "report.md").write_text("ok", encoding="utf-8")
            reports = hb.collect_recent_reports({"worker-ptm": str(flat_root)})
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["claw"], "worker-ptm")
            self.assertEqual(reports[0]["run"], "20261129T0600Z")

    def test_load_config_validates_claw_sessions_and_dict_report_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "hb.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "claw_sessions": {"worker-eco": "claw-discovery"},
                        "report_roots": {"worker-ptm": "~/agent-work/worker/reports"},
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(cfg_path, 0o600)
            loaded = hb.load_config(cfg_path)
            self.assertEqual(loaded["claw_sessions"]["worker-eco"], "claw-discovery")

            cfg_path.write_text(json.dumps({"claw_sessions": {"worker-eco": "bad session!"}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "claw_sessions"):
                hb.load_config(cfg_path)

            cfg_path.write_text(
                json.dumps({"claw_sessions": {"worker-a": "claw-shared", "worker-b": "claw-shared"}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "distinct tmux session"):
                hb.load_config(cfg_path)

    def test_adversarial_regressions_empty_prefix_nested_dict_root_dedupe_and_eviction(self):
        # 1. Empty session_prefix + extra_sessions must remain allowlist-only (never capture personal sessions).
        panes_out = "claw-a\tprimary\t%1\tcodex\npersonal-bank\tmain\t%2\tzsh\n"
        with mock.patch.object(hb, "_find_binary", return_value="/usr/bin/tmux"):
            with mock.patch.object(
                hb,
                "_run_cmd",
                side_effect=[(0, panes_out, ""), (0, "› Ask Codex to do anything\n", "")],
            ):
                status, sessions = hb.collect_tmux_sessions(session_prefix="", extra_sessions={"claw-a"})
        self.assertEqual(status, "ok")
        self.assertEqual([s["session"] for s in sessions], ["claw-a"])

        # 2. Dict report_roots ignores nested archive subdirs, deduplicates overlapping roots,
        # and does not let 15 active runs evict an older unmapped/hidden report.
        with tempfile.TemporaryDirectory() as tmp:
            root_ptm = Path(tmp) / "ptm"
            (root_ptm / "20261129T0600Z").mkdir(parents=True)
            (root_ptm / "20261129T0600Z" / "report.md").write_text("ok", encoding="utf-8")
            # Nested subdir under dict root must NOT become bogus claw "archive".
            (root_ptm / "archive" / "20261120T0100Z").mkdir(parents=True)
            (root_ptm / "archive" / "20261120T0100Z" / "report.md").write_text("old", encoding="utf-8")
            dict_reports = hb.collect_recent_reports({"worker-ptm": str(root_ptm)}, limit=None)
            self.assertEqual([(r["claw"], r["run"]) for r in dict_reports], [("worker-ptm", "20261129T0600Z")])

            # Overlapping roots must deduplicate by (claw, run).
            fleet_root = Path(tmp) / "fleet-ops"
            active_dir = fleet_root / "worker-active"
            for idx in range(15):
                rdir = active_dir / f"20261129T{idx:02d}00Z"
                rdir.mkdir(parents=True)
                p = rdir / "report.md"
                p.write_text("ok", encoding="utf-8")
                os.utime(p, (2000000000 + idx * 10, 2000000000 + idx * 10))
            orphan_dir = fleet_root / "worker-orphan" / "20261128T0100Z"
            orphan_dir.mkdir(parents=True)
            op = orphan_dir / "report.md"
            op.write_text("hidden", encoding="utf-8")
            os.utime(op, (1900000000, 1900000000))

            deduped = hb.collect_recent_reports([str(fleet_root), str(fleet_root)], limit=None)
            self.assertEqual(len(deduped), 16)

            fake_sessions = [
                {"session": "claw-active", "window": "primary", "pane_id": "%1", "command": "codex", "state": "idle", "elapsed": "", "last_milestone": ""}
            ]
            with mock.patch.object(hb, "collect_tmux_sessions", return_value=("ok", fake_sessions)):
                with mock.patch.object(hb, "detect_vpn_likely_active", return_value=True):
                    payload = hb.collect_heartbeat(
                        "h1",
                        report_roots=[str(fleet_root)],
                        queue_dirs={},
                        claw_sessions={"worker-active": "claw-active"},
                    )
            self.assertEqual(payload["hidden_report_count"], 1)
            self.assertEqual(payload["unmapped_reports"], ["worker-orphan/20261128T0100Z"])
            self.assertEqual(len(payload["recent_reports"]), 12)
            self.assertIn(
                ("worker-orphan", "20261128T0100Z"),
                [(r["claw"], r["run"]) for r in payload["recent_reports"]],
            )


if __name__ == "__main__":
    unittest.main()
