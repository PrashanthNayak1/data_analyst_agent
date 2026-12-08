"""Seeded synthetic customer data with planted PII and known missing customers.

Companion to ``retail.generate_retail_orders``: customer IDs use the same
``C000001`` format and range, so the two files can be joined. Two kinds of
ground truth are planted:

* **PII columns**, some found by name (``full_name``, ``phone``,
  ``date_of_birth``) and some only by their values (``contact`` holds email
  addresses, ``payment_card`` holds Luhn-valid card numbers, ``bank_account``
  holds valid IBANs). Decoys that must *not* be flagged sit beside them:
  ``reference_number`` looks like a card number but fails the Luhn check, and
  ``account_code`` is an ordinary identifier.
* **Missing customers**: ``missing_customers`` IDs are left out, so orders that
  reference them violate a referential rule (orders.customer_id must exist in
  customers.customer_id).

Command line::

    uv run python -m insight_engine.synthetic.customers --orders 1000 --out customers.csv
"""

from __future__ import annotations

import argparse
import datetime as dt
import random
from dataclasses import dataclass
from pathlib import Path

from insight_engine.synthetic.retail import GeneratedData, GroundTruth

HEADER = [
    "customer_id",
    "full_name",
    "contact",
    "phone",
    "payment_card",
    "bank_account",
    "date_of_birth",
    "segment",
    "account_code",
    "reference_number",
    "loyalty_points",
    "signup_date",
]
PII_COLUMNS = {
    "full_name": "person_name",
    "contact": "email",
    "phone": "phone",
    "payment_card": "payment_card",
    "bank_account": "iban",
    "date_of_birth": "date_of_birth",
}
FIRST = [
    "Ada",
    "Alan",
    "Grace",
    "Linus",
    "Margaret",
    "Dennis",
    "Barbara",
    "Ken",
    "Frances",
    "Edsger",
]
LAST = ["Lovelace", "Turing", "Hopper", "Torvalds", "Hamilton", "Ritchie", "Liskov", "Thompson"]
SEGMENTS = ["Consumer", "Small Business", "Enterprise"]


@dataclass(frozen=True)
class CustomerData:
    data: GeneratedData
    pii_columns: dict[str, str]
    missing_customer_ids: list[str]


def customer_count_for(order_rows: int) -> int:
    """How many distinct customer IDs ``generate_retail_orders(order_rows)`` can use."""
    return max(10, order_rows // 5)


def luhn_check_digit(payload: str) -> str:
    total = 0
    # The check digit will be appended, so the payload's last digit is doubled.
    for index, char in enumerate(reversed(payload)):
        digit = int(char)
        if index % 2 == 0:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return str((10 - total % 10) % 10)


def make_iban(rng: random.Random, country: str = "DE") -> str:
    bban = "".join(str(rng.randrange(10)) for _ in range(18))
    numeric = "".join(str(int(c, 36)) for c in bban + country + "00")
    check = 98 - int(numeric) % 97
    return f"{country}{check:02d}{bban}"


def generate_customers(
    order_rows: int = 1000, *, seed: int = 7, missing_customers: int = 3
) -> CustomerData:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    count = customer_count_for(order_rows)
    if not 0 <= missing_customers < count:
        raise ValueError("missing_customers must be between 0 and the number of customers - 1")
    all_ids = [f"C{n:06d}" for n in range(1, count + 1)]
    missing = sorted(rng.sample(all_ids, missing_customers))
    missing_set = set(missing)
    rows: list[list[str]] = []
    for customer_id in all_ids:
        if customer_id in missing_set:
            continue
        first, last = rng.choice(FIRST), rng.choice(LAST)
        card_payload = "4" + "".join(str(rng.randrange(10)) for _ in range(14))
        card = card_payload + luhn_check_digit(card_payload)
        ref_payload = "".join(str(rng.randrange(10)) for _ in range(15))
        # A wrong check digit: shaped like a card number, never Luhn-valid.
        reference = ref_payload + str((int(luhn_check_digit(ref_payload)) + 1) % 10)
        born = dt.date(1950, 1, 1) + dt.timedelta(days=rng.randrange(365 * 50))
        signup = dt.date(2020, 1, 1) + dt.timedelta(days=rng.randrange(365 * 5))
        rows.append(
            [
                customer_id,
                f"{first} {last}",
                f"{first.lower()}.{last.lower()}{rng.randrange(100)}@example.com",
                f"+44 20 {rng.randrange(1000, 9999)} {rng.randrange(1000, 9999)}",
                f"{card[:4]} {card[4:8]} {card[8:12]} {card[12:]}",
                make_iban(rng),
                born.isoformat(),
                rng.choice(SEGMENTS),
                f"AC-{rng.randrange(100000, 999999)}",
                reference,
                str(rng.randrange(0, 5000)),
                signup.isoformat(),
            ]
        )
    truth = GroundTruth(
        rows=len(rows),
        exact_duplicate_rows=0,
        order_id_duplicate_rows=0,
        missing=dict.fromkeys(HEADER, 0),
        outlier_order_ids=[],
    )
    return CustomerData(
        data=GeneratedData(header=list(HEADER), rows=rows, truth=truth),
        pii_columns=dict(PII_COLUMNS),
        missing_customer_ids=missing,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a synthetic customers CSV.")
    parser.add_argument("--orders", type=int, default=1000, help="row count of the orders file")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    result = generate_customers(args.orders, seed=args.seed)
    result.data.write_csv(args.out)
    print(
        f"Wrote {result.data.truth.rows:,} customers to {args.out} "
        f"(left out: {', '.join(result.missing_customer_ids)})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
