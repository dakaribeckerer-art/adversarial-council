#!/usr/bin/env python3
"""Unit tests for council_runner.py (stdlib unittest, zero network calls)."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import council_runner as cr  # noqa: E402
import final_review_checks as frc  # noqa: E402

_MODULE_PATCHES = []


def setUpModule() -> None:
    p1 = mock.patch.object(
        cr, "HOST_CONFIG_PATH", Path("/nonexistent/adversarial-council-test/host_config.json")
    )
    p2 = mock.patch.dict(os.environ, {}, clear=False)
    p1.start()
    p2.start()
    os.environ.pop("ADVERSARIAL_COUNCIL_DISABLE_OPUS", None)
    os.environ.pop("ADVERSARIAL_COUNCIL_HARNESS_VARS", None)
    _MODULE_PATCHES.extend([p1, p2])


def tearDownModule() -> None:
    while _MODULE_PATCHES:
        _MODULE_PATCHES.pop().stop()


class TestAntiRecursionAndGuards(unittest.TestCase):
    def test_child_env_sets_nested_flag_and_appends_fallback_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_dir = Path(td)
            with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True):
                with mock.patch.object(cr, "FALLBACK_BIN_DIRS", (fake_dir,)):
                    env = cr.child_env()
                    self.assertEqual(env["ADVERSARIAL_COUNCIL_NESTED"], "1")
                    parts = env["PATH"].split(os.pathsep)
                    self.assertEqual(parts[0], "/usr/bin")
                    self.assertEqual(parts[-1], str(fake_dir))

    def test_nested_guard_exits_with_code_2(self) -> None:
        env = dict(os.environ, ADVERSARIAL_COUNCIL_NESTED="1")
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_DIR / "council_runner.py"),
                "plan-check",
                "--plan-file",
                "/tmp/does-not-matter.md",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["blocked_reason"], "nested")

    def test_disable_guard_exits_with_code_2(self) -> None:
        env = dict(os.environ, ADVERSARIAL_COUNCIL_DISABLE="1")
        env.pop("ADVERSARIAL_COUNCIL_NESTED", None)
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_DIR / "council_runner.py"),
                "plan-check",
                "--plan-file",
                "/tmp/does-not-matter.md",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["blocked_reason"], "disabled")

    def test_harness_env_guard_blocks_and_override_allows(self) -> None:
        for var in ("AGENT_HARNESS_RUN_ID", "ORCHESTRATOR_ACTIVE"):
            env = dict(os.environ)
            env.pop("ADVERSARIAL_COUNCIL_NESTED", None)
            env.pop("ADVERSARIAL_COUNCIL_DISABLE", None)
            env["ADVERSARIAL_COUNCIL_HARNESS_VARS"] = "AGENT_HARNESS_RUN_ID,ORCHESTRATOR_ACTIVE"
            env[var] = "/tmp/fake-harness"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_DIR / "council_runner.py"),
                    "plan-check",
                    "--plan-file",
                    "/tmp/does-not-matter.md",
                ],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["blocked_reason"], "harness")
            self.assertIn(var, payload["harness_vars"])

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "host_config.json"
            cfg_path.write_text(
                json.dumps({"harness_env_vars": ["CUSTOM_HARNESS_ID"]}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CUSTOM_HARNESS_ID": "run-1"}, clear=True):
                self.assertEqual(
                    cr.get_active_harness_vars(config_path=cfg_path),
                    ["CUSTOM_HARNESS_ID"],
                )

        with mock.patch.dict(
            os.environ,
            {"ADVERSARIAL_COUNCIL_HARNESS_VARS": "AGENT_HARNESS_RUN_ID", "AGENT_HARNESS_RUN_ID": "1"},
            clear=True,
        ):
            # Must not raise SystemExit when override is enabled.
            cr.check_guards(allow_nested_harness=True)

    def test_doctor_allowed_even_when_nested_flag_set(self) -> None:
        with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_NESTED": "1"}):
            with mock.patch.object(cr, "cmd_doctor", return_value=0) as m_doc:
                rc = cr.main(["doctor"])
                self.assertEqual(rc, 0)
                m_doc.assert_called_once()


class TestLocking(unittest.TestCase):
    def test_lock_contention_exits_with_code_3_and_releases_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "active.lock"
            fd = cr.acquire_run_lock("test-holder", lock_path=lock_path)
            try:
                self.assertTrue(cr.probe_lock_busy(lock_path))
                holder_raw = lock_path.read_text(encoding="utf-8")
                holder = json.loads(holder_raw)
                self.assertEqual(holder["mode"], "test-holder")

                # Contending acquisition must exit 3 (busy), NOT 2.
                with self.assertRaises(SystemExit) as ctx:
                    cr.acquire_run_lock("contender", lock_path=lock_path)
                self.assertEqual(ctx.exception.code, 3)
            finally:
                cr.release_run_lock(fd)

            self.assertFalse(cr.probe_lock_busy(lock_path))
            fd2 = cr.acquire_run_lock("after-release", lock_path=lock_path)
            cr.release_run_lock(fd2)

    def test_lock_rejects_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "real.txt"
            target.write_text("original", encoding="utf-8")
            link = Path(td) / "active.lock"
            os.symlink(str(target), str(link))
            with self.assertRaises(SystemExit) as ctx:
                cr.acquire_run_lock("symlink-test", lock_path=link)
            self.assertEqual(ctx.exception.code, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), "original")


class TestIsolatedCodexHome(unittest.TestCase):
    def test_extract_user_codex_provider_strips_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.toml"
            cfg.write_text(
                'model = "gpt-6.2-sol"\n'
                'model_provider = "custom_proxy"\n'
                'notify = ["evil"]\n\n'
                "[model_providers.custom_proxy]\n"
                'name = "CustomProxy"\n'
                'base_url = "http://127.0.0.1:8080/v1"\n'
                'wire_api = "responses"\n'
                'api_key = "sk-should-not-copy"\n',
                encoding="utf-8",
            )
            name, kv = cr.extract_user_codex_provider(cfg)
            self.assertEqual(name, "custom_proxy")
            self.assertEqual(kv["base_url"], '"http://127.0.0.1:8080/v1"')
            self.assertNotIn("api_key", kv)

    def test_prepare_isolated_codex_home_symlinks_auth_and_clears_agents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            user_codex = Path(td) / "user_codex"
            iso_home = Path(td) / "iso_codex"
            user_codex.mkdir()
            (user_codex / "auth.json").write_text('{"token":"dummy"}', encoding="utf-8")
            (user_codex / "AGENTS.md").write_text("autonomous instructions", encoding="utf-8")
            (user_codex / "config.toml").write_text(
                'model_provider = "custom_proxy"\n\n'
                "[model_providers.custom_proxy]\n"
                'name = "CustomProxy"\n'
                'base_url = "http://127.0.0.1:8080/v1"\n'
                'wire_api = "responses"\n\n'
                "[mcp_servers.node_repl]\n"
                'command = "node"\n',
                encoding="utf-8",
            )
            cr.prepare_isolated_codex_home(
                codex_model="gpt-6.3-astra",
                home_dir=iso_home,
                user_codex_dir=user_codex,
            )
            cfg_out = (iso_home / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-6.3-astra"', cfg_out)
            self.assertIn("[model_providers.custom_proxy]", cfg_out)
            self.assertIn("hooks = false", cfg_out)
            self.assertIn("enabled = false", cfg_out)
            self.assertNotIn("mcp_servers", cfg_out)
            self.assertEqual((iso_home / "AGENTS.md").read_text(encoding="utf-8"), "")
            self.assertTrue((iso_home / "auth.json").is_symlink())
            self.assertEqual(os.readlink(str(iso_home / "auth.json")), str(user_codex / "auth.json"))


class TestCommandBuilders(unittest.TestCase):
    def test_resolve_binary_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "myfakecli"
            fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            os.chmod(str(fake_bin), 0o755)
            with mock.patch("shutil.which", return_value=None):
                with mock.patch.object(cr, "FALLBACK_BIN_DIRS", (Path(td),)):
                    self.assertEqual(cr.resolve_binary("myfakecli"), str(fake_bin))

    def test_agy_command_omits_disable_slash_by_default_and_places_flags_before_p(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            cmd = cr.build_agy_command(
                model_id="claude-opus-5-5-high",
                prompt_arg="Review this plan",
                schema_path=Path("/tmp/schema.json"),
                timeout=120,
                agy_bin="/usr/local/bin/agy",
            )
        self.assertEqual(cmd[0], "/usr/local/bin/agy")
        self.assertNotIn("--disable-slash-commands", cmd)
        self.assertIn("--mode", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        p_idx = cmd.index("-p")
        self.assertEqual(p_idx, len(cmd) - 2)
        self.assertEqual(cmd[-1], "Review this plan")

        with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_AGY_DISABLE_SLASH": "1"}, clear=True):
            cmd_fb = cr.build_agy_command(
                model_id="claude-opus-5-5-high",
                prompt_arg="Review",
                schema_path=None,
                timeout=60,
            )
            self.assertIn("--disable-slash-commands", cmd_fb)

    def test_agy_switches_to_packet_file_when_prompt_exceeds_limit(self) -> None:
        huge_prompt = "X" * (cr.AGY_INLINE_PROMPT_LIMIT + 100)
        captured: dict = {}

        def fake_pg(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            envelope = {
                "conversation_id": "abc-123",
                "status": "SUCCESS",
                "structured_output": {
                    "verdict": "safe_to_ship",
                    "summary": "ok",
                    "simplicity_counterfactual": "simple",
                    "findings": [],
                    "residual_risks": [],
                    "checked_scope": [],
                },
                "usage": {"total_tokens": 10},
            }
            return 0, json.dumps(envelope), "", False

        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            with mock.patch.object(cr, "resolve_binary", return_value="/usr/local/bin/agy"):
                with mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_pg):
                    res = cr.run_agy_backend(
                        backend_name="opus",
                        model_id="claude-opus-5-5-high",
                        prompt=huge_prompt,
                        repo_dir=run_dir,
                        schema_path=cr.REVIEW_SCHEMA_PATH,
                        run_dir=run_dir,
                        timeout=60,
                    )
            self.assertTrue(res["ok"])
            self.assertEqual(captured["env"].get("ADVERSARIAL_COUNCIL_NESTED"), "1")
            packet_file = run_dir / "opus_packet.md"
            self.assertTrue(packet_file.is_file())
            self.assertIn(str(packet_file), captured["cmd"][-1])

    def test_codex_single_pass_has_model_isolation_and_ephemeral(self) -> None:
        cmd = cr.build_codex_command(
            repo_dir=Path("/tmp/repo"),
            schema_path=Path("/tmp/schema.json"),
            out_file=Path("/tmp/out.txt"),
            ephemeral=True,
            thread_id=None,
            codex_model="gpt-6.3-astra",
            codex_bin="/opt/homebrew/bin/codex",
        )
        self.assertEqual(cmd[:3], ["/opt/homebrew/bin/codex", "exec", "-s"])
        self.assertEqual(cmd[3], "read-only")
        self.assertIn("--ephemeral", cmd)
        self.assertIn("-m", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6.3-astra")
        self.assertIn("features.hooks=false", cmd)
        self.assertIn("features.plugin_hooks=false", cmd)
        self.assertIn("agents.enabled=false", cmd)
        self.assertEqual(cmd[-1], "-")

    def test_codex_resume_omits_sandbox_and_cd_flags(self) -> None:
        cmd = cr.build_codex_command(
            repo_dir=Path("/tmp/repo"),
            schema_path=Path("/tmp/schema.json"),
            out_file=Path("/tmp/out.txt"),
            ephemeral=False,
            thread_id="01a26df9-ae87-7c41-a34b-8a2b6825ce8c",
            codex_model="gpt-6.3-astra",
        )
        self.assertEqual(cmd[:3], ["codex", "exec", "resume"])
        self.assertNotIn("-s", cmd)
        self.assertNotIn("-C", cmd)
        self.assertIn("-m", cmd)
        self.assertIn("01a26df9-ae87-7c41-a34b-8a2b6825ce8c", cmd)
        self.assertEqual(cmd[-1], "-")

    def test_codex_model_not_found_retries_once_without_model_flag(self) -> None:
        calls: list = []

        def fake_pg(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return 1, "", "error: model_not_found gpt-6.3-astra", False
            jsonl = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "t1"}),
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {
                                "type": "agent_message",
                                "text": json.dumps(
                                    {
                                        "verdict": "safe_to_ship",
                                        "summary": "ok",
                                        "simplicity_counterfactual": "simple",
                                        "findings": [],
                                        "residual_risks": [],
                                        "checked_scope": [],
                                    }
                                ),
                            },
                        }
                    ),
                ]
            )
            return 0, jsonl, "", False

        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/codex"):
                with mock.patch.object(cr, "prepare_isolated_codex_home", return_value=run_dir):
                    with mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_pg):
                        res = cr.run_codex_backend(
                            prompt="test",
                            repo_dir=run_dir,
                            schema_path=cr.REVIEW_SCHEMA_PATH,
                            run_dir=run_dir,
                            timeout=30,
                            codex_model="gpt-6.3-astra",
                        )
            self.assertEqual(len(calls), 2)
            self.assertIn("-m", calls[0])
            self.assertNotIn("-m", calls[1])
            self.assertTrue(res["ok"])
            self.assertTrue(res["model_fallback"])


class TestSubprocessProcessGroup(unittest.TestCase):
    def test_timeout_kills_process_group(self) -> None:
        t0 = time.monotonic()
        rc, _, _, timed_out = cr.run_subprocess_pg(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd="/tmp",
            env=dict(os.environ),
            timeout=1,
        )
        self.assertTrue(timed_out)
        self.assertEqual(rc, -1)
        self.assertLess(time.monotonic() - t0, 6.0)


class TestParsing(unittest.TestCase):
    def test_parse_codex_jsonl_extracts_thread_id_message_and_usage(self) -> None:
        sample = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "tid-42"}),
                json.dumps({"type": "turn.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_0", "type": "agent_message", "text": '{"verdict":"safe_to_ship"}'},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
            ]
        )
        tid, msg, usage = cr.parse_codex_jsonl(sample)
        self.assertEqual(tid, "tid-42")
        self.assertEqual(msg, '{"verdict":"safe_to_ship"}')
        self.assertEqual(usage["output_tokens"], 20)

    def test_parse_agy_envelope_prefers_structured_output(self) -> None:
        env = json.dumps(
            {
                "conversation_id": "conv-1",
                "status": "SUCCESS",
                "structured_output": {"verdict": "do_not_ship", "findings": []},
                "response": "ignored prose",
                "usage": {"total_tokens": 50},
            }
        )
        _, parsed, _, usage, cid, status = cr.parse_agy_envelope(env)
        self.assertEqual(status, "SUCCESS")
        self.assertEqual(cid, "conv-1")
        self.assertEqual(parsed, {"verdict": "do_not_ship", "findings": []})
        self.assertEqual(usage["total_tokens"], 50)

    def test_parse_agy_envelope_falls_back_to_fenced_json(self) -> None:
        env = json.dumps(
            {
                "conversation_id": "conv-2",
                "status": "SUCCESS",
                "response": 'Here you go:\n```json\n{"verdict": "ship_after_fixes"}\n```',
            }
        )
        _, parsed, _, _, _, _ = cr.parse_agy_envelope(env)
        self.assertEqual(parsed, {"verdict": "ship_after_fixes"})


class TestAggregationAndDegradation(unittest.TestCase):
    def test_partial_degradation_and_consensus_detection(self) -> None:
        codex_res = {
            "backend": "codex",
            "backend_key": "codex",
            "ok": True,
            "status": "SUCCESS",
            "parsed": {
                "verdict": "do_not_ship",
                "summary": "Missing backup",
                "simplicity_counterfactual": "Use blue-green",
                "findings": [
                    {
                        "id": "F1",
                        "severity": "P0",
                        "category": "operational_risk",
                        "title": "Database migration drops column without backup",
                        "location": "migrations/001.sql:12",
                        "scenario": "Data loss on rollback",
                        "evidence": "DROP TABLE legacy;",
                        "suggested_fix": "Take snapshot first",
                        "confidence": "high",
                    }
                ],
                "residual_risks": ["Downtime window"],
            },
        }
        opus_res = {
            "backend": "opus",
            "backend_key": "opus",
            "ok": True,
            "status": "SUCCESS",
            "parsed": {
                "verdict": "do_not_ship",
                "summary": "No rollback",
                "simplicity_counterfactual": "Expand-contract migration",
                "findings": [
                    {
                        "id": "O1",
                        "severity": "P1",
                        "category": "operational_risk",
                        "title": "Drop table without backup or rollback plan",
                        "location": "migrations/001.sql:10-15",
                        "scenario": "Irreversible loss",
                        "evidence": "DROP TABLE legacy;",
                        "suggested_fix": "Snapshot before drop",
                        "confidence": "high",
                    }
                ],
                "residual_risks": [],
            },
        }
        gemini_fail = {
            "backend": "gemini",
            "backend_key": "gemini",
            "ok": False,
            "status": "timeout",
            "error": "timed out after 240s",
            "parsed": None,
        }
        agg = cr.aggregate_results([codex_res, opus_res, gemini_fail])
        self.assertTrue(agg["partial"])
        self.assertEqual(agg["verdict"], "do_not_ship")
        self.assertEqual(len(agg["failed_backends"]), 1)
        self.assertEqual(len(agg["groups"]), 1)
        grp = agg["groups"][0]
        self.assertTrue(grp["is_consensus"])
        self.assertEqual(set(grp["supporters"]), {"codex", "opus"})
        self.assertEqual(grp["severity"], "P0")

    def test_cross_exam_refutation_updates_verdict_to_safe(self) -> None:
        lone_res = {
            "backend": "codex",
            "backend_key": "codex",
            "ok": True,
            "status": "SUCCESS",
            "parsed": {
                "verdict": "do_not_ship",
                "summary": "Suspected issue",
                "simplicity_counterfactual": "ok",
                "findings": [
                    {
                        "id": "F1",
                        "severity": "P0",
                        "category": "correctness",
                        "title": "Imaginary bug",
                        "location": "app.py:5",
                        "scenario": "Cannot happen",
                        "evidence": "guess",
                        "suggested_fix": "none",
                        "confidence": "low",
                    }
                ],
                "residual_risks": [],
            },
        }
        gid = cr._group_id_for_refs(["codex:0"])
        ce_map = {
            gid: [
                {"examiner": "opus", "verdict": "refuted", "rationale": "Checked line 5", "evidence": "guarded"},
                {"examiner": "gemini", "verdict": "refuted", "rationale": "Confirmed guard", "evidence": "guarded"},
            ]
        }
        agg = cr.aggregate_results([lone_res], cross_exam_map=ce_map)
        self.assertEqual(agg["severity_counts"]["P0"], 1)
        self.assertEqual(agg["active_severity_counts"]["P0"], 0)
        self.assertEqual(agg["verdict"], "safe_to_ship")
        self.assertEqual(agg["groups"][0]["cross_exam"]["status"], "refuted")


class TestMechanicalChecksAndTruncation(unittest.TestCase):
    def test_mechanical_prechecks_detect_conflicts_and_keys(self) -> None:
        diff = (
            "+++ b/foo.txt\n"
            "+<<<<<<< HEAD\n"
            "+-----BEGIN " + "RSA PRIVATE KEY-----\n"
        )
        warnings = cr.run_mechanical_prechecks(diff, ["foo.txt"])
        self.assertTrue(any("conflict" in w.lower() for w in warnings))
        self.assertTrue(any("private key" in w.lower() for w in warnings))

    def test_truncate_utf8_respects_max_bytes(self) -> None:
        text = "A" * (cr.MAX_DIFF_BYTES + 5000)
        trimmed, truncated = cr.truncate_utf8(text, cr.MAX_DIFF_BYTES)
        self.assertTrue(truncated)
        self.assertLessEqual(len(trimmed.encode("utf-8")), cr.MAX_DIFF_BYTES)


def _mk_res(backend: str, findings: list, ok: bool = True, model: str = "") -> dict:
    return {
        "backend": backend,
        "backend_key": backend,
        "model": model or cr.BACKEND_MODELS.get(backend, cr.DEFAULT_CODEX_MODEL),
        "ok": ok,
        "status": "SUCCESS" if ok else "ERROR",
        "duration_seconds": 12.5,
        "parsed": {
            "verdict": "do_not_ship" if findings else "safe_to_ship",
            "summary": "s",
            "simplicity_counterfactual": "c",
            "findings": findings,
            "residual_risks": [],
        } if ok else None,
        "error": "" if ok else "failed",
    }


def _mk_finding(
    severity: str,
    title: str,
    location: str,
    category: str = "correctness",
    scenario: str = "failure scenario",
) -> dict:
    return {
        "id": "F1",
        "severity": severity,
        "category": category,
        "title": title,
        "location": location,
        "scenario": scenario,
        "evidence": "verified evidence",
        "suggested_fix": "minimal fix",
        "confidence": "high",
    }


class TestV2Upgrades(unittest.TestCase):
    def test_default_backends_tiered_to_preserve_opus_quota(self) -> None:
        parser = cr.build_parser()
        for cmd in ("plan-check", "code-review"):
            args = parser.parse_args([cmd])
            self.assertEqual(cr.parse_backends(args.backends), ["codex", "gemini"])
        bc_args = parser.parse_args(["blind-council"])
        self.assertIsNone(bc_args.backends)
        self.assertEqual(cr.resolve_default_backends("blind-council", bc_args.backends)[0], ["codex", "opus", "gemini"])
        bc_rc = parser.parse_args(["blind-council", "--recheck"])
        self.assertEqual(cr.resolve_default_backends("blind-council", bc_rc.backends, recheck=bc_rc.recheck)[0], ["codex", "gemini"])
        self.assertEqual(cr.DEFAULT_TIMEOUT, 540)
        self.assertEqual(cr.DEEP_REVIEW_DEFAULT_TIMEOUT, 780)
        self.assertEqual(cr.MAX_DIFF_BYTES, 150_000)
        self.assertEqual(cr.AGY_INLINE_PROMPT_LIMIT, 110_000)
        self.assertEqual(cr.SEMANTIC_MERGE_TIMEOUT, 45)

    def test_code_review_prompt_limits_redundant_file_reads(self) -> None:
        prompt = cr.build_code_review_prompt(
            {
                "target": "uncommitted",
                "stat": "a.py | 2 +-",
                "diff": "+x = 1",
                "truncated": False,
                "original_diff_bytes": 6,
                "mechanical_warnings": [],
            },
            "",
            "",
            Path("/tmp"),
        )
        self.assertIn("Do NOT re-read files", prompt)
        self.assertIn("8-10 read-only tool-call budget", prompt)
        self.assertIn("Do NOT call memory_* MCP tools", prompt)
        self.assertIn("NEVER run test suites", prompt)
        self.assertIn("NEVER drop any real P0/P1", prompt)
        self.assertIn("belong in P2/P3", prompt)

    def test_extract_locations_preserves_comma_lines_and_strips_suffixes(self) -> None:
        locs1 = cr.extract_locations("src/kdenlive.py:459,530")
        self.assertIn("src/kdenlive.py", locs1)
        self.assertIn("kdenlive.py", locs1)
        self.assertNotIn("530", locs1)

        locs2 = cr.extract_locations("src/kdenlive.py:~462")
        self.assertIn("src/kdenlive.py", locs2)

        locs3 = cr.extract_locations("app/main.py#L10-L20; app/util.py:5, app/extra.py:9")
        self.assertIn("app/main.py", locs3)
        self.assertIn("app/util.py", locs3)
        self.assertIn("app/extra.py", locs3)

    def test_deterministic_matcher_merges_duplicates_and_rejects_false_merges(self) -> None:
        # Positive replay 1: cross-file match via shared identifiers (reframe360 vs kdenlive easing).
        f_a = _mk_finding(
            "P1",
            "Smooth easing is ignored during MLT compilation",
            "src/reframe360.py:342-371",
            scenario="ReframeKeyframe easing parameter is dropped by _format_v360_keyframes",
        )
        f_b = _mk_finding(
            "P1",
            "Keyframe easing dropped when generating MLT XML filters",
            "src/kdenlive.py:167-172",
            scenario="_format_v360_keyframes ignores ReframeKeyframe easing field",
        )
        self.assertGreater(cr.score_finding_match(f_a, f_b), 0.0)

        # Positive replay 2: same file with :459,530 vs :~462 and shared identifier.
        f_c = _mk_finding(
            "P1",
            "Timebase offset mismatch on stitched clips",
            "src/kdenlive.py:459,530",
            scenario="src_offset_sec is not subtracted",
        )
        f_d = _mk_finding(
            "P1",
            "Stitched source offset missing during render",
            "src/kdenlive.py:~462",
            scenario="src_offset_sec stays zero",
        )
        self.assertGreater(cr.score_finding_match(f_c, f_d), 0.0)

        # Negative test: unrelated timeout vs parsing bugs in SAME file and SAME category MUST NOT merge!
        f_timeout = _mk_finding(
            "P1",
            "Subprocess lock leaks on timeout expiration",
            "scripts/runner.py:45",
            category="correctness",
            scenario="flock descriptor stays open after killpg",
        )
        f_parse = _mk_finding(
            "P2",
            "YAML header indentation fails with trailing spaces",
            "scripts/runner.py:310",
            category="correctness",
            scenario="parser raises ValueError on blank tabs",
        )
        self.assertEqual(cr.score_finding_match(f_timeout, f_parse), 0.0)

        # IDF test: repo-wide common identifier (>40% of >=6 findings) must not cause false merges.
        common = _mk_finding("P2", "Missing lock timeout", "a.py:1", scenario="common_helper breaks alpha_metric")
        other = _mk_finding("P2", "Stale YAML parser cache", "b.py:2", scenario="common_helper breaks beta_metric")
        filler = [_mk_finding("P2", f"Item {i}", f"f{i}.py:{i}", scenario="common_helper") for i in range(6)]
        c_ids, c_toks = cr.build_run_idf_exclusions([common, other] + filler)
        self.assertIn("common_helper", c_ids)
        self.assertEqual(cr.score_finding_match(common, other, c_ids, c_toks), 0.0)

    def test_semantic_clusterer_invariants_and_fallback(self) -> None:
        items, ref_map = cr._collect_ref_items([
            _mk_res("codex", [_mk_finding("P1", "Root bug A", "a.py:1")]),
            _mk_res("opus", [
                _mk_finding("P2", "Symptom A1", "a.py:2"),
                _mk_finding("P1", "Root bug A (primary)", "a.py:3"),
                _mk_finding("P3", "Omitted minor bug", "z.py:9"),
            ]),
        ])
        raw = [
            {
                "canonical_title": "Merged A",
                # Unknown ref ignored, duplicate opus:1 deduplicated, opus:0 (P2) vs opus:1 (P1) split keeping opus:1
                "finding_refs": ["codex:0", "opus:0", "opus:1", "opus:1", "bogus:9"],
            }
        ]
        groups = cr.validate_semantic_clusters(raw, ref_map)
        all_refs = [e["ref"] for g in groups for e in g["entries"]]
        self.assertEqual(sorted(all_refs), ["codex:0", "opus:0", "opus:1", "opus:2"])
        merged = [g for g in groups if len(g["entries"]) == 2][0]
        self.assertEqual(sorted(e["ref"] for e in merged["entries"]), ["codex:0", "opus:1"])
        self.assertEqual(merged["match_source"], "semantic")

        # Fallback on backend error -> deterministic groups returned cleanly.
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(cr, "run_agy_backend", return_value={"ok": False, "status": "timeout"}):
                d_groups, sm_status = cr.build_finding_groups(
                    [_mk_res("codex", [_mk_finding("P1", "A", "a.py:1"), _mk_finding("P2", "B", "b.py:1")]),
                     _mk_res("opus", [_mk_finding("P1", "C", "c.py:1"), _mk_finding("P2", "D", "d.py:1")])],
                    run_dir=Path(td),
                    no_semantic_merge=False,
                )
        self.assertTrue(sm_status.startswith("fallback:"))
        self.assertEqual(len(d_groups), 4)

    def test_severity_honest_consensus_and_verdict_matrix(self) -> None:
        # P1 (codex) + P3 (opus) -> is_consensus=True, is_consensus_blocking_p1=False
        # With 3 succeeded families and only 1 lone-P1 equivalent, verdict is ship_after_fixes (NOT do_not_ship).
        agg = cr.aggregate_results([
            _mk_res("codex", [_mk_finding("P1", "Missing timeout guard on socket", "net.py:10", scenario="socket_timeout hangs")]),
            _mk_res("opus", [_mk_finding("P3", "Missing timeout guard on socket", "net.py:10", scenario="socket_timeout hangs")]),
            _mk_res("gemini", []),
        ])
        self.assertTrue(agg["groups"][0]["is_consensus"])
        self.assertFalse(agg["groups"][0]["is_consensus_blocking_p1"])
        self.assertEqual(agg["verdict"], "ship_after_fixes")

        # 3 succeeded families: 2 lone P1 -> ship_after_fixes; 3 lone P1 -> do_not_ship
        agg_2 = cr.aggregate_results([
            _mk_res("codex", [_mk_finding("P1", "Alpha bug", "a.py:1", scenario="alpha_fn")]),
            _mk_res("opus", [_mk_finding("P1", "Beta bug", "b.py:2", scenario="beta_fn")]),
            _mk_res("gemini", []),
        ])
        self.assertEqual(agg_2["verdict"], "ship_after_fixes")

        agg_3 = cr.aggregate_results([
            _mk_res("codex", [_mk_finding("P1", "Alpha bug", "a.py:1", scenario="alpha_fn")]),
            _mk_res("opus", [_mk_finding("P1", "Beta bug", "b.py:2", scenario="beta_fn")]),
            _mk_res("gemini", [_mk_finding("P1", "Gamma bug", "c.py:3", scenario="gamma_fn")]),
        ])
        self.assertEqual(agg_3["verdict"], "do_not_ship")

        # 2 succeeded families (e.g. degraded 3->2): 2 lone P1 still blocks (preserves v1 strictness)
        agg_deg = cr.aggregate_results([
            _mk_res("codex", [_mk_finding("P1", "Alpha bug", "a.py:1", scenario="alpha_fn")]),
            _mk_res("opus", [_mk_finding("P1", "Beta bug", "b.py:2", scenario="beta_fn")]),
            _mk_res("gemini", [], ok=False),
        ])
        self.assertEqual(agg_deg["verdict"], "do_not_ship")

    def test_blind_council_freezes_groups_and_validates_examiner_ids(self) -> None:
        r_codex = _mk_res("codex", [_mk_finding("P1", "Socket descriptor leak on retry", "a.py:1", scenario="socket_leak")])
        r_opus = _mk_res("opus", [_mk_finding("P2", "Missing JWT expiration check", "b.py:1", scenario="jwt_missing")])
        r_gemini = _mk_res("gemini", [_mk_finding("P2", "SQLite WAL truncation race", "c.py:1", scenario="wal_race")])
        expected_gid = cr._group_id_for_refs(["codex:0"])
        other_gid = cr._group_id_for_refs(["opus:0"])

        calls = {"n": 0}

        def fake_sem(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise AssertionError("semantic_merge_findings must run at most once")
            return None, "applied"

        def fake_agy(**kwargs):
            return {
                "backend": kwargs.get("backend_name", "opus_xexam"),
                "ok": True,
                "status": "SUCCESS",
                "duration_seconds": 5.0,
                "parsed": {
                    "assessments": [
                        {"finding_id": expected_gid, "verdict": "refuted", "rationale": "nope", "evidence": "line 1"},
                        # Injected unexpected finding_id belonging to opus (not assigned to opus!)
                        {"finding_id": other_gid, "verdict": "refuted", "rationale": "self-refute", "evidence": "bad"},
                    ]
                },
            }

        with tempfile.TemporaryDirectory() as td:
            plan_p = Path(td) / "plan.md"
            plan_p.write_text("# Test Plan\n", encoding="utf-8")
            with mock.patch.object(cr, "create_run_dir", return_value=Path(td)):
                with mock.patch.object(cr, "prune_old_runs", return_value={"deleted": 0}):
                    with mock.patch.object(cr, "run_backends_parallel", return_value=[r_codex, r_opus, r_gemini]):
                        with mock.patch.object(cr, "semantic_merge_findings", side_effect=fake_sem):
                            with mock.patch.object(cr, "run_agy_backend", side_effect=fake_agy):
                                with mock.patch.object(cr, "run_codex_backend", return_value={"ok": False, "status": "ERROR", "duration_seconds": 1.0}):
                                    rc = cr.cmd_blind_council(
                                        cr.build_parser().parse_args([
                                            "blind-council", "--plan-file", str(plan_p), "--repo", td, "--no-prune"
                                        ])
                                    )
            self.assertEqual(rc, 0)
            summary = json.loads((Path(td) / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(calls["n"], 1)
            by_id = {g["group_id"]: g for g in summary["groups"]}
            self.assertEqual(by_id[expected_gid]["cross_exam"]["status"], "refuted")
            self.assertIsNone(by_id[other_gid]["cross_exam"])

    def test_prune_old_runs_strict_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            old_ts = time.time() - 10 * 86400
            # Create 35 old recognized review dirs (>7d old)
            dirs = []
            for i in range(35):
                day = 1 + (i // 24)
                hr = i % 24
                d = base / f"adversarial-council-plan-check-202611{day:02d}-{hr:02d}0000-000000{i:02x}"
                d.mkdir()
                (d / "summary.json").write_text("{}", encoding="utf-8")
                os.utime(str(d), (old_ts, old_ts))
                dirs.append(d)

            active = base / "adversarial-council-plan-check-20261101-000000-ffffffff"
            active.mkdir()
            warroom = base / "adversarial-council-warroom-old"
            warroom.mkdir()
            plan_md = base / "adversarial-council-plan-keep.md"
            plan_md.write_text("# keep", encoding="utf-8")
            sym = base / "adversarial-council-plan-check-20261101-000001-eeeeeeee"
            os.symlink(str(warroom), str(sym))

            res = cr.prune_old_runs(active_run_dir=active, base_dir=base, max_age_days=7, keep_newest=30)
            self.assertEqual(res["deleted"], 5)
            self.assertTrue(active.is_dir())
            self.assertTrue(warroom.is_dir())
            self.assertTrue(plan_md.is_file())
            self.assertTrue(sym.is_symlink())
            # 30 newest preserved, 5 oldest deleted
            for d in dirs[:5]:
                self.assertFalse(d.exists())
            for d in dirs[5:]:
                self.assertTrue(d.is_dir())

    def test_stats_subcommand_bypasses_guards_and_handles_v2_v1_and_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            now_str = cr.dt.datetime.now(cr.dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            d_v2 = base / f"adversarial-council-plan-check-{now_str}-aaaaaaaa"
            d_v2.mkdir()
            (d_v2 / "summary.json").write_text(json.dumps({
                "schema_version": 2,
                "mode": "plan-check",
                "verdict": "ship_after_fixes",
                "partial": False,
                "consensus_count": 2,
                "lone_count": 3,
                "backend_stats": [
                    {"backend": "codex", "ok": True, "duration_seconds": 50.0, "model_fallback": False},
                    {"backend": "opus", "ok": True, "duration_seconds": 120.0, "model_fallback": False},
                ],
            }), encoding="utf-8")

            d_inc = base / f"adversarial-council-code-review-{now_str}-bbbbbbbb"
            d_inc.mkdir()  # No summary.json -> skipped_incomplete

            with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_NESTED": "1"}):
                rc = cr.main(["stats", "--days", "7", "--format", "json", "--base-dir", td])
            self.assertEqual(rc, 0)
            out = cr.collect_run_stats(days=7, base_dir=base)
            self.assertEqual(out["total_runs"], 1)
            self.assertEqual(out["skipped_incomplete"], 1)
            self.assertEqual(out["consensus_groups_total"], 2)
            self.assertEqual(out["per_backend"]["codex"]["median_seconds"], 50.0)

    def test_create_run_dir_sets_0700_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "summary.json"
            cr._atomic_write_json(p, {"ok": True})
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"ok": True})
            with mock.patch.object(cr, "Path", side_effect=lambda arg: Path(td) if arg == "/tmp" else Path(arg)):
                rd = cr.create_run_dir("plan-check")
                self.assertEqual(rd.parent, Path(td))
                mode = os.stat(str(rd)).st_mode & 0o777
                self.assertEqual(mode, 0o700)

    def test_rules_templates_are_manual_only(self) -> None:
        templates_dir = SCRIPT_DIR.parent / "templates"
        for fname, expected in (("rules.standard.md", "manual-only"), ("rules.no-opus.md", "manual-only-no-opus")):
            p = templates_dir / fname
            self.assertEqual(cr.detect_rules_variant(p), expected)
            self.assertNotIn("Automatic read-only gates", p.read_text(encoding="utf-8"))

    def test_collect_git_context_excludes_lockfiles_and_uses_u5_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
            (repo / "package-lock.json").write_text('{"lock": 1}\n', encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("a = 1\nb = 99\n", encoding="utf-8")
            (repo / "package-lock.json").write_text('{"lock": 2}\n', encoding="utf-8")

            ctx = cr.collect_git_context(repo)
            self.assertIn("app.py", ctx["changed_files"])
            self.assertIn("package-lock.json", ctx["changed_files"])
            self.assertIn("b = 99", ctx["diff"])
            self.assertNotIn('"lock": 2', ctx["diff"])

    def test_stats_aggregates_token_usage_across_v2_legacy_and_hours_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            now_dt = cr.dt.datetime.now(cr.dt.timezone.utc)
            recent_str = (now_dt - cr.dt.timedelta(hours=1)).strftime("%Y%m%d-%H%M%S")
            old_str = (now_dt - cr.dt.timedelta(hours=48)).strftime("%Y%m%d-%H%M%S")

            d_recent = base / f"adversarial-council-plan-check-{recent_str}-aaaaaaaa"
            d_recent.mkdir()
            (d_recent / "summary.json").write_text(json.dumps({
                "schema_version": 2,
                "mode": "plan-check",
                "verdict": "safe_to_ship",
                "partial": False,
                "consensus_count": 1,
                "lone_count": 0,
                "backend_stats": [
                    {
                        "backend": "codex",
                        "ok": True,
                        "duration_seconds": 30.0,
                        "model_fallback": False,
                        "usage_tokens": {
                            "input_tokens": 1000,
                            "cache_read_tokens": 400,
                            "output_tokens": 200,
                            "thinking_tokens": 10,
                        },
                    },
                    {
                        "backend": "opus",
                        "ok": True,
                        "duration_seconds": 50.0,
                        "model_fallback": False,
                        "usage_tokens": {
                            "input_tokens": 2000,
                            "cache_read_tokens": 5000,
                            "output_tokens": 500,
                            "thinking_tokens": 100,
                        },
                    },
                ],
            }), encoding="utf-8")

            d_old = base / f"adversarial-council-code-review-{old_str}-bbbbbbbb"
            d_old.mkdir()
            (d_old / "summary.json").write_text(json.dumps({
                "mode": "code-review",
                "verdict": "do_not_ship",
                "partial": False,
                "succeeded_backends": ["codex"],
                "failed_backends": [],
                "groups": [],
            }), encoding="utf-8")
            (d_old / "codex.json").write_text(json.dumps({
                "ok": True,
                "duration_seconds": 40.0,
                "usage": {"input_tokens": 9000, "cached_input_tokens": 3000, "output_tokens": 900},
            }), encoding="utf-8")

            st_24h = cr.collect_run_stats(hours=24, base_dir=base)
            self.assertEqual(st_24h["window_label"], "24h")
            self.assertEqual(st_24h["total_runs"], 1)
            self.assertEqual(st_24h["token_totals"]["input_tokens"], 3000)
            self.assertEqual(st_24h["token_totals"]["cache_read_tokens"], 5400)
            self.assertEqual(st_24h["token_totals"]["output_tokens"], 700)

            st_7d = cr.collect_run_stats(days=7, base_dir=base)
            self.assertEqual(st_7d["total_runs"], 2)
            self.assertEqual(st_7d["per_backend"]["codex"]["cache_read_tokens"], 3400)
            md = cr.render_stats_markdown(st_24h)
            self.assertIn("Cache Read", md)
            self.assertIn("5.0k", md)


class TestV23PatchesAndFinalReview(unittest.TestCase):
    def test_recheck_flag_injects_convergence_prompt_and_note(self) -> None:
        parser = cr.build_parser()
        for cmd in ("plan-check", "code-review", "blind-council", "final-review"):
            args_off = parser.parse_args([cmd])
            args_on = parser.parse_args([cmd, "--recheck"])
            self.assertFalse(args_off.recheck)
            self.assertTrue(args_on.recheck)

        p_off = cr.build_plan_check_prompt("Plan body", "", "", Path("/tmp"), recheck=False)
        p_on = cr.build_plan_check_prompt("Plan body", "", "", Path("/tmp"), recheck=True)
        self.assertNotIn("Recheck Mode (Pass 2 Convergence)", p_off)
        self.assertIn("Recheck Mode (Pass 2 Convergence)", p_on)
        self.assertIn("verify concrete consumers or evidence", p_off)
        self.assertIn("No new complexity introduced in revision.", p_on)

        git_ctx = {
            "target": "uncommitted",
            "stat": "a.py | 1 +",
            "diff": "+x = 1",
            "truncated": False,
            "original_diff_bytes": 6,
            "mechanical_warnings": [],
        }
        c_off = cr.build_code_review_prompt(git_ctx, "", "", Path("/tmp"), recheck=False)
        c_on = cr.build_code_review_prompt(git_ctx, "", "", Path("/tmp"), recheck=True)
        self.assertNotIn("Recheck Mode (Pass 2 Convergence)", c_off)
        self.assertIn("Recheck Mode (Pass 2 Convergence)", c_on)
        self.assertIn("DRY/AHA", c_off)
        self.assertIn("No new complexity introduced in revision.", c_on)

        f_off = cr.build_final_review_prompt(git_ctx, "", "## Checks\nOK", "", "", Path("/tmp"), recheck=False)
        f_on = cr.build_final_review_prompt(git_ctx, "", "## Checks\nOK", "", "", Path("/tmp"), recheck=True)
        self.assertNotIn("Recheck Mode (Pass 2 Convergence)", f_off)
        self.assertIn("Recheck Mode (Pass 2 Convergence)", f_on)
        self.assertIn("DRY/AHA", f_off)
        self.assertIn("No new complexity introduced in revision.", f_on)

    def test_render_report_marks_lone_only_do_not_ship_verdict_basis(self) -> None:
        # 2 unrelated lone P1s across 2 backends -> do_not_ship with 0 P0 and 0 consensus P1.
        agg_lone = cr.aggregate_results([
            _mk_res("codex", [_mk_finding("P1", "Socket descriptor leak on retry", "a.py:1", category="operational_risk", scenario="socket_leak")]),
            _mk_res("gemini", [_mk_finding("P1", "SQLite WAL truncation race", "b.py:2", category="correctness", scenario="wal_race")]),
        ])
        self.assertEqual(agg_lone["verdict"], "do_not_ship")
        self.assertEqual(agg_lone["active_consensus_blocking_p1"], 0)
        self.assertEqual(agg_lone["active_lone_p1"], 2)
        with tempfile.TemporaryDirectory() as td:
            md_lone = cr.render_markdown_report(
                "plan-check", "plan.md", agg_lone, [], [], Path(td)
            )
            self.assertIn("Verdict basis", md_lone)
            self.assertIn("solely by lone (single-family) P1", md_lone)

            # Consensus P1 -> Verdict basis MUST NOT appear.
            agg_cons = cr.aggregate_results([
                _mk_res("codex", [_mk_finding("P1", "Missing timeout guard", "net.py:10", scenario="socket_timeout hangs")]),
                _mk_res("gemini", [_mk_finding("P1", "Missing timeout guard", "net.py:10", scenario="socket_timeout hangs")]),
            ])
            self.assertEqual(agg_cons["active_consensus_blocking_p1"], 1)
            md_cons = cr.render_markdown_report(
                "plan-check", "plan.md", agg_cons, [], [], Path(td)
            )
            self.assertNotIn("Verdict basis", md_cons)

            # P0 -> Verdict basis MUST NOT appear.
            agg_p0 = cr.aggregate_results([
                _mk_res("codex", [_mk_finding("P0", "Data loss", "db.py:5", scenario="drop table")]),
                _mk_res("gemini", []),
            ])
            md_p0 = cr.render_markdown_report(
                "plan-check", "plan.md", agg_p0, [], [], Path(td)
            )
            self.assertNotIn("Verdict basis", md_p0)

    def test_is_quota_error_strict_matching(self) -> None:
        positives = [
            "agy (claude-opus-5-5-high): Third-party quota reached. Please switch to Gemini models.",
            "5-hour third-party usage limit reached",
            "usage limit reached for model",
            "quota exceeded for project",
            "API error: RESOURCE_EXHAUSTED",
            "HTTP 429 Too Many Requests",
            "HTTP/1.1 429",
            "status=429 rate_limit_exceeded",
            "rate_limit_exceeded",
            "rate-limit-error",
            "status_code: 429",
        ]
        negatives = [
            "429",
            "duration=429s",
            "error at line 429 in parser.py",
            "listening on port 4290",
            "found 429 findings total",
            "rate_limit = 10",
            "codex exited 1: syntax error near token",
        ]
        for txt in positives:
            self.assertTrue(cr._is_quota_error(txt), f"expected match for: {txt!r}")
        for txt in negatives:
            self.assertFalse(cr._is_quota_error(txt), f"unexpected match for: {txt!r}")

    def test_quota_exhausted_status_report_hint_and_stats_aggregation(self) -> None:
        # run_agy_backend overrides env_status="ERROR" to QUOTA_EXHAUSTED on quota message.
        agy_env = json.dumps({
            "conversation_id": "conv-q",
            "status": "ERROR",
            "error": "Third-party quota reached. Please switch to Gemini models.",
            "response": "",
        })
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/agy"):
                with mock.patch.object(cr, "run_subprocess_pg", return_value=(1, agy_env, "", False)):
                    res_agy = cr.run_agy_backend(
                        "opus", "claude-opus-5-5-high", "prompt", run_dir, cr.REVIEW_SCHEMA_PATH, run_dir, 60
                    )
            self.assertFalse(res_agy["ok"])
            self.assertEqual(res_agy["status"], "QUOTA_EXHAUSTED")

            # run_codex_backend detects quota error in structured JSONL error event.
            codex_out = json.dumps({"type": "error", "message": "HTTP 429 rate limit exceeded"})
            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/codex"):
                with mock.patch.object(cr, "prepare_isolated_codex_home", return_value=run_dir):
                    with mock.patch.object(cr, "run_subprocess_pg", return_value=(1, codex_out, "", False)):
                        res_cx = cr.run_codex_backend(
                            "prompt", run_dir, cr.REVIEW_SCHEMA_PATH, run_dir, 60
                        )
            self.assertFalse(res_cx["ok"])
            self.assertEqual(res_cx["status"], "QUOTA_EXHAUSTED")

            # render_markdown_report includes Quota hint for opus.
            agg = cr.aggregate_results([res_agy, _mk_res("codex", [])])
            md_rep = cr.render_markdown_report("blind-council", "plan.md", agg, [res_agy], [], run_dir)
            self.assertIn("QUOTA_EXHAUSTED", md_rep)
            self.assertIn("Quota hint", md_rep)
            self.assertIn("--backends codex,gemini", md_rep)

            # collect_run_stats tracks both v2.3 QUOTA_EXHAUSTED and retroactive ERROR+failed_backends text.
            now_str = cr.dt.datetime.now(cr.dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            d1 = run_dir / f"adversarial-council-blind-council-{now_str}-11111111"
            d1.mkdir()
            (d1 / "summary.json").write_text(json.dumps({
                "schema_version": 2,
                "mode": "blind-council",
                "verdict": "safe_to_ship",
                "partial": True,
                "backend_stats": [
                    {"backend": "codex", "ok": True, "status": "SUCCESS", "duration_seconds": 40.0},
                    {"backend": "opus", "ok": False, "status": "QUOTA_EXHAUSTED", "duration_seconds": 5.0},
                ],
                "failed_backends": [{"backend": "opus", "status": "QUOTA_EXHAUSTED", "error": "quota reached"}],
            }), encoding="utf-8")
            d2 = run_dir / f"adversarial-council-blind-council-{now_str}-22222222"
            d2.mkdir()
            (d2 / "summary.json").write_text(json.dumps({
                "schema_version": 2,
                "mode": "blind-council",
                "verdict": "safe_to_ship",
                "partial": True,
                "backend_stats": [
                    {"backend": "codex", "ok": True, "status": "SUCCESS", "duration_seconds": 42.0},
                    {"backend": "opus", "ok": False, "status": "ERROR", "duration_seconds": 6.0},
                ],
                "failed_backends": [
                    {"backend": "opus", "status": "ERROR", "error": "agy (claude-opus-5-5-high): Third-party quota reached."}
                ],
            }), encoding="utf-8")

            st = cr.collect_run_stats(days=7, base_dir=run_dir)
            self.assertEqual(st["per_backend"]["opus"]["quota_errors"], 2)
            self.assertEqual(st["per_backend"]["codex"]["quota_errors"], 0)
            st_md = cr.render_stats_markdown(st)
            self.assertIn("| Quota |", st_md)
            self.assertIn("| `opus` | 2 | 0 | 2 |", st_md)

    def test_skill_docs_and_manifest_v230_guardrails(self) -> None:
        plugin_root = SCRIPT_DIR.parent
        manifest = json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "2.5.0")
        fr_skill = (plugin_root / "skills" / "final-review" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("gemini-4-carbon-high", fr_skill)
        self.assertIn("gemini-helium-medium", fr_skill)
        self.assertNotIn("hydrogen", fr_skill.lower())

        schema = json.loads(cr.FINAL_REVIEW_SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertFalse(schema["additionalProperties"])
        cats = schema["properties"]["findings"]["items"]["properties"]["category"]["enum"]
        self.assertEqual(
            cats,
            ["logic_bug", "inconsistency", "hallucination", "lint_or_typing", "test_or_log_issue", "minor_bug", "security"],
        )

        for name in ("plan-check", "cross-review", "blind-council", "war-room", "final-review"):
            txt = (plugin_root / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("When NOT to use", txt, f"{name}/SKILL.md missing When NOT to use")
        for name in ("plan-check", "cross-review", "final-review"):
            txt = (plugin_root / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("Max 2 passes", txt.replace("Passes", "passes"), f"{name}/SKILL.md missing 2-pass rule")

        for fname, expected in (("rules.standard.md", "manual-only"), ("rules.no-opus.md", "manual-only-no-opus")):
            p = plugin_root / "templates" / fname
            self.assertEqual(cr.detect_rules_variant(p), expected)
            body = p.read_text(encoding="utf-8")
            self.assertIn("final-review", body)
            self.assertNotIn("Automatic read-only gates", body)

    def test_final_review_auto_scope_detects_feature_branch_with_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=str(repo), check=True)

            subprocess.run(["git", "checkout", "-q", "-b", "feat/demo"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat commit"], cwd=str(repo), check=True)
            (repo / "new_helper.py").write_text("def helper(): return 42\n", encoding="utf-8")

            sc = cr.frc.resolve_auto_git_scope(repo, scope="auto")
            self.assertEqual(sc["mode"], "branch")
            self.assertEqual(sc["base"], "main")
            self.assertTrue(sc["include_untracked"])
            self.assertIn("feat commit", sc["commit_log"])

            ctx = cr.collect_git_context(repo, base=sc["base"], include_untracked=sc["include_untracked"])
            self.assertIn("app.py", ctx["changed_files"])
            self.assertIn("new_helper.py", ctx["changed_files"])
            self.assertIn("Untracked file: new_helper.py", ctx["diff"])

    def test_final_review_static_syntax_and_anti_hallucination_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "broken.py").write_text("def bad(:\n    pass\n", encoding="utf-8")
            (repo / "ok.json").write_text('{"a": 1}\n', encoding="utf-8")
            (repo / "test_sample.py").write_text(
                "def test_empty():\n    pass\n\ndef test_good():\n    assert 1 == 1\n",
                encoding="utf-8",
            )
            diff_text = (
                "diff --git a/app.py b/app.py\n"
                "+++ b/app.py\n"
                "@@ -1,3 +1,6 @@\n"
                " # TODO: untouched legacy line must NOT trigger\n"
                "+# TODO: newly added stub\n"
                "+try:\n"
                "+    do_work()\n"
                "+except Exception:\n"
                "+    pass\n"
                "+breakpoint()\n"
                "diff --git a/test_sample.py b/test_sample.py\n"
                "+++ b/test_sample.py\n"
                "@@ -1,2 +1,2 @@\n"
                "+def test_empty():\n"
                "+    pass\n"
            )
            syn, static_rec, hints = cr.frc.run_static_and_hallucination_checks(
                repo, ["broken.py", "ok.json", "test_sample.py"], diff_text
            )
            self.assertEqual(syn["status"], "FAIL")
            self.assertIn("SyntaxError", syn["details"])
            self.assertEqual(static_rec["status"], "WARN")
            joined = "\n".join(hints)
            self.assertIn("newly added stub", joined)
            self.assertNotIn("untouched legacy line", joined)
            self.assertIn("silent_except", joined)
            self.assertIn("debug_leftover", joined)
            self.assertIn("test_empty", joined)
            self.assertNotIn("test_good", joined)

    def test_final_review_test_parser_and_log_slicer_redacts_secrets(self) -> None:
        pytest_out = (
            "FAILED tests/test_a.py::test_calc - AssertionError: 1 != 2\n"
            "=== warnings summary ===\n"
            "RuntimeWarning: coroutine was never awaited\n"
            "=== 1 failed, 2 passed, 5 skipped, 1 warning in 0.42s ===\n"
        )
        parsed = cr.frc.parse_test_output(pytest_out, "ERROR: trailing stderr", 1)
        self.assertEqual(parsed["framework"], "pytest")
        self.assertEqual(parsed["counts"]["passed"], 2)
        self.assertEqual(parsed["counts"]["failed"], 1)
        self.assertEqual(parsed["counts"]["skipped"], 5)
        self.assertEqual(parsed["counts"]["warnings"], 1)
        self.assertTrue(any("skip ratio" in a for a in parsed["anomalies"]))

        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "app.log"
            log_p.write_text(
                "\n".join([
                    "INFO startup complete",
                    "INFO heartbeat ok",
                    "INFO heartbeat ok",
                    "INFO heartbeat ok",
                    "Authorization: Bearer super-secret-jwt-value",
                    "api_key=" + "sk-" + "1234567890" + "abcdefghijklmnop",
                    "ERROR failed to connect to upstream HTTP 502",
                    "INFO shutdown",
                ]),
                encoding="utf-8",
            )
            sliced = cr.frc.slice_log_evidence([log_p])
            self.assertEqual(sliced["signal_count"], 1)
            md = sliced["markdown"]
            self.assertIn("[repeated 3x]", md)
            self.assertIn("HTTP 502", md)
            self.assertNotIn("super-secret-jwt-value", md)
            self.assertNotIn("sk-" + "1234567890" + "abcdefghijklmnop", md)
            self.assertIn("[REDACTED]", md)

    def test_final_review_verdict_floor_on_hard_and_soft_check_failures(self) -> None:
        base_ok = {"verdict": "safe_to_ship"}
        hard_agg, hard_note = cr.apply_checks_verdict_floor(base_ok, {"hard_failures": ["pytest"], "soft_failures": []})
        self.assertEqual(hard_agg["verdict"], "do_not_ship")
        self.assertIsNotNone(hard_note)

        soft_agg, soft_note = cr.apply_checks_verdict_floor(base_ok, {"hard_failures": [], "soft_failures": ["ruff"]})
        self.assertEqual(soft_agg["verdict"], "ship_after_fixes")
        self.assertIsNotNone(soft_note)

        err_agg, err_note = cr.apply_checks_verdict_floor({"verdict": "error"}, {"hard_failures": ["pytest"], "soft_failures": []})
        self.assertEqual(err_agg["verdict"], "error")
        self.assertIsNone(err_note)

    def test_cmd_final_review_defaults_recheck_stage2_and_stats_recognition(self) -> None:
        seen_backends: list = []

        def fake_parallel(**kwargs):
            seen_backends.append(list(kwargs["backends"]))
            self.assertEqual(kwargs["schema_path"], cr.FINAL_REVIEW_SCHEMA_PATH)
            return [_mk_res(b, []) for b in kwargs["backends"]]

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            run_base = Path(td) / "runs"
            run_base.mkdir()
            now_str = cr.dt.datetime.now(cr.dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            rd1 = run_base / f"adversarial-council-final-review-{now_str}-aaaaaaaa"
            rd1.mkdir()
            rd2 = run_base / f"adversarial-council-final-review-{now_str}-bbbbbbbb"
            rd2.mkdir()

            with mock.patch.object(cr, "run_backends_parallel", side_effect=fake_parallel):
                with mock.patch.object(cr, "prune_old_runs", return_value={"deleted": 0}):
                    with mock.patch.object(cr, "create_run_dir", side_effect=[rd1, rd2]):
                        # Pass 1 defaults to codex,opus,gemini
                        rc1 = cr.cmd_final_review(
                            cr.build_parser().parse_args(["final-review", "--repo", str(repo), "--no-checks", "--no-prune"])
                        )
                        # Pass 2 --recheck defaults to codex,gemini
                        rc2 = cr.cmd_final_review(
                            cr.build_parser().parse_args(["final-review", "--repo", str(repo), "--recheck", "--no-checks", "--no-prune"])
                        )
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertEqual(seen_backends[0], ["codex", "opus", "gemini"])
            self.assertEqual(seen_backends[1], ["codex", "gemini"])
            self.assertTrue((rd1 / "checks.json").is_file())
            self.assertTrue((rd1 / "evidence.md").is_file())
            self.assertTrue((rd1 / "report.md").is_file())
            self.assertIn("Automated Verification Summary", (rd1 / "report.md").read_text(encoding="utf-8"))

            st = cr.collect_run_stats(days=7, base_dir=run_base)
            self.assertEqual(st["total_runs"], 2)
            self.assertEqual(st["runs_by_mode"].get("final-review"), 2)

    def test_v231_zero_opus_stage2_routing_and_p0_corroboration(self) -> None:
        r_codex = _mk_res("codex", [_mk_finding("P0", "Socket descriptor leak on retry", "net.py:12", category="logic_bug", scenario="socket_leak")])
        r_opus = _mk_res("opus", [])
        r_gemini = _mk_res("gemini", [_mk_finding("P1", "Cache key collision bug", "cache.py:50", category="logic_bug", scenario="cache_key_bug")])
        agg = cr.aggregate_results([r_codex, r_opus, r_gemini])
        agy_calls: list = []
        cx_calls: list = []

        def fake_agy(**kwargs):
            agy_calls.append(kwargs)
            gid = json.loads(kwargs["prompt"].split("```json\n")[1].split("\n```")[0])[0]["finding_id"] if "```json\n" in kwargs["prompt"] else ""
            if kwargs["backend_name"] == "gemini_xexam":
                # Gemini refutes Codex's lone P0 -> must trigger Wave 2 Opus corroboration!
                p0_gid = [g["group_id"] for g in agg["groups"] if g["severity"] == "P0"][0]
                return {
                    "backend": "gemini_xexam",
                    "ok": True,
                    "status": "SUCCESS",
                    "duration_seconds": 5.0,
                    "parsed": {"assessments": [{"finding_id": p0_gid, "verdict": "refuted", "rationale": "not real", "evidence": "net.py:12"}]},
                }
            # Wave 2 Opus confirms P0 -> stays active!
            p0_gid = [g["group_id"] for g in agg["groups"] if g["severity"] == "P0"][0]
            return {
                "backend": kwargs["backend_name"],
                "ok": True,
                "status": "SUCCESS",
                "duration_seconds": 4.0,
                "parsed": {"assessments": [{"finding_id": p0_gid, "verdict": "confirmed", "rationale": "real leak", "evidence": "net.py:12"}]},
            }

        def fake_cx(**kwargs):
            cx_calls.append(kwargs)
            p1_gid = [g["group_id"] for g in agg["groups"] if g["severity"] == "P1"][0]
            return {
                "backend": "codex_xexam",
                "ok": True,
                "status": "SUCCESS",
                "duration_seconds": 3.0,
                "parsed": {"assessments": [{"finding_id": p1_gid, "verdict": "confirmed", "rationale": "real collision", "evidence": "cache.py:50"}]},
            }

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(cr, "run_agy_backend", side_effect=fake_agy):
                with mock.patch.object(cr, "run_codex_backend", side_effect=fake_cx):
                    ce_map, ce_res, assigned = cr.run_stage2_cross_exam(
                        "summary",
                        agg,
                        Path(td),
                        Path(td),
                        60,
                        effective_models={"gemini": "gemini-4-neon-xhigh", "opus": "claude-opus-5-5-high"},
                    )
        # Wave 1 used STAGE2_GEMINI_MODEL (not xhigh!), Wave 2 used STAGE2_OPUS_MODEL (not high!).
        self.assertEqual([c["backend_name"] for c in agy_calls], ["gemini_xexam", "opus_xexam_p0"])
        self.assertEqual(agy_calls[0]["model_id"], cr.STAGE2_GEMINI_MODEL)
        self.assertEqual(agy_calls[1]["model_id"], cr.STAGE2_OPUS_MODEL)
        self.assertEqual(len(cx_calls), 1)
        final = cr.finalize_aggregation(
            agg["groups"], [r_codex, r_opus, r_gemini],
            cross_exam_map=ce_map, cross_exam_results=ce_res, valid_examiner_ids=assigned,
        )
        p0_grp = [g for g in final["groups"] if g["severity"] == "P0"][0]
        self.assertEqual(p0_grp["cross_exam"]["status"], "confirmed")
        self.assertEqual(final["verdict"], "do_not_ship")

    def test_v231_stage2_completeness_and_total_failure_telemetry(self) -> None:
        r_codex = _mk_res("codex", [_mk_finding("P0", "Critical data loss bug", "db.py:9", scenario="db_loss")])
        agg = cr.aggregate_results([r_codex, _mk_res("opus", []), _mk_res("gemini", [])])
        p0_gid = agg["groups"][0]["group_id"]
        # 2 examiners assigned, only 1 refutes (other timed out) -> must NOT erase P0!
        ce_map = {p0_gid: [{"examiner": "gemini", "verdict": "refuted", "rationale": "r", "evidence": "e"}]}
        ce_res = [
            {"backend": "gemini_xexam", "backend_key": "gemini", "ok": True, "status": "SUCCESS", "duration_seconds": 5.0, "usage": {"input_tokens": 100}},
            {"backend": "opus_xexam_p0", "backend_key": "opus", "ok": False, "status": "QUOTA_EXHAUSTED", "duration_seconds": 2.0, "error": "quota reached", "usage": {}},
        ]
        assigned = {"gemini": {p0_gid}, "opus": {p0_gid}}
        final = cr.finalize_aggregation(
            agg["groups"], [r_codex, _mk_res("opus", []), _mk_res("gemini", [])],
            cross_exam_map=ce_map, cross_exam_results=ce_res, valid_examiner_ids=assigned,
        )
        self.assertTrue(final["stage2_partial"])
        self.assertTrue(final["partial"])
        self.assertEqual(final["groups"][0]["cross_exam"]["status"], "needs_human")
        self.assertEqual(final["active_severity_counts"]["P0"], 1)
        self.assertEqual(final["verdict"], "do_not_ship")
        with tempfile.TemporaryDirectory() as td:
            md = cr.render_markdown_report("final-review", "t", final, [], ce_res, Path(td))
            self.assertIn("[Stage 2]", md)
            self.assertIn("QUOTA_EXHAUSTED", md)

            # Historical list-based cross_exam.json must be read by collect_run_stats.
            now_str = cr.dt.datetime.now(cr.dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            d_hist = Path(td) / f"adversarial-council-blind-council-{now_str}-12345678"
            d_hist.mkdir()
            (d_hist / "summary.json").write_text(json.dumps({
                "schema_version": 2, "mode": "blind-council", "verdict": "do_not_ship", "partial": False,
                "backend_stats": [{"backend": "opus", "ok": True, "status": "SUCCESS", "duration_seconds": 30.0, "usage_tokens": {"input_tokens": 500}}],
            }), encoding="utf-8")
            (d_hist / "cross_exam.json").write_text(json.dumps([
                {"backend": "opus_xexam", "backend_key": "opus", "ok": False, "status": "QUOTA_EXHAUSTED", "error": "quota reached", "usage": {"input_tokens": 250}},
            ]), encoding="utf-8")
            st = cr.collect_run_stats(days=7, base_dir=Path(td))
            self.assertEqual(st["per_backend"]["opus"]["runs"], 1)
            self.assertEqual(st["per_backend"]["opus"]["stage2_runs"], 1)
            self.assertEqual(st["per_backend"]["opus"]["stage2_quota_errors"], 1)
            self.assertEqual(st["per_backend"]["opus"]["quota_errors"], 1)
            self.assertEqual(st["per_backend"]["opus"]["input_tokens"], 750)

    def test_v231_final_review_skips_opus_on_hard_failures_and_supports_prior_summary(self) -> None:
        # Non-syntax hard failures (tests / verify / repo-check) keep Opus enabled; syntax failures skip Opus.
        b_test_fail, note_test_fail = cr.resolve_default_backends(
            "final-review", None, hard_failures=["pytest"], opus_available=True
        )
        self.assertEqual(b_test_fail, ["codex", "opus", "gemini"])
        self.assertIsNone(note_test_fail)
        b_auto, note = cr.resolve_default_backends(
            "final-review", None, hard_failures=["syntax"], opus_available=True
        )
        self.assertEqual(b_auto, ["codex", "gemini"])
        self.assertIn("Opus 5.5 skipped automatically", note or "")
        self.assertIn("syntax", note or "")
        b_forced, note2 = cr.resolve_default_backends(
            "final-review", "codex,opus,gemini", hard_failures=["syntax"], opus_available=True
        )
        self.assertEqual(b_forced, ["codex", "opus", "gemini"])
        self.assertIsNone(note2)
        b_no_opus, note_no_opus = cr.resolve_default_backends(
            "final-review", None, hard_failures=["syntax"], opus_available=False
        )
        self.assertEqual(b_no_opus, ["codex", "gemini"])
        self.assertIn("disabled on this host", note_no_opus or "")

        with tempfile.TemporaryDirectory() as td:
            ps = Path(td) / "summary.json"
            ps.write_text(json.dumps({
                "hard_failures": ["unittest"],
                "groups": [
                    {"group_id": "G-111111", "severity": "P1", "location": "a.py:10", "title": "Off by one", "entries": [{"finding": {"suggested_fix": "use <="}}]},
                    {"group_id": "G-222222", "severity": "P1", "location": "b.py:20", "title": "Refuted noise", "cross_exam": {"status": "refuted"}, "entries": [{}]},
                ],
            }), encoding="utf-8")
            blk = cr._load_prior_blockers_block(str(ps))
            self.assertIn("G-111111", blk)
            self.assertIn("unittest", blk)
            self.assertNotIn("G-222222", blk)

    def test_v231_stage2_diff_excerpt_selects_late_hunk(self) -> None:
        filler = "\n".join(f"+filler_{i} = {i}" for i in range(400))
        big_diff = (
            "diff --git a/early.py b/early.py\n"
            "+++ b/early.py\n"
            "@@ -1,4 +1,400 @@\n"
            f"{filler}\n"
            "diff --git a/late.py b/late.py\n"
            "+++ b/late.py\n"
            "@@ -100,4 +100,5 @@\n"
            " def calc(x):\n"
            "-    return x - 1\n"
            "+    return x + 1\n"
        )
        ex = cr.build_stage2_diff_excerpt(big_diff, [{"location": "late.py:101"}])
        self.assertIn("late.py", ex)
        self.assertIn("return x + 1", ex)
        self.assertNotIn("filler_10", ex)

    def test_v231_nongit_scope_and_git_scope_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "mod.py").write_text("x = 1\n", encoding="utf-8")
            (d / ".env").write_text("SECRET=abc\n", encoding="utf-8")
            sc = cr.frc.resolve_auto_git_scope(d)
            self.assertEqual(sc["mode"], "nongit")
            self.assertFalse(sc["is_git"])
            ctx = cr.collect_nongit_context(d)
            self.assertEqual(ctx["target"], "directory (non-git)")
            self.assertIn("mod.py", ctx["changed_files"])
            self.assertNotIn(".env", ctx["changed_files"])

            # Clean --uncommitted stays uncommitted (clean), dirty --scope head flags working_tree_matches_scope=False.
            repo = d / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
            u_clean = cr.collect_git_context(repo, force_uncommitted=True)
            self.assertEqual(u_clean["target"], "uncommitted (clean)")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            h_dirty = cr.frc.resolve_auto_git_scope(repo, scope="head")
            self.assertFalse(h_dirty["working_tree_matches_scope"])

    def test_v231_pytest_signals_cargo_lock_and_test_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            js_repo = Path(td) / "js"
            (js_repo / "tests").mkdir(parents=True)
            (js_repo / "tests" / "app.test.js").write_text("test('ok', () => {});\n", encoding="utf-8")
            self.assertFalse(cr.frc._has_pytest_signals(js_repo))

            rs_repo = Path(td) / "rs"
            rs_repo.mkdir()
            (rs_repo / "Cargo.toml").write_text("[package]\nname='x'\nversion='0.1.0'\n", encoding="utf-8")
            (rs_repo / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
            with mock.patch.object(cr.frc, "_find_tool", return_value="/usr/bin/cargo"):
                lints = cr.frc.detect_and_run_linters(rs_repo, ["lib.rs"], rs_repo)
            self.assertEqual(lints[0]["status"], "SKIPPED")
            self.assertIn("Cargo.lock absent", lints[0]["summary"])

            # pytest -q summary without === borders.
            q_parsed = cr.frc.parse_test_output("1 failed, 4 passed in 0.21s\n", "", 0)
            self.assertEqual(q_parsed["framework"], "pytest")
            self.assertEqual(q_parsed["counts"]["failed"], 1)
            self.assertEqual(q_parsed["counts"]["passed"], 4)

            # Nested unittest discovery respects __init__.py package chain.
            py_repo = Path(td) / "py"
            (py_repo / "tests" / "unit").mkdir(parents=True)
            (py_repo / "tests" / "unit" / "test_nested.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
            self.assertEqual(cr.frc._find_unittest_dir(py_repo), py_repo / "tests" / "unit")
            (py_repo / "tests" / "unit" / "__init__.py").write_text("", encoding="utf-8")
            self.assertEqual(cr.frc._find_unittest_dir(py_repo), py_repo / "tests")

    def test_v231_ast_comment_scanner_has_zero_false_positives_on_self(self) -> None:
        checks_p = SCRIPT_DIR / "final_review_checks.py"
        tests_p = SCRIPT_DIR / "test_council_runner.py"
        fake_diff = (
            f"# File: final_review_checks.py\n{checks_p.read_text(encoding='utf-8')}\n\n"
            f"# File: test_council_runner.py\n{tests_p.read_text(encoding='utf-8')}\n"
        )
        syn, static_rec, hints = cr.frc.run_static_and_hallucination_checks(
            SCRIPT_DIR, ["final_review_checks.py", "test_council_runner.py"], fake_diff
        )
        self.assertEqual(syn["status"], "PASS")
        self.assertEqual(static_rec["status"], "PASS", f"unexpected self-scan hints: {hints}")

    def test_v231_hardened_redaction_and_prep_dir_pruning(self) -> None:
        raw = (
            '{"password": "my-json-password", "ok": true}\n'
            "url=https://alice:hunter2@example.com/api\n"
            "key=" + "AKIA" + "IOSFODNN7EXAMPLE\n"
            "gkey=" + "AIza" + "SyDummyGoogleApiKeyValue12345678901\n"
            "-----BEGIN " + "RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEA\n"
            "ERROR: trailing diagnostic MUST survive\n"
        )
        red = cr.frc.redact_secrets(raw)
        self.assertNotIn("my-json-password", red)
        self.assertNotIn("hunter2", red)
        self.assertNotIn("AKIA" + "IOSFODNN7EXAMPLE", red)
        self.assertNotIn("AIza" + "SyDummyGoogleApiKeyValue12345678901", red)
        self.assertIn("[REDACTED_PRIVATE_KEY]", red)
        self.assertIn("trailing diagnostic MUST survive", red)

        # Prep dirs are pruned via PREP_DIR_NAME_RE without affecting collect_run_stats.
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            old_ts = time.time() - 10 * 86400
            for i in range(32):
                day = 1 + (i // 24)
                hr = i % 24
                p = base / f"adversarial-council-final-prep-202611{day:02d}-{hr:02d}0000-000000{i:02x}"
                p.mkdir()
                os.utime(str(p), (old_ts, old_ts))
            pr = cr.prune_old_runs(base_dir=base, max_age_days=7, keep_newest=30)
            self.assertEqual(pr["deleted"], 2)
            st = cr.collect_run_stats(days=30, base_dir=base)
            self.assertEqual(st["skipped_incomplete"], 0)

    def test_v231_agy_preamble_preservation_and_codex_structured_quota(self) -> None:
        huge = "A" * (cr.AGY_INLINE_PROMPT_LIMIT + 50)
        captured: dict = {}

        def fake_pg(cmd, **kwargs):
            captured["cmd"] = cmd
            return 1, json.dumps({"status": "ERROR", "error": "", "response": "HTTP 429 too many requests"}), "", False

        with tempfile.TemporaryDirectory() as td:
            rd = Path(td)
            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/agy"):
                with mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_pg):
                    res = cr.run_agy_backend(
                        "gemini", cr.BACKEND_MODELS["gemini"], huge, rd, cr.FINAL_REVIEW_SCHEMA_PATH, rd, 60,
                        preamble=cr.FINAL_REVIEW_PREAMBLE,
                    )
        self.assertIn("12-16 total read-only calls", captured["cmd"][-1])
        self.assertEqual(res["status"], "QUOTA_EXHAUSTED")

        # Codex structured error vs unrelated JSONL content mentioning rate_limit.
        cx_real = json.dumps({"type": "turn.failed", "error": {"message": "rate_limit_exceeded"}})
        cx_fp = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "rate_limit = 10"}})
        self.assertIn("rate_limit_exceeded", cr._extract_codex_error_text(cx_real))
        self.assertEqual(cr._extract_codex_error_text(cx_fp), "")

    def test_v232_schema_validation_rejects_malformed_without_masking_cli_or_quota(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = Path(td)
            # 1. Valid empty {} fails schema validation in Codex when rc==0.
            def fake_cx_empty(cmd, **kwargs):
                msg = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}})
                return 0, msg, "", False

            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/codex"), \
                 mock.patch.object(cr, "prepare_isolated_codex_home", return_value=rd), \
                 mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_cx_empty):
                res_cx = cr.run_codex_backend("p", rd, cr.FINAL_REVIEW_SCHEMA_PATH, rd, 60)
            self.assertFalse(res_cx["ok"])
            self.assertIsNone(res_cx["parsed"])
            self.assertIn("schema validation failed", res_cx["error"])

            # 2. Bad verdict enum fails schema validation in agy when rc==0 & SUCCESS.
            bad_review = {
                "verdict": "maybe_ship",
                "summary": "s",
                "simplicity_counterfactual": "none",
                "findings": [],
                "residual_risks": [],
                "checked_scope": [],
            }

            def fake_agy_bad(cmd, **kwargs):
                return 0, json.dumps({"status": "SUCCESS", "structured_output": bad_review, "response": ""}), "", False

            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/agy"), \
                 mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_agy_bad):
                res_agy = cr.run_agy_backend("gemini", cr.BACKEND_MODELS["gemini"], "p", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)
            self.assertFalse(res_agy["ok"])
            self.assertIsNone(res_agy["parsed"])
            self.assertEqual(res_agy["status"], "ERROR")
            self.assertIn("schema validation failed", res_agy["error"])

            # 3. Non-zero CLI exit with JSON quota error preserves QUOTA_EXHAUSTED (not masked by schema).
            def fake_cx_quota(cmd, **kwargs):
                msg = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"error":"rate_limit_exceeded"}'}})
                return 1, msg, "429 rate limit exceeded", False

            with mock.patch.object(cr, "resolve_binary", return_value="/usr/bin/codex"), \
                 mock.patch.object(cr, "prepare_isolated_codex_home", return_value=rd), \
                 mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_cx_quota):
                res_q = cr.run_codex_backend("p", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)
            self.assertFalse(res_q["ok"])
            self.assertEqual(res_q["status"], "QUOTA_EXHAUSTED")
            self.assertNotIn("schema validation failed", res_q["error"])

            # 4. Missing/unreadable schema returns (False, reason) instead of raising.
            ok_s, err_s = cr.validate_schema_payload({"verdict": "safe_to_ship"}, rd / "missing.schema.json")
            self.assertFalse(ok_s)
            self.assertIn("unable to load schema", err_s)

            # 5. Deadline-skipped Codex reports effective skip message.
            res_dl = cr.run_codex_backend("p", rd, cr.REVIEW_SCHEMA_PATH, rd, 300, deadline=time.monotonic() - 10)
            self.assertFalse(res_dl["ok"])
            self.assertIn("deadline exhausted", res_dl["error"])

    def test_v232_stage2_duplicate_examiner_p0_corroboration_and_conflict(self) -> None:
        p0_group = {
            "group_id": "G-p0dup1",
            "severity": "P0",
            "category": "logic_bug",
            "title": "Critical crash",
            "location": "app.py:10",
            "families": ["openai"],
            "high_sev_families": ["openai"],
            "supporters": ["codex"],
            "is_consensus": False,
            "is_consensus_blocking_p1": False,
            "lone_backend": "codex",
            "lone_family": "openai",
            "entries": [{"ref": "codex:0", "backend": "codex", "family": "openai", "finding": {"scenario": "boom", "evidence": "app.py:10"}}],
        }
        s1_results = [
            {"backend": "codex", "backend_key": "codex", "ok": True, "status": "SUCCESS", "duration_seconds": 1.0, "parsed": {"summary": "s", "simplicity_counterfactual": "", "residual_risks": []}},
            {"backend": "opus", "backend_key": "opus", "ok": True, "status": "SUCCESS", "duration_seconds": 1.0, "parsed": {"summary": "s", "simplicity_counterfactual": "", "residual_risks": []}},
            {"backend": "gemini", "backend_key": "gemini", "ok": True, "status": "SUCCESS", "duration_seconds": 1.0, "parsed": {"summary": "s", "simplicity_counterfactual": "", "residual_risks": []}},
        ]
        init_agg = cr.finalize_aggregation([p0_group], s1_results)

        called_peers = []

        def fake_agy(backend_name, model_id, prompt, repo_dir, schema_path, run_dir, timeout, **kwargs):
            called_peers.append((backend_name, model_id))
            if backend_name.startswith("gemini"):
                return {
                    "backend": backend_name,
                    "model": model_id,
                    "ok": True,
                    "status": "SUCCESS",
                    "duration_seconds": 0.1,
                    "parsed": {
                        "assessments": [
                            {"finding_id": "G-p0dup1", "verdict": "refuted", "rationale": "dup1", "evidence": "e"},
                            {"finding_id": "G-p0dup1", "verdict": "refuted", "rationale": "dup2", "evidence": "e"},
                        ]
                    },
                }
            # Wave 2 Opus corroborates with confirmed.
            return {
                "backend": backend_name,
                "model": model_id,
                "ok": True,
                "status": "SUCCESS",
                "duration_seconds": 0.1,
                "parsed": {
                    "assessments": [
                        {"finding_id": "G-p0dup1", "verdict": "confirmed", "rationale": "real", "evidence": "e"},
                    ]
                },
            }

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(cr, "run_agy_backend", side_effect=fake_agy):
                ce_map, ce_results, assigned = cr.run_stage2_cross_exam("ctx", init_agg, Path(td), Path(td), 60)
        self.assertEqual(len(ce_map["G-p0dup1"]), 2)
        self.assertTrue(any(name.startswith("opus") for name, _ in called_peers))
        agg = cr.finalize_aggregation([p0_group], s1_results, cross_exam_map=ce_map, cross_exam_results=ce_results, valid_examiner_ids=assigned)
        self.assertEqual(agg["groups"][0]["cross_exam"]["status"], "confirmed")
        self.assertEqual(agg["verdict"], "do_not_ship")

        # Conflicting duplicate verdicts from one examiner -> needs_human.
        conflict_map = {
            "G-p0dup1": [
                {"examiner": "gemini", "verdict": "refuted", "rationale": "no", "evidence": "e"},
                {"examiner": "gemini", "verdict": "confirmed", "rationale": "yes", "evidence": "e"},
            ]
        }
        agg_conf = cr.finalize_aggregation([p0_group], s1_results, cross_exam_map=conflict_map, valid_examiner_ids={"gemini": {"G-p0dup1"}})
        self.assertEqual(agg_conf["groups"][0]["cross_exam"]["status"], "needs_human")
        self.assertIn("conflicting duplicate", agg_conf["groups"][0]["cross_exam"]["assessments"][0]["rationale"])

        # Omitted finding_id from ok=True peer marks stage2_partial=True & partial=True.
        ok_empty_ce = [{"backend": "gemini", "backend_key": "gemini", "ok": True, "status": "SUCCESS", "duration_seconds": 0.1}]
        agg_inc = cr.finalize_aggregation(
            [p0_group], s1_results, cross_exam_map={}, cross_exam_results=ok_empty_ce, valid_examiner_ids={"gemini": {"G-p0dup1"}}
        )
        self.assertTrue(agg_inc["stage2_partial"])
        self.assertTrue(agg_inc["partial"])
        self.assertEqual(agg_inc["stage2_incomplete_ids"], ["G-p0dup1"])

        # Budget-skipped Stage 2 with lone P0 marks stage2_partial=True.
        agg_skip = cr.finalize_aggregation([p0_group], s1_results, stage2_skipped_reason="insufficient remaining budget")
        self.assertTrue(agg_skip["stage2_partial"])
        self.assertTrue(agg_skip["partial"])

    def test_v232_outbound_secret_redaction_stage1_stage2_tracked_and_meta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)

            (repo / ".env").write_text("DB_PASSWORD=envSentinelValue123\n", encoding="utf-8")
            (repo / "app.py").write_text(
                "DB_PASSWORD='oldDbPassword999'\n"
                "-----BEGIN " + "RSA PRIVATE KEY-----\n"
                "MIIEowIBAAKCAQEASENTINELKEYBODY\n",
                encoding="utf-8",
            )
            (repo / "AGENTS.md").write_text("GITHUB_TOKEN=agentsTokenSentinel99\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init with " + "ghp_" + "1234567890" + "abcdefghijklmno"], cwd=str(repo), check=True)

            # Mutate tracked .env and app.py (removing truncated PEM line) + untracked secret file.
            (repo / ".env").write_text("DB_PASSWORD=envSentinelValue456\n", encoding="utf-8")
            (repo / "app.py").write_text("DB_PASSWORD='newDbPassword777'\n", encoding="utf-8")
            (repo / "new_untracked.py").write_text("API_KEY='untrackedSentinel888'\n", encoding="utf-8")

            ctx = cr.collect_git_context(repo, force_uncommitted=True)
            for outbound in (ctx["diff"], ctx["redacted_full_diff"], ctx["stat"]):
                self.assertNotIn("envSentinelValue456", outbound)
                self.assertNotIn("oldDbPassword999", outbound)
                self.assertNotIn("newDbPassword777", outbound)
                self.assertNotIn("MIIEowIBAAKCAQEASENTINELKEYBODY", outbound)
                self.assertNotIn("untrackedSentinel888", outbound)
            self.assertIn("Sensitive file diff omitted: .env", ctx["diff"])
            self.assertIn("[REDACTED_PRIVATE_KEY]", ctx["diff"])
            # Raw untracked_diff stays local for mechanical prechecks.
            self.assertIn("untrackedSentinel888", ctx["untruncated_diff"])

            # Commit stat suppresses commit message body.
            h_ctx = cr.collect_git_context(repo, commit="HEAD")
            self.assertNotIn("ghp_" + "1234567890" + "abcdefghijklmno", h_ctx["stat"])

            # Repository guidelines are redacted centrally.
            gl = cr.load_repo_guidelines(repo)
            self.assertNotIn("agentsTokenSentinel99", gl)
            self.assertIn("[REDACTED]", gl)

    def test_v232_prior_blockers_compact_packing_and_truncation_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            groups = []
            for i in range(12):
                groups.append({
                    "group_id": f"G-{i:06d}",
                    "severity": "P1",
                    "location": f"mod_{i}.py:{i + 1}",
                    "title": f"Blocker title number {i}",
                    "entries": [{"finding": {"suggested_fix": "F" * 180}}],
                    "cross_exam": None,
                })
            sp = Path(td) / "summary.json"
            sp.write_text(json.dumps({"groups": groups, "hard_failures": [], "soft_failures": []}), encoding="utf-8")
            block = cr._load_prior_blockers_block(str(sp), max_bytes=900)
            for i in range(12):
                self.assertIn(f"G-{i:06d}", block)
            # Tight budget forces explicit truncation marker.
            tight = cr._load_prior_blockers_block(str(sp), max_bytes=260)
            self.assertIn("[PRIOR BLOCKERS TRUNCATED:", tight)

    def test_v232_git_scope_lockfile_mixed_files_quoted_paths_and_scanner_alignment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)

            (repo / "package-lock.json").write_text('{"v": 1}\n', encoding="utf-8")
            (repo / "sub").mkdir()
            (repo / "sub" / "tracked.py").write_text("a = 1\n", encoding="utf-8")
            spaced = repo / 'dir with spaces'
            spaced.mkdir()
            quoted_name = 'привет "x".py'
            (spaced / quoted_name).write_text("v = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # 1. Lockfile-only uncommitted edit stays uncommitted (never HEAD / clean).
            (repo / "package-lock.json").write_text('{"v": 2}\n', encoding="utf-8")
            lf_ctx = cr.collect_git_context(repo)
            self.assertEqual(lf_ctx["target"], "uncommitted")
            self.assertIn("package-lock.json", lf_ctx["changed_files"])
            self.assertIn("noisy-diff exclusions", lf_ctx["stat"])
            subprocess.run(["git", "checkout", "--", "package-lock.json"], cwd=str(repo), check=True)

            # 2. Mixed --files from subdirectory includes tracked diff AND untracked snapshot without duplicate.
            (repo / "sub" / "tracked.py").write_text("a = 2\n", encoding="utf-8")
            (repo / "sub" / "new_file.py").write_text("b = 3\n", encoding="utf-8")
            sub_ctx = cr.collect_git_context(repo / "sub", files=["tracked.py", "new_file.py"])
            self.assertIn("# Unstaged diff", sub_ctx["diff"])
            self.assertIn("# File: new_file.py", sub_ctx["diff"])
            self.assertNotIn("# File: tracked.py", sub_ctx["diff"])
            subprocess.run(["git", "checkout", "--", "sub/tracked.py"], cwd=str(repo), check=True)
            (repo / "sub" / "new_file.py").unlink()

            # 3. Mixed UTF-8 + quote C-quoted path decoding (no latin1 crash!) and header-state isolation.
            dec = cr.frc.unquote_git_path(r'"b/привет \"x\".py"')
            self.assertEqual(dec, 'b/привет "x".py')
            synth_diff = (
                'diff --git "a/dir with spaces/привет \\"x\\".py" "b/dir with spaces/привет \\"x\\".py"\n'
                '--- "a/dir with spaces/привет \\"x\\".py"\n'
                '+++ "b/dir with spaces/привет \\"x\\".py"\n'
                "@@ -1 +1,2 @@\n"
                " v = 1\n"
                "+++ not a header\n"
                "diff --git a/deleted.py b/deleted.py\n"
                "--- a/deleted.py\n"
                "+++ /dev/null\n"
                "@@ -1 +0,0 @@\n"
                "-bye\n"
            )
            added, _, _ = cr.frc._parse_diff_added_lines(synth_diff)
            target_key = 'dir with spaces/привет "x".py'
            self.assertIn(target_key, added)
            secs = cr._split_diff_sections(synth_diff)
            sec_paths = [p for p, _ in secs]
            self.assertIn(target_key, sec_paths)
            self.assertIn("deleted.py", sec_paths)

            # 4. Staged edit + full revert produces scanner_diff == "" (not None).
            (repo / "sub" / "tracked.py").write_text("a = 99\n", encoding="utf-8")
            subprocess.run(["git", "add", "sub/tracked.py"], cwd=str(repo), check=True)
            (repo / "sub" / "tracked.py").write_text("a = 1\n", encoding="utf-8")
            rev_ctx = cr.collect_git_context(repo)
            self.assertIsNotNone(rev_ctx["scanner_diff"])
            self.assertEqual(rev_ctx["scanner_diff"], "")
            subprocess.run(["git", "reset", "-q", "HEAD", "--", "sub/tracked.py"], cwd=str(repo), check=True)

            # 5. Non-git >40 files sets truncated=True without byte-cap wording.
            ng = Path(td) / "ng"
            ng.mkdir()
            for i in range(42):
                (ng / f"f{i:02d}.py").write_text("x = 1\n", encoding="utf-8")
            ng_ctx = cr.collect_nongit_context(ng, max_files=40)
            self.assertTrue(ng_ctx["truncated"])
            self.assertFalse(ng_ctx["diff_bytes_truncated"])
            note = cr._format_truncation_note(ng_ctx)
            self.assertIn("more than 40 files", note)
            self.assertNotIn("bytes to", note)

    def test_v232_checks_unittest_multisuite_deadlines_and_go_vendor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1. Real unittest.TestCase inside nested non-package subdir runs and passes when pytest is absent.
            ut_repo = d / "ut_repo"
            (ut_repo / "tests" / "unit").mkdir(parents=True)
            (ut_repo / "tests" / "unit" / "test_real.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            with mock.patch.object(cr.frc, "_find_tool", return_value=None):
                t_rec = cr.frc.detect_and_run_tests(ut_repo, d)
            self.assertEqual(t_rec["status"], "PASS")
            self.assertEqual(t_rec["parsed"]["counts"]["passed"], 1)

            # *_test.py-only directory does NOT trigger 0-test unittest discover.
            ut_only = d / "ut_only"
            ut_only.mkdir()
            (ut_only / "foo_test.py").write_text("def test_x(): assert True\n", encoding="utf-8")
            self.assertEqual(cr.frc._find_unittest_candidates(ut_only), [])

            # 2. Multi-suite mixed pytest + unittest aggregates counts & ignores fake log text.
            mixed_out = (
                "1 failed, 2 passed in 0.10s\n"
                "=== 3 passed in 0.05s ===\n"
                "Ran 4 tests in 0.02s\n"
                "suite2 log says failures=99 errors=50\n"
                "OK\n"
            )
            mp = cr.frc.parse_test_output(mixed_out, "", 0)
            self.assertEqual(mp["framework"], "mixed")
            self.assertEqual(mp["counts"]["failed"], 1)
            self.assertEqual(mp["counts"]["passed"], 9)

            green_two_ut = (
                "Ran 2 tests in 0.01s\n"
                "OK\n"
                "noise mentioning failures=7\n"
                "Ran 3 tests in 0.01s\n"
                "OK\n"
            )
            gp = cr.frc.parse_test_output(green_two_ut, "", 0)
            self.assertEqual(gp["framework"], "unittest")
            self.assertEqual(gp["counts"]["failed"], 0)
            self.assertEqual(gp["counts"]["passed"], 5)

            # 3. Syntax deadline hit returns TIMEOUT even when checked_count == 0.
            syn_to, _, _ = cr.frc.run_static_and_hallucination_checks(
                d, ["missing.py"], "", deadline=time.monotonic() - 1
            )
            self.assertEqual(syn_to["status"], "TIMEOUT")

            # 4. Large >2 MB file skip reported cleanly.
            big_p = d / "huge.json"
            big_p.write_bytes(b" " * (cr.frc.MAX_STATIC_FILE_BYTES + 16))
            syn_big, _, _ = cr.frc.run_static_and_hallucination_checks(d, ["huge.json"], "")
            self.assertEqual(syn_big["status"], "SKIPPED")
            self.assertIn("large file", syn_big["summary"])

            # 5. vendor/*_test.go is skipped by _has_file_with_suffix.
            go_repo = d / "go_repo"
            (go_repo / "vendor" / "pkg").mkdir(parents=True)
            (go_repo / "vendor" / "pkg" / "v_test.go").write_text("package pkg\n", encoding="utf-8")
            self.assertFalse(cr.frc._has_file_with_suffix(go_repo, "_test.go"))

            # 6. collect_final_review_evidence still slices explicit log file even after tiny checks_timeout.
            lf = d / "app.log"
            lf.write_text("ERROR: boom sentinel log line\n", encoding="utf-8")
            ev = cr.frc.collect_final_review_evidence(
                d, [], "", d, log_files=[lf], no_checks=True, checks_timeout=1
            )
            self.assertIn("boom sentinel log line", ev["evidence_markdown"])

    def test_v233_variant_a_gemini_model_routing_and_env_overrides(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADVERSARIAL_COUNCIL_GEMINI_MODEL", None)
            os.environ.pop("ADVERSARIAL_COUNCIL_FINAL_REVIEW_GEMINI_MODEL", None)
            self.assertEqual(cr.resolve_gemini_model("final-review", None), "gemini-4-carbon-high")
            self.assertEqual(cr.resolve_gemini_model("plan-check", None), "gemini-4-neon-xhigh")
            self.assertEqual(cr.resolve_gemini_model("code-review", None), "gemini-4-neon-xhigh")
            self.assertEqual(cr.resolve_gemini_model("blind-council", None), "gemini-4-neon-xhigh")
            # Generic env override applies to all modes unless mode-specific env or CLI is set.
            os.environ["ADVERSARIAL_COUNCIL_GEMINI_MODEL"] = "gemini-4-neon-high"
            self.assertEqual(cr.resolve_gemini_model("final-review", None), "gemini-4-neon-high")
            self.assertEqual(cr.resolve_gemini_model("plan-check", None), "gemini-4-neon-high")
            # Mode-specific env beats generic env on final-review.
            os.environ["ADVERSARIAL_COUNCIL_FINAL_REVIEW_GEMINI_MODEL"] = "gemini-4-carbon-medium"
            self.assertEqual(cr.resolve_gemini_model("final-review", None), "gemini-4-carbon-medium")
            self.assertEqual(cr.resolve_gemini_model("plan-check", None), "gemini-4-neon-high")
            # Explicit CLI flag wins over both env vars.
            self.assertEqual(cr.resolve_gemini_model("final-review", "gemini-4-neon-xhigh"), "gemini-4-neon-xhigh")

        # Verify cmd_plan_check vs cmd_final_review forward Variant A models to run_backends_parallel.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            plan_p = d / "plan.md"
            plan_p.write_text("# Test plan\n", encoding="utf-8")
            (d / "mod.py").write_text("x = 1\n", encoding="utf-8")
            captured = {}

            def fake_run(backends, **kwargs):
                captured["gemini_model"] = kwargs.get("gemini_model")
                captured["codex_reasoning"] = kwargs.get("codex_reasoning")
                return [
                    {
                        "backend": b,
                        "backend_key": b,
                        "model": kwargs.get("gemini_model") if b == "gemini" else "gpt-6.3-astra",
                        "ok": True,
                        "status": "SUCCESS",
                        "duration_seconds": 0.1,
                        "parsed": {
                            "verdict": "safe_to_ship",
                            "summary": "ok",
                            "simplicity_counterfactual": "",
                            "findings": [],
                            "residual_risks": [],
                            "checked_scope": [],
                        },
                    }
                    for b in backends
                ]

            parser = cr.build_parser()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADVERSARIAL_COUNCIL_GEMINI_MODEL", None)
                os.environ.pop("ADVERSARIAL_COUNCIL_FINAL_REVIEW_GEMINI_MODEL", None)
                os.environ.pop("ADVERSARIAL_COUNCIL_CODEX_REASONING", None)
                with mock.patch.object(cr, "create_run_dir", return_value=d / "r1"), \
                     mock.patch.object(cr, "run_backends_parallel", side_effect=fake_run):
                    (d / "r1").mkdir()
                    p_args = parser.parse_args(["plan-check", "--plan-file", str(plan_p), "--repo", str(d), "--no-prune", "--no-semantic-merge"])
                    cr.cmd_plan_check(p_args)
                self.assertEqual(captured["gemini_model"], "gemini-4-neon-xhigh")
                self.assertEqual(captured["codex_reasoning"], "high")

                with mock.patch.object(cr, "create_run_dir", return_value=d / "r2"), \
                     mock.patch.object(cr, "run_backends_parallel", side_effect=fake_run):
                    (d / "r2").mkdir()
                    fr_args = parser.parse_args(["final-review", "--repo", str(d), "--no-checks", "--no-cross-exam", "--no-prune", "--no-semantic-merge"])
                    cr.cmd_final_review(fr_args)
                self.assertEqual(captured["gemini_model"], "gemini-4-carbon-high")
                self.assertEqual(captured["codex_reasoning"], "xhigh")

    def test_v233_codex_effort_routing_cli_flag_validation_and_report_visibility(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADVERSARIAL_COUNCIL_CODEX_REASONING", None)
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None), "xhigh")
            self.assertEqual(cr.resolve_codex_reasoning("blind-council", None), "xhigh")
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None, recheck=True), "high")
            self.assertEqual(cr.resolve_codex_reasoning("blind-council", None, recheck=True), "high")
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None, hard_failures=["pytest"]), "xhigh")
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None, hard_failures=["verify", "repo-check"]), "xhigh")
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None, hard_failures=["syntax"]), "high")
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None, hard_failures=["syntax", "pytest"]), "high")
            self.assertEqual(cr.resolve_codex_reasoning("plan-check", None), "high")
            self.assertEqual(cr.resolve_codex_reasoning("code-review", None), "high")
            self.assertEqual(cr.resolve_codex_reasoning("codex-turn", None), "high")
            # Explicit empty string defers to Codex default.
            self.assertEqual(cr.resolve_codex_reasoning("final-review", ""), "")
            # Env override wins over mode defaults, CLI wins over env.
            os.environ["ADVERSARIAL_COUNCIL_CODEX_REASONING"] = "medium"
            self.assertEqual(cr.resolve_codex_reasoning("final-review", None), "medium")
            self.assertEqual(cr.resolve_codex_reasoning("final-review", "max"), "max")
        # Invalid TOML-breaking characters rejected.
        with self.assertRaises(ValueError):
            cr._validate_codex_reasoning('xhigh"\nmodel="evil')

        # build_codex_command emits explicit -c model_reasoning_effort for both exec & resume.
        exec_cmd = cr.build_codex_command(Path("/tmp"), None, Path("/tmp/o.txt"), codex_reasoning="xhigh")
        self.assertIn('model_reasoning_effort="xhigh"', exec_cmd)
        res_cmd = cr.build_codex_command(Path("/tmp"), None, Path("/tmp/o.txt"), thread_id="t-1", codex_reasoning="high")
        self.assertIn('model_reasoning_effort="high"', res_cmd)

        # Verify all remaining command handlers (code-review, blind-council, codex-turn) forward resolved effort.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "a.py").write_text("x = 1\n", encoding="utf-8")
            seen = {}

            def fake_run(backends, **kwargs):
                seen["s1_effort"] = kwargs.get("codex_reasoning")
                return [
                    {
                        "backend": b,
                        "backend_key": b,
                        "model": "gpt-6.3-astra" if b == "codex" else "gemini-4-neon-xhigh",
                        "reasoning_effort": kwargs.get("codex_reasoning") if b == "codex" else "",
                        "ok": True,
                        "status": "SUCCESS",
                        "duration_seconds": 0.1,
                        "parsed": {"verdict": "safe_to_ship", "summary": "s", "simplicity_counterfactual": "", "findings": [], "residual_risks": [], "checked_scope": []},
                    }
                    for b in backends
                ]

            def fake_s2(**kwargs):
                seen["s2_effort"] = kwargs.get("codex_reasoning")
                return {}, [], {}

            parser = cr.build_parser()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADVERSARIAL_COUNCIL_CODEX_REASONING", None)
                with mock.patch.object(cr, "create_run_dir", return_value=d / "cr1"), \
                     mock.patch.object(cr, "run_backends_parallel", side_effect=fake_run):
                    (d / "cr1").mkdir()
                    cr_args = parser.parse_args(["code-review", "--repo", str(d), "--files", "a.py", "--no-prune", "--no-semantic-merge"])
                    cr.cmd_code_review(cr_args)
                self.assertEqual(seen["s1_effort"], "high")

                plan_p = d / "p.md"
                plan_p.write_text("# Plan\n", encoding="utf-8")
                with mock.patch.object(cr, "create_run_dir", return_value=d / "bc1"), \
                     mock.patch.object(cr, "run_backends_parallel", side_effect=fake_run), \
                     mock.patch.object(cr, "run_stage2_cross_exam", side_effect=fake_s2):
                    (d / "bc1").mkdir()
                    bc_args = parser.parse_args(["blind-council", "--plan-file", str(plan_p), "--repo", str(d), "--no-prune", "--no-semantic-merge"])
                    cr.cmd_blind_council(bc_args)
                self.assertEqual(seen["s1_effort"], "xhigh")
                self.assertEqual(seen["s2_effort"], "high")

                with mock.patch.object(cr, "create_run_dir", return_value=d / "ct1"), \
                     mock.patch.object(cr, "run_codex_backend", return_value={"backend": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "high", "ok": True, "status": "SUCCESS", "duration_seconds": 0.1}) as m_ct:
                    (d / "ct1").mkdir()
                    ct_args = parser.parse_args(["codex-turn", "--prompt-file", str(plan_p), "--repo", str(d), "--no-schema"])
                    cr.cmd_codex_turn(ct_args)
                self.assertEqual(m_ct.call_args.kwargs["codex_reasoning"], "high")

            # Telemetry: reasoning_effort appears in backend_stats, report.md, and Stage 2 skip dict.
            cx_res = {"backend": "codex", "backend_key": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "xhigh", "ok": True, "status": "SUCCESS", "duration_seconds": 1.2, "usage": {}}
            s2_res = {"backend": "codex_xexam", "backend_key": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "high", "ok": False, "status": "timeout", "duration_seconds": 0.0, "error": "budget"}
            stats = cr._collect_backend_stats([cx_res])
            self.assertEqual(stats[0]["reasoning_effort"], "xhigh")
            agg = cr.finalize_aggregation([], [cx_res])
            md = cr.render_markdown_report("final-review", "HEAD", agg, [cx_res], [s2_res], d)
            self.assertIn("effort=`xhigh`", md)
            self.assertIn("effort=`high`", md)

            # Synthetic Stage 2 budget-skip dict carries reasoning_effort for codex.
            p0_grp = {
                "group_id": "G-000001", "severity": "P0", "category": "logic_bug", "title": "t", "location": "a.py:1",
                "families": ["google"], "high_sev_families": ["google"], "supporters": ["gemini"],
                "is_consensus": False, "is_consensus_blocking_p1": False, "lone_backend": "gemini", "lone_family": "google",
                "entries": [{"ref": "gemini:0", "backend": "gemini", "family": "google", "finding": {"scenario": "s", "evidence": "e"}}],
            }
            init_agg = cr.finalize_aggregation([p0_grp], [
                {"backend": "codex", "backend_key": "codex", "ok": True, "status": "SUCCESS", "duration_seconds": 1.0, "parsed": {"summary": "", "simplicity_counterfactual": "", "residual_risks": []}},
                {"backend": "gemini", "backend_key": "gemini", "ok": True, "status": "SUCCESS", "duration_seconds": 1.0, "parsed": {"summary": "", "simplicity_counterfactual": "", "residual_risks": []}},
            ])
            _, ce_skip_res, _ = cr.run_stage2_cross_exam("ctx", init_agg, d, d, 5, codex_reasoning="high", deadline=time.monotonic() + 1)
            self.assertEqual(ce_skip_res[0]["reasoning_effort"], "high")

    def test_v233_tiered_timeouts_and_env_parsing(self) -> None:
        self.assertEqual(cr.DEFAULT_TIMEOUT, 540)
        self.assertEqual(cr.DEEP_REVIEW_DEFAULT_TIMEOUT, 780)
        self.assertEqual(cr.frc.DEFAULT_TEST_TIMEOUT, 240)
        self.assertEqual(cr.frc.DEFAULT_CHECKS_TIMEOUT, 300)

        with mock.patch.dict(os.environ, {"TEST_T_BAD": "abc", "TEST_T_LOW": "5", "TEST_T_OK": "660"}):
            self.assertEqual(cr._env_int("TEST_T_BAD", 540), 540)
            self.assertEqual(cr._env_int("TEST_T_LOW", 540), 540)
            self.assertEqual(cr._env_int("TEST_T_OK", 540), 660)

        with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_TIMEOUT": "600", "ADVERSARIAL_COUNCIL_DEEP_TIMEOUT": "900"}):
            p = cr.build_parser()
            self.assertEqual(p.parse_args(["plan-check"]).timeout, 600)
            self.assertEqual(p.parse_args(["code-review"]).timeout, 600)
            self.assertEqual(p.parse_args(["final-review"]).timeout, 900)
            self.assertEqual(p.parse_args(["blind-council"]).timeout, 900)

        with self.assertRaises(ValueError):
            cr._validate_positive_timeouts(0)
        with self.assertRaises(ValueError):
            cr._validate_positive_timeouts(60, total_timeout=-1)
        with self.assertRaises(ValueError):
            cr._validate_positive_timeouts(60, checks_timeout=0)

    def test_v233_host_config_opus_disabled_and_env_override(self) -> None:
        self.assertTrue(cr.is_opus_available())
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cfg_path = d / "host_config.json"
            cfg_path.write_text(json.dumps({"opus_available": False}), encoding="utf-8")

            with mock.patch.object(cr, "HOST_CONFIG_PATH", cfg_path):
                self.assertFalse(cr.is_opus_available())
                fr_b, fr_note = cr.resolve_default_backends("final-review", None)
                bc_b, bc_note = cr.resolve_default_backends("blind-council", None)
                self.assertEqual(fr_b, ["codex", "gemini"])
                self.assertEqual(bc_b, ["codex", "gemini"])
                self.assertIsNotNone(fr_note)
                self.assertIn("host_config.json", fr_note or "")
                self.assertIsNotNone(bc_note)
                self.assertIn("host_config.json", bc_note or "")

                forced_b, forced_note = cr.resolve_default_backends("final-review", "codex,opus,gemini")
                self.assertEqual(forced_b, ["codex", "opus", "gemini"])
                self.assertIsNone(forced_note)

                with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_DISABLE_OPUS": "0"}):
                    self.assertTrue(cr.is_opus_available())

                # Verify cmd_blind_council passes codex,gemini and logs the auto-skip note in report.md.
                plan_p = d / "plan.md"
                plan_p.write_text("# Plan\n", encoding="utf-8")
                seen_backends = []

                def fake_run(backends, **kwargs):
                    seen_backends.extend(backends)
                    return [
                        {
                            "backend": b,
                            "backend_key": b,
                            "model": "gpt-6.3-astra" if b == "codex" else "gemini-4-neon-xhigh",
                            "ok": True,
                            "status": "SUCCESS",
                            "duration_seconds": 0.1,
                            "parsed": {
                                "verdict": "safe_to_ship",
                                "summary": "s",
                                "simplicity_counterfactual": "",
                                "findings": [],
                                "residual_risks": [],
                                "checked_scope": [],
                            },
                        }
                        for b in backends
                    ]

                run_dir = d / "bc_run"
                run_dir.mkdir()
                parser = cr.build_parser()
                bc_args = parser.parse_args(
                    ["blind-council", "--plan-file", str(plan_p), "--repo", str(d), "--no-prune", "--no-semantic-merge", "--no-cross-exam"]
                )
                with mock.patch.object(cr, "create_run_dir", return_value=run_dir), \
                     mock.patch.object(cr, "run_backends_parallel", side_effect=fake_run):
                    rc = cr.cmd_blind_council(bc_args)
                self.assertEqual(rc, 0)
                self.assertEqual(seen_backends, ["codex", "gemini"])
                report_md = (run_dir / "report.md").read_text(encoding="utf-8")
                self.assertIn("host_config.json", report_md)

            # Env override disables Opus even when host_config.json is absent.
            with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_DISABLE_OPUS": "1"}):
                self.assertFalse(cr.is_opus_available())

            # Malformed JSON degrades safely to opus_available=True.
            bad_cfg = d / "bad_host_config.json"
            bad_cfg.write_text("{not-json", encoding="utf-8")
            self.assertTrue(cr.is_opus_available(bad_cfg))

    def test_v233_doctor_honors_opus_available_flag(self) -> None:
        import io
        from contextlib import redirect_stdout

        self.assertEqual(cr.SEMANTIC_MERGE_MODEL, "gemini-helium-low")
        self.assertEqual(cr.BRIDGE_MODEL, "gemini-helium-medium")
        self.assertEqual(cr.COLLECTOR_MODEL, "gemini-helium-medium")
        gemini_only_models = "\n".join(
            [
                "gemini-4-neon-xhigh\tGemini Neon (XHigh)",
                "gemini-4-carbon-high\tGemini Carbon (High)",
                "gemini-4-neon-medium\tGemini Neon (Medium)",
                "gemini-helium-low\tGemini Helium (Low)",
                "gemini-helium-medium\tGemini Helium (Medium)",
            ]
        )

        def fake_subproc(cmd, **_kwargs):
            if cmd[0] == "/fake/codex":
                out = "codex-cli 0.177.4\n" if "--version" in cmd else "Logged in using ChatGPT\n"
                return subprocess.CompletedProcess(cmd, 0, out, "")
            if cmd[0] == "/fake/agy":
                out = "1.6.1\n" if "--version" in cmd else (gemini_only_models + "\n")
                return subprocess.CompletedProcess(cmd, 0, out, "")
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

        def fake_which(name: str):
            return {"codex": "/fake/codex", "agy": "/fake/agy"}.get(name)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cfg_path = d / "host_config.json"
            cfg_path.write_text(json.dumps({"host_variant": "no-opus", "opus_available": False}), encoding="utf-8")
            ns = cr.build_parser().parse_args(["doctor"])

            # With opus_available=false -> doctor passes with 5 Gemini models.
            empty_locks = d / "locks"
            empty_barrier = d / "active.lock"
            buf1 = io.StringIO()
            with mock.patch.object(cr, "HOST_CONFIG_PATH", cfg_path), \
                 mock.patch.object(cr, "LOCKS_DIR", empty_locks), \
                 mock.patch.object(cr, "LOCK_FILE_PATH", empty_barrier), \
                 mock.patch.object(cr, "extract_user_codex_provider", return_value=(None, {})), \
                 mock.patch.object(cr, "resolve_binary", side_effect=fake_which), \
                 mock.patch.object(cr.subprocess, "run", side_effect=fake_subproc), \
                 redirect_stdout(buf1):
                rc1 = cr.cmd_doctor(ns)
            doc1 = json.loads(buf1.getvalue())
            self.assertEqual(rc1, 0)
            self.assertTrue(doc1["all_ok"])
            self.assertTrue(doc1["agy_ok"])
            self.assertFalse(doc1["opus_available"])
            self.assertTrue(doc1["host_config_present"])
            self.assertFalse(doc1["agy_models"]["claude-opus-5-5-high"])
            self.assertTrue(doc1["agy_models"]["gemini-4-carbon-high"])
            self.assertNotIn("claude-opus-5-5-high", doc1["agy_models_required"])

            # Without host_config.json (opus_available=True) -> same Gemini-only list fails doctor.
            buf2 = io.StringIO()
            with mock.patch.object(cr, "LOCKS_DIR", empty_locks), \
                 mock.patch.object(cr, "LOCK_FILE_PATH", empty_barrier), \
                 mock.patch.object(cr, "extract_user_codex_provider", return_value=(None, {})), \
                 mock.patch.object(cr, "resolve_binary", side_effect=fake_which), \
                 mock.patch.object(cr.subprocess, "run", side_effect=fake_subproc), \
                 redirect_stdout(buf2):
                rc2 = cr.cmd_doctor(ns)
            doc2 = json.loads(buf2.getvalue())
            self.assertEqual(rc2, 1)
            self.assertFalse(doc2["agy_ok"])
            self.assertFalse(doc2["all_ok"])


class TestZeroExecutedAndWorktreeSnapshot(unittest.TestCase):
    def test_parse_test_output_xfailed_xpassed_and_zero_lines(self) -> None:
        # 1 xpassed counts as executed (NOT zero_executed).
        px = frc.parse_test_output("1 xpassed in 0.05s\n", "", 0)
        self.assertEqual(px["framework"], "pytest")
        self.assertEqual(px["executed"], 1)
        self.assertFalse(px["zero_executed"])

        pxf = frc.parse_test_output("2 xfailed, 1 skipped in 0.05s\n", "", 0)
        self.assertEqual(pxf["executed"], 2)
        self.assertFalse(pxf["zero_executed"])

        # All skipped -> zero_executed=True with explicit anomaly.
        pskip = frc.parse_test_output("=== 3 skipped in 0.02s ===\n", "", 0)
        self.assertEqual(pskip["executed"], 0)
        self.assertTrue(pskip["zero_executed"])
        self.assertIn("all tests skipped (0 executed)", pskip["anomalies"])

        # Explicit no tests ran / collected 0 items without numeric tokens.
        pno = frc.parse_test_output("=== no tests ran in 0.01s ===\n", "", 0)
        self.assertEqual(pno["framework"], "pytest")
        self.assertTrue(pno["zero_executed"])
        self.assertIn("0 tests ran", pno["anomalies"])

        pcol = frc.parse_test_output("collected 0 items\n", "", 0)
        self.assertEqual(pcol["framework"], "pytest")
        self.assertTrue(pcol["zero_executed"])

        # Filtered pytest summary with deselected + ANSI color codes -> zero_executed=True (G-b37a2e).
        pdes = frc.parse_test_output("\x1b[33m=== 1 skipped, 2 deselected in 0.03s ===\x1b[0m\n", "", 0)
        self.assertEqual(pdes["framework"], "pytest")
        self.assertEqual(pdes["counts"]["skipped"], 1)
        self.assertEqual(pdes["counts"]["deselected"], 2)
        self.assertEqual(pdes["executed"], 0)
        self.assertTrue(pdes["zero_executed"])

        ponly_des = frc.parse_test_output("======================== 3 deselected in 0.01s ========================\n", "", 5)
        self.assertEqual(ponly_des["framework"], "pytest")
        self.assertEqual(ponly_des["executed"], 0)
        self.assertTrue(ponly_des["zero_executed"])

    def test_unittest_candidate_loop_retains_skipped_record_over_zero_ran(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "tests").mkdir()
            (repo / "scripts").mkdir()
            (repo / "tests" / "test_skip.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    @unittest.skip('os')\n    def test_s(self): pass\n",
                encoding="utf-8",
            )
            (repo / "scripts" / "test_empty.py").write_text("# empty\n", encoding="utf-8")
            run_dir = repo / "_run"
            run_dir.mkdir()
            with mock.patch.object(frc, "_find_tool", return_value=None):
                ev = frc.collect_final_review_evidence(
                    repo,
                    [],
                    "",
                    run_dir,
                    no_checks=False,
                    skip_repo_check=True,
                    is_nongit=False,
                    checks_timeout=60,
                )
            test_rec = next(c for c in ev["checks"] if c["kind"] == "tests")
            self.assertEqual(test_rec["status"], "WARN")
            self.assertTrue(test_rec["zero_executed"])
            self.assertIn("all tests skipped (0 executed)", test_rec["summary"])
            self.assertIn("unittest", ev["soft_failures"])
            self.assertEqual(ev["hard_failures"], [])

            agg, note = cr.apply_checks_verdict_floor({"verdict": "safe_to_ship"}, ev)
            self.assertEqual(agg["verdict"], "ship_after_fixes")
            self.assertIn("zero-executed-test", note or "")

            # Empty first candidate (tests/ -> rc=5) advances to scripts/ with real tests (G-084a19),
            # while top-level zero_executed remains truthful on rc=5 when all candidates are empty (G-85a24a).
            repo2 = Path(td) / "cand_order"
            (repo2 / "tests").mkdir(parents=True)
            (repo2 / "scripts").mkdir(parents=True)
            (repo2 / "tests" / "test_empty.py").write_text("# 0 unittest methods\n", encoding="utf-8")
            (repo2 / "scripts" / "test_real.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_pass(self): self.assertEqual(2 * 2, 4)\n",
                encoding="utf-8",
            )
            with mock.patch.object(frc, "_find_tool", return_value=None):
                rec2 = frc.detect_and_run_tests(repo2, run_dir)
            self.assertEqual(rec2["status"], "PASS")
            self.assertEqual(rec2["parsed"]["executed"], 1)
            self.assertFalse(rec2["zero_executed"])

            repo3 = Path(td) / "all_empty"
            (repo3 / "tests").mkdir(parents=True)
            (repo3 / "tests" / "test_none.py").write_text("# empty\n", encoding="utf-8")
            with mock.patch.object(frc, "_find_tool", return_value=None):
                rec3 = frc.detect_and_run_tests(repo3, run_dir)
            self.assertTrue(rec3["zero_executed"])

    def _init_git_repo(self, path: Path) -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(path), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), check=True)
        (path / "a.txt").write_text("v1\n", encoding="utf-8")
        (path / "b.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(path), check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)

    def test_worktree_snapshot_dirty_localization_head_switch_symlink_and_nongit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            nongit = Path(td) / "plain"
            nongit.mkdir()
            ng_snap = cr.capture_worktree_snapshot(nongit)
            self.assertEqual(ng_snap["state"], "non_git")
            d_ng = cr.diff_worktree_snapshots(ng_snap, ng_snap)
            self.assertFalse(d_ng["checked"])
            self.assertFalse(d_ng["violated"])
            self.assertFalse(cr.diff_worktree_snapshots(None, None)["checked"])

            repo = Path(td) / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            sub = repo / "sub"
            sub.mkdir()

            # Both a.txt and b.txt dirty before snapshot; only a.txt changes during review.
            (repo / "a.txt").write_text("dirty1\n", encoding="utf-8")
            (repo / "b.txt").write_text("dirty1\n", encoding="utf-8")
            (repo / "link").symlink_to("a.txt")
            pre = cr.capture_worktree_snapshot(sub)
            self.assertIsNotNone(pre)
            assert pre is not None
            self.assertFalse(pre["snapshot_incomplete"])
            self.assertEqual(cr.diff_worktree_snapshots(pre, pre)["violated"], False)

            (repo / "a.txt").write_text("dirty2\n", encoding="utf-8")
            post = cr.capture_worktree_snapshot(sub)
            diff_a = cr.diff_worktree_snapshots(pre, post)
            self.assertTrue(diff_a["violated"])
            self.assertEqual(diff_a["changed_paths"], ["a.txt"])

            # Symlink retarget and untracked deletion detected.
            (repo / "link").unlink()
            (repo / "link").symlink_to("b.txt")
            post_link = cr.capture_worktree_snapshot(repo)
            diff_link = cr.diff_worktree_snapshots(post, post_link)
            self.assertIn("link", diff_link["changed_paths"])

            # Clean-to-clean HEAD / branch switch caught.
            subprocess.run(["git", "add", "a.txt", "b.txt"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-m", "c1"], cwd=str(repo), check=True, capture_output=True)
            (repo / "link").unlink()
            s_clean1 = cr.capture_worktree_snapshot(repo)
            subprocess.run(["git", "checkout", "-b", "other"], cwd=str(repo), check=True, capture_output=True)
            (repo / "c.txt").write_text("c\n", encoding="utf-8")
            subprocess.run(["git", "add", "c.txt"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-m", "c2"], cwd=str(repo), check=True, capture_output=True)
            s_clean2 = cr.capture_worktree_snapshot(repo)
            diff_head = cr.diff_worktree_snapshots(s_clean1, s_clean2)
            self.assertTrue(diff_head["violated"])
            self.assertTrue(any("HEAD changed" in r for r in diff_head["reasons"]))
            self.assertTrue(any("branch ref changed" in r for r in diff_head["reasons"]))

            # Preserve verdict=='error' when zero backends succeed.
            err_agg, err_note = cr.apply_worktree_invariance_floor({"verdict": "error"}, diff_head)
            self.assertEqual(err_agg["verdict"], "error")
            self.assertTrue(err_agg["read_only_violation"])
            self.assertIsNotNone(err_note)

            # Non-error verdict floored to do_not_ship.
            ok_agg, ok_note = cr.apply_worktree_invariance_floor({"verdict": "safe_to_ship"}, diff_head)
            self.assertEqual(ok_agg["verdict"], "do_not_ship")
            self.assertIn("--no-worktree-check", ok_note or "")

    def test_worktree_snapshot_budget_overflow_and_cli_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._init_git_repo(repo)
            (repo / "u1.txt").write_text("1234567890", encoding="utf-8")
            (repo / "u2.txt").write_text("1234567890", encoding="utf-8")
            snap = cr.capture_worktree_snapshot(repo, max_files=1)
            assert snap is not None
            self.assertTrue(snap["snapshot_incomplete"])
            d = cr.diff_worktree_snapshots(snap, snap)
            self.assertFalse(d["violated"])
            self.assertTrue(d["incomplete"])
            agg, _ = cr.apply_worktree_invariance_floor({"verdict": "safe_to_ship"}, d)
            self.assertEqual(agg["verdict"], "ship_after_fixes")
            self.assertTrue(agg["worktree_snapshot_incomplete"])

        parser = cr.build_parser()
        ns = parser.parse_args(["plan-check", "--plan-file", "-", "--no-worktree-check"])
        self.assertTrue(ns.no_worktree_check)
        # codex-turn must NOT accept --no-worktree-check (G-c919f8).
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["codex-turn", "--no-worktree-check"])

    def test_worktree_snapshot_asymmetric_timeout_permissions_rename_and_final_review_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "a.txt").write_text("dirty-a\n", encoding="utf-8")
            (repo / "b.txt").write_text("dirty-b\n", encoding="utf-8")
            pre = cr.capture_worktree_snapshot(repo)
            self.assertEqual(pre["state"], "git")
            self.assertTrue(pre["status_complete"])

            # 1. Asymmetric git status timeout on post snapshot -> incomplete=True, violated=False (G-f25de3).
            post_status_fail = {
                "state": "git",
                "root": pre["root"],
                "head_oid": pre["head_oid"],
                "head_oid_known": True,
                "head_ref": pre["head_ref"],
                "head_ref_known": True,
                "status_map": {},
                "status_complete": False,
                "index_map": {},
                "index_complete": False,
                "fp_map": {},
                "paths": {},
                "snapshot_incomplete": True,
                "reasons": ["git status timed out"],
            }
            d_to = cr.diff_worktree_snapshots(pre, post_status_fail)
            self.assertTrue(d_to["checked"])
            self.assertFalse(d_to["violated"])
            self.assertTrue(d_to["incomplete"])
            agg_to, _ = cr.apply_worktree_invariance_floor({"verdict": "safe_to_ship"}, d_to)
            self.assertEqual(agg_to["verdict"], "ship_after_fixes")

            # 2. Git -> non_git transition caught as violation (G-7c3c76).
            d_lost = cr.diff_worktree_snapshots(pre, {"state": "non_git", "paths": {}})
            self.assertTrue(d_lost["violated"])

            # 3. Permission change (chmod +x) on already-dirty file detected (G-a9f3ac).
            os.chmod(repo / "a.txt", 0o755)
            post_chmod = cr.capture_worktree_snapshot(repo)
            d_chmod = cr.diff_worktree_snapshots(pre, post_chmod)
            self.assertTrue(d_chmod["violated"])
            self.assertEqual(d_chmod["changed_paths"], ["a.txt"])

            # 4. Rename records both destination and vacated source path (G-ba3d41).
            subprocess.run(["git", "checkout", "--", "a.txt", "b.txt"], cwd=str(repo), check=True)
            subprocess.run(["git", "mv", "b.txt", "b_renamed.txt"], cwd=str(repo), check=True)
            s_ren1 = cr.capture_worktree_snapshot(repo)
            self.assertIn("b_renamed.txt", s_ren1["status_map"])
            self.assertIn("b.txt", s_ren1["status_map"])
            (repo / "b.txt").write_text("recreated at vacated path\n", encoding="utf-8")
            s_ren2 = cr.capture_worktree_snapshot(repo)
            d_ren = cr.diff_worktree_snapshots(s_ren1, s_ren2)
            self.assertTrue(d_ren["violated"])
            self.assertIn("b.txt", d_ren["changed_paths"])

            # 5. Verdict basis banner attributes read_only_violation properly instead of lone P1 (G-47c97d).
            fake_agg = {
                "verdict": "do_not_ship",
                "read_only_violation": True,
                "checks_hard_failed": False,
                "succeeded_backends": ["codex", "gemini"],
                "succeeded_families": ["openai", "google"],
                "failed_backends": [],
                "stage2_failed_backends": [],
                "stage2_incomplete_ids": [],
                "partial": False,
                "consensus_count": 0,
                "lone_count": 1,
                "semantic_merge_status": "skipped",
                "severity_counts": {"P0": 0, "P1": 1, "P2": 0, "P3": 0},
                "active_severity_counts": {"P0": 0, "P1": 1, "P2": 0, "P3": 0},
                "active_consensus_blocking_p1": 0,
                "active_lone_p1": 1,
                "groups": [],
                "simplicity_counterfactuals": {},
            }
            md_ro = cr.render_markdown_report("final-review", "HEAD", fake_agg, [], [], repo)
            self.assertIn("read-only invariance guard", md_ro)
            self.assertNotIn("driven solely by lone", md_ro)

            # 6. cmd_final_review captures pre_snap BEFORE collect_final_review_evidence mutates worktree (G-d5e16e).
            repo_fr = Path(td) / "repo_fr"
            repo_fr.mkdir()
            self._init_git_repo(repo_fr)

            def _mutating_checks(**kwargs):
                (repo_fr / "mutated_by_test.tmp").write_text("oops\n", encoding="utf-8")
                return {
                    "checks": [],
                    "static_hints": [],
                    "logs": [],
                    "log_signal_count": 0,
                    "hard_failures": [],
                    "soft_failures": [],
                    "evidence_markdown": "## Checks\nOK\n",
                }

            fake_backend_res = [
                {
                    "backend": "codex",
                    "backend_key": "codex",
                    "family": "openai",
                    "model": "gpt-6.3-astra",
                    "ok": True,
                    "status": "SUCCESS",
                    "duration_seconds": 0.1,
                    "parsed": {"findings": [], "summary": "clean", "simplicity_counterfactual": "ok", "residual_risks": []},
                }
            ]
            fr_args = cr.build_parser().parse_args([
                "final-review",
                "--repo", str(repo_fr),
                "--backends", "codex",
                "--no-cross-exam",
                "--no-semantic-merge",
                "--no-prune",
            ])
            fr_run_dir = Path(td) / "fr_snap_test"
            fr_run_dir.mkdir(mode=0o700)
            out_buf = io.StringIO()
            with mock.patch.object(cr, "create_run_dir", return_value=fr_run_dir), mock.patch.object(
                frc, "collect_final_review_evidence", side_effect=_mutating_checks
            ), mock.patch.object(
                cr, "run_backends_parallel", return_value=fake_backend_res
            ), contextlib.redirect_stdout(out_buf):
                rc_fr = cr.cmd_final_review(fr_args)
            self.assertEqual(rc_fr, 0)
            fr_summary = json.loads(out_buf.getvalue())
            self.assertTrue(fr_summary["read_only_violation"])
            self.assertEqual(fr_summary["verdict"], "do_not_ship")
            self.assertIn("mutated_by_test.tmp", fr_summary["worktree_changed_paths"])

            # 7. UNBORN branch, DETACHED HEAD, byte-budget overflow, and dirty nested git repo (G-218e70, G-b63871, G-837925).
            unborn = Path(td) / "unborn"
            unborn.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(unborn), check=True)
            s_unborn = cr.capture_worktree_snapshot(unborn)
            self.assertEqual(s_unborn["head_oid"], "UNBORN")
            self.assertTrue(s_unborn["head_oid_known"])
            self.assertEqual(s_unborn["head_ref"], "refs/heads/main")
            self.assertFalse(s_unborn["snapshot_incomplete"])

            subprocess.run(["git", "checkout", "-q", "--detach"], cwd=str(repo_fr), check=True)
            s_det = cr.capture_worktree_snapshot(repo_fr)
            self.assertEqual(s_det["head_ref"], "DETACHED")
            self.assertTrue(s_det["head_ref_known"])

            # Byte budget overflow inside chunk read marks incomplete without false violation.
            (repo_fr / "big.bin").write_bytes(b"x" * 2048)
            s_byte_cap = cr.capture_worktree_snapshot(repo_fr, max_total_bytes=512)
            self.assertTrue(s_byte_cap["snapshot_incomplete"])
            d_byte = cr.diff_worktree_snapshots(s_byte_cap, s_byte_cap)
            self.assertFalse(d_byte["violated"])
            self.assertTrue(d_byte["incomplete"])

            # Nested git dir / submodule dirty mutation detected.
            nested = repo / "nested_sub"
            nested.mkdir()
            self._init_git_repo(nested)
            (nested / "a.txt").write_text("sub-dirty-1\n", encoding="utf-8")
            s_sub1 = cr.capture_worktree_snapshot(repo)
            self.assertFalse(s_sub1["snapshot_incomplete"])
            (nested / "a.txt").write_text("sub-dirty-2\n", encoding="utf-8")
            s_sub2 = cr.capture_worktree_snapshot(repo)
            d_sub = cr.diff_worktree_snapshots(s_sub1, s_sub2)
            self.assertTrue(d_sub["violated"])
            self.assertTrue(any(p.rstrip("/") == "nested_sub" for p in d_sub["changed_paths"]))

            # 8. Asymmetric nested repo HEAD probe failure -> incomplete=True, violated=False (Pass 2 G-d2710b).
            orig_run_git = cr._run_git

            def _nested_head_fail(cwd_arg, git_args, **kw):
                if Path(cwd_arg).resolve() == nested.resolve() and git_args[:2] == ["rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(["git", *git_args], 128, "", "fatal: index lock transient error\n")
                return orig_run_git(cwd_arg, git_args, **kw)

            with mock.patch.object(cr, "_run_git", side_effect=_nested_head_fail):
                s_sub_head_err = cr.capture_worktree_snapshot(repo)
            self.assertTrue(s_sub_head_err["snapshot_incomplete"])
            d_sub_err = cr.diff_worktree_snapshots(s_sub2, s_sub_head_err)
            self.assertFalse(d_sub_err["violated"])
            self.assertTrue(d_sub_err["incomplete"])
            agg_sub_err, _ = cr.apply_worktree_invariance_floor({"verdict": "safe_to_ship"}, d_sub_err)
            self.assertEqual(agg_sub_err["verdict"], "ship_after_fixes")

            # 9. Non-UTF-8 / surrogateescape changed path serializes cleanly into summary.json and report.md (Pass 2 G-2114af).
            surrogate_path = os.fsdecode(b"bad-\xff-name.txt")
            d_non_utf8 = cr.diff_worktree_snapshots(
                s_sub2,
                {
                    **s_sub2,
                    "status_map": {**s_sub2["status_map"], surrogate_path: "??"},
                    "fp_map": {**s_sub2["fp_map"], surrogate_path: "SHA256:0644:1:deadbeef"},
                },
            )
            self.assertTrue(d_non_utf8["violated"])
            agg_nu, note_nu = cr.apply_worktree_invariance_floor(dict(fake_agg), d_non_utf8)
            rd_nu = Path(td) / "artifacts_non_utf8"
            rd_nu.mkdir()
            md_nu = cr.render_markdown_report(
                "final-review", "HEAD", agg_nu, [], [], repo, extra_notes=[note_nu] if note_nu else []
            )
            cr._save_run_artifacts(rd_nu, [], [], agg_nu, md_nu)
            saved_sum = json.loads((rd_nu / "summary.json").read_text(encoding="utf-8"))
            self.assertTrue(any("\\udcff" in p or "bad-" in p for p in saved_sum["worktree_changed_paths"]))
            self.assertIn("bad-", (rd_nu / "report.md").read_text(encoding="utf-8"))


class TestConcurrencyAndIsolationV240(unittest.TestCase):
    def _spawn_lease_holder(
        self,
        *,
        locks_dir: Path,
        barrier_path: Path,
        sessions_dir: Path,
        mode: str = "plan-check",
        repo: str = ".",
        max_concurrent: int = 2,
        thread_id: str = "",
        run_dir: str = "",
        session_home: str = "",
        hold: bool = True,
    ) -> subprocess.Popen:
        script = (
            "import json, sys, time\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPT_DIR)!r})\n"
            "import council_runner as cr\n"
            "lease = cr.acquire_run_lease(\n"
            f"    {mode!r},\n"
            f"    repo={repo!r},\n"
            f"    max_concurrent={max_concurrent!r},\n"
            f"    thread_id={thread_id!r},\n"
            f"    locks_dir=Path({str(locks_dir)!r}),\n"
            f"    barrier_path=Path({str(barrier_path)!r}),\n"
            f"    codex_sessions_dir=Path({str(sessions_dir)!r}),\n"
            ")\n"
            "cr._ACTIVE_LOCK_LEASE = lease\n"
            f"if {run_dir!r}:\n"
            f"    cr.update_active_lease_metadata(run_dir={run_dir!r})\n"
            f"if {session_home!r}:\n"
            f"    cr.update_active_lease_metadata(session_home={session_home!r})\n"
            "print(json.dumps({'acquired': True, 'slot': lease.slot, 'meta': lease.metadata}), flush=True)\n"
            f"if {hold!r}:\n"
            "    sys.stdin.readline()\n"
            "cr._ACTIVE_LOCK_LEASE = None\n"
            "cr.release_run_lease(lease)\n"
        )
        return subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _release_holder(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("done\n")
                    proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass

    def test_v240_resolve_max_concurrent_precedence_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "host_config.json"
            cfg.write_text(json.dumps({"max_concurrent": 4}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADVERSARIAL_COUNCIL_MAX_CONCURRENT", None)
                self.assertEqual(cr.resolve_max_concurrent(config_path=Path(td) / "missing.json"), 3)
                self.assertEqual(cr.resolve_max_concurrent(config_path=cfg), 4)
            with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_MAX_CONCURRENT": "5"}):
                self.assertEqual(cr.resolve_max_concurrent(config_path=cfg), 5)
                self.assertEqual(cr.resolve_max_concurrent(2, config_path=cfg), 2)
            with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_MAX_CONCURRENT": "99"}):
                self.assertEqual(cr.resolve_max_concurrent(config_path=cfg), cr.MAX_CONCURRENT_LIMIT)
            with self.assertRaises(ValueError):
                cr.resolve_max_concurrent(0)
            with self.assertRaises(ValueError):
                cr.resolve_max_concurrent(cr.MAX_CONCURRENT_LIMIT + 1)

    def test_v240_multiprocess_slot_pool_exhaustion_holders_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            locks_dir = base / "locks"
            barrier = base / "active.lock"
            sessions = base / "sessions"
            repo_a = base / "repo_a"
            repo_b = base / "repo_b"
            repo_a.mkdir()
            repo_b.mkdir()
            p1 = self._spawn_lease_holder(
                locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                mode="plan-check", repo=str(repo_a), max_concurrent=2,
                run_dir="/tmp/adversarial-council-plan-check-20261224-010101-11111111",
            )
            p2 = None
            try:
                line1 = p1.stdout.readline()
                info1 = json.loads(line1)
                self.assertTrue(info1["acquired"])
                self.assertEqual(info1["slot"], 0)

                p2 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="code-review", repo=str(repo_b), max_concurrent=2,
                    run_dir="/tmp/adversarial-council-code-review-20261224-010102-22222222",
                )
                line2 = p2.stdout.readline()
                info2 = json.loads(line2)
                self.assertTrue(info2["acquired"])
                self.assertEqual(info2["slot"], 1)

                # 3rd contender must exit 3 with holders list of length 2.
                p3 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="blind-council", repo=str(repo_a), max_concurrent=2, hold=False,
                )
                out3, _ = p3.communicate(timeout=10)
                self.assertEqual(p3.returncode, 3)
                payload3 = json.loads(out3)
                self.assertTrue(payload3["busy"])
                self.assertEqual(payload3["busy_reason"], "slots_exhausted")
                self.assertEqual(payload3["max_concurrent"], 2)
                self.assertEqual(payload3["active_slots"], 2)
                self.assertEqual(len(payload3["holders"]), 2)
                holder_modes = {h["mode"] for h in payload3["holders"]}
                self.assertEqual(holder_modes, {"plan-check", "code-review"})
                for h in payload3["holders"]:
                    self.assertTrue(h["pid"])
                    self.assertTrue(h["repo"])
                    self.assertTrue(h["run_dir"])
                    self.assertTrue(h["started_at"])

                # Release slot 0 -> 4th process acquires slot 0 cleanly.
                self._release_holder(p1)
                p4 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="plan-check", repo=str(repo_a), max_concurrent=2, hold=False,
                )
                out4, _ = p4.communicate(timeout=10)
                self.assertEqual(p4.returncode, 0)
                self.assertEqual(json.loads(out4)["slot"], 0)
            finally:
                self._release_holder(p1)
                if p2 is not None:
                    self._release_holder(p2)

    def test_v240_multiprocess_shared_deploy_barrier_active_lock(self) -> None:
        import fcntl as _fcntl
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            locks_dir = base / "locks"
            barrier = base / "active.lock"
            sessions = base / "sessions"
            p1 = self._spawn_lease_holder(
                locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                mode="plan-check", repo=str(base), max_concurrent=3,
            )
            p2 = self._spawn_lease_holder(
                locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                mode="code-review", repo=str(base), max_concurrent=3,
            )
            try:
                self.assertTrue(json.loads(p1.stdout.readline())["acquired"])
                self.assertTrue(json.loads(p2.stdout.readline())["acquired"])

                # External deployer trying LOCK_EX on active.lock MUST be blocked.
                dfd = os.open(str(barrier), os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        _fcntl.flock(dfd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                finally:
                    os.close(dfd)

                # Release both runners -> deployer acquires LOCK_EX -> new runner exits 3 (deploy_in_progress).
                self._release_holder(p1)
                self._release_holder(p2)

                dfd2 = os.open(str(barrier), os.O_RDWR)
                try:
                    _fcntl.flock(dfd2, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                    pool = cr.probe_lock_pool(max_concurrent=3, locks_dir=locks_dir, barrier_path=barrier)
                    self.assertTrue(pool["deploy_lock_busy"])
                    self.assertTrue(pool["lock_busy"])

                    p3 = self._spawn_lease_holder(
                        locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                        mode="plan-check", repo=str(base), max_concurrent=3, hold=False,
                    )
                    out3, _ = p3.communicate(timeout=10)
                    self.assertEqual(p3.returncode, 3)
                    self.assertEqual(json.loads(out3)["busy_reason"], "deploy_in_progress")
                finally:
                    _fcntl.flock(dfd2, _fcntl.LOCK_UN)
                    os.close(dfd2)
            finally:
                self._release_holder(p1)
                self._release_holder(p2)

    def test_v240_multiprocess_scoped_final_review_repo_and_codex_turn_thread_locks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            locks_dir = base / "locks"
            barrier = base / "active.lock"
            sessions = base / "sessions"
            repo1 = base / "repo1"
            sub1 = repo1 / "subdir"
            repo2 = base / "repo2"
            sub1.mkdir(parents=True)
            repo2.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=str(repo1), check=True)
            subprocess.run(["git", "init", "-q"], cwd=str(repo2), check=True)

            p_fr1 = self._spawn_lease_holder(
                locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                mode="final-review", repo=str(repo1), max_concurrent=3,
            )
            p_pc = None
            p_fr2 = None
            p_ct1 = None
            try:
                self.assertTrue(json.loads(p_fr1.stdout.readline())["acquired"])

                # Second final-review targeting repo1/subdir hits the SAME git toplevel -> exit 3!
                p_fr_dup = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="final-review", repo=str(sub1), max_concurrent=3, hold=False,
                )
                out_dup, _ = p_fr_dup.communicate(timeout=10)
                self.assertEqual(p_fr_dup.returncode, 3)
                self.assertEqual(json.loads(out_dup)["busy_reason"], "repo_final_review_active")

                # Sibling plan-check on repo1 AND final-review on repo2 both succeed concurrently.
                p_pc = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="plan-check", repo=str(repo1), max_concurrent=3,
                )
                self.assertTrue(json.loads(p_pc.stdout.readline())["acquired"])
                p_fr2 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="final-review", repo=str(repo2), max_concurrent=3,
                )
                self.assertTrue(json.loads(p_fr2.stdout.readline())["acquired"])

                self._release_holder(p_fr1)
                self._release_holder(p_pc)
                self._release_holder(p_fr2)

                # Same codex-turn thread_id contention -> thread_locked.
                s_home = cr._create_codex_session_home(sessions)
                cr._record_codex_thread_session("tid-111", s_home, sessions)
                p_ct1 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="codex-turn", repo=str(repo1), max_concurrent=3, thread_id="tid-111",
                )
                self.assertTrue(json.loads(p_ct1.stdout.readline())["acquired"])
                p_ct_dup = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="codex-turn", repo=str(repo1), max_concurrent=3, thread_id="tid-111", hold=False,
                )
                out_ct, _ = p_ct_dup.communicate(timeout=10)
                self.assertEqual(p_ct_dup.returncode, 3)
                self.assertEqual(json.loads(out_ct)["busy_reason"], "thread_locked")
                self._release_holder(p_ct1)

                # Two distinct legacy thread_ids (missing pointers) -> 2nd exits 3 (legacy_codex_home_busy).
                p_ct1 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="codex-turn", repo=str(repo1), max_concurrent=3, thread_id="legacy-aaa",
                )
                self.assertTrue(json.loads(p_ct1.stdout.readline())["acquired"])
                p_leg2 = self._spawn_lease_holder(
                    locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                    mode="codex-turn", repo=str(repo1), max_concurrent=3, thread_id="legacy-bbb", hold=False,
                )
                out_leg, _ = p_leg2.communicate(timeout=10)
                self.assertEqual(p_leg2.returncode, 3)
                self.assertEqual(json.loads(out_leg)["busy_reason"], "legacy_codex_home_busy")
            finally:
                for p in (p_fr1, p_pc, p_fr2, p_ct1):
                    if p is not None:
                        self._release_holder(p)

    def test_v240_multiprocess_parallel_codex_home_isolation_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            user_codex = base / "user_codex"
            user_codex.mkdir()
            (user_codex / "auth.json").write_text('{"auth_mode":"chatgpt","tokens":{"account_id":"acc-1"}}', encoding="utf-8")
            (user_codex / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

            # Fake codex binary verifies CODEX_HOME/config.toml stays unchanged across sleep.
            fake_codex = base / "fake_codex.py"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, stat, sys, time\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "out_file = Path(args[args.index('-o') + 1])\n"
                "home = Path(os.environ['CODEX_HOME'])\n"
                "cfg_path = home / 'config.toml'\n"
                "before = cfg_path.read_text(encoding='utf-8')\n"
                "home_mode = stat.S_IMODE(os.lstat(str(home)).st_mode)\n"
                "cfg_mode = stat.S_IMODE(os.lstat(str(cfg_path)).st_mode)\n"
                "time.sleep(0.35)\n"
                "after = cfg_path.read_text(encoding='utf-8')\n"
                "assert before == after, 'config.toml mutated concurrently'\n"
                "assert home_mode == 0o700, f'bad home_mode {oct(home_mode)}'\n"
                "assert cfg_mode == 0o600, f'bad cfg_mode {oct(cfg_mode)}'\n"
                "effort = ''\n"
                "for ln in after.splitlines():\n"
                "    if ln.startswith('model_reasoning_effort'):\n"
                "        effort = ln.split('=', 1)[1].strip().strip('\"')\n"
                "payload = {'effort': effort, 'codex_home': str(home)}\n"
                "out_file.write_text(json.dumps(payload), encoding='utf-8')\n"
                "print(json.dumps({'type': 'thread.started', 'thread_id': 't-' + effort}))\n",
                encoding="utf-8",
            )
            os.chmod(str(fake_codex), 0o755)

            rd1 = base / "run1"
            rd2 = base / "run2"
            rd1.mkdir()
            rd2.mkdir()

            def _spawn_worker(run_dir: Path, effort: str) -> subprocess.Popen:
                code = (
                    "import json, sys\n"
                    "from pathlib import Path\n"
                    "from unittest import mock\n"
                    f"sys.path.insert(0, {str(SCRIPT_DIR)!r})\n"
                    "import council_runner as cr\n"
                    f"with mock.patch.object(cr, 'resolve_binary', return_value={str(fake_codex)!r}):\n"
                    f"    res = cr.run_codex_backend('hello', Path({str(base)!r}), None, Path({str(run_dir)!r}), 30, "
                    f"ephemeral=True, codex_reasoning={effort!r}, user_codex_dir=Path({str(user_codex)!r}))\n"
                    "print(json.dumps(res))\n"
                )
                return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

            w1 = _spawn_worker(rd1, "high")
            w2 = _spawn_worker(rd2, "xhigh")
            out1, err1 = w1.communicate(timeout=15)
            out2, err2 = w2.communicate(timeout=15)
            self.assertEqual(w1.returncode, 0, err1)
            self.assertEqual(w2.returncode, 0, err2)
            r1 = json.loads(out1)
            r2 = json.loads(out2)
            self.assertTrue(r1["ok"], r1)
            self.assertTrue(r2["ok"], r2)
            p1_data = json.loads(r1["raw_text"])
            p2_data = json.loads(r2["raw_text"])
            self.assertEqual(p1_data["effort"], "high")
            self.assertEqual(p2_data["effort"], "xhigh")
            self.assertNotEqual(p1_data["codex_home"], p2_data["codex_home"])
            # Ephemeral codex-home-* dirs must be cleaned up automatically after exit.
            self.assertFalse((rd1 / "codex-home-codex").exists())
            self.assertFalse((rd2 / "codex-home-codex").exists())
            self.assertTrue((rd1 / "codex_last.txt").is_file())
            self.assertTrue((rd2 / "codex_last.txt").is_file())

    def test_v240_stateful_codex_turn_per_session_home_resume_and_failed_cleanup(self) -> None:
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sessions = base / "codex-sessions"
            prompt_f = base / "prompt.txt"
            prompt_f.write_text("Attack this target", encoding="utf-8")
            seen_homes: List[Path] = []

            def fake_codex_backend(**kwargs):
                seen_homes.append(kwargs["codex_home"])
                tid = kwargs.get("thread_id") or f"tid-{len(seen_homes)}"
                return {
                    "backend": "codex", "model": "gpt-6.3-astra", "ok": True,
                    "status": "SUCCESS", "duration_seconds": 0.1, "thread_id": tid,
                    "parsed": None, "raw_text": "ok", "usage": {}, "error": "",
                }

            parser = cr.build_parser()
            with mock.patch.object(cr, "CODEX_SESSIONS_DIR", sessions), \
                 mock.patch.object(cr, "run_codex_backend", side_effect=fake_codex_backend):
                # Round 1 for two independent sessions.
                for idx in (1, 2):
                    rd = base / f"r1_{idx}"
                    rd.mkdir()
                    args = parser.parse_args(["codex-turn", "--repo", str(base), "--prompt-file", str(prompt_f), "--no-schema"])
                    with mock.patch.object(cr, "create_run_dir", return_value=rd), redirect_stdout(io.StringIO()):
                        self.assertEqual(cr.cmd_codex_turn(args), 0)

                self.assertEqual(len(seen_homes), 2)
                self.assertNotEqual(seen_homes[0], seen_homes[1])

                # Round 2 resumes each thread in its exact original session_home.
                for tid, expected_home in (("tid-1", seen_homes[0]), ("tid-2", seen_homes[1])):
                    rd = base / f"r2_{tid}"
                    rd.mkdir()
                    args = parser.parse_args([
                        "codex-turn", "--repo", str(base), "--prompt-file", str(prompt_f),
                        "--thread-id", tid, "--no-schema",
                    ])
                    with mock.patch.object(cr, "create_run_dir", return_value=rd), redirect_stdout(io.StringIO()):
                        self.assertEqual(cr.cmd_codex_turn(args), 0)
                    self.assertEqual(seen_homes[-1].resolve(), expected_home.resolve())

            # Failed Round 1 with no thread_id must remove its unused session-* directory.
            def fake_fail(**kwargs):
                seen_homes.append(kwargs["codex_home"])
                return {
                    "backend": "codex", "model": "gpt-6.3-astra", "ok": False,
                    "status": "ERROR", "duration_seconds": 0.1, "thread_id": None,
                    "parsed": None, "raw_text": "", "usage": {}, "error": "boom",
                }

            rd_fail = base / "r_fail"
            rd_fail.mkdir()
            args_fail = parser.parse_args(["codex-turn", "--repo", str(base), "--prompt-file", str(prompt_f), "--no-schema"])
            with mock.patch.object(cr, "CODEX_SESSIONS_DIR", sessions), \
                 mock.patch.object(cr, "create_run_dir", return_value=rd_fail), \
                 mock.patch.object(cr, "run_codex_backend", side_effect=fake_fail), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(cr.cmd_codex_turn(args_fail), 1)
            self.assertFalse(seen_homes[-1].exists())

    def test_v240_oauth_auth_rotation_sync_same_fs_and_account_guard(self) -> None:
        import stat as _stat
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            u_dir = base / "user_codex"
            iso = base / "iso_home"
            sync_lock = base / "locks" / "auth-sync.lock"
            u_dir.mkdir()
            iso.mkdir()
            (u_dir / "auth.json").write_text(
                json.dumps({
                    "auth_mode": "chatgpt",
                    "last_refresh": "2026-12-20T00:00:00Z",
                    "tokens": {"account_id": "acc-1", "refresh_token": "old-tok"},
                }),
                encoding="utf-8",
            )
            os.chmod(str(u_dir / "auth.json"), 0o600)

            # 1. Newer same-account rotated auth.json replaces user_codex/auth.json atomically (0600).
            (iso / "auth.json").write_text(
                json.dumps({
                    "auth_mode": "chatgpt",
                    "last_refresh": "2026-12-24T10:00:00Z",
                    "tokens": {"account_id": "acc-1", "refresh_token": "new-tok"},
                }),
                encoding="utf-8",
            )
            synced = cr._reconcile_rotated_auth(iso, u_dir, sync_lock_path=sync_lock, relink_after_sync=True)
            self.assertTrue(synced)
            updated = json.loads((u_dir / "auth.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["tokens"]["refresh_token"], "new-tok")
            self.assertEqual(_stat.S_IMODE(os.lstat(str(u_dir / "auth.json")).st_mode), 0o600)
            self.assertTrue((iso / "auth.json").is_symlink())

            # 2. Older timestamp does NOT overwrite newer user_codex/auth.json.
            (iso / "auth.json").unlink()
            (iso / "auth.json").write_text(
                json.dumps({
                    "auth_mode": "chatgpt",
                    "last_refresh": "2026-12-21T00:00:00Z",
                    "tokens": {"account_id": "acc-1", "refresh_token": "stale-tok"},
                }),
                encoding="utf-8",
            )
            self.assertFalse(cr._reconcile_rotated_auth(iso, u_dir, sync_lock_path=sync_lock))
            self.assertEqual(json.loads((u_dir / "auth.json").read_text(encoding="utf-8"))["tokens"]["refresh_token"], "new-tok")

            # 3. Different account_id does NOT overwrite switched account.
            (iso / "auth.json").write_text(
                json.dumps({
                    "auth_mode": "chatgpt",
                    "last_refresh": "2026-12-25T00:00:00Z",
                    "tokens": {"account_id": "acc-OTHER", "refresh_token": "other-tok"},
                }),
                encoding="utf-8",
            )
            self.assertFalse(cr._reconcile_rotated_auth(iso, u_dir, sync_lock_path=sync_lock))
            self.assertEqual(json.loads((u_dir / "auth.json").read_text(encoding="utf-8"))["tokens"]["refresh_token"], "new-tok")

    def test_v240_custom_env_key_provider_auth_redaction_and_doctor(self) -> None:
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            user = base / "user_codex"
            home = base / "isolated"
            fake_home = base / "fake_home"
            user.mkdir()
            home.mkdir()
            fake_home.mkdir()
            (user / "config.toml").write_text(
                'model_provider = "custom_proxy"\n'
                "[model_providers.custom_proxy]\n"
                'name = "CustomProxy"\n'
                'base_url = "http://127.0.0.1:8080/v1"\n'
                'wire_api = "responses"\n'
                "env_key = 'TEST_COUNCIL_PROXY_KEY'\n",
                encoding="utf-8",
            )
            auth = user / "auth.json"
            auth.write_text('{"tokens":{}}', encoding="utf-8")
            link = home / "auth.json"
            link.symlink_to(auth)

            # Static shell profile resolution (rejects dynamic syntax, accepts static export).
            (fake_home / ".bashrc").write_text(
                'export TEST_COUNCIL_DYN="$(cat /etc/passwd)"\n'
                "export TEST_COUNCIL_PROXY_KEY='opaque-profile-secret-xyz'\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TEST_COUNCIL_PROXY_KEY", None)
                os.environ.pop("TEST_COUNCIL_DYN", None)
                self.assertEqual(cr.resolve_provider_env_value("TEST_COUNCIL_DYN", home_dir=fake_home), "")
                self.assertEqual(
                    cr.resolve_provider_env_value("TEST_COUNCIL_PROXY_KEY", home_dir=fake_home),
                    "opaque-profile-secret-xyz",
                )

            # Isolated home omits auth.json symlink when env_key is configured & writes apps = false.
            prov_env: Dict[str, str] = {}
            with mock.patch.dict(os.environ, {"TEST_COUNCIL_PROXY_KEY": "opaque-secret-val"}):
                cr.prepare_isolated_codex_home(
                    "gpt-6.3-astra", home_dir=home, user_codex_dir=user, provider_env_out=prov_env
                )
                self.assertEqual(prov_env, {"TEST_COUNCIL_PROXY_KEY": "opaque-secret-val"})
                self.assertFalse(link.is_symlink())
                self.assertFalse(link.exists())
                cfg_txt = (home / "config.toml").read_text(encoding="utf-8")
                self.assertIn("apps = false", cfg_txt)
                self.assertNotIn("opaque-secret-val", cfg_txt)

                # Unexpected regular auth.json in isolated home fails closed.
                link.write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(OSError, "left untouched"):
                    cr.prepare_isolated_codex_home("gpt-6.3-astra", home_dir=home, user_codex_dir=user)
                link.unlink()

            # Missing env_key fails fast.
            with mock.patch.dict(os.environ, {"TEST_COUNCIL_PROXY_KEY": ""}):
                with self.assertRaisesRegex(OSError, "requires TEST_COUNCIL_PROXY_KEY"):
                    cr.prepare_isolated_codex_home("gpt-6.3-astra", home_dir=home, user_codex_dir=user)

            # Pre-parse opaque provider secret redaction (including codex_last.txt on disk + parsed JSON).
            opaque = "synthetic-opaque-provider-secret-999"
            rd = base / "run_redact"
            rd.mkdir()
            (rd / "config.toml").write_text(
                'model_provider = "custom_proxy"\n[model_providers.custom_proxy]\nenv_key = "TEST_COUNCIL_PROXY_KEY"\n',
                encoding="utf-8",
            )
            out_file = rd / "codex_last.txt"
            leaked_json = json.dumps({
                "verdict": "ship_after_fixes",
                "summary": f"echoed {opaque}",
                "simplicity_counterfactual": "none",
                "findings": [],
                "residual_risks": [],
                "checked_scope": [],
            })
            out_file.write_text(leaked_json, encoding="utf-8")
            with mock.patch.dict(os.environ, {"TEST_COUNCIL_PROXY_KEY": opaque}), \
                 mock.patch.object(cr, "resolve_binary", return_value="codex"), \
                 mock.patch.object(cr, "prepare_isolated_codex_home", return_value=rd), \
                 mock.patch.object(cr, "run_subprocess_pg", return_value=(0, "", "", False)):
                res = cr.run_codex_backend("p", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)
            self.assertTrue(res["ok"])
            self.assertNotIn(opaque, json.dumps(res))
            self.assertNotIn(opaque, out_file.read_text(encoding="utf-8"))
            self.assertIn("[REDACTED]", res["parsed"]["summary"])

            # Terminal turn.failed preferred over noisy stderr + redacted.
            fail_evt = json.dumps({"type": "turn.failed", "error": {"message": f"HTTP 403 bad key {opaque}"}})
            with mock.patch.dict(os.environ, {"TEST_COUNCIL_PROXY_KEY": opaque}), \
                 mock.patch.object(cr, "resolve_binary", return_value="codex"), \
                 mock.patch.object(cr, "prepare_isolated_codex_home", return_value=rd), \
                 mock.patch.object(cr, "run_subprocess_pg", return_value=(1, fail_evt, "noisy warning", False)):
                res_err = cr.run_codex_backend("p", rd, None, rd, 60)
            self.assertFalse(res_err["ok"])
            self.assertIn("HTTP 403", res_err["error"])
            self.assertNotIn("noisy warning", res_err["error"])
            self.assertNotIn(opaque, res_err["error"])

            # cmd_doctor reports provider_env_key auth mode and respects key presence.
            def fake_sub(cmd, **_kw):
                if cmd[0] == "/fake/codex":
                    return subprocess.CompletedProcess(cmd, 0, "codex-cli 0.179.0\n", "")
                return subprocess.CompletedProcess(
                    cmd, 0,
                    "claude-opus-5-5-high\nclaude-opus-5-5-medium\ngemini-4-neon-xhigh\n"
                    "gemini-4-carbon-high\ngemini-4-neon-medium\ngemini-helium-low\ngemini-helium-medium\n",
                    "",
                )

            ns = cr.build_parser().parse_args(["doctor"])
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"TEST_COUNCIL_PROXY_KEY": opaque}), \
                 mock.patch.object(cr, "LOCKS_DIR", base / "doc_locks"), \
                 mock.patch.object(cr, "LOCK_FILE_PATH", base / "doc_active.lock"), \
                 mock.patch.object(cr, "extract_user_codex_provider", return_value=("custom_proxy", {"env_key": '"TEST_COUNCIL_PROXY_KEY"'})), \
                 mock.patch.object(cr, "resolve_binary", side_effect=lambda n: f"/fake/{n}"), \
                 mock.patch.object(cr.subprocess, "run", side_effect=fake_sub), \
                 redirect_stdout(buf):
                rc = cr.cmd_doctor(ns)
            doc = json.loads(buf.getvalue())
            self.assertEqual(rc, 0)
            self.assertEqual(doc["codex_auth_mode"], "provider_env_key:TEST_COUNCIL_PROXY_KEY")
            self.assertTrue(doc["codex_env_key_present"])
            self.assertTrue(doc["codex_ok"])

    def test_v240_prune_old_runs_concurrency_active_slots_and_session_tombstone(self) -> None:
        import fcntl as _fcntl
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            tmp_runs = base / "runs"
            locks_dir = base / "locks"
            barrier = base / "active.lock"
            sessions = base / "codex-sessions"
            tmp_runs.mkdir()

            old_ts = time.time() - 15 * 86400
            active_rd = tmp_runs / "adversarial-council-plan-check-20261101-000001-aaaaaaaa"
            expired_rd = tmp_runs / "adversarial-council-plan-check-20261101-000002-bbbbbbbb"
            for d in (active_rd, expired_rd):
                d.mkdir()
                (d / "summary.json").write_text("{}", encoding="utf-8")
                os.utime(str(d), (old_ts, old_ts))

            active_sess = sessions / "session-20261101-000001-11111111"
            expired_sess = sessions / "session-20261101-000002-22222222"
            active_sess.mkdir(parents=True)
            expired_sess.mkdir(parents=True)
            os.utime(str(active_sess), (old_ts, old_ts))
            os.utime(str(expired_sess), (old_ts, old_ts))
            ptr_exp = cr._record_codex_thread_session("tid-exp", expired_sess, sessions)
            # Backdate pointer last_used_at so expired_sess is eligible.
            ptr_data = json.loads(ptr_exp.read_text(encoding="utf-8"))
            ptr_data["last_used_at"] = "2026-11-01T00:00:02+00:00"
            ptr_exp.write_text(json.dumps(ptr_data), encoding="utf-8")

            # Live child holds slot referencing active_rd and active_sess.
            p_hold = self._spawn_lease_holder(
                locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                mode="codex-turn", repo=str(base), max_concurrent=3,
                run_dir=str(active_rd), session_home=str(active_sess),
            )
            try:
                self.assertTrue(json.loads(p_hold.stdout.readline())["acquired"])
                res = cr.prune_old_runs(
                    base_dir=tmp_runs, max_age_days=7, keep_newest=0,
                    locks_dir=locks_dir, codex_sessions_dir=sessions,
                )
                self.assertEqual(res["deleted"], 1)
                self.assertEqual(res["sessions_deleted"], 1)
                self.assertTrue(active_rd.is_dir())
                self.assertFalse(expired_rd.exists())
                self.assertTrue(active_sess.is_dir())
                self.assertFalse(expired_sess.exists())
                self.assertFalse(ptr_exp.exists())

                # Busy prune.lock returns skipped_busy=1 cleanly.
                pfd = os.open(str(locks_dir / "prune.lock"), os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    _fcntl.flock(pfd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                    res_busy = cr.prune_old_runs(
                        base_dir=tmp_runs, max_age_days=7, keep_newest=0,
                        locks_dir=locks_dir, codex_sessions_dir=sessions,
                    )
                    self.assertEqual(res_busy.get("skipped_busy"), 1)
                    self.assertEqual(res_busy.get("errors"), 0)
                finally:
                    _fcntl.flock(pfd, _fcntl.LOCK_UN)
                    os.close(pfd)
            finally:
                self._release_holder(p_hold)

            # Symlinked prune.lock returns skipped_unsafe_lock=1 without touching target.
            sym_locks = base / "sym_locks"
            sym_locks.mkdir()
            target_f = base / "keep.txt"
            target_f.write_text("safe", encoding="utf-8")
            os.symlink(str(target_f), str(sym_locks / "prune.lock"))
            res_sym = cr.prune_old_runs(base_dir=tmp_runs, locks_dir=sym_locks, codex_sessions_dir=sessions)
            self.assertEqual(res_sym.get("skipped_unsafe_lock"), 1)
            self.assertEqual(res_sym.get("errors"), 1)
            self.assertEqual(target_f.read_text(encoding="utf-8"), "safe")

    def test_v240_symlink_attacks_exit_2_and_doctor_mixed_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            decoy = base / "decoy.txt"
            decoy.write_text("untouched", encoding="utf-8")
            decoy_dir = base / "decoy_dir"
            decoy_dir.mkdir()

            # 1. Symlinked active.lock -> exit 2.
            b1 = base / "c1" / "active.lock"
            b1.parent.mkdir()
            os.symlink(str(decoy), str(b1))
            with self.assertRaises(SystemExit) as ctx1:
                cr.acquire_run_lease("plan-check", locks_dir=b1.parent / "locks", barrier_path=b1)
            self.assertEqual(ctx1.exception.code, 2)

            # 2. Symlinked locks/ directory -> exit 2.
            c2 = base / "c2"
            c2.mkdir()
            os.symlink(str(decoy_dir), str(c2 / "locks"))
            with self.assertRaises(SystemExit) as ctx2:
                cr.acquire_run_lease("plan-check", locks_dir=c2 / "locks", barrier_path=c2 / "active.lock")
            self.assertEqual(ctx2.exception.code, 2)

            # 3. Symlinked slot-0.lock -> exit 2.
            c3 = base / "c3"
            (c3 / "locks").mkdir(parents=True)
            os.symlink(str(decoy), str(c3 / "locks" / "slot-0.lock"))
            with self.assertRaises(SystemExit) as ctx3:
                cr.acquire_run_lease("plan-check", locks_dir=c3 / "locks", barrier_path=c3 / "active.lock")
            self.assertEqual(ctx3.exception.code, 2)
            self.assertEqual(decoy.read_text(encoding="utf-8"), "untouched")

            # 4. Mixed-limit pool probe: slots 1, 2, 3 held (slot 0 free) -> max_concurrent=3 has eligible slot 0 free => lock_busy=False!
            c4 = base / "c4"
            l4 = c4 / "locks"
            b4 = c4 / "active.lock"
            s4 = c4 / "sessions"
            holders = []
            try:
                for _ in range(4):
                    p = self._spawn_lease_holder(
                        locks_dir=l4, barrier_path=b4, sessions_dir=s4,
                        mode="plan-check", repo=str(base), max_concurrent=4,
                    )
                    self.assertTrue(json.loads(p.stdout.readline())["acquired"])
                    holders.append(p)
                # All 4 slots held -> lock_busy=True for max_concurrent=3.
                pool_full = cr.probe_lock_pool(max_concurrent=3, locks_dir=l4, barrier_path=b4)
                self.assertEqual(pool_full["active_slots"], 4)
                self.assertTrue(pool_full["lock_busy"])

                # Release slot 0 -> slots 1,2,3 still held (active_slots=3), but eligible slot 0 is free => lock_busy=False!
                self._release_holder(holders[0])
                pool_mixed = cr.probe_lock_pool(max_concurrent=3, locks_dir=l4, barrier_path=b4)
                self.assertEqual(pool_mixed["active_slots"], 3)
                self.assertEqual(pool_mixed["eligible_active_slots"], 2)
                self.assertFalse(pool_mixed["lock_busy"])
            finally:
                for p in holders:
                    self._release_holder(p)

    def test_v240_install_sh_barrier_fails_closed_on_active_runner(self) -> None:
        install_sh = SCRIPT_DIR.parent / "install.sh"
        if not install_sh.is_file():
            self.skipTest("install.sh not present in staged layout")
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            alt_cache = Path(td) / "alt_cache"
            target_dir = fake_home / ".gemini" / "config" / "plugins" / "adversarial-council"
            target_dir.mkdir(parents=True)
            (target_dir / "marker.txt").write_text("keep", encoding="utf-8")
            locks_dir = fake_home / ".cache" / "adversarial-council" / "locks"
            barrier = fake_home / ".cache" / "adversarial-council" / "active.lock"
            sessions = fake_home / ".cache" / "adversarial-council" / "codex-sessions"

            p_hold = self._spawn_lease_holder(
                locks_dir=locks_dir, barrier_path=barrier, sessions_dir=sessions,
                mode="plan-check", repo=str(fake_home), max_concurrent=3,
            )
            try:
                self.assertTrue(json.loads(p_hold.stdout.readline())["acquired"])
                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["ADVERSARIAL_COUNCIL_CACHE_DIR"] = str(alt_cache)
                proc = subprocess.run(
                    ["bash", str(install_sh), "--uninstall", "--target", str(target_dir)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 3, proc.stderr)
                self.assertIn("refusing swap", proc.stderr)
                self.assertTrue((target_dir / "marker.txt").is_file())
            finally:
                self._release_holder(p_hold)


class TestClaudeCliProviderV250(unittest.TestCase):
    def test_v250_resolve_opus_provider_and_effort_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "host_config.json"
            cfg.write_text(json.dumps({"opus_provider": "claude-cli"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADVERSARIAL_COUNCIL_OPUS_PROVIDER", None)
                os.environ.pop("ADVERSARIAL_COUNCIL_CLAUDE_EFFORT", None)
                self.assertEqual(cr.resolve_opus_provider(config_path=Path(td) / "missing.json"), "agy")
                self.assertEqual(cr.resolve_opus_provider(config_path=cfg), "claude-cli")
                self.assertEqual(cr.resolve_opus_provider("agy", config_path=cfg), "agy")
                self.assertEqual(cr.resolve_claude_effort(), "high")
                self.assertEqual(cr.resolve_claude_effort("medium"), "medium")

            with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_OPUS_PROVIDER": "claude-cli"}):
                self.assertEqual(cr.resolve_opus_provider(config_path=Path(td) / "missing.json"), "claude-cli")

            # Typos/invalid values MUST fail fast (no silent fallback to agy).
            with mock.patch.dict(os.environ, {"ADVERSARIAL_COUNCIL_OPUS_PROVIDER": "claude-typ0"}):
                with self.assertRaises(ValueError):
                    cr.resolve_opus_provider(config_path=Path(td) / "missing.json")
            bad_cfg = Path(td) / "bad_host.json"
            bad_cfg.write_text(json.dumps({"opus_provider": "auto"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADVERSARIAL_COUNCIL_OPUS_PROVIDER", None)
                with self.assertRaises(ValueError):
                    cr.resolve_opus_provider(config_path=bad_cfg)
            with self.assertRaises(ValueError):
                cr.resolve_claude_effort("ultra")

    def test_v250_build_claude_command_flags_and_schema(self) -> None:
        cmd = cr.build_claude_command(
            cr.REVIEW_SCHEMA_PATH,
            claude_model="opus",
            claude_effort="high",
            claude_bin="/usr/local/bin/claude",
        )
        self.assertEqual(cmd[:2], ["/usr/local/bin/claude", "-p"])
        for req in cr.CLAUDE_REQUIRED_FLAGS:
            self.assertIn(req, cmd)
        self.assertNotIn("--bare", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "plan")
        self.assertEqual(cmd[cmd.index("--permission-prompts") + 1], "none")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        schema_arg = cmd[cmd.index("--json-schema") + 1]
        loaded = json.loads(schema_arg)
        self.assertEqual(loaded["type"], "object")

    def test_v250_parse_claude_envelope_usage_model_and_malformed_safety(self) -> None:
        raw_env = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "api_error_status": None,
            "session_id": "sess-123",
            "structured_output": {"verdict": "safe_to_ship", "summary": "ok", "simplicity_counterfactual": "none", "findings": [], "residual_risks": [], "checked_scope": []},
            "result": "{\"verdict\":\"safe_to_ship\"}",
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 5000,
                "cache_read_input_tokens": 3000,
                "output_tokens": 250,
                "output_tokens_details": {"thinking_tokens": 42},
            },
            "modelUsage": {
                "claude-haiku-helper": {"outputTokens": 20, "canonicalModel": "claude-haiku-4-5"},
                "claude-opus-5-6": {"outputTokens": 230, "canonicalModel": "claude-opus-5-6"},
            },
        })
        info = cr.parse_claude_envelope(raw_env, requested_model="opus")
        self.assertEqual(info["canonical_model"], "claude-opus-5-6")
        self.assertEqual(info["usage"]["input_tokens"], 5010)
        self.assertEqual(info["usage"]["cache_read_tokens"], 3000)
        self.assertEqual(info["usage"]["output_tokens"], 250)
        self.assertEqual(info["usage"]["thinking_tokens"], 42)
        self.assertFalse(info["is_error"])
        self.assertEqual(info["subtype"], "success")

        # Malformed usage fields must never raise.
        bad_usage = json.dumps({
            "subtype": "success",
            "is_error": False,
            "usage": {"input_tokens": "NaN", "output_tokens_details": None},
            "modelUsage": {"claude-opus-5-6": {"thinkingTokens": 19}},
            "result": "{}",
        })
        info2 = cr.parse_claude_envelope(bad_usage, requested_model="opus")
        self.assertEqual(info2["usage"]["input_tokens"], 0)
        self.assertEqual(info2["usage"]["thinking_tokens"], 19)

    def test_v250_run_claude_backend_env_isolation_redaction_quota_and_closed_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = Path(td)
            seen_env: Dict[str, str] = {}
            fake_secret = "sk" + "-" + ("a" * 26)
            fake_ambient = "sk" + "-ant-ambient-strip-test"

            def fake_run(cmd, *, cwd, env, timeout, stdin_text=None):
                seen_env.clear()
                seen_env.update(env)
                payload = {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": "s1",
                    "structured_output": {
                        "verdict": "ship_after_fixes",
                        "summary": f"Found token {fake_secret} in repo",
                        "simplicity_counterfactual": "simpler",
                        "findings": [],
                        "residual_risks": [],
                        "checked_scope": ["app.py"],
                    },
                    "result": f"Found token {fake_secret} in repo",
                    "usage": {"input_tokens": 5, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": 20},
                    "modelUsage": {"claude-opus-5-6": {"outputTokens": 20, "canonicalModel": "claude-opus-5-6"}},
                }
                return 0, json.dumps(payload), "", False

            with mock.patch.dict(
                os.environ,
                {
                    "CLAUDECODE": "1",
                    "CLAUDE_CODE_ENTRYPOINT": "cli",
                    "ANTHROPIC_API_KEY": fake_ambient,
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:9999",
                },
                clear=False,
            ), mock.patch.object(cr, "resolve_binary", return_value="/fake/claude"), \
               mock.patch.object(cr, "run_subprocess_pg", side_effect=fake_run):
                os.environ.pop("ADVERSARIAL_COUNCIL_CLAUDE_ALLOW_API_KEY", None)
                res = cr.run_claude_backend("review this", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["provider"], "claude-cli")
            self.assertEqual(res["model"], "claude-opus-5-6")
            self.assertEqual(seen_env.get("ADVERSARIAL_COUNCIL_NESTED"), "1")
            self.assertNotIn("CLAUDECODE", seen_env)
            self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", seen_env)
            self.assertNotIn("ANTHROPIC_API_KEY", seen_env)
            self.assertNotIn("ANTHROPIC_BASE_URL", seen_env)
            # Secrets redacted recursively in both parsed and raw_text.
            self.assertNotIn(fake_secret, json.dumps(res))

            # Closed-object schema validation rejects unexpected extra root keys.
            extra_key_env = json.dumps({
                "subtype": "success",
                "is_error": False,
                "structured_output": {
                    "verdict": "safe_to_ship",
                    "summary": "ok",
                    "simplicity_counterfactual": "none",
                    "findings": [],
                    "residual_risks": [],
                    "checked_scope": [],
                    "unexpected_extra_field": 123,
                },
                "result": "{}",
            })
            with mock.patch.object(cr, "resolve_binary", return_value="/fake/claude"), \
                 mock.patch.object(cr, "run_subprocess_pg", return_value=(0, extra_key_env, "", False)):
                res_extra = cr.run_claude_backend("p", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)
            self.assertFalse(res_extra["ok"])
            self.assertIn("unexpected field", res_extra["error"])
            self.assertEqual(res_extra["status"], "ERROR")

            # rc=0 error envelope (e.g. error_max_structured_output_retries) fails cleanly.
            err_env = json.dumps({
                "subtype": "error_max_structured_output_retries",
                "is_error": True,
                "result": "You've hit your 5-hour limit · resets 2pm",
                "api_error_status": 429,
            })
            with mock.patch.object(cr, "resolve_binary", return_value="/fake/claude"), \
                 mock.patch.object(cr, "run_subprocess_pg", return_value=(0, err_env, "", False)):
                res_q = cr.run_claude_backend("p", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)
            self.assertFalse(res_q["ok"])
            self.assertEqual(res_q["status"], "QUOTA_EXHAUSTED")

            # Missing binary returns error dict (never raises).
            with mock.patch.object(cr, "resolve_binary", return_value=None):
                res_missing = cr.run_claude_backend("p", rd, cr.REVIEW_SCHEMA_PATH, rd, 60)
            self.assertFalse(res_missing["ok"])
            self.assertIn("not found", res_missing["error"])

    def test_v250_stage1_stage2_routing_and_doctor_no_pii(self) -> None:
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # Stage 1 routing dispatches opus -> run_claude_backend when opus_provider="claude-cli".
            with mock.patch.object(cr, "run_claude_backend", return_value={
                "backend": "opus", "provider": "claude-cli", "model": "claude-opus-5-6",
                "ok": True, "status": "SUCCESS", "duration_seconds": 1.0,
                "parsed": {"verdict": "safe_to_ship", "summary": "ok", "simplicity_counterfactual": "c", "findings": [], "residual_risks": [], "checked_scope": []},
                "raw_text": "{}", "usage": {}, "error": "",
            }) as m_claude, mock.patch.object(cr, "run_agy_backend") as m_agy:
                results = cr.run_backends_parallel(
                    backends=["opus"], prompt="p", repo_dir=d, schema_path=cr.REVIEW_SCHEMA_PATH,
                    run_dir=d, timeout=60, opus_provider="claude-cli", claude_model="opus", claude_effort="high",
                )
            m_claude.assert_called_once()
            m_agy.assert_not_called()
            self.assertEqual(results[0]["provider"], "claude-cli")
            stats = cr._collect_backend_stats(results)
            self.assertEqual(stats[0]["provider"], "claude-cli")

            # Stage 2 fallback opus peer uses STAGE2_CLAUDE_EFFORT="medium" and catches exceptions.
            agg = {
                "succeeded_backends": ["codex", "opus"],
                "groups": [{
                    "group_id": "G-1", "severity": "P1", "category": "correctness",
                    "title": "bug", "location": "a.py:1", "families": ["openai"], "lone_family": "openai",
                    "entries": [{"finding": {"scenario": "s", "evidence": "e"}}],
                }],
            }
            with mock.patch.object(cr, "run_claude_backend", return_value={
                "backend": "opus_xexam", "provider": "claude-cli", "model": "claude-opus-5-6",
                "ok": True, "status": "SUCCESS", "duration_seconds": 0.5,
                "parsed": {"assessments": [{"finding_id": "G-1", "verdict": "confirmed", "rationale": "r", "evidence": "e"}]},
                "raw_text": "{}", "usage": {}, "error": "",
            }) as m_s2:
                ce_map, ce_res, _ = cr.run_stage2_cross_exam(
                    target_summary="ctx", aggregated=agg, repo_dir=d, run_dir=d, timeout=60,
                    opus_provider="claude-cli", claude_model="opus", claude_effort=cr.STAGE2_CLAUDE_EFFORT,
                )
            self.assertEqual(m_s2.call_args.kwargs["claude_effort"], "medium")
            self.assertEqual(ce_map["G-1"][0]["verdict"], "confirmed")
            self.assertEqual(ce_res[0]["provider"], "claude-cli")

            # cmd_doctor with opus_provider=claude-cli omits OPUS_AGY_MODELS and strips PII (email/orgId).
            gemini_only_models = "\n".join([
                "gemini-4-neon-xhigh", "gemini-4-carbon-high", "gemini-4-neon-medium",
                "gemini-helium-low", "gemini-helium-medium",
            ])
            help_flags = " ".join(cr.CLAUDE_REQUIRED_FLAGS)
            auth_with_pii = json.dumps({
                "loggedIn": True,
                "authMethod": "claude.ai",
                "apiProvider": "firstParty",
                "subscriptionType": "pro",
                "email": "private-user@example.com",
                "orgId": "org-secret-id-999",
                "orgName": "Private Org",
            })

            def fake_sub(cmd, **_kw):
                if cmd[0] == "/fake/codex":
                    return subprocess.CompletedProcess(cmd, 0, "codex-cli 0.178.0\n", "")
                if cmd[0] == "/fake/agy":
                    return subprocess.CompletedProcess(cmd, 0, gemini_only_models + "\n", "")
                if cmd[0] == "/fake/claude":
                    if "--version" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "2.1.357 (Claude Code)\n", "")
                    if "--help" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, help_flags + "\n", "")
                    return subprocess.CompletedProcess(cmd, 0, auth_with_pii + "\n", "")
                return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

            cfg_p = d / "host_config.json"
            cfg_p.write_text(json.dumps({"opus_available": True, "opus_provider": "claude-cli"}), encoding="utf-8")
            ns = cr.build_parser().parse_args(["doctor"])
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(cr, "HOST_CONFIG_PATH", cfg_p), \
                 mock.patch.object(cr, "LOCKS_DIR", d / "locks"), \
                 mock.patch.object(cr, "LOCK_FILE_PATH", d / "active.lock"), \
                 mock.patch.object(cr, "extract_user_codex_provider", return_value=(None, {})), \
                 mock.patch.object(cr, "resolve_binary", side_effect=lambda n: f"/fake/{n}"), \
                 mock.patch.object(cr.subprocess, "run", side_effect=fake_sub), \
                 redirect_stdout(buf):
                os.environ.pop("ADVERSARIAL_COUNCIL_OPUS_PROVIDER", None)
                rc = cr.cmd_doctor(ns)
            raw_doc = buf.getvalue()
            doc = json.loads(raw_doc)
            self.assertEqual(rc, 0, doc)
            self.assertTrue(doc["all_ok"])
            self.assertEqual(doc["opus_provider"], "claude-cli")
            self.assertTrue(doc["claude_ok"])
            self.assertTrue(doc["claude_flags_ok"])
            self.assertTrue(doc["claude_logged_in"])
            self.assertNotIn("claude-opus-5-5-high", doc["agy_models_required"])
            self.assertNotIn("private-user@example.com", raw_doc)
            self.assertNotIn("org-secret-id-999", raw_doc)
            self.assertNotIn("Private Org", raw_doc)

            # Invalid opus_provider in host_config.json -> doctor returns exit 1, all_ok=False.
            bad_cfg = d / "bad_host.json"
            bad_cfg.write_text(json.dumps({"opus_provider": "bad-provider"}), encoding="utf-8")
            buf2 = io.StringIO()
            with mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(cr, "HOST_CONFIG_PATH", bad_cfg), \
                 mock.patch.object(cr, "LOCKS_DIR", d / "locks"), \
                 mock.patch.object(cr, "LOCK_FILE_PATH", d / "active.lock"), \
                 mock.patch.object(cr, "extract_user_codex_provider", return_value=(None, {})), \
                 mock.patch.object(cr, "resolve_binary", side_effect=lambda n: f"/fake/{n}"), \
                 mock.patch.object(cr.subprocess, "run", side_effect=fake_sub), \
                 redirect_stdout(buf2):
                os.environ.pop("ADVERSARIAL_COUNCIL_OPUS_PROVIDER", None)
                rc2 = cr.cmd_doctor(ns)
            doc2 = json.loads(buf2.getvalue())
            self.assertEqual(rc2, 1)
            self.assertFalse(doc2["all_ok"])
            self.assertTrue(doc2["opus_provider_error"])

    def test_v251_verify_gate_detection_venv_path_and_syntax_only_opus_skip(self) -> None:
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)

            # 1. Trusted git repo with ./scripts/verify.sh + broken ./bin/repo-check + failing test_*.py:
            #    verify.sh runs in place of bare repo-check and bare pytest/unittest.
            repo = d / "repo_verify_sh"
            (repo / "scripts").mkdir(parents=True)
            (repo / "bin").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "tests" / "test_env_coupled.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_boom(self):\n"
                "        raise FileNotFoundError('/opt/vm_only/bin/infra')\n",
                encoding="utf-8",
            )
            rc_script = repo / "bin" / "repo-check"
            rc_script.write_text("#!/usr/bin/env bash\necho 'bare repo-check should not run' >&2\nexit 1\n", encoding="utf-8")
            rc_script.chmod(0o755)
            vg_script = repo / "scripts" / "verify.sh"
            dummy_tok = "sk-" + "dummy1234567890abcdef"
            vg_script.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '\\033[32m[GATE:PASS] stage=verify suites_ran=3 token={dummy_tok}\\033[0m\\n'\n"
                "exit 0\n",
                encoding="utf-8",
            )
            vg_script.chmod(0o755)

            run_dir = d / "run1"
            run_dir.mkdir()
            ev = cr.frc.collect_final_review_evidence(
                repo_dir=repo,
                changed_files=["app.py"],
                diff_text="diff --git a/app.py b/app.py\n+++ b/app.py\n@@ -1 +1 @@\n+x = 1\n",
                run_dir=run_dir,
                is_nongit=False,
            )
            names = [c["name"] for c in ev["checks"]]
            self.assertIn("verify", names)
            self.assertNotIn("repo-check", names)
            self.assertNotIn("pytest", names)
            self.assertNotIn("unittest", names)
            self.assertEqual(ev["hard_failures"], [])
            v_rec = next(c for c in ev["checks"] if c["name"] == "verify")
            self.assertEqual(v_rec["status"], "PASS")
            self.assertEqual(v_rec["command"], "./scripts/verify.sh")
            self.assertIn("[GATE:PASS]", v_rec["summary"])
            self.assertNotIn("\x1b[", v_rec["summary"])
            self.assertNotIn(dummy_tok, v_rec["summary"])
            self.assertIn("[REDACTED", v_rec["summary"])

            # 2. --no-repo-check skips scripts/verify.sh (and bin/repo-check) and falls back to test detection.
            ev_skip = cr.frc.collect_final_review_evidence(
                repo_dir=repo,
                changed_files=["app.py"],
                diff_text="",
                run_dir=run_dir,
                skip_repo_check=True,
                is_nongit=False,
            )
            skip_names = [c["name"] for c in ev_skip["checks"]]
            self.assertNotIn("verify", skip_names)
            self.assertNotIn("repo-check", skip_names)
            self.assertTrue("pytest" in skip_names or "unittest" in skip_names)

            # 3. Explicit --test-cmd overrides scripts/verify.sh.
            ev_custom = cr.frc.collect_final_review_evidence(
                repo_dir=repo,
                changed_files=["app.py"],
                diff_text="",
                run_dir=run_dir,
                test_cmd="printf 'Ran 2 tests in 0.01s\\n\\nOK\\n'",
                skip_repo_check=True,
                is_nongit=False,
            )
            self.assertIn("custom_tests", [c["name"] for c in ev_custom["checks"]])
            self.assertNotIn("verify", [c["name"] for c in ev_custom["checks"]])

            # 4. Non-git directory NEVER auto-executes scripts/verify.sh.
            ev_nongit = cr.frc.collect_final_review_evidence(
                repo_dir=repo,
                changed_files=["app.py"],
                diff_text="",
                run_dir=run_dir,
                is_nongit=True,
            )
            self.assertNotIn("verify", [c["name"] for c in ev_nongit["checks"]])

            # 5. ./bin/verify works when scripts/verify.sh is absent; non-executable verify is ignored.
            repo_bin = d / "repo_bin_verify"
            (repo_bin / "bin").mkdir(parents=True)
            bv = repo_bin / "bin" / "verify"
            bv.write_text("#!/usr/bin/env bash\necho 'gate=verify tests_ran=5 status=pass'\n", encoding="utf-8")
            bv.chmod(0o644)
            self.assertIsNone(cr.frc._find_verify_gate(repo_bin))
            bv.chmod(0o755)
            self.assertEqual(cr.frc._find_verify_gate(repo_bin), bv)
            v_bin_rec = cr.frc.detect_and_run_tests(repo_bin, run_dir)
            self.assertEqual(v_bin_rec["name"], "verify")
            self.assertEqual(v_bin_rec["command"], "./bin/verify")
            self.assertEqual(v_bin_rec["status"], "PASS")
            self.assertIn("gate=verify tests_ran=5 status=pass", v_bin_rec["summary"])

            # 6. Failing verify.sh records hard_failures=['verify'] and preserves [GATE:FAIL] excerpt.
            bv.write_text(
                "#!/usr/bin/env bash\n"
                "echo '[GATE:FAIL] stage=py-pytest-mac' >&2\n"
                "for i in $(seq 1 30); do echo \"noise line $i\"; done\n"
                "exit 1\n",
                encoding="utf-8",
            )
            ev_fail = cr.frc.collect_final_review_evidence(
                repo_dir=repo_bin,
                changed_files=[],
                diff_text="",
                run_dir=run_dir,
                is_nongit=False,
            )
            self.assertEqual(ev_fail["hard_failures"], ["verify"])
            vf_rec = next(c for c in ev_fail["checks"] if c["name"] == "verify")
            self.assertEqual(vf_rec["status"], "FAIL")
            self.assertIn("[GATE:FAIL] stage=py-pytest-mac", vf_rec["details"])

            # 7. _build_check_env(repo_dir) prepends repo .venv/bin so #!/usr/bin/env python3 scripts find venv Python.
            repo_venv = d / "repo_venv"
            (repo_venv / ".venv" / "bin").mkdir(parents=True)
            (repo_venv / "bin").mkdir(parents=True)
            fake_py = repo_venv / ".venv" / "bin" / "python3"
            fake_py.write_text("#!/usr/bin/env bash\necho 'FROM_VENV_PYTHON'\n", encoding="utf-8")
            fake_py.chmod(0o755)
            env_v = cr.frc._build_check_env(repo_dir=repo_venv)
            self.assertEqual(env_v["PATH"].split(os.pathsep)[0], str(repo_venv / ".venv" / "bin"))
            self.assertEqual(cr.frc._find_repo_python(repo_venv), str(fake_py))
            rc_venv = repo_venv / "bin" / "repo-check"
            rc_venv.write_text("#!/usr/bin/env bash\npython3 --version\n", encoding="utf-8")
            rc_venv.chmod(0o755)
            lints_v = cr.frc.detect_and_run_linters(repo_venv, [], run_dir)
            self.assertEqual(lints_v[0]["name"], "repo-check")
            self.assertEqual(lints_v[0]["status"], "PASS")
            self.assertIn("FROM_VENV_PYTHON", lints_v[0]["details"])

            # 8. End-to-end cmd_final_review:
            #    (a) failing verify.sh with valid syntax -> Opus STILL runs, Codex stays xhigh, verdict floored at do_not_ship.
            #    (b) broken Python syntax -> Opus skipped automatically, Codex downgraded to high, verdict do_not_ship.
            git_repo = d / "git_e2e"
            git_repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(git_repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(git_repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(git_repo), check=True)
            (git_repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
            (git_repo / "scripts").mkdir()
            g_vg = git_repo / "scripts" / "verify.sh"
            g_vg.write_text("#!/usr/bin/env bash\necho '[GATE:FAIL] stage=tests' >&2\nexit 1\n", encoding="utf-8")
            g_vg.chmod(0o755)
            subprocess.run(["git", "add", "."], cwd=str(git_repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(git_repo), check=True)

            captured_calls: list = []

            def fake_parallel(**kwargs):
                captured_calls.append({
                    "backends": list(kwargs["backends"]),
                    "codex_reasoning": kwargs["codex_reasoning"],
                })
                return [_mk_res(b, []) for b in kwargs["backends"]]

            rd_a = d / "rd_a"
            rd_b = d / "rd_b"
            rd_a.mkdir()
            rd_b.mkdir()
            parser = cr.build_parser()
            with mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(cr, "is_opus_available", return_value=True), \
                 mock.patch.object(cr, "run_backends_parallel", side_effect=fake_parallel), \
                 mock.patch.object(cr, "prune_old_runs", return_value={"deleted": 0}), \
                 mock.patch.object(cr, "create_run_dir", side_effect=[rd_a, rd_b]):
                os.environ.pop("ADVERSARIAL_COUNCIL_CODEX_REASONING", None)
                buf_a = io.StringIO()
                with redirect_stdout(buf_a):
                    rc_a = cr.cmd_final_review(
                        parser.parse_args(["final-review", "--repo", str(git_repo), "--no-cross-exam", "--no-prune"])
                    )
                self.assertEqual(rc_a, 0)
                sum_a = json.loads(buf_a.getvalue())
                self.assertEqual(sum_a["hard_failures"], ["verify"])
                self.assertEqual(sum_a["verdict"], "do_not_ship")
                self.assertEqual(captured_calls[0]["backends"], ["codex", "opus", "gemini"])
                self.assertEqual(captured_calls[0]["codex_reasoning"], "xhigh")

                # Break syntax in uncommitted mod.py -> Opus auto-skipped & Codex downgraded to high.
                (git_repo / "mod.py").write_text("def broken(:\n", encoding="utf-8")
                buf_b = io.StringIO()
                with redirect_stdout(buf_b):
                    rc_b = cr.cmd_final_review(
                        parser.parse_args(["final-review", "--repo", str(git_repo), "--no-cross-exam", "--no-prune"])
                    )
                self.assertEqual(rc_b, 0)
                sum_b = json.loads(buf_b.getvalue())
                self.assertIn("syntax", sum_b["hard_failures"])
                self.assertEqual(sum_b["verdict"], "do_not_ship")
                self.assertEqual(captured_calls[1]["backends"], ["codex", "gemini"])
                self.assertEqual(captured_calls[1]["codex_reasoning"], "high")
                self.assertIn("syntax checks failed", (rd_b / "report.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
