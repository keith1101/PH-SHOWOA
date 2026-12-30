from __future__ import annotations

import ast
import base64
import io
import json
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.canonical.kctl import aggregate, bundle, cli, sdk_worker, state


class TestStateAndPlan(unittest.TestCase):
    def test_load_config_has_13_active_accounts_and_65_instances(self) -> None:
        cfg = state.load_config()
        self.assertEqual(len(cfg["accounts"]), 13)
        names = {a["account"] for a in cfg["accounts"]}
        self.assertFalse(names & {"account-a", "account-n", "account-o"})
        self.assertEqual(len(cfg["instances"]), 65)

    def test_ledger_is_frozen_even_if_baseline_disappears(self) -> None:
        cfg = state.load_config()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "baseline"
            (base / "s1").mkdir(parents=True)
            (base / "s1" / "runs.csv").write_text(
                "instance,elapsed_seconds\nRdp204,700.0\nRCdp1001,10.0\n",
                encoding="utf-8",
            )
            ledger = state.build_run_ledger(cfg, run_id="r2026a", baseline_root=base)
            self.assertEqual(len(ledger.slots), 65)
            self.assertTrue(all(s.slug.startswith("ph-canon-r2026a-slot") for s in ledger.slots))
            self.assertEqual(sum(t.repeats for s in ledger.slots for t in s.tasks), 30 * 65)
            lp = Path(tmp) / "ledger.json"
            state.save_ledger(lp, ledger)
            # Delete baseline completely; reloading ledger must return identical slot map
            (base / "s1" / "runs.csv").unlink()
            reloaded = state.load_ledger(lp)
            self.assertEqual(
                [
                    (s.slot_id, s.owner, s.slug, [(t.instance, t.seed_start, t.repeats) for t in s.tasks])
                    for s in reloaded.slots
                ],
                [
                    (s.slot_id, s.owner, s.slug, [(t.instance, t.seed_start, t.repeats) for t in s.tasks])
                    for s in ledger.slots
                ],
            )

    def test_update_ledger_atomic_roundtrip_and_no_tmp_left(self) -> None:
        cfg = state.load_config()
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "ledger.json"
            ledger = state.build_run_ledger(cfg, run_id="r2026b", baseline_root=Path(tmp) / "missing")
            state.save_ledger(lp, ledger)

            def bump(ldg: state.RunLedger) -> None:
                ldg.slots[0].version_number = 2
                ldg.slots[0].status = "running"

            updated = state.update_ledger(lp, bump)
            self.assertEqual(updated.slots[0].version_number, 2)
            self.assertEqual(updated.slots[0].status, "running")
            leftover = [p.name for p in Path(tmp).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftover, [])

    def test_build_run_ledger_rejects_invalid_run_id_and_empty_accounts(self) -> None:
        cfg = state.load_config()
        with self.assertRaises(ValueError):
            state.build_run_ledger(cfg, run_id="BAD_ID!")
        bad_cfg = {**cfg, "accounts": []}
        with self.assertRaises(ValueError):
            state.build_run_ledger(bad_cfg, run_id="ok1")


class TestBundleAndRunner(unittest.TestCase):
    def test_package_payload_deduplicates_case_insensitive_files_and_uses_lowercase_names(self) -> None:
        cfg = state.load_config()
        b64, stats = bundle.package_payload_b64(
            PROJECT_ROOT,
            Path(cfg["data_root"]),
            PROJECT_ROOT / cfg["runner_script"],
            ["Rdp111", "Rdp104", "Cdp201"],
        )
        raw = base64.b64decode(b64)
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = zf.namelist()
        lower_names = [n.lower() for n in names]
        self.assertEqual(len(names), len(set(lower_names)))
        for inst in ("rdp111", "rdp104", "cdp201"):
            self.assertIn(f"data/Wang_Chen/{inst}.txt", names)
            self.assertIn(f"data/Wang_Chen/explicit_{inst}.vrpsdptw", names)
        self.assertLess(stats["zip_bytes"], 260_000)
        self.assertLess(stats["b64_bytes"], 350_000)

    def test_render_runner_script_is_valid_python_extracts_to_tmp_and_has_watchdog(self) -> None:
        cfg = state.load_config()
        ledger = state.build_run_ledger(cfg, run_id="r2026c", baseline_root=PROJECT_ROOT / "nonexistent")
        slot = ledger.slots[0]
        src = bundle.render_runner_script(slot, ledger, "AAAA", drain_at_sec=10, max_lifetime_sec=20)
        ast.parse(src)
        self.assertIn("/tmp/ph_work", src)
        self.assertIn("/kaggle/working/outputs", src)
        self.assertIn("[WATCHDOG_TRUNCATED]", src)
        self.assertIn("start_new_session=True", src)
        self.assertIn("killpg", src)

    def test_build_kernel_bundle_writes_script_metadata(self) -> None:
        cfg = state.load_config()
        ledger = state.build_run_ledger(cfg, run_id="r2026d", baseline_root=PROJECT_ROOT / "nonexistent")
        slot = ledger.slots[0]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "job"
            bundle.build_kernel_bundle(
                dest,
                slot,
                ledger,
                PROJECT_ROOT,
                Path(cfg["data_root"]),
                PROJECT_ROOT / cfg["runner_script"],
            )
            meta = json.loads((dest / "kernel-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["id"], f"{slot.owner}/{slot.slug}")
            self.assertEqual(meta["kernel_type"], "script")
            self.assertEqual(meta["code_file"], f"{slot.slug}.py")
            self.assertFalse(meta["enable_gpu"])
            self.assertFalse(meta["enable_tpu"])
            self.assertFalse(meta["enable_internet"])
            self.assertTrue((dest / f"{slot.slug}.py").is_file())


    def test_render_runner_script_handles_term_and_nonzero_task_rc(self) -> None:
        cfg = state.load_config()
        ledger = state.build_run_ledger(cfg, run_id="r2026t", baseline_root=PROJECT_ROOT / "nonexistent")
        slot = ledger.slots[0]
        src = bundle.render_runner_script(slot, ledger, "AAAA", drain_at_sec=10, max_lifetime_sec=20)
        ast.parse(src)
        self.assertIn("[TASK_FAILED]", src)
        self.assertIn("return 1", src)
        self.assertIn("proc.wait(timeout=", src)
        self.assertIn('state["truncated"] = True', src)


class TestSdkWorkerHelpers(unittest.TestCase):
    def test_validate_push_response_returns_version_and_rejects_bad_sources(self) -> None:
        ok = SimpleNamespace(
            error="",
            version_number=7,
            invalid_dataset_sources=[],
            invalid_competition_sources=[],
            invalid_model_sources=[],
            invalid_kernel_sources=[],
        )
        self.assertEqual(sdk_worker.validate_push_response(ok), 7)
        bad = SimpleNamespace(
            error="",
            version_number=None,
            invalid_dataset_sources=["x/y"],
            invalid_competition_sources=[],
            invalid_model_sources=[],
            invalid_kernel_sources=[],
        )
        with self.assertRaisesRegex(RuntimeError, "invalid_dataset_sources"):
            sdk_worker.validate_push_response(bad)
        err = SimpleNamespace(error="quota exceeded", version_number=None)
        with self.assertRaisesRegex(RuntimeError, "quota exceeded"):
            sdk_worker.validate_push_response(err)

    def test_normalize_status_handles_error_failure_message_and_404(self) -> None:
        class FakeApiErr:
            def kernels_status(self, ref: str) -> SimpleNamespace:
                return SimpleNamespace(status=SimpleNamespace(name="ERROR"), failure_message="boom")

        class FakeApi404:
            def kernels_status(self, ref: str) -> SimpleNamespace:
                raise RuntimeError("404 Not Found")

        self.assertEqual(
            sdk_worker.normalize_status(FakeApiErr(), "u/s/3"),
            {"status": "ERROR", "failure_message": "boom"},
        )
        self.assertEqual(
            sdk_worker.normalize_status(FakeApi404(), "u/s"),
            {"status": "NOT_CREATED_YET", "failure_message": ""},
        )

        class FakeApi403:
            def kernels_status(self, ref: str) -> SimpleNamespace:
                raise RuntimeError("403 Forbidden: Cannot access kernel u/s")

        res403 = sdk_worker.normalize_status(FakeApi403(), "u/s")
        self.assertEqual(res403["status"], "AUTH_ERROR")

    def test_sdk_worker_list_mine_skips_integer_id_and_logs_keeps_version(self) -> None:
        class FakeApiList:
            def kernels_list(self, mine: bool = True, page: int = 1, page_size: int = 100):
                if page == 1:
                    return [SimpleNamespace(ref="", id=12345, title="no-ref", status="COMPLETE")]
                return []

        res_list = sdk_worker.run_worker_action("list_mine", {}, api_factory=lambda: FakeApiList())
        self.assertEqual(res_list["kernels"], [])

        seen_refs: list[str] = []

        class FakeApiLogs:
            def kernels_status(self, ref: str):
                return SimpleNamespace(status=SimpleNamespace(name="COMPLETE"), failure_message="")

            def kernels_logs_stream(self, ref: str):
                seen_refs.append(f"stream:{ref}")
                return iter([])

            def kernels_logs(self, ref: str):
                seen_refs.append(f"logs:{ref}")
                return "final log"

        res_logs = sdk_worker.run_worker_action(
            "logs", {"kernel_ref": "u/s/3", "wait_sec": 0.5}, api_factory=lambda: FakeApiLogs()
        )
        self.assertEqual(res_logs["raw_log"], "final log")
        self.assertEqual(seen_refs, ["stream:u/s/3", "logs:u/s/3"])

    def test_sdk_worker_logs_skips_stream_when_queued(self) -> None:
        called = []

        class FakeApiQueued:
            def kernels_status(self, ref: str):
                return SimpleNamespace(status=SimpleNamespace(name="QUEUED"), failure_message="")

            def kernels_logs_stream(self, ref: str):
                called.append(ref)
                return iter([])

        res = sdk_worker.run_worker_action(
            "logs", {"kernel_ref": "u/s/1", "wait_sec": 0.5}, api_factory=lambda: FakeApiQueued()
        )
        self.assertEqual(res["status"], "QUEUED")
        self.assertEqual(called, [])

    def test_sdk_worker_main_catches_system_exit_auth_failure(self) -> None:
        from unittest import mock

        out_buf = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"batch": [{"action": "status", "payload": {"kernel_ref": "u/s"}}]}))),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(sdk_worker, "get_authenticated_api", side_effect=SystemExit(1)),
        ):
            rc = sdk_worker.main()
        self.assertEqual(rc, 1)
        envelope = json.loads(out_buf.getvalue().strip())
        self.assertFalse(envelope["ok"])
        self.assertIn("auth failed", envelope["error"].lower())

    def test_collect_stream_window_does_not_hang_on_infinite_generator_and_closes_socket(self) -> None:
        closed: list[bool] = []

        class FakeResp:
            def close(self) -> None:
                closed.append(True)

        def endless():
            resp = FakeResp()
            yield {"data": "Run 01/30\n"}
            yield {"data": "Run 02/30\n"}
            while True:
                time.sleep(0.05)
                if closed:
                    return
                _ = resp

        t0 = time.monotonic()
        text, eof = sdk_worker.collect_stream_window(endless(), wait_sec=1.0, idle_break_sec=0.2)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertFalse(eof)
        self.assertIn("Run 01/30", text)
        self.assertIn("Run 02/30", text)
        self.assertTrue(closed)

    def test_merge_sse_log_snapshot_avoids_duplication(self) -> None:
        merged = sdk_worker.merge_sse_log_snapshot("line1\nline2\n", "line2\nline3\n")
        self.assertEqual(merged, "line1\nline2\nline3\n")
        self.assertEqual(sdk_worker.merge_sse_log_snapshot("a\nb\n", "a\nb\nc\n"), "a\nb\nc\n")
        self.assertEqual(sdk_worker.merge_sse_log_snapshot("abc\ndef\n", "def\n"), "abc\ndef\n")
        # Must NOT silently drop repeated non-suffix/prefix chunks
        self.assertEqual(sdk_worker.merge_sse_log_snapshot("line1\nOK\nline2\n", "OK\n"), "line1\nOK\nline2\nOK\n")

    def test_clean_log_text_strips_ansi_and_collapses_tqdm_cr(self) -> None:
        raw = "\x1b[32mprogress 10%\rprogress 100%\x1b[0m\nRun 01/30\r\n"
        self.assertEqual(sdk_worker.clean_log_text(raw), "progress 100%\nRun 01/30\n")

    def test_download_outputs_paginated_follows_next_page_token(self) -> None:
        calls: list[tuple[str, str | None]] = []

        class FakeApi:
            def kernels_output(
                self,
                kernel: str,
                path: str,
                force: bool = False,
                quiet: bool = True,
                page_token: str | None = None,
                page_size: int = 50,
            ) -> tuple[list[str], str]:
                calls.append((kernel, page_token))
                if page_token is None:
                    return (["outputs/runs.csv"], "tok2")
                return (["outputs/summary.json"], "")

        with tempfile.TemporaryDirectory() as tmp:
            files = sdk_worker.download_outputs_paginated(FakeApi(), "u/s/2", Path(tmp))
        self.assertEqual(files, ["outputs/runs.csv", "outputs/summary.json"])
        # Versioned ref must be preserved so external re-pushes cannot skew downloaded version
        self.assertEqual(calls, [("u/s/2", None), ("u/s/2", "tok2")])


class TestAggregate(unittest.TestCase):
    def test_aggregate_dedups_writes_atomically_and_flags_truncated_slot(self) -> None:
        cfg = state.load_config()
        ledger = state.build_run_ledger(cfg, run_id="r2026e", baseline_root=PROJECT_ROOT / "nonexistent")
        with tempfile.TemporaryDirectory() as tmp:
            hroot = Path(tmp) / "harvest"
            slot_out = hroot / ledger.slots[0].slug / "outputs"
            slot_out.mkdir(parents=True)
            rows = [
                "instance,algo,run,seed,NV,TD,cost,feasible,violation_note,elapsed_seconds",
                "rcdp1001,PH-SHOWOA-Canonical,1,42,3,100.50,120.00,True,,1.20",
                "RCdp1001,PH-SHOWOA-Canonical,1,42,3,100.50,120.00,True,,1.20",
                "RCdp1001,PH-SHOWOA-Canonical,2,43,3,101.00,121.00,False,tw,1.30",
            ]
            (slot_out / "runs.csv").write_text("\n".join(rows), encoding="utf-8")

            ldir = Path(tmp) / "logs"
            ldir.mkdir()
            (ldir / f"{ledger.slots[0].slug}.log").write_text(
                "Run 01/30\n[WATCHDOG_TRUNCATED]\n", encoding="utf-8"
            )

            out_csv = Path(tmp) / "merged.csv"
            summary = aggregate.aggregate_run_results(
                hroot,
                out_csv,
                ["RCdp1001", "RCdp1004"],
                expected_repeats=2,
                logs_dir=ldir,
                ledger=ledger,
            )
            self.assertEqual(summary["total_runs"], 2)
            self.assertEqual(summary["feasible_runs"], 1)
            self.assertEqual(summary["complete_instances"], ["RCdp1001"])
            self.assertEqual(summary["incomplete_instances"], {"RCdp1004": 0})
            self.assertEqual(summary["truncated_slots"], [ledger.slots[0].slug])
            self.assertEqual([p.name for p in Path(tmp).iterdir() if p.name.endswith(".tmp")], [])

    def test_aggregate_skips_bak_handles_tmp_ancestor_malformed_rows_and_low_seeds(self) -> None:
        cfg = state.load_config()
        ledger = state.build_run_ledger(cfg, run_id="r2026m", baseline_root=PROJECT_ROOT / "nonexistent")
        ledger.slots[0].truncated = True
        with tempfile.TemporaryDirectory() as tmp:
            # Ancestor directory intentionally starts with ".tmp_"
            hroot = Path(tmp) / ".tmp_ancestor" / "harvest"
            stale_bak = hroot / ".bak_123_old" / "outputs"
            stale_bak.mkdir(parents=True)
            (stale_bak / "runs.csv").write_text(
                "instance,algo,run,seed,NV,TD,cost,feasible,violation_note,elapsed_seconds\n"
                "RCdp1001,OLD,0,10,99,999.0,999.0,False,stale,1.0\n",
                encoding="utf-8",
            )
            fresh = hroot / ledger.slots[0].slug / "outputs"
            fresh.mkdir(parents=True)
            (fresh / "runs.csv").write_text(
                "instance,algo,run,seed,NV,TD,cost,feasible,violation_note,elapsed_seconds\n"
                "\n"
                "RCdp1001,NEW,0,10,3,100.0,110.0,True,,1.0\n"
                "RCdp1001,NEW,0,11,4,101.0,111.0,True,,1.0\n"
                "RCdp1001,NEW,bad\n",
                encoding="utf-8",
            )
            out_csv = Path(tmp) / "merged.csv"
            # Missing logs_dir must still honor slot.truncated
            summary = aggregate.aggregate_run_results(
                hroot,
                out_csv,
                ["RCdp1001"],
                expected_repeats=2,
                logs_dir=Path(tmp) / "missing_logs",
                ledger=ledger,
            )
            self.assertEqual(summary["total_runs"], 2)
            self.assertEqual(summary["malformed_rows"], 1)
            self.assertEqual(summary["truncated_slots"], [ledger.slots[0].slug])
            csv_text = out_csv.read_text(encoding="utf-8")
            self.assertNotIn("OLD", csv_text)
            self.assertIn("NEW", csv_text)

    def test_aggregate_detects_truncation_and_failure_in_harvest_kernel_log(self) -> None:
        cfg = state.load_config()
        ledger = state.build_run_ledger(cfg, run_id="r2026k", baseline_root=PROJECT_ROOT / "nonexistent")
        with tempfile.TemporaryDirectory() as tmp:
            hroot = Path(tmp) / "harvest"
            s0 = hroot / ledger.slots[0].slug
            s1 = hroot / ledger.slots[1].slug
            s0.mkdir(parents=True)
            s1.mkdir(parents=True)
            (s0 / f"{ledger.slots[0].slug}.log").write_text("[WATCHDOG_TRUNCATED]\n", encoding="utf-8")
            (s1 / f"{ledger.slots[1].slug}.log").write_text("[TASK_FAILED] RCdp1001 exit_code=1\n", encoding="utf-8")
            summary = aggregate.aggregate_run_results(
                hroot, Path(tmp) / "out.csv", ["RCdp1001"], expected_repeats=1, logs_dir=None, ledger=ledger
            )
            self.assertEqual(summary["truncated_slots"], [ledger.slots[0].slug])
            self.assertEqual(summary["failed_task_slots"], [ledger.slots[1].slug])


class TestCliOrchestrator(unittest.TestCase):
    def test_should_download_slot_checks_version_number_not_file_existence(self) -> None:
        cfg = state.load_config()
        s = state.build_run_ledger(cfg, run_id="r2026f", baseline_root=PROJECT_ROOT / "nonexistent").slots[0]
        s.status = "COMPLETE"
        s.version_number = 1
        s.downloaded_version = None
        self.assertTrue(cli.should_download_slot(s))
        s.downloaded_version = 1
        self.assertFalse(cli.should_download_slot(s))
        s.version_number = 2
        self.assertTrue(cli.should_download_slot(s))

    def test_compute_gc_candidates_protects_active_queued_ledger_and_user_kernels(self) -> None:
        listed = [
            {"ref": "u/ph-canon-old-slot00", "status": "COMPLETE"},
            {"ref": "u/ph-canon-cur-slot00", "status": "COMPLETE"},
            {"ref": "u/ph-canon-run-slot01", "status": "RUNNING"},
            {"ref": "u/ph-canon-q-slot02", "status": "QUEUED"},
            {"ref": "u/ph-canon-cr-slot03", "status": "CANCEL_REQUESTED"},
            {"ref": "u/ph-canon-nc-slot04", "status": "NOT_CREATED_YET"},
            {"ref": "u/ph-canon-auth-slot05", "status": "AUTH_ERROR"},
            {"ref": "u/my-research-notebook", "status": "COMPLETE"},
        ]
        deletable, skipped = cli.compute_gc_candidates(
            listed,
            active_refs={"u/ph-canon-cur-slot00"},
            managed_prefixes=["ph-canon-"],
        )
        self.assertEqual([k["ref"] for k in deletable], ["u/ph-canon-old-slot00"])
        self.assertEqual(len(skipped), 7)

    def test_build_worker_env_strips_inherited_kaggle_credentials(self) -> None:
        base_env = {
            "PATH": "C:/bin",
            "KAGGLE_USERNAME": "wrong_user",
            "KAGGLE_KEY": "wrong_key",
            "KAGGLE_API_TOKEN": "wrong_tok",
        }
        cleaned = cli.build_worker_env("D:/creds/account-b", base_env=base_env)
        self.assertEqual(cleaned["KAGGLE_CONFIG_DIR"], "D:/creds/account-b")
        self.assertEqual(cleaned["PYTHONIOENCODING"], "utf-8")
        self.assertNotIn("KAGGLE_USERNAME", cleaned)
        self.assertNotIn("KAGGLE_KEY", cleaned)
        self.assertNotIn("KAGGLE_API_TOKEN", cleaned)

    def test_gc_apply_requires_ledger_or_all_runs(self) -> None:
        with self.assertRaises(SystemExit):
            cli.main(["gc", "--apply"])

    def test_staged_dir_has_artifacts_rejects_empty_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty"
            empty.mkdir()
            self.assertFalse(cli._staged_dir_has_artifacts(empty))
            nonempty = Path(tmp) / "ok"
            (nonempty / "outputs").mkdir(parents=True)
            (nonempty / "outputs" / "runs.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            self.assertTrue(cli._staged_dir_has_artifacts(nonempty))

    def test_queue_retry_skips_slots_that_became_running_or_failed_delete(self) -> None:
        from unittest import mock

        cfg = state.load_config()
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "ledger.json"
            ledger = state.build_run_ledger(cfg, run_id="r2026q", baseline_root=PROJECT_ROOT / "nonexistent")
            for idx in (0, 1):
                ledger.slots[idx].status = "QUEUED"
                ledger.slots[idx].pushed_at = 1.0
                ledger.slots[idx].retries = 0
            state.save_ledger(lp, ledger)

            pushed_ids: list[int] = []

            def fake_refresh(c, path, slots):
                return {
                    0: {"status": "RUNNING", "failure_message": ""},
                    1: {"status": "QUEUED", "failure_message": ""},
                }

            def fake_delete(c, slots, apply=True):
                # Pretend delete failed for slot 1
                return set()

            def fake_push(c, path, slots, dry_run=False, is_retry=False):
                pushed_ids.extend(s.slot_id for s in slots)
                return 0

            with (
                mock.patch.object(cli, "_refresh_statuses", side_effect=fake_refresh),
                mock.patch.object(cli, "_delete_slots", side_effect=fake_delete),
                mock.patch.object(cli, "_push_selected_slots", side_effect=fake_push),
                mock.patch.object(time, "sleep", return_value=None),
            ):
                cli._retry_stalled_queued_slots(cfg, lp, queue_timeout=10, max_retries=2)
            self.assertEqual(pushed_ids, [])

    def test_fanout_by_account_isolates_calls_and_handles_queue_retry_cap(self) -> None:
        seen_env_dirs: dict[str, str] = {}
        cfg = state.load_config()
        grouped = {
            "account-b": [{"action": "status", "payload": {"kernel_ref": "kanhan162/x"}}],
            "account-c": [{"action": "status", "payload": {"kernel_ref": "dautromduoicuop/y"}}],
        }

        def fake_runner(py_exe: str, acc_spec: state.AccountSpec, calls: list[dict], timeout_sec: float = 120.0) -> list[dict]:
            seen_env_dirs[acc_spec.account] = acc_spec.config_dir
            return [{"ok": True, "result": {"status": "COMPLETE", "failure_message": ""}} for _ in calls]

        out = cli.fanout_by_account(cfg, grouped, max_workers=2, runner=fake_runner)
        self.assertEqual(set(out.keys()), {"account-b", "account-c"})
        self.assertNotEqual(seen_env_dirs["account-b"], seen_env_dirs["account-c"])
        self.assertEqual(cli.clamp_queue_retries(99), 3)
        self.assertEqual(cli.clamp_queue_retries(-2), 0)

    def test_promote_staged_dir_replaces_existing_directory_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "slot00"
            (dest / "outputs").mkdir(parents=True)
            (dest / "outputs" / "old.txt").write_text("stale", encoding="utf-8")

            staged = root / ".tmp_slot00_v2"
            (staged / "outputs").mkdir(parents=True)
            (staged / "outputs" / "new.txt").write_text("fresh", encoding="utf-8")

            cli._promote_staged_dir(staged, dest)
            self.assertFalse(staged.exists())
            self.assertTrue((dest / "outputs" / "new.txt").is_file())
            self.assertFalse((dest / "outputs" / "old.txt").exists())


if __name__ == "__main__":
    unittest.main()
