import pytest

from app.dag_parser import CycleError, topological_sort


def assert_valid_order(dag: dict, order: list[str]) -> None:
    """A topological order is correct if every node appears after all of its
    dependencies. Asserting this invariant, rather than an exact sequence,
    keeps branching/parallel tests from breaking when tie-break order changes."""
    position = {node_id: i for i, node_id in enumerate(order)}
    for node in dag["nodes"]:
        for dep in node.get("depends_on", []):
            assert position[dep] < position[node["id"]]


def test_linear_dag():
    dag = {
        "nodes": [
            {"id": "a", "depends_on": []},
            {"id": "b", "depends_on": ["a"]},
            {"id": "c", "depends_on": ["b"]},
        ]
    }
    assert topological_sort(dag) == ["a", "b", "c"]


def test_branching_dag():
    dag = {
        "nodes": [
            {"id": "a", "depends_on": []},
            {"id": "b", "depends_on": ["a"]},
            {"id": "c", "depends_on": ["a"]},
            {"id": "d", "depends_on": ["b", "c"]},
        ]
    }
    order = topological_sort(dag)
    assert_valid_order(dag, order)
    assert set(order) == {"a", "b", "c", "d"}


def test_parallel_dag():
    dag = {
        "nodes": [
            {"id": "a", "depends_on": []},
            {"id": "b", "depends_on": ["a"]},
            {"id": "c", "depends_on": []},
            {"id": "d", "depends_on": ["c"]},
        ]
    }
    order = topological_sort(dag)
    assert_valid_order(dag, order)
    assert set(order) == {"a", "b", "c", "d"}


def test_cycle_raises():
    dag = {
        "nodes": [
            {"id": "x", "depends_on": ["y"]},
            {"id": "y", "depends_on": ["x"]},
        ]
    }
    with pytest.raises(CycleError):
        topological_sort(dag)

def test_a_dependency_on_an_unknown_node_is_rejected():
    from app.dag_parser import UnknownDependency

    with pytest.raises(UnknownDependency) as exc:
        topological_sort({"nodes": [{"id": "a", "depends_on": ["ghost"]}]})
    # Without the explicit check this surfaced as a cycle error: the dangling
    # dependency keeps the in-degree above zero forever, so the cycle branch
    # fires with a true failure and a false explanation.
    assert "ghost" in str(exc.value)


def test_duplicate_node_ids_are_rejected():
    from app.dag_parser import DuplicateNodeId

    # The dict comprehensions collapse duplicates silently, so one of the two
    # nodes would simply never run and nothing would say so.
    with pytest.raises(DuplicateNodeId):
        topological_sort({"nodes": [{"id": "a"}, {"id": "a"}]})


def test_a_valid_graph_still_sorts():
    order = topological_sort(
        {"nodes": [{"id": "b", "depends_on": ["a"]}, {"id": "a"}]}
    )
    assert order == ["a", "b"]


def test_a_step_type_no_worker_owns_is_rejected():
    from app.dag_parser import UnrunnableStepType

    # Routed nowhere, so the workflow would be accepted, run, and hang with no
    # error anywhere -- the message was never delivered to anything.
    #
    # 'transform' rather than 'router': router became a real step type when the
    # router worker landed, which is exactly why this test names a type nothing
    # owns rather than whichever one happened to be unimplemented.
    with pytest.raises(UnrunnableStepType) as exc:
        topological_sort({"nodes": [{"id": "a", "type": "transform"}]})
    assert "transform" in str(exc.value)


def test_the_step_types_that_do_have_workers_are_accepted():
    order = topological_sort(
        {
            "nodes": [
                {"id": "fetch", "type": "tool_call"},
                {"id": "sum", "type": "llm_call", "depends_on": ["fetch"]},
                {"id": "implicit"},
            ]
        }
    )
    assert set(order) == {"fetch", "sum", "implicit"}


def test_a_template_referencing_an_unknown_node_is_rejected():
    from app.dag_parser import UnresolvableReference

    with pytest.raises(UnresolvableReference) as exc:
        topological_sort(
            {
                "nodes": [
                    {"id": "a", "config": {"prompt_template": "{{ steps.ghost.content }}"}}
                ]
            }
        )
    assert "ghost" in str(exc.value)


def test_reading_from_a_node_that_is_not_an_ancestor_is_rejected():
    from app.dag_parser import UnresolvableReference

    # b and c run in parallel. b's value is there or not depending on timing,
    # which is the kind of bug that passes locally and fails under load.
    with pytest.raises(UnresolvableReference) as exc:
        topological_sort(
            {
                "nodes": [
                    {"id": "a"},
                    {"id": "b", "depends_on": ["a"]},
                    {
                        "id": "c",
                        "depends_on": ["a"],
                        "config": {"prompt_template": "{{ steps.b.completion }}"},
                    },
                ]
            }
        )
    assert "depends_on" in str(exc.value)


def test_reading_from_a_grandparent_is_allowed():
    # Transitive, not direct: requiring a direct edge would force workflows to
    # declare dependencies they do not have just to read a value.
    order = topological_sort(
        {
            "nodes": [
                {"id": "a", "config": {"prompt_template": "start"}},
                {"id": "b", "depends_on": ["a"]},
                {
                    "id": "c",
                    "depends_on": ["b"],
                    "config": {"prompt_template": "{{ steps.a.completion }}"},
                },
            ]
        }
    )
    assert order.index("a") < order.index("c")


def test_reading_a_run_input_needs_no_dependency():
    order = topological_sort(
        {"nodes": [{"id": "a", "config": {"prompt_template": "{{ input.url }}"}}]}
    )
    assert order == ["a"]


ROUTER_DAG = {
    "nodes": [
        {"id": "classify", "config": {"model": "mock:echo"}},
        {
            "id": "r",
            "type": "router",
            "depends_on": ["classify"],
            "config": {
                "value": "{{ steps.classify.completion }}",
                "routes": [{"equals": "yes", "to": "a"}],
                "default": "b",
            },
        },
        {"id": "a", "depends_on": ["r"], "config": {"model": "mock:echo"}},
        {"id": "b", "depends_on": ["r"], "config": {"model": "mock:echo"}},
    ]
}


def test_a_valid_router_graph_is_accepted():
    order = topological_sort(ROUTER_DAG)
    assert order.index("r") < order.index("a")


def test_a_router_branching_to_a_node_that_does_not_depend_on_it_is_rejected():
    from app.dag_parser import InvalidRoute

    dag = {"nodes": [dict(n) for n in ROUTER_DAG["nodes"]]}
    # 'a' keeps existing, so the id resolves -- but nothing orders it after the
    # router, so the "chosen" branch may already have run or may never run.
    dag["nodes"][2] = {"id": "a", "config": {"model": "mock:echo"}}
    with pytest.raises(InvalidRoute) as exc:
        topological_sort(dag)
    assert "depends_on" in str(exc.value)


def test_a_router_with_no_value_is_rejected():
    from app.dag_parser import InvalidRoute

    with pytest.raises(InvalidRoute):
        topological_sort(
            {"nodes": [{"id": "r", "type": "router", "config": {"default": "x"}}]}
        )


def test_a_router_with_no_branches_is_rejected():
    from app.dag_parser import InvalidRoute

    with pytest.raises(InvalidRoute):
        topological_sort(
            {"nodes": [{"id": "r", "type": "router", "config": {"value": "x"}}]}
        )
