"""Tests for analysis.py: analyzer output -> plain view-model the UI renders.

Everything here runs the real analyzer (it is pure and offline), so these
tests also pin the slice of its behaviour the UI depends on.
"""

from __future__ import annotations

import dataclasses

import pytest
from bigfix_relevance_analyzer import Dialect, LintConfig, lint_text

from bigfix_relevance_debugger import analysis
from bigfix_relevance_debugger.analysis import (
    AnalysisView,
    AutofixView,
    SpanView,
    SuggestionFix,
    editor_decorations,
    missing_fix_reason,
    name_key,
    suggestion_fix,
    summarize,
)

WHOSE_EXAMPLE = 'names of files whose (size of it > 1000) of folder "/etc"'
# The analyzer's own autofix example: `setting` mid-chain should be plural.
SETTING = 'exists values of setting "x" of client'


def test_valid_expression_has_no_parse_error_and_can_break_down():
    view = summarize("name of operating system")

    assert isinstance(view, AnalysisView)
    assert view.parse_error is None
    assert view.can_breakdown is True
    assert view.breakdown_disabled_reason is None
    assert view.findings == ()


def test_valid_expression_type_summary():
    view = summarize("name of operating system")

    assert view.type_summary == "singular string"
    assert view.type_errors == ()


def test_valid_expression_complexity():
    view = summarize("name of operating system")

    assert view.complexity_score > 0
    assert view.evaluation_cost == 0
    assert view.costly_inspectors == ()


def test_costly_inspectors_surface():
    view = summarize('names of files of descendant folders of folder "/"')

    assert "folder recursion" in view.costly_inspectors
    assert view.evaluation_cost > 0


@pytest.mark.parametrize(
    ("text", "run", "dialect"),
    [
        ("name of operating system", ("client",), "client"),
        ("names of bes computers", ("session",), "session"),
        # Session first: the issue asks for session results to be listed first.
        ("now", ("session", "client"), "session + client"),
        (
            "names of bes computers whose (name of it = computer name)",
            ("session", "client"),
            "session + client",
        ),
        # A typo: client, not a query to the root server as well.
        ("name of operating sytem", ("client",), "client"),
    ],
)
def test_auto_dialect_decides_what_runs(text, run, dialect):
    view = summarize(text)

    assert view.dialect_mode == "auto"
    assert view.run_dialects == run
    assert view.dialect == dialect


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("name of operating system", "only type-checks as client"),
        ("names of bes computers", "bes computers"),
        ("now", "either"),
        ("names of bes computers whose (name of it = computer name)", "computer name"),
        ("name of (operating system", "assuming client"),
        ("name of operating sytem", "neither dialect; assuming client"),
        ("names of (bes computers", "looks like session"),
    ],
)
def test_auto_dialect_says_why(text, words):
    assert words in summarize(text).dialect_reason


@pytest.mark.parametrize(
    ("mode", "run"),
    [("client", ("client",)), ("session", ("session",)), ("both", ("session", "client"))],
)
def test_dialect_override_narrows_or_widens_the_run(mode, run):
    view = summarize("now", mode)

    assert view.dialect_mode == mode
    assert view.run_dialects == run
    assert "set to" in view.dialect_reason


@pytest.mark.parametrize(
    ("text", "mode", "optional"),
    [
        # Auto added session only because the expression is valid in either.
        ("now", "auto", True),
        ("names of bes computers whose (name of it = computer name)", "auto", True),
        # Session is the point of these runs.
        ("names of bes computers", "auto", False),
        ("now", "both", False),
        ("now", "session", False),
        # No session at all.
        ("name of operating system", "auto", False),
        ("now", "client", False),
    ],
)
def test_session_is_optional_only_when_auto_added_it_beside_client(text, mode, optional):
    assert summarize(text, mode).session_optional is optional


def test_unknown_dialect_mode_is_rejected():
    with pytest.raises(ValueError, match="dialect"):
        summarize("now", "sometimes")


def test_session_only_expression_is_analyzed_and_linted_as_session():
    view = summarize("names of bes computers")

    # As client relevance it is unknown; as session relevance it type-checks.
    assert view.type_summary == "plural string"
    assert view.findings == ()


@pytest.mark.parametrize(
    ("text", "mode", "lint_dialect"),
    [
        ("names of bes computers", "auto", "session"),
        ("name of operating system", "auto", "client"),
        # Runs both ways: linted as client, which Breakdown evaluates too.
        ("now", "auto", "client"),
        ("now", "session", "session"),
        ("now", "both", "client"),
    ],
)
def test_lint_dialect_is_what_the_findings_were_linted_in(text, mode, lint_dialect):
    # The editor's language server is forced to this, so its squiggles and
    # the findings table always agree.
    assert summarize(text, mode).lint_dialect == lint_dialect


def test_session_only_expression_cannot_break_down_yet():
    view = summarize("names of bes computers")

    assert view.can_breakdown is False
    assert view.breakdown_disabled_reason is not None
    assert "session" in view.breakdown_disabled_reason.lower()


def test_expression_run_both_ways_breaks_down_as_client():
    view = summarize("now")

    assert view.can_breakdown is True
    assert view.levels


def test_parse_error_reports_line_and_column():
    view = summarize("name of (operating system")

    assert view.parse_error is not None
    assert view.parse_error.line == 1
    assert view.parse_error.column == 26
    assert view.parse_error.offset == 25
    assert "expected ')'" in view.parse_error.message


def test_parse_error_disables_breakdown_with_a_reason():
    view = summarize("name of (operating system")

    assert view.can_breakdown is False
    assert view.levels == ()
    assert view.breakdown_disabled_reason is not None
    assert "parse" in view.breakdown_disabled_reason.lower()


def test_parse_error_has_no_type_summary():
    assert summarize("name of (operating system").type_summary is None


def test_empty_text_cannot_break_down():
    view = summarize("   ")

    assert view.parse_error is not None
    assert view.can_breakdown is False


def test_lint_finding_with_suggestions():
    view = summarize("name of operating sytem")

    assert view.parse_error is None
    [finding] = view.findings
    assert finding.code == "unknown-inspector"
    assert finding.severity == "warning"
    assert finding.line == 1
    assert "operating system" in [f.suggestion for f in finding.fixes]


def test_type_error_surfaces_as_type_error_and_finding():
    view = summarize("(name of operating system) + 1")

    assert view.type_errors
    assert "'+'" in view.type_errors[0]
    assert [f.code for f in view.findings] == ["type-error"]
    assert view.findings[0].severity == "error"


@pytest.mark.parametrize("lead", ["\n\n", "  \n \n  "])
def test_finding_lines_count_the_text_as_typed(lead):
    # lint_text counts lines from text.strip(); the parse banner counts the
    # text as typed. Both must say line 3.
    view = summarize(lead + SETTING)

    assert view.findings[0].line == 3
    assert summarize(lead + "(1 +").parse_error.line == 3  # type: ignore[union-attr]


def test_finding_spans_are_plain_offsets():
    view = summarize("(name of operating system) + 1")

    assert [(s.start, s.end) for s in view.findings[0].spans] == [(0, 30)]


@pytest.mark.parametrize("lead", ["  ", "\n", " \n\t"])
def test_finding_spans_index_the_text_as_typed(lead):
    # lint_text analyses text.strip(), so its spans start after any leading
    # whitespace; the view's spans must index what the editor shows.
    text = lead + "name of operating sytem"

    [span] = summarize(text).findings[0].spans

    assert text[span.start : span.end] == "operating sytem"


def test_unknown_name_spans_carry_their_own_message_and_leads():
    view = summarize("nme of operating sytem")

    first, second = view.findings[0].spans
    assert isinstance(first, SpanView)
    assert "`nme`" in (first.message or "") and "operating sytem" not in (first.message or "")
    assert "`operating sytem`" in (second.message or "")
    assert second.suggestions[0] == "operating system"
    assert "operating system" not in first.suggestions


def test_span_leads_are_the_analyzers_own(monkeypatch):
    # Each span's leads come from lint (TextSpan.suggestions), not a second search.
    real_lint_text = analysis.lint_text

    def lint_text_with_marked_leads(text, config):
        return [
            dataclasses.replace(
                f,
                spans=tuple(
                    dataclasses.replace(s, suggestions=(f"lead {i}",)) if s.suggestions else s
                    for i, s in enumerate(f.spans)
                ),
            )
            for f in real_lint_text(text, config)
        ]

    monkeypatch.setattr(analysis, "lint_text", lint_text_with_marked_leads)
    view = summarize("nme of operating sytem")

    first, second = view.findings[0].spans
    assert (first.suggestions, second.suggestions) == (("lead 0",), ("lead 1",))
    assert [f.suggestion for f in view.findings[0].fixes] == ["lead 0", "lead 1"]


def test_span_leads_match_lint_for_every_use_of_a_name():
    [finding] = lint_text(
        "nme of NME of operating sytem", LintConfig(dialect=Dialect.CLIENT, suggest=True)
    )
    view = summarize("nme of NME of operating sytem", "client")

    assert [s.suggestions for s in view.findings[0].spans] == [s.suggestions for s in finding.spans]
    assert view.findings[0].spans[0].suggestions == view.findings[0].spans[1].suggestions


@pytest.mark.parametrize(
    ("written", "key"),
    [
        ("nme", "nme"),
        ("Operating  Sytem", "operating sytem"),
        ("operating\n\tSYSTEM", "operating system"),
        (" Operating System ", "operating system"),
        # lower(), not casefold(): ß stays ß
        ("STRASSE ß", "strasse ß"),
    ],
)
def test_name_key_folds_case_and_spacing(written, key):
    assert name_key(written) == key
    # Here only until the debugger switches to the analyzer's normalize_phrase
    # (jgstew/bigfix-relevance-analyzer#290), which these cases pin it against.
    assert name_key.__module__ == analysis.__name__


def test_other_spans_have_no_leads():
    [span] = summarize("(name of operating system) + 1").findings[0].spans

    assert span.suggestions == ()


# --- fixes -------------------------------------------------------------------


def test_each_lead_is_a_fix_that_replaces_the_name():
    view = summarize("  name of operating sytem\n")

    fix = view.findings[0].fixes[0]
    assert fix == SuggestionFix(
        name="operating sytem",
        suggestion="operating system",
        label="operating system",
        spans=((10, 25),),
    )
    assert [f.suggestion for f in view.findings[0].fixes] == list(
        view.findings[0].spans[0].suggestions
    )
    assert (
        suggestion_fix(view, "operating sytem", "operating system")
        == "  name of operating system\n"
    )


def test_a_fix_replaces_every_use_of_the_name():
    view = summarize("nme of NME of operating system")

    [finding] = view.findings
    fix = finding.fixes[0]
    assert fix.name == "nme"
    assert len(fix.spans) == 2
    assert len(finding.fixes) == len(finding.spans[0].suggestions)  # one per lead, not per use
    assert (
        suggestion_fix(view, "nme", fix.suggestion)
        == f"{fix.suggestion} of {fix.suggestion} of operating system"
    )


def test_fixes_are_per_name_and_say_which_name_when_there_are_several():
    view = summarize("nme of operating sytem")

    fixes = view.findings[0].fixes
    assert {f.name for f in fixes} == {"nme", "operating sytem"}
    fix = next(f for f in fixes if f.suggestion == "operating system")
    assert fix.label == "operating sytem \u2192 operating system"
    assert suggestion_fix(view, "operating sytem", "operating system") == "nme of operating system"


def test_findings_without_leads_have_no_fixes():
    assert summarize("(name of operating system) + 1").findings[0].fixes == ()


def test_no_fix_once_the_name_is_gone():
    view = summarize("name of operating system")

    assert suggestion_fix(view, "operating sytem", "operating system") is None
    assert missing_fix_reason(view, "operating sytem", "operating system") == (
        "operating sytem is no longer in the text."
    )


def test_no_fix_when_the_name_is_still_there_but_not_that_lead():
    # The session dialect has other leads for `filez` than client's `file`.
    view = summarize('names of filez of folder "/etc"', "session")

    assert suggestion_fix(view, "filez", "file") is None
    assert missing_fix_reason(view, "filez", "file") == "file no longer applies to filez."


def test_missing_fix_reason_when_the_name_is_still_in_the_text():
    # A direct test of missing_fix_reason's "still in the text" branch, for a
    # name with no finding at all, written in any case and spacing. No dialect
    # switch reaches it with analyzer 1.35: no inspector name has leads in one
    # dialect and is valid in the other.
    view = summarize("name of Operating\n  System", "client")
    assert view.findings == ()

    assert suggestion_fix(view, "operating system", "operating systems") is None
    assert missing_fix_reason(view, "operating system", "operating systems") == (
        "operating systems no longer applies to operating system."
    )


def test_no_fix_when_the_name_is_still_unknown_but_has_no_leads():
    view = summarize("name of zzqxw")
    assert view.findings[0].code == "unknown-inspector"
    assert view.findings[0].fixes == ()

    assert missing_fix_reason(view, "zzqxw", "x") == "x no longer applies to zzqxw."


def test_a_name_inside_a_longer_word_is_gone():
    view = summarize("name of operating systems")

    assert missing_fix_reason(view, "operating system", "x") == (
        "operating system is no longer in the text."
    )


def test_autofix_keeps_the_surrounding_whitespace():
    view = summarize("  " + SETTING + "\n")

    assert view.autofix == AutofixView(
        text='  exists values of settings "x" of client\n', applied=1
    )


def test_nothing_to_autofix():
    assert summarize("name of operating system").autofix is None
    assert summarize("nme of operating system").autofix is None
    assert summarize("name of (operating system").autofix is None


def test_levels_in_analyzer_order_with_whole_expression_first():
    view = summarize(WHOSE_EXAMPLE)

    assert [lv.index for lv in view.levels] == list(range(len(view.levels)))
    assert view.levels[0].label == WHOSE_EXAMPLE
    assert view.levels[0].is_whole_expression is True
    assert all(not lv.is_whole_expression for lv in view.levels[1:])


def test_whose_level_carries_unfiltered_probe():
    view = summarize(WHOSE_EXAMPLE)

    whose = [lv for lv in view.levels if lv.unfiltered_probe is not None]
    assert len(whose) == 1
    [level] = whose
    assert level.label == 'files whose (size of it > 1000) of folder "/etc"'
    assert level.unfiltered_probe is not None
    assert "files of it" in level.unfiltered_probe
    assert level.probe != level.unfiltered_probe


def test_level_span_offsets_index_into_text():
    view = summarize(WHOSE_EXAMPLE)

    for level in view.levels:
        assert WHOSE_EXAMPLE[level.start : level.end] == level.label


def test_level_span_line_and_column():
    level = next(lv for lv in summarize(WHOSE_EXAMPLE).levels if lv.label == "size of it")

    assert (level.line, level.column) == (1, 23)


def test_view_is_frozen():
    view = summarize("name of operating system")

    with pytest.raises(dataclasses.FrozenInstanceError):
        view.text = "changed"  # type: ignore[misc]


def test_never_raises_on_garbage():
    view = summarize('))) whose of "unterminated')

    assert view.parse_error is not None


# --- editor_decorations ------------------------------------------------------


def test_clean_text_has_no_decorations():
    assert editor_decorations(summarize("name of operating system")) == []


@pytest.mark.parametrize(
    "text",
    [
        "name of ) x",  # parse error
        "name of (operating system",  # parse error at the end
        "name of operating sytem",  # lint warning
        "(name of operating system) + 1",  # lint error
        "",
    ],
)
def test_errors_and_findings_are_left_to_the_language_server(text):
    # The editor's language server underlines these, with their messages;
    # marking them here too would draw every squiggle twice.
    assert editor_decorations(summarize(text)) == []


def test_highlighted_level_span_is_marked():
    view = summarize(WHOSE_EXAMPLE)
    level = view.levels[2]

    decorations = editor_decorations(view, highlight=(level.start, level.end))

    assert decorations == [{"kind": "mark", "from": 22, "to": 32, "class": "bfrd-level"}]


def test_a_highlight_over_an_error_is_still_marked():
    view = summarize("name of operating sytem")

    assert editor_decorations(view, highlight=(8, 23)) == [
        {"kind": "mark", "from": 8, "to": 23, "class": "bfrd-level"}
    ]


def test_out_of_range_or_empty_highlight_is_dropped():
    view = summarize("name of operating system")

    assert editor_decorations(view, highlight=(5, 5)) == []
    assert editor_decorations(view, highlight=(0, 999)) == []


# --- platforms ----------------------------------------------------------------


def test_platform_specific_expression_reports_its_platform():
    assert summarize('exists key "HKLM\\\\Software" of registry').platforms == ("windows",)


def test_portable_expression_reports_every_client_platform():
    assert summarize("name of operating system").platforms == (
        "debian",
        "macos",
        "rhel",
        "ubuntu",
        "windows",
    )


def test_platforms_exclude_session_environments():
    platforms = summarize('exists debianpackage "bash"').platforms

    assert platforms
    assert not any(p.startswith("session:") for p in platforms)


def test_unparseable_expression_has_no_platforms():
    assert summarize("name of (operating system").platforms == ()


def test_levels_after_the_whole_expression_are_innermost_first():
    # run_breakdown flags the first failing level after index 0 as the root
    # cause; that is only right while the analyzer emits post-order
    # (an object before the level that consumes it).
    labels = [lv.label for lv in summarize(WHOSE_EXAMPLE).levels]

    assert labels == [
        WHOSE_EXAMPLE,
        'files whose (size of it > 1000) of folder "/etc"',
        "size of it",
        WHOSE_EXAMPLE,
    ]


# --- badge hints (issue 53) ---------------------------------------------------------

REGISTRY = 'exists keys "HKLM\\Software" of registry'


def _badge(view: AnalysisView, key: str) -> analysis.BadgeView:
    return next(b for b in analysis.analysis_badges(view) if b.key == key)


def test_analysis_badges_in_display_order():
    view = summarize('exists key "HKLM\\x" of registry and exists wmi select "x"')

    keys = [b.key for b in analysis.analysis_badges(view)]

    assert keys == ["dialect", "type", "type-error", "complexity", "cost", "costly"]


def test_badges_are_frozen_and_every_one_has_a_hint():
    for badge in analysis.analysis_badges(summarize(WHOSE_EXAMPLE)):
        assert badge.hint
        with pytest.raises(dataclasses.FrozenInstanceError):
            badge.hint = "x"  # type: ignore[misc]


def test_dialect_hint_gives_the_reason_and_the_platforms():
    badge = _badge(summarize(REGISTRY), "dialect")

    assert badge.label == "dialect: client"
    assert "only client relevance has" in badge.hint
    assert "registry" in badge.hint
    assert "Runs on windows only" in badge.hint


def test_dialect_hint_for_a_portable_expression_says_every_client_platform():
    badge = _badge(summarize("name of operating system"), "dialect")

    assert "debian, macos, rhel, ubuntu, windows" in badge.hint


def test_dialect_hint_for_session_only_says_where_it_runs():
    badge = _badge(summarize("names of bes computers"), "dialect")

    assert badge.label == "dialect: session"
    assert "BigFix server" in badge.hint
    assert "Runs on" not in badge.hint


def test_dialect_hint_after_a_parse_error_names_no_platforms():
    badge = _badge(summarize("name of (operating system"), "dialect")

    assert "Runs on" not in badge.hint
    assert "doesn't parse" in badge.hint


def test_type_hint_explains_singular():
    badge = _badge(summarize("name of operating system"), "type")

    assert badge.label == "type: singular string"
    assert "exactly one" in badge.hint
    assert "string" in badge.hint


def test_type_hint_explains_plural():
    badge = _badge(summarize(WHOSE_EXAMPLE), "type")

    assert "zero or more" in badge.hint


def test_type_hint_says_a_singular_boolean_can_be_applicability_relevance():
    assert "applicability" in _badge(summarize(REGISTRY), "type").hint
    assert "applicability" not in _badge(summarize("name of operating system"), "type").hint


def test_no_type_badge_without_a_type():
    keys = [b.key for b in analysis.analysis_badges(summarize("name of (operating system"))]

    assert "type" not in keys


def test_type_error_badge_is_short_and_its_hint_is_the_full_message():
    view = summarize('exists key "HKLM\\x" of registry')
    (message,) = view.type_errors
    badge = _badge(view, "type-error")

    assert badge.hint == message
    assert len(badge.label) <= analysis.BADGE_LABEL_MAX + 1
    assert badge.label.endswith("\u2026")
    assert message.startswith(badge.label[:-1])
    assert badge.color == "negative"


def test_short_type_error_keeps_its_label_whole():
    assert analysis.short_label("short") == "short"


def test_complexity_hint_names_what_drives_the_score():
    view = summarize('sha1 of file "c:\\x"')
    badge = _badge(view, "complexity")

    assert badge.label == f"complexity: {view.complexity_score:g}"
    # The analyzer's biggest contribution here is the hashing cost.
    assert "evaluation cost 12" in badge.hint
    assert "higher is worse" in badge.hint.lower()


def test_complexity_hint_uses_plain_words_for_the_metrics():
    hint = _badge(summarize("(1;2)"), "complexity").hint

    assert "; clauses 4" in hint
    assert "semicolon_clauses" not in hint


def test_cost_hint_with_no_costly_inspector():
    badge = _badge(summarize("name of operating system"), "cost")

    assert badge.label == "cost: 0"
    assert "No inspector here is known to be expensive" in badge.hint


def test_cost_hint_names_each_costly_family():
    hint = _badge(summarize('sha1 of file "c:\\x"'), "cost").hint

    assert "hashing (12 each)" in hint


def test_costly_inspector_hint_says_why_and_where():
    view = summarize('exists wmi select "x"')
    badge = _badge(view, "costly")

    assert badge.label == "wmi query"
    assert badge.color == "warning"
    assert "round-trips to the WMI provider" in badge.hint
    assert "windows" in badge.hint
    assert "costs 6" in badge.hint


def test_costly_inspector_views_follow_the_analyzer():
    view = summarize('names of files of descendant folders of folder "/"')

    (rule,) = view.cost_rules
    assert rule.label == "folder recursion"
    assert rule.cost == view.evaluation_cost
    assert "directory tree" in rule.why
    assert "windows" in rule.platforms


# --- badge hints: review of PR 56 ----------------------------------------------------

NESTED = 'names of bes fixlets whose (exists (name of it as lowercase) whose (it contains "a"))'


def test_cost_hint_gives_each_familys_cost_per_use():
    view = summarize('(sha1 of file "c:\\x", sha256 of file "c:\\y")')

    assert view.evaluation_cost == 24
    assert "hashing (12 each)" in _badge(view, "cost").hint
    assert "Each use costs 12 here" in _badge(view, "costly").hint


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ('exists wmi select "x"', "auto"),  # an unknown name
        ("names of bes computers", "client"),  # session-only names checked as client
        ('if true then 1 else "a"', "auto"),  # a type error
    ],
)
def test_dialect_hint_softens_the_platforms_when_the_analyzer_couldnt_place_everything(text, mode):
    hint = _badge(summarize(text, mode), "dialect").hint

    assert "every inspector it uses" not in hint
    assert "Its known inspectors exist on" in hint


def test_dialect_hint_for_empty_text_asks_for_relevance():
    for text in ("", "   "):
        hint = _badge(summarize(text), "dialect").hint
        assert hint == analysis.EMPTY_DIALECT_HINT
        assert "parse" not in hint


def test_dialect_hint_when_picked_says_so_without_a_reason():
    hint = _badge(summarize("now", "both"), "dialect").hint

    assert hint.startswith("Picked in the Dialect picker: runs as session + client relevance.")
    assert "since" not in hint


def test_type_hint_hedges_when_there_are_type_errors():
    hint = _badge(summarize('if true then 1 else "a"'), "type").hint

    assert "type errors" in hint


def test_applicability_note_only_for_client_relevance():
    assert "applicability" not in _badge(summarize("true", "session"), "type").hint
    assert "applicability" in _badge(summarize("true", "client"), "type").hint


def test_numbers_are_rounded_in_labels_and_hints():
    view = summarize(NESTED)
    complexity = _badge(view, "complexity")

    assert complexity.label == f"complexity: {round(view.complexity_score, 1):g}"
    assert "nesting 8.5" in complexity.hint
    assert "8.48" not in complexity.hint


def test_costly_hint_names_client_platforms_only_for_client_relevance():
    hint = _badge(summarize('sha1 of "abc"', "session"), "costly").hint

    assert "exist on" not in hint


def test_cost_rules_are_in_costly_inspectors_order():
    view = summarize(
        'exists key "HKLM\\x" of registry and exists wmi select "x" and sha1 of file "c:\\x" = ""'
    )

    assert tuple(r.label for r in view.cost_rules) == view.costly_inspectors
    assert len(view.cost_rules) >= 2


def test_default_relevance_is_a_universal_demo():
    """Issue 57: the editor opens with a statement every target can run.

    Both dialects, no OS restriction (so auto-targeting skips nothing), clean,
    and compound enough to break down.
    """
    from bigfix_relevance_debugger.evaluation import EVERY_ANALYZER_PLATFORM

    view = summarize(analysis.DEFAULT_RELEVANCE)

    assert view.parse_error is None
    assert view.findings == ()
    assert view.type_errors == ()
    assert view.run_dialects == ("session", "client")
    assert set(view.platforms) >= EVERY_ANALYZER_PLATFORM
    assert view.can_breakdown is True
    assert len(view.levels) > 1
