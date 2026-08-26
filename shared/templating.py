"""{{ }} substitution for step configuration.

A workflow is only a workflow if a step can use what an earlier step produced.
Until now every prompt was static, so a "fetch then summarise" graph ran both
steps successfully and summarised nothing -- the fetched page was recorded in
step_results and never reached the model.

Two namespaces, deliberately explicit:

    {{ input.url }}          the run's input_vars
    {{ steps.fetch.content }} an upstream step's output_json

Naming the namespace means a step's own reference says where the value comes
from. A bare {{ url }} would silently resolve against whichever namespace
happened to contain it, and the ambiguity only shows up as a wrong answer.
"""

import re

# Whitespace optional, dots between segments. Deliberately not a general
# expression language: anything that needs logic belongs in a router node,
# where it is visible on the canvas rather than buried in a prompt.
PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_.\-]+)\s*\}\}")

INPUT_NAMESPACE = "input"
STEPS_NAMESPACE = "steps"


class TemplateError(Exception):
    """A reference cannot be resolved. Never substituted silently.

    An unresolved reference rendered as an empty string produces a prompt that
    still looks reasonable and an answer that is confidently wrong, with
    nothing in the trace to explain it. Failing is the only version of this a
    user can debug.
    """


def references(template: str) -> list[str]:
    """Every {{ ... }} reference in a template, in order of appearance."""
    if not isinstance(template, str):
        return []
    return PATTERN.findall(template)


def referenced_steps(template: str) -> set[str]:
    """The node_ids a template reads from."""
    found = set()
    for reference in references(template):
        parts = reference.split(".")
        if len(parts) >= 2 and parts[0] == STEPS_NAMESPACE:
            found.add(parts[1])
    return found


def _lookup(reference: str, inputs: dict, steps: dict) -> str:
    parts = reference.split(".")
    namespace = parts[0]

    if namespace == INPUT_NAMESPACE:
        if len(parts) != 2:
            raise TemplateError(
                f"{{{{ {reference} }}}}: input references take one key, "
                "like {{ input.url }}"
            )
        key = parts[1]
        if key not in inputs:
            raise TemplateError(
                f"{{{{ {reference} }}}}: this run has no input variable {key!r}"
            )
        return inputs[key]

    if namespace == STEPS_NAMESPACE:
        if len(parts) != 3:
            raise TemplateError(
                f"{{{{ {reference} }}}}: step references take a node and a field, "
                "like {{ steps.fetch.content }}"
            )
        _, node_id, field = parts
        if node_id not in steps:
            raise TemplateError(
                f"{{{{ {reference} }}}}: no completed step {node_id!r} in this run"
            )
        output = steps[node_id] or {}
        if field not in output:
            raise TemplateError(
                f"{{{{ {reference} }}}}: step {node_id!r} produced no field {field!r} "
                f"(it has: {sorted(output)})"
            )
        return output[field]

    raise TemplateError(
        f"{{{{ {reference} }}}}: unknown namespace {namespace!r}; "
        f"use {INPUT_NAMESPACE}. or {STEPS_NAMESPACE}."
    )


def _stringify(value) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def render(template: str, inputs: dict | None = None, steps: dict | None = None) -> str:
    """Substitute every reference, or raise."""
    if not isinstance(template, str):
        return template

    inputs = inputs or {}
    steps = steps or {}

    def replace(match: re.Match) -> str:
        return _stringify(_lookup(match.group(1), inputs, steps))

    return PATTERN.sub(replace, template)


def render_config(config: dict, inputs: dict | None = None, steps: dict | None = None) -> dict:
    """Render every string value in a step's config.

    Applies to the whole config rather than just the prompt: a tool_call's url
    is the other obvious thing a workflow wants to build from a variable.
    """
    return {
        key: render(value, inputs, steps) if isinstance(value, str) else value
        for key, value in config.items()
    }
