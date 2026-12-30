"""
osprey.specs — Title matching and profile-driven constraint satisfaction.
========================================================================

Purpose
-------
Two jobs, both domain-agnostic: decide whether a vendor title is talking about
the thing a watch is watching, and decide whether the attributes extracted from
it satisfy the watch's constraints.

Design
------
This module previously carried a registry of hand-written Python extractors, one
per domain, which made Osprey a memory-and-storage tool in general-purpose
clothing.  Extraction now lives entirely in `osprey.profiles`, loaded from TOML,
and this module holds only what is genuinely universal:

  * **Title matching** — inclusion and exclusion tokens.  No domain knowledge.

  * **Constraint satisfaction** — comparison of extracted attributes against a
    required value, under a *relation* the profile declares.  The relation
    mechanism is what replaced the hardcoded voltage rule.  Previously
    `matches_constraints` contained a branch that knew DDR3L is dual-voltage;
    that fact now lives in ram.toml beside the domain it describes, and this
    module knows only that some attributes satisfy downward and some upward.

Two principles are preserved from the earlier version because they are
domain-independent and load-bearing:

  1. **Absence is not satisfaction.**  An attribute the title did not state does
     not satisfy a constraint on it.  The opposite policy manufactures matches
     out of vendors' terseness.

  2. **Every failed predicate is reported, not just the first.**  A candidate
     failing on three counts is diagnostically different from one failing on a
     single unstated attribute, and the operator should be able to see which.

Sources
-------
Extraction grammar and relation semantics: osprey/profiles.py
"""

from __future__ import annotations

import re
from typing import Any

from .profiles import Profile, load_all

# --------------------------------------------------------------------------- #
# Title normalisation and matching
# --------------------------------------------------------------------------- #

_PUNCT = re.compile(r"[^\w\s.+-]")
_WS = re.compile(r"\s+")


def normalise_title(title: str) -> str:
    """
    Case-fold and strip punctuation from a title for token matching.

    Parameters
    ----------
    title:
        Vendor product title, verbatim.

    Returns
    -------
    str
        Lowercased, punctuation-reduced, whitespace-collapsed text.

    Notes
    -----
    Period, plus and hyphen survive, because they are semantically load-bearing
    across many domains at once: "TD-3", "PC3-12800", "1.35V", "f/2.8", "M.2",
    "A+" would all be mangled by an indiscriminate strip.
    """
    return _WS.sub(" ", _PUNCT.sub(" ", title.lower())).strip()


def title_matches(
    title: str, include: tuple[str, ...], exclude: tuple[str, ...]
) -> bool:
    """
    Test whether a title contains all `include` tokens and no `exclude` token.

    Parameters
    ----------
    title:
        Raw vendor title.
    include:
        Tokens that must all be present, matched as contiguous substrings of
        the normalised title so that multi-word phrases work.
    exclude:
        Tokens whose presence disqualifies the candidate.

    Returns
    -------
    bool

    Notes
    -----
    Exclusion earns its keep in every domain, not merely the illustrative ones.
    Any search term specific enough to name a product is also, invariably,
    printed on that product's accessories, spare parts, manuals and carrying
    cases — all of which are cheaper than the thing itself and will therefore
    dominate a cost-ranked list unless excluded.
    """
    haystack = normalise_title(title)
    for token in exclude:
        if normalise_title(token) in haystack:
            return False
    for token in include:
        if normalise_title(token) not in haystack:
            return False
    return True


# --------------------------------------------------------------------------- #
# Profile access
# --------------------------------------------------------------------------- #

_CACHE: dict[str, Profile] | None = None


def profiles(reload: bool = False) -> dict[str, Profile]:
    """
    Return every available profile, loading them once per process.

    Parameters
    ----------
    reload:
        Force a re-scan of the profile directories.  Used by the CLI's profile
        authoring commands, where the operator edits a file and expects the next
        command to see the change.

    Returns
    -------
    dict[str, Profile]
        Keyed by profile name.
    """
    global _CACHE
    if _CACHE is None or reload:
        _CACHE = load_all()
    return _CACHE


def get_profile(name: str | None) -> Profile | None:
    """Return the named profile, or None when absent or unnamed."""
    return profiles().get(name) if name else None


def extract(title: str, category: str | None) -> dict[str, Any]:
    """
    Extract attributes from a title using the named profile.

    Parameters
    ----------
    title:
        Vendor product title.
    category:
        Profile name.  An unknown or absent name yields no attributes, which
        degrades a SPEC watch to pure title matching rather than failing it —
        the tool remains usable on day one in a domain nobody has profiled yet.

    Returns
    -------
    dict[str, Any]
    """
    profile = get_profile(category)
    return profile.extract(title) if profile else {}


def quantity_of(specs: dict[str, Any], category: str | None) -> float:
    """
    Return how many items a package contains, per the profile's declaration.

    Parameters
    ----------
    specs:
        Extracted attributes.
    category:
        Profile name.

    Returns
    -------
    float
        The value of the profile's `quantity_attribute`, or 1.0 when the
        profile declares none.

    Notes
    -----
    This exists so that unit-cost normalisation in rank.py need not know what
    counts as a quantity in any given domain.  Previously `modules` — a memory
    concept — was written into the ranking arithmetic, which would have silently
    misranked any domain whose packages come in pairs, dozens, metres, or grams.
    """
    profile = get_profile(category)
    if profile is None or not profile.quantity_attribute:
        return 1.0
    value = specs.get(profile.quantity_attribute)
    return float(value) if isinstance(value, (int, float)) and value > 0 else 1.0


# --------------------------------------------------------------------------- #
# Constraint satisfaction
# --------------------------------------------------------------------------- #


def _satisfies(offered: Any, required: Any, relation: str) -> bool:
    """
    Test one attribute against one requirement under a declared relation.

    Parameters
    ----------
    offered:
        Extracted value, or None when the title did not state it.
    required:
        The watch's required value.
    relation:
        One of the relations in profiles.VALID_RELATIONS.

    Returns
    -------
    bool

    Notes
    -----
    `None` never satisfies anything, under any relation.  This is the general
    form of the rule that kept 1.5 V DIMMs out of a 1.35 V watch, and it holds
    in every domain: a specification the vendor declined to state is not a
    specification the operator may rely on.

    `downward_compatible` means a lower value satisfies a higher requirement —
    the DDR3L case, and equally a tighter tolerance, a lower operating voltage,
    a shorter response time.  `upward_compatible` is its mirror, for capacities,
    ratings and throughputs where more is acceptable.
    """
    if offered is None:
        return False

    if relation == "contains":
        return str(required).lower() in str(offered).lower()

    if relation in {"downward_compatible", "upward_compatible"}:
        try:
            offered_n, required_n = float(offered), float(required)
        except (TypeError, ValueError):
            return False
        if abs(offered_n - required_n) < 1e-9:
            return True
        return (
            offered_n < required_n
            if relation == "downward_compatible"
            else offered_n > required_n
        )

    # Default: equality, case-insensitive for strings, exact otherwise.
    if isinstance(required, str) and isinstance(offered, str):
        return offered.lower() == required.lower()
    if isinstance(required, bool):
        return bool(offered) is required
    return offered == required


def matches_constraints(
    specs: dict[str, Any],
    constraints: dict[str, Any],
    category: str | None = None,
) -> tuple[bool, list[str]]:
    """
    Test extracted attributes against a watch's constraint set.

    Parameters
    ----------
    specs:
        Output of extract().
    constraints:
        Attribute name to required value.  Three forms are honoured:
          * plain value          — satisfaction under the profile's relation
          * "min_<attr>": value  — extracted value must be >= value
          * "max_<attr>": value  — extracted value must be <= value
    category:
        Profile name, consulted for declared relations.  When absent, every
        constraint is tested under plain equality.

    Returns
    -------
    tuple[bool, list[str]]
        (satisfied, reasons).  `reasons` enumerates every failed predicate.
    """
    profile = get_profile(category)
    relations = profile.relations if profile else {}
    reasons: list[str] = []

    for key, required in constraints.items():
        if key.startswith(("min_", "max_")):
            attr, is_min = key[4:], key.startswith("min_")
            actual = specs.get(attr)
            bound = ">=" if is_min else "<="
            if actual is None:
                reasons.append(f"{attr} unstated (needed {bound} {required})")
            elif (actual < required) if is_min else (actual > required):
                reasons.append(f"{attr} {actual} {'<' if is_min else '>'} {required}")
            continue

        actual = specs.get(key)
        relation = relations.get(key, "equal")

        if _satisfies(actual, required, relation):
            continue

        if actual is None:
            reasons.append(f"{key} unstated (needed {required})")
        elif relation in {"downward_compatible", "upward_compatible"}:
            reasons.append(f"{key} {actual} incompatible with {required}")
        else:
            reasons.append(f"{key} is {actual}, wanted {required}")

    return (not reasons, reasons)


def category_descriptions() -> dict[str, str]:
    """Return available profile names mapped to their descriptions, for the CLI."""
    return {name: profile.description for name, profile in profiles().items()}
