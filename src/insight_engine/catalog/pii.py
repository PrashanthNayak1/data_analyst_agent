"""PII detection: *suggestions* that a data steward confirms or rejects (FR-CAT-04).

Two independent signals:

1. **Values.** For each text column, one SQL pass counts how many non-null
   values look like an email address, a phone number, a payment card number
   or an IBAN. Card and IBAN candidates are then checked with their real
   checksums (Luhn, ISO 13616 mod-97) on a sample, in Python. A checksum
   matters: random 16-digit numbers pass Luhn only 10 % of the time, so a
   column of order numbers is not mistaken for card numbers.
2. **Names.** Column names such as ``email``, ``phone``, ``ssn`` or
   ``date_of_birth`` are suggested even when the values are unremarkable
   (a birth date looks like any other date).

Detection never changes a classification by itself. Until a steward decides,
a suggested column is *treated* as PII and masked (fail closed), but stays
listed as "needs review".

Values never leave the database except the card/IBAN samples, which are only
checksummed in memory and never stored.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg
from psycopg import sql

from insight_engine.domain.enums import ColumnClassification

SUGGEST_SHARE = 0.5  # at least half of the non-null values must match a pattern
CHECKSUM_SHARE = 0.9  # and at least 90 % of the sampled candidates must pass the checksum
CHECKSUM_SAMPLE = 200

EMAIL_RE = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
# Digits with optional +, spaces, dots, dashes and one parenthesised area code.
PHONE_RE = r"^\+?[0-9]?[0-9 .()-]{5,20}[0-9]$"
CARD_RE = r"^[0-9]{4}[ -]?[0-9]{4}[ -]?[0-9]{4}[ -]?[0-9]{1,7}$"
IBAN_RE = r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$"

# Whole-name and token hints. Tokens come from the normalised (snake_case) name.
NAME_HINTS: dict[str, str] = {
    "email": "email",
    "e_mail": "email",
    "email_address": "email",
    "phone": "phone",
    "phone_number": "phone",
    "mobile": "phone",
    "telephone": "phone",
    "ssn": "national_id",
    "social_security_number": "national_id",
    "national_id": "national_id",
    "passport": "national_id",
    "passport_number": "national_id",
    "tax_id": "national_id",
    "dob": "date_of_birth",
    "date_of_birth": "date_of_birth",
    "birth_date": "date_of_birth",
    "birthdate": "date_of_birth",
    "first_name": "person_name",
    "last_name": "person_name",
    "full_name": "person_name",
    "surname": "person_name",
    "given_name": "person_name",
    "customer_name": "person_name",
    "contact_name": "person_name",
    "address": "address",
    "street": "address",
    "street_address": "address",
    "home_address": "address",
    "iban": "iban",
    "card_number": "payment_card",
    "credit_card": "payment_card",
    "ip_address": "ip_address",
}
_TOKEN_HINTS = {"email": "email", "phone": "phone", "ssn": "national_id", "iban": "iban"}


@dataclass(frozen=True)
class PatternCounts:
    non_null: int
    email: int = 0
    phone: int = 0
    card_like: int = 0
    iban_like: int = 0


@dataclass(frozen=True)
class PiiSuggestion:
    kinds: tuple[str, ...]
    reasons: tuple[str, ...]

    def as_dict(self) -> dict[str, list[str]]:
        return {"kinds": list(self.kinds), "reasons": list(self.reasons)}


# ----------------------------------------------------------------------------- checksums


def luhn_valid(value: str) -> bool:
    """Luhn (mod 10) check used by payment card numbers; separators are ignored."""
    digits = [int(c) for c in value if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for index, digit in enumerate(reversed(digits)):
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def iban_valid(value: str) -> bool:
    """ISO 13616 check: move the first four characters to the end, letters to numbers, mod 97."""
    compact = value.replace(" ", "").upper()
    if not re.fullmatch(IBAN_RE, compact):
        return False
    rearranged = compact[4:] + compact[:4]
    number = "".join(str(int(c, 36)) for c in rearranged)  # A=10 ... Z=35
    return int(number) % 97 == 1


# ----------------------------------------------------------------------------- names


def name_hint(column_name: str) -> str | None:
    name = column_name.lower()
    if name in NAME_HINTS:
        return NAME_HINTS[name]
    for token in name.split("_"):
        if token in _TOKEN_HINTS:
            return _TOKEN_HINTS[token]
    return None


# ----------------------------------------------------------------------------- values


def scan_text_columns(
    conn: psycopg.Connection, schema: str, table: str, names: Sequence[str]
) -> dict[str, PatternCounts]:
    """Count pattern matches for every text column in one pass over the table."""
    if not names:
        return {}
    parts: list[sql.Composable] = []
    params: list[str] = []
    for name in names:
        c = sql.Identifier(name)
        compact = sql.SQL("upper(replace({c}, ' ', ''))").format(c=c)
        digits = sql.SQL("length(regexp_replace({c}, '[^0-9]', '', 'g'))").format(c=c)
        parts.append(
            sql.SQL(
                "count({c}), "
                "count(*) FILTER (WHERE {c} ~ %s), "
                "count(*) FILTER (WHERE {c} ~ %s AND {d} BETWEEN 7 AND 15), "
                "count(*) FILTER (WHERE {c} ~ %s AND {d} BETWEEN 13 AND 19), "
                "count(*) FILTER (WHERE {u} ~ %s)"
            ).format(c=c, d=digits, u=compact)
        )
        params.extend([EMAIL_RE, PHONE_RE, CARD_RE, IBAN_RE])
    row = conn.execute(
        sql.SQL("SELECT {} FROM {}").format(
            sql.SQL(", ").join(parts), sql.Identifier(schema, table)
        ),
        params,
    ).fetchone()
    if row is None:  # pragma: no cover - an aggregate query always returns one row
        return {}
    return {
        name: PatternCounts(*(int(v) for v in row[i * 5 : i * 5 + 5]))
        for i, name in enumerate(names)
    }


def _checksum_share(
    conn: psycopg.Connection, schema: str, table: str, name: str, pattern: str, upper: bool
) -> float:
    c = sql.Identifier(name)
    expr = sql.SQL("upper(replace({c}, ' ', ''))").format(c=c) if upper else c
    rows = conn.execute(
        sql.SQL("SELECT DISTINCT {e} FROM {t} WHERE {e} ~ %s LIMIT %s").format(
            e=expr, t=sql.Identifier(schema, table)
        ),
        (pattern, CHECKSUM_SAMPLE),
    ).fetchall()
    if not rows:
        return 0.0
    check = iban_valid if upper else luhn_valid
    return sum(1 for (v,) in rows if check(str(v))) / len(rows)


def suggest(
    column_name: str,
    counts: PatternCounts | None,
    *,
    card_checksum_share: float = 0.0,
    iban_checksum_share: float = 0.0,
) -> PiiSuggestion | None:
    """Combine name and value evidence into a suggestion (or None)."""
    kinds: list[str] = []
    reasons: list[str] = []
    hint = name_hint(column_name)
    if hint is not None:
        kinds.append(hint)
        reasons.append(f"column name suggests {hint.replace('_', ' ')}")
    if counts is not None and counts.non_null > 0:

        def share(n: int) -> float:
            return n / counts.non_null

        checks = [
            ("email", share(counts.email), 1.0, "email addresses"),
            ("payment_card", share(counts.card_like), card_checksum_share, "card numbers (Luhn)"),
            ("iban", share(counts.iban_like), iban_checksum_share, "IBANs (mod-97)"),
            ("phone", share(counts.phone), 1.0, "phone numbers"),
        ]
        for kind, matched, checksum, label in checks:
            if matched >= SUGGEST_SHARE and checksum >= CHECKSUM_SHARE:
                if kind == "phone" and "payment_card" in kinds:
                    continue  # card numbers also look like long phone numbers
                if kind not in kinds:
                    kinds.append(kind)
                reasons.append(f"{matched:.0%} of values look like {label}")
    if not kinds:
        return None
    return PiiSuggestion(tuple(kinds), tuple(reasons))


def detect(
    conn: psycopg.Connection,
    schema: str,
    table: str,
    columns: Sequence[tuple[str, str]],
) -> dict[str, PiiSuggestion]:
    """Suggestions for every column of a table; ``columns`` are (name, postgres type)."""
    text_names = [name for name, pg_type in columns if pg_type == "text"]
    counts = scan_text_columns(conn, schema, table, text_names)
    found: dict[str, PiiSuggestion] = {}
    for name, _ in columns:
        c = counts.get(name)
        card = iban = 0.0
        if c is not None and c.non_null:
            if c.card_like / c.non_null >= SUGGEST_SHARE:
                card = _checksum_share(conn, schema, table, name, CARD_RE, upper=False)
            if c.iban_like / c.non_null >= SUGGEST_SHARE:
                iban = _checksum_share(conn, schema, table, name, IBAN_RE, upper=True)
        suggestion = suggest(name, c, card_checksum_share=card, iban_checksum_share=iban)
        if suggestion is not None:
            found[name] = suggestion
    return found


# ----------------------------------------------------------------------------- policy


def effective_classification(
    reviewed: str | None, suggestion: object | None
) -> ColumnClassification:
    """The classification to enforce: the steward's decision, else fail closed on suggestions."""
    if reviewed is not None:
        return ColumnClassification(reviewed)
    return ColumnClassification.PII if suggestion else ColumnClassification.INTERNAL


MASK = "•••"


def mask_value(value: object) -> object:
    """Replace a value with a fixed mask: no length or prefix is revealed."""
    return None if value is None else MASK
