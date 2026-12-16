"""The form of the ledger in PostgreSQL, without a database (F5-E1b, 02 §5.8.6).

The sequences of ``escenarios`` cover every template; what ``ledger.post_event`` receives
(``payload``) read back as stored (``as_stored``) is exactly what the reconciliation compares
(``reconcile.stored``); and the rules that migration 0006 loads into ``ledger.template_rules``
are the rules of the library.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pglast import ast as pg
from pglast import parse_sql

from kbot.core import jcs
from kbot.ledger.accounts import QUALIFIERS
from kbot.ledger.db import as_stored, payload, reconciliar_grupos
from kbot.ledger.entries import CLOSES, RULES, Template
from kbot.ledger.reconcile import stored
from tests.unit.ledger.escenarios import SEQUENCES, templates

VERSIONS = Path(__file__).resolve().parents[3] / "migrations" / "versions"
# 0006 loads the rules of F5-E1; 0007 adds those of the corrections (F5-E2b).
MIGRATIONS = (VERSIONS / "0006_ledger.sql", VERSIONS / "0007_resultados.sql")


def test_the_sequences_cover_every_template() -> None:
    covered: set[Template] = set()
    for build in SEQUENCES.values():
        covered |= templates(build("x"))
    assert covered == set(Template)


@pytest.mark.parametrize("name", sorted(SEQUENCES))
def test_the_payload_read_back_is_what_the_reconciliation_compares(name: str) -> None:
    libro = SEQUENCES[name](name)
    groups = [payload(record) for record in libro.records]
    for record, group in zip(libro.records, groups, strict=True):
        assert as_stored(json.loads(json.dumps(group))) == stored(record, record.request)
        assert group["request"] == json.loads(jcs.canonicalize(record.request))
    assert reconciliar_grupos(groups).consistente


def test_a_changed_amount_is_found_by_the_reconciliation() -> None:
    groups = [payload(record) for record in SEQUENCES["spot"]("spot").records]
    groups[2]["entries"][0]["postings"][0]["amount"] = "1"
    result = reconciliar_grupos(groups)
    assert not result.consistente and result.event_id == groups[2]["event_id"]


def _rows_of_the_migration() -> set[tuple[object, ...]]:
    rows: set[tuple[object, ...]] = set()
    for migration in MIGRATIONS:
        for raw in parse_sql(migration.read_text(encoding="utf-8")):
            stmt = raw.stmt
            if isinstance(stmt, pg.InsertStmt) and stmt.relation.relname == "template_rules":
                rows |= {
                    tuple(
                        value.val.sval if isinstance(value.val, pg.String) else value.val.boolval
                        for value in row
                    )
                    for row in stmt.selectStmt.valuesLists
                }
    if not rows:
        raise AssertionError("the migrations load no rule")
    return rows


def library_rules() -> set[tuple[object, ...]]:
    return {
        (
            str(template),
            str(rule.kind),
            str(rule.label),
            str(rule.sign),
            rule.required,
            rule.kind in CLOSES.get(template, frozenset()),
            ",".join(QUALIFIERS[rule.kind]),
        )
        for template, rules in RULES.items()
        for rule in rules
    }


def test_the_rules_of_the_migration_are_those_of_the_library() -> None:
    assert _rows_of_the_migration() == library_rules()


def test_every_kind_a_template_closes_has_a_rule() -> None:
    for template, kinds in CLOSES.items():
        assert kinds <= {rule.kind for rule in RULES[template]}, template
