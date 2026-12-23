"""Helpers meant for bigfix-relevance-analyzer, kept here until it ships them.

Each turns analyzer data into something a front end can show, so every
consumer (a CLI, the language server's hovers, an editor extension, this app)
would say the same thing. Imports only the stdlib and the analyzer's public
API. Where each would live in the analyzer:

* :func:`fit_reason` -> ``DialectFit.reason``
  (jgstew/bigfix-relevance-analyzer#277)
* :data:`METRIC_LABELS` / :func:`metric_label` -> beside
  ``RelevanceComplexity.contributions`` (jgstew/bigfix-relevance-analyzer#278)
* :func:`cost_rule_platforms` -> ``CostRule.platforms``
  (jgstew/bigfix-relevance-analyzer#279)
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from bigfix_relevance_analyzer import CostRule, Dialect, DialectFit, lookup

__all__ = ["METRIC_LABELS", "cost_rule_platforms", "fit_reason", "metric_label"]


def _names(names: tuple[str, ...], limit: int) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" (+{len(names) - limit} more)" if len(names) > limit else "")


def fit_reason(fit: DialectFit, *, limit: int = 3) -> str:
    """Why ``fit`` chose its dialects, in a phrase: one per ``DialectFit.basis``.

    ``"only session relevance has bes computers"``, ``"valid as either client
    or session relevance"``, ... Names the references that decided it, at
    most ``limit`` (at least 1) of them and then how many more. A basis this
    doesn't know reads like the ``"default"`` one, but names the dialects
    ``fit`` chose.
    """
    if limit < 1:
        raise ValueError(f"limit must be at least 1, not {limit}")
    only = next(iter(fit.dialects)) if len(fit.dialects) == 1 else None
    kind = only.value if only else ""
    match fit.basis:
        case "resolved":
            names = fit.session_only if only is Dialect.SESSION else fit.client_only
            return (
                f"only {kind} relevance has {_names(names, limit)}"
                if names
                else f"{kind} relevance"
            )
        case "type-check":
            return f"only type-checks as {kind} relevance"
        case "either":
            return "valid as either client or session relevance"
        case "unclear":
            return "type-checks as neither dialect; assuming client relevance"
        case "mixed":
            if fit.session_only and fit.client_only:
                return (
                    f"mixes session ({_names(fit.session_only, limit)}) and client "
                    f"({_names(fit.client_only, limit)}) inspectors, so trying both"
                )
            return "mixes session and client inspectors, so trying both"
        case "classified":
            return f"looks like {kind} relevance"
        case _:
            if only is None:
                return "nothing says which dialect, so trying both"
            return f"nothing says which dialect; assuming {kind} relevance"


METRIC_LABELS: Mapping[str, str] = MappingProxyType(
    {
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
)
"""Plain words for the metric names ``RelevanceComplexity.contributions`` reports."""


def metric_label(name: str) -> str:
    """:data:`METRIC_LABELS`' words for ``name``; a metric without one, in words."""
    return METRIC_LABELS.get(name, name.replace("_", " "))


def cost_rule_platforms(rule: CostRule) -> tuple[str, ...]:
    """The client platforms defining any inspector ``rule`` names, sorted.

    Empty for a rule about session inspectors, which no endpoint runs.
    """
    return tuple(sorted({p for name in rule.anchors for i in lookup(name) for p in i.platforms}))
