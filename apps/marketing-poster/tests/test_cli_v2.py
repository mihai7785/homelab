"""Operator commands for v2: offline ledger migration and explicit owner rearm."""
import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from marketing_poster import cli
from marketing_poster.ledger import Ledger
from marketing_poster.wiring import data_paths

from tests.test_ledger_v3 import LEDGER_ID, make_v2_ledger


def run(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env or {}, clear=False), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class MigrateLedgerCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / "offline-copy.sqlite3"
        make_v2_ledger(self.src)

    def test_migrates_offline_copy_to_new_file(self):
        before = self.src.read_bytes()
        out_path = self.tmp / "migrated.sqlite3"
        code, out, err = run(["migrate-ledger", "--source", str(self.src), "--output", str(out_path)])
        self.assertEqual(code, 3)  # WAL-mode file without -wal: completeness must be asserted explicitly
        self.assertIn("migration_source_wal_mode_without_wal_file", err)
        code, out, _ = run(["migrate-ledger", "--source", str(self.src), "--output", str(out_path),
                            "--source-complete"])
        self.assertEqual(code, 0)
        self.assertIn(LEDGER_ID, out)
        self.assertEqual(self.src.read_bytes(), before)
        self.assertEqual(Ledger(out_path).get_meta("schema_version"), "3")

    def test_refuses_in_place_and_existing_output(self):
        code, _, err = run(["migrate-ledger", "--source", str(self.src), "--output", str(self.src)])
        self.assertEqual(code, 3)
        self.assertIn("migration_output_exists", err)


class RearmCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {"POSTER_DATA_DIR": str(self.tmp), "POSTER_TELEGRAM_ALLOWED_USER_ID": "1",
                    "POSTER_TELEGRAM_ALLOWED_CHAT_ID": "1"}
        ledger = Ledger.initialize(data_paths(self.tmp)["ledger"])
        ledger.block_draft("d1", "withdrawn_by_owner")
        ledger.block_draft("d2", "outcome_unknown_requires_reconciliation")
        ledger.close()

    def test_rearm_lifts_only_owner_withdrawal(self):
        code, _, _ = run(["rearm-draft", "d1", "--reason", "Mihai: reprogramare"], self.env)
        self.assertEqual(code, 0)
        code, _, err = run(["rearm-draft", "d2", "--reason", "x"], self.env)
        self.assertEqual(code, 2)
        ledger = Ledger(data_paths(self.tmp)["ledger"])
        self.assertIsNone(ledger.block_reason("d1"))
        self.assertEqual(ledger.block_reason("d2"), "outcome_unknown_requires_reconciliation")


if __name__ == "__main__":
    unittest.main()
