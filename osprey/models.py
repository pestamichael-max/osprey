"""
osprey.models — Domain objects for the acquisition-watch engine.
================================================================

Purpose
-------
Defines the immutable value objects that pass between the four stages of the
Osprey pipeline: fetch -> extract -> normalise -> rank.  Nothing here performs
I/O, parses HTML, or touches the database; keeping the domain layer inert makes
every downstream module testable without a network or a filesystem.

Design
------
Two watch kinds exist, and the distinction is the load-bearing idea of the whole
package:

  WatchKind.EXACT
      A named artefact whose identity is fixed (e.g. "Behringer TD-3").  The
      open question is temporal: *is the present price good relative to this
      item's own past?*  Answering requires longitudinal data that the operator
      must accumulate; the tool is therefore near-mute on day one.

  WatchKind.SPEC
      A predicate over attributes (e.g. DDR3 SO-DIMM, 8 GB, 1.35 V).  The open
      question is cross-sectional: *among all presently-offered items that
      satisfy the predicate, which has the lowest normalised cost?*  This is
      answerable from a single sweep, with no history at all.

Monetary amounts are carried as integer minor units (cents) throughout.  Binary
floating point is unfit for money: 0.1 + 0.2 != 0.3, and a price-percentile
engine that silently drifts by a cent per operation will eventually fire an
alert on rounding noise.  Conversion to a human-readable decimal happens only at
the presentation boundary, in cli.py.

Sources
-------
schema.org vocabulary for Offer/Product availability and price semantics:
    https://schema.org/Offer
    https://schema.org/Product
Google Merchant Center required structured-data properties (price,
priceCurrency, availability, condition):
    https://support.google.com/merchants/answer/7331077
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #


class WatchKind(enum.StrEnum):
    """Discriminates the two ranking regimes described in the module docstring."""

    EXACT = "exact"
    SPEC = "spec"


class Availability(enum.StrEnum):
    """
    Normalised stock state.

    schema.org publishes roughly a dozen availability URIs of varying practical
    distinction.  We collapse them to four states that actually change a buying
    decision, plus UNKNOWN for pages that decline to say.  The mapping lives in
    jsonld.AVAILABILITY_MAP so that the vocabulary can drift without touching
    the domain layer.
    """

    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    PREORDER = "preorder"
    BACKORDER = "backorder"
    UNKNOWN = "unknown"


class Condition(enum.StrEnum):
    """
    Item condition, ordered from most to least desirable.

    Retained because a spec watch that ignores condition will cheerfully rank a
    used, un-warranted DIMM above a new one on dollars-per-gigabyte alone.
    """

    NEW = "new"
    REFURBISHED = "refurbished"
    OPEN_BOX = "open_box"
    USED = "used"
    DAMAGED = "damaged"
    UNKNOWN = "unknown"


# Preference weighting applied in rank.py.  Higher is better.  These are
# deliberately coarse: the intent is to break ties, not to model a market.
CONDITION_PREFERENCE: dict[Condition, float] = {
    Condition.NEW: 1.00,
    Condition.REFURBISHED: 0.88,
    Condition.OPEN_BOX: 0.92,
    Condition.USED: 0.78,
    Condition.DAMAGED: 0.40,
    Condition.UNKNOWN: 0.70,
}


# --------------------------------------------------------------------------- #
# Value objects
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RawOffer:
    """
    A single priced proposition as harvested from one source, before
    normalisation.

    This is the widest point of the pipeline: extractors are permitted to emit
    partially-populated RawOffers, and normalise/rank are responsible for
    tolerating the gaps.  Anything an extractor could not determine is left as
    None rather than being guessed, because a fabricated shipping cost silently
    corrupts every landed-cost comparison downstream.

    Attributes
    ----------
    source_id:
        Stable identifier of the adapter that produced this record, e.g.
        "shopify:perfectcircuit.com".  Used for provenance and for per-source
        rate limiting.
    url:
        Canonical product URL.  Doubles as the deduplication key within a sweep.
    title:
        Vendor-supplied product title, verbatim.  Spec extraction reads this.
    price_minor:
        Price in integer minor currency units (cents).  None if the page listed
        no price (common on out-of-stock pages).
    currency:
        ISO 4217 code, uppercased.
    shipping_minor:
        Shipping cost in minor units, if the page disclosed it.  None means
        "undisclosed", NOT "free" — rank.py applies a configured assumption and
        flags the offer as estimated.
    availability, condition:
        Normalised enums; see above.
    seller:
        Merchant name where distinguishable from the site operator (marketplaces).
    sku, gtin, mpn:
        Identifiers, when published.  MPN in particular is the only reliable way
        to collapse the same DIMM listed under six different vendor titles.
    attributes:
        Free-form extras an adapter wishes to preserve (variant id, warranty
        text).  Never consulted by ranking; carried for audit and debugging.
    """

    source_id: str
    url: str
    title: str
    price_minor: int | None = None
    currency: str = "USD"
    shipping_minor: int | None = None
    availability: Availability = Availability.UNKNOWN
    condition: Condition = Condition.UNKNOWN
    seller: str | None = None
    sku: str | None = None
    gtin: str | None = None
    mpn: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)

    def has_price(self) -> bool:
        """True when this offer carries a usable price. Guards ranking arithmetic."""
        return self.price_minor is not None and self.price_minor > 0


@dataclass(frozen=True, slots=True)
class Watch:
    """
    A standing instruction to observe some corner of the market.

    Attributes
    ----------
    watch_id:
        Database row id; None before first persistence.
    name:
        Operator-facing label ("Behringer TD-3", "DDR3 SO-DIMM 8GB 1.35V").
    kind:
        EXACT or SPEC; selects the ranking regime.
    query_terms:
        Tokens that must all appear (case-folded, punctuation-stripped) in a
        candidate title for it to be considered.  For EXACT watches this is the
        primary matcher; for SPEC watches it is a coarse pre-filter ahead of the
        real attribute test.
    exclude_terms:
        Tokens whose presence disqualifies a candidate.  Indispensable in
        practice: searching "TD-3" without excluding "case", "cover", "sleeve",
        "patch cable" returns a great deal of nine-dollar accessory.
    category:
        Spec-extraction category key (see specs.CATEGORIES).  None for EXACT.
    constraints:
        Attribute predicate for SPEC watches, e.g. {"ddr_gen": 3,
        "form": "sodimm", "capacity_gb": 8}.  Empty for EXACT.
    unit_basis:
        Attribute name over which normalised cost is computed for SPEC watches,
        e.g. "capacity_gb" yields dollars per gigabyte.  None disables
        normalisation and ranks on landed cost alone.
    target_minor:
        Optional price threshold, in minor units, at which the operator wishes
        to be told.  Independent of the percentile signal.
    sources:
        Adapter specifications to sweep; see sources.build_source.
    active:
        Soft-delete flag.  Watches are retired rather than deleted so that the
        observation ledger keeps referential integrity.
    """

    name: str
    kind: WatchKind
    watch_id: int | None = None
    query_terms: tuple[str, ...] = ()
    exclude_terms: tuple[str, ...] = ()
    category: str | None = None
    constraints: dict[str, Any] = field(default_factory=dict)
    unit_basis: str | None = None
    target_minor: int | None = None
    sources: tuple[str, ...] = ()
    active: bool = True


@dataclass(frozen=True, slots=True)
class Candidate:
    """
    A RawOffer that survived matching, joined to its derived economics.

    Produced by rank.evaluate().  Everything here is computed, not observed;
    the RawOffer is retained verbatim so that any figure can be traced back to
    what the vendor actually said.

    Attributes
    ----------
    offer:
        The underlying observation.
    landed_minor:
        price + shipping + estimated tax, in minor units.  The only figure that
        should ever be compared between vendors.
    shipping_estimated:
        True when shipping_minor was absent and an assumption was substituted.
        Surfaced in reports so the operator knows which comparisons are soft.
    specs:
        Attributes extracted from the title by specs.extract().
    unit_minor:
        landed_minor divided by the unit_basis attribute, in minor units per
        unit.  None when no basis is configured or the attribute was not found.
    score:
        Ranking scalar; lower is better.  Regime-dependent — see rank.py.
    notes:
        Human-readable caveats accumulated during evaluation.
    """

    offer: RawOffer
    landed_minor: int
    shipping_estimated: bool = False
    specs: dict[str, Any] = field(default_factory=dict)
    unit_minor: float | None = None
    score: float = 0.0
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PriceStats:
    """
    Summary of a watch's observed price history over a trailing window.

    Attributes
    ----------
    n:
        Number of priced observations in the window.  Below history.MIN_SAMPLES
        the percentile is not reported at all; a percentile drawn from four data
        points is a rumour, not a statistic.
    window_days:
        Width of the trailing window the figures describe.
    minimum_minor, median_minor, maximum_minor:
        Order statistics over the window, in minor units.
    percentile:
        Position of the current best landed price within the window's empirical
        distribution, in [0, 100].  0 means "cheapest ever seen in window".
        None when n < MIN_SAMPLES.
    """

    n: int
    window_days: int
    minimum_minor: int | None = None
    median_minor: int | None = None
    maximum_minor: int | None = None
    percentile: float | None = None
