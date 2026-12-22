"""Tests for upstream/relevance_analyzer.py, written to move with it.

Like the module, these import only the stdlib, pytest and
bigfix-relevance-analyzer, and run the real analyzer (it is pure and offline).
"""

from __future__ import annotations

import dataclasses

import pytest
from bigfix_relevance_analyzer import (
    COST_RULES,
    Dialect,
    DialectFit,
    RelevanceComplexity,
    analyze_relevance_complexity,
    dialect_fit,
)

from bigfix_relevance_debugger.upstream.relevance_analyzer import (
    METRIC_LABELS,
    cost_rule_platforms,
    fit_reason,
    metric_label,
)

# --- fit_reason --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("now", "valid as either client or session relevance"),
        ("names of bes computers", "only session relevance has bes computers"),
        ("name of operating system", "only type-checks as client relevance"),
        ("name of operating sytem", "type-checks as neither dialect; assuming client relevance"),
        ("name of (operating system", "nothing says which dialect; assuming client relevance"),
        (
            'names of (bes fixlets; files of folder "/tmp")',
            "mixes session (bes fixlets) and client (files, folder) inspectors, so trying both",
        ),
    ],
)
def test_fit_reason_says_why_in_a_phrase(text, reason):
    assert fit_reason(dialect_fit(text)) == reason


def test_fit_reason_for_a_classified_statement():
    # Not reachable from a short text reliably, so built directly.
    fit = DialectFit(dialects=frozenset({Dialect.SESSION}), basis="classified")

    assert fit_reason(fit) == "looks like session relevance"


def test_fit_reason_for_mixed_without_names():
    fit = DialectFit(dialects=frozenset({Dialect.CLIENT, Dialect.SESSION}), basis="mixed")

    assert fit_reason(fit) == "mixes session and client inspectors, so trying both"


@pytest.mark.parametrize(
    ("session_only", "client_only"), [(("bes computers",), ()), ((), ("files",))]
)
def test_fit_reason_for_mixed_with_names_on_one_side_only(session_only, client_only):
    # Names only when both sides have some; one side alone reads as no names.
    fit = DialectFit(
        dialects=frozenset({Dialect.CLIENT, Dialect.SESSION}),
        basis="mixed",
        session_only=session_only,
        client_only=client_only,
    )

    assert fit_reason(fit) == "mixes session and client inspectors, so trying both"


@pytest.mark.parametrize("dialects", [frozenset({Dialect.CLIENT, Dialect.SESSION}), frozenset()])
@pytest.mark.parametrize(
    ("basis", "client_only", "reason"),
    [
        ("resolved", ("files",), "only  relevance has files"),
        ("resolved", (), " relevance"),
        ("type-check", (), "only type-checks as  relevance"),
        ("classified", (), "looks like  relevance"),
    ],
)
def test_fit_reason_names_no_dialect_unless_there_is_exactly_one(
    dialects, basis, client_only, reason
):
    # Pins today's wording, double space included: these bases don't come
    # with two dialects or none from dialect_fit, and the blank is a known
    # oddity to fix on its own, not while moving the code.
    fit = DialectFit(dialects=dialects, basis=basis, client_only=client_only)

    assert fit_reason(fit) == reason


def test_fit_reason_names_at_most_three_then_counts_the_rest():
    fit = DialectFit(
        dialects=frozenset({Dialect.CLIENT}),
        basis="resolved",
        client_only=("a", "b", "c", "d", "e"),
    )

    assert fit_reason(fit) == "only client relevance has a, b, c (+2 more)"
    assert fit_reason(fit, limit=5) == "only client relevance has a, b, c, d, e"


def test_fit_reason_for_resolved_without_names_names_the_dialect():
    fit = DialectFit(dialects=frozenset({Dialect.SESSION}), basis="resolved")

    assert fit_reason(fit) == "session relevance"


def test_fit_reason_has_a_phrase_for_an_unknown_basis():
    # A basis added later still gets a sentence, not an exception.
    fit = DialectFit(dialects=frozenset({Dialect.CLIENT}), basis="something new")

    assert fit_reason(fit) == "nothing says which dialect; assuming client relevance"


# --- metric labels -----------------------------------------------------------------

# Exercises most metrics at once, so contributions() names many of them.
BUSY = (
    'if exists (it as string; item 0 of (1, 2), "x") whose (it as string contains "a" '
    'and not (it = "b")) of files of folder "/etc" then (sha1 of file "/etc/hosts") else ($)'
)


def test_every_contribution_has_a_label():
    names = {name for name, _ in analyze_relevance_complexity(BUSY).contributions}

    assert len(names) > 10  # the statement really is busy
    assert names <= set(METRIC_LABELS)


def test_every_label_names_a_complexity_metric():
    # Catches a metric renamed in the analyzer: its label would silently go unused.
    fields = {f.name for f in dataclasses.fields(RelevanceComplexity)}

    assert set(METRIC_LABELS) <= fields


def test_metric_labels_say_exactly_this():
    # These words reach the badge hints and the bridge's `badges` (the iOS app).
    assert dict(METRIC_LABELS) == {
        "token_count": "length",
        "max_paren_depth": "nesting",
        "boolean_operators": "and/or/not",
        "of_count": "'of's",
        "max_of_chain": "longest 'of' chain",
        "whose_clauses": "'whose' filters",
        "unfiltered_tuple_commas": "unfiltered tuple items",
        "max_unfiltered_tuple_commas": "widest unfiltered tuple",
        "conditional_branches": "if/then/else",
        "max_conditional_depth": "nested ifs",
        "iteration_keywords": "it/item references",
        "semicolon_clauses": "; clauses",
        "string_literals": "strings",
        "unique_identifiers": "distinct names",
        "error_tokens": "unreadable text",
        "evaluation_cost": "evaluation cost",
    }


def test_metric_label_falls_back_to_the_name_in_words():
    assert metric_label("max_of_chain") == "longest 'of' chain"
    assert metric_label("some_new_metric") == "some new metric"


def test_metric_labels_are_read_only():
    with pytest.raises(TypeError):
        METRIC_LABELS["token_count"] = "x"  # type: ignore[index]


# --- cost_rule_platforms -----------------------------------------------------------


def _rule(label: str):
    [rule] = [r for r in COST_RULES if r.label == label]
    return rule


def test_cost_rule_platforms_are_the_client_platforms_of_its_inspectors():
    assert cost_rule_platforms(_rule("wmi query")) == ("windows",)
    assert cost_rule_platforms(_rule("package database")) == ("debian", "rhel", "ubuntu")


def test_cost_rule_platforms_of_a_session_rule_are_empty():
    assert cost_rule_platforms(_rule("applicable computer expansion")) == ()
