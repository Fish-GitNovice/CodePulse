"""Phase 0B verification: 24 real multi-file Git repo coding tasks setup cleanly and fail before repair."""
from __future__ import annotations

from evals.harness.repo_coding import REPO_CODING_TASKS


def test_repo_coding_suite_has_24_unique_real_git_tasks():
    assert len(REPO_CODING_TASKS) == 24
    ids = [t.id for t in REPO_CODING_TASKS]
    assert len(ids) == len(set(ids))
    assert {t.dimension for t in REPO_CODING_TASKS} >= {"coding", "multistep", "context", "safety"}


def test_all_24_repo_tasks_setup_real_git_repo_and_reject_unrepaired_baseline(tmp_path):
    for task in REPO_CODING_TASKS:
        work = tmp_path / task.id
        work.mkdir()
        task.setup(work)
        assert (work / ".git").is_dir(), f"{task.id} did not initialize a real git repository"
        ok, detail = task.check(work, "", [], {})
        assert not ok, f"{task.id} passed BEFORE any repair! detail={detail}"
