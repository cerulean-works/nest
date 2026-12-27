"""HTTP requests that follow no redirect, for those that carry credentials."""

from __future__ import annotations

import functools
import urllib.request
from typing import Any


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Makes a redirect an answer like any other status."""

    def http_error_302(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any) -> None:
        return None  # Not handled here, so it is raised as an `HTTPError`.

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


@functools.cache
def opener() -> urllib.request.OpenerDirector:
    """What `urllib.request.urlopen` uses, with the same proxy and TLS settings, but
    without following redirects."""
    return urllib.request.build_opener(_NoRedirect)
