"""Conditional branching for router nodes.

A router reads one value and names one downstream node to continue with. The
value comes from the same {{ }} context every other step uses, so a router
condition is written the same way a prompt is.

The awkward part is not choosing a branch, it is the branch not chosen. Under
`depends_on` AND-semantics a node whose dependency never runs can never run
either, so an unchosen branch would leave the run waiting on it forever. Those
nodes are marked SKIPPED and treated as done -- see skipped_closure.
"""


class RouteError(Exception):
    """The router cannot decide. Not retryable: the config is wrong, and it
    will be equally wrong on a second attempt."""


def _matches(rule: dict, value: str) -> bool:
    # Case-insensitive on purpose. The value is usually a model's answer, and
    # "Urgent" and "urgent" are the same decision -- a router that disagrees
    # with that is a router that fails intermittently for no visible reason.
    haystack = value.casefold()

    if "equals" in rule:
        return haystack == str(rule["equals"]).casefold()
    if "contains" in rule:
        return str(rule["contains"]).casefold() in haystack

    raise RouteError(
        f"route {rule!r} has no condition; use 'equals' or 'contains'"
    )


def choose(config: dict, value: str) -> str:
    """The node_id this router continues to.

    First match wins, so overlapping rules are resolved by the order they are
    written rather than by which is more specific -- the reading order on the
    canvas is the evaluation order.
    """
    routes = config.get("routes") or []
    if not routes:
        raise RouteError("router has no routes")

    for rule in routes:
        target = rule.get("to")
        if not target:
            raise RouteError(f"route {rule!r} has no 'to'")
        if _matches(rule, value):
            return target

    default = config.get("default")
    if not default:
        # Refused rather than silently ending the branch. A router with no
        # default that matches nothing would stall the run with no failure to
        # point at.
        raise RouteError(
            f"no route matched {value!r} and this router has no 'default'"
        )
    return default


def targets(config: dict) -> set[str]:
    """Every node this router could continue to."""
    found = {rule["to"] for rule in (config.get("routes") or []) if rule.get("to")}
    if config.get("default"):
        found.add(config["default"])
    return found


def skipped_closure(nodes: list[dict], chosen: str, router_id: str) -> set[str]:
    """Nodes that can no longer run because the router went elsewhere.

    Starts from the router's untaken targets and propagates: `depends_on` is
    AND, so anything depending on a skipped node is itself unreachable. That
    includes a join fed by two exclusive branches, which is unreachable by
    construction and is better surfaced as SKIPPED than left pending forever.
    """
    by_id = {node["id"]: node for node in nodes}
    router = by_id.get(router_id, {})

    skipped = {
        target
        for target in targets(router.get("config") or {})
        if target != chosen and target in by_id
    }

    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node["id"] in skipped or node["id"] == chosen:
                continue
            dependencies = set(node.get("depends_on") or [])
            if dependencies & skipped:
                skipped.add(node["id"])
                changed = True

    return skipped
