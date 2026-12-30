"""
osprey.profiles — Domain knowledge as data, not as code.
========================================================

Purpose
-------
Defines how a product title is turned into typed attributes, how those
attributes are tested against a constraint, and how quantities are normalised —
all declared in TOML files rather than written in Python.  Adding a new domain
is a matter of authoring a profile, not of editing this package.

Design
------
The first version of Osprey hardcoded two extractors, for memory and storage, in
a registry of Python callables.  That made the tool a *memory-and-storage* tool
wearing general-purpose clothing: every new domain required a source edit, a
release, and a test suite the operator could not extend.  This module replaces
that registry with a loader.

A profile declares four things:

  **attributes** — ordered extraction rules.  Each carries one or more regular
  expressions; the first that matches wins.  A pattern may bind several
  attributes at once through named groups, which is how compound facts are
  captured without special-casing them.  "16GB (2x8GB)" binds `modules` and
  `capacity_gb` in a single rule, and because that rule is declared *before* the
  bare-capacity rule, the compound reading takes precedence.  This ordering is
  the general form of what was previously a hand-written conditional.

  **relations** — how a constraint is satisfied by a value.  Equality is the
  default.  `downward_compatible` encodes the case where a lower value satisfies
  a higher requirement, which is true of DDR3L against a 1.5 V socket and true
  of a great many other tolerance-like specifications.  `upward_compatible` is
  its mirror.  Declaring the relation as data means the asymmetry lives beside
  the domain it describes, not in a global matcher.

  **derived** — attributes computed from extracted ones by arithmetic
  expression.  Evaluated through a whitelisted AST walker, never `eval`.

  **quantity_attribute** — which attribute counts the *items in the package*, so
  that unit-cost normalisation divides by the right denominator.  Previously
  `modules` was hardcoded in the ranking module, which meant a domain where
  packages come in dozens or metres or grams would have been silently misranked.

Types are declared and coerced: int, float, str, bool, enum.  An attribute whose
pattern matches but whose value will not coerce is treated as unextracted, on
the same principle applied throughout this package — a missing reading is
visible, a wrong one is not.

Sources
-------
tomllib (PEP 680, stdlib from 3.11): https://docs.python.org/3/library/tomllib.html
ast module, for the whitelisted expression evaluator:
    https://docs.python.org/3/library/ast.html
"""

from __future__ import annotations

import ast
import operator
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

# Profiles ship beside the package; operator profiles are discovered in
# ~/.osprey/profiles, which takes precedence so that a shipped profile can be
# overridden without modifying the installation.
BUILTIN_PROFILE_DIR = Path(__file__).with_name("profiles")
USER_PROFILE_DIR = Path.home() / ".osprey" / "profiles"

VALID_TYPES = {"int", "float", "str", "bool", "enum"}
VALID_RELATIONS = {"equal", "downward_compatible", "upward_compatible", "contains"}


class ProfileError(ValueError):
    """
    Raised when a profile is malformed.

    Carried as a distinct type so the CLI can report an authoring mistake as an
    authoring mistake rather than as an internal failure.  Profiles are written
    by operators, so their errors are user errors and deserve user-facing
    messages naming the file and the offending rule.
    """


# --------------------------------------------------------------------------- #
# Whitelisted arithmetic for derived attributes
# --------------------------------------------------------------------------- #

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Pow: operator.pow,
    ast.Mod: operator.mod,
}


def evaluate_expression(expression: str, variables: dict[str, Any]) -> Any:
    """
    Evaluate a derived-attribute expression against extracted attributes.

    Parameters
    ----------
    expression:
        Arithmetic over attribute names, e.g. "capacity_gb * modules".
    variables:
        Attribute values available as names.

    Returns
    -------
    Any
        The computed value, or None when any referenced name is absent or the
        arithmetic is undefined (division by zero).

    Raises
    ------
    ProfileError
        On syntax the whitelist forbids — attribute access, calls, subscripts,
        comprehensions, anything that could reach outside the expression.

    Notes
    -----
    `eval` is not used and must not be introduced.  Profiles are data files that
    an operator may fetch from a colleague or a repository, which makes them an
    untrusted input in exactly the way a downloaded configuration file is.  The
    AST is walked node by node and every construct outside the whitelist is
    refused, so the worst a hostile profile can do is compute a large number.
    """
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ProfileError(f"malformed expression {expression!r}: {exc}") from exc

    def walk(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)):
                return node.value
            raise ProfileError(f"non-numeric literal in expression: {node.value!r}")
        if isinstance(node, ast.Name):
            if node.id not in variables:
                raise KeyError(node.id)
            return variables[node.id]
        if isinstance(node, ast.BinOp):
            op = _BINOPS.get(type(node.op))
            if op is None:
                raise ProfileError(f"operator not permitted: {type(node.op).__name__}")
            return op(walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = walk(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        raise ProfileError(
            f"construct not permitted in expression: {type(node).__name__}"
        )

    try:
        return walk(tree)
    except KeyError:
        return None  # a referenced attribute was not extracted; not an error
    except ZeroDivisionError:
        return None


# --------------------------------------------------------------------------- #
# Compiled profile components
# --------------------------------------------------------------------------- #


def _coerce(value: str, type_name: str) -> Any:
    """
    Coerce a captured string to the attribute's declared type.

    Parameters
    ----------
    value:
        Raw captured text.
    type_name:
        One of VALID_TYPES.

    Returns
    -------
    Any
        The coerced value, or None if coercion fails — which is treated
        downstream as "not extracted" rather than as an error, so that one
        malformed listing does not abort a sweep.
    """
    text = value.strip()
    try:
        if type_name == "int":
            return int(round(float(text)))
        if type_name == "float":
            return float(text)
        if type_name == "bool":
            return text.lower() not in {"", "0", "false", "no"}
        return text
    except (ValueError, TypeError):
        return None


@dataclass(slots=True)
class Rule:
    """
    One extraction rule: a set of patterns that bind one or more attributes.

    Attributes
    ----------
    patterns:
        Compiled regular expressions, tried in order.  The first that matches
        supplies the values; later patterns are not consulted.  Ordering is the
        mechanism by which specific readings pre-empt general ones.
    binds:
        Attribute names this rule may produce.  Derived from the rule's named
        groups, or from `name` for a single-attribute rule.
    types:
        Declared type per bound attribute.
    scale:
        Multiplier applied to numeric captures, per attribute.  This is how unit
        conversion is declared rather than coded — a terabyte rule binds
        capacity_gb with scale 1000.
    present_value:
        When set, the rule is a *flag*: matching yields this constant rather
        than a captured group, and not matching yields its inverse for booleans.
    """

    patterns: list[re.Pattern]
    binds: list[str]
    types: dict[str, str]
    scale: dict[str, float] = field(default_factory=dict)
    present_value: Any = None

    def apply(self, text: str) -> dict[str, Any]:
        """
        Run this rule against a title and return whatever it binds.

        Returns
        -------
        dict[str, Any]
            Empty when no pattern matched, unless the rule declares a boolean
            flag, in which case a non-match yields False.  The distinction
            matters: a boolean attribute's absence *is* information ("this is
            not ECC memory"), whereas a numeric attribute's absence is not.
        """
        for pattern in self.patterns:
            match = pattern.search(text)
            if not match:
                continue

            if self.present_value is not None:
                return {self.binds[0]: self.present_value}

            groups = match.groupdict()
            out: dict[str, Any] = {}
            if groups and any(v is not None for v in groups.values()):
                for name, raw in groups.items():
                    if raw is None or name not in self.types:
                        continue
                    value = _coerce(raw, self.types[name])
                    if value is None:
                        continue
                    if name in self.scale and isinstance(value, (int, float)):
                        value = value * self.scale[name]
                        if self.types[name] == "int":
                            value = int(round(value))
                    out[name] = value
            elif match.groups():
                name = self.binds[0]
                value = _coerce(match.group(1), self.types[name])
                if value is not None:
                    if name in self.scale:
                        value = value * self.scale[name]
                        if self.types[name] == "int":
                            value = int(round(value))
                    out[name] = value
            return out

        # No pattern matched.  Booleans report False; everything else stays absent.
        if len(self.binds) == 1 and self.types.get(self.binds[0]) == "bool":
            return {self.binds[0]: False}
        return {}


@dataclass(slots=True)
class EnumRule:
    """
    Maps alternative spellings onto a canonical enumerated value.

    Attributes
    ----------
    name:
        Attribute produced.
    options:
        Canonical value -> compiled alternation of the spellings that mean it.
        Declaration order is significant: the first canonical value whose
        alternation matches wins, so more specific spellings must be declared
        before broader ones.

    Notes
    -----
    This exists because enumerated attributes are the commonest kind in retail
    titles and the messiest.  "SO-DIMM", "SODIMM", "so dimm", "laptop memory"
    and "notebook RAM" all denote one form factor, and no amount of type
    coercion will unify them — only a declared synonym table will.
    """

    name: str
    options: dict[str, re.Pattern]

    def apply(self, text: str) -> dict[str, Any]:
        """Return {name: canonical} for the first option that matches, else {}."""
        for canonical, pattern in self.options.items():
            if pattern.search(text):
                return {self.name: canonical}
        return {}


@dataclass(slots=True)
class Profile:
    """
    A complete domain description loaded from one TOML file.

    Attributes
    ----------
    name:
        Profile key, used as a watch's `--category`.
    description:
        Operator-facing summary, shown by `osprey profile list`.
    rules:
        Ordered extraction rules and enum rules.
    derived:
        (attribute name, expression) pairs, evaluated after extraction in
        declaration order so that a derived attribute may reference an earlier
        one.
    relations:
        Attribute -> relation name, governing constraint satisfaction.
    quantity_attribute:
        Attribute counting items per package, for unit-cost normalisation.
        None means one item per offer.
    source_path:
        Where the profile was loaded from, for diagnostics.
    """

    name: str
    description: str = ""
    rules: list[Rule | EnumRule] = field(default_factory=list)
    derived: list[tuple[str, str]] = field(default_factory=list)
    relations: dict[str, str] = field(default_factory=dict)
    quantity_attribute: str | None = None
    source_path: Path | None = None

    def extract(self, title: str) -> dict[str, Any]:
        """
        Extract every declared attribute from a product title.

        Parameters
        ----------
        title:
            Vendor title, verbatim.  Rules are applied to the raw text, since
            case-insensitivity is a per-pattern concern and punctuation such as
            the hyphen in "PC3-12800" is load-bearing.

        Returns
        -------
        dict[str, Any]
            Extracted and derived attributes.  Rules are applied in declaration
            order, and an attribute already bound by an earlier rule is not
            overwritten by a later one — which is what makes ordering an
            expression of precedence rather than an accident.
        """
        out: dict[str, Any] = {}
        for rule in self.rules:
            for key, value in rule.apply(title).items():
                if key not in out or out[key] is False:
                    out[key] = value

        # An unstated package quantity means one item.  This is the single
        # defaulting rule in the whole extraction path, and it is defensible
        # where others are not: every offer is an offer of at least one thing,
        # so the default asserts nothing the listing does not already imply.
        # It must be applied before derived expressions, which commonly
        # multiply by it.
        if self.quantity_attribute and self.quantity_attribute not in out:
            out[self.quantity_attribute] = 1

        for name, expression in self.derived:
            value = evaluate_expression(expression, out)
            if value is not None:
                out[name] = value
        return out

    def attribute_names(self) -> list[str]:
        """Return every attribute this profile can produce, for documentation."""
        names: list[str] = []
        for rule in self.rules:
            names.extend(rule.binds if isinstance(rule, Rule) else [rule.name])
        names.extend(name for name, _ in self.derived)
        return sorted(set(names))


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def _compile_patterns(raw: Any, where: str) -> list[re.Pattern]:
    """
    Compile a rule's pattern list, reporting authoring errors usefully.

    Raises
    ------
    ProfileError
        On a non-list, an empty list, or an uncompilable expression, naming the
        rule so the operator can find it.
    """
    patterns = raw if isinstance(raw, list) else [raw]
    if not patterns:
        raise ProfileError(f"{where}: no patterns declared")
    compiled: list[re.Pattern] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(str(pattern), re.IGNORECASE))
        except re.error as exc:
            raise ProfileError(f"{where}: bad pattern {pattern!r}: {exc}") from exc
    return compiled


def load_profile(path: Path) -> Profile:
    """
    Parse and compile a single profile file.

    Parameters
    ----------
    path:
        Path to a .toml profile.

    Returns
    -------
    Profile

    Raises
    ------
    ProfileError
        On any structural or type error, always naming the file.
    """
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"{path.name}: {exc}") from exc

    name = data.get("name") or path.stem
    profile = Profile(
        name=str(name),
        description=str(data.get("description", "")),
        quantity_attribute=data.get("quantity_attribute"),
        source_path=path,
    )

    for index, spec in enumerate(data.get("attributes", [])):
        where = f"{path.name}: attributes[{index}]"
        if not isinstance(spec, dict):
            raise ProfileError(f"{where}: not a table")

        attr_type = str(spec.get("type", "str"))
        if attr_type not in VALID_TYPES:
            raise ProfileError(
                f"{where}: unknown type {attr_type!r}; valid: {sorted(VALID_TYPES)}"
            )

        # Enumerated attributes carry a synonym map instead of patterns.
        if attr_type == "enum":
            attr_name = spec.get("name")
            if not attr_name:
                raise ProfileError(f"{where}: enum attribute requires a name")
            options_raw = spec.get("options")
            if not isinstance(options_raw, dict) or not options_raw:
                raise ProfileError(f"{where}: enum {attr_name!r} requires options")
            options: dict[str, re.Pattern] = {}
            for canonical, spellings in options_raw.items():
                alternation = "|".join(
                    f"(?:{s})" for s in (spellings if isinstance(spellings, list) else [spellings])
                )
                try:
                    options[canonical] = re.compile(alternation, re.IGNORECASE)
                except re.error as exc:
                    raise ProfileError(
                        f"{where}: enum option {canonical!r}: {exc}"
                    ) from exc
            profile.rules.append(EnumRule(name=str(attr_name), options=options))
            continue

        patterns = _compile_patterns(spec.get("patterns"), where)

        # A rule binds either its named groups, or the single attribute it names.
        group_names: list[str] = []
        for pattern in patterns:
            group_names.extend(pattern.groupindex.keys())
        group_names = list(dict.fromkeys(group_names))

        if group_names:
            binds = group_names
            types = {g: str(spec.get("types", {}).get(g, attr_type)) for g in binds}
            scale = {
                g: float(v) for g, v in (spec.get("scale") or {}).items() if g in binds
            }
        else:
            attr_name = spec.get("name")
            if not attr_name:
                raise ProfileError(
                    f"{where}: rule has no named groups, so it must declare a name"
                )
            binds = [str(attr_name)]
            types = {str(attr_name): attr_type}
            raw_scale = spec.get("scale")
            scale = (
                {str(attr_name): float(raw_scale)}
                if isinstance(raw_scale, (int, float))
                else {
                    k: float(v)
                    for k, v in (raw_scale or {}).items()
                    if k == str(attr_name)
                }
            )

        profile.rules.append(
            Rule(
                patterns=patterns,
                binds=binds,
                types=types,
                scale=scale,
                present_value=spec.get("present_value"),
            )
        )

    for index, spec in enumerate(data.get("derived", [])):
        where = f"{path.name}: derived[{index}]"
        if not isinstance(spec, dict) or "name" not in spec or "expression" not in spec:
            raise ProfileError(f"{where}: requires 'name' and 'expression'")
        # Parse now so a malformed expression is an authoring error, not a
        # surprise mid-sweep three weeks later.
        evaluate_expression(str(spec["expression"]), {})
        profile.derived.append((str(spec["name"]), str(spec["expression"])))

    for attribute, relation in (data.get("relations") or {}).items():
        if relation not in VALID_RELATIONS:
            raise ProfileError(
                f"{path.name}: relation {relation!r} for {attribute!r} unknown; "
                f"valid: {sorted(VALID_RELATIONS)}"
            )
        profile.relations[str(attribute)] = str(relation)

    return profile


def profile_dirs(extra: Iterable[Path] = ()) -> list[Path]:
    """Return the profile search path, operator directory taking precedence."""
    return [p for p in [*extra, USER_PROFILE_DIR, BUILTIN_PROFILE_DIR] if p.is_dir()]


def load_all(extra_dirs: Iterable[Path] = ()) -> dict[str, Profile]:
    """
    Discover and compile every profile on the search path.

    Returns
    -------
    dict[str, Profile]
        Keyed by profile name.  Earlier directories win, so an operator profile
        named `ram` shadows the shipped one entirely rather than merging with
        it — partial override would make the effective ruleset impossible to
        read off any single file.

    Notes
    -----
    A malformed profile is skipped rather than fatal, but the error is attached
    to the module-level LOAD_ERRORS list so the CLI can report it. One bad file
    in a profile directory must not render the tool unusable.
    """
    LOAD_ERRORS.clear()
    found: dict[str, Profile] = {}
    for directory in profile_dirs(extra_dirs):
        for path in sorted(directory.glob("*.toml")):
            try:
                profile = load_profile(path)
            except ProfileError as exc:
                LOAD_ERRORS.append(str(exc))
                continue
            found.setdefault(profile.name, profile)
    return found


LOAD_ERRORS: list[str] = []


TEMPLATE = '''\
# Osprey profile: {name}
#
# Rules are applied in declaration order.  An attribute bound by an earlier rule
# is not overwritten by a later one, so declare specific readings before general
# ones -- this is how a compound capture such as "16GB (2x8GB)" pre-empts the
# bare "16GB" reading.

name = "{name}"
description = "TODO: what this profile describes"

# Which attribute counts items per package, for unit-cost normalisation.
# Leave unset when one offer means one item.
# quantity_attribute = "modules"

# --- extraction ------------------------------------------------------------
# A rule binds either its regex named groups, or the single attribute it names.

# [[attributes]]
# name = "capacity_gb"
# type = "int"                       # int | float | str | bool | enum
# patterns = ["(\\\\d{{1,3}})\\\\s*gb"]
# scale = 1.0                        # multiplier, e.g. 1000 for TB -> GB

# Compound capture via named groups, declared BEFORE the simple rule above:
# [[attributes]]
# type = "int"
# patterns = ["(?P<count>\\\\d{{1,2}})\\\\s*[x]\\\\s*(?P<capacity_gb>\\\\d{{1,3}})\\\\s*gb"]

# Boolean flag: matching yields true, not matching yields false.
# [[attributes]]
# name = "ecc"
# type = "bool"
# patterns = ["\\\\becc\\\\b"]
# present_value = true

# Enumerated attribute with a synonym table.  Declaration order is precedence.
# [[attributes]]
# name = "form"
# type = "enum"
# [attributes.options]
# sodimm = ["so-?dimm", "laptop", "notebook"]
# udimm  = ["udimm", "desktop"]

# --- derived ---------------------------------------------------------------
# Arithmetic over extracted attributes.  Whitelisted AST, never eval.

# [[derived]]
# name = "total_gb"
# expression = "capacity_gb * modules"

# --- relations -------------------------------------------------------------
# How a constraint is satisfied.  Default is exact equality.
#   downward_compatible : a LOWER value satisfies a higher requirement
#   upward_compatible   : a HIGHER value satisfies a lower requirement
#   contains            : substring match

# [relations]
# voltage = "downward_compatible"
'''


def scaffold(name: str) -> str:
    """Return a commented starter profile for `osprey profile new`."""
    return TEMPLATE.format(name=name)
