"""
osprey.fetch — A deliberately unhurried HTTP client.
====================================================

Purpose
-------
Retrieves pages on behalf of source adapters while keeping the imposed load on
any single host negligible and the client's identity honest.

Design
------
Four disciplines, each of which exists for a reason beyond etiquette:

  1. **robots.txt is consulted and obeyed**, per host, cached for the process
     lifetime.  Where a host disallows a path, the fetch simply does not occur.

  2. **Per-host rate limiting** with a configurable minimum interval, defaulting
     to one request every four seconds.  Osprey is answering "is this a good
     price this week", not racing anyone to a limited drop; there is no
     latency argument for going faster, and every reason not to.

  3. **Conditional GET** using stored ETag / Last-Modified validators (RFC 9110
     §13).  A page that has not changed costs a 304 and no body, and is read
     from the copy kept at the last full fetch.  Over a
     watchlist swept daily for a year this is the difference between a rounding
     error of traffic and a nuisance.

  4. **Honest identification.**  The User-Agent names the tool and carries a
     contact URL.  Cloaking the client to evade bot detection would be both
     technically fragile and the precise conduct that turns a defensible
     retrieval into an indefensible one.

On the legal posture: under *hiQ Labs v. LinkedIn* (9th Cir. 2022), reaffirmed
in light of *Van Buren v. United States* (2021), the CFAA's "without
authorization" clause does not reach retrieval of data from a publicly
accessible website — the "gates-up-or-down" inquiry finds no gate to lower on an
open page.  That holding was expressly confined to the CFAA and left open
trespass to chattels, breach of contract, copyright and misappropriation
theories.  Trespass to chattels in particular turns on impairment of the
server's function, which is exactly the quantity the four disciplines above
drive toward zero.  This is engineering in service of a legal position, not
politeness for its own sake.

Transport is injected rather than imported, so the entire package is testable
with no network at all.

Sources
-------
RFC 9110 §13, Conditional Requests: https://www.rfc-editor.org/rfc/rfc9110#name-conditional-requests
robots exclusion protocol, RFC 9309: https://www.rfc-editor.org/rfc/rfc9309
hiQ Labs, Inc. v. LinkedIn Corp., 31 F.4th 1180 (9th Cir. 2022)
Van Buren v. United States, 593 U.S. 374 (2021)
"""

from __future__ import annotations

import gzip
import time
import urllib.error
import urllib.request
import urllib.robotparser
from dataclasses import dataclass
from typing import Callable, Protocol
from urllib.parse import urlparse

from . import __version__

USER_AGENT = (
    f"Osprey/{__version__} (Griswold & Hamilton acquisition watch; "
    "+https://github.com/pestamichael-max/osprey) Python-urllib"
)

DEFAULT_INTERVAL_S = 4.0
DEFAULT_TIMEOUT_S = 20.0
MAX_BODY_BYTES = 8 * 1024 * 1024  # a product page exceeding 8 MiB is a trap


@dataclass(frozen=True, slots=True)
class Response:
    """
    Outcome of a single retrieval attempt.

    Attributes
    ----------
    url:
        The URL requested (not the post-redirect URL; adapters that care read
        it from the payload's canonical link).
    status:
        HTTP status, or 0 when the request never left the client (robots
        disallow, transport error).
    body:
        Decoded text; on 304, the copy kept from the last full fetch.  Empty on
        failure, or on a 304 for which no copy is held.
    etag, last_modified:
        Validators returned by the origin, to be persisted for the next sweep.
    from_cache:
        True when the origin answered 304 Not Modified.
    error:
        Human-readable failure description, or None.
    """

    url: str
    status: int
    body: str = ""
    etag: str | None = None
    last_modified: str | None = None
    from_cache: bool = False
    error: str | None = None

    def ok(self) -> bool:
        """True when a usable body was returned."""
        return 200 <= self.status < 300 and bool(self.body)


class Transport(Protocol):
    """
    Minimal transport contract, so tests may substitute a fixture reader.

    Implementations receive a URL and a header mapping and must return a tuple
    of (status, headers, body_bytes).  Raising is permitted; the Fetcher
    converts exceptions into an errored Response.
    """

    def __call__(
        self, url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        ...


def urllib_transport(
    url: str, headers: dict[str, str], timeout: float
) -> tuple[int, dict[str, str], bytes]:
    """
    Default transport: a single urllib request with gzip support.

    Parameters
    ----------
    url, headers, timeout:
        As per the Transport protocol.

    Returns
    -------
    tuple[int, dict[str, str], bytes]
        Status, response headers (keys lowercased), and the body, truncated at
        MAX_BODY_BYTES.

    Notes
    -----
    A 304 is not an error condition and must not raise, so HTTPError is caught
    and its status returned intact — urllib treats every non-2xx as exceptional,
    which is the wrong model for conditional requests.
    """
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BODY_BYTES)
            head = {k.lower(): v for k, v in response.headers.items()}
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_BODY_BYTES) if exc.fp else b""
        head = {k.lower(): v for k, v in (exc.headers or {}).items()}
        status = exc.code

    if head.get("content-encoding", "").lower() == "gzip" and raw:
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            pass
    return status, head, raw


class Fetcher:
    """
    Rate-limited, robots-respecting, conditionally-caching page retriever.

    Parameters
    ----------
    store:
        An osprey.store.Store used to read and write cache validators.  May be
        None, in which case conditional GET is disabled and every fetch is
        unconditional.
    transport:
        Callable satisfying the Transport protocol.  Defaults to urllib.
    interval_s:
        Minimum seconds between requests to the same host.
    respect_robots:
        When True (default) robots.txt is fetched once per host and consulted
        before every request.
    sleeper:
        Injected sleep function, so tests need not actually wait.
    """

    def __init__(
        self,
        store=None,
        transport: Transport = urllib_transport,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        respect_robots: bool = True,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.store = store
        self.transport = transport
        self.interval_s = interval_s
        self.timeout_s = timeout_s
        self.respect_robots = respect_robots
        self.sleeper = sleeper
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # -- politeness --------------------------------------------------------- #

    def _throttle(self, host: str) -> None:
        """Block until `interval_s` has elapsed since the last request to `host`."""
        previous = self._last_hit.get(host)
        if previous is not None:
            wait = self.interval_s - (time.monotonic() - previous)
            if wait > 0:
                self.sleeper(wait)
        self._last_hit[host] = time.monotonic()

    def _robots_allows(self, url: str) -> bool:
        """
        Consult (fetching once, then caching) the host's robots.txt.

        Returns
        -------
        bool
            True when the path is permitted, or when robots.txt is unreachable.
            An unreachable robots.txt is treated as permissive, matching the
            near-universal convention; a host that wishes to forbid retrieval
            has an easy and unambiguous means of saying so.
        """
        if not self.respect_robots:
            return True
        parts = urlparse(url)
        host_key = f"{parts.scheme}://{parts.netloc}"
        if host_key not in self._robots:
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(f"{host_key}/robots.txt")
            try:
                parser.read()
            except Exception:  # noqa: BLE001 - unreachable robots is permissive
                parser = None
            self._robots[host_key] = parser
        parser = self._robots[host_key]
        if parser is None:
            return True
        try:
            return parser.can_fetch(USER_AGENT, url)
        except Exception:  # noqa: BLE001 - malformed robots is permissive
            return True

    # -- retrieval ---------------------------------------------------------- #

    def get(self, url: str, *, conditional: bool = True) -> Response:
        """
        Retrieve a URL, honouring robots, rate limits, and cache validators.

        Parameters
        ----------
        url:
            Absolute URL.
        conditional:
            When True and a Store is attached, send If-None-Match /
            If-Modified-Since from the previous fetch of this URL.

        Returns
        -------
        Response
            Never raises for network conditions; failures are reported in the
            `error` field so that one dead dealer does not abort a whole sweep.
        """
        if not self._robots_allows(url):
            return Response(url=url, status=0, error="disallowed by robots.txt")

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.5",
            "Accept-Encoding": "gzip",
        }
        kept: str | None = None
        if conditional and self.store is not None:
            # Without the page itself, a 304 would leave nothing to read, so
            # validators are only sent when a copy is held.
            kept = self.store.get_body(url)
            etag, modified = (
                self.store.get_validators(url) if kept is not None else (None, None)
            )
            if etag:
                headers["If-None-Match"] = etag
            if modified:
                headers["If-Modified-Since"] = modified

        self._throttle(urlparse(url).netloc)

        try:
            status, head, raw = self.transport(url, headers, self.timeout_s)
        except Exception as exc:  # noqa: BLE001 - adapters must survive one dead host
            return Response(url=url, status=0, error=f"{type(exc).__name__}: {exc}")

        etag = head.get("etag")
        modified = head.get("last-modified")
        if status == 304:
            return Response(
                url=url, status=304, body=kept or "", etag=etag,
                last_modified=modified, from_cache=True,
            )
        if status >= 400:
            return Response(url=url, status=status, error=f"HTTP {status}")

        # Charset detection: honour the declared charset, fall back to UTF-8
        # with replacement.  A mojibake product title is recoverable; an
        # exception mid-sweep is not.
        charset = "utf-8"
        content_type = head.get("content-type", "")
        if "charset=" in content_type:
            charset = content_type.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            body = raw.decode(charset, errors="replace")
        except LookupError:
            body = raw.decode("utf-8", errors="replace")

        # Only a full page replaces the stored validators: they and the copy must
        # always describe the same version.
        if self.store is not None and 200 <= status < 300:
            keep = conditional and bool(body) and bool(etag or modified)
            self.store.put_page(url, etag, modified, status, body if keep else None)

        return Response(
            url=url, status=status, body=body, etag=etag, last_modified=modified
        )
