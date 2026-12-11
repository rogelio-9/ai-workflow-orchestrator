from collections import deque
from typing import Any

from routing import UnroutableStep, topic_for
from router import RouteError, targets as route_targets
from templating import INPUT_NAMESPACE, referenced_steps, references


class InvalidDag(Exception):
    """The graph cannot be executed as written. Distinct exception types rather
    than one message, so callers can map them without string-matching."""


class CycleError(InvalidDag):
    """The execution engine catches this to fail a run fast; a bare ValueError
    would force it to string-match the message."""


class UnknownDependency(InvalidDag):
    """A depends_on names an id that is not a node in this graph."""


class UnrunnableStepType(InvalidDag):
    """A node has a type no worker owns."""


class UnresolvableReference(InvalidDag):
    """A {{ steps.x.y }} template reads from a node that cannot have run yet."""


class InvalidRoute(InvalidDag):
    """A router names a branch that is not reachable from it."""


class InvalidInputs(InvalidDag):
    """The graph's input defaults are not a name -> value object."""


class MissingInputs(Exception):
    """A run would start without a value some step's template reads.

    Not an InvalidDag: the graph is fine, this particular run is not. Caught
    when the run is created, so the caller gets a 400 naming the input instead
    of a run that fails on its first step with the same information buried in
    a trace.
    """


class DuplicateNodeId(InvalidDag):
    """Two nodes share an id."""


def validate(dag_json: dict[str, Any]) -> None:
    """Reject graphs that would fail confusingly further down.

    Both checks guard against silence rather than crashes. A duplicate id is
    swallowed by the dict comprehensions below, so one of the two nodes simply
    disappears from the run with nothing logged. A dangling dependency leaves
    its dependent's in-degree permanently above zero, which the cycle check
    then reports as a cycle -- a true failure with a false explanation.
    """
    nodes = dag_json.get("nodes", [])

    if not isinstance(dag_json.get("inputs", {}), dict):
        raise InvalidInputs("inputs must be an object of name: default value")

    seen: set[str] = set()
    for node in nodes:
        if node["id"] in seen:
            raise DuplicateNodeId(f"duplicate node id {node['id']!r}")
        seen.add(node["id"])

    for node in nodes:
        for dep in node.get("depends_on") or []:
            if dep not in seen:
                raise UnknownDependency(
                    f"node {node['id']!r} depends on {dep!r}, which is not a node "
                    "in this workflow"
                )

    # Refused at write time. A type with no worker routes nowhere, so the
    # workflow would be accepted, run, and hang -- with no error to read,
    # because nothing ever received the message.
    for node in nodes:
        try:
            topic_for(node.get("type"))
        except UnroutableStep as exc:
            raise UnrunnableStepType(f"node {node['id']!r}: {exc}") from None

    _validate_references(nodes)
    _validate_routers(nodes)


def ancestors(nodes: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Every node each node transitively depends on.

    Transitive rather than direct: a template may legitimately read from a
    grandparent, and requiring a direct edge would force workflows to declare
    dependencies they do not actually have.
    """
    direct = {n["id"]: set(n.get("depends_on") or []) for n in nodes}
    resolved: dict[str, set[str]] = {}

    def walk(node_id: str, seen: set[str]) -> set[str]:
        if node_id in resolved:
            return resolved[node_id]
        # Guards against recursing forever on a cycle; the cycle itself is
        # reported by topological_sort, which has a better message for it.
        if node_id in seen:
            return set()
        collected = set()
        for parent in direct.get(node_id, ()):
            collected.add(parent)
            collected |= walk(parent, seen | {node_id})
        resolved[node_id] = collected
        return collected

    for node in nodes:
        walk(node["id"], set())
    return resolved


def _validate_references(nodes: list[dict[str, Any]]) -> None:
    """Every {{ steps.x.y }} must name a node this one runs after.

    Checked at write time because the alternative is discovering it mid-run,
    after earlier steps have already spent tokens. A reference to a node that
    is not an ancestor is the subtle case: it exists, so it looks fine, but
    nothing orders the two and the value is there or not depending on timing.
    """
    known = {n["id"] for n in nodes}
    upstream = ancestors(nodes)

    for node in nodes:
        for value in (node.get("config") or {}).values():
            for target in referenced_steps(value):
                if target not in known:
                    raise UnresolvableReference(
                        f"node {node['id']!r} reads {{{{ steps.{target}... }}}}, "
                        f"but {target!r} is not a node in this workflow"
                    )
                if target not in upstream.get(node["id"], set()):
                    raise UnresolvableReference(
                        f"node {node['id']!r} reads from {target!r}, which it does "
                        f"not depend on; add {target!r} to its depends_on so it is "
                        "guaranteed to have run first"
                    )


def _validate_routers(nodes: list[dict[str, Any]]) -> None:
    """A router's branches must be nodes that depend on it.

    Naming a node elsewhere in the graph looks like it works -- the id exists
    -- but nothing orders the two, so the "chosen" branch may already have run,
    or may never run. Requiring a real edge makes the branch visible on the
    canvas, which is where a reader looks to understand what the router does.
    """
    known = {n["id"] for n in nodes}

    for node in nodes:
        if node.get("type") != "router":
            continue

        config = node.get("config") or {}
        if not config.get("value"):
            raise InvalidRoute(f"router {node['id']!r} has no config.value to route on")

        branches = route_targets(config)
        if not branches:
            raise InvalidRoute(f"router {node['id']!r} has no routes and no default")

        dependents = {
            other["id"]
            for other in nodes
            if node["id"] in (other.get("depends_on") or [])
        }

        for branch in branches:
            if branch not in known:
                raise InvalidRoute(
                    f"router {node['id']!r} routes to {branch!r}, which is not a "
                    "node in this workflow"
                )
            if branch not in dependents:
                raise InvalidRoute(
                    f"router {node['id']!r} routes to {branch!r}, but {branch!r} "
                    f"does not depend on it; add {node['id']!r} to its depends_on"
                )


def topological_sort(dag_json: dict[str, Any]) -> list[str]:
    validate(dag_json)

    nodes = dag_json.get("nodes", [])

    in_degree: dict[str, int] = {n["id"]: len(n.get("depends_on", [])) for n in nodes}
    dependents: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for n in nodes:
        for dep in n.get("depends_on", []):
            dependents[dep].append(n["id"])

    queue = deque(node_id for node_id, deg in in_degree.items() if deg == 0)

    order: list[str] = []
    while queue:
        current = queue.popleft()
        order.append(current)
        for dependent in dependents[current]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                queue.append(dependent)

    # A node still carrying in-degree was never freed, which can only happen
    # if it sits in a dependency cycle.
    if len(order) != len(in_degree):
        raise CycleError("dag contains a cycle; no valid topological ordering exists")

    return order

def ready_steps(dag_json: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in dag_json.get("nodes", []) if not n.get("depends_on")]

def default_inputs(dag_json: dict[str, Any]) -> dict[str, Any]:
    """The graph's own defaults for {{ input.* }}, under its "inputs" key.

    Part of dag_json rather than a column so they are versioned with the graph:
    changing a default is an edit, and a run pins the defaults it started with
    along with everything else.
    """
    return dict(dag_json.get("inputs") or {})


def required_inputs(dag_json: dict[str, Any]) -> set[str]:
    """Every input name some step's config reads, as render_config sees it."""
    required: set[str] = set()
    for node in dag_json.get("nodes", []):
        for value in (node.get("config") or {}).values():
            for reference in references(value):
                namespace, _, key = reference.partition(".")
                if namespace == INPUT_NAMESPACE and key:
                    required.add(key)
    return required


def resolve_inputs(dag_json: dict[str, Any], provided: dict[str, Any] | None) -> dict[str, Any]:
    """Defaults overlaid with what the caller passed; raise if anything is missing.

    The result is what gets stored on the run, so the trace and a retry both
    see the values the run actually used, not just the ones someone typed.
    """
    resolved = default_inputs(dag_json)
    resolved.update(provided or {})
    missing = sorted(required_inputs(dag_json) - set(resolved))
    if missing:
        named = []
        for name in missing:
            named.append(f"{{{{ input.{name} }}}}")
        raise MissingInputs(
            f"this workflow reads {', '.join(named)} but the run provides no "
            "value and the graph has no default"
        )
    return resolved
