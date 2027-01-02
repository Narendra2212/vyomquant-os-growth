"""Fetch one public page. Hosts must be on AGENT_WEB_ALLOWED_HOSTS.

The address is resolved once, checked, and connected to by number, so a name that later resolves to
an internal address gains nothing. Redirects are followed by hand and checked the same way.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
import urllib.parse
from html.parser import HTMLParser

from ..schemas import obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from .common import now

MAX_BYTES = 1_000_000


def allowed_hosts() -> set[str]:
    return {h.strip().lower() for h in os.getenv("AGENT_WEB_ALLOWED_HOSTS", "").split(",")
            if h.strip()}


def _address(host: str) -> str:
    try:
        found = {item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except OSError:
        raise ToolFailure("unreachable", "That host does not resolve.") from None
    for address in found:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise ToolFailure("not_allowed", "That host is not a public address.")
    return sorted(found)[0]


def check(url: str) -> tuple[str, str]:
    """(host, path) of an acceptable URL."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = 0
    if parts.scheme != "https" or parts.username or parts.password or port not in (None, 443):
        raise ToolFailure("not_allowed", "Only plain https addresses can be read.")
    if host not in allowed_hosts():
        raise ToolFailure("not_allowed", "That host is not on the allowed list.")
    return host, (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


class _Pinned(http.client.HTTPSConnection):
    def __init__(self, host: str, address: str):
        super().__init__(host, timeout=15, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._address, 443), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def _get(url: str) -> tuple[int, str, str, bytes]:
    host, path = check(url)
    connection = _Pinned(host, _address(host))
    try:
        connection.request("GET", path, headers={"User-Agent": "growth-os-agent",
                                                 "Accept": "text/html,text/plain"})
        reply = connection.getresponse()
        return (reply.status, reply.headers.get("Location", ""),
                reply.headers.get("Content-Type", ""), reply.read(MAX_BYTES + 1))
    except (OSError, http.client.HTTPException):
        raise ToolFailure("unreachable", "That page could not be read.") from None
    finally:
        connection.close()


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        self.hidden += tag in ("script", "style", "noscript", "template")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _fetch(ctx: Context, args: dict) -> dict:
    url = args["url"]
    for _ in range(4):
        status, location, kind, data = _get(url)
        if 300 <= status < 400 and location:
            url = urllib.parse.urljoin(url, location)
            continue
        break
    if status != 200:
        raise ToolFailure("rejected", f"The page returned HTTP {status}.")
    if not kind.startswith(("text/html", "text/plain")):
        raise ToolFailure("rejected", "That address is not a text page.")
    if len(data) > MAX_BYTES:
        raise ToolFailure("too_large", "The page is too large.")
    text = data.decode("utf-8", "replace")
    if kind.startswith("text/html"):
        parser = _Text()
        parser.feed(text)
        text = re.sub(r"\s*\n\s*", "\n", re.sub(r"[ \t]+", " ", "".join(parser.parts)))
    return {"url": url, "fetched_at": now(), "text": text.strip()[:11_000]}


register(Tool("web.fetch_page", "Read the text of one public page from an allowed site.",
              obj(("url",), url=s(max=1000, min=10)),
              {"url": "string", "fetched_at": "string", "text": "string"}, _fetch, "data",
              external=True, untrusted=True, data_class="public", per_hour=60,
              requires=("AGENT_WEB_ALLOWED_HOSTS",), timeout_seconds=60))
