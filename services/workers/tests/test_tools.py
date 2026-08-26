"""The HTTP fetch tool, and mostly what it refuses to fetch.

The URL comes from dag_json, which is user input, so this is the one component
that will make a request wherever it is told. Every test below describes a way
that could be turned into a request to something inside the network.
"""

import pytest

from tools import ToolError, assert_public_url, run_tool


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/health",
        "http://localhost:5432",
        "http://0.0.0.0",
        "http://[::1]/",
    ],
)
def test_loopback_is_refused(url):
    # Every other service in this stack is reachable on loopback from inside
    # the container.
    with pytest.raises(ToolError):
        assert_public_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
    ],
)
def test_private_ranges_are_refused(url):
    with pytest.raises(ToolError):
        assert_public_url(url)


def test_the_cloud_metadata_address_is_refused():
    # 169.254.169.254 serves instance credentials on every major cloud, which
    # makes it the single highest-value target for this class of bug.
    with pytest.raises(ToolError) as exc:
        assert_public_url("http://169.254.169.254/latest/meta-data/")
    assert "169.254.169.254" in str(exc.value)


def test_a_hostname_resolving_to_loopback_is_refused():
    # The check is on the resolved address, not the string. A blocklist of
    # literal hosts would pass this straight through.
    with pytest.raises(ToolError):
        assert_public_url("http://localtest.me/")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://x/", "ftp://x/"])
def test_non_http_schemes_are_refused(url):
    with pytest.raises(ToolError):
        assert_public_url(url)


def test_a_public_address_is_allowed():
    # The control: if this raised, every test above would pass for the wrong
    # reason and the tool would be blocking everything.
    assert_public_url("http://example.com/")


def test_a_url_with_no_host_is_refused():
    with pytest.raises(ToolError):
        assert_public_url("http:///nohost")


def test_a_missing_url_is_refused_before_any_request():
    with pytest.raises(ToolError) as exc:
        run_tool({})
    assert "config.url" in str(exc.value)


def test_an_unknown_tool_name_is_refused():
    with pytest.raises(ToolError) as exc:
        run_tool({"tool": "rm_rf", "url": "http://example.com"})
    assert "rm_rf" in str(exc.value)
