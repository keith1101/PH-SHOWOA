from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.canonical.kctl import state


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


if __name__ == "__main__":
    unittest.main()
