"""
osprey.cli — Command-line interface.
====================================

Purpose
-------
The operator's whole surface: create watches, sweep them, read the results.

Design
------
Presentation is confined to this module.  Everything below it speaks in integer
minor units and enum members; only here are those rendered as dollars and
English.  The separation means the ranking and history logic can be tested
without asserting on formatted strings, and a future notifier or web view can be
written without disturbing anything.

Constraints on the command line are given as `--require key=value` pairs, with
values coerced by shape: "8" becomes an integer, "1.35" a float, "true"/"false"
a boolean, anything else a string.  Prefixes `min_` and `max_` are honoured by
the matcher, so `--require min_capacity_gb=8` reads naturally.

Sources
-------
argparse: https://docs.python.org/3/library/argparse.html
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from .engine import rejection_summary, sweep
from .models import Watch, WatchKind
from .rank import Economics
from .store import Store

DEFAULT_DB = Path.home() / ".osprey" / "osprey.db"


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #


def money(minor: int | float | None, currency: str = "USD") -> str:
    """
    Render integer minor units as a currency string.

    Parameters
    ----------
    minor:
        Amount in cents, or None.
    currency:
        ISO 4217 code; shown as a suffix for anything but USD.

    Returns
    -------
    str
        e.g. "$129.99", "—" for None, "€89.00 EUR" for other currencies.
    """
    if minor is None:
        return "—"
    symbol = "$" if currency == "USD" else ""
    suffix = "" if currency == "USD" else f" {currency}"
    return f"{symbol}{minor / 100:,.2f}{suffix}"


def coerce(text: str) -> Any:
    """
    Coerce a command-line constraint value to its natural Python type.

    Parameters
    ----------
    text:
        Right-hand side of a `key=value` pair.

    Returns
    -------
    Any
        bool for "true"/"false", int for integral digits, float where a decimal
        point is present, else the string unchanged.

    Notes
    -----
    Order matters: bool is tested first because bool is an int subclass and
    "true" would otherwise fall through to the string branch, silently producing
    a constraint that can never be satisfied.
    """
    lowered = text.strip().lower()
    if lowered in {"true", "yes", "1"} and not text.strip().isdigit():
        return True
    if lowered in {"false", "no"}:
        return False
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def parse_requirements(pairs: list[str]) -> dict[str, Any]:
    """
    Parse `--require key=value` arguments into a constraint mapping.

    Raises
    ------
    SystemExit
        On a malformed pair, with a message naming the offender.  Failing at
        watch creation is far preferable to a constraint set that silently
        matches nothing for a month.
    """
    out: dict[str, Any] = {}
    for pair in pairs or []:
        if "=" not in pair:
            sys.exit(f"malformed --require {pair!r}; expected key=value")
        key, _, value = pair.partition("=")
        out[key.strip()] = coerce(value)
    return out


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_init(args: argparse.Namespace) -> int:
    """Create the database and print its location and row counts."""
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    with Store(args.db) as store:
        print(f"initialised {args.db}")
        for table, count in store.counts().items():
            print(f"  {table:<14} {count}")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    """Create a watch of either kind."""
    kind = WatchKind.SPEC if args.kind == "spec" else WatchKind.EXACT
    constraints = parse_requirements(args.require)

    if kind is WatchKind.SPEC and not args.category:
        sys.exit("a spec watch requires --category (see `osprey categories`)")

    watch = Watch(
        name=args.name,
        kind=kind,
        query_terms=tuple(args.term or []),
        exclude_terms=tuple(args.exclude or []),
        category=args.category,
        constraints=constraints,
        unit_basis=args.unit_basis,
        target_minor=int(round(args.target * 100)) if args.target else None,
        sources=tuple(args.source or []),
    )

    with Store(args.db) as store:
        if store.find_watch(args.name):
            sys.exit(f"a watch named {args.name!r} already exists")
        watch_id = store.add_watch(watch)

    print(f"watch {watch_id}: {args.name} [{kind}]")
    if constraints:
        print("  constraints: " + ", ".join(f"{k}={v}" for k, v in constraints.items()))
    if not watch.sources:
        print("  warning: no sources named; this watch will observe nothing")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """Print all watches with their last sweep's outcome."""
    with Store(args.db) as store:
        watches = store.list_watches(include_inactive=args.all)
        if not watches:
            print("no watches; create one with `osprey add`")
            return 0
        for watch in watches:
            last = store.last_sweep(watch.watch_id or 0)
            when = last["started_at"] if last else "never"
            matched = last["offers_matched"] if last else 0
            target = money(watch.target_minor) if watch.target_minor else "—"
            print(
                f"[{watch.watch_id:>3}] {watch.name:<38} {str(watch.kind):<6} "
                f"target {target:>10}  last swept {when}  matched {matched}"
            )
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    """Sweep one watch or all active watches, then print each result."""
    economics = Economics(
        tax_rate=args.tax,
        assumed_shipping_minor=int(round(args.assume_shipping * 100)),
        free_shipping_threshold_minor=(
            int(round(args.free_over * 100)) if args.free_over else None
        ),
    )

    with Store(args.db) as store:
        if args.watch:
            watch = store.get_watch(args.watch)
            if watch is None:
                sys.exit(f"no watch with id {args.watch}")
            watches = [watch]
        else:
            watches = store.list_watches()

        if not watches:
            print("no active watches")
            return 0

        for watch in watches:
            result = sweep(
                store,
                watch,
                economics=economics,
                window_days=args.window,
                persist=not args.dry_run,
            )
            _print_result(result, verbose=args.verbose, limit=args.limit)
            print()
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """Print the most recent sweep's standings without touching the network."""
    with Store(args.db) as store:
        watch = store.get_watch(args.watch)
        if watch is None:
            sys.exit(f"no watch with id {args.watch}")

        rows = store.latest_observations(args.watch)
        if not rows:
            print(f"{watch.name}: no completed sweeps yet")
            return 0

        priced = [r for r in rows if r["landed_minor"] is not None]
        prior = store.history(args.watch, window_days=args.window)

        from .history import summarise, verdict  # local: presentation-time only

        current = min((r["landed_minor"] for r in priced), default=None)
        stats = summarise(prior, current, args.window)

        print(f"{watch.name}  [{watch.kind}]")
        print(f"  {verdict(stats, current).headline}")
        if stats.n:
            print(
                f"  window: low {money(stats.minimum_minor)} / "
                f"median {money(stats.median_minor)} / high {money(stats.maximum_minor)}"
            )
        print()
        for row in rows[: args.limit]:
            unit = (
                f"  {money(row['unit_minor'])}/{watch.unit_basis}"
                if row["unit_minor"] is not None and watch.unit_basis
                else ""
            )
            flag = " ~" if row["shipping_est"] else "  "
            print(f"  {money(row['landed_minor']):>10}{flag}{unit:<22} {row['title'][:64]}")
            print(f"             {row['url'][:96]}")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    """Print the raw price ledger for a watch, oldest first."""
    with Store(args.db) as store:
        watch = store.get_watch(args.watch)
        if watch is None:
            sys.exit(f"no watch with id {args.watch}")
        rows = store.history(args.watch, window_days=args.window)
        if not rows:
            print(f"{watch.name}: no priced in-stock observations in window")
            return 0
        print(f"{watch.name}: {len(rows)} readings over {args.window} days")
        for when, price in rows:
            print(f"  {when}  {money(price):>10}")
    return 0


def cmd_categories(args: argparse.Namespace) -> int:
    """List discovered profiles and the attributes each can produce."""
    from .profiles import LOAD_ERRORS
    from .specs import profiles as load

    found = load(reload=True)
    if LOAD_ERRORS:
        for message in LOAD_ERRORS:
            print(f"  ! profile error: {message}", file=sys.stderr)
    if not found:
        print("no profiles found; create one with `osprey profile new <name>`")
        return 0
    for name, profile in sorted(found.items()):
        print(f"{name:<16} {profile.description}")
        attributes = profile.attribute_names()
        if attributes:
            print(f"{'':<16} attributes: {', '.join(attributes)}")
        if profile.relations:
            rels = ", ".join(f"{k}={v}" for k, v in profile.relations.items())
            print(f"{'':<16} relations:  {rels}")
        if profile.quantity_attribute:
            print(f"{'':<16} quantity:   {profile.quantity_attribute}")
    return 0


def cmd_profile_new(args: argparse.Namespace) -> int:
    """Scaffold a new profile in the operator's profile directory."""
    from .profiles import USER_PROFILE_DIR, scaffold

    USER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    path = USER_PROFILE_DIR / f"{args.name}.toml"
    if path.exists() and not args.force:
        sys.exit(f"{path} already exists; pass --force to overwrite")
    path.write_text(scaffold(args.name), encoding="utf-8")
    print(f"created {path}")
    print("edit it, then check your rules with:")
    print(f'  osprey profile test {args.name} --title "some real vendor title"')
    return 0


def cmd_profile_test(args: argparse.Namespace) -> int:
    """
    Show what a profile extracts from given titles, and optionally whether
    those attributes satisfy a constraint set.

    This is the authoring loop.  Writing extraction rules blind and discovering
    their failures a fortnight later in a silent watch is how a general-purpose
    tool becomes an unused one; being able to paste three real vendor titles and
    see exactly what comes out is what makes a new domain tractable in minutes.
    """
    from .profiles import LOAD_ERRORS
    from .specs import extract, matches_constraints, profiles as load, quantity_of

    load(reload=True)
    for message in LOAD_ERRORS:
        print(f"  ! profile error: {message}", file=sys.stderr)

    constraints = parse_requirements(args.require)
    for title in args.title:
        specs = extract(title, args.name)
        print(f"\n  {title}")
        if not specs:
            print("    (nothing extracted)")
        for key, value in sorted(specs.items()):
            print(f"    {key:<18} {value!r}")
        quantity = quantity_of(specs, args.name)
        if quantity != 1.0:
            print(f"    {'[package quantity]':<18} {quantity}")
        if constraints:
            ok, reasons = matches_constraints(specs, constraints, args.name)
            print(f"    -> {'MATCHES' if ok else 'REJECTED'}")
            for reason in reasons:
                print(f"       · {reason}")
    return 0


def cmd_retire(args: argparse.Namespace) -> int:
    """Deactivate a watch, preserving its ledger."""
    with Store(args.db) as store:
        watch = store.get_watch(args.watch)
        if watch is None:
            sys.exit(f"no watch with id {args.watch}")
        store.retire_watch(args.watch)
        print(f"retired watch {args.watch}: {watch.name} (ledger preserved)")
    return 0


# --------------------------------------------------------------------------- #
# Result rendering
# --------------------------------------------------------------------------- #


def _print_result(result, *, verbose: bool, limit: int) -> None:
    """
    Render a SweepResult to stdout.

    Parameters
    ----------
    result:
        The SweepResult to display.
    verbose:
        When True, also print the rejection tally, which is the diagnostic that
        explains an empty result.
    limit:
        Maximum candidates to show.
    """
    watch = result.watch
    print(f"{watch.name}  [{watch.kind}]")
    print(
        f"  sources {result.sources_tried - result.sources_failed}/"
        f"{result.sources_tried} ok · {result.offers_seen} offers seen · "
        f"{len(result.candidates)} matched"
    )
    for source_id, message in result.errors:
        print(f"  ! {source_id}: {message}")

    print(f"  {result.verdict.headline}")
    if not result.verdict.confident:
        print("    (provisional — treat as an observation, not advice)")

    if not result.candidates:
        print("  nothing purchasable matched this watch")
    for candidate in result.candidates[:limit]:
        offer = candidate.offer
        unit = (
            f"  {money(candidate.unit_minor)}/{watch.unit_basis}"
            if candidate.unit_minor is not None and watch.unit_basis
            else ""
        )
        flag = " ~" if candidate.shipping_estimated else "  "
        # Condition is printed because it drives the ranking divisor.  Without
        # it a condition-penalised ordering — a cheap used unit sorted below a
        # dearer new one — reads as a sorting defect rather than as the
        # intended judgement.
        cond = "" if offer.condition.value == "new" else f" [{offer.condition.value}]"
        print(
            f"  {money(candidate.landed_minor, offer.currency):>10}{flag}{unit:<20} "
            f"{offer.title[:52]}{cond}"
        )
        print(f"             {offer.url[:100]}")
        for note in candidate.notes:
            print(f"             · {note}")

    if verbose and result.rejections:
        print(f"  rejected {len(result.rejections)}:")
        for reason, count in rejection_summary(result.rejections):
            print(f"    {count:>6}  {reason}")


# --------------------------------------------------------------------------- #
# Argument wiring
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    """Construct the full argument parser."""
    parser = argparse.ArgumentParser(
        prog="osprey",
        description="Acquisition watch: price history for named items, "
        "normalised unit cost for commodity specifications.",
    )
    parser.add_argument("--db", default=str(DEFAULT_DB), help="database path")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create the database")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("add", help="create a watch")
    p.add_argument("name", help="operator-facing label, must be unique")
    p.add_argument("--kind", choices=["exact", "spec"], default="exact")
    p.add_argument("--term", action="append", help="token that must appear in the title")
    p.add_argument("--exclude", action="append", help="token that disqualifies a title")
    p.add_argument("--category", help="spec category (see `osprey categories`)")
    p.add_argument("--require", action="append", help="constraint, key=value")
    p.add_argument("--unit-basis", dest="unit_basis", help="attribute for unit cost")
    p.add_argument("--target", type=float, help="alert threshold in major units")
    p.add_argument("--source", action="append", help="source spec; repeatable")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("list", help="list watches")
    p.add_argument("--all", action="store_true", help="include retired watches")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("refresh", help="sweep watches and record observations")
    p.add_argument("--watch", type=int, help="sweep only this watch id")
    p.add_argument("--tax", type=float, default=0.0, help="effective tax rate, e.g. 0.07")
    p.add_argument(
        "--assume-shipping", type=float, default=12.0,
        help="shipping assumed when undisclosed, in major units",
    )
    p.add_argument("--free-over", type=float, help="order value waiving assumed shipping")
    p.add_argument("--window", type=int, default=365, help="history window in days")
    p.add_argument("--limit", type=int, default=8, help="candidates to display")
    p.add_argument("--dry-run", action="store_true", help="do not write to the ledger")
    p.add_argument("--verbose", action="store_true", help="show rejection tally")
    p.set_defaults(func=cmd_refresh)

    p = sub.add_parser("report", help="show the last sweep without fetching")
    p.add_argument("watch", type=int)
    p.add_argument("--window", type=int, default=365)
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("history", help="print the price ledger for a watch")
    p.add_argument("watch", type=int)
    p.add_argument("--window", type=int, default=365)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("categories", help="list profiles and their attributes")
    p.set_defaults(func=cmd_categories)

    p = sub.add_parser("profile", help="author and test extraction profiles")
    psub = p.add_subparsers(dest="profile_command", required=True)

    q = psub.add_parser("list", help="same as `osprey categories`")
    q.set_defaults(func=cmd_categories)

    q = psub.add_parser("new", help="scaffold a profile for a new domain")
    q.add_argument("name")
    q.add_argument("--force", action="store_true")
    q.set_defaults(func=cmd_profile_new)

    q = psub.add_parser("test", help="show what a profile extracts from a title")
    q.add_argument("name")
    q.add_argument("--title", action="append", required=True,
                   help="a real vendor title; repeatable")
    q.add_argument("--require", action="append",
                   help="constraint to test, key=value")
    q.set_defaults(func=cmd_profile_test)

    p = sub.add_parser("retire", help="deactivate a watch, preserving its ledger")
    p.add_argument("watch", type=int)
    p.set_defaults(func=cmd_retire)

    return parser


def main(argv: list[str] | None = None) -> int:
    """
    Entry point.  Returns a process exit status.

    Notes
    -----
    BrokenPipeError is caught because the natural idiom for a long ledger is
    `osprey history 1 | head`, and `head` closes the pipe the moment it has
    what it wants.  Python's default is to let that surface as an unhandled
    traceback on stderr, which makes an entirely successful command look like a
    crash.  stdout is redirected to devnull before exiting so that the
    interpreter's own shutdown flush does not raise a second time.
    """
    try:
        args = build_parser().parse_args(argv)
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)
        return args.func(args)
    except BrokenPipeError:
        import os
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
