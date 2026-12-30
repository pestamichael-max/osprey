"""
osprey.jsonld — Extraction of schema.org Product/Offer records from HTML.
========================================================================

Purpose
-------
Turns a retail product page into zero or more RawOffers by reading the
structured data the retailer already publishes for search engines, rather than
by parsing the visual layer.

Design
------
The governing insight is that price and stock are *contractually* published in
machine-readable form on nearly every commercial product page, because Google
Merchant Center requires it: price, priceCurrency, availability and condition
must appear in schema.org markup for automatic item updates to work.  That
markup is maintained deliberately and changes rarely.  The CSS class names
around it are restyled every quarter.  Reading the former instead of the latter
is the difference between a monitor that survives a redesign and one that fails
silently until a restock is missed.

Extraction proceeds in three stages:

  1. `_ScriptHarvester` (a stdlib html.parser.HTMLParser subclass) collects the
     raw text of every <script type="application/ld+json"> element.  A real HTML
     parser is used rather than a regular expression for three verified
     reasons: attribute order and quoting style vary freely across platforms
     (type= may follow other attributes, or be single-quoted), character
     references inside the JSON must be resolved before decoding, and a page
     may carry several JSON-LD blocks of which only one is the Product.

     Worth recording what this does *not* solve: a literal, unescaped
     '</script>' inside a JSON string value terminates the element in any
     conformant parser, browsers included.  Such a page is broken at the HTML
     level and its markup is unrecoverable by any means.  The form that occurs
     in valid documents is the JSON-escaped '<\\/script>', which survives
     intact, and json.loads resolves the escaped solidus correctly.

  2. `_walk` flattens the resulting JSON, following the @graph convention and
     descending through nested containers, yielding every dict that declares an
     @type of interest.  Retailers nest Product inside ItemList inside
     WebPage inside @graph with no consistency whatsoever, so structural
     assumptions are avoided entirely.

  3. `offers_from_document` maps each Product node to RawOffers, expanding the
     three shapes the `offers` property may take: a single Offer, a list of
     Offers (one per variant), or an AggregateOffer carrying lowPrice/highPrice
     across a set of merchants.

Prices are parsed to integer minor units.  The parser is deliberately strict
about thousands separators and currency sigils and returns None rather than a
guess, because a misparsed "1.299,00" becomes $1.30 and would poison every
percentile drawn from the ledger thereafter.

Sources
-------
schema.org Offer / Product / AggregateOffer:
    https://schema.org/Offer   https://schema.org/Product
Google merchant listing structured data (price, priceSpecification,
StrikethroughPrice semantics):
    https://developers.google.com/search/docs/appearance/structured-data/merchant-listing
Google Merchant Center required attributes:
    https://support.google.com/merchants/answer/7331077
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any, Iterator

from .models import Availability, Condition, RawOffer

# --------------------------------------------------------------------------- #
# Vocabulary maps
# --------------------------------------------------------------------------- #

# schema.org publishes availability as URIs; retailers variously emit the full
# URI, the bare term, or a lowercased variant.  Keys here are compared after
# stripping any URI prefix and case-folding.
AVAILABILITY_MAP: dict[str, Availability] = {
    "instock": Availability.IN_STOCK,
    "instoreonly": Availability.IN_STOCK,
    "limitedavailability": Availability.IN_STOCK,
    "onlineonly": Availability.IN_STOCK,
    "outofstock": Availability.OUT_OF_STOCK,
    "soldout": Availability.OUT_OF_STOCK,
    "discontinued": Availability.OUT_OF_STOCK,
    "preorder": Availability.PREORDER,
    "presale": Availability.PREORDER,
    "backorder": Availability.BACKORDER,
}

CONDITION_MAP: dict[str, Condition] = {
    "newcondition": Condition.NEW,
    "new": Condition.NEW,
    "refurbishedcondition": Condition.REFURBISHED,
    "refurbished": Condition.REFURBISHED,
    "usedcondition": Condition.USED,
    "used": Condition.USED,
    "damagedcondition": Condition.DAMAGED,
    "damaged": Condition.DAMAGED,
    "openbox": Condition.OPEN_BOX,
}

_PRODUCT_TYPES = {"product", "productmodel", "individualproduct", "productgroup"}
_OFFER_TYPES = {"offer", "aggregateoffer"}


# --------------------------------------------------------------------------- #
# Stage 1 — harvest the JSON-LD script blocks
# --------------------------------------------------------------------------- #


class _ScriptHarvester(HTMLParser):
    """
    Collects the character data of every application/ld+json script element.

    Subclasses HTMLParser rather than pattern-matching the markup because the
    JSON payload frequently contains the literal text '</script>' inside a
    product description, at which point a regex-based extractor silently
    truncates and yields malformed JSON.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._capturing = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Begin capturing when a JSON-LD script element opens."""
        if tag.lower() != "script":
            return
        attr = {k.lower(): (v or "") for k, v in attrs}
        if "ld+json" in attr.get("type", "").lower():
            self._capturing = True
            self._buffer = []

    def handle_data(self, data: str) -> None:
        """Accumulate character data while inside a JSON-LD script element."""
        if self._capturing:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        """Flush the accumulated buffer when the script element closes."""
        if tag.lower() == "script" and self._capturing:
            self._capturing = False
            text = "".join(self._buffer).strip()
            if text:
                self.blocks.append(text)
            self._buffer = []


def extract_jsonld_blocks(html: str) -> list[Any]:
    """
    Parse `html` and return the decoded contents of every JSON-LD script block.

    Parameters
    ----------
    html:
        Full page source.

    Returns
    -------
    list[Any]
        One decoded object (dict or list) per well-formed block.  Malformed
        blocks are skipped rather than raising: a single broken widget schema
        should not cost us the product schema sitting beside it.
    """
    harvester = _ScriptHarvester()
    try:
        harvester.feed(html)
        harvester.close()
    except Exception:  # noqa: BLE001 - malformed markup is expected in the wild
        pass

    decoded: list[Any] = []
    for block in harvester.blocks:
        try:
            decoded.append(json.loads(block))
        except json.JSONDecodeError:
            # Some CMSes emit trailing commas or unescaped newlines.  One
            # forgiving retry, then abandon the block.
            try:
                decoded.append(json.loads(re.sub(r",\s*([}\]])", r"\1", block)))
            except json.JSONDecodeError:
                continue
    return decoded


# --------------------------------------------------------------------------- #
# Stage 2 — flatten arbitrarily nested JSON-LD
# --------------------------------------------------------------------------- #


def _types_of(node: Any) -> set[str]:
    """
    Return the case-folded, prefix-stripped @type values of a JSON-LD node.

    @type may be a string or a list of strings, and may be a bare term or a
    full URI ("https://schema.org/Product").  Normalising here means callers
    compare against plain lowercase terms only.
    """
    if not isinstance(node, dict):
        return set()
    raw = node.get("@type") or node.get("type")
    if raw is None:
        return set()
    values = raw if isinstance(raw, list) else [raw]
    return {str(v).rstrip("/").rsplit("/", 1)[-1].lower() for v in values}


def _walk(node: Any, depth: int = 0) -> Iterator[dict]:
    """
    Yield every dict reachable from `node`, depth-first.

    Parameters
    ----------
    node:
        A decoded JSON-LD object, list, or scalar.
    depth:
        Recursion guard.  Product pages have been observed with self-referential
        @graph structures; 24 levels is far beyond any legitimate nesting and
        stops a pathological page from exhausting the stack.
    """
    if depth > 24:
        return
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item, depth + 1)


# --------------------------------------------------------------------------- #
# Stage 3 — scalar coercion
# --------------------------------------------------------------------------- #

_PRICE_CLEAN = re.compile(r"[^\d.,\-]")


def parse_price_minor(value: Any) -> int | None:
    """
    Coerce a schema.org price value to integer minor units (cents).

    Parameters
    ----------
    value:
        A number, or a string such as "1299.00", "1,299.00", "$1299", or the
        European "1.299,00".

    Returns
    -------
    int | None
        Cents, or None when the value is absent, non-numeric, or ambiguous.

    Notes
    -----
    Separator disambiguation: when both '.' and ',' occur, the *rightmost* is
    taken as the decimal mark, which correctly reads both "1,299.00" and
    "1.299,00".  When only ',' occurs it is treated as a decimal mark if
    followed by exactly two digits at end of string, else as a thousands
    separator.  Anything still ambiguous returns None.  A silent misparse here
    is worse than a missing reading, because a missing reading is visible in the
    sweep counters and a misparse is not.
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool is an int subclass; reject explicitly
        return None
    if isinstance(value, (int, float)):
        return int(round(float(value) * 100))

    text = _PRICE_CLEAN.sub("", str(value)).strip()
    if not text or text in {"-", ".", ","}:
        return None

    has_dot, has_comma = "." in text, "," in text
    if has_dot and has_comma:
        decimal_mark = "." if text.rfind(".") > text.rfind(",") else ","
        thousands = "," if decimal_mark == "." else "."
        text = text.replace(thousands, "").replace(decimal_mark, ".")
    elif has_comma:
        if re.search(r",\d{2}$", text):
            text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
    # A lone '.' is left alone: "1299.00" and "1.299" are both read as written,
    # the latter yielding $1.30, which is what the markup literally asserts.

    try:
        return int(round(float(text) * 100))
    except ValueError:
        return None


def _map_term(value: Any, table: dict[str, Any], default: Any) -> Any:
    """
    Look up a schema.org enumeration value in `table` after normalisation.

    Strips any URI prefix, removes separators, and case-folds, so that
    "https://schema.org/InStock", "InStock", and "in-stock" all resolve alike.
    """
    if value is None:
        return default
    if isinstance(value, dict):
        value = value.get("@id") or value.get("name") or value.get("value")
    if value is None:
        return default
    key = str(value).rstrip("/").rsplit("/", 1)[-1]
    key = re.sub(r"[^a-z]", "", key.lower())
    return table.get(key, default)


def _first(node: dict, *keys: str) -> Any:
    """Return the first present, non-empty value among `keys`, else None."""
    for key in keys:
        val = node.get(key)
        if val not in (None, "", [], {}):
            return val
    return None


def _text(value: Any) -> str | None:
    """Flatten a schema.org text-or-object value to a plain string, or None."""
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("name") or value.get("@id") or value.get("value")
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value).strip() or None if value is not None else None


# --------------------------------------------------------------------------- #
# Stage 4 — assemble RawOffers
# --------------------------------------------------------------------------- #


def _offer_nodes(product: dict) -> list[dict]:
    """
    Return the Offer nodes attached to a Product, expanding AggregateOffer.

    The `offers` property legitimately takes three shapes:
      * a single Offer object,
      * a list of Offers, one per purchasable variant,
      * an AggregateOffer summarising several merchants via lowPrice/highPrice.

    For an AggregateOffer we prefer its nested `offers` if present, and
    otherwise synthesise a single node priced at `lowPrice`.  lowPrice is the
    honest choice for a bargain hunter — it is the figure the aggregate asserts
    is actually obtainable somewhere — but it is tagged in `attributes` so the
    report can mark it as an aggregate rather than a direct quote.
    """
    raw = product.get("offers")
    if raw is None:
        return []
    nodes = raw if isinstance(raw, list) else [raw]

    expanded: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if "aggregateoffer" in _types_of(node):
            nested = node.get("offers")
            nested_list = nested if isinstance(nested, list) else ([nested] if nested else [])
            priced = [n for n in nested_list if isinstance(n, dict) and _first(n, "price")]
            if priced:
                expanded.extend(priced)
                continue
            low = _first(node, "lowPrice", "price")
            if low is not None:
                synth = dict(node)
                synth["price"] = low
                synth["_aggregate"] = True
                expanded.append(synth)
            continue
        expanded.append(node)
    return expanded


def _offer_price_minor(offer: dict) -> int | None:
    """
    Extract the active price from an Offer node, in minor units.

    Google permits the active price to be expressed either as `offers.price` or
    nested in `offers.priceSpecification`, and states that when both are present
    the former wins and the latter is ignored.  We follow that precedence.

    A second priceSpecification marked with priceType StrikethroughPrice is the
    *original* pre-sale price, not the active one; admitting it would record a
    sale item at its list price and blind the percentile engine to the very
    discount it exists to detect.  Such nodes are skipped.
    """
    direct = parse_price_minor(_first(offer, "price"))
    if direct is not None:
        return direct

    spec = offer.get("priceSpecification")
    specs = spec if isinstance(spec, list) else ([spec] if spec else [])
    for node in specs:
        if not isinstance(node, dict):
            continue
        price_type = str(node.get("priceType", "")).lower()
        if "strikethrough" in price_type or "list" in price_type:
            continue
        found = parse_price_minor(_first(node, "price"))
        if found is not None:
            return found
    return None


def _shipping_minor(offer: dict) -> int | None:
    """
    Extract a disclosed shipping cost from an Offer's shippingDetails, if any.

    Returns None when undisclosed.  None must never be conflated with zero:
    rank.py substitutes a configured assumption and flags the resulting
    landed cost as estimated, whereas treating silence as free shipping would
    make distant vendors appear systematically cheaper than local ones.
    """
    details = offer.get("shippingDetails")
    nodes = details if isinstance(details, list) else ([details] if details else [])
    for node in nodes:
        if not isinstance(node, dict):
            continue
        rate = node.get("shippingRate")
        if isinstance(rate, dict):
            value = parse_price_minor(_first(rate, "value", "price"))
            if value is not None:
                return value
        value = parse_price_minor(_first(node, "shippingRate", "price"))
        if value is not None:
            return value
    return None


def offers_from_document(
    html: str, source_id: str, page_url: str = ""
) -> list[RawOffer]:
    """
    Extract every purchasable proposition from a retail HTML page.

    Parameters
    ----------
    html:
        Page source.
    source_id:
        Provenance label recorded on each RawOffer, e.g. "page:sweetwater.com".
    page_url:
        Fallback URL used when an Offer node declares no `url` of its own.

    Returns
    -------
    list[RawOffer]
        Possibly empty.  An empty result on a page that visibly sells something
        means the retailer publishes no structured data, and that host needs a
        bespoke adapter rather than this generic one.

    Notes
    -----
    Deduplication is by (url, price, condition).  Retailers commonly emit the
    same Product twice — once in a page-level @graph and once in a breadcrumb or
    carousel widget — and counting it twice would double-weight that vendor in
    the percentile distribution.
    """
    results: list[RawOffer] = []
    seen: set[tuple[str, int | None, str]] = set()

    for document in extract_jsonld_blocks(html):
        for node in _walk(document):
            if not (_types_of(node) & _PRODUCT_TYPES):
                continue

            title = _text(_first(node, "name", "title")) or ""
            brand = _text(node.get("brand"))
            sku = _text(_first(node, "sku", "productID"))
            mpn = _text(node.get("mpn"))
            gtin = _text(_first(node, "gtin13", "gtin12", "gtin14", "gtin8", "gtin"))

            for offer in _offer_nodes(node):
                price = _offer_price_minor(offer)
                url = _text(_first(offer, "url", "@id")) or _text(node.get("url")) or page_url
                availability = _map_term(
                    _first(offer, "availability", "itemAvailability"),
                    AVAILABILITY_MAP,
                    Availability.UNKNOWN,
                )
                condition = _map_term(
                    _first(offer, "itemCondition", "condition"),
                    CONDITION_MAP,
                    Condition.UNKNOWN,
                )
                currency = (_text(_first(offer, "priceCurrency")) or "USD").upper()
                seller = _text(offer.get("seller"))

                key = (url or "", price, str(condition))
                if key in seen:
                    continue
                seen.add(key)

                attributes: dict[str, Any] = {}
                if brand:
                    attributes["brand"] = brand
                if offer.get("_aggregate"):
                    attributes["aggregate"] = True

                results.append(
                    RawOffer(
                        source_id=source_id,
                        url=url or page_url,
                        title=title,
                        price_minor=price,
                        currency=currency,
                        shipping_minor=_shipping_minor(offer),
                        availability=availability,
                        condition=condition,
                        seller=seller,
                        sku=_text(offer.get("sku")) or sku,
                        gtin=gtin,
                        mpn=mpn,
                        attributes=attributes,
                    )
                )
    return results
