"""Tool implementations for tool_call steps.

The only tool so far is an HTTP fetch, chosen because it needs no API key and
makes the demo workflows real: fetch a page, then summarise it.

The URL comes from dag_json, which is user input. That makes this the one place
in the system that will happily make a request to wherever it is told, so the
guards below are the substance of the module rather than a precaution around
it.
"""

import ipaddress
import socket
from urllib.parse import urlparse

import httpx

# Text only. A tool_call output is fed to an llm_call, and handing a model a
# few megabytes of binary is a slow way to produce nothing.
ALLOWED_CONTENT_PREFIXES = ("text/", "application/json", "application/xml")

MAX_BYTES = 200_000
DEFAULT_TIMEOUT_SECONDS = 15.0

# Redirects are followed by default, and a redirect to 127.0.0.1 would walk
# straight past a check performed only on the original URL.
MAX_REDIRECTS = 3


class ToolError(Exception):
    """The tool cannot produce a result. Not retryable."""


def _resolved_addresses(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ToolError(f"cannot resolve {hostname!r}: {exc}") from None
    return [ipaddress.ip_address(info[4][0]) for info in infos]


def assert_public_url(url: str) -> None:
    """Refuse anything that could reach inside the network.

    Checked against the *resolved* addresses, not the hostname: a name under
    the caller's control can point at 127.0.0.1 or at the cloud metadata
    endpoint on 169.254.169.254, and a blocklist of literal strings would not
    notice. Every address a name resolves to has to be public, because which
    one gets used is not ours to decide.
    """
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise ToolError(f"unsupported scheme {parsed.scheme!r}; use http or https")

    if not parsed.hostname:
        raise ToolError(f"no host in url {url!r}")

    for address in _resolved_addresses(parsed.hostname):
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            raise ToolError(
                f"{parsed.hostname} resolves to {address}, which is not a public "
                "address; fetching it could reach services inside this network"
            )


def http_fetch(config: dict) -> dict:
    """Fetch a URL and return its body as text."""
    url = config.get("url")
    if not url:
        raise ToolError("tool_call of type http_fetch needs config.url")

    assert_public_url(url)

    timeout = float(config.get("timeout_s", DEFAULT_TIMEOUT_SECONDS))
    limit = int(config.get("max_bytes", MAX_BYTES))

    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
        ) as client:
            with client.stream("GET", url) as response:
                # Re-checked after redirects: httpx has already followed them
                # by this point, so the address that was actually contacted is
                # the one that matters.
                assert_public_url(str(response.url))

                if response.is_error:
                    raise ToolError(f"{url} returned HTTP {response.status_code}")

                content_type = response.headers.get("content-type", "")
                if not content_type.startswith(ALLOWED_CONTENT_PREFIXES):
                    raise ToolError(
                        f"{url} returned {content_type or 'no content-type'}; "
                        "only text responses can be fed to a later step"
                    )

                # Streamed and truncated rather than read whole: content-length
                # is a claim by the server, and honouring it would let a remote
                # host decide how much memory this worker uses.
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) >= limit:
                        body = body[:limit]
                        break

    except httpx.HTTPError as exc:
        raise ToolError(f"fetching {url} failed: {exc}") from None

    text = body.decode("utf-8", errors="replace")
    return {
        "output_json": {
            "url": str(url),
            "content": text,
            "truncated": len(body) >= limit,
        },
        "latency_ms": int(response.elapsed.total_seconds() * 1000)
        if response.elapsed
        else None,
    }


TOOLS = {"http_fetch": http_fetch}


def run_tool(config: dict) -> dict:
    """Dispatch to the named tool."""
    name = config.get("tool", "http_fetch")
    tool = TOOLS.get(name)
    if tool is None:
        raise ToolError(f"unknown tool {name!r}; known tools: {sorted(TOOLS)}")
    return tool(config)
