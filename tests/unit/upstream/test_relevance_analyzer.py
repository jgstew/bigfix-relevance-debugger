"""Tests for upstream/relevance_analyzer.py, written to move with it.

Like the module, these import only the stdlib, pytest and
bigfix-relevance-analyzer, and run the real analyzer (it is pure and offline).
"""

from __future__ import annotations

import dataclasses

import pytest
from bigfix_relevance_analyzer import (
    COST_RULES,
    CostRule,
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
        ("names of (bes computers", "looks like session relevance"),
        (
            'names of (bes fixlets; files of folder "/tmp")',
            "mixes session (bes fixlets) and client (files, folder) inspectors, so trying both",
        ),
    ],
)
def test_fit_reason_says_why_in_a_phrase(text, reason):
    assert fit_reason(dialect_fit(text)) == reason


def test_fit_reason_for_mixed_without_names():
    fit = DialectFit(dialects=frozenset({Dialect.CLIENT, Dialect.SESSION}), basis="mixed")

    assert fit_reason(fit) == "mixes session and client inspectors, so trying both"


def test_fit_reason_names_at_most_three_then_counts_the_rest():
    fit = DialectFit(
        dialects=frozenset({Dialect.CLIENT}),
        basis="resolved",
        client_only=("a", "b", "c", "d", "e"),
    )

    assert fit_reason(fit) == "only client relevance has a, b, c (+2 more)"
    assert fit_reason(fit, limit=5) == "only client relevance has a, b, c, d, e"


@pytest.mark.parametrize("limit", [0, -1])
def test_fit_reason_refuses_a_limit_below_one(limit):
    fit = DialectFit(dialects=frozenset({Dialect.CLIENT}), basis="resolved", client_only=("a",))

    with pytest.raises(ValueError, match="limit"):
        fit_reason(fit, limit=limit)


def test_fit_reason_for_resolved_without_names_names_the_dialect():
    fit = DialectFit(dialects=frozenset({Dialect.SESSION}), basis="resolved")

    assert fit_reason(fit) == "session relevance"


@pytest.mark.parametrize(
    ("dialects", "reason"),
    [
        ({Dialect.CLIENT}, "nothing says which dialect; assuming client relevance"),
        ({Dialect.SESSION}, "nothing says which dialect; assuming session relevance"),
        (
            {Dialect.CLIENT, Dialect.SESSION},
            "nothing says which dialect, so trying both",
        ),
    ],
)
def test_fit_reason_for_an_unknown_basis_follows_its_dialects(dialects, reason):
    # A basis added later still gets a sentence, not an exception, and it
    # agrees with the dialects that will run.
    fit = DialectFit(dialects=frozenset(dialects), basis="something new")

    assert fit_reason(fit) == reason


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


# --- still ours ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("owner", "attribute"),
    [(DialectFit, "reason"), (CostRule, "platforms")],
)
def test_the_analyzer_has_not_shipped_these_yet(owner, attribute):
    """Once it has, delete ours and use the analyzer's (AGENTS.md's upstream rule).

    test_upstream_rules.py only catches a top-level name the analyzer exports
    (as METRIC_LABELS would be); these are planned as attributes, so it can't.
    """
    assert not hasattr(owner, attribute), (
        f"the analyzer now has {owner.__name__}.{attribute}: drop ours and use it"
    )
