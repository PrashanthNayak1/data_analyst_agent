"""Pure-logic tests for Phase 3a: PII checks, access decisions, masking, rule configs."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from insight_engine.catalog import pii
from insight_engine.catalog.access import _decide
from insight_engine.catalog.columns import mask_issue_samples
from insight_engine.catalog.service import _clean_tags, _like_pattern
from insight_engine.core.errors import ValidationFailedError
from insight_engine.domain.enums import ColumnClassification, DatasetPermissionLevel, OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.quality import rules
from insight_engine.synthetic.customers import (
    HEADER,
    customer_count_for,
    generate_customers,
    luhn_check_digit,
)
from insight_engine.synthetic.customers import (
    main as customers_main,
)

# ----------------------------------------------------------------------------- checksums


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("4111 1111 1111 1111", True),  # the well-known Visa test number
        ("4111-1111-1111-1112", False),
        ("5555555555554444", True),
        ("1234", False),  # too short to be a card
        ("4111 1111 1111 1111 1111", False),  # 20 digits: too long
    ],
)
def test_luhn(value: str, valid: bool) -> None:
    assert pii.luhn_valid(value) is valid


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("GB82 WEST 1234 5698 7654 32", True),  # the ISO 13616 example IBAN
        ("gb82west12345698765432", True),  # case and spaces do not matter
        ("GB83 WEST 1234 5698 7654 32", False),  # wrong check digits
        ("GB82", False),
    ],
)
def test_iban(value: str, valid: bool) -> None:
    assert pii.iban_valid(value) is valid


def test_generated_check_digits_are_valid() -> None:
    payload = "411111111111111"
    assert pii.luhn_valid(payload + luhn_check_digit(payload))


# ----------------------------------------------------------------------------- suggestions


@pytest.mark.parametrize(
    ("name", "hint"),
    [
        ("email", "email"),
        ("customer_email", "email"),  # token hint
        ("date_of_birth", "date_of_birth"),
        ("dob", "date_of_birth"),
        ("full_name", "person_name"),
        ("product_name", None),  # "name" alone is not a hint
        ("revenue", None),
    ],
)
def test_name_hints(name: str, hint: str | None) -> None:
    assert pii.name_hint(name) == hint


def test_value_evidence_needs_the_share_and_the_checksum() -> None:
    emails = pii.PatternCounts(non_null=100, email=60)
    assert pii.suggest("contact", emails) == pii.PiiSuggestion(
        ("email",), ("60% of values look like email addresses",)
    )
    assert pii.suggest("contact", pii.PatternCounts(non_null=100, email=40)) is None

    cards = pii.PatternCounts(non_null=100, card_like=100)
    # Card-shaped values that fail Luhn are order numbers, not cards.
    assert pii.suggest("ref", cards, card_checksum_share=0.1) is None
    found = pii.suggest("ref", cards, card_checksum_share=1.0)
    assert found is not None
    assert found.kinds == ("payment_card",)

    ibans = pii.PatternCounts(non_null=10, iban_like=10)
    assert pii.suggest("acct", ibans, iban_checksum_share=0.95) is not None
    assert pii.suggest("acct", ibans, iban_checksum_share=0.5) is None


def test_card_numbers_are_not_also_reported_as_phones() -> None:
    both = pii.PatternCounts(non_null=10, card_like=10, phone=10)
    found = pii.suggest("x", both, card_checksum_share=1.0)
    assert found is not None
    assert found.kinds == ("payment_card",)


def test_name_and_value_evidence_combine() -> None:
    found = pii.suggest("phone", pii.PatternCounts(non_null=5, phone=5))
    assert found is not None
    assert found.kinds == ("phone",)
    assert len(found.reasons) == 2  # the name and the values
    assert found.as_dict()["kinds"] == ["phone"]
    assert pii.suggest("notes", pii.PatternCounts(non_null=0)) is None


def test_effective_classification_fails_closed() -> None:
    suggestion = {"kinds": ["email"]}
    assert pii.effective_classification(None, suggestion) is ColumnClassification.PII
    assert pii.effective_classification(None, None) is ColumnClassification.INTERNAL
    # A steward's decision always wins, in both directions.
    assert pii.effective_classification("public", suggestion) is ColumnClassification.PUBLIC
    assert pii.effective_classification("pii", None) is ColumnClassification.PII
    assert pii.mask_value(None) is None
    assert pii.mask_value("secret@example.com") == pii.MASK


# ----------------------------------------------------------------------------- access


def _ctx(role: OrgRole) -> SecurityContext:
    return SecurityContext(uuid.uuid4(), "o", "o", uuid.uuid4(), "u@example.test", role)


READ, EDIT, OWN = (
    DatasetPermissionLevel.READER,
    DatasetPermissionLevel.EDITOR,
    DatasetPermissionLevel.OWNER,
)


@pytest.mark.parametrize(
    ("role", "restricted", "level", "expected"),
    [
        # (read, edit, manage grants, see PII)
        (OrgRole.ORG_ADMIN, True, None, (True, True, True, True)),
        (OrgRole.DATA_STEWARD, False, None, (True, True, True, True)),
        (OrgRole.ANALYST, False, None, (True, False, False, False)),
        (OrgRole.VIEWER, False, None, (True, False, False, False)),
        (OrgRole.DATA_STEWARD, True, None, (False, False, False, False)),
        (OrgRole.DATA_STEWARD, True, READ, (True, False, False, True)),
        (OrgRole.DATA_STEWARD, True, EDIT, (True, True, False, True)),
        (OrgRole.DATA_STEWARD, True, OWN, (True, True, True, True)),
        (OrgRole.ANALYST, True, None, (False, False, False, False)),
        # A grant never widens what the role allows: an analyst "owner" still cannot edit.
        (OrgRole.ANALYST, True, OWN, (True, False, False, False)),
    ],
)
def test_access_matrix(
    role: OrgRole,
    restricted: bool,
    level: DatasetPermissionLevel | None,
    expected: tuple[bool, bool, bool, bool],
) -> None:
    a = _decide(_ctx(role), restricted=restricted, level=level)
    assert (a.can_read, a.can_edit, a.can_manage_grants, a.can_see_pii) == expected


# ----------------------------------------------------------------------------- masking


def test_issue_samples_are_masked_only_when_needed() -> None:
    samples = [{"row_id": 1, "source_line": 2, "value": "a@b.com"}]
    assert mask_issue_samples("email", samples, set()) == samples
    assert mask_issue_samples("amount", samples, {"email"}) == samples
    masked = mask_issue_samples("email", samples, {"email"})
    assert masked == [{"row_id": 1, "source_line": 2, "value": pii.MASK}]
    # Multi-column issues have no single column: fail closed when any column is PII.
    keyed = [{"key": "x | y", "occurrences": 2}]
    assert mask_issue_samples(None, keyed, {"email"})[0]["key"] == pii.MASK


# ----------------------------------------------------------------------------- helpers


def test_tags_are_normalised_and_bounded() -> None:
    assert _clean_tags([" Sales ", "sales", "EU"]) == ["sales", "eu"]
    with pytest.raises(ValidationFailedError):
        _clean_tags([""])
    with pytest.raises(ValidationFailedError):
        _clean_tags([f"t{i}" for i in range(21)])


def test_like_wildcards_are_escaped() -> None:
    assert _like_pattern("50%_off\\") == "%50\\%\\_off\\\\%"


# ----------------------------------------------------------------------------- referential


def test_referential_config_and_type_check() -> None:
    ref = uuid.uuid4()
    config = rules.parse_config(
        "referential", {"column": "customer_id", "ref_dataset_id": str(ref), "ref_column": "id"}
    )
    assert isinstance(config, rules.ReferentialConfig)
    assert config.ref_dataset_id == ref
    assert rules.referenced_columns(config) == ["customer_id"]
    rules.check_reference(config, {"customer_id": "bigint"}, {"id": "numeric"})  # both numbers
    with pytest.raises(ValidationFailedError, match="cannot be compared"):
        rules.check_reference(config, {"customer_id": "text"}, {"id": "bigint"})
    with pytest.raises(ValidationFailedError, match="Unknown column"):
        rules.check_reference(config, {"customer_id": "text"}, {"other": "text"})
    with pytest.raises(ValidationFailedError):
        rules.parse_config("referential", {"column": "c", "ref_dataset_id": "not-a-uuid"})
    assert rules.type_family("date") == rules.type_family("timestamptz") == "temporal"


# ----------------------------------------------------------------------------- generator


def test_customer_generator_plants_what_it_says() -> None:
    result = generate_customers(1000, seed=3, missing_customers=4)
    ids = [row[0] for row in result.data.rows]
    assert len(ids) == customer_count_for(1000) - 4
    assert not set(result.missing_customer_ids) & set(ids)
    column = {name: [r[HEADER.index(name)] for r in result.data.rows] for name in HEADER}
    assert all(pii.luhn_valid(v) for v in column["payment_card"])
    assert not any(pii.luhn_valid(v) for v in column["reference_number"])
    assert all(pii.iban_valid(v) for v in column["bank_account"])
    assert generate_customers(1000, seed=3, missing_customers=4) == result  # reproducible
    with pytest.raises(ValueError, match="missing_customers"):
        generate_customers(10, missing_customers=10)


def test_customer_generator_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "customers.csv"
    assert customers_main(["--orders", "100", "--out", str(out)]) == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(HEADER)
    assert len(lines) == 1 + customer_count_for(100) - 3
    assert "left out" in capsys.readouterr().out
