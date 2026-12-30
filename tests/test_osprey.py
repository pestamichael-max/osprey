"""
tests.test_osprey — Offline verification of the whole pipeline.
==============================================================

Purpose
-------
Exercises extraction, spec matching, ranking, history, and persistence without
touching the network, using saved fixtures and an injected transport.

Design
------
Every test that would otherwise perform I/O receives a fake.  The Fetcher takes
a Transport callable, so the HTTP tests assert on real Fetcher behaviour —
conditional headers, robots handling, 304 semantics — against a scripted
transport rather than a live host.  This is the reason Transport is a parameter
rather than an import.

Cases are chosen for the failures that actually occur in the wild:
  * '</script>' inside a JSON-LD string value, which defeats regex extraction
  * European decimal separators, which silently turn $1,299 into $1.30
  * StrikethroughPrice, which records a sale item at list price
  * kit quantities ("16GB (2x8GB)"), the commonest memory-scraper error
  * DDR3 vs DDR3L voltage, where the compatibility relation is asymmetric
  * unstated attributes, which must fail constraints rather than pass them

Run with: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from osprey.engine import rejection_summary, sweep
from osprey.fetch import Fetcher, Response
from osprey.history import MIN_SAMPLES, percentile_of, summarise, verdict
from osprey.jsonld import offers_from_document, parse_price_minor
from osprey.models import Availability, Condition, RawOffer, Watch, WatchKind
from osprey.rank import Economics, evaluate, landed_cost
from osprey.sources import FixtureFile, build_source
from osprey.specs import extract, matches_constraints, title_matches
from osprey.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------------- #
# Price coercion
# --------------------------------------------------------------------------- #


class TestPriceParsing(unittest.TestCase):
    """parse_price_minor must never guess and never silently misread."""

    def test_plain_decimal(self):
        self.assertEqual(parse_price_minor("149.00"), 14900)
        self.assertEqual(parse_price_minor(149), 14900)
        self.assertEqual(parse_price_minor(149.5), 14950)

    def test_us_thousands_separator(self):
        self.assertEqual(parse_price_minor("1,299.00"), 129900)
        self.assertEqual(parse_price_minor("$1,299.00"), 129900)

    def test_european_separators(self):
        """The rightmost of '.' and ',' is the decimal mark."""
        self.assertEqual(parse_price_minor("1.299,00"), 129900)
        self.assertEqual(parse_price_minor("1.299,50"), 129950)

    def test_comma_decimal_alone(self):
        self.assertEqual(parse_price_minor("89,99"), 8999)

    def test_comma_thousands_alone(self):
        self.assertEqual(parse_price_minor("1,299"), 129900)

    def test_unparseable_returns_none(self):
        for bad in (None, "", "call for price", "—", True, False):
            self.assertIsNone(parse_price_minor(bad), msg=repr(bad))


# --------------------------------------------------------------------------- #
# JSON-LD extraction
# --------------------------------------------------------------------------- #


class TestJsonLdExtraction(unittest.TestCase):
    """The generic extractor must survive real-world markup pathologies."""

    def test_graph_traversal_and_multiple_blocks(self):
        """
        The @graph wrapper must be traversed, and a second JSON-LD block on the
        same page must also be read rather than the first winning outright.
        """
        html = (FIXTURES / "synth_dealer.html").read_text()
        offers = offers_from_document(html, "fixture:synth")
        titles = [o.title for o in offers]
        self.assertEqual(len(offers), 2)
        self.assertTrue(any("TD-3-BK" in t for t in titles))
        self.assertTrue(any("Decal Set" in t for t in titles))

    def test_escaped_solidus_and_entities_survive(self):
        """
        The JSON-escaped '<\\/script>' is the form valid documents use to embed
        a script terminator; it must not truncate the block.  A literal,
        unescaped '</script>' is unrecoverable in any conformant parser and is
        deliberately not claimed as handled.
        """
        html = (FIXTURES / "synth_dealer.html").read_text()
        decal = next(
            o for o in offers_from_document(html, "s") if "Decal" in o.title
        )
        self.assertIn("/script", decal.title)   # escaped terminator preserved
        self.assertIn("&", decal.title)          # \u0026 decoded
        self.assertEqual(decal.price_minor, 1199)

    def test_offer_fields(self):
        html = (FIXTURES / "synth_dealer.html").read_text()
        synth = next(o for o in offers_from_document(html, "s") if "TD-3-BK" in o.title)
        self.assertEqual(synth.price_minor, 14900)
        self.assertEqual(synth.availability, Availability.IN_STOCK)
        self.assertEqual(synth.condition, Condition.NEW)
        self.assertEqual(synth.shipping_minor, 0)  # explicitly disclosed as free
        self.assertEqual(synth.mpn, "TD-3-BK")

    def test_strikethrough_price_is_ignored(self):
        """The active price wins; the pre-sale list price must not be recorded."""
        html = (FIXTURES / "dealer_b.html").read_text()
        offer = offers_from_document(html, "b")[0]
        self.assertEqual(offer.price_minor, 12850)
        self.assertEqual(offer.condition, Condition.USED)

    def test_aggregate_offer_uses_low_price(self):
        html = (FIXTURES / "dealer_c_aggregate.html").read_text()
        offer = offers_from_document(html, "c")[0]
        self.assertEqual(offer.price_minor, 129900)
        self.assertTrue(offer.attributes.get("aggregate"))

    def test_page_without_structured_data(self):
        offers = offers_from_document("<html><body>$99</body></html>", "x")
        self.assertEqual(offers, [])


# --------------------------------------------------------------------------- #
# Spec extraction and matching
# --------------------------------------------------------------------------- #


class TestSpecExtraction(unittest.TestCase):
    """Title-derived attributes, with the memory traps made explicit."""

    def test_single_sodimm(self):
        specs = extract("Crucial 8GB DDR3L-1600 SODIMM PC3L-12800 1.35V Laptop Memory", "ram")
        self.assertEqual(specs["ddr_gen"], 3)
        self.assertEqual(specs["capacity_gb"], 8)
        self.assertEqual(specs["modules"], 1)
        self.assertEqual(specs["speed_mts"], 1600)
        self.assertEqual(specs["voltage"], 1.35)
        self.assertEqual(specs["form"], "sodimm")
        self.assertFalse(specs["ecc"])

    def test_kit_capacity_is_per_module(self):
        """'16GB (2 x 8GB)' is two 8GB modules, not a 16GB module."""
        specs = extract("Kingston 16GB (2 x 8GB) DDR3L-1600 SO-DIMM PC3L-12800 Kit", "ram")
        self.assertEqual(specs["capacity_gb"], 8)
        self.assertEqual(specs["modules"], 2)
        self.assertEqual(specs["total_gb"], 16)

    def test_pc3_bandwidth_to_transfer_rate(self):
        """PC3-10600 is DDR3-1333, not DDR3-1325."""
        specs = extract("Hynix 8GB PC3L-10600R ECC Registered", "ram")
        self.assertEqual(specs["speed_mts"], 1333)
        self.assertTrue(specs["ecc"])
        self.assertTrue(specs["registered"])

    def test_low_voltage_inferred_from_l_suffix(self):
        specs = extract("Micron 8GB DDR3L SODIMM", "ram")
        self.assertEqual(specs["voltage"], 1.35)

    def test_voltage_absent_when_unmarked(self):
        specs = extract("Generic 8GB DDR3 1600MHz SODIMM", "ram")
        self.assertNotIn("voltage", specs)

    def test_storage_terabyte_normalisation(self):
        specs = extract("Samsung 2TB NVMe M.2 SSD", "storage")
        self.assertEqual(specs["capacity_gb"], 2000)
        self.assertEqual(specs["interface"], "nvme")


class TestConstraints(unittest.TestCase):
    """
    Relations are declared by the profile, not known to the matcher.

    The voltage asymmetry is asserted through the `ram` profile rather than
    against a hardcoded branch, which is the whole point of the change: the
    matcher itself knows only "downward" and "upward", and the fact that DDR3L
    is dual-voltage lives in ram.toml beside the domain it describes.
    """

    def test_relation_comes_from_the_profile(self):
        ok, _ = matches_constraints({"voltage": 1.35}, {"voltage": 1.5}, "ram")
        self.assertTrue(ok)

    def test_without_a_profile_the_relation_defaults_to_equality(self):
        """
        The same values, with no domain named, must NOT satisfy.  A relation is
        a claim about a domain; asserting one absent that domain would be the
        matcher inventing physics.
        """
        ok, _ = matches_constraints({"voltage": 1.35}, {"voltage": 1.5})
        self.assertFalse(ok)

    def test_high_voltage_fails_low_requirement(self):
        """Plain DDR3 at 1.5V does not satisfy a 1.35V machine."""
        ok, reasons = matches_constraints({"voltage": 1.5}, {"voltage": 1.35}, "ram")
        self.assertFalse(ok)
        self.assertIn("incompatible", reasons[0])

    def test_upward_compatible_is_the_mirror(self):
        from osprey.specs import _satisfies
        self.assertTrue(_satisfies(64, 32, "upward_compatible"))
        self.assertFalse(_satisfies(16, 32, "upward_compatible"))
        self.assertTrue(_satisfies(32, 32, "upward_compatible"))

    def test_unstated_never_satisfies_under_any_relation(self):
        from osprey.specs import _satisfies
        for relation in ("equal", "downward_compatible", "upward_compatible",
                         "contains"):
            self.assertFalse(_satisfies(None, 1.35, relation), msg=relation)
        ok, reasons = matches_constraints({"capacity_gb": 8}, {"voltage": 1.35}, "ram")
        self.assertFalse(ok)
        self.assertIn("unstated", reasons[0])

    def test_min_and_max_prefixes(self):
        specs = {"capacity_gb": 8}
        self.assertTrue(matches_constraints(specs, {"min_capacity_gb": 4})[0])
        self.assertFalse(matches_constraints(specs, {"min_capacity_gb": 16})[0])
        self.assertTrue(matches_constraints(specs, {"max_capacity_gb": 8})[0])

    def test_all_failures_are_reported(self):
        ok, reasons = matches_constraints(
            {"form": "udimm", "capacity_gb": 4}, {"form": "sodimm", "capacity_gb": 8}
        )
        self.assertFalse(ok)
        self.assertEqual(len(reasons), 2)


class TestTitleMatching(unittest.TestCase):
    """Exclusion is what keeps accessories out of a synthesiser watch."""

    def test_include_all_tokens(self):
        self.assertTrue(title_matches("Behringer TD-3-BK Synthesizer", ("td-3",), ()))
        self.assertFalse(title_matches("Behringer TD-3-BK", ("td-3", "moog"), ()))

    def test_exclusion_disqualifies(self):
        self.assertFalse(
            title_matches("Behringer TD-3 Dust Cover", ("td-3",), ("cover", "decal"))
        )


# --------------------------------------------------------------------------- #
# Ranking economics
# --------------------------------------------------------------------------- #


class TestLandedCost(unittest.TestCase):
    """Comparisons are only meaningful on landed cost."""

    def test_disclosed_shipping_is_used(self):
        offer = RawOffer("s", "u", "t", price_minor=3400, shipping_minor=900)
        cost, estimated = landed_cost(offer, Economics())
        self.assertEqual(cost, 4300)
        self.assertFalse(estimated)

    def test_undisclosed_shipping_is_estimated_and_flagged(self):
        offer = RawOffer("s", "u", "t", price_minor=3900)
        cost, estimated = landed_cost(offer, Economics(assumed_shipping_minor=1200))
        self.assertEqual(cost, 5100)
        self.assertTrue(estimated)

    def test_free_shipping_threshold(self):
        offer = RawOffer("s", "u", "t", price_minor=9000)
        cost, _ = landed_cost(
            offer, Economics(free_shipping_threshold_minor=7500)
        )
        self.assertEqual(cost, 9000)

    def test_tax_applies_to_goods_only(self):
        offer = RawOffer("s", "u", "t", price_minor=10000, shipping_minor=1000)
        cost, _ = landed_cost(offer, Economics(tax_rate=0.10))
        self.assertEqual(cost, 10000 + 1000 + 1000)

    def test_unpriced_offer_is_unrankable(self):
        cost, _ = landed_cost(RawOffer("s", "u", "t"), Economics())
        self.assertIsNone(cost)


class TestEvaluation(unittest.TestCase):
    """End-to-end filtering and ordering against the mixed RAM catalog."""

    def setUp(self):
        offers, error = FixtureFile(str(FIXTURES / "ram_catalog.json")).collect(None)
        self.assertIsNone(error)
        self.offers = offers

    def test_catalog_expands_variants(self):
        """The TD-3 entry has two variants; both must appear."""
        td3 = [o for o in self.offers if "TD-3" in o.title]
        self.assertEqual(len(td3), 2)
        self.assertEqual(
            {o.availability for o in td3},
            {Availability.IN_STOCK, Availability.OUT_OF_STOCK},
        )

    def test_spec_watch_excludes_wrong_form_and_voltage(self):
        watch = Watch(
            watch_id=1,
            name="DDR3L SO-DIMM 8GB",
            kind=WatchKind.SPEC,
            query_terms=("ddr3",),
            category="ram",
            constraints={
                "ddr_gen": 3, "form": "sodimm", "capacity_gb": 8,
                "voltage": 1.35, "ecc": False,
            },
            unit_basis="capacity_gb",
        )
        candidates, rejections = evaluate(watch, self.offers)
        titles = [c.offer.title for c in candidates]

        # Survivors: Crucial 8GB DDR3L, Kingston 2x8GB DDR3L kit.
        self.assertEqual(len(candidates), 2)
        self.assertTrue(all("DDR3L" in t for t in titles))
        # Excluded for cause:
        rejected_titles = " ".join(o.title for o, _ in rejections)
        self.assertIn("UDIMM", rejected_titles)      # wrong form factor
        self.assertIn("Generic", rejected_titles)    # 1.5V
        self.assertIn("ECC", rejected_titles)        # ECC excluded
        self.assertIn("4GB", rejected_titles)        # wrong capacity

    def test_out_of_stock_is_rejected_not_ranked(self):
        watch = Watch(
            watch_id=1, name="w", kind=WatchKind.SPEC, query_terms=("ddr3l",),
            category="ram", constraints={"capacity_gb": 8},
        )
        candidates, rejections = evaluate(watch, self.offers)
        self.assertNotIn(
            "Micron", " ".join(c.offer.title for c in candidates)
        )
        self.assertIn("out of stock", [r for _, rs in rejections for r in rs])

    def test_kit_unit_cost_divides_by_module_count(self):
        """
        A 2x8GB kit at $49 must price at ~$3.06/GB, not ~$6.12/GB.
        With $12 assumed shipping: (4900 + 1200) / (8 * 2) = 381.25 cents/GB.
        """
        watch = Watch(
            watch_id=1, name="w", kind=WatchKind.SPEC, query_terms=("kingston",),
            category="ram", constraints={}, unit_basis="capacity_gb",
        )
        candidates, _ = evaluate(watch, self.offers)
        kit = candidates[0]
        self.assertEqual(kit.specs["modules"], 2)
        self.assertAlmostEqual(kit.unit_minor, (4900 + 1200) / 16, places=2)

    def test_ranking_prefers_lower_unit_cost(self):
        watch = Watch(
            watch_id=1, name="w", kind=WatchKind.SPEC, query_terms=("ddr3l", "sodimm"),
            exclude_terms=("ecc",), category="ram",
            constraints={"voltage": 1.35, "form": "sodimm"},
            unit_basis="capacity_gb",
        )
        candidates, _ = evaluate(watch, self.offers)
        units = [c.unit_minor for c in candidates]
        self.assertEqual(units, sorted(units))

    def test_used_condition_is_penalised(self):
        """A used item must be materially cheaper to outrank a new one."""
        new = RawOffer("s", "u1", "Widget", price_minor=10000,
                       shipping_minor=0, condition=Condition.NEW,
                       availability=Availability.IN_STOCK)
        used = RawOffer("s", "u2", "Widget", price_minor=9500,
                        shipping_minor=0, condition=Condition.USED,
                        availability=Availability.IN_STOCK)
        watch = Watch(watch_id=1, name="w", kind=WatchKind.EXACT,
                      query_terms=("widget",))
        candidates, _ = evaluate(watch, [new, used])
        self.assertEqual(candidates[0].offer.url, "u1")  # new wins despite $5 more


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


class TestHistory(unittest.TestCase):
    """Percentile semantics, including the refusal to answer prematurely."""

    def test_midrank_percentile(self):
        population = [100, 100, 200, 300]
        self.assertEqual(percentile_of(100, population), 25.0)   # 0 below, 2 tied
        self.assertEqual(percentile_of(300, population), 87.5)   # 3 below, 1 tied
        self.assertEqual(percentile_of(50, population), 0.0)

    def test_percentile_suppressed_below_min_samples(self):
        obs = [("t", 100 + i) for i in range(MIN_SAMPLES - 1)]
        stats = summarise(obs, 100, 365)
        self.assertIsNone(stats.percentile)
        self.assertFalse(verdict(stats, 100).confident)

    def test_percentile_reported_at_threshold(self):
        obs = [("t", 10000 + i * 100) for i in range(MIN_SAMPLES)]
        stats = summarise(obs, 10000, 365)
        self.assertIsNotNone(stats.percentile)
        self.assertTrue(verdict(stats, 10000).confident)
        self.assertIn("excellent", verdict(stats, 10000).headline)

    def test_median_not_mean(self):
        """One deep promotional excursion must not move the central figure."""
        obs = [("t", 10000)] * 20 + [("t", 100)]
        stats = summarise(obs, 10000, 365)
        self.assertEqual(stats.median_minor, 10000)
        self.assertEqual(stats.minimum_minor, 100)

    def test_empty_history_is_not_an_error(self):
        stats = summarise([], 5000, 365)
        self.assertEqual(stats.n, 0)
        self.assertIn("first reading", verdict(stats, 5000).headline)


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #


class TestStore(unittest.TestCase):
    """Schema constraints and the append-only guarantee."""

    def setUp(self):
        self.store = Store(":memory:")

    def tearDown(self):
        self.store.close()

    def test_watch_round_trip(self):
        watch = Watch(
            name="TD-3", kind=WatchKind.EXACT, query_terms=("td-3",),
            exclude_terms=("cover",), target_minor=12000,
            sources=("fixture:a.html",),
        )
        watch_id = self.store.add_watch(watch)
        loaded = self.store.get_watch(watch_id)
        self.assertEqual(loaded.name, "TD-3")
        self.assertEqual(loaded.query_terms, ("td-3",))
        self.assertEqual(loaded.exclude_terms, ("cover",))
        self.assertEqual(loaded.target_minor, 12000)

    def test_duplicate_name_rejected(self):
        import sqlite3
        self.store.add_watch(Watch(name="dup", kind=WatchKind.EXACT))
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_watch(Watch(name="dup", kind=WatchKind.EXACT))

    def test_spec_watch_requires_category(self):
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_watch(Watch(name="bad", kind=WatchKind.SPEC))

    def test_observation_ledger_is_append_only(self):
        import sqlite3
        from osprey.models import Candidate
        watch_id = self.store.add_watch(Watch(name="w", kind=WatchKind.EXACT))
        sweep_id = self.store.open_sweep(watch_id)
        self.store.record(sweep_id, watch_id, [
            Candidate(offer=RawOffer("s", "u", "t", price_minor=100),
                      landed_minor=100)
        ])
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute("UPDATE observation SET landed_minor = 1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute("DELETE FROM observation")

    def test_retire_preserves_ledger(self):
        watch_id = self.store.add_watch(Watch(name="w", kind=WatchKind.EXACT))
        self.store.retire_watch(watch_id)
        self.assertEqual(self.store.list_watches(), [])
        self.assertEqual(len(self.store.list_watches(include_inactive=True)), 1)


# --------------------------------------------------------------------------- #
# Fetcher
# --------------------------------------------------------------------------- #


class TestFetcher(unittest.TestCase):
    """HTTP disciplines, verified against a scripted transport."""

    def setUp(self):
        self.store = Store(":memory:")
        self.calls: list[tuple[str, dict]] = []

    def tearDown(self):
        self.store.close()

    def _transport(self, status=200, body=b"<html></html>", headers=None):
        def transport(url, hdrs, timeout):
            self.calls.append((url, dict(hdrs)))
            return status, headers or {"etag": '"abc"'}, body
        return transport

    def test_user_agent_is_honest(self):
        fetcher = Fetcher(self.store, self._transport(), respect_robots=False,
                          sleeper=lambda _: None)
        fetcher.get("https://example.invalid/p")
        _, headers = self.calls[0]
        from osprey import __version__
        self.assertIn(f"Osprey/{__version__} ", headers["User-Agent"])

    def test_validators_are_stored_then_sent(self):
        fetcher = Fetcher(self.store, self._transport(), respect_robots=False,
                          sleeper=lambda _: None)
        fetcher.get("https://example.invalid/p")
        fetcher.get("https://example.invalid/p")
        self.assertEqual(self.calls[1][1].get("If-None-Match"), '"abc"')

    def test_304_is_not_a_failure(self):
        fetcher = Fetcher(self.store, self._transport(status=304, body=b""),
                          respect_robots=False, sleeper=lambda _: None)
        response = fetcher.get("https://example.invalid/p")
        self.assertTrue(response.from_cache)
        self.assertIsNone(response.error)
        self.assertFalse(response.ok())

    def test_transport_exception_becomes_error_response(self):
        def exploding(url, headers, timeout):
            raise TimeoutError("no route to host")
        fetcher = Fetcher(self.store, exploding, respect_robots=False,
                          sleeper=lambda _: None)
        response = fetcher.get("https://example.invalid/p")
        self.assertEqual(response.status, 0)
        self.assertIn("TimeoutError", response.error)

    def test_rate_limiting_sleeps_between_same_host_requests(self):
        waits: list[float] = []
        fetcher = Fetcher(self.store, self._transport(), respect_robots=False,
                          interval_s=4.0, sleeper=waits.append)
        fetcher.get("https://example.invalid/a")
        fetcher.get("https://example.invalid/b")
        self.assertEqual(len(waits), 1)
        self.assertGreater(waits[0], 3.0)


class TestUnchangedPage(unittest.TestCase):
    """A shop that answers 304 must still yield today's price."""

    URL = "https://dealer.example/products/td-3"

    def setUp(self):
        self.store = Store(":memory:")
        self.page = (FIXTURES / "synth_dealer.html").read_bytes()
        self.status: list[int] = []
        watch_id = self.store.add_watch(Watch(
            name="TD-3", kind=WatchKind.EXACT, query_terms=("td-3",),
            exclude_terms=("cover", "decal"), sources=(self.URL,)))
        self.watch = self.store.get_watch(watch_id)

    def tearDown(self):
        self.store.close()

    def _sweep(self, transport=None, **kwargs):
        def shop(url, headers, timeout):
            same = headers.get("If-None-Match") == '"v1"'
            self.status.append(304 if same else 200)
            return self.status[-1], {"etag": '"v1"'}, b"" if same else self.page
        fetcher = Fetcher(self.store, transport or shop, respect_robots=False,
                          sleeper=lambda _: None)
        return sweep(self.store, self.watch, fetcher=fetcher, **kwargs)

    def test_same_price_is_recorded_again(self):
        first, second = self._sweep(), self._sweep()
        self.assertEqual(self.status, [200, 304])
        self.assertEqual(second.best().landed_minor, first.best().landed_minor)
        self.assertEqual(self.store.counts()["observation"], 2)

    def test_dry_run_does_not_hide_the_next_real_run(self):
        self._sweep(persist=False)
        self._sweep()
        self.assertEqual(self.status, [200, 304])
        self.assertEqual(self.store.counts()["observation"], 1)

    def test_an_error_page_does_not_replace_the_copy(self):
        self._sweep()
        failed = self._sweep(lambda *_: (503, {"etag": '"busy"'}, b"sorry"))
        self.assertEqual(failed.sources_failed, 1)
        self.assertIsNotNone(self._sweep().best())
        self.assertEqual(self.status, [200, 304])

    def test_database_from_before_the_copy_was_kept(self):
        self._sweep()
        self.store.conn.execute("DELETE FROM http_body")
        self.assertIsNotNone(self._sweep().best())
        self.assertEqual(self.status, [200, 200])


# --------------------------------------------------------------------------- #
# Source construction
# --------------------------------------------------------------------------- #


class TestSourceSpecs(unittest.TestCase):
    """Watch source lists are plain strings; construction must fail loudly."""

    def test_bare_url_is_a_page_source(self):
        source = build_source("https://dealer.example/products/td-3")
        self.assertEqual(source.source_id, "page:dealer.example")

    def test_shopify_catalog_spec(self):
        source = build_source("shopify:example-synths.com")
        self.assertEqual(source.source_id, "shopify:example-synths.com")

    def test_unknown_scheme_names_the_alternatives(self):
        with self.assertRaises(ValueError) as ctx:
            build_source("telepathy:the-void")
        self.assertIn("known schemes", str(ctx.exception))


# --------------------------------------------------------------------------- #
# Full sweep
# --------------------------------------------------------------------------- #


class TestSweep(unittest.TestCase):
    """Orchestration, partial failure, and the read-history-before-write rule."""

    def setUp(self):
        self.store = Store(":memory:")

    def tearDown(self):
        self.store.close()

    def test_sweep_records_and_reports(self):
        watch = Watch(
            name="TD-3", kind=WatchKind.EXACT,
            query_terms=("td-3",), exclude_terms=("cover", "decal"),
            sources=(
                f"fixture:{FIXTURES / 'synth_dealer.html'}",
                f"fixture:{FIXTURES / 'dealer_b.html'}",
            ),
        )
        watch_id = self.store.add_watch(watch)
        watch = self.store.get_watch(watch_id)

        result = sweep(self.store, watch, economics=Economics())
        self.assertEqual(result.sources_failed, 0)
        self.assertEqual(len(result.candidates), 2)  # the decal set is excluded
        self.assertFalse(result.verdict.confident)   # cold start
        self.assertIn("first reading", result.verdict.headline)
        self.assertEqual(self.store.counts()["observation"], 2)

    def test_one_dead_source_does_not_abort_the_sweep(self):
        watch = Watch(
            name="mixed", kind=WatchKind.EXACT, query_terms=("td-3",),
            exclude_terms=("cover", "decal"),
            sources=(
                "fixture:/nonexistent/path.html",
                f"fixture:{FIXTURES / 'synth_dealer.html'}",
            ),
        )
        watch_id = self.store.add_watch(watch)
        result = sweep(self.store, self.store.get_watch(watch_id))
        self.assertEqual(result.sources_tried, 2)
        self.assertEqual(result.sources_failed, 1)
        self.assertEqual(len(result.candidates), 1)

    def test_dry_run_leaves_ledger_untouched(self):
        watch = Watch(
            name="dry", kind=WatchKind.EXACT, query_terms=("td-3",),
            exclude_terms=("cover", "decal"),
            sources=(f"fixture:{FIXTURES / 'synth_dealer.html'}",),
        )
        watch_id = self.store.add_watch(watch)
        sweep(self.store, self.store.get_watch(watch_id), persist=False)
        self.assertEqual(self.store.counts()["observation"], 0)

    def test_percentile_excludes_the_current_reading(self):
        """
        After MIN_SAMPLES identical sweeps, the next reading at the same price
        must sit at the midrank of the *prior* distribution, not be diluted by
        its own inclusion.
        """
        watch = Watch(
            name="repeat", kind=WatchKind.EXACT, query_terms=("td-3",),
            exclude_terms=("cover", "decal", "sr"),
            sources=(f"fixture:{FIXTURES / 'synth_dealer.html'}",),
        )
        watch_id = self.store.add_watch(watch)
        loaded = self.store.get_watch(watch_id)
        for _ in range(MIN_SAMPLES):
            sweep(self.store, loaded)
        final = sweep(self.store, loaded)
        self.assertEqual(final.stats.n, MIN_SAMPLES)
        self.assertEqual(final.stats.percentile, 50.0)  # all readings identical

    def test_rejection_summary_explains_an_empty_result(self):
        watch = Watch(
            name="impossible", kind=WatchKind.SPEC, query_terms=("ddr3",),
            category="ram", constraints={"capacity_gb": 64, "voltage": 1.35},
            sources=(f"fixture:{FIXTURES / 'ram_catalog.json'}",),
        )
        watch_id = self.store.add_watch(watch)
        result = sweep(self.store, self.store.get_watch(watch_id))
        self.assertEqual(result.candidates, [])
        self.assertGreater(result.offers_seen, 0)
        summary = rejection_summary(result.rejections)
        self.assertTrue(summary)
        self.assertTrue(any("capacity_gb" in reason for reason, _ in summary))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestOrdinal(unittest.TestCase):
    """The 11-13 exception is the range percentiles land in most often."""

    def test_suffixes(self):
        from osprey.history import ordinal
        cases = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 11: "11th",
                 12: "12th", 13: "13th", 21: "21st", 51: "51st",
                 52: "52nd", 100: "100th", 111: "111th", 0: "0th"}
        for n, expected in cases.items():
            self.assertEqual(ordinal(n), expected, msg=f"ordinal({n})")


class TestCliRobustness(unittest.TestCase):
    """A closed pipe is the normal end of `| head`, not a crash."""

    def test_broken_pipe_exits_cleanly(self):
        import subprocess
        result = subprocess.run(
            "python3 -m osprey.cli --db /tmp/_osprey_pipe_test.db categories | head -2",
            shell=True, capture_output=True, text=True,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertNotIn("BrokenPipeError", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class TestProfileGrammar(unittest.TestCase):
    """
    The profile loader is the generality mechanism; it must be correct for
    domains nobody has written yet, not merely for the shipped ones.
    """

    def _write(self, body: str):
        import tempfile
        from osprey.profiles import load_profile
        tmp = Path(tempfile.mkdtemp()) / "t.toml"
        tmp.write_text(body, encoding="utf-8")
        return load_profile(tmp)

    def test_arbitrary_domain_needs_no_code(self):
        """
        A domain the package has never heard of — photographic lenses — must be
        fully describable in data.  This is the acceptance test for the whole
        redesign.
        """
        profile = self._write(r'''
name = "lens"
description = "Photographic lenses"
[[attributes]]
type = "int"
patterns = ['(?P<focal_min_mm>\d{1,3})\s*-\s*(?P<focal_max_mm>\d{1,3})\s*mm']
[[attributes]]
name = "focal_mm"
type = "int"
patterns = ['(\d{1,3})\s*mm']
[[attributes]]
name = "max_aperture"
type = "float"
patterns = ['f/?(\d\.?\d?)']
[[attributes]]
name = "stabilised"
type = "bool"
patterns = ['\b(?:is|vr|ois|oss)\b']
present_value = true
[[attributes]]
name = "mount"
type = "enum"
[attributes.options]
ef = ['\bef\b', '\bcanon ef\b']
f  = ['\bnikon f\b', '\bf mount\b']
e  = ['\bsony e\b', '\be.?mount\b']
[relations]
max_aperture = "downward_compatible"
''')
        specs = profile.extract("Canon EF 24-70mm f/2.8L IS USM")
        self.assertEqual(specs["focal_min_mm"], 24)
        self.assertEqual(specs["focal_max_mm"], 70)
        self.assertEqual(specs["max_aperture"], 2.8)
        self.assertTrue(specs["stabilised"])
        self.assertEqual(specs["mount"], "ef")

        # A faster lens satisfies a slower requirement, under the declared
        # relation -- no code in this package knows what an f-stop is.
        from osprey.specs import _satisfies
        self.assertTrue(_satisfies(2.8, 4.0, profile.relations["max_aperture"]))

    def test_rule_order_is_precedence(self):
        """A compound capture declared first must pre-empt the simpler rule."""
        from osprey.specs import extract
        specs = extract("Kingston 16GB (2 x 8GB) DDR3L-1600 SO-DIMM", "ram")
        self.assertEqual(specs["capacity_gb"], 8)
        self.assertEqual(specs["modules"], 2)
        self.assertEqual(specs["total_gb"], 16)

    def test_scale_converts_units(self):
        from osprey.specs import extract
        self.assertEqual(extract("2TB NVMe SSD", "storage")["capacity_gb"], 2000)
        self.assertEqual(extract("500GB SATA", "storage")["capacity_gb"], 500)

    def test_quantity_defaults_to_one(self):
        from osprey.specs import extract, quantity_of
        specs = extract("Crucial 8GB DDR3L SODIMM", "ram")
        self.assertEqual(specs["modules"], 1)
        self.assertEqual(quantity_of(specs, "ram"), 1.0)
        self.assertEqual(quantity_of({}, None), 1.0)  # no profile, no quantity

    def test_unknown_profile_degrades_to_title_matching(self):
        from osprey.specs import extract
        self.assertEqual(extract("anything at all", "no-such-domain"), {})

    def test_malformed_profile_names_the_file(self):
        from osprey.profiles import ProfileError
        with self.assertRaises(ProfileError) as ctx:
            self._write('name = "x"\n[[attributes]]\ntype = "nonsense"\npatterns = ["a"]')
        self.assertIn("unknown type", str(ctx.exception))

    def test_bad_regex_is_an_authoring_error(self):
        from osprey.profiles import ProfileError
        with self.assertRaises(ProfileError):
            self._write('name = "x"\n[[attributes]]\nname = "a"\npatterns = ["(unclosed"]')

    def test_rule_without_name_or_groups_is_rejected(self):
        from osprey.profiles import ProfileError
        with self.assertRaises(ProfileError) as ctx:
            self._write('name = "x"\n[[attributes]]\ntype = "int"\npatterns = ["\\\\d+"]')
        self.assertIn("must declare a name", str(ctx.exception))


class TestDerivedExpressions(unittest.TestCase):
    """
    Profiles are data files an operator may fetch from a colleague, which makes
    them an untrusted input. The evaluator must therefore be a whitelist, and
    `eval` must never appear.
    """

    def test_arithmetic(self):
        from osprey.profiles import evaluate_expression as ev
        self.assertEqual(ev("a * b", {"a": 8, "b": 2}), 16)
        self.assertEqual(ev("(a + b) / 2", {"a": 10, "b": 20}), 15)
        self.assertEqual(ev("-a", {"a": 5}), -5)

    def test_missing_name_yields_none_not_an_error(self):
        from osprey.profiles import evaluate_expression as ev
        self.assertIsNone(ev("a * b", {"a": 8}))

    def test_division_by_zero_yields_none(self):
        from osprey.profiles import evaluate_expression as ev
        self.assertIsNone(ev("a / b", {"a": 8, "b": 0}))

    def test_calls_and_attribute_access_are_refused(self):
        from osprey.profiles import ProfileError, evaluate_expression as ev
        for hostile in [
            "__import__('os').system('true')",
            "open('/etc/passwd').read()",
            "a.__class__.__mro__",
            "[x for x in range(10)]",
            "a if b else c",
            "lambda: 1",
        ]:
            with self.assertRaises(ProfileError, msg=hostile):
                ev(hostile, {"a": 1, "b": 2, "c": 3})

    def test_no_eval_anywhere_in_the_package(self):
        """A grep-level guard against the obvious future regression."""
        import osprey
        root = Path(osprey.__file__).parent
        for source in root.glob("*.py"):
            text = source.read_text()
            self.assertNotIn("eval(", text.replace("evaluate_expression(", ""),
                             msg=f"eval() appears in {source.name}")


class TestProfileCli(unittest.TestCase):
    """The authoring loop must work end to end."""

    def test_scaffold_is_a_valid_loadable_profile(self):
        import tempfile
        from osprey.profiles import load_profile, scaffold
        tmp = Path(tempfile.mkdtemp()) / "demo.toml"
        tmp.write_text(scaffold("demo"), encoding="utf-8")
        profile = load_profile(tmp)
        self.assertEqual(profile.name, "demo")

    def test_profile_test_command_runs(self):
        import subprocess
        result = subprocess.run(
            ["python3", "-m", "osprey.cli", "profile", "test", "ram",
             "--title", "Crucial 8GB DDR3L-1600 SODIMM PC3L-12800 1.35V",
             "--require", "voltage=1.35"],
            capture_output=True, text=True,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("MATCHES", result.stdout)
        self.assertIn("capacity_gb", result.stdout)
