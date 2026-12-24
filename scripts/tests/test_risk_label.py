"""`.github/workflows/risk-label.yml`: which runs may cancel which."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "risk-label.yml"


def test_a_description_edit_cancels_no_labelling_run() -> None:
    """The job skips a title or body edit, but its run still joins the concurrency
    group and cancels the push's run there. #2198 and #2243, both deep, lost their only
    labelling run that way and merged without a second model's review. So a run the job
    skips for that reason is in a group of its own."""
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load(WORKFLOW.read_text())
    group = workflow["concurrency"]["group"]
    condition = " ".join(workflow["jobs"]["label"]["if"].split())
    assert (
        "(github.event.action != 'edited' || github.event.changes.base != null)"
        in condition
    )
    assert group == (
        "risk-label-${{ github.event.pull_request.number }}"
        "${{ github.event.action == 'edited' && github.event.changes.base == null"
        " && format('-edit-{0}', github.run_id) || '' }}"
    )
