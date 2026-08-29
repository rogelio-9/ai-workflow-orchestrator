"""The demo workflows in demos/ are shipped artifacts, so they get validated.

They are the first thing anyone clicks. A demo that fails validation is
discovered by a stranger, at the worst possible moment, and the failure looks
like the system is broken rather than the fixture.
"""

import json
from pathlib import Path

import pytest

from app.dag_parser import topological_sort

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
def test_a_demo_declares_the_inputs_its_templates_read(path):
    from templating import references

    demo = load(path)
    declared = set(demo.get("input_vars") or {})

    for node in demo["dag_json"]["nodes"]:
        for value in (node.get("config") or {}).values():
            if not isinstance(value, str):
                continue
            for reference in references(value):
                namespace, _, key = reference.partition(".")
                if namespace == "input":
                    # Otherwise the demo seeds fine and fails the moment
                    # somebody runs it, which is worse than not shipping it.
                    assert key in declared, (
                        f"{path.name}: node {node['id']!r} reads "
                        f"{{{{ {reference} }}}} but input_vars has {sorted(declared)}"
                    )


@pytest.mark.parametrize("path", DEMOS, ids=lambda p: p.stem)
def test_a_demo_explains_itself(path):
    demo = load(path)
    assert demo.get("name", "").startswith("demo"), "demos are named so they group in the list"
    # The description is what tells a reader which capability they are looking
    # at; a demo without one is a graph with no argument attached.
    assert len(demo.get("description", "")) > 40
