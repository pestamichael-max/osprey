# Osprey

**Acquisition watch — price history for named instruments, normalised unit cost for commodity specifications.**

Griswold & Hamilton · GH-OSPREY-001 · v0.2.1 · Python 3.11+ · standard library only

---

## What it is

A general-purpose acquisition watch. You describe things you want to buy; it sweeps dealers you name, records what it finds in an append-only ledger, and tells you where today's price sits relative to what it has seen before.

Nothing in the engine knows what any particular product is. Domain knowledge lives entirely in **profiles** — TOML files describing how to read attributes out of a vendor title. Adding a domain is authoring a file, not editing this package.

## The one distinction that shapes the design

Two questions look alike and are not, and this holds in every domain:

**"Is this specific thing a good price?"** — a question about a *fixed identity* with a *temporal* answer. The item does not vary; what you lack is a distribution to judge today's number against. That distribution is not purchasable — Keepa exists as a business precisely because Amazon's own SP-API returns current prices and no history whatsoever. You must accumulate it. Osprey therefore has nothing useful to say about an EXACT watch for roughly the first fortnight, and says so plainly rather than manufacturing confidence.

**"What's the cheapest thing that meets these requirements?"** — a question about a *predicate* with a *cross-sectional* answer. There is no single item; there is a constraint set, and "best" means lowest normalised cost among things that genuinely satisfy it. Answerable from one sweep, on day one, with no history at all.

The two ride on the same machinery and rank on different scalars. Conflating them is why most price trackers are useless for commodities and most commodity comparators are useless for named goods.

## Install

```bash
git clone https://github.com/pestamichael-max/osprey && cd osprey
python3 -m unittest discover -s tests    # 82 tests, no network required
python3 -m osprey.cli init
```

There is no installed `osprey` command yet. Wherever this page says `osprey`, type `python3 -m osprey.cli` from this folder. Osprey needs SQLite 3.37 or later, which most copies of Python 3.11 and later include.

[DESIGN.md](DESIGN.md) is the design document and lists what changed in each version.

No dependencies. Nothing to pin, nothing to audit, nothing to break in eighteen months.

---

## Quickstart

The two watch kinds. Product names below are *illustrations of the two shapes*, not the tool's subject matter.

### An exact watch — one named thing, judged over time

```bash
osprey add "<name>" --kind exact \
  --term "<distinctive token>" \
  --exclude case --exclude cover --exclude manual --exclude sticker \
  --target 120 \
  --source "shopify:dealer-one.example" \
  --source "shopify:dealer-two.example" \
  --source "https://dealer-three.example/products/thing"
```

The exclusions are not garnish. Any term specific enough to name a product is also printed on that product's accessories, spare parts and carrying cases — all cheaper than the thing itself, and all of which will therefore top a cost-ranked list unless excluded.

### A spec watch — a predicate, ranked on normalised cost

```bash
osprey add "<name>" --kind spec --category <profile> \
  --term <coarse filter> \
  --require <attribute>=<value> --require min_<attribute>=<value> \
  --unit-basis <attribute> --target 25 \
  --source "shopify:parts-dealer.example"
```

`--unit-basis` names the attribute cost is divided by — dollars per gigabyte, per metre, per gram, per unit. The profile declares which attribute counts *items per package*, so a multi-pack is normalised correctly without the engine knowing what a pack is.

### Adding a domain

No code. Scaffold, edit, test against real titles:

```bash
osprey profile new cable
$EDITOR ~/.osprey/profiles/cable.toml
osprey profile test cable --title "Mogami 6ft XLR Microphone Cable 22AWG"
```

```
  Mogami 6ft XLR Microphone Cable 22AWG
    connector          'xlr'
    count              1
    gauge_awg          22
    length_m           1.8288
    -> MATCHES
```

Profiles in `~/.osprey/profiles` take precedence over shipped ones, so any built-in can be overridden without touching the installation.

### Sweep

```bash
osprey refresh --tax 0.07 --assume-shipping 9.50 --free-over 50 --verbose
```

```
DDR3L SO-DIMM 8GB 1.35V  [spec]
  sources 1/1 ok · 9 offers seen · 2 matched
  first reading — no history yet; this becomes useful after about 12 sweeps
    (provisional — treat as an observation, not advice)
      $61.93 ~  $3.87/capacity_gb  Kingston 16GB (2 x 8GB) DDR3L-1600 SO-DIMM PC3L-12800
      $39.45 ~  $4.93/capacity_gb  Crucial 8GB DDR3L-1600 SODIMM PC3L-12800 1.35V
  rejected 7:
         2  voltage 1.5V incompatible with 1.35V
         2  title did not match watch terms
         1  form is udimm, wanted sodimm
         1  ecc is True, wanted False
         1  capacity_gb is 4, wanted 8
         1  out of stock
```

Note the ordering: the $61.93 kit outranks the $39.45 single stick, because two modules at $3.87/GB beat one at $4.93/GB. That inversion is the entire point of `--unit-basis`.

Note also the rejection tally. It is the most useful thing in the output. A watchlist tool's characteristic failure is a matcher that quietly excludes everything, and "4,182 offers seen, 0 matched" is a mystery where "4,180 title did not match, 2 voltage unstated" is an instruction.

Once past cold start:

```
Behringer TD-3  [exact]
  18th percentile over 365 days (45 readings): good — below the usual asking price
  window: low $137.50 / median $158.23 / high $159.43
```

### Automate

```bash
0 4 * * * cd /srv/osprey && python3 -m osprey.cli refresh --tax 0.07 >> /var/log/osprey.log 2>&1
```

Four in the morning, once daily. There is no latency argument for anything faster.

---

## Profile grammar

A profile is TOML. Four sections, all optional.

**`[[attributes]]`** — extraction rules, applied in declaration order. An attribute bound by an earlier rule is not overwritten by a later one, which makes ordering an expression of precedence. A rule binds either its regex named groups or the single attribute it names.

| Key | Meaning |
|---|---|
| `name` | Attribute produced (omit when using named groups) |
| `type` | `int` · `float` · `str` · `bool` · `enum` |
| `patterns` | Regexes, tried in order; first match wins |
| `scale` | Multiplier on numeric captures — how unit conversion is *declared* rather than coded |
| `present_value` | Rule becomes a flag: matching yields this constant. Booleans yield `false` on non-match |
| `[attributes.options]` | For `enum`: canonical value → spellings that mean it |

Compound captures via named groups are how compound facts are read without special-casing:

```toml
[[attributes]]
type = "int"
patterns = ['(?P<modules>\d{1,2})\s*[x×]\s*(?P<capacity_gb>\d{1,3})\s*gb']
```

**`[[derived]]`** — arithmetic over extracted attributes, evaluated by a whitelisted AST walker. `eval` is not used and must not be introduced: profiles are data files an operator may fetch from a colleague or a repository, which makes them untrusted input in exactly the way a downloaded configuration file is. Calls, attribute access, subscripts and comprehensions are all refused; the worst a hostile profile can do is compute a large number.

**`[relations]`** — how a constraint is satisfied:

| Relation | Meaning |
|---|---|
| `equal` (default) | Exact match, case-insensitive for strings |
| `downward_compatible` | A **lower** value satisfies a higher requirement — dual-voltage parts, tighter tolerances, faster response times, wider apertures |
| `upward_compatible` | A **higher** value satisfies a lower requirement — capacities, ratings, throughputs |
| `contains` | Substring match |

`None` never satisfies anything under any relation. A specification the vendor declined to state is not a specification you may rely on — that rule is universal and is enforced in the matcher, not in any profile.

**`quantity_attribute`** — which attribute counts items per package, for unit-cost normalisation.

Shipped profiles: `ram`, `storage`, `generic`. The first exists chiefly because it exercises every feature of the grammar at once — compound capture, enum synonyms, boolean flags, a declared lookup table, derived arithmetic, and an asymmetric relation — and is therefore the best worked example to crib from.

## Sources

| Spec | Behaviour |
|---|---|
| `shopify:domain.com` | Walks the entire storefront catalog via `/products.json`. **This is the discovery adapter.** |
| `page:https://…` or a bare URL | One product page, read through the generic schema.org extractor. |
| `shopify-product:https://…` | One Shopify product's `.js` endpoint — per-variant price and stock as clean JSON. |
| `fixture:path` | A saved local file. Offline dry runs and the test suite. |

### On "search everywhere"

There is no honest standard-library primitive for searching the whole internet, and a tool that claims one is lying about where its data comes from. What Osprey does instead is **catalog enumeration over a dealer list you curate**. A large share of independent music-instrument retailers run Shopify, which exposes its full catalog as JSON; name a dozen dealers and you have real breadth, with coverage that is visible and extensible rather than opaque.

The trade is deliberate. An aggregator's coverage is a black box you cannot inspect or widen. A dealer list is a file you can read.

---

## Why structured data rather than page scraping

Every compliant retail product page publishes price and availability in machine-readable form, because Google Merchant Center requires `price`, `priceCurrency`, `availability` and `condition` in schema.org markup for automatic item updates. That markup is maintained deliberately and changes rarely. The CSS around it is restyled every quarter.

Selector-based monitors break on every redesign and, worse, break *silently* — you learn about it when you miss a restock. Reading the layer the retailer maintains on purpose is the difference between a monitor that survives a theme change and one that quietly stops working in March.

---

## Operating posture

Four disciplines in `fetch.py`, none of them merely decorative:

1. **robots.txt consulted and obeyed**, per host, cached.
2. **Per-host rate limiting**, one request per four seconds by default.
3. **Conditional GET** with stored ETag / Last-Modified validators (RFC 9110 §13). An unchanged page costs a 304 and no body; Osprey reads its own copy again, so the price is still recorded.
4. **Honest User-Agent** naming the tool and carrying a contact URL.

Under *hiQ Labs v. LinkedIn*, 31 F.4th 1180 (9th Cir. 2022) — reaffirmed after *Van Buren v. United States*, 593 U.S. 374 (2021) — the CFAA's "without authorization" clause does not reach retrieval from a publicly accessible website; the gates-up-or-down inquiry finds no gate to lower on an open page. But that holding was expressly confined to the CFAA and left trespass to chattels, breach of contract, copyright and misappropriation intact. Trespass to chattels turns on *impairment of the server's function* — which is exactly the quantity those four disciplines drive toward zero.

This is engineering in service of a legal position, not politeness for its own sake. Nothing in this package impersonates a browser, solves a challenge, or rotates an identity, and nothing should be added that does.

---

## Design notes worth knowing before you extend it

**Money is integer cents everywhere.** No float touches a price until the presentation boundary in `cli.py`. A percentile engine that drifts a cent per operation will eventually fire on rounding noise.

**Landed cost is the only comparable figure.** `price + shipping + tax`. A DIMM at $34 with $9 shipping is dearer than one at $39 shipped free, and any ranking that compares sticker price systematically rewards whichever vendor is most aggressive about unbundling.

**Undisclosed shipping is estimated and marked.** Treating silence as free shipping is not neutral — it puts a thumb on the scale for exactly those vendors who hide the number until checkout. The `~` in the output marks a soft comparison.

**Absence never satisfies a constraint.** A title that does not state its voltage fails a 1.35 V requirement. The opposite policy is how one accumulates a drawer of 1.5 V DIMMs that will not train.

**Compatibility relations are declared, not coded.** Whether a lower value satisfies a higher requirement is a fact about a domain, so it lives in that domain's profile. The matcher knows only "downward" and "upward".

**Package quantity is a per-domain question.** The profile names the attribute that counts items; ranking divides by it. Version 0.1.0 hardcoded `modules` — a memory concept — in the ranking arithmetic, which would have silently misranked any domain whose packages come in pairs, dozens, metres or grams.

**Rule order is precedence.** A compound capture declared before a simple one pre-empts it, which is how "16GB (2x8GB)" reads as two 8 GB modules rather than one 16 GB module. Misreading that corrupts unit cost by exactly the package count, in any domain that sells multipacks.

**History is read before the current sweep is written.** Including today's reading in its own reference population biases every percentile toward the middle, and the bias is worst when the sample is smallest — precisely when you are most likely to be misled.

**The observation ledger is append-only**, enforced by SQLite triggers, not by convention. Prices are historical facts; a correction is a new row.

**Below 12 readings, no percentile is reported at all.** A percentile from four data points is not a weak statistic, it is a misleading one — it will announce "cheapest ever recorded" on day four and thereby train you to distrust the figure permanently.

---

## Gap register

Practices and capabilities knowingly absent from v0.1.0, recorded so that their absence is a decision rather than an oversight.

| # | Gap | Consequence | Remedy |
|---|---|---|---|
| 1 | **No notification transport.** Results print to stdout only. | Requires a human to read the log, or a cron wrapper to grep it. | An `alert` module dispatching on `target_minor` and percentile thresholds; SMTP is sufficient and adds no dependency. |
| 2 | **No non-Shopify catalog adapters.** Discovery is Shopify-only. | Dealers on BigCommerce, WooCommerce or bespoke platforms can only be watched page-by-page. | WooCommerce exposes `/wp-json/wc/store/products`; sitemap-diff enumeration covers the rest. |
| 3 | **No currency conversion.** Multi-currency offers are ranked against each other naively. | A GBP listing will be compared to a USD one as though the numbers were commensurable. | Either refuse to rank across currencies, or take a daily ECB reference rate. Refusal is the more honest default. |
| 4 | **Title-only spec extraction.** Attributes in a spec table or `additionalProperty` node are invisible. | Vendors with terse titles yield "unstated" and fail constraints they may in fact satisfy. | Extend profiles to declare an `additionalProperty` source alongside `patterns` — the JSON-LD is already parsed, so the data is in hand and thrown away. |
| 4b | **No profile inheritance.** A `ram_sodimm` profile must restate all of `ram`. | Duplication across near-identical domains. | An `extends = "ram"` key merging rule lists, with the child's rules taking precedence by being prepended. |
| 4c | **Regex is the only extraction primitive.** No positional, delimiter, or table-driven rules. | Titles where the meaningful token is positional rather than patterned resist description. | Sufficient so far; revisit only when a real domain defeats it. |
| 5 | **No seller reputation signal.** A marketplace seller with two feedback scores ranks identically to an authorised dealer. | Unit cost can be minimised by an offer that will not ship. | An operator-maintained allow/deny list per source is the tractable 80%; scraped reputation is not worth the fragility. |
| 6 | **No MPN-based cross-vendor collapse.** Deduplication is by URL only. | The same DIMM under six vendor titles occupies six rows. | Collapse on `mpn`/`gtin` when both are present, keeping the cheapest landed instance. |
| 7 | **Sequential sweeps only.** No concurrency across hosts. | A 20-dealer watchlist takes minutes. | Deliberate at present — it runs from cron unattended. Per-host queues with a bounded worker pool if it ever matters. |
| 8 | **No price-error detection.** A mispriced listing looks like an excellent percentile. | The 2nd-percentile alert may be a typo that will be cancelled. | Flag readings more than *k* median-absolute-deviations below the trailing median as suspect rather than excellent. |
| 9 | **Cold start is unmitigated.** No seeding from MSRP or external history. | ~12 sweeps of silence per new EXACT watch. | Accepted. Any seeding invents data; the honest alternative is to say so, which it does. |
| 10 | **`window_days` is not enforced against ledger sparsity.** A 365-day window over 14 readings reports as a 365-day window. | Overstates the temporal reach of a thin sample. | Report observed span alongside nominal window. |

---

## Layout

```
osprey/
  profiles.py   TOML profile loader; extraction grammar, relations, safe eval
  profiles/     shipped profiles as DATA -- ram.toml, storage.toml, generic.toml
  models.py     domain objects; two watch kinds, integer minor units
  schema.sql    SQLite STRICT; append-only ledger enforced by trigger
  store.py      the only module that speaks SQL
  jsonld.py     schema.org Product/Offer extraction from arbitrary HTML
  specs.py      title matching + relation-aware constraint satisfaction
                (no domain knowledge; delegates extraction to profiles)
  fetch.py      robots, rate limits, conditional GET, injectable transport
  sources.py    adapters: Shopify catalog, Shopify product, generic page, fixture
  rank.py       landed cost, unit normalisation, condition weighting
  history.py    midrank percentile, cold-start refusal, verdicts
  engine.py     sweep orchestration; survives partial source failure
  cli.py        the whole presentation layer
tests/
  test_osprey.py    82 tests, no network
  fixtures/         saved pages and a mixed RAM catalog
```

---

## Sources consulted

- schema.org [`Product`](https://schema.org/Product), [`Offer`](https://schema.org/Offer), [`OfferShippingDetails`](https://schema.org/OfferShippingDetails)
- Google, [Merchant listing structured data](https://developers.google.com/search/docs/appearance/structured-data/merchant-listing) — price vs. `priceSpecification` precedence, `StrikethroughPrice` semantics
- Google Merchant Center, [structured data requirements](https://support.google.com/merchants/answer/7331077)
- [Keepa API documentation](https://keepa.com/api-docs/) — the reference model for third-party price-history reconstruction
- RFC 9110 §13, [Conditional Requests](https://www.rfc-editor.org/rfc/rfc9110#name-conditional-requests); RFC 9309, Robots Exclusion Protocol
- [SQLite STRICT tables](https://www.sqlite.org/stricttables.html)
- Hyndman & Fan (1996), "Sample Quantiles in Statistical Packages", *American Statistician* 50(4) — midrank tie handling
- *hiQ Labs, Inc. v. LinkedIn Corp.*, 31 F.4th 1180 (9th Cir. 2022); *Van Buren v. United States*, 593 U.S. 374 (2021)
- JEDEC JESD79-3 (DDR3, 1.5 V) and JESD79-3-1A (DDR3L, 1.35 V)

---

Licensed under GPL-3.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).

*Naming follows the G&H aviary convention — the osprey hovers over open water and commits only when the target surfaces within reach.*
