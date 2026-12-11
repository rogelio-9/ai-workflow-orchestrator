"""The demo workflows in demos/ are shipped artifacts, so they get validated.

They are the first thing anyone clicks. A demo that fails validation is
discovered by a stranger, at the worst possible moment, and the failure looks
like the system is broken rather than the fixture.
"""

import json
from pathlib import Path

import pytest

from app.dag_parser import resolve_inputs, topological_sort

DEMOS = sorted((Path(__file__).resolve().parents[3] / "demos").glob("*.json"))


def load(path: Path) -> dict:
    demo = json.loads(path.read_text())
    # The seeder substitutes the model; validation does not care which, but
    # leaving the placeholder in would make the config unrealistic.
    return json.loads(json.dumps(demo).replace("$MODEL", "mock:echo"))


def test_there_are_demos_to_validate():
    # Guards the glob: an empty list would make every test below vacuously
    # pass, which is the usual way a suite like this stops meaning anything.
    assert DEMOS, "no demo workflows found in demos/"


@pytest.mark.parametrize("path", DEMOS, ids=lambda p: p.stem)
def test_a_demo_is_a_valid_dag(path):
    demo = load(path)
    # Same validation the API applies: cycles, dangling dependencies, unowned
    # step types, template references and router branches.
    order = topological_sort(demo["dag_json"])
    assert len(order) == len(demo["dag_json"]["nodes"])


@pytest.mark.parametrize("path", DEMOS, ids=lambda p: p.stem)
def test_a_demo_runs_with_no_inputs_passed(path):
    # The Run button sends no input_vars. This test used to check a top-level
    # "input_vars" key in the demo file, which the seeder never sent anywhere:
    # every demo passed it, seeded fine, and failed on its first step when
    # somebody pressed Run. The defaults now live in the graph, and this asks
    # the same question the orchestrator does when a run is created.
    demo = load(path)
    resolve_inputs(demo["dag_json"], None)


@pytest.mark.parametrize("path", DEMOS, ids=lambda p: p.stem)
def test_a_demo_explains_itself(path):
    demo = load(path)
    assert demo.get("name", "").startswith("demo"), "demos are named so they group in the list"
    # The description is what tells a reader which capability they are looking
    # at; a demo without one is a graph with no argument attached.
    assert len(demo.get("description", "")) > 40
