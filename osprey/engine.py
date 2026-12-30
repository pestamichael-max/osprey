"""
osprey.engine — Orchestration of a sweep from sources to ledger.
===============================================================

Purpose
-------
Joins the other modules into the single operation the operator actually
performs: take a watch, interrogate its sources, evaluate what comes back,
write it down, and say what it means.

Design
------
The sweep is written to survive partial failure.  A watchlist naming twelve
dealers will, on any given week, include one that has changed platforms, one
that is briefly down, and one that has begun refusing the client.  An
orchestrator that aborts on the first of these produces nothing for the other
eleven, and the operator learns only that "it broke".  So: every source failure
is caught, counted, and carried into the sweep record, and the sweep proceeds.

Ordering within a sweep is source-by-source and sequential, not concurrent.
This is deliberate.  Concurrency would defeat the per-host rate limiting for no
benefit — the operator is not waiting on this; it runs from cron at four in the
morning.

Sources
-------
None beyond the modules it composes.
"""

from __future__ import annotations

from dataclasses import dataclass

from .fetch import Fetcher
from .history import PriceStats, Verdict, summarise, verdict
from .models import Candidate, RawOffer, Watch, WatchKind
from .rank import Economics, annotate_targets, evaluate
from .sources import build_source
from .store import Store


@dataclass(frozen=True, slots=True)
class SweepResult:
    """
    Everything one sweep produced, for reporting without a second database read.

    Attributes
    ----------
    watch:
        The watch swept.
    candidates:
        Ranked survivors, best first.
    rejections:
        (offer, reasons) for everything filtered out.  Retained for diagnosis.
    stats:
        Historical summary including the percentile, when computable.
    verdict:
        Plain-language reading.
    offers_seen:
        Total offers returned by all adapters before any filtering.
    sources_tried, sources_failed:
        Adapter counters.
    errors:
        (source_id, message) for each failed adapter.
    """

    watch: Watch
    candidates: list[Candidate]
    rejections: list[tuple[RawOffer, list[str]]]
    stats: PriceStats
    verdict: Verdict
    offers_seen: int
    sources_tried: int
    sources_failed: int
    errors: list[tuple[str, str]]

    def best(self) -> Candidate | None:
        """Return the top-ranked candidate, or None when nothing matched."""
        return self.candidates[0] if self.candidates else None


def sweep(
    store: Store,
    watch: Watch,
    *,
    fetcher: Fetcher | None = None,
    economics: Economics | None = None,
    window_days: int = 365,
    persist: bool = True,
) -> SweepResult:
    """
    Execute one full observation cycle for a watch.

    Parameters
    ----------
    store:
        Open Store for ledger writes and history reads.
    watch:
        The watch to sweep; must carry a watch_id.
    fetcher:
        Retriever to use.  Defaults to a fresh Fetcher bound to `store`, which
        enables conditional GET against previously stored validators.
    economics:
        Landed-cost assumptions.
    window_days:
        Trailing window for the historical percentile.
    persist:
        When False the ledger is left untouched.  Used by `--dry-run`, so that
        an operator tuning a matcher can iterate without polluting the price
        history with readings from a half-configured watch.

    Returns
    -------
    SweepResult

    Raises
    ------
    ValueError
        If the watch has no watch_id, since observations could not be attributed.

    Notes
    -----
    History is read *before* the current sweep's rows are written, so that
    today's reading is compared against the prior distribution rather than
    against a distribution it has just joined. Including the present value in
    its own reference population biases every percentile toward the middle, and
    the bias is largest exactly when the sample is smallest — that is, precisely
    when the operator is most likely to be misled.
    """
    if watch.watch_id is None:
        raise ValueError("watch must be persisted before sweeping")

    fetcher = fetcher or Fetcher(store=store)
    sweep_id = store.open_sweep(watch.watch_id)

    harvested: list[RawOffer] = []
    errors: list[tuple[str, str]] = []
    tried = failed = 0

    for spec in watch.sources:
        tried += 1
        try:
            source = build_source(spec)
        except ValueError as exc:
            failed += 1
            errors.append((spec, str(exc)))
            continue

        try:
            offers, error = source.collect(fetcher)
        except Exception as exc:  # noqa: BLE001 - one bad dealer must not end the sweep
            failed += 1
            errors.append((source.source_id, f"{type(exc).__name__}: {exc}"))
            continue

        if error:
            failed += 1
            errors.append((source.source_id, error))
        harvested.extend(offers)

    candidates, rejections = evaluate(watch, harvested, economics)
    candidates = annotate_targets(candidates, watch.target_minor)

    # Read history before writing, per the note above.
    prior = store.history(watch.watch_id, window_days=window_days)
    current = candidates[0].landed_minor if candidates else None
    stats = summarise(prior, current, window_days)
    reading = verdict(stats, current)

    if persist:
        store.record(sweep_id, watch.watch_id, candidates)

    store.close_sweep(
        sweep_id,
        sources_tried=tried,
        sources_failed=failed,
        offers_seen=len(harvested),
        offers_matched=len(candidates),
        error="; ".join(f"{s}: {m}" for s, m in errors) or None,
    )

    return SweepResult(
        watch=watch,
        candidates=candidates,
        rejections=rejections,
        stats=stats,
        verdict=reading,
        offers_seen=len(harvested),
        sources_tried=tried,
        sources_failed=failed,
        errors=errors,
    )


def rejection_summary(
    rejections: list[tuple[RawOffer, list[str]]], limit: int = 8
) -> list[tuple[str, int]]:
    """
    Tally rejection reasons, most common first.

    Parameters
    ----------
    rejections:
        As returned by evaluate().
    limit:
        Maximum distinct reasons to return.

    Returns
    -------
    list[tuple[str, int]]
        (reason, count) pairs.

    Notes
    -----
    This is the diagnostic that makes a silent watch legible.  "4,182 offers
    seen, 0 matched" is a mystery; "4,180 title did not match, 2 voltage
    unstated" is an instruction.
    """
    tally: dict[str, int] = {}
    for _, reasons in rejections:
        for reason in reasons:
            tally[reason] = tally.get(reason, 0) + 1
    return sorted(tally.items(), key=lambda kv: -kv[1])[:limit]
