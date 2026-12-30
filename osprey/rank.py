"""
osprey.rank — Turning raw offers into an ordered acquisition recommendation.
===========================================================================

Purpose
-------
Filters a sweep's harvest down to genuine candidates, computes the economics
that make cross-vendor comparison meaningful, and orders the survivors.

Design
------
Three ideas do the work.

**Landed cost is the only comparable figure.**  Sticker price is not.  A DIMM at
$34 with $9 shipping is dearer than one at $39 with free shipping, and any
ranking that compares the first number will systematically prefer whichever
vendor is most aggressive about unbundling.  `landed_minor` is
price + shipping + estimated tax, and nothing else is ever compared.

**Undisclosed shipping is estimated, and the estimate is marked.**  When a page
declines to state shipping, an assumption is substituted and
`shipping_estimated` is set.  The alternative — treating silence as free — is
not neutral; it is a thumb on the scale for exactly those vendors who hide the
figure until checkout.  Marking it means a report can show which comparisons
are firm and which are provisional.

**The two watch kinds rank on different scalars.**

  SPEC watches rank on *normalised unit cost*: landed cost divided by the
  attribute named in `unit_basis`.  Dollars per gigabyte is the honest
  comparison between an 8 GB module and a 2x8 GB kit, and it is computable from
  a single sweep with no history whatever.

  EXACT watches rank on landed cost alone, because the item is fixed and there
  is nothing to normalise.  Their interesting signal is temporal and lives in
  history.py, not here; this module merely orders today's offers.

Condition weighting divides the score rather than multiplying it, so that a used
part must be proportionally cheaper to outrank a new one instead of winning on
price alone.

All arithmetic is on integer minor units until the final scalar.

Sources
-------
Structured shipping semantics: https://schema.org/OfferShippingDetails
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .models import (
    CONDITION_PREFERENCE,
    Availability,
    Candidate,
    Condition,
    RawOffer,
    Watch,
    WatchKind,
)
from .specs import extract, matches_constraints, quantity_of, title_matches


@dataclass(frozen=True, slots=True)
class Economics:
    """
    Operator-supplied assumptions that convert a quoted price to a landed one.

    Attributes
    ----------
    tax_rate:
        Effective sales/use tax as a fraction, e.g. 0.07.  Applied uniformly;
        modelling per-jurisdiction nexus is beyond this tool's ambition and
        would add precision without adding accuracy.
    assumed_shipping_minor:
        Substituted when a vendor discloses no shipping cost.  The default of
        $12.00 is deliberately pessimistic: an assumption that flatters silent
        vendors defeats the purpose of making one.
    free_shipping_threshold_minor:
        Order value above which the assumed shipping is waived.  None disables.
    exclude_out_of_stock:
        When True (default) unavailable offers are dropped before ranking.  They
        are still written to the ledger — an out-of-stock reading is a fact
        worth keeping — but they are not recommendations.
    """

    tax_rate: float = 0.0
    assumed_shipping_minor: int = 1200
    free_shipping_threshold_minor: int | None = None
    exclude_out_of_stock: bool = True


def landed_cost(
    offer: RawOffer, economics: Economics
) -> tuple[int | None, bool]:
    """
    Compute the total cost to put an item in the operator's hands.

    Parameters
    ----------
    offer:
        The observation to price.
    economics:
        Assumptions to apply.

    Returns
    -------
    tuple[int | None, bool]
        (landed cost in minor units, shipping_was_estimated).  A None cost means
        the offer carried no usable price and cannot be ranked; it is still
        recorded in the ledger, flagged, and reported as unpriced.

    Notes
    -----
    Tax is applied to the goods price only, not to shipping.  Jurisdictions
    differ on whether freight is taxable; taxing only the goods errs toward
    understating landed cost by a few cents, which is the harmless direction —
    it never causes a purchase to be recommended that the true figure would
    have excluded, only the reverse.
    """
    if not offer.has_price():
        return None, False

    price = offer.price_minor or 0
    estimated = offer.shipping_minor is None

    if estimated:
        threshold = economics.free_shipping_threshold_minor
        shipping = (
            0
            if threshold is not None and price >= threshold
            else economics.assumed_shipping_minor
        )
    else:
        shipping = offer.shipping_minor or 0

    tax = int(round(price * economics.tax_rate))
    return price + shipping + tax, estimated


def evaluate(
    watch: Watch, offers: list[RawOffer], economics: Economics | None = None
) -> tuple[list[Candidate], list[tuple[RawOffer, list[str]]]]:
    """
    Filter, price, and order a sweep's harvest for one watch.

    Parameters
    ----------
    watch:
        The standing instruction, carrying the matcher and constraints.
    offers:
        Everything the adapters returned, unfiltered.
    economics:
        Landed-cost assumptions; defaults are used when omitted.

    Returns
    -------
    tuple[list[Candidate], list[tuple[RawOffer, list[str]]]]
        (ranked candidates, rejections).  Rejections carry their reasons and are
        returned rather than discarded, because the most common failure of a
        watchlist tool is a matcher that quietly excludes everything.  Being
        able to ask "you saw 4,100 offers and matched none — why?" and get four
        thousand specific answers is what makes such a watch debuggable.

    Notes
    -----
    Deduplication is by URL, keeping the cheapest landed instance.  The same
    variant frequently appears twice when a catalog adapter and a direct page
    adapter are both pointed at one dealer.
    """
    economics = economics or Economics()
    accepted: list[Candidate] = []
    rejected: list[tuple[RawOffer, list[str]]] = []

    for offer in offers:
        reasons: list[str] = []

        if not title_matches(offer.title, watch.query_terms, watch.exclude_terms):
            rejected.append((offer, ["title did not match watch terms"]))
            continue

        specs = extract(offer.title, watch.category)

        if watch.kind is WatchKind.SPEC and watch.constraints:
            satisfied, failures = matches_constraints(
                specs, watch.constraints, watch.category
            )
            if not satisfied:
                rejected.append((offer, failures))
                continue

        if economics.exclude_out_of_stock and offer.availability in (
            Availability.OUT_OF_STOCK,
        ):
            rejected.append((offer, ["out of stock"]))
            continue

        cost, estimated = landed_cost(offer, economics)
        if cost is None:
            rejected.append((offer, ["no usable price"]))
            continue

        notes: list[str] = []
        if estimated:
            notes.append(
                f"shipping estimated at {economics.assumed_shipping_minor / 100:.2f}"
            )
        if offer.attributes.get("aggregate"):
            notes.append("price from AggregateOffer lowPrice, not a direct quote")
        if offer.condition is Condition.UNKNOWN:
            notes.append("condition unstated")

        # Unit-cost normalisation, if the watch nominates a basis.
        unit: float | None = None
        if watch.unit_basis:
            basis = specs.get(watch.unit_basis)
            # How many items a package contains is a per-domain question, so it
            # is answered by the profile rather than assumed here.  An earlier
            # version hardcoded `modules`, a memory concept, which would have
            # silently misranked any domain whose packages come in pairs,
            # dozens, metres or grams.
            quantity = quantity_of(specs, watch.category)
            if isinstance(basis, (int, float)) and basis > 0:
                # Landed cost covers every item in the package, so the
                # denominator is basis x quantity.  Omitting quantity would make
                # a two-item package look twice as dear per unit as it is.
                unit = cost / (float(basis) * quantity)
            else:
                notes.append(f"unit basis {watch.unit_basis!r} not extractable")

        preference = CONDITION_PREFERENCE.get(offer.condition, 0.7)
        base = unit if unit is not None else float(cost)
        score = base / preference  # lower is better; poorer condition penalised

        accepted.append(
            Candidate(
                offer=offer,
                landed_minor=cost,
                shipping_estimated=estimated,
                specs=specs,
                unit_minor=unit,
                score=score,
                notes=tuple(notes),
            )
        )

    # Deduplicate by URL, keeping the best-scoring instance of each.
    best: dict[str, Candidate] = {}
    for candidate in accepted:
        existing = best.get(candidate.offer.url)
        if existing is None or candidate.score < existing.score:
            best[candidate.offer.url] = candidate

    ranked = sorted(best.values(), key=lambda c: (c.score, c.landed_minor))
    return ranked, rejected


def annotate_targets(
    candidates: list[Candidate], target_minor: int | None
) -> list[Candidate]:
    """
    Mark candidates that meet the watch's price threshold.

    Parameters
    ----------
    candidates:
        Ranked candidates.
    target_minor:
        The operator's threshold in minor units, or None.

    Returns
    -------
    list[Candidate]
        The same candidates, with a note appended where landed cost is at or
        below target.  Kept separate from scoring so that the threshold governs
        *notification* without distorting the *ordering* — a target is a
        statement about the operator's budget, not about the market.
    """
    if target_minor is None:
        return candidates
    out: list[Candidate] = []
    for candidate in candidates:
        if candidate.landed_minor <= target_minor:
            out.append(
                replace(
                    candidate,
                    notes=candidate.notes + (f"AT OR BELOW TARGET {target_minor / 100:.2f}",),
                )
            )
        else:
            out.append(candidate)
    return out
