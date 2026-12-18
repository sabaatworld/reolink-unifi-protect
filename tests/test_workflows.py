"""Publishing must be gated on the lint/test and container checks.

The image workflow calls ci.yml and container-check.yml as reusable
workflows, and its build (publish) job needs both — so no image is
pushed from a commit whose tests or container checks failed.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(relative):
    return (ROOT / relative).read_text()


def test_ci_and_container_check_are_reusable():
    assert "workflow_call:" in read(".github/workflows/ci.yml")
    assert "workflow_call:" in read(".github/workflows/container-check.yml")


def test_image_workflow_gates_publishing_on_both_checks():
    text = read(".github/workflows/image.yml")
    assert "uses: ./.github/workflows/ci.yml" in text
    assert "uses: ./.github/workflows/container-check.yml" in text
    assert re.search(r"needs:\s*\[ci,\s*container-check\]", text)
