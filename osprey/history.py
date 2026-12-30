"""
osprey.history — Is this a good price, or merely a price?
========================================================

Purpose
-------
Computes where a present offer sits within the distribution of prices this watch
has itself observed, and refuses to answer when it has too little evidence to
answer honestly.

Design
------
This module is the entire justification for keeping a ledger.  An offer of $130
is meaningless in isolation; it acquires meaning only against the item's own
past, and no third party will supply that past.  Keepa exists precisely because
Amazon's own SP-API returns current prices and no history at all, so anyone
wanting a distribution must accumulate it themselves.  Osprey is in the same
position, and the cold-start period is real: for roughly the first two months of
daily sweeps an EXACT watch has nothing useful to say beyond "here is the
cheapest one today."

Two refusals are built in deliberately:

  1. **Below MIN_SAMPLES, no percentile is reported.**  A percentile drawn from
     four readings is not a weak statistic, it is a misleading one — it will
     confidently announce "cheapest ever recorded" on the fourth day of a
     watch's life and thereby train the operator to distrust the figure.

  2. **Only in-stock, priced observations enter the distribution.**  Out-of-stock
     pages routinely retain a stale or aspirational price at which nothing was
     ever actually purchasable; admitting those readings drags the distribution
     toward numbers that were never real.

Percentile is computed by the *empirical distribution function* — the fraction
of observations strictly below the value, plus half the fraction tied with it.
The midpoint tie handling matters here because retail prices are highly
repetitive: a stable list price generates hundreds of identical readings, and
"strictly below" would report a long-standing list price as the 0th percentile
while "at or below" would report it as the 100th.  Neither is defensible; the
midrank is.

Sources
-------
Empirical distribution function and midrank tie handling: Hyndman & Fan (1996),
"Sample Quantiles in Statistical Packages", American Statistician 50(4).
Keepa API — third-party reconstruction of Amazon price history:
    https://keepa.com/api-docs/
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from .models import PriceStats

# Below this many readings the percentile is suppressed entirely.  Twelve is a
# judgement call, not a theorem: it is roughly a fortnight of daily sweeps, by
# which point a distribution has enough shape that a low percentile means
# something and a high one is not an artefact of a single sale week.
MIN_SAMPLES = 12


def percentile_of(value: int, population: list[int]) -> float | None:
    """
    Position of `value` within `population`, as a midrank percentile in [0, 100].

    Parameters
    ----------
    value:
        The landed price under assessment, in minor units.
    population:
        Historical landed prices in minor units.  Order is irrelevant.

    Returns
    -------
    float | None
        Percentile, or None for an empty population.

    Notes
    -----
    Midrank: (below + ties/2) / n.  A value cheaper than everything ever seen
    scores near 0; one dearer than everything scores near 100.  Low is good.
    """
    n = len(population)
    if n == 0:
        return None
    below = sum(1 for p in population if p < value)
    ties = sum(1 for p in population if p == value)
    return 100.0 * (below + ties / 2.0) / n


def summarise(
    observations: list[tuple[str, int]],
    current_minor: int | None,
    window_days: int,
) -> PriceStats:
    """
    Reduce a watch's price history to reportable statistics.

    Parameters
    ----------
    observations:
        (timestamp, landed_minor) pairs from Store.history(), already filtered
        to priced and in-stock rows.
    current_minor:
        Today's best landed price, or None if nothing is presently available.
    window_days:
        Width of the trailing window the observations cover; carried through to
        the result for honest labelling of the figures.

    Returns
    -------
    PriceStats
        With `percentile` populated only when both a current price exists and
        the sample count reaches MIN_SAMPLES.

    Notes
    -----
    The median is preferred to the mean throughout.  Retail price series are
    punctuated by brief, deep promotional excursions; a mean is dragged around
    by them, while a median describes the price one would actually encounter on
    a randomly chosen day, which is the quantity a buyer cares about.
    """
    prices = [price for _, price in observations]
    n = len(prices)

    if n == 0:
        return PriceStats(n=0, window_days=window_days)

    pct = (
        percentile_of(current_minor, prices)
        if current_minor is not None and n >= MIN_SAMPLES
        else None
    )

    return PriceStats(
        n=n,
        window_days=window_days,
        minimum_minor=min(prices),
        median_minor=int(statistics.median(prices)),
        maximum_minor=max(prices),
        percentile=pct,
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    """
    A plain-language reading of a price against its history.

    Attributes
    ----------
    headline:
        One line fit for a notification.
    confident:
        False during cold start, when the headline is necessarily provisional.
        Callers should present unconfident verdicts as observations rather than
        as advice.
    """

    headline: str
    confident: bool


def ordinal(n: int) -> str:
    """
    Render an integer with its English ordinal suffix.

    Parameters
    ----------
    n:
        A non-negative integer.

    Returns
    -------
    str
        "1st", "2nd", "3rd", "4th", "11th", "21st", "51st".

    Notes
    -----
    The 11-13 exception is handled before the units digit is consulted;
    omitting it yields "11st", "12nd", "13rd", which is the classic form of
    this bug and precisely the range a percentile lands in most often.
    """
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }".replace(" ", "")


def verdict(stats: PriceStats, current_minor: int | None) -> Verdict:
    """
    Render a PriceStats and a current price as a judgement.

    Parameters
    ----------
    stats:
        Output of summarise().
    current_minor:
        Today's best landed price, or None.

    Returns
    -------
    Verdict

    Notes
    -----
    The thresholds (15th, 35th, 65th percentiles) are conventions, not findings.
    They are stated here rather than buried so that an operator who disagrees can
    move them knowing exactly what they govern.
    """
    if current_minor is None:
        return Verdict("nothing available at any price this sweep", confident=True)

    if stats.n == 0:
        return Verdict(
            "first reading — no history yet; this becomes useful after about "
            f"{MIN_SAMPLES} sweeps",
            confident=False,
        )

    if stats.percentile is None:
        return Verdict(
            f"only {stats.n} of {MIN_SAMPLES} readings needed for a percentile; "
            f"cheapest seen so far is {(stats.minimum_minor or 0) / 100:.2f}",
            confident=False,
        )

    pct = stats.percentile
    if pct <= 15:
        band = "excellent — at or near the floor of the observed range"
    elif pct <= 35:
        band = "good — below the usual asking price"
    elif pct <= 65:
        band = "ordinary — this is roughly what it always costs"
    elif pct <= 85:
        band = "poor — dearer than usual"
    else:
        band = "bad — at or near the ceiling of the observed range"

    return Verdict(
        f"{ordinal(round(pct))} percentile over {stats.window_days} days "
        f"({stats.n} readings): {band}",
        confident=True,
    )
