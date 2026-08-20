"""Evidence directory naming.

The name of a directory is the only part of the evidence a reviewer reads before
deciding whether to open it, so it has to say what the run demonstrated. Nothing here
needs a browser: the rename is pure filesystem work.
"""

from __future__ import annotations

import json

from capability.evidence.naming import STATUS_SLUG, finalise_run_dir, slugify, sweep


def make_run(root, name: str, status: str | None = "success") -> object:
    run = root / name
    run.mkdir(parents=True)
    (run / "run.jsonl").write_text("{}\n", encoding="utf-8")
    if status is not None:
        (run / "result.json").write_text(
            json.dumps({"status": status, "evidence_dir": str(run)}), encoding="utf-8"
        )
    return run


def test_a_slug_drops_the_parts_that_were_not_given():
    assert slugify("replay", None, "abc") == "replay-abc"
    assert slugify("replay", "", "abc") == "replay-abc"
    assert slugify("replay", "fault: slow load", "abc") == "replay-fault-slow-load-abc"


def test_a_sweep_names_a_run_that_could_not_name_itself(tmp_path):
    make_run(tmp_path, "replay-20260101T000000-aaaaaa", status="business_outcome")

    assert sweep(tmp_path) == {
        "replay-20260101T000000-aaaaaa": "replay-business-outcome-20260101T000000-aaaaaa"
    }
    assert (tmp_path / "replay-business-outcome-20260101T000000-aaaaaa").is_dir()


def test_a_sweep_keeps_the_label_the_run_was_created_with(tmp_path):
    """The label cannot be reconstructed later, so it has to survive the rename."""
    make_run(tmp_path, "replay-fault-slow_load-20260101T000000-bbbbbb", status="failed")

    sweep(tmp_path)

    assert (tmp_path / "replay-hard-failure-fault-slow_load-20260101T000000-bbbbbb").is_dir()


def test_a_sweep_leaves_an_already_named_run_alone(tmp_path):
    """Otherwise a second sweep would stack a second copy of the status on the name."""
    named = make_run(tmp_path, "replay-success-20260101T000000-cccccc", status="success")

    assert sweep(tmp_path) == {}
    assert named.is_dir()


def test_the_sweep_and_the_engine_agree_on_the_word_for_a_failure():
    """Two vocabularies for one status is how you end up with `replay-failed-hard-failure-`."""
    assert STATUS_SLUG["failed"] == "hard-failure"
    assert set(STATUS_SLUG) == {"success", "business_outcome", "failed", "escalated"}


def test_a_run_with_no_result_is_not_touched(tmp_path):
    """A directory with no result.json is a crashed run. Guessing its status would lie."""
    orphan = make_run(tmp_path, "replay-20260101T000000-dddddd", status=None)

    assert sweep(tmp_path) == {}
    assert orphan.is_dir()


def test_the_evidence_paths_inside_a_swept_run_follow_it(tmp_path):
    make_run(tmp_path, "replay-20260101T000000-eeeeee", status="escalated")

    sweep(tmp_path)

    landed = tmp_path / "replay-escalated-20260101T000000-eeeeee"
    recorded = json.loads((landed / "result.json").read_text(encoding="utf-8"))["evidence_dir"]
    assert recorded.endswith("replay-escalated-20260101T000000-eeeeee")


def test_a_rename_onto_an_existing_directory_is_declined(tmp_path):
    """Losing a name is cosmetic. Merging two runs' evidence is not."""
    run = make_run(tmp_path, "replay-20260101T000000-ffffff")
    occupied = tmp_path / "replay-success-20260101T000000-ffffff"
    occupied.mkdir()

    assert finalise_run_dir(run, occupied) == run
    assert (run / "run.jsonl").exists()
