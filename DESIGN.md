# Osprey: design

Written on 29 December 2026 from the code and the README, because the project had no separate design document. The [README](README.md) explains the reasoning, the profile format and the list of missing features in more detail.

## Purpose

Watch the shops you name and answer one of two questions:

- **Is this item at a good price?** Osprey builds its own price history and compares today with it.
- **What is the cheapest thing that meets these needs?** Osprey compares unit cost across everything that matches.

## How it works

1. A watch says what to look for and which shops to read.
2. Osprey reads each shop in turn, slowly, and obeys its `robots.txt`.
3. A profile file reads facts such as size or length out of each title.
4. Anything that fails a requirement is dropped, and the reason is counted.
5. The rest are ranked by price plus shipping and tax, per unit where that applies.
6. The matching prices go into a history that is only ever added to.

## Decisions

| Decision | Reason |
|---|---|
| Product knowledge lives in profile files, not in the code | A new kind of product needs no programming |
| Read the price data shops publish for machines | It breaks less often than reading the page layout |
| A fact the shop leaves out never counts as a match | Guessing leads to buying the wrong part |
| No percentile until there are 12 readings | A few readings can mislead |
| Profiles cannot run code | People may share them |
| Never disguise the program or get round a block | The shop decides who may read its pages |

## Known faults

These come from reading the code. They have not been fixed.

1. **An unchanged product page counts as no reading.** For `page:` and `shopify-product:` sources, a shop may answer "not changed since last time". Osprey then records no price for that day and leaves that shop out of the ranking. The history can miss steady prices, and the best offer can be missed. Whole-shop `shopify:` sources are not affected.
2. **A trial run can hide the next real one.** `--dry-run` still remembers the page version, so the next real run may meet fault 1.
3. **The version sent to shops is out of date.** Requests say 0.1, but this is 0.2.0.

The README's gap register lists missing features. Among them, prices in different currencies are compared as if they were the same.

## Testing

The 78 tests use saved, invented shop pages and never use the network. GitHub runs them on Python 3.11 and 3.14. No run against a real shop is recorded.

## Using it fairly

Some shops' terms do not allow automated price checks. Whoever runs Osprey is responsible for checking.
