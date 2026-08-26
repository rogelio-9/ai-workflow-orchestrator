"""Template substitution: what resolves, and what refuses to.

The refusals matter more than the substitutions. An unresolved reference that
renders as an empty string produces a prompt that still reads sensibly and an
answer that is confidently wrong, with nothing in the trace to explain it.
"""

import pytest

from templating import (
    TemplateError,
    referenced_steps,
    render,
    render_config,
)

STEPS = {"fetch": {"content": "<html>hello</html>", "url": "https://example.com"}}
INPUTS = {"topic": "kafka", "count": 3}


def test_a_step_output_is_substituted():
    assert render("Summarize: {{ steps.fetch.content }}", INPUTS, STEPS) == (
        "Summarize: <html>hello</html>"
    )


def test_an_input_variable_is_substituted():
    assert render("About {{ input.topic }}", INPUTS, STEPS) == "About kafka"


def test_whitespace_inside_the_braces_is_optional():
    assert render("{{input.topic}}", INPUTS, STEPS) == "kafka"


def test_several_references_in_one_template():
    out = render("{{ input.topic }}: {{ steps.fetch.url }}", INPUTS, STEPS)
    assert out == "kafka: https://example.com"


def test_non_string_values_are_stringified():
    assert render("n={{ input.count }}", INPUTS, STEPS) == "n=3"


def test_a_template_with_no_references_is_unchanged():
    assert render("just a prompt", INPUTS, STEPS) == "just a prompt"


def test_an_unknown_step_is_refused():
    with pytest.raises(TemplateError) as exc:
        render("{{ steps.ghost.content }}", INPUTS, STEPS)
    assert "ghost" in str(exc.value)


def test_a_field_the_step_did_not_produce_is_refused():
    with pytest.raises(TemplateError) as exc:
        render("{{ steps.fetch.summary }}", INPUTS, STEPS)
    # The message lists what the step does have, because the usual cause is a
    # field name guessed rather than looked up.
    assert "content" in str(exc.value)


def test_a_missing_input_variable_is_refused():
    with pytest.raises(TemplateError) as exc:
        render("{{ input.absent }}", INPUTS, STEPS)
    assert "absent" in str(exc.value)


def test_an_unknown_namespace_is_refused():
    # A bare {{ url }} would have to guess which namespace was meant, and
    # guessing wrong shows up only as a bad answer.
    with pytest.raises(TemplateError) as exc:
        render("{{ url }}", INPUTS, STEPS)
    assert "namespace" in str(exc.value)


def test_a_malformed_step_reference_is_refused():
    with pytest.raises(TemplateError):
        render("{{ steps.fetch }}", INPUTS, STEPS)


def test_render_config_substitutes_every_string_value():
    config = render_config(
        {"model": "mock:echo", "prompt_template": "{{ steps.fetch.content }}",
         "url": "{{ input.topic }}", "max_tokens": 512},
        INPUTS,
        STEPS,
    )
    assert config["prompt_template"] == "<html>hello</html>"
    assert config["url"] == "kafka"
    # Non-strings pass through untouched rather than being coerced.
    assert config["max_tokens"] == 512


def test_referenced_steps_finds_the_nodes_a_template_reads():
    assert referenced_steps("{{ steps.a.x }} and {{ steps.b.y }} and {{ input.z }}") == {
        "a",
        "b",
    }


def test_referenced_steps_is_empty_for_a_plain_string():
    assert referenced_steps("no references here") == set()
