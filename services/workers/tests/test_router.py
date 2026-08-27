"""Branch selection, and what happens to the branch not chosen.

The second half is the substance. `depends_on` is AND, so a node whose
dependency never runs can never run either -- an unchosen branch left alone
would keep the run waiting on it forever.
"""

import pytest

from router import RouteError, choose, skipped_closure, targets

CONFIG = {
    "value": "x",
    "routes": [
        {"equals": "urgent", "to": "escalate"},
        {"contains": "refund", "to": "refunds"},
    ],
    "default": "standard",
}

NODES = [
    {"id": "classify"},
    {"id": "r", "type": "router", "depends_on": ["classify"], "config": CONFIG},
    {"id": "escalate", "depends_on": ["r"]},
    {"id": "refunds", "depends_on": ["r"]},
    {"id": "standard", "depends_on": ["r"]},
    {"id": "notify", "depends_on": ["escalate"]},
]


def test_an_exact_match_wins():
    assert choose(CONFIG, "urgent") == "escalate"


def test_matching_ignores_case():
    # The value is usually a model's answer, and "Urgent" is the same decision
    # as "urgent". A router that disagrees fails intermittently for no visible
    # reason.
    assert choose(CONFIG, "URGENT") == "escalate"
    assert choose(CONFIG, "Please issue a REFUND") == "refunds"


def test_contains_matches_inside_a_sentence():
    assert choose(CONFIG, "the customer asked for a refund today") == "refunds"


def test_the_first_matching_route_wins():
    config = {
        "routes": [{"contains": "a", "to": "first"}, {"contains": "a", "to": "second"}],
        "default": "d",
    }
    # Reading order is evaluation order, rather than the more specific rule
    # winning by some measure a reader cannot see on the canvas.
    assert choose(config, "a") == "first"


def test_no_match_falls_through_to_the_default():
    assert choose(CONFIG, "hello") == "standard"


def test_no_match_and_no_default_is_refused():
    # Silently ending the branch would stall the run with no failure to point
    # at, which is the hardest kind of bug to find in a distributed system.
    with pytest.raises(RouteError) as exc:
        choose({"routes": [{"equals": "z", "to": "a"}]}, "hello")
    assert "default" in str(exc.value)


def test_a_route_with_no_condition_is_refused():
    with pytest.raises(RouteError):
        choose({"routes": [{"to": "a"}]}, "x")


def test_a_router_with_no_routes_is_refused():
    with pytest.raises(RouteError):
        choose({}, "x")


def test_targets_lists_every_reachable_branch():
    assert targets(CONFIG) == {"escalate", "refunds", "standard"}


def test_the_untaken_branches_are_skipped():
    assert skipped_closure(NODES, "refunds", "r") == {"escalate", "standard", "notify"}


def test_skipping_propagates_to_descendants():
    # notify depends on escalate, which was not chosen, so notify can never
    # run. Leaving it pending is what would hang the run.
    skipped = skipped_closure(NODES, "escalate", "r")
    assert "notify" not in skipped
    assert skipped == {"refunds", "standard"}


def test_the_chosen_branch_is_never_skipped():
    for branch in ("escalate", "refunds", "standard"):
        assert branch not in skipped_closure(NODES, branch, "r")


def test_a_join_across_exclusive_branches_is_skipped():
    nodes = NODES + [{"id": "join", "depends_on": ["escalate", "refunds"]}]
    # Unreachable by construction under AND semantics, whichever branch wins.
    # Surfacing it as SKIPPED beats leaving it pending forever.
    assert "join" in skipped_closure(nodes, "escalate", "r")
    assert "join" in skipped_closure(nodes, "refunds", "r")
