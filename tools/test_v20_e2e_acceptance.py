"""Offline acceptance tests for tools.e2e_v20_acceptance (Issue #21).

The suite is strictly offline: in-process ``socket.socket.connect`` is blocked
for every test, and the heavy acceptance run is executed exactly once (quick
mode) and shared across assertions.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tools import e2e_v20_acceptance as mod  # noqa: E402


def _check_all_passed(testcase: unittest.TestCase, stage: dict) -> None:
    checks = stage.get("checks") or []
    testcase.assertTrue(checks, f"stage {stage.get('id')} reported no checks")
    for check in checks:
        if check.get("skipped"):
            continue
        testcase.assertTrue(
            check.get("passed"),
            f"check failed: {stage.get('id')}::{check.get('id')} -> {check.get('detail')}",
        )


class TestV20E2EAcceptance(unittest.TestCase):
    _cache: dict = {}

    def setUp(self) -> None:
        self._patcher = patch.object(
            socket.socket, "connect", side_effect=AssertionError("禁止联网")
        )
        self._patcher.start()
        self.addCleanup(self._stop_patcher)

    def _stop_patcher(self) -> None:
        if self._patcher is not None:
            self._patcher.stop()
            self._patcher = None

    @classmethod
    def _cached(cls, key: str, factory):
        if key not in cls._cache:
            cls._cache[key] = factory()
        return cls._cache[key]

    # ------------------------------------------------------------------ tests

    def test_offline_guard_blocks_socket_connect(self) -> None:
        self._stop_patcher()
        try:
            with mod.offline_guard():
                with self.assertRaises((AssertionError, RuntimeError, OSError)):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    try:
                        sock.connect(("127.0.0.1", 9))
                    finally:
                        sock.close()
        finally:
            self._patcher = patch.object(
                socket.socket, "connect", side_effect=AssertionError("禁止联网")
            )
            self._patcher.start()

    def test_stage_1_ingestion_isolation(self) -> None:
        stage = self._cached("stage1", mod.stage_1_ingestion_isolation)
        self.assertTrue(stage["passed"])
        self.assertEqual(stage["metrics"]["cross_session_leaks"], 0)
        _check_all_passed(self, stage)

    def test_stage_2_profile_candidates(self) -> None:
        stage = self._cached("stage2", mod.stage_2_profile_candidates)
        self.assertTrue(stage["passed"])
        self.assertEqual(stage["metrics"]["ghost_resurrections"], 0)
        _check_all_passed(self, stage)

    def test_stage_3_memory_commitments(self) -> None:
        stage = self._cached("stage3", mod.stage_3_memory_commitments)
        self.assertTrue(stage["passed"])
        self.assertEqual(stage["metrics"]["old_commitment_leak_rate"], 0.0)
        _check_all_passed(self, stage)

    def test_stage_4_samples_retrieval(self) -> None:
        stage = self._cached("stage4", mod.stage_4_samples_retrieval)
        self.assertTrue(stage["passed"])
        self.assertEqual(stage["metrics"]["cross_scope_leaks"], 0)
        _check_all_passed(self, stage)

    def test_stage_5_encrypted_archive(self) -> None:
        stage = self._cached("stage5", mod.stage_5_encrypted_archive)
        self.assertTrue(stage["passed"])
        self.assertTrue(stage["metrics"]["tamper_rejected"])
        self.assertTrue(stage["metrics"]["restored_data_intact"])
        _check_all_passed(self, stage)

    def test_stage_6_fallback_hitl_feedback(self) -> None:
        stage = self._cached("stage6", mod.stage_6_fallback_hitl_feedback)
        self.assertTrue(stage["passed"])
        self.assertEqual(stage["metrics"]["stale_published"], 0)
        _check_all_passed(self, stage)

    def test_stage_7_windows_hub(self) -> None:
        stage = self._cached("stage7", mod.stage_7_windows_hub)
        self.assertTrue(stage["passed"])
        self.assertIn("optional_deps", stage["metrics"])
        self.assertIsInstance(stage["metrics"]["optional_deps"], dict)
        _check_all_passed(self, stage)

    def test_governance_zero_ghost_recall_and_hitl(self) -> None:
        governance = self._cached("governance", mod.run_governance_verification)
        self.assertTrue(governance["passed"])
        self.assertIs(governance["hitl_verified"], True)
        matrix = governance.get("matrix") or {}
        self.assertEqual(len(matrix), 5, f"expected 5 governance domains, got {list(matrix)}")
        for key, row in matrix.items():
            self.assertTrue(row.get("passed"), f"governance domain failed: {key}")
            self.assertTrue(row.get("zero_ghost_recall"), f"ghost recall not zero: {key}")
            self.assertTrue(row.get("restart_requery"), f"restart requery failed: {key}")

    def test_run_acceptance_quick_and_cli_outputs(self) -> None:
        def _run_cli():
            tmpdir = tempfile.mkdtemp(prefix="eq21_acceptance_")
            json_path = Path(tmpdir) / "report.json"
            md_path = Path(tmpdir) / "report.md"
            stdout = io.StringIO()
            argv = [
                "--quick",
                "--json-out",
                str(json_path),
                "--md-out",
                str(md_path),
                "--format",
                "json",
            ]
            with contextlib.redirect_stdout(stdout):
                rc = mod.main(argv)
            return rc, stdout.getvalue(), json_path.read_text(encoding="utf-8"), md_path.read_text(encoding="utf-8")

        rc, stdout_text, json_text, md_text = self._cached("cli", _run_cli)
        self.assertEqual(rc, 0, "quick acceptance CLI should exit 0")

        payload = json.loads(stdout_text)
        self.assertEqual(payload["schema_version"], mod.SCHEMA_VERSION)
        self.assertEqual(json.loads(json_text), payload)
        self.assertTrue(payload["summary"]["mandatory_passed"])

        comparison = payload["baseline_comparison"]
        self.assertIsInstance(comparison.get("unmet_targets"), list)
        self.assertIsInstance(comparison.get("known_limitations"), list)
        self.assertTrue(comparison["unmet_targets"], "unmet_targets should be non-empty")
        self.assertTrue(comparison["known_limitations"], "known_limitations should be non-empty")

        leaks = (comparison.get("integrated_pipeline") or {}).get("accuracy_leaks") or {}
        self.assertTrue(leaks, "accuracy_leaks should be reported")
        for name, value in leaks.items():
            self.assertEqual(value, 0, f"accuracy leak not zero: {name}={value}")

        markdown = mod.format_markdown_report(payload)
        self.assertEqual(markdown.strip(), md_text.strip())
        for section in (
            "EQReply V2.0 端到端离线验收报告",
            "七个离线端到端阶段",
            "用户数据治理矩阵",
            "与 Issue #10 基线量化对比",
            "三模式盲评",
            "全链路集成基准",
            "未达标项与已知限制",
        ):
            self.assertIn(section, markdown, f"missing markdown section: {section}")

    def test_tampered_result_triggers_nonzero_exit(self) -> None:
        tampered_payload = {
            "schema_version": mod.SCHEMA_VERSION,
            "mode": "offline_quick",
            "metadata": {},
            "summary": {"mandatory_passed": False, "all_passed": False},
            "stages": [],
            "governance": {},
            "baseline_comparison": {},
        }
        stdout = io.StringIO()
        with patch.object(mod, "run_acceptance", return_value=tampered_payload):
            with contextlib.redirect_stdout(stdout):
                rc = mod.main(["--quick", "--format", "json"])
        self.assertEqual(rc, 1, "mandatory_passed=False must yield exit code 1")


if __name__ == "__main__":
    unittest.main()
