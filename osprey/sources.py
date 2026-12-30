"""
osprey.sources — Adapters that turn a dealer into a stream of offers.
====================================================================

Purpose
-------
Each adapter knows how to interrogate one *kind* of retail endpoint and emit
RawOffers.  A watch names a list of adapter specifications; a sweep runs them
all and pools the results.

Design
------
A candid word about discovery, since it is the part most easily oversold.

There is no honest stdlib primitive for "search the entire internet."  What
exists, and what this module implements, are three tractable strategies in
descending order of coverage:

  * **Catalog enumeration** (`shopify:<domain>`) — Shopify stores expose their
    whole catalog at /products.json with cursor-free page parameters.  A large
    proportion of independent music-instrument dealers run Shopify, so naming a
    dozen of them yields genuine breadth: the tool walks each catalog, matches
    titles, and never needs a search engine.  This is the workhorse for
    "find me a TD-3 anywhere."

  * **Direct page watch** (`page:<url>`) — one product URL, read through the
    generic schema.org extractor.  Correct for a known dealer's known listing;
    it finds nothing new, but it is the cheapest possible observation and the
    backbone of price history.

  * **Shopify product endpoint** (`shopify-product:<url>`) — a single Shopify
    product's .js endpoint, which returns per-variant inventory and price as
    clean JSON rather than requiring the surrounding page.

What is deliberately absent is any adapter that impersonates a browser,
solves a challenge, or rotates an identity.  Those techniques exist; they are
also the exact conduct that converts a defensible retrieval into an
indefensible one, and they are outside this package's remit.

Adapters are registered in ADAPTERS and constructed from a string
specification, so a watch's source list is plain data that round-trips through
JSON and the database without any import-time coupling.

Sources
-------
Shopify storefront JSON endpoints (/products.json, /products/<handle>.js) are
long-standing public conveniences of the platform; observed behaviour, not
contract.
schema.org extraction is delegated to osprey.jsonld.
"""

from __future__ import annotations

import json
from typing import Protocol
from urllib.parse import urljoin, urlparse

from .fetch import Fetcher, Response
from .jsonld import offers_from_document, parse_price_minor
from .models import Availability, Condition, RawOffer


class Source(Protocol):
    """
    Contract for an offer-producing adapter.

    Implementations expose a stable `source_id` for provenance and a
    `collect` method that returns whatever offers it can find, along with a
    flag indicating whether the attempt succeeded.
    """

    source_id: str

    def collect(self, fetcher: Fetcher) -> tuple[list[RawOffer], str | None]:
        """Return (offers, error).  A non-None error marks the source failed."""
        ...


# --------------------------------------------------------------------------- #
# Generic schema.org page
# --------------------------------------------------------------------------- #


class JsonLdPage:
    """
    Reads one product page through the generic schema.org extractor.

    Works on any retailer that publishes merchant structured data — which, in
    practice, is nearly all of them, because Google Merchant Center requires
    price, priceCurrency, availability and condition in that markup for
    automatic item updates.
    """

    def __init__(self, url: str) -> None:
        """
        Parameters
        ----------
        url:
            Absolute product URL.
        """
        self.url = url
        self.source_id = f"page:{urlparse(url).netloc}"

    def collect(self, fetcher: Fetcher) -> tuple[list[RawOffer], str | None]:
        """
        Fetch and extract.

        Returns
        -------
        tuple[list[RawOffer], str | None]
            A 304 response yields no offers and no error: the page is
            genuinely unchanged since the last sweep, which is information, not
            failure.  The sweep counters distinguish the two.
        """
        response = fetcher.get(self.url)
        if response.from_cache:
            return [], None
        if not response.ok():
            return [], response.error or f"HTTP {response.status}"
        return offers_from_document(response.body, self.source_id, self.url), None


# --------------------------------------------------------------------------- #
# Shopify
# --------------------------------------------------------------------------- #


def _shopify_variant_offers(
    product: dict, source_id: str, base: str
) -> list[RawOffer]:
    """
    Convert one Shopify product object into per-variant RawOffers.

    Parameters
    ----------
    product:
        A product entry from /products.json or /products/<handle>.js.
    source_id:
        Provenance label.
    base:
        Store origin, used to reconstruct absolute product URLs from handles.

    Returns
    -------
    list[RawOffer]

    Notes
    -----
    Shopify quotes variant prices as decimal strings in /products.json and as
    integer cents in /products/<handle>.js.  The two are distinguished by type
    rather than by endpoint, so that a change to either format is survived.

    `available` is the platform's own boolean and is authoritative; it is
    preferred over any inference from inventory quantity, which is frequently
    withheld.
    """
    offers: list[RawOffer] = []
    handle = product.get("handle", "")
    title = product.get("title") or ""
    vendor = product.get("vendor")

    for variant in product.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        raw_price = variant.get("price")
        if isinstance(raw_price, int):
            price_minor = raw_price  # .js endpoint: already cents
        else:
            price_minor = parse_price_minor(raw_price)

        variant_title = variant.get("title") or ""
        full_title = (
            f"{title} {variant_title}"
            if variant_title and variant_title.lower() != "default title"
            else title
        )
        available = variant.get("available")
        availability = (
            Availability.IN_STOCK
            if available
            else Availability.OUT_OF_STOCK
            if available is False
            else Availability.UNKNOWN
        )
        url = urljoin(base, f"/products/{handle}")
        if variant.get("id"):
            url = f"{url}?variant={variant['id']}"

        offers.append(
            RawOffer(
                source_id=source_id,
                url=url,
                title=full_title.strip(),
                price_minor=price_minor,
                availability=availability,
                condition=Condition.NEW,  # Shopify catalogs are new goods by default
                seller=vendor,
                sku=variant.get("sku") or None,
                attributes={
                    "variant_id": variant.get("id"),
                    "product_type": product.get("product_type"),
                },
            )
        )
    return offers


class ShopifyCatalog:
    """
    Enumerates an entire Shopify storefront and emits every variant as an offer.

    This is the discovery adapter.  Rather than asking a search engine where a
    Behringer TD-3 might be, the operator names the dealers worth watching and
    Osprey walks their catalogs directly.  Coverage is exactly as broad as the
    dealer list, which is a limitation the operator can see and extend, unlike
    the opaque coverage of a third-party aggregator.
    """

    PAGE_LIMIT = 250  # Shopify's documented maximum page size

    def __init__(self, domain: str, max_pages: int = 12) -> None:
        """
        Parameters
        ----------
        domain:
            Bare hostname, e.g. "example-synths.com".
        max_pages:
            Ceiling on pages walked per sweep.  At 250 products per page this
            defaults to 3,000 products, ample for a specialist dealer and a
            hard stop against walking a marketplace of half a million SKUs.
        """
        self.domain = domain.strip().rstrip("/").replace("https://", "").replace("http://", "")
        self.base = f"https://{self.domain}"
        self.max_pages = max_pages
        self.source_id = f"shopify:{self.domain}"

    def collect(self, fetcher: Fetcher) -> tuple[list[RawOffer], str | None]:
        """
        Walk /products.json until a short page or the page ceiling is reached.

        Returns
        -------
        tuple[list[RawOffer], str | None]
            All variants found.  Pagination terminates on the first page
            returning fewer than PAGE_LIMIT products, which is Shopify's
            end-of-catalog signal; the ceiling is a backstop, not the normal
            exit.

        Notes
        -----
        Conditional GET is disabled for catalog pages.  Page N of a catalog is
        not a stable resource — inserting one product shifts every subsequent
        page — so a 304 on page 3 would be meaningless even if the origin
        offered one.
        """
        collected: list[RawOffer] = []
        for page in range(1, self.max_pages + 1):
            url = f"{self.base}/products.json?limit={self.PAGE_LIMIT}&page={page}"
            response = fetcher.get(url, conditional=False)
            if not response.ok():
                if page == 1:
                    return [], response.error or f"HTTP {response.status}"
                break  # partial catalog is still worth having
            try:
                products = json.loads(response.body).get("products") or []
            except json.JSONDecodeError:
                return collected, "malformed products.json"
            if not products:
                break
            for product in products:
                if isinstance(product, dict):
                    collected.extend(
                        _shopify_variant_offers(product, self.source_id, self.base)
                    )
            if len(products) < self.PAGE_LIMIT:
                break
        return collected, None


class ShopifyProduct:
    """
    Reads a single Shopify product's .js endpoint.

    Cheaper and more precise than the surrounding HTML page: one small JSON
    document carrying every variant's price and availability, with no markup to
    parse and nothing to break when the theme is restyled.
    """

    def __init__(self, url: str) -> None:
        """
        Parameters
        ----------
        url:
            Either a product page URL or the .js endpoint directly; the former
            is rewritten to the latter.
        """
        parts = urlparse(url)
        path = parts.path.split("?")[0].rstrip("/")
        if not path.endswith(".js"):
            path = f"{path}.js"
        self.url = f"{parts.scheme or 'https'}://{parts.netloc}{path}"
        self.base = f"{parts.scheme or 'https'}://{parts.netloc}"
        self.source_id = f"shopify-product:{parts.netloc}"

    def collect(self, fetcher: Fetcher) -> tuple[list[RawOffer], str | None]:
        """Fetch the .js endpoint and expand its variants."""
        response = fetcher.get(self.url)
        if response.from_cache:
            return [], None
        if not response.ok():
            return [], response.error or f"HTTP {response.status}"
        try:
            product = json.loads(response.body)
        except json.JSONDecodeError:
            return [], "malformed product .js"
        return _shopify_variant_offers(product, self.source_id, self.base), None


# --------------------------------------------------------------------------- #
# Fixture source — offline testing and dry runs
# --------------------------------------------------------------------------- #


class FixtureFile:
    """
    Reads offers from a local HTML or JSON file instead of the network.

    Present so that the whole pipeline — matching, spec extraction, ranking,
    percentile computation — can be exercised deterministically with no host to
    trouble and no network at all, which is also how the test suite runs.
    """

    def __init__(self, path: str) -> None:
        """
        Parameters
        ----------
        path:
            Filesystem path to a saved product page (.html) or a Shopify
            catalog dump (.json).
        """
        self.path = path
        self.source_id = f"fixture:{path.rsplit('/', 1)[-1]}"

    def collect(self, fetcher: Fetcher) -> tuple[list[RawOffer], str | None]:
        """Read and parse the fixture; `fetcher` is accepted but unused."""
        try:
            with open(self.path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            return [], f"fixture unreadable: {exc}"

        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                return [], "malformed fixture JSON"
            products = (
                payload.get("products", [])
                if isinstance(payload, dict)
                else payload
            )
            offers: list[RawOffer] = []
            for product in products:
                if isinstance(product, dict):
                    offers.extend(
                        _shopify_variant_offers(
                            product, self.source_id, "https://fixture.invalid"
                        )
                    )
            return offers, None

        return offers_from_document(text, self.source_id, "https://fixture.invalid"), None


# --------------------------------------------------------------------------- #
# Construction from string specifications
# --------------------------------------------------------------------------- #

ADAPTERS = {
    "page": JsonLdPage,
    "shopify": ShopifyCatalog,
    "shopify-product": ShopifyProduct,
    "fixture": FixtureFile,
}


def build_source(spec: str) -> Source:
    """
    Construct an adapter from its string specification.

    Parameters
    ----------
    spec:
        "<scheme>:<argument>", e.g.
          "shopify:example-synths.com"
          "page:https://dealer.example/products/td-3"
          "fixture:tests/fixtures/catalog.json"
        A bare "https://..." is treated as "page:<url>", which is the form an
        operator will reach for by reflex.

    Returns
    -------
    Source

    Raises
    ------
    ValueError
        On an unrecognised scheme, naming the schemes that do exist.  Failing
        loudly at watch-creation time is preferable to a sweep that silently
        collects nothing for a fortnight.
    """
    spec = spec.strip()
    if spec.startswith(("http://", "https://")):
        return JsonLdPage(spec)

    scheme, _, argument = spec.partition(":")
    scheme = scheme.strip().lower()
    argument = argument.strip()
    if scheme not in ADAPTERS:
        known = ", ".join(sorted(ADAPTERS))
        raise ValueError(f"unknown source scheme {scheme!r}; known schemes: {known}")
    if not argument:
        raise ValueError(f"source {spec!r} carries no argument")
    return ADAPTERS[scheme](argument)
