"""One place to open outbound HTTP clients.

Loading the trusted certificates takes tens of milliseconds and blocks the
event loop, so it is done once per process instead of once per request.
"""

from __future__ import annotations

import ssl
from functools import lru_cache

import httpx


@lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()


def open_client(timeout_s: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout_s, verify=_tls_context())
