import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from marketing_poster.audit import AuditLog
from marketing_poster.gitrepo import GitError, SubprocessGit, TreeEntry
from marketing_poster.results import ResultsError, ResultWriter, build_result
from marketing_poster.fixtures import FixtureRepo
from marketing_poster.simulate import run_simulation


def attempt(state="published", attempt_id="a1", draft_id="d1"):
    return SimpleNamespace(attempt_id=attempt_id, draft_id=draft_id, platform="facebook", fmt="feed_post",
                           content_hash="e" * 64, source_commit="c" * 40, state=state, meta_id="1_2",
                           container_id=None, permalink=None, error=None, updated_at=1_800_000_000.0)


class TamperingGit(SubprocessGit):
    tamper_readback = False
    pushed = False

    def push(self, commit, branch):
        result = super().push(commit, branch)
        self.pushed = True
        return result

    def entry(self, commit, path):
        found = super().entry(commit, path)
        if self.tamper_readback and self.pushed and found and path.startswith("published/"):
            return TreeEntry(found.mode, found.type, "0" * 40, found.name, found.size)
        return found


class ResultWriterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-results-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = FixtureRepo(self.tmp / "fx")
        self.repo.create_results_branch()
        self.git = TamperingGit(self.tmp / "mirror.git", str(self.repo.remote))
        self.git.ensure_mirror()
        self.writer = ResultWriter(self.git, AuditLog(None, echo=False))

    def test_writes_only_result_path_and_reads_back(self):
        before_main = self.repo.remote_head("main")
        before = self.repo.remote_head("poster-results")
        content = build_result(attempt(), "ledger1")
        commit, blob = self.writer.write("d1", content)
        self.assertEqual(self.repo.remote_head("poster-results"), commit)
        self.assertEqual(self.repo.remote_changed_paths(before, commit), ["published/d1.json"])
        self.assertEqual(self.repo.remote_head("main"), before_main)
        self.assertEqual(json.loads(self.repo.remote_file("poster-results", "published/d1.json"))["state"], "published")
        # Idempotent: same bytes, no new commit.
        self.assertEqual(self.writer.write("d1", content), (commit, blob))

    def test_refuses_to_overwrite_published(self):
        self.writer.write("d1", build_result(attempt(), "l"))
        with self.assertRaises(ResultsError) as ctx:
            self.writer.write("d1", build_result(attempt(state="failed"), "l"))
        self.assertEqual(ctx.exception.code, "refuse_overwrite_published")

    def test_refuses_conflicting_attempt(self):
        self.writer.write("d1", build_result(attempt(state="outcome_unknown"), "l"))
        with self.assertRaises(ResultsError) as ctx:
            self.writer.write("d1", build_result(attempt(attempt_id="a2"), "l"))
        self.assertEqual(ctx.exception.code, "conflicting_result_for_draft")

    def test_failed_result_can_be_superseded_by_new_attempt(self):
        self.writer.write("d1", build_result(attempt(state="failed"), "l"))
        self.writer.write("d1", build_result(attempt(attempt_id="a2"), "l"))

    def test_readback_mismatch_detected(self):
        self.git.tamper_readback = True
        with self.assertRaises(ResultsError) as ctx:
            self.writer.write("d1", build_result(attempt(), "l"))
        self.assertEqual(ctx.exception.code, "readback_blob_mismatch")

    def test_push_is_restricted_to_poster_results(self):
        self.git.fetch()
        head = self.git.head("main")
        commit = self.git.make_commit(head, "drafts/x/meta.json", b"{}", "evil")
        with self.assertRaises(GitError):
            self.git.push(commit, "main")
        self.assertEqual(self.repo.remote_head("main"), head)

    def test_missing_results_branch_is_an_error(self):
        repo = FixtureRepo(self.tmp / "fx2")
        git = SubprocessGit(self.tmp / "mirror2.git", str(repo.remote))
        git.ensure_mirror()
        with self.assertRaises(ResultsError) as ctx:
            ResultWriter(git, AuditLog(None, echo=False)).write("d1", build_result(attempt(), "l"))
        self.assertEqual(ctx.exception.code, "results_branch_missing")

    def test_invalid_draft_id_path(self):
        with self.assertRaises(ResultsError):
            self.writer.write("../main", build_result(attempt(draft_id="../main"), "l"))


class SimulationTest(unittest.TestCase):
    def test_offline_dry_run_simulation_passes(self):
        ok, report = run_simulation()
        failed = [c["check"] for c in report["checks"] if not c["ok"]]
        self.assertTrue(ok, failed)
        self.assertEqual(report["meta_mutating_calls"], 0)


if __name__ == "__main__":
    unittest.main()
