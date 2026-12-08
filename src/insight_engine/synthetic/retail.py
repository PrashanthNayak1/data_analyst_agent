"""Seeded synthetic retail order data with planted, *known* quality problems.

Why: to test a data quality engine you need data whose problems you know
exactly. Real data never comes with an answer key; this does. The same seed
always produces the same file, so tests and later evaluations (analytics,
root-cause analysis) are reproducible.

Planted problems, all recorded in ``GroundTruth``:

* exact duplicate rows (copies of earlier rows);
* business-key duplicates (same ``order_id``, different content);
* missing values written in mixed spellings (``""``, ``NA``, ``null``);
* mixed formats that are still parseable: ISO and day-first dates in one
  column, revenue with and without a ``$`` sign;
* numeric outliers in ``quantity``.

Command line (writes a CSV)::

    uv run python -m insight_engine.synthetic.retail --rows 10000 --out sample.csv
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

HEADER = [
    "order_id",
    "order_date",
    "region",
    "store",
    "category",
    "product",
    "channel",
    "customer_id",
    "quantity",
    "unit_price",
    "discount_pct",
    "revenue",
]
REGIONS = {
    "North": ["N-01", "N-02", "N-03"],
    "South": ["S-01", "S-02"],
    "East": ["E-01", "E-02", "E-03"],
    "West": ["W-01", "W-02"],
}
PRODUCTS = {
    "Electronics": [("Headphones", 59.0), ("Charger", 19.5), ("Smart Watch", 199.0)],
    "Home": [("Lamp", 34.0), ("Kettle", 27.5), ("Cushion", 12.0)],
    "Grocery": [("Coffee Beans", 11.25), ("Olive Oil", 8.75), ("Tea", 4.5)],
    "Apparel": [("T-Shirt", 15.0), ("Jacket", 89.0), ("Socks", 6.0)],
}
CHANNELS = ["Online", "Store", "Phone"]
MISSING_TOKENS = ("", "NA", "null")
# Columns that may be blanked; keys and dates stay complete so they remain usable.
NULLABLE = ("region", "store", "channel", "customer_id", "discount_pct")


@dataclass
class GroundTruth:
    rows: int  # data rows in the file, duplicates included
    exact_duplicate_rows: int  # extra rows identical to an earlier row
    order_id_duplicate_rows: int  # extra rows repeating an earlier order_id
    missing: dict[str, int]  # missing values per column, as written in the file
    outlier_order_ids: list[str]
    missing_by_month: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class GeneratedData:
    header: list[str]
    rows: list[list[str]]
    truth: GroundTruth

    def write_csv(self, path: Path) -> None:
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(self.header)
            writer.writerows(self.rows)

    def csv_bytes(self) -> bytes:
        lines = [",".join(self.header)]
        lines += [",".join(_csv_cell(c) for c in row) for row in self.rows]
        return ("\n".join(lines) + "\n").encode()


def _csv_cell(value: str) -> str:
    return f'"{value.replace(chr(34), chr(34) * 2)}"' if any(c in value for c in ',"\n') else value


def generate_retail_orders(
    rows: int = 1000,
    *,
    seed: int = 42,
    exact_duplicates: int = 10,
    key_duplicates: int = 5,
    missing_rate: float = 0.03,
    outliers: int = 5,
    start: dt.date = dt.date(2025, 1, 1),
    days: int = 365,
) -> GeneratedData:
    """Generate ``rows`` base orders plus the planted duplicates."""
    if rows < max(1, outliers):
        raise ValueError("rows must be at least the number of outliers")
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    base: list[list[str]] = []
    outlier_positions = set(rng.sample(range(rows), outliers))
    outlier_ids: list[str] = []
    for index in range(rows):
        order_id = f"ORD-{index + 1:07d}"
        date = start + dt.timedelta(days=rng.randrange(days))
        # Mixed formats: about 1 in 5 dates written day-first, the rest ISO.
        date_text = date.strftime("%d/%m/%Y") if rng.random() < 0.2 else date.isoformat()
        region = rng.choice(sorted(REGIONS))
        category = rng.choice(sorted(PRODUCTS))
        product, price = rng.choice(PRODUCTS[category])
        quantity = rng.randint(1, 5)
        if index in outlier_positions:
            quantity = rng.randint(500, 1000)
            outlier_ids.append(order_id)
        discount = rng.choice([0, 0, 0, 5, 10, 15])
        revenue = round(quantity * price * (1 - discount / 100), 2)
        revenue_text = f"${revenue:,.2f}" if rng.random() < 0.3 else f"{revenue:.2f}"
        row = [
            order_id,
            date_text,
            region,
            rng.choice(REGIONS[region]),
            category,
            product,
            rng.choice(CHANNELS),
            f"C{rng.randint(1, max(10, rows // 5)):06d}",
            str(quantity),
            f"{price:.2f}",
            str(discount),
            revenue_text,
        ]
        for column in NULLABLE:
            if rng.random() < missing_rate:
                row[HEADER.index(column)] = rng.choice(MISSING_TOKENS)
        base.append(row)

    data = list(base)
    for _ in range(key_duplicates):
        original = rng.choice(base)
        clash = list(original)
        clash[HEADER.index("quantity")] = str(int(original[HEADER.index("quantity")]) + 1)
        data.insert(rng.randrange(len(data) + 1), clash)
    for _ in range(exact_duplicates):
        data.insert(rng.randrange(len(data) + 1), list(rng.choice(base)))

    return GeneratedData(header=list(HEADER), rows=data, truth=_truth(data, outlier_ids))


def _truth(data: list[list[str]], outlier_ids: list[str]) -> GroundTruth:
    """Measure the generated rows directly - the answer key does not trust the planting code."""
    seen_rows: set[tuple[str, ...]] = set()
    seen_ids: set[str] = set()
    exact = key = 0
    missing: Counter[str] = Counter()
    by_month: dict[str, Counter[str]] = {}
    id_index, date_index = HEADER.index("order_id"), HEADER.index("order_date")
    for row in data:
        as_tuple = tuple(_normalised(row))
        exact += as_tuple in seen_rows
        seen_rows.add(as_tuple)
        key += row[id_index] in seen_ids
        seen_ids.add(row[id_index])
        month = _month(row[date_index])
        for column, value in zip(HEADER, row, strict=True):
            if value in MISSING_TOKENS:
                missing[column] += 1
                by_month.setdefault(month, Counter())[column] += 1
    return GroundTruth(
        rows=len(data),
        exact_duplicate_rows=exact,
        order_id_duplicate_rows=key,
        missing={c: missing.get(c, 0) for c in HEADER},
        outlier_order_ids=sorted(outlier_ids),
        missing_by_month={m: dict(c) for m, c in sorted(by_month.items())},
    )


def _normalised(row: list[str]) -> list[str]:
    """Two rows are the same *data* if they differ only in missing-value spelling."""
    return ["" if v in MISSING_TOKENS else v for v in row]


def parse_day_first(text: str) -> dt.date:
    """``31/01/2026`` -> date(2026, 1, 31)."""
    day, month, year = (int(part) for part in text.split("/"))
    return dt.date(year, month, day)


def _month(text: str) -> str:
    date = parse_day_first(text) if "/" in text else dt.date.fromisoformat(text)
    return date.replace(day=1).isoformat()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a synthetic retail orders CSV.")
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    data = generate_retail_orders(args.rows, seed=args.seed)
    data.write_csv(args.out)
    truth = data.truth
    print(
        f"Wrote {truth.rows:,} rows to {args.out} "
        f"({truth.exact_duplicate_rows} exact duplicates, "
        f"{truth.order_id_duplicate_rows} repeated order_ids, "
        f"{sum(truth.missing.values())} missing values)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
