"""Tests for app.py: CLI entry point, debouncing, and the page via NiceGUI's simulated user.

The page tests use ``user_simulation`` (no browser, no server socket) and
replace the evaluation entry points app.py imports, so nothing reaches
Docker, qna or SSH.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from bigfix_remote_client_relevance import (
    BigFixRelevanceError,
    ClientRelevanceResult,
    InventoryError,
    Target,
)
from nicegui import ui
from nicegui.testing.user_download import UserDownload
from nicegui.testing.user_simulation import user_simulation

from bigfix_relevance_debugger import analysis, evaluation
from bigfix_relevance_debugger import app as app_module
from bigfix_relevance_debugger.app import Debouncer, build_parser, main
from bigfix_relevance_debugger.evaluation import (
    NO_SESSION_CONFIG,
    AnswerTally,
    InventoryLoad,
    LevelResult,
    ProbeView,
    SessionEvaluation,
)

# --- CLI -------------------------------------------------------------------------


def test_parser_defaults_bind_localhost():
    args = build_parser().parse_args([])

    assert args.host == "127.0.0.1"
    assert args.port is None
    assert args.no_browser is False
    assert args.browser is False
    assert args.verbose is False


def test_parser_flags():
    args = build_parser().parse_args(
        ["--host", "0.0.0.0", "--port", "9000", "--no-browser", "--browser", "-v"]
    )

    assert args.host == "0.0.0.0"
    assert args.port == 9000
    assert args.no_browser is True
    assert args.browser is True
    assert args.verbose is True


@pytest.fixture
def captured_run(monkeypatch):
    calls: list[dict] = []

    def fake_run(root=None, **kwargs):
        calls.append({"root": root, **kwargs})

    monkeypatch.setattr(app_module.ui, "run", fake_run)
    monkeypatch.setattr(app_module, "_log_level", logging.INFO)
    # Native mode is available unless a test says otherwise.
    monkeypatch.setattr(app_module, "native_window_problem", lambda: None)
    monkeypatch.setattr(app_module.nicegui_app.native, "start_args", {})
    monkeypatch.setattr(app_module.nicegui_app.native, "window_args", {})
    monkeypatch.setattr(app_module, "_native", False)
    return calls


def test_main_runs_without_reload(captured_run):
    main([])

    [call] = captured_run
    assert call["reload"] is False
    assert call["host"] == "127.0.0.1"
    assert call["root"] is app_module.root
    assert call["dark"] is None


def test_main_uses_the_logo_as_favicon(captured_run):
    main([])

    [call] = captured_run
    assert call["favicon"] == app_module.LOGO
    assert app_module.LOGO.is_file()


@pytest.mark.parametrize(
    ("platform", "suffix"),
    [
        # pywebview's icon sets the macOS Dock icon, which is Python's otherwise.
        ("darwin", ".svg"),
        # pywebview's Windows backend reads only an .ico; the SVG crashes it.
        ("win32", ".ico"),
        ("linux", ".png"),
    ],
)
def test_native_window_icon_suits_the_platform(captured_run, monkeypatch, platform, suffix):
    monkeypatch.setattr(app_module.sys, "platform", platform)

    main([])

    icon = Path(app_module.nicegui_app.native.start_args["icon"])
    assert icon.suffix == suffix
    assert icon.is_file()


def fake_foundation(info: dict) -> SimpleNamespace:
    bundle = SimpleNamespace(infoDictionary=lambda: info)
    return SimpleNamespace(NSBundle=SimpleNamespace(mainBundle=lambda: bundle))


def test_name_macos_app_renames_the_bundle(monkeypatch):
    info = {"CFBundleName": "Python"}
    monkeypatch.setattr(app_module.sys, "platform", "darwin")
    monkeypatch.setitem(app_module.sys.modules, "Foundation", fake_foundation(info))

    app_module.name_macos_app("Relevance Debugger")

    assert info["CFBundleName"] == "Relevance Debugger"


def test_the_app_is_named_relevance_debugger():
    assert app_module.APP_NAME == "Relevance Debugger"


def test_the_window_process_is_named_while_spawn_reimports_the_script(monkeypatch):
    names: list[str] = []
    monkeypatch.setattr(app_module, "name_macos_app", names.append)
    monkeypatch.setitem(app_module.sys.modules, "__mp_main__", SimpleNamespace())

    app_module.name_window_process()

    assert names == ["Relevance Debugger"]


def test_the_main_process_is_not_renamed(monkeypatch):
    names: list[str] = []
    monkeypatch.setattr(app_module, "name_macos_app", names.append)
    monkeypatch.delitem(app_module.sys.modules, "__mp_main__", raising=False)

    app_module.name_window_process()

    assert names == []


def test_name_macos_app_does_nothing_elsewhere(monkeypatch):
    info = {"CFBundleName": "Python"}
    monkeypatch.setattr(app_module.sys, "platform", "linux")
    monkeypatch.setitem(app_module.sys.modules, "Foundation", fake_foundation(info))

    app_module.name_macos_app("Relevance Debugger")

    assert info["CFBundleName"] == "Python"


def test_name_macos_app_without_pyobjc_does_nothing(monkeypatch):
    monkeypatch.setattr(app_module.sys, "platform", "darwin")
    # None in sys.modules makes the import raise ImportError.
    monkeypatch.setitem(app_module.sys.modules, "Foundation", None)

    app_module.name_macos_app("Relevance Debugger")


def test_windows_icon_is_a_bmp_framed_ico():
    # .NET's System.Drawing.Icon can't be relied on for PNG-compressed frames.
    data = app_module.WINDOW_ICONS["win32"].read_bytes()
    assert data[:4] == b"\x00\x00\x01\x00"
    count = int.from_bytes(data[4:6], "little")
    offsets = [
        int.from_bytes(data[6 + 16 * i + 12 : 6 + 16 * i + 16], "little") for i in range(count)
    ]
    assert count and all(data[o : o + 4] != b"\x89PNG" for o in offsets)


def test_main_defaults_to_a_native_window(captured_run):
    main([])

    [call] = captured_run
    assert call["native"] is True
    assert call["window_size"] == app_module.WINDOW_SIZE
    # Native mode finds its own free port.
    assert "port" not in call


def test_native_window_allows_selecting_text_and_pinch_zoom(captured_run):
    # pywebview turns both off by default: no copying answers, no zooming (issue 50).
    main([])

    window_args = app_module.nicegui_app.native.window_args
    assert window_args["text_select"] is True
    assert window_args["zoomable"] is True
    assert app_module._native is True


def test_browser_tab_leaves_zoom_keys_to_the_browser(captured_run):
    main(["--browser"])

    assert app_module._native is False


def test_browser_flag_opens_a_tab_instead(captured_run):
    main(["--browser"])

    [call] = captured_run
    assert call["native"] is False
    assert call["show"] is True
    assert "window_size" not in call


def test_no_browser_serves_without_any_window(captured_run):
    main(["--port", "9123", "--no-browser"])

    [call] = captured_run
    assert call["native"] is False
    assert call["show"] is False
    assert call["port"] == 9123


def test_native_unavailable_falls_back_to_a_browser_tab(captured_run, monkeypatch, caplog):
    monkeypatch.setattr(app_module, "native_window_problem", lambda: "no GUI toolkit")

    with caplog.at_level(logging.WARNING):
        main([])

    [call] = captured_run
    assert call["native"] is False
    assert call["show"] is True
    assert "no GUI toolkit" in caplog.text
    assert "browser" in caplog.text


def test_main_closes_the_session_clients_on_shutdown(captured_run, monkeypatch):
    handlers: list = []
    fake_app = SimpleNamespace(
        on_shutdown=handlers.append, native=SimpleNamespace(start_args={}, window_args={})
    )
    monkeypatch.setattr(app_module, "nicegui_app", fake_app)

    main([])

    assert handlers == [app_module.close_session_clients]


def test_main_verbose_sets_debug(captured_run):
    main(["-v"])

    assert app_module._log_level == logging.DEBUG


def test_main_default_log_level_is_info(captured_run):
    main([])

    assert app_module._log_level == logging.INFO


# --- native_window_problem ----------------------------------------------------------


@pytest.fixture
def specs(monkeypatch):
    present: set[str] = {"webview"}
    monkeypatch.setattr(
        app_module.importlib.util,
        "find_spec",
        lambda name: object() if name in present else None,
    )
    return present


def test_native_ok_on_macos_with_pywebview(monkeypatch, specs):
    monkeypatch.setattr("sys.platform", "darwin")

    assert app_module.native_window_problem() is None


def test_native_needs_pywebview(monkeypatch, specs):
    monkeypatch.setattr("sys.platform", "darwin")
    specs.clear()

    assert "pywebview" in (app_module.native_window_problem() or "")


def test_native_on_linux_needs_a_display(monkeypatch, specs):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    specs.add("gi")

    assert "display" in (app_module.native_window_problem() or "")


def test_native_on_linux_needs_gtk_or_qt(monkeypatch, specs):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")

    assert "GTK" in (app_module.native_window_problem() or "")
    specs.add("qtpy")
    assert app_module.native_window_problem() is None


WEBVIEW2_RUNTIME = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
NET_FRAMEWORK = r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full"


@pytest.fixture
def registry(monkeypatch, specs):
    """A fake Windows registry: {(hive, subkey, value): data}, .NET 4.8 installed."""
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(app_module, "machine", lambda: "AMD64")
    monkeypatch.delenv("PYWEBVIEW_GUI", raising=False)
    values: dict[tuple[str, str, str], object] = {
        ("HKEY_LOCAL_MACHINE", NET_FRAMEWORK, "Release"): 528040,
    }
    monkeypatch.setattr(
        app_module, "read_registry", lambda hive, key, name: values.get((hive, key, name))
    )
    return values


MACHINE_WEBVIEW2 = (
    "HKEY_LOCAL_MACHINE",
    rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_RUNTIME}",
    "pv",
)


def test_native_on_windows_needs_webview2(registry):
    # Windows Server 2019 has no WebView2, and pywebview's MSHTML (IE) fallback
    # can't load NiceGUI's ES modules.
    problem = app_module.native_window_problem() or ""

    assert "WebView2" in problem
    assert "https://developer.microsoft.com/microsoft-edge/webview2/" in problem


def test_missing_webview2_says_how_to_install_it_from_powershell(registry):
    problem = app_module.native_window_problem() or ""

    # Microsoft's Evergreen bootstrapper, installed silently. Server 2019's
    # PowerShell 5.1 needs -UseBasicParsing where IE was never set up.
    command = problem.split("run in PowerShell: ", 1)[1]
    assert "https://go.microsoft.com/fwlink/p/?LinkId=2124703" in command
    assert "-UseBasicParsing" in command
    assert '"/silent","/install"' in command
    assert command == app_module.WEBVIEW2_INSTALL


def test_native_on_windows_with_machine_wide_webview2(registry):
    registry[MACHINE_WEBVIEW2] = "131.0.2903.70"

    assert app_module.native_window_problem() is None


def test_native_on_windows_with_per_user_webview2(registry):
    key = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_RUNTIME}"
    registry[("HKEY_CURRENT_USER", key, "pv")] = "131.0.2903.70"

    assert app_module.native_window_problem() is None


def test_native_on_32_bit_windows_reads_the_native_registry_view(registry, monkeypatch):
    monkeypatch.setattr(app_module, "machine", lambda: "x86")
    key = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_RUNTIME}"
    registry[("HKEY_LOCAL_MACHINE", key, "pv")] = "131.0.2903.70"

    assert app_module.native_window_problem() is None


@pytest.mark.parametrize("version", ["0.0.0.0", "85.9.9.9", "not a version", ""])
def test_native_on_windows_ignores_a_missing_or_too_old_webview2(registry, version):
    # An uninstalled runtime can leave "0.0.0.0"; pywebview wants major 86+.
    registry[MACHINE_WEBVIEW2] = version

    assert "WebView2" in (app_module.native_window_problem() or "")


def test_native_on_windows_accepts_any_86_runtime_as_pywebview_does(registry):
    registry[MACHINE_WEBVIEW2] = "86.0.600.0"

    assert app_module.native_window_problem() is None


@pytest.mark.parametrize("gui", ["cef", "qt", "CEF"])
def test_native_on_windows_with_another_engine_needs_no_webview2(registry, monkeypatch, gui):
    monkeypatch.setenv("PYWEBVIEW_GUI", gui)

    assert app_module.native_window_problem() is None


def test_native_on_windows_forced_to_ie_is_a_problem(registry, monkeypatch):
    registry[MACHINE_WEBVIEW2] = "131.0.2903.70"
    monkeypatch.setenv("PYWEBVIEW_GUI", "mshtml")

    assert "mshtml" in (app_module.native_window_problem() or "")


def test_native_on_windows_needs_net_4_6_2(registry):
    registry[MACHINE_WEBVIEW2] = "131.0.2903.70"
    registry[("HKEY_LOCAL_MACHINE", NET_FRAMEWORK, "Release")] = 394801

    assert ".NET" in (app_module.native_window_problem() or "")


# --- Debouncer ---------------------------------------------------------------------


async def test_debouncer_runs_only_the_last_trigger():
    calls: list[int] = []
    debouncer = Debouncer(0.05, lambda: calls.append(1))

    for _ in range(5):
        debouncer.trigger()
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)

    assert calls == [1]


async def test_debouncer_cancel():
    calls: list[int] = []
    debouncer = Debouncer(0.05, lambda: calls.append(1))

    debouncer.trigger()
    debouncer.cancel()
    await asyncio.sleep(0.1)

    assert calls == []


async def test_debouncer_supports_async_callbacks():
    calls: list[int] = []

    async def callback():
        calls.append(1)

    debouncer = Debouncer(0.01, callback)
    debouncer.trigger()
    await asyncio.sleep(0.05)

    assert calls == [1]


# --- page ------------------------------------------------------------------------------


@pytest.fixture
def no_inventory(monkeypatch):
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", lambda: None)


@pytest.fixture(autouse=True)
def app_started(monkeypatch):
    """Make ``ui.notify`` fail where it fails in a real browser.

    The simulated user swaps ``ui.notify`` for a recorder that never looks
    up the current slot, and NiceGUI gives a slot-less task a pseudo client
    until the app is started. A served page has neither: ``ui.notify`` from a
    task with an empty slot stack raises. Do the real lookup, as started.
    """
    from nicegui import app as nicegui_app
    from nicegui.testing.user_notify import UserNotify

    monkeypatch.setattr(type(nicegui_app), "is_started", property(lambda self: True))
    record = UserNotify.__call__

    def notify_like_nicegui(self, message, **kwargs):
        ui.context.client  # noqa: B018 - what ui.notify does first; raises without a slot
        return record(self, message, **kwargs)

    monkeypatch.setattr(UserNotify, "__call__", notify_like_nicegui)


@pytest.fixture(autouse=True)
def blank_editor(monkeypatch):
    """Open the page with an empty editor, as it did before issue 57.

    Most page tests are about one dialect or one statement and set their own
    text; the default runs both dialects, which changes the target count from
    the moment the page loads. Tests of the default ask for ``default_editor``.
    """
    monkeypatch.setattr(app_module, "DEFAULT_RELEVANCE", "")


@pytest.fixture
def default_editor(blank_editor, monkeypatch):
    """The page as it really opens: with ``analysis.DEFAULT_RELEVANCE``."""
    monkeypatch.setattr(app_module, "DEFAULT_RELEVANCE", analysis.DEFAULT_RELEVANCE)


@pytest.fixture
async def user(no_inventory):
    async with user_simulation(root=app_module.root) as simulated:
        yield simulated


def editor(user):
    [element] = user.find(marker="editor").elements
    assert isinstance(element, ui.codemirror)
    return element


async def set_text(user, text: str) -> None:
    editor(user).set_value(text)
    # Past the 300 ms debounce.
    await asyncio.sleep(0.4)


async def notified(user, text: str, timeout: float = 2.0) -> None:
    """Wait for a notification containing ``text``.

    Not should_see: the side panel's target count shows form problems too, so
    that would pass before the click had done anything.
    """
    for _ in range(int(timeout / 0.05)):
        if user.notify.contains(text):
            return
        await asyncio.sleep(0.05)
    assert user.notify.contains(text), user.notify.messages


async def test_page_renders(user):
    await user.open("/")

    await user.should_see("BigFix Relevance Debugger")
    await user.should_see(marker="evaluate")
    await user.should_see(marker="breakdown")


async def test_the_editor_opens_with_the_default_relevance(default_editor, user):
    # Issue 57: something to evaluate straight away, no picking or typing.
    await user.open("/")

    assert editor(user).value == analysis.DEFAULT_RELEVANCE


async def test_the_default_relevance_is_analyzed_on_load(default_editor, user):
    # Before the debounce could have fired: the page analyzes what it opens with.
    await user.open("/")

    [reason] = user.find(marker="dialect-reason").elements
    assert "either client or session" in reason.text
    [button] = user.find(marker="breakdown").elements
    assert button.enabled


async def test_the_opening_text_reaches_the_editors_language_server(user, monkeypatch):
    # Squiggles for what the page opens with, before any edit. A default
    # with a finding shows it; the real default has none.
    monkeypatch.setattr(app_module, "DEFAULT_RELEVANCE", "name of operating sytem")
    calls: list[tuple] = []
    monkeypatch.setattr(
        app_module.RelevanceEditor,
        "run_method",
        lambda self, name, *args, **_: calls.append((name, *args)),
    )

    await user.open("/")

    await wait_for(lambda: published(calls))
    [params] = published(calls)
    assert params["text"] == "name of operating sytem"
    assert params["diagnostics"]


async def test_no_relevance_heading_or_examples_picker(user):
    # Issue 57: the editor is self-explanatory, and the default replaces Examples.
    await user.open("/")

    elements = list(user.client.elements.values())
    assert not [
        e for e in elements if isinstance(e, ui.select) and e.props.get("label") == "Examples"
    ]
    assert not [e for e in elements if isinstance(e, ui.label) and e.text == "Relevance"]


async def test_live_analysis_shows_parse_error_with_position(user):
    await user.open("/")

    await set_text(user, "name of (operating system")

    await user.should_see("line 1, column 26")
    [button] = user.find(marker="breakdown").elements
    assert not button.enabled


async def test_live_analysis_shows_lint_finding(user):
    await user.open("/")

    await set_text(user, "name of operating sytem")

    # Table cells are props, not child elements, so read the rows directly.
    [table] = user.find(marker="findings").elements
    [row] = table.rows
    assert row["code"] == "unknown-inspector"
    assert "operating system" in [f["suggestion"] for f in row["fixes"]]
    assert "suggestions" not in row  # the slot renders "fixes"; a string would be dead


def record_editor_calls(user) -> list[tuple]:
    """The editor's run_method calls (diagnostics, replies), recorded instead of sent."""
    calls: list[tuple] = []
    editor(user).run_method = lambda name, *args, **_: calls.append((name, *args))  # type: ignore[method-assign]
    return calls


def published(calls) -> list[dict]:
    return [c[2] for c in calls if c[:2] == ("lspNotify", "textDocument/publishDiagnostics")]


async def wait_for(predicate, timeout: float = 2.0) -> None:
    """The editor publishes after the debounce *and* a lint in a worker thread."""
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    assert predicate()


async def test_live_analysis_publishes_diagnostics_to_the_editor(user):
    await user.open("/")
    calls = record_editor_calls(user)

    await set_text(user, "nme of operating sytem")

    await wait_for(lambda: published(calls))
    [params] = published(calls)
    assert params["text"] == "nme of operating sytem"
    messages = [d["message"] for d in params["diagnostics"]]
    assert len(messages) == 2
    assert "`nme`" in messages[0] and "`operating sytem`" in messages[1]
    # The squiggles come from the language server, not decorations.
    assert editor(user).decorations == []


async def test_clicking_inside_the_debounce_still_updates_the_editor(user):
    # Breakdown cuts the debounce short so the table is current; the editor's
    # squiggles must catch up too.
    await user.open("/")
    calls = record_editor_calls(user)
    editor(user).set_value("name of operating system")
    await wait_for(lambda: published(calls))  # settled, so Breakdown is enabled
    calls.clear()
    editor(user).set_value("nme of operating sytem")
    await asyncio.sleep(0.05)  # click within the 300 ms debounce

    user.find(marker="breakdown").click()

    await wait_for(lambda: published(calls))
    [table] = user.find(marker="findings").elements
    assert "nme" in table.rows[0]["message"]
    assert published(calls)[-1]["text"] == "nme of operating sytem"


async def test_the_editor_lints_in_the_dialect_the_analysis_chose(user):
    await user.open("/")
    record_editor_calls(user)

    await set_text(user, "names of bes computers")
    await wait_for(lambda: editor(user).dialect == "session")

    await set_text(user, "name of operating system")
    await wait_for(lambda: editor(user).dialect == "client")


async def test_the_dialect_picker_reaches_the_editor_at_once(user):
    await user.open("/")
    calls = record_editor_calls(user)
    await set_text(user, "now")
    await wait_for(lambda: len(published(calls)) == 1)
    assert editor(user).dialect == "client"
    [picker] = user.find(marker="dialect").elements

    picker.set_value("session")

    await wait_for(lambda: len(published(calls)) == 2)
    assert editor(user).dialect == "session"


# --- fixes -----------------------------------------------------------------------

SETTING = 'exists values of setting "x" of client'
SETTING_FIXED = 'exists values of settings "x" of client'


async def test_fix_all_applies_the_analyzers_safe_fixes(user):
    await user.open("/")
    await set_text(user, SETTING)

    user.find(marker="fix-all").click()
    await asyncio.sleep(0.4)

    assert editor(user).value == SETTING_FIXED
    await user.should_not_see(marker="fix-all")


async def test_fix_all_is_absent_when_there_is_nothing_to_fix(user):
    await user.open("/")

    await set_text(user, "nme of operating system")

    await user.should_not_see(marker="fix-all")


async def test_fix_all_fixes_what_the_editor_shows_now(user):
    await user.open("/")
    await set_text(user, SETTING)

    # Typed inside the debounce: the button is from the old analysis.
    editor(user).set_value("  " + SETTING)
    user.find(marker="fix-all").click()

    assert editor(user).value == "  " + SETTING_FIXED


async def test_fix_all_refuses_when_the_text_no_longer_has_a_fix(user):
    await user.open("/")
    await set_text(user, SETTING)

    editor(user).set_value("name of operating system")
    user.find(marker="fix-all").click()

    await notified(user, "Nothing to fix")
    assert editor(user).value == "name of operating system"


def findings_table(user):
    [table] = user.find(marker="findings").elements
    return table


async def test_findings_offer_each_lead_as_a_fix(user):
    await user.open("/")

    await set_text(user, "nme of operating sytem")

    [row] = findings_table(user).rows
    fixes = {(f["name"], f["suggestion"]) for f in row["fixes"]}
    assert ("operating sytem", "operating system") in fixes
    assert any(name == "nme" for name, _ in fixes)


def test_suggestion_buttons_emit_what_the_handler_reads():
    # The page tests trigger the event directly, so pin the slot to the
    # same event name and payload keys the handler reads.
    slot = app_module._FINDINGS_SUGGESTIONS_SLOT

    assert f"$emit('{app_module.FIX_EVENT}', " in slot
    assert (
        f"{{{app_module.FIX_NAME}: fix.name, {app_module.FIX_SUGGESTION}: fix.suggestion}}" in slot
    )


def pick_lead(user, name, suggestion):
    user.find(marker="findings").trigger(
        app_module.FIX_EVENT,
        {app_module.FIX_NAME: name, app_module.FIX_SUGGESTION: suggestion},
    )


async def test_picking_a_lead_replaces_the_name(user):
    await user.open("/")
    await set_text(user, "name of operating sytem")

    pick_lead(user, "operating sytem", "operating system")

    assert editor(user).value == "name of operating system"


async def test_picking_a_lead_after_editing_it_away_warns(user):
    await user.open("/")
    await set_text(user, "name of operating sytem")

    editor(user).set_value("name of operating system")
    pick_lead(user, "operating sytem", "operating system")

    await notified(user, "no longer")
    assert editor(user).value == "name of operating system"


async def test_picking_a_lead_the_dialect_no_longer_offers_says_so(user):
    await user.open("/")
    [picker] = user.find(marker="dialect").elements
    picker.set_value("client")
    await set_text(user, 'names of filez of folder "/etc"')

    picker.set_value("session")  # session suggests other names for `filez`
    pick_lead(user, "filez", "file")

    await notified(user, "file no longer applies to filez")
    assert editor(user).value == 'names of filez of folder "/etc"'


async def test_evaluate_without_targets_warns(user):
    await user.open("/")

    user.find(marker="evaluate").click()

    await notified(user, "Pick at least one target")


async def test_evaluate_streams_result_rows(user, monkeypatch):
    seen: dict = {}

    async def fake_stream(text, targets, opts, **upstream) -> AsyncIterator[ClientRelevanceResult]:
        seen["targets"] = targets
        yield ClientRelevanceResult(
            host="local",
            transport="local",
            client_relevance=text,
            answers=["Linux Debian 11"],
            qna_version="11.0.7.61",
            elapsed_ms=42,
        )

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    # Table cells are props, not child elements, so read the rows.
    [table] = user.find(marker="results").elements
    [row] = table.rows
    assert row["host"] == "local"
    assert row["preview"] == "Linux Debian 11"
    assert row["elapsed_ms"] == 42
    user.find(marker="results").trigger("update:expanded", [row["id"]])
    assert table.rows[0]["answers"] == "Linux Debian 11"
    assert [t.kind for t in seen["targets"]] == ["local"]


async def test_breakdown_shows_levels_and_first_failure(user, monkeypatch):
    async def fake_breakdown(view, target, opts, **upstream) -> list[LevelResult]:
        results = []
        for level in view.levels:
            failing = level.index == 1
            probe = ProbeView(
                level.probe,
                "not-evaluable" if failing else "count",
                None if failing else 3,
                1,
                1 if failing else 0,
            )
            results.append(LevelResult(level, probe, None, is_first_failure=failing))
        return results

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await user.open("/")
    await set_text(user, 'names of files whose (size of it > 1000) of folder "/nope"')
    user.find(marker="target-local").click()

    user.find(marker="breakdown").click()

    await user.should_see("not-evaluable")
    await user.should_see(marker="first-failure")


async def test_inventory_error_is_shown_not_raised(no_inventory, monkeypatch, tmp_path):
    bad = tmp_path / "remote_clients.toml"
    bad.write_text("= nope", encoding="utf-8")
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: bad)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory-error")


async def test_inventory_targets_are_listed(no_inventory, monkeypatch, tmp_path):
    from bigfix_remote_client_relevance import Target

    monkeypatch.setattr(app_module, "find_inventory_path", lambda: tmp_path / "x.toml")
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: InventoryLoad(
            path=path, targets=[Target(kind="ssh", name="lab-box")], error=None
        ),
    )

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")


# --- shared inventory --------------------------------------------------------------

INVENTORY_TOML = '[hosts.shared-lab]\ntransport = "ssh"\nuser = "me"\n'


async def test_default_inventory_is_the_librarys_bigfix_remote_clients_toml(monkeypatch, tmp_path):
    # Same file, same search as `bigfix-remote-client-relevance`: nothing in
    # the current directory, so ~/.bigfix/remote_clients.toml is used.
    home = tmp_path / "home"
    (home / ".bigfix").mkdir(parents=True)
    (home / ".bigfix" / "remote_clients.toml").write_text(INVENTORY_TOML, encoding="utf-8")
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(app_module, "_inventory_path", None)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        [row] = inventory_table(user).rows
        assert (row["label"], row["kind"]) == ("shared-lab", "ssh")
        title = hidden_element(user, "inventory-title").text
        assert str(home / ".bigfix" / "remote_clients.toml") in title


def test_inventory_flag_sets_path(captured_run, monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "_inventory_path", None)
    path = tmp_path / "custom.toml"

    main(["--inventory", str(path)])

    assert app_module._inventory_path == path


def test_no_inventory_flag_means_library_search(captured_run, monkeypatch):
    monkeypatch.setattr(app_module, "_inventory_path", None)

    main([])

    assert app_module._inventory_path is None


async def test_inventory_flag_overrides_search(monkeypatch, tmp_path):
    path = tmp_path / "custom.toml"
    path.write_text(INVENTORY_TOML, encoding="utf-8")
    monkeypatch.setattr(app_module, "_inventory_path", path)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: pytest.fail("searched"))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")


async def test_inventory_flag_missing_file_is_an_error_not_a_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "_inventory_path", tmp_path / "missing.toml")

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory-error")


async def test_breakdown_shows_probe_error_message_inline(user, monkeypatch):
    async def fake_breakdown(view, target, opts, **upstream) -> list[LevelResult]:
        message = "Singular expression refers to nonexistent object."
        return [
            LevelResult(
                level,
                ProbeView(level.probe, "error", None, 0, 0, error=message, error_kind="relevance"),
                None,
                is_first_failure=level.index == 1,
            )
            for level in view.levels
        ]

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await user.open("/")
    await set_text(user, 'names of files whose (size of it > 1000) of folder "/nope"')
    user.find(marker="target-local").click()

    user.find(marker="breakdown").click()

    # Inline under the level, not only in the badge's hover tooltip.
    await user.should_see(marker="probe-error")
    texts = {e.text for e in user.find(marker="probe-error").elements}
    assert texts == {"relevance: Singular expression refers to nonexistent object."}


def button(user, marker):
    [element] = user.find(marker=marker).elements
    return element


def inventory_table(user):
    return hidden_element(user, "inventory")


def selected_ids(user) -> list[int]:
    return sorted(r["id"] for r in inventory_table(user).selected)


async def deselect(user, *ids: int) -> None:
    """What unticking hosts in the inventory table sends."""
    rows = [r for r in inventory_table(user).rows if r["id"] in ids]
    user.find(marker="inventory").trigger(
        "selection", {"rows": rows, "added": False, "keys": list(ids)}
    )
    await asyncio.sleep(0.05)


async def test_buttons_reset_after_a_run_finishes(user, monkeypatch):
    async def fake_stream(text, targets, opts, **upstream):
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()
    await user.should_see("1 / 1")
    await asyncio.sleep(0.1)

    assert button(user, "evaluate").enabled
    assert button(user, "breakdown").enabled
    assert not button(user, "cancel").enabled


async def test_cancel_stops_a_run_and_resets_buttons(user, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_stream(text, targets, opts, **upstream):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        yield  # pragma: no cover - never reached

    monkeypatch.setattr(app_module, "stream_results", slow_stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()
    await asyncio.wait_for(started.wait(), 2)
    assert not button(user, "evaluate").enabled
    assert button(user, "cancel").enabled

    user.find(marker="cancel").click()
    await asyncio.wait_for(cancelled.wait(), 2)
    await asyncio.sleep(0.1)

    assert button(user, "evaluate").enabled
    assert not button(user, "cancel").enabled


# --- every inventory target selected by default ----------------------------------------

TWO_HOSTS = [Target(kind="ssh", name="lab-a"), Target(kind="ssh", name="lab-b")]


@pytest.fixture
async def inventory_user(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "_inventory_path", tmp_path / "remote_clients.toml")
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: InventoryLoad(path=path, targets=list(TWO_HOSTS), error=None),
    )
    async with user_simulation(root=app_module.root) as simulated:
        yield simulated


async def test_inventory_targets_are_all_selected_by_default(inventory_user):
    await inventory_user.open("/")

    await inventory_user.should_see(marker="inventory")
    assert selected_ids(inventory_user) == [0, 1]


async def test_evaluate_defaults_to_every_inventory_target(inventory_user, monkeypatch):
    seen: dict = {}

    async def fake_stream(text, targets, opts, **upstream):
        seen["targets"] = targets
        for target in targets:
            yield ClientRelevanceResult(
                host=target.label, transport="ssh", client_relevance=text, answers=["x"]
            )

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await inventory_user.open("/")
    await set_text(inventory_user, "name of operating system")

    inventory_user.find(marker="evaluate").click()

    await inventory_user.should_see("2 / 2")
    assert seen["targets"] == TWO_HOSTS


async def test_breakdown_with_several_targets_picks_one_without_asking(inventory_user, monkeypatch):
    seen: dict = {}

    async def fake_breakdown(view, target, opts, **upstream):
        seen["target"] = target
        return []

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await inventory_user.open("/")
    await set_text(inventory_user, "name of operating system")

    inventory_user.find(marker="breakdown").click()
    await asyncio.sleep(0.1)

    # Equal fit, same kind: selection order decides.
    assert seen["target"] == TWO_HOSTS[0]
    await inventory_user.should_not_see(marker="breakdown-target-choice")
    await inventory_user.should_see(marker="breakdown-reason")


async def test_breakdown_picks_the_target_matching_the_expressions_platform(monkeypatch, tmp_path):
    windows = Target(kind="ssh", name="win-box", platform="windows")
    inventory = [Target(kind="container", name="debian:11", image="debian:11"), windows]
    monkeypatch.setattr(app_module, "_inventory_path", tmp_path / "remote_clients.toml")
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: InventoryLoad(path=path, targets=inventory, error=None),
    )
    seen: dict = {}

    async def fake_breakdown(view, target, opts, **upstream):
        seen["target"] = target
        return []

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await set_text(user, 'exists key "HKLM\\Software" of registry')

        user.find(marker="breakdown").click()
        await asyncio.sleep(0.1)

    assert seen["target"] is windows


async def test_selecting_no_hosts_runs_on_all_of_them(inventory_user, monkeypatch):
    # Nothing picked means the default, every configured host, not nothing.
    streamed: list[list[Target]] = []

    async def fake_stream(text, targets, opts, **upstream):
        streamed.append(list(targets))
        for _ in ():
            yield

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await inventory_user.open("/")
    await inventory_user.should_see(marker="inventory")

    await deselect(inventory_user, 0, 1)

    assert selected_ids(inventory_user) == []
    await count_reads(inventory_user, "2 systems")
    assert hidden_element(inventory_user, "inventory-count").text == (
        "none selected: Evaluate runs on all 2"
    )
    # Ticking a target makes "nothing picked" mean no hosts after all.
    inventory_user.find(marker="target-local").click()
    await count_reads(inventory_user, "1 system")
    assert hidden_element(inventory_user, "inventory-count").text == "0 of 2 selected"
    inventory_user.find(marker="target-local").click()
    await count_reads(inventory_user, "2 systems")
    inventory_user.find(marker="evaluate").click()
    await inventory_user.should_see("0 / 2")
    assert streamed == [TWO_HOSTS]


# --- auto-discovery when no client targets are configured -------------------------------


@pytest.fixture(autouse=True)
def _no_discovery_tried_yet(monkeypatch):
    monkeypatch.setattr(app_module, "_discovery_tried", set())


@pytest.fixture
async def empty_inventory_user(monkeypatch, tmp_path):
    """An inventory file with no hosts yet, e.g. the placeholder discovery leaves."""
    path = tmp_path / "remote_clients.toml"
    path.write_text("# no hosts yet\n", encoding="utf-8")
    monkeypatch.setattr(app_module, "_inventory_path", path)
    async with user_simulation(root=app_module.root) as simulated:
        simulated.inventory_path = path  # type: ignore[attr-defined]
        yield simulated


def test_discovery_comes_from_the_client_library():
    """Client 1.11 ships these; the page calls the library's, not a copy."""
    from bigfix_remote_client_relevance import discovery

    assert app_module.discover_into is discovery.discover_into
    assert app_module.find_or_discover_inventory is discovery.find_or_discover_inventory


def test_the_discovery_guard_catches_the_library_helpers(tmp_path, _no_real_auto_discovery):
    """conftest's guard sits where both library helpers look discovery up.

    If the library ever binds ``run_auto_discovery`` at import instead, this
    fails rather than letting a page test run real discovery.
    """
    with pytest.raises(AssertionError, match="real auto-discovery"):
        app_module.find_or_discover_inventory(find=lambda: None, user_path=tmp_path / "a.toml")
    with pytest.raises(AssertionError, match="real auto-discovery"):
        app_module.discover_into(tmp_path / "b.toml")

    assert _no_real_auto_discovery == [tmp_path / "a.toml", tmp_path / "b.toml"]
    _no_real_auto_discovery.clear()  # reached on purpose; teardown fails on anything else


def fake_discovery(calls: list[Path], hosts: str = ""):
    def discover_into(path):
        calls.append(path)
        if hosts:
            path.write_text(hosts, encoding="utf-8")
        return path

    return discover_into


async def test_evaluate_discovers_targets_when_none_are_configured(
    empty_inventory_user, monkeypatch
):
    user = empty_inventory_user
    calls: list[Path] = []
    monkeypatch.setattr(
        app_module, "discover_into", fake_discovery(calls, '[hosts.local]\ntransport = "local"\n')
    )
    streamed: list[list[Target]] = []

    async def fake_stream(text, targets, opts, **upstream):
        streamed.append(list(targets))
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    await count_reads(user, "auto-discovery")
    assert toggle(user).props["icon"] == "dns"  # not a problem: Evaluate handles it

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    assert calls == [user.inventory_path]
    [targets] = streamed
    assert [t.kind for t in targets] == ["local"]
    await count_reads(user, "1 system")


async def test_with_no_server_evaluate_discovers_clients_for_the_default(
    default_editor, empty_inventory_user, monkeypatch
):
    # Issue 57: the default runs both dialects, but with no BigFix server the
    # session side yields only its config row, so clients are discovered as
    # they are for client relevance.
    user = empty_inventory_user
    monkeypatch.setattr(app_module, "session_config_problem", lambda *a, **k: NO_SESSION_CONFIG)
    calls: list[Path] = []
    monkeypatch.setattr(
        app_module, "discover_into", fake_discovery(calls, '[hosts.local]\ntransport = "local"\n')
    )

    async def fake_stream(text, targets, opts, **upstream):
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    async def no_session(*args, **kwargs):
        return
        yield

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    monkeypatch.setattr(app_module, "stream_session", no_session)
    await user.open("/")
    await count_reads(user, "auto-discovery")

    user.find(marker="evaluate").click()

    for _ in range(40):
        if calls:
            break
        await asyncio.sleep(0.05)
    assert calls == [user.inventory_path]


async def test_discovery_that_finds_nothing_says_so_and_is_not_repeated(
    empty_inventory_user, monkeypatch
):
    user = empty_inventory_user
    calls: list[Path] = []
    monkeypatch.setattr(app_module, "discover_into", fake_discovery(calls))
    await user.open("/")
    await set_text(user, "name of operating system")
    await count_reads(user, "auto-discovery")

    user.find(marker="evaluate").click()
    await notified(user, "auto-discovery found none")
    await count_reads(user, "0 systems")
    user.find(marker="evaluate").click()
    await asyncio.sleep(0.2)

    assert calls == [user.inventory_path]
    assert side_panel(user).value is True


async def test_both_dialects_run_what_is_configured_without_discovery(
    empty_inventory_user, monkeypatch
):
    # Discovery is for client-only relevance; `now` runs on the BigFix servers.
    user = empty_inventory_user
    calls: list[Path] = []
    monkeypatch.setattr(app_module, "discover_into", fake_discovery(calls))
    sessions: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(sessions))
    await user.open("/")
    await set_text(user, "now")
    await count_reads(user, "BigFix server")

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    await notified(user, "session relevance only")
    assert calls == []
    assert sessions == ["now"]


async def test_a_broken_inventory_is_never_discovered_into(no_inventory, monkeypatch, tmp_path):
    bad = tmp_path / "remote_clients.toml"
    bad.write_text("= nope", encoding="utf-8")
    monkeypatch.setattr(app_module, "_inventory_path", bad)
    calls: list[Path] = []
    monkeypatch.setattr(app_module, "discover_into", fake_discovery(calls))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await set_text(user, "name of operating system")
        await count_reads(user, "0 systems")
        user.find(marker="evaluate").click()
        await notified(user, "Pick at least one target")

    assert calls == []


async def test_container_auto_arch_evaluates_every_published_arch(user, monkeypatch):
    seen: dict = {}

    async def fake_resolve(form, **kwargs):
        return {"debian:11": ["x86_64", "arm64"]}

    async def fake_stream(text, targets, opts, **upstream):
        seen["targets"] = targets
        for target in targets:
            yield ClientRelevanceResult(
                host=target.label, transport="container", client_relevance=text
            )

    monkeypatch.setattr(app_module, "resolve_container_arches", fake_resolve)
    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-container").click()

    user.find(marker="evaluate").click()

    await user.should_see("2 / 2")
    assert [t.label for t in seen["targets"]] == [
        "container:debian:11@x86_64",
        "container:debian:11@arm64",
    ]


# --- first-run auto-discovery -------------------------------------------------------------


async def test_no_inventory_runs_discovery_and_selects_what_it_found(monkeypatch, tmp_path):
    written = tmp_path / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(app_module, "_inventory_path", None)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", lambda: written)
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: (
            InventoryLoad(path=path, targets=list(TWO_HOSTS), error=None)
            if path == written
            else pytest.fail(f"loaded {path}")
        ),
    )

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        assert selected_ids(user) == [0, 1]


async def test_discovery_progress_shows_while_it_runs(monkeypatch):
    release = threading.Event()

    def slow_discovery():
        release.wait(5)

    monkeypatch.setattr(app_module, "_inventory_path", None)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", slow_discovery)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        try:
            await user.should_see(marker="inventory-discovering")
        finally:
            release.set()
        await user.should_not_see(marker="inventory-discovering", retries=20)


async def test_discovery_failure_is_shown_not_raised(monkeypatch):
    def broken():
        raise InventoryError("~/.bigfix is not writable")

    monkeypatch.setattr(app_module, "_inventory_path", None)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", broken)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory-error")


async def test_evaluate_waits_for_discovery_to_finish(monkeypatch, tmp_path):
    release = threading.Event()
    written = tmp_path / "remote_clients.toml"
    seen: dict = {}

    def slow_discovery():
        release.wait(5)
        return written

    async def fake_stream(text, targets, opts, **upstream):
        seen["targets"] = targets
        for target in targets:
            yield ClientRelevanceResult(host=target.label, transport="ssh", client_relevance=text)

    monkeypatch.setattr(app_module, "_inventory_path", None)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", slow_discovery)
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: InventoryLoad(path=path, targets=list(TWO_HOSTS), error=None),
    )
    monkeypatch.setattr(app_module, "stream_results", fake_stream)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await set_text(user, "name of operating system")
        user.find(marker="evaluate").click()
        await asyncio.sleep(0.2)
        assert "targets" not in seen
        release.set()
        await user.should_see("2 / 2", retries=20)

    assert seen["targets"] == TWO_HOSTS


# --- review fixes ------------------------------------------------------------------------


async def slow_arches(form, **kwargs):
    await asyncio.sleep(0.2)  # stands in for the registry lookup
    return {}


async def test_double_click_starts_one_run(user, monkeypatch):
    runs: list[int] = []

    async def slow(text, targets, opts, **upstream):
        runs.append(1)
        await asyncio.sleep(1)
        yield  # pragma: no cover

    monkeypatch.setattr(app_module, "stream_results", slow)
    monkeypatch.setattr(app_module, "resolve_container_arches", slow_arches)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()
    assert not button(user, "evaluate").enabled
    assert not button(user, "breakdown").enabled
    assert button(user, "cancel").enabled
    await asyncio.sleep(0.05)
    user.find(marker="evaluate").click()
    await asyncio.sleep(0.5)

    assert len(runs) == 1


async def test_cancel_works_during_the_registry_lookup(user, monkeypatch):
    called: list[int] = []

    async def stream(text, targets, opts, **upstream):
        called.append(1)
        yield  # pragma: no cover

    monkeypatch.setattr(app_module, "stream_results", stream)
    monkeypatch.setattr(app_module, "resolve_container_arches", slow_arches)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()
    await asyncio.sleep(0.05)
    user.find(marker="cancel").click()
    await asyncio.sleep(0.4)

    assert called == []
    assert button(user, "evaluate").enabled


async def test_breakdown_uses_the_current_editor_text(user, monkeypatch):
    seen: list[str] = []

    async def fake_breakdown(analysis, target, opts, **upstream):
        seen.append(analysis.text)
        return []

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    editor(user).set_value('exists folder "/etc"')  # no sleep: inside the debounce
    user.find(marker="breakdown").click()
    await asyncio.sleep(0.1)

    assert seen == ['exists folder "/etc"']


async def test_breakdown_refuses_fresh_parse_error_inside_the_debounce(user, monkeypatch):
    ran: list[str] = []

    async def fake_breakdown(analysis, target, opts, **upstream):
        ran.append(analysis.text)
        return []

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    editor(user).set_value("name of (operating system")
    user.find(marker="breakdown").click()
    await asyncio.sleep(0.1)

    assert ran == []  # not the stale clean parse


async def test_evaluate_uses_the_current_editor_text(user, monkeypatch):
    seen: list[str] = []

    async def stream(text, targets, opts, **upstream):
        seen.append(text)
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    monkeypatch.setattr(app_module, "stream_results", stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    editor(user).set_value("version of client")
    user.find(marker="evaluate").click()
    await asyncio.sleep(0.1)

    assert seen == ["version of client"]


async def test_enter_in_the_editor_evaluates(user, monkeypatch):
    seen: list[str] = []

    async def stream(text, targets, opts, **upstream):
        seen.append(text)
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    monkeypatch.setattr(app_module, "stream_results", stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    editor(user).set_value("version of client")
    user.find(marker="editor").trigger("submit")
    await asyncio.sleep(0.1)

    assert seen == ["version of client"]


async def test_enter_while_running_starts_nothing(user, monkeypatch):
    release = asyncio.Event()
    seen: list[str] = []

    async def stream(text, targets, opts, **upstream):
        seen.append(text)
        await release.wait()
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    monkeypatch.setattr(app_module, "stream_results", stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()
    await asyncio.sleep(0.1)
    user.find(marker="editor").trigger("submit")
    await asyncio.sleep(0.1)
    release.set()

    assert seen == ["name of operating system"]


async def test_first_run_discovery_does_not_hold_up_an_explicit_target(monkeypatch):
    release = threading.Event()
    called: list[int] = []

    def slow_discovery():
        release.wait(5)

    async def stream(text, targets, opts, **upstream):
        called.append(1)
        yield ClientRelevanceResult(host="local", transport="local", client_relevance=text)

    monkeypatch.setattr(app_module, "_inventory_path", None)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", slow_discovery)
    monkeypatch.setattr(app_module, "stream_results", stream)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        try:
            await set_text(user, "name of operating system")
            user.find(marker="target-local").click()
            user.find(marker="evaluate").click()
            await asyncio.sleep(0.2)
            assert called == [1]
        finally:
            release.set()


@pytest.mark.parametrize(("field", "value"), [("timeout", 0), ("parallel", 0)])
async def test_zero_timeout_or_parallel_is_rejected_not_defaulted(user, monkeypatch, field, value):
    async def stream(text, targets, opts, **upstream):
        pytest.fail("should not run")
        yield  # pragma: no cover

    monkeypatch.setattr(app_module, "stream_results", stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()
    [number] = user.find(marker=f"option-{field}").elements
    number.set_value(value)

    user.find(marker="evaluate").click()

    await user.should_see("must be")


async def breakdown_table(user, monkeypatch, text):
    async def fake_breakdown(view, target, opts, **upstream):
        return [
            LevelResult(level, ProbeView(level.probe, "count", 1, 1, 0), None, False)
            for level in view.levels
        ]

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await user.open("/")
    await set_text(user, text)
    user.find(marker="target-local").click()
    user.find(marker="breakdown").click()
    await user.should_see(marker="breakdown-level")


async def test_leaving_a_breakdown_cell_does_not_rebuild_the_findings(user, monkeypatch):
    await breakdown_table(user, monkeypatch, "name of operating sytem")
    [before] = user.find(marker="findings").elements
    cell = next(iter(user.find(marker="breakdown-level").elements))

    cell.props  # noqa: B018 - element exists
    user.find(marker="breakdown-level").trigger("mouseenter")
    user.find(marker="breakdown-level").trigger("mouseleave")

    [after] = user.find(marker="findings").elements
    assert after is before


async def test_hover_highlights_the_level_span(user, monkeypatch):
    await breakdown_table(user, monkeypatch, WHOSE)

    user.find(marker="breakdown-level").trigger("mouseenter")

    assert any(d.get("class") == "bfrd-level" for d in editor(user).decorations)


async def test_hover_after_editing_the_text_highlights_nothing_and_dims_the_table(
    user, monkeypatch
):
    await breakdown_table(user, monkeypatch, WHOSE)

    await set_text(user, WHOSE.replace("/etc", "/var"))
    user.find(marker="breakdown-level").trigger("mouseenter")

    assert not any(d.get("class") == "bfrd-level" for d in editor(user).decorations)
    await user.should_see(marker="breakdown-stale")


WHOSE = 'names of files whose (size of it > 1000) of folder "/etc"'


async def test_closing_the_tab_after_a_double_click_cleans_up_the_one_run(user, monkeypatch):
    started: list[int] = []
    cleaned: list[int] = []

    async def slow(text, targets, opts, **upstream):
        started.append(1)
        try:
            await asyncio.sleep(5)
            yield  # pragma: no cover
        finally:
            cleaned.append(1)

    monkeypatch.setattr(app_module, "stream_results", slow)
    monkeypatch.setattr(app_module, "resolve_container_arches", slow_arches)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()
    user.find(marker="evaluate").click()
    await asyncio.sleep(0.05)
    user.find(marker="evaluate").click()
    await asyncio.sleep(0.4)

    [button_element] = user.find(marker="evaluate").elements
    button_element.client.delete()
    await asyncio.sleep(0.2)

    assert started == [1]
    assert cleaned == [1]


# --- results area (issue 4) ----------------------------------------------------------------


def one_result_stream(answers=("Linux Debian 11",)):
    async def stream(text, targets, opts, **upstream):
        yield ClientRelevanceResult(
            host="local", transport="local", client_relevance=text, answers=list(answers)
        )

    return stream


def counting_breakdown():
    async def fake_breakdown(view, target, opts, **upstream):
        return [
            LevelResult(level, ProbeView(level.probe, "count", 1, 1, 0), None, False)
            for level in view.levels
        ]

    return fake_breakdown


async def evaluate_and_break_down(user, monkeypatch, *, breakdown_first: bool) -> None:
    monkeypatch.setattr(app_module, "stream_results", one_result_stream())
    monkeypatch.setattr(app_module, "run_breakdown", counting_breakdown())
    await user.open("/")
    await set_text(user, WHOSE)
    user.find(marker="target-local").click()

    async def run_evaluate():
        user.find(marker="evaluate").click()
        await user.should_see("1 / 1")
        await asyncio.sleep(0.1)

    async def run_breakdown_():
        user.find(marker="breakdown").click()
        await user.should_see(marker="breakdown-level")
        await asyncio.sleep(0.1)

    for step in (
        (run_breakdown_, run_evaluate) if breakdown_first else (run_evaluate, run_breakdown_)
    ):
        await step()


def section_order(user, *markers):
    elements = [button(user, m) for m in markers]
    siblings = elements[0].parent_slot.children
    return [siblings.index(e) for e in elements]


async def test_breakdown_renders_above_results(user, monkeypatch):
    await evaluate_and_break_down(user, monkeypatch, breakdown_first=False)

    breakdown_at, results_at = section_order(user, "breakdown-section", "results-section")
    assert breakdown_at < results_at


async def test_evaluate_after_breakdown_keeps_the_breakdown(user, monkeypatch):
    await evaluate_and_break_down(user, monkeypatch, breakdown_first=True)

    await user.should_see(marker="breakdown-level")


async def test_breakdown_after_evaluate_keeps_the_results(user, monkeypatch):
    await evaluate_and_break_down(user, monkeypatch, breakdown_first=False)

    assert result_hosts(user) == ["local"]


def result_hosts(user) -> list[str]:
    [table] = user.find(marker="results").elements
    return [row["host"] for row in table.rows]


def result(host, answers=(), **kwargs):
    # container: its display host is the host as given (ssh would read "ssh:<host>").
    return ClientRelevanceResult(
        host=host, transport="container", client_relevance="x", answers=list(answers), **kwargs
    )


def stream_of(*results, gate: asyncio.Event | None = None, after: int = 0):
    """Yield ``results``; with ``gate``, pause after the first ``after`` until it's set."""

    async def stream(text, targets, opts, **upstream):
        for i, r in enumerate(results):
            if gate is not None and i == after:
                await gate.wait()
            yield r

    stream.count = len(results)  # type: ignore[attr-defined]
    return stream


async def evaluate_with(user, monkeypatch, stream) -> None:
    monkeypatch.setattr(app_module, "stream_results", stream)
    # One Local target, but the fake yields several results: keep "N / M" honest.
    monkeypatch.setattr(app_module, "total_work", lambda targets, opts: stream.count)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()
    user.find(marker="evaluate").click()


def results_table(user):
    [table] = user.find(marker="results").elements
    return table


MIXED = (
    result("empty"),
    result("err", error="boom", error_kind="transport"),
    result("three", ["a", "b", "c"]),
)


async def test_results_are_one_table_sorted_by_answer_count(user, monkeypatch):
    await evaluate_with(user, monkeypatch, stream_of(*MIXED))
    await user.should_see("3 / 3")

    assert result_hosts(user) == ["three", "empty", "err"]
    assert [r["ok"] for r in results_table(user).rows] == [True, True, False]


async def test_results_resort_as_they_stream(user, monkeypatch):
    gate = asyncio.Event()
    await evaluate_with(
        user,
        monkeypatch,
        stream_of(result("one", ["a"]), result("two", ["a", "b"]), gate=gate, after=1),
    )
    await user.should_see("1 / 2")
    assert result_hosts(user) == ["one"]

    gate.set()
    await user.should_see("2 / 2")

    assert result_hosts(user) == ["two", "one"]


async def test_expanded_rows_stay_expanded_when_more_results_arrive(user, monkeypatch):
    gate = asyncio.Event()
    await evaluate_with(
        user,
        monkeypatch,
        stream_of(result("one", ["a"]), result("two", ["a", "b"]), gate=gate, after=1),
    )
    await user.should_see("1 / 2")
    [first] = results_table(user).rows

    user.find(marker="results").trigger("update:expanded", [first["id"]])
    gate.set()
    await user.should_see("2 / 2")

    assert results_table(user).props["expanded"] == [first["id"]]


async def test_summary_line_counts_results(user, monkeypatch):
    await evaluate_with(user, monkeypatch, stream_of(*MIXED))

    await user.should_see("3 results: 1 with answers, 1 empty, 1 error")


async def test_results_section_hidden_before_any_run(user):
    await user.open("/")

    await user.should_not_see(marker="results")
    await user.should_not_see(marker="results-summary")


async def test_answer_text_is_not_rendered_as_html(user, monkeypatch):
    # The body slot must interpolate ({{ }}), never v-html: answers come from the endpoint.
    await evaluate_with(user, monkeypatch, stream_of(result("h", ["<b>x</b>"])))
    await user.should_see("1 / 1")

    slots = "".join(str(s.template) for s in results_table(user).slots.values() if s.template)
    assert "v-html" not in slots
    assert results_table(user).rows[0]["preview"] == "<b>x</b>"


# --- search (issue 4) ----------------------------------------------------------------------

# A host that lists two qna versions yields two results with the same host.
FLEET = (
    result("deb", ["Linux Debian 11"], qna_version="a"),
    result("rh", ["Linux Red Hat 9"], qna_version="a"),
    result("multi", ["Linux Debian 12"], qna_version="a"),
    result("multi", [], qna_version="b"),
    result("down", error="Permission denied (publickey)", error_kind="transport"),
)


async def evaluated_fleet(user, monkeypatch):
    await evaluate_with(user, monkeypatch, stream_of(*FLEET))
    await user.should_see(f"{len(FLEET)} / {len(FLEET)}")
    await asyncio.sleep(0.1)


async def search(user, text):
    user.find(marker="results-filter").clear().type(text)
    await asyncio.sleep(app_module.FILTER_DEBOUNCE_S + 0.1)


async def clear_search(user):
    user.find(marker="results-filter").clear()
    await asyncio.sleep(app_module.FILTER_DEBOUNCE_S + 0.1)


async def test_search_hides_hosts_without_a_matching_result(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    await search(user, "debian")

    assert result_hosts(user) == ["deb", "multi", "multi"]


async def test_search_shows_every_result_of_a_matching_host(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    await search(user, "DEBIAN 12")

    rows = results_table(user).rows
    assert [(r["host"], r["qna"]) for r in rows] == [("multi", "a"), ("multi", "b")]


async def test_search_expands_matching_hosts(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    await search(user, "debian")

    table = results_table(user)
    assert table.props["expanded"] == sorted(r["id"] for r in table.rows)


async def test_clearing_search_restores_all_rows_and_what_was_expanded(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)
    rh = next(r["id"] for r in results_table(user).rows if r["host"] == "rh")
    user.find(marker="results").trigger("update:expanded", [rh])

    await search(user, "debian")
    await clear_search(user)

    assert len(results_table(user).rows) == len(FLEET)
    assert results_table(user).props["expanded"] == [rh]


async def test_search_matches_error_text(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    await search(user, "publickey")

    assert result_hosts(user) == ["down"]


async def test_search_summary_says_showing_n_of_m(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    await search(user, "debian")

    await user.should_see(
        'Showing 3 of 5 results: systems with an answer or error containing "debian"'
    )


async def test_search_with_no_matches_empties_the_table_and_says_so(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    await search(user, "solaris")

    assert results_table(user).rows == []
    await user.should_see("Showing 0 of 5 results")


async def test_search_persists_across_evaluate(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)
    await search(user, "red hat")

    user.find(marker="evaluate").click()
    await asyncio.sleep(0.3)

    assert result_hosts(user) == ["rh"]
    assert button(user, "results-filter").value == "red hat"


async def test_new_matches_streaming_in_are_expanded(user, monkeypatch):
    gate = asyncio.Event()
    await evaluate_with(
        user,
        monkeypatch,
        stream_of(result("a", ["debian"]), result("b", ["debian too"]), gate=gate, after=1),
    )
    await user.should_see("1 / 2")
    await search(user, "debian")

    gate.set()
    await user.should_see("2 / 2")

    table = results_table(user)
    assert table.props["expanded"] == sorted(r["id"] for r in table.rows)
    assert len(table.rows) == 2


async def test_export_includes_results_hidden_by_the_search(user, monkeypatch):
    exported: list[str] = []
    # The simulated user's download treats a str payload as a URL; capture it instead.
    monkeypatch.setattr(
        UserDownload, "content", lambda self, payload, *a, **k: exported.append(payload)
    )
    await evaluated_fleet(user, monkeypatch)
    await search(user, "debian")

    user.find(marker="export").click()

    [payload] = exported
    assert len(json.loads(payload)) == len(FLEET)


# --- copy and zoom (issue 50) -------------------------------------------------------


@pytest.fixture
def clipboard(monkeypatch):
    copied: list[tuple[str, str]] = []
    monkeypatch.setattr(
        app_module, "fulfil_clipboard", lambda text, message: copied.append((text, message))
    )
    return copied


async def test_copy_results_copies_the_visible_rows_as_tsv(user, monkeypatch, clipboard):
    await evaluated_fleet(user, monkeypatch)
    await search(user, "debian")

    user.find(marker="copy-results").click()

    [(text, message)] = clipboard
    lines = text.splitlines()
    assert lines[0].startswith("Target\t")
    # What the table shows, in its order: the search hides the others.
    assert [line.split("\t")[0] for line in lines[1:]] == [
        r["host"] for r in results_table(user).rows
    ]
    # The page says so once the write has worked; the server can't know it did.
    assert message == "Copied 3 results"
    await asyncio.sleep(0.1)
    assert not user.notify.contains("Copied")


async def test_copy_results_sends_the_server_no_mouse_event(user, monkeypatch, clipboard):
    await evaluated_fleet(user, monkeypatch)

    [copy] = user.find(marker="copy-results").elements
    [listener] = [x for x in copy._event_listeners.values() if x.type == "click"]
    assert listener.args == []


def test_copy_results_settles_a_superseded_or_unanswered_copy():
    # The browser half can't run here; pin that a second click or a silent
    # server can't leave a copy pending, and that failure is reported.
    js = app_module._COPY_CLICK_JS
    assert "superseded" in js
    assert "setTimeout" in js
    assert "Copy failed" in js


async def test_copy_results_is_disabled_until_there_are_results(user):
    await user.open("/")

    assert not button(user, "copy-results").enabled


def test_an_expanded_row_copies_in_the_click_itself():
    # The browser half can't run here; pin that the click writes, not the server,
    # that a failure says so, and that a row answering only "" still has the button.
    slot = app_module._RESULTS_BODY_SLOT
    assert "navigator.clipboard.writeText(props.row.copy)" in slot
    assert "Copy failed" in slot
    assert 'v-if="props.row.copy"' not in slot
    # Vue templates see only a few globals; Promise and navigator aren't among
    # them, so they come from the click event's window (a real run threw).
    assert re.search(r"(?<!view\.)\b(Promise|navigator)\.", slot) is None


def zoom_style(user) -> str | None:
    queries = [e for e in user.client.elements.values() if e.props.get("selector") == "html"]
    # A variable the CSS zooms the page's content by, not zoom on <html>:
    # that breaks Quasar's measuring of the header (checked in a real run).
    return queries[-1].props["style"].get("--bfrd-zoom") if queries else None


def test_the_zoom_applies_inside_the_layout_not_to_it():
    assert "zoom: var(--bfrd-zoom" in app_module._CSS


async def test_zoom_buttons_step_and_reset(user):
    await user.open("/")
    assert button(user, "zoom-reset").text == "100%"

    user.find(marker="zoom-in").click()
    assert button(user, "zoom-reset").text == "110%"
    assert zoom_style(user) == "1.1"

    user.find(marker="zoom-out").click()
    user.find(marker="zoom-out").click()
    assert button(user, "zoom-reset").text == "90%"

    user.find(marker="zoom-reset").click()
    assert button(user, "zoom-reset").text == "100%"
    assert zoom_style(user) == "1.0"


def key_event(key: str, *, meta: bool = False, ctrl: bool = False) -> dict:
    # What the page's key listener sends: only zoom-shaped presses reach the server.
    return {"key": key, "meta": meta, "ctrl": ctrl}


async def test_native_window_zooms_with_the_keyboard(user, monkeypatch):
    monkeypatch.setattr(app_module, "_native", True)
    monkeypatch.setattr(app_module, "MAC", True)
    await user.open("/")

    user.find(marker="zoom-keys").trigger("zoom_key", key_event("=", meta=True))
    user.find(marker="zoom-keys").trigger("zoom_key", key_event("=", meta=True))
    assert button(user, "zoom-reset").text == "125%"

    user.find(marker="zoom-keys").trigger("zoom_key", key_event("0", meta=True))
    assert button(user, "zoom-reset").text == "100%"


async def test_zoom_keys_do_not_send_every_key_press_to_the_server(user, monkeypatch):
    # ui.keyboard would: all the editor's typing, to catch three shortcuts.
    monkeypatch.setattr(app_module, "_native", True)
    await user.open("/")

    assert not [e for e in user.client.elements.values() if isinstance(e, ui.keyboard)]


async def test_a_browser_tab_has_no_zoom_keys(user):
    # The browser zooms itself; ours on top would zoom twice.
    await user.open("/")

    assert not [e for e in user.client.elements.values() if "zoom-keys" in e._markers]


# --- clear (issue 4) -----------------------------------------------------------------------


def hidden_element(user, marker):
    [element] = [e for e in user.client.elements.values() if marker in e._markers]
    return element


async def test_clear_is_disabled_until_there_is_something_to_clear(user):
    await user.open("/")

    assert not button(user, "clear").enabled


async def test_clear_removes_results_breakdown_progress_and_search(user, monkeypatch):
    await evaluate_and_break_down(user, monkeypatch, breakdown_first=False)
    await search(user, "debian")
    assert button(user, "clear").enabled

    user.find(marker="clear").click()

    await user.should_not_see(marker="results")
    await user.should_not_see(marker="breakdown-level")
    await user.should_not_see("1 / 1")
    # The results section is hidden now, and user.find only sees what's visible.
    assert hidden_element(user, "results-filter").value == ""
    assert hidden_element(user, "results").rows == []
    assert hidden_element(user, "results").props["expanded"] == []
    assert not button(user, "export").enabled
    assert not button(user, "clear").enabled


async def test_clear_after_breakdown_only_is_enabled_and_clears_it(user, monkeypatch):
    await breakdown_table(user, monkeypatch, WHOSE)
    await asyncio.sleep(0.1)
    assert button(user, "clear").enabled

    user.find(marker="clear").click()

    await user.should_not_see(marker="breakdown-level")


async def test_clear_is_disabled_while_running(user, monkeypatch):
    gate = asyncio.Event()
    await evaluate_with(
        user, monkeypatch, stream_of(result("a", ["1"]), result("b"), gate=gate, after=1)
    )
    await user.should_see("1 / 2")

    assert not button(user, "clear").enabled

    user.find(marker="cancel").click()
    await asyncio.sleep(0.2)

    assert button(user, "clear").enabled


async def test_clear_keeps_the_activity_log(user, monkeypatch):
    gate = asyncio.Event()
    await evaluate_with(
        user, monkeypatch, stream_of(result("a", ["1"]), result("b"), gate=gate, after=1)
    )
    await user.should_see("1 / 2")
    user.find(marker="cancel").click()
    await user.should_see("cancelled")

    user.find(marker="clear").click()

    await user.should_see("cancelled")


async def test_breakdown_after_clear_is_not_stale(user, monkeypatch):
    await breakdown_table(user, monkeypatch, WHOSE)
    await asyncio.sleep(0.1)
    user.find(marker="clear").click()

    user.find(marker="breakdown").click()
    await user.should_see(marker="breakdown-level")

    await user.should_not_see(marker="breakdown-stale")


async def test_results_table_shows_the_qna_version_so_a_hosts_rows_differ(user, monkeypatch):
    # A host listing two qna versions gives two rows with the same Target.
    await evaluated_fleet(user, monkeypatch)

    table = results_table(user)
    assert "qna" in [c["name"] for c in table.columns]
    multi = [r["qna"] for r in table.rows if r["host"] == "multi"]
    assert multi == ["a", "b"]


# --- PR #5 review ---------------------------------------------------------------------------


async def test_rows_the_user_collapses_stay_collapsed_while_filtered_results_stream_in(
    user, monkeypatch
):
    gate = asyncio.Event()
    await evaluate_with(
        user,
        monkeypatch,
        stream_of(result("a", ["debian"]), result("b", ["debian too"]), gate=gate, after=1),
    )
    await user.should_see("1 / 2")
    await search(user, "debian")
    [a] = results_table(user).rows
    assert results_table(user).props["expanded"] == [a["id"]]

    user.find(marker="results").trigger("update:expanded", [])  # the user collapses it
    gate.set()
    await user.should_see("2 / 2")

    table = results_table(user)
    b = next(r["id"] for r in table.rows if r["host"] == "b")
    assert table.props["expanded"] == [b]  # the new match opens; "a" stays shut


async def test_each_result_is_converted_to_a_table_row_once(user, monkeypatch):
    calls: list[int] = []
    real = app_module.results_table_row

    def counting(key, row):
        calls.append(key)
        return real(key, row)

    monkeypatch.setattr(app_module, "results_table_row", counting)
    await evaluated_fleet(user, monkeypatch)
    await search(user, "debian")
    await clear_search(user)

    assert sorted(calls) == list(range(len(FLEET)))


async def test_only_expanded_rows_carry_their_details(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)
    table = results_table(user)
    assert all("raw" not in r and "answers" not in r for r in table.rows)

    deb = next(r["id"] for r in table.rows if r["host"] == "deb")
    user.find(marker="results").trigger("update:expanded", [deb])

    [opened] = [r for r in table.rows if "answers" in r]
    assert opened["id"] == deb
    assert opened["answers"] == "Linux Debian 11"


async def test_the_filter_waits_for_typing_to_pause(user, monkeypatch):
    await evaluated_fleet(user, monkeypatch)

    user.find(marker="results-filter").type("debian")
    assert len(results_table(user).rows) == len(FLEET)  # not yet

    await asyncio.sleep(app_module.FILTER_DEBOUNCE_S + 0.1)
    assert result_hosts(user) == ["deb", "multi", "multi"]


# --- notifications from a run (a real browser) -------------------------------------------


async def test_a_run_can_notify_in_a_real_browser(user, monkeypatch):
    async def failing_stream(text, targets, opts, **upstream):
        raise BigFixRelevanceError("qna went away")
        yield  # pragma: no cover

    monkeypatch.setattr(app_module, "stream_results", failing_stream)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    await notified(user, "qna went away")


async def test_the_session_task_can_notify_in_a_real_browser(user, monkeypatch):
    # The session task is a task of its own inside the run.
    async def stream_session(text, opts, **upstream):
        ui.notify("from the session task")
        yield SessionEvaluation(text, SERVER, answers=("1",))

    monkeypatch.setattr(app_module, "stream_session", stream_session)
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await notified(user, "from the session task")


# --- session relevance (issue 7) ---------------------------------------------------------

SERVER = "bigfix.example.com"


def fake_session(calls: list[str], *connections: str, **fields):
    """A stream_session stand-in: one result per named connection (else one, unnamed)."""
    fields = {"answers": ("35",), "answer_types": ("integer",), "plural": False} | fields

    async def stream_session(text, opts, **upstream):
        calls.append(text)
        for name in connections or (None,):
            yield SessionEvaluation(
                text,
                SERVER,
                elapsed_ms=5,
                connection=name,
                backend="rest" if name else None,
                **fields,
            )

    return stream_session


@pytest.fixture(autouse=True)
def _one_session_server(monkeypatch):
    """The target count asks how many deployments there are; one unless a test says.

    And whether there is a BigFix server at all: there is, unless a test says.
    """
    monkeypatch.setattr(app_module, "expected_session_results", lambda *args, **kwargs: 1)
    monkeypatch.setattr(app_module, "session_config_problem", lambda *args, **kwargs: None)


def dialect_reason(user) -> str:
    [label] = user.find(marker="dialect-reason").elements
    return label.text


async def test_dialect_picker_defaults_to_auto_and_says_why(user):
    await user.open("/")

    await set_text(user, "names of bes computers")

    [picker] = user.find(marker="dialect").elements
    assert picker.value == "auto"
    assert "bes computers" in dialect_reason(user)
    await user.should_see("dialect: session")


async def test_session_only_evaluate_needs_no_client_targets(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls))

    async def no_stream(*args, **kwargs):
        raise AssertionError("client relevance must not run")
        yield  # pragma: no cover

    monkeypatch.setattr(app_module, "stream_results", no_stream)
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    assert calls == ["number of bes computers"]
    [row] = results_table(user).rows
    assert row["host"] == SERVER
    assert row["dialect"] == "session"
    assert row["preview"] == "35"


async def test_both_dialects_list_the_session_result_first(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls))
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("local", ["a", "b"])))
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    await user.should_see("2 / 2")
    assert calls == ["now"]
    # The client row has more answers, but session results always list first.
    assert [r["dialect"] for r in results_table(user).rows] == ["session", "client"]


async def test_dialect_override_runs_only_what_was_picked(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls))
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("local", ["a"])))
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()
    [picker] = user.find(marker="dialect").elements

    picker.set_value("client")

    assert "set to client" in dialect_reason(user)
    user.find(marker="evaluate").click()
    await user.should_see("1 / 1")
    assert calls == []
    assert [r["dialect"] for r in results_table(user).rows] == ["client"]


async def test_both_without_client_targets_still_runs_session_and_says_so(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls))
    await user.open("/")
    await set_text(user, "now")

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    await user.should_see("session relevance only")
    assert calls == ["now"]


async def test_both_with_a_bad_target_field_warns_and_runs_nothing(user, monkeypatch):
    calls: list[str] = []
    streamed: list[list[Target]] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls))

    async def fake_stream(text, targets, opts, **upstream):
        streamed.append(targets)
        for _ in ():
            yield

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()
    # Ticked with the host left blank: a mistake to fix, not "no client targets".
    user.find(marker="target-ssh").click()

    user.find(marker="evaluate").click()

    await notified(user, "SSH target needs a host")
    await asyncio.sleep(0.1)
    assert streamed == []
    assert calls == []


async def test_session_error_shows_as_an_error_row(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        app_module,
        "stream_session",
        fake_session(
            calls, answers=(), error="No BigFix server is configured", error_kind="config"
        ),
    )
    await user.open("/")
    await set_text(user, "names of bes computers")

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    [row] = results_table(user).rows
    assert row["ok"] is False
    assert row["status"] == "config"
    assert "No BigFix server" in row["preview"]


NO_SERVER = {"answers": (), "error": "No BigFix server is configured", "error_kind": "config"}


async def test_no_server_hides_the_session_row_auto_added(user, monkeypatch):
    # `now` runs both only because it's valid in either; most users have no
    # root server, and a red row on every such run would be noise.
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls, **NO_SERVER))
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("local", ["a"])))
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    await user.should_see("2 / 2")
    await user.should_see("session relevance skipped")
    assert calls == ["now"]
    assert [r["dialect"] for r in results_table(user).rows] == ["client"]
    # Not an error row, but worth a word on how to add one.
    await notified(user, "No BigFix server is configured")


async def test_no_server_still_shows_when_both_was_picked(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls, **NO_SERVER))
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("local", ["a"])))
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()
    [picker] = user.find(marker="dialect").elements
    picker.set_value("both")

    user.find(marker="evaluate").click()

    await user.should_see("2 / 2")
    rows = results_table(user).rows
    assert [(r["dialect"], r["status"]) for r in rows] == [("session", "config"), ("client", "ok")]
    # The config row says how to add a server; it isn't a second system.
    assert answer_rows(user) == [("a", 1)]
    await user.should_not_see(marker="answers-section")


async def test_no_server_still_shows_when_session_is_all_that_runs(user, monkeypatch):
    # Auto picked both, but with no client targets the session row is the
    # whole result, so hiding it would leave nothing to say what happened.
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls, **NO_SERVER))
    await user.open("/")
    await set_text(user, "now")

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    [row] = results_table(user).rows
    assert row["status"] == "config"


async def test_each_deployment_gets_a_session_row_above_the_client_rows(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls, "prod", "lab"))
    monkeypatch.setattr(app_module, "expected_session_results", lambda *a, **k: 2)
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("local", ["a", "b"])))
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    # Progress counts each deployment.
    await user.should_see("3 / 3")
    rows = results_table(user).rows
    assert [(r["dialect"], r["host"]) for r in rows] == [
        ("session", "lab"),
        ("session", "prod"),
        ("client", "local"),
    ]
    await user.should_see("session relevance on prod (rest)")  # in the activity log


async def test_progress_total_is_corrected_when_fewer_deployments_answer(user, monkeypatch):
    # Before the first run the deployments aren't known yet, so the total is
    # the connection count; two connections to one deployment give one result.
    monkeypatch.setattr(app_module, "stream_session", fake_session([], "prod"))
    monkeypatch.setattr(app_module, "expected_session_results", lambda *a, **k: 2)
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    [progress] = user.find(ui.linear_progress).elements
    assert progress.value == 1


async def test_progress_total_grows_when_more_deployments_answer(user, monkeypatch):
    # The count came from an older client; this run found one more deployment.
    gate = asyncio.Event()

    async def two_then_wait(text, opts, **upstream):
        for name in ("prod", "lab"):
            yield SessionEvaluation(text, SERVER, connection=name, backend="rest")
        await gate.wait()

    monkeypatch.setattr(app_module, "stream_session", two_then_wait)
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    try:
        await user.should_see("2 / 2")
        [progress] = user.find(ui.linear_progress).elements
        assert progress.value == 1
    finally:
        gate.set()


async def test_session_only_count_says_how_many_bigfix_servers(user, monkeypatch):
    monkeypatch.setattr(app_module, "expected_session_results", lambda *a, **k: 2)
    await user.open("/")

    await set_text(user, "number of bes computers")

    await count_reads(user, "2 BigFix servers")


async def test_session_only_expression_cannot_break_down(user):
    await user.open("/")

    await set_text(user, "names of bes computers")

    [button] = user.find(marker="breakdown").elements
    assert not button.enabled
    await user.should_see("session relevance can't break down yet")


async def test_export_lists_session_results_first(user, monkeypatch):
    exported: list[str] = []
    monkeypatch.setattr(
        UserDownload, "content", lambda self, payload, *a, **k: exported.append(payload)
    )
    monkeypatch.setattr(app_module, "stream_session", fake_session([]))
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("local", ["a"])))
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()
    user.find(marker="evaluate").click()
    await user.should_see("2 / 2")

    user.find(marker="export").click()

    [payload] = exported
    entries = json.loads(payload)
    assert entries[0]["dialect"] == "session"
    assert entries[0]["host"] == SERVER
    assert entries[1]["host"] == "local"


async def test_clear_removes_session_results_too(user, monkeypatch):
    monkeypatch.setattr(app_module, "stream_session", fake_session([]))
    await user.open("/")
    await set_text(user, "number of bes computers")
    user.find(marker="evaluate").click()
    await user.should_see("1 / 1")

    user.find(marker="clear").click()

    # Clear hides the results section, so look the table up among all elements.
    assert hidden_element(user, "results").rows == []
    [export] = user.find(marker="export").elements
    assert not export.enabled


# --- answer summary (issue 8) ---------------------------------------------------------------

# Two systems agree, one differs, one answers nothing, one fails.
SUMMARY_FLEET = (
    result("deb", ["Linux Debian 11"]),
    result("deb2", ["Linux Debian 11"]),
    result("rh", ["Linux Red Hat 9"]),
    result("empty"),
    result("down", error="Permission denied (publickey)", error_kind="transport"),
)


def answers_table(user):
    # Looked up among all elements: the summary is hidden for fewer than 2 systems.
    return hidden_element(user, "answers")


def answer_rows(user) -> list[tuple[str, int]]:
    return [(r["label"], r["systems"]) for r in answers_table(user).rows]


async def evaluated_summary_fleet(user, monkeypatch, *results):
    results = results or SUMMARY_FLEET
    await evaluate_with(user, monkeypatch, stream_of(*results))
    await user.should_see(f"{len(results)} / {len(results)}")
    await asyncio.sleep(0.1)


async def test_sections_go_breakdown_then_answers_then_results(user, monkeypatch):
    monkeypatch.setattr(app_module, "run_breakdown", counting_breakdown())
    await evaluated_summary_fleet(user, monkeypatch)
    user.find(marker="breakdown").click()
    await user.should_see(marker="breakdown-level")

    breakdown_at, answers_at, results_at = section_order(
        user, "breakdown-section", "answers-section", "results-section"
    )
    assert breakdown_at < answers_at < results_at


async def test_answer_summary_counts_systems_per_answer_highest_first(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch)

    await user.should_see(marker="answers")
    assert answer_rows(user) == [
        ("Linux Debian 11", 2),
        ("Linux Red Hat 9", 1),
        ("(no answers)", 1),
        ("error: transport", 1),
    ]
    assert [r["percent"] for r in answers_table(user).rows] == [40, 20, 20, 20]


async def test_answer_summary_title_counts_systems(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch)

    [title] = user.find(marker="answers-title").elements
    assert "5 systems" in title.text


async def test_answer_summary_hidden_for_a_single_system(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, result("solo", ["a", "b", "c"]))

    await user.should_see(marker="results")
    await user.should_not_see(marker="answers-section")
    assert not hidden_element(user, "answers-section").visible


async def test_answer_summary_hidden_before_any_run(user):
    await user.open("/")

    await user.should_not_see(marker="answers-section")
    assert not hidden_element(user, "answers-section").visible


async def test_answer_summary_updates_as_results_stream(user, monkeypatch):
    gate = asyncio.Event()
    stream = stream_of(
        result("a", ["x"]), result("b", ["x"]), result("c", ["x"]), gate=gate, after=2
    )
    await evaluate_with(user, monkeypatch, stream)
    await user.should_see("2 / 3")
    assert answer_rows(user) == [("x", 2)]

    gate.set()

    await user.should_see("3 / 3")
    assert answer_rows(user) == [("x", 3)]


async def test_answer_summary_ignores_the_filter(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch)
    before = answer_rows(user)

    await search(user, "debian")

    assert result_hosts(user) == ["deb", "deb2"]
    assert answer_rows(user) == before


async def test_answer_summary_says_how_many_more(user, monkeypatch):
    many = [f"file{i:02}" for i in range(60)]
    await evaluated_summary_fleet(user, monkeypatch, result("a", many), result("b", many[:5]))

    assert len(answer_rows(user)) == app_module.TALLY_LIMIT
    [more] = user.find(marker="answers-more").elements
    assert more.text.startswith("+10 more distinct answers")


async def test_answer_summary_more_caption_hidden_when_everything_fits(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch)

    await user.should_not_see(marker="answers-more")
    assert not hidden_element(user, "answers-more").visible


async def test_answer_summary_is_not_rendered_as_html(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, result("a", ["<b>x</b>"]), result("b"))

    slots = "".join(str(s.template) for s in answers_table(user).slots.values() if s.template)
    assert "v-html" not in slots
    assert answer_rows(user)[0] == ("<b>x</b>", 1)


async def test_clear_removes_the_answer_summary(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch)

    user.find(marker="clear").click()

    await user.should_not_see(marker="answers-section")
    assert answers_table(user).rows == []


async def test_answer_summary_counts_session_results(user, monkeypatch):
    monkeypatch.setattr(app_module, "stream_session", fake_session([]))
    monkeypatch.setattr(
        app_module, "stream_results", stream_of(result("a", ["x"]), result("b", ["y"]))
    )
    monkeypatch.setattr(app_module, "total_work", lambda targets, opts: 2)
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    await user.should_see("3 / 3")
    assert answer_rows(user) == [("35", 1), ("x", 1), ("y", 1)]
    [title] = user.find(marker="answers-title").elements
    assert "3 systems" in title.text


async def test_answer_summary_shows_for_session_only_relevance(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls, "prod", "test"))
    monkeypatch.setattr(app_module, "expected_session_results", lambda *a, **k: 2)
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await user.should_see("2 / 2")
    assert answer_rows(user) == [("35", 2)]
    await user.should_see(marker="answers-section")


async def test_each_result_is_tallied_once(user, monkeypatch):
    calls: list[str] = []
    real = AnswerTally.add

    def counting(self, row):
        calls.append(row.host)
        real(self, row)

    monkeypatch.setattr(AnswerTally, "add", counting)
    await evaluated_summary_fleet(user, monkeypatch)
    await search(user, "debian")
    await clear_search(user)

    assert sorted(calls) == sorted(r.host for r in SUMMARY_FLEET)


# --- drill-down from the answer summary (issue 8) --------------------------------------------

# "multi" lists two qna versions: one answers like deb, the other answers nothing.
PICK_FLEET = (
    result("deb", ["Linux Debian 11"], qna_version="a"),
    result("rh", ["Linux Red Hat 9"], qna_version="a"),
    result("multi", ["Linux Debian 11"], qna_version="a"),
    result("multi", [], qna_version="b"),
    result("down", error="Permission denied (publickey)", error_kind="transport"),
)


async def pick(user, label):
    [row] = [r for r in answers_table(user).rows if r["label"] == label]
    user.find(marker="answers").trigger("pick", row["key"])
    await asyncio.sleep(0.1)


def pick_chip(user):
    return hidden_element(user, "results-pick")


def summary_text(user) -> str:
    [label] = user.find(marker="results-summary").elements
    return label.text


async def test_clicking_an_answer_shows_only_systems_with_it(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)

    await pick(user, "Linux Debian 11")

    # multi keeps both its rows, the one without the answer too.
    assert result_hosts(user) == ["deb", "multi", "multi"]
    await user.should_see(marker="results-pick")
    assert "Linux Debian 11" in pick_chip(user).text


async def test_picked_summary_row_is_marked(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)

    await pick(user, "Linux Debian 11")

    assert [r["label"] for r in answers_table(user).rows if r["picked"]] == ["Linux Debian 11"]


async def test_clicking_the_picked_answer_again_removes_the_pick(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")
    await user.should_see(marker="results-pick")

    await pick(user, "Linux Debian 11")

    assert sorted(set(result_hosts(user))) == ["deb", "down", "multi", "rh"]
    await user.should_not_see(marker="results-pick")
    assert not any(r["picked"] for r in answers_table(user).rows)


async def test_removing_the_pick_chip_shows_everything(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")

    pick_chip(user).set_value(False)  # what its ✕ does
    await asyncio.sleep(0.1)

    assert len(result_hosts(user)) == len(PICK_FLEET)
    await user.should_not_see(marker="results-pick")


async def test_a_new_pick_after_removing_the_chip_shows_the_chip_again(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")
    pick_chip(user).set_value(False)
    await asyncio.sleep(0.1)

    await pick(user, "Linux Red Hat 9")

    await user.should_see(marker="results-pick")
    assert result_hosts(user) == ["rh"]


async def test_pick_no_answers_and_error_rows(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)

    await pick(user, "(no answers)")
    assert result_hosts(user) == ["multi", "multi"]

    await pick(user, "error: transport")
    assert result_hosts(user) == ["down"]


async def test_pick_and_filter_combine(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "(no answers)")

    await search(user, "debian")
    assert result_hosts(user) == ["multi", "multi"]

    await search(user, "red hat")
    assert result_hosts(user) == []


async def test_pick_summary_line(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)

    await pick(user, "Linux Debian 11")

    assert summary_text(user) == 'Showing 3 of 5 results: systems answering "Linux Debian 11"'


async def test_pick_does_not_auto_expand(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)

    await pick(user, "Linux Debian 11")

    assert result_hosts(user) == ["deb", "multi", "multi"]
    assert results_table(user).props["expanded"] == []


async def test_pick_keeps_what_the_user_expanded(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    [rh] = [r for r in results_table(user).rows if r["host"] == "rh"]
    user.find(marker="results").trigger("update:expanded", [rh["id"]])

    await pick(user, "Linux Debian 11")
    assert "rh" not in result_hosts(user)
    await pick(user, "Linux Debian 11")

    assert results_table(user).props["expanded"] == [rh["id"]]


async def rerun(user, monkeypatch, *results):
    monkeypatch.setattr(app_module, "stream_results", stream_of(*results))
    monkeypatch.setattr(app_module, "total_work", lambda targets, opts: len(results))
    user.find(marker="evaluate").click()
    await user.should_see(f"{len(results)} / {len(results)}")
    await asyncio.sleep(0.1)


async def test_pick_survives_evaluate(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")

    await rerun(user, monkeypatch, *PICK_FLEET)

    assert result_hosts(user) == ["deb", "multi", "multi"]
    await user.should_see(marker="results-pick")


async def test_pick_with_no_matching_host_after_a_rerun_says_so(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")

    await rerun(user, monkeypatch, result("a", ["Windows 11"]), result("b", ["Windows 11"]))

    assert result_hosts(user) == []
    assert summary_text(user).startswith("Showing 0 of 2 results")
    await user.should_see(marker="results-pick")


async def test_clear_removes_the_pick(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")
    assert pick_chip(user).visible

    user.find(marker="clear").click()
    await rerun(user, monkeypatch, *PICK_FLEET)

    assert len(result_hosts(user)) == len(PICK_FLEET)
    await user.should_not_see(marker="results-pick")


async def test_export_ignores_the_pick(user, monkeypatch):
    exported: list[str] = []
    monkeypatch.setattr(
        UserDownload, "content", lambda self, payload, *a, **k: exported.append(payload)
    )
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "error: transport")
    assert result_hosts(user) == ["down"]

    user.find(marker="export").click()

    [payload] = exported
    assert len(json.loads(payload)) == len(PICK_FLEET)


# --- side panel and target count (issue 8) ------------------------------------------------


def side_panel(user):
    return hidden_element(user, "side-panel")


def toggle(user):
    return hidden_element(user, "targets-toggle")


async def count_reads(user, text: str, timeout: float = 2.0) -> None:
    """Wait for the header count to read ``text`` (inventory loads in the background).

    Read from the button, not with should_see, which also matches tooltip text.
    """
    for _ in range(int(timeout / 0.05)):
        if toggle(user).text == text:
            return
        await asyncio.sleep(0.05)
    assert toggle(user).text == text


async def test_side_panel_is_collapsed_by_default(inventory_user):
    await inventory_user.open("/")
    await count_reads(inventory_user, "2 systems")

    assert side_panel(inventory_user).value is False


async def test_the_default_relevance_counts_both_dialects(default_editor, inventory_user):
    # Issue 57: the default runs as client and session relevance, so the
    # header counts the BigFix server as well as the inventory.
    await inventory_user.open("/")

    await count_reads(inventory_user, "2 systems + BigFix server")
    assert side_panel(inventory_user).value is False


async def test_toggle_opens_and_closes_the_side_panel(inventory_user):
    await inventory_user.open("/")
    await count_reads(inventory_user, "2 systems")

    inventory_user.find(marker="targets-toggle").click()
    assert side_panel(inventory_user).value is True

    inventory_user.find(marker="targets-toggle").click()
    assert side_panel(inventory_user).value is False


async def test_header_shows_the_logo_before_the_title(user):
    await user.open("/")

    [logo] = user.find(marker="header-logo").elements
    assert logo.props["src"]
    # Decorative: the title right after it says the same, so screen readers skip it.
    assert logo.props["alt"] == ""
    siblings = list(logo.parent_slot.children)
    title = next(e for e in siblings if getattr(e, "text", None) == app_module.TITLE)
    assert siblings.index(logo) < siblings.index(title)


async def test_header_shows_how_many_systems_will_be_targeted(inventory_user):
    await inventory_user.open("/")

    await count_reads(inventory_user, "2 systems")
    assert toggle(inventory_user).props["icon"] == "dns"
    assert "2 inventory" in hidden_element(inventory_user, "targets-tooltip").text


async def test_open_panel_shows_the_same_count(inventory_user):
    await inventory_user.open("/")
    await count_reads(inventory_user, "2 systems")

    text = hidden_element(inventory_user, "target-count").text
    assert "2 systems" in text
    assert "2 inventory" in text


async def test_target_count_updates_when_a_target_is_ticked(inventory_user):
    await inventory_user.open("/")
    await count_reads(inventory_user, "2 systems")

    inventory_user.find(marker="target-local").click()

    await count_reads(inventory_user, "3 systems")


def fake_arches(calls: list[str] | None = None, *, fail: bool = False):
    """A resolve_container_arches that, like the real one, asks only about unknown images."""

    async def resolve(form, *, known=None, only=None, **kwargs):
        if fail:
            raise RuntimeError("engine went away")
        known = known or {}
        images = [i.strip() for i in form.container_images.split(",") if i.strip()]
        if only is not None:
            images = [i for i in images if i in only]
        if calls is not None:
            calls.extend(i for i in images if i not in known)
        return {image: list(known.get(image, ["x86_64", "arm64"])) for image in images}

    return resolve


async def after_arch_lookup() -> None:
    await asyncio.sleep(app_module.ARCH_LOOKUP_DEBOUNCE_S + 0.2)


async def test_target_count_with_auto_arch_is_looked_up_in_the_background(user, monkeypatch):
    monkeypatch.setattr(app_module, "resolve_container_arches", fake_arches())
    await user.open("/")
    await count_reads(user, "0 systems")

    user.find(marker="target-container").click()

    await count_reads(user, "≥ 1 system")
    await after_arch_lookup()
    await count_reads(user, "2 systems")


async def test_arch_lookup_runs_once_per_image(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "resolve_container_arches", fake_arches(calls))
    await user.open("/")
    user.find(marker="target-container").click()
    await after_arch_lookup()

    user.find(marker="target-local").click()
    user.find(marker="target-local").click()
    await after_arch_lookup()
    assert calls == ["debian:11"]

    button(user, "container-images").set_value("ubuntu:24.04")
    await after_arch_lookup()

    assert calls == ["debian:11", "ubuntu:24.04"]
    await count_reads(user, "2 systems")


async def test_arch_lookup_failure_keeps_the_lower_bound(user, monkeypatch):
    monkeypatch.setattr(app_module, "resolve_container_arches", fake_arches(fail=True))
    await user.open("/")

    user.find(marker="target-container").click()
    await after_arch_lookup()

    await count_reads(user, "≥ 1 system")


async def test_evaluate_fills_the_arch_cache(user, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module, "resolve_container_arches", fake_arches(calls))
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("a"), result("b")))
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-container").click()

    user.find(marker="evaluate").click()  # before the background lookup's debounce
    await user.should_see("2 / 2")
    await after_arch_lookup()

    assert calls == ["debian:11"]
    await count_reads(user, "2 systems")


async def test_target_count_while_discovering_says_so(monkeypatch, tmp_path):
    release = threading.Event()
    written = tmp_path / "remote_clients.toml"

    def slow_discovery():
        release.wait(5)
        return written

    monkeypatch.setattr(app_module, "_inventory_path", None)
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: None)
    monkeypatch.setattr(app_module, "find_or_discover_inventory", slow_discovery)
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: InventoryLoad(path=path, targets=list(TWO_HOSTS), error=None),
    )

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        try:
            await count_reads(user, "finding inventory …")
        finally:
            release.set()
        await count_reads(user, "2 systems")
        assert side_panel(user).value is False


async def test_panel_opens_itself_when_there_is_nothing_to_target(user):
    await user.open("/")

    await count_reads(user, "0 systems")
    assert side_panel(user).value is True
    assert toggle(user).props["icon"] == "warning"
    assert "Pick at least one target." in hidden_element(user, "target-count").text


async def test_with_nothing_configured_the_default_opens_the_panel(
    default_editor, user, monkeypatch
):
    # Issue 57: no client target and no BigFix server is nothing to run, in
    # both dialects as in one. The panel is where to fix it.
    monkeypatch.setattr(app_module, "session_config_problem", lambda *a, **k: NO_SESSION_CONFIG)
    await user.open("/")

    await count_reads(user, "0 systems")
    assert side_panel(user).value is True
    assert toggle(user).props["icon"] == "warning"
    assert "No BigFix server is configured" in hidden_element(user, "target-count").text


async def test_panel_opens_itself_after_an_inventory_error(no_inventory, monkeypatch, tmp_path):
    bad = tmp_path / "remote_clients.toml"
    bad.write_text("= nope", encoding="utf-8")
    monkeypatch.setattr(app_module, "find_inventory_path", lambda: bad)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory-error")
        await count_reads(user, "0 systems")
        assert side_panel(user).value is True


async def test_evaluate_with_no_targets_opens_the_panel(user):
    await user.open("/")
    await count_reads(user, "0 systems")
    user.find(marker="targets-toggle").click()
    assert side_panel(user).value is False

    user.find(marker="evaluate").click()

    await notified(user, "Pick at least one target")
    assert side_panel(user).value is True


async def test_session_only_count_says_bigfix_server(user):
    await user.open("/")

    await set_text(user, "number of bes computers")

    await count_reads(user, "BigFix server")
    assert toggle(user).props["icon"] == "dns"


async def test_main_column_is_full_width(user):
    await user.open("/")

    results_section = hidden_element(user, "results-section")
    assert "w-full" in results_section.parent_slot.parent.classes
    assert not [e for e in user.client.elements.values() if "w-2/3" in e.classes]


# --- inventory table (issue 8) --------------------------------------------------------------


async def inventory_page(monkeypatch, tmp_path, targets):
    monkeypatch.setattr(app_module, "_inventory_path", tmp_path / "remote_clients.toml")
    monkeypatch.setattr(
        app_module,
        "load_inventory_targets",
        lambda path: InventoryLoad(path=path, targets=list(targets), error=None),
    )


async def test_inventory_table_shows_kind_platform_and_qna(monkeypatch, tmp_path):
    await inventory_page(
        monkeypatch,
        tmp_path,
        [
            Target(kind="container", name="deb", image="debian:11", qna_version=["1.0", "2.0"]),
            Target(kind="ssh", name="lab-box"),
        ],
    )

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")

        deb, box = inventory_table(user).rows
        assert (deb["kind"], deb["platform"], deb["qna"]) == ("container", "debian", "1.0, 2.0")
        assert (box["label"], box["platform"], box["qna"]) == ("lab-box", "?", "")


async def test_deselected_inventory_host_is_not_evaluated(inventory_user, monkeypatch):
    seen: dict = {}

    async def fake_stream(text, targets, opts, **upstream):
        seen["targets"] = targets
        yield ClientRelevanceResult(host="lab-a", transport="ssh", client_relevance=text)

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    await inventory_user.open("/")
    await inventory_user.should_see(marker="inventory")
    await set_text(inventory_user, "name of operating system")

    await deselect(inventory_user, 1)
    inventory_user.find(marker="evaluate").click()

    await inventory_user.should_see("1 / 1")
    assert seen["targets"] == [TWO_HOSTS[0]]


async def test_inventory_selection_updates_the_count_and_caption(inventory_user):
    await inventory_user.open("/")
    await inventory_user.should_see(marker="inventory")
    assert hidden_element(inventory_user, "inventory-count").text == "2 of 2 selected"

    await deselect(inventory_user, 1)

    assert hidden_element(inventory_user, "inventory-count").text == "1 of 2 selected"
    await count_reads(inventory_user, "1 system")


async def test_inventory_filter_only_with_many_hosts(inventory_user):
    await inventory_user.open("/")
    await inventory_user.should_see(marker="inventory")

    assert not [
        e for e in inventory_user.client.elements.values() if "inventory-filter" in e._markers
    ]


async def test_inventory_filter_with_many_hosts_filters_the_table(monkeypatch, tmp_path):
    hosts = [Target(kind="ssh", name=f"lab-{i}") for i in range(9)]
    await inventory_page(monkeypatch, tmp_path, hosts)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory-filter")

        user.find(marker="inventory-filter").type("lab-3")
        await asyncio.sleep(0.05)

        assert inventory_table(user).props["filter"] == "lab-3"


# --- PR #12 review ----------------------------------------------------------------------------


class RecordingImages:
    """A container engine for the real resolve_container_arches: records what it's asked."""

    def __init__(self, published: dict[str, set[str]]) -> None:
        self.published = published
        self.asked: list[str] = []

    def local_tags(self):
        return []

    def platforms(self, image):
        self.asked.append(image)
        return self.published.get(image)


def fake_engine(monkeypatch) -> RecordingImages:
    images = RecordingImages({"debian:11": {"x86_64", "arm64"}, "ubuntu:24.04": {"arm64"}})
    monkeypatch.setattr(evaluation, "default_image_source", lambda: images)
    return images


async def test_refreshes_do_not_restart_an_arch_lookup_in_flight(user, monkeypatch):
    gate = asyncio.Event()
    calls: list[str] = []

    async def slow_registry(form, **kwargs):
        calls.append(form.container_images)
        await gate.wait()
        return {"debian:11": ["x86_64", "arm64"]}

    monkeypatch.setattr(app_module, "resolve_container_arches", slow_registry)
    await user.open("/")
    user.find(marker="target-container").click()
    await after_arch_lookup()
    assert calls == ["debian:11"]  # started, waiting on the registry

    # Typing and ticking refresh the count; none of that may restart the lookup.
    for _ in range(3):
        user.find(marker="target-local").click()
        await asyncio.sleep(0.1)
    await set_text(user, "name of operating system")
    await after_arch_lookup()
    gate.set()
    await asyncio.sleep(0.1)

    assert calls == ["debian:11"]
    await count_reads(user, "3 systems")


async def test_arch_lookup_asks_only_for_added_images(user, monkeypatch):
    images = fake_engine(monkeypatch)
    await user.open("/")
    user.find(marker="target-container").click()
    await after_arch_lookup()
    await count_reads(user, "2 systems")

    button(user, "container-images").set_value("debian:11, ubuntu:24.04")
    await after_arch_lookup()

    assert images.asked == ["debian:11", "ubuntu:24.04"]
    await count_reads(user, "3 systems")


async def test_evaluate_reuses_the_arches_the_count_looked_up(user, monkeypatch):
    images = fake_engine(monkeypatch)
    monkeypatch.setattr(app_module, "stream_results", stream_of(result("a"), result("b")))
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-container").click()
    await after_arch_lookup()
    await count_reads(user, "2 systems")

    user.find(marker="evaluate").click()
    await user.should_see("2 / 2")

    assert images.asked == ["debian:11"]


async def test_arch_lookup_failure_is_shown_and_not_retried_on_every_change(user, monkeypatch):
    calls: list[int] = []

    async def broken(form, **kwargs):
        calls.append(1)
        raise RuntimeError("engine went away")

    monkeypatch.setattr(app_module, "resolve_container_arches", broken)
    await user.open("/")
    user.find(marker="target-container").click()
    await after_arch_lookup()

    user.find(marker="target-local").click()
    user.find(marker="target-local").click()
    await after_arch_lookup()

    assert calls == [1]
    await user.should_see("engine went away")  # in the activity log
    await count_reads(user, "≥ 1 system")


async def test_answer_summary_is_rebuilt_only_when_it_changes(user, monkeypatch):
    calls: list[int] = []
    real = AnswerTally.rows

    def counting(self, limit=app_module.TALLY_LIMIT):
        calls.append(1)
        return real(self, limit)

    monkeypatch.setattr(AnswerTally, "rows", counting)
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    calls.clear()

    await search(user, "debian")
    await clear_search(user)
    [row] = [r for r in results_table(user).rows if r["host"] == "rh"]
    user.find(marker="results").trigger("update:expanded", [row["id"]])
    assert calls == []

    await pick(user, "Linux Debian 11")  # the picked row's highlight changes
    assert len(calls) == 1


# --- certificates, passwords and Fast Query (issue 41 §3) --------------------------------


def a_cert(host_port="bf.example:52311"):
    from bigfix_remote_session_relevance import CertInfo

    return CertInfo(host_port=host_port, sha256="ab" * 32, pem="PEM")


def asking_session(decisions: list[bool]):
    """A stream_session that asks the trust callback, as the library does on first use."""

    async def stream_session(text, opts, **upstream):
        trusted = await evaluation.ask_trust(a_cert())
        decisions.append(trusted)
        if trusted:
            yield SessionEvaluation(text, SERVER, answers=("1",), connection="prod")
        else:
            yield SessionEvaluation(
                text, SERVER, error="certificate refused", error_kind="tls", connection="prod"
            )

    return stream_session


async def clicked(user, marker: str, timeout: float = 2.0) -> None:
    """Click ``marker`` once it appears (a dialog opens from a task)."""
    for _ in range(int(timeout / 0.05)):
        found = [e for e in user.client.elements.values() if marker in e._markers]
        if found and found[0].visible:
            user.find(marker=marker).click()
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{marker} never appeared")


async def test_a_first_use_certificate_asks_with_its_fingerprint(user, monkeypatch):
    decisions: list[bool] = []
    monkeypatch.setattr(app_module, "stream_session", asking_session(decisions))
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await clicked(user, "trust-yes")
    await user.should_see("1 / 1")
    assert decisions == [True]
    await user.should_see("bf.example:52311")
    [row] = results_table(user).rows
    assert row["ok"] is True


async def test_a_refused_certificate_is_not_trusted(user, monkeypatch):
    decisions: list[bool] = []
    monkeypatch.setattr(app_module, "stream_session", asking_session(decisions))
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await clicked(user, "trust-no")
    await user.should_see("1 / 1")
    assert decisions == [False]


async def test_the_trust_dialog_shows_the_sha256_fingerprint(user, monkeypatch):
    decisions: list[bool] = []
    monkeypatch.setattr(app_module, "stream_session", asking_session(decisions))
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    for _ in range(40):
        if any("trust-fingerprint" in e._markers for e in user.client.elements.values()):
            break
        await asyncio.sleep(0.05)
    [label] = [e for e in user.client.elements.values() if "trust-fingerprint" in e._markers]
    assert a_cert().fingerprint in label.text
    user.find(marker="trust-no").click()
    await user.should_see("1 / 1")


async def test_a_changed_certificate_offers_to_forget_the_old_one(user, monkeypatch):
    forgot: list[str] = []
    monkeypatch.setattr(
        app_module,
        "stream_session",
        fake_session(
            [],
            "prod",
            answers=(),
            error="certificate for bf.example:52311 changed",
            error_kind="tls",
            error_code="pin_mismatch",
        ),
    )
    monkeypatch.setattr(
        app_module,
        "forget_changed_certificate",
        lambda name, *, error: forgot.append(name) or "bf.example:52311",
    )
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await clicked(user, "cert-forget")
    assert forgot == ["prod"]
    await notified(user, "bf.example:52311")


def no_password_session(calls: list[str]):
    return fake_session(
        calls,
        "prod",
        answers=(),
        error="no password available for 'api'",
        error_kind="authentication",
    )


async def test_a_missing_password_is_asked_for_and_kept(user, monkeypatch):
    calls: list[str] = []
    provided: list[tuple] = []
    monkeypatch.setattr(app_module, "stream_session", no_password_session(calls))
    monkeypatch.setattr(
        app_module,
        "password_request",
        lambda ev: evaluation.PasswordRequest("prod", "api", "bf.example", "keychain"),
    )
    monkeypatch.setattr(
        app_module,
        "provide_password",
        lambda name, password, *, save: provided.append((name, password, save)),
    )
    monkeypatch.setattr(app_module, "settle_password", lambda ev: None)
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    for _ in range(40):
        if any("password-input" in e._markers for e in user.client.elements.values()):
            break
        await asyncio.sleep(0.05)
    await user.should_see("Save in keychain")
    user.find(marker="password-input").type("s3cret")
    user.find(marker="password-sign-in").click()
    assert provided == [("prod", "s3cret", True)]
    # It runs again with the password, rather than wait for another click.
    for _ in range(40):
        if len(calls) == 2:
            break
        await asyncio.sleep(0.05)
    assert len(calls) == 2


async def test_a_saved_password_is_reported(user, monkeypatch):
    monkeypatch.setattr(app_module, "stream_session", fake_session([], "prod"))
    monkeypatch.setattr(app_module, "settle_password", lambda ev: "keychain")
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    await notified(user, "saved in keychain")


async def test_fast_query_targets_from_a_configured_connection(user, monkeypatch):
    streamed: list[tuple[list[Target], dict]] = []

    async def fake_stream(text, targets, opts, **upstream):
        streamed.append((targets, upstream))
        yield result("web", ["Linux"])

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    monkeypatch.setattr(app_module, "fastquery_connections", lambda: ["lab", "cloud"])
    context = object()
    monkeypatch.setattr(app_module, "fastquery_session", lambda: context)
    await user.open("/")
    await set_text(user, "name of operating system")

    user.find(marker="target-fastquery").click()
    # The first connection is picked for you; computers are yours to name.
    [picker] = user.find(marker="fastquery-connection").elements
    assert picker.value == "lab"
    assert list(picker.options) == ["lab", "cloud"]
    user.find(marker="fastquery-computers").type("12, 34")
    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    [(targets, upstream)] = streamed
    assert targets == [
        Target(kind="fastquery", name="lab", connection="lab", computer_ids=(12, 34))
    ]
    assert upstream == {"session": context}


async def test_fast_query_without_a_connection_says_how_to_add_one(user, monkeypatch):
    monkeypatch.setattr(app_module, "fastquery_connections", list)
    await user.open("/")

    user.find(marker="target-fastquery").click()

    await user.should_see("--setup")


async def test_runs_without_fast_query_pass_no_session_context(user, monkeypatch):
    streamed: list[dict] = []

    async def fake_stream(text, targets, opts, **upstream):
        streamed.append(upstream)
        yield result("local", ["a"])

    def refuse():
        raise AssertionError("no Fast Query target: no SessionContext needed")

    monkeypatch.setattr(app_module, "stream_results", fake_stream)
    monkeypatch.setattr(app_module, "fastquery_session", refuse)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()

    user.find(marker="evaluate").click()

    await user.should_see("1 / 1")
    assert streamed == [{}]


async def test_fast_query_rows_beyond_the_count_grow_the_total_not_eat_the_session_slots(
    user, monkeypatch
):
    gate = asyncio.Event()

    async def session(text, opts, **upstream):
        await gate.wait()
        yield SessionEvaluation(text, SERVER, answers=("1",), connection="prod")

    async def fast_query(text, targets, opts, **upstream):
        for host in ("a", "b", "c"):
            yield result(host, ["Linux"])

    monkeypatch.setattr(app_module, "stream_session", session)
    monkeypatch.setattr(app_module, "stream_results", fast_query)
    monkeypatch.setattr(app_module, "fastquery_connections", lambda: ["lab"])
    monkeypatch.setattr(app_module, "fastquery_session", object)
    await user.open("/")
    await set_text(user, "now")
    user.find(marker="target-fastquery").click()
    user.find(marker="fastquery-computers").type("1")

    user.find(marker="evaluate").click()

    # Three Fast Query rows of one counted, and the session row still to come.
    await user.should_see("3 / 4")
    gate.set()
    await user.should_see("4 / 4")


async def test_a_saas_password_is_kept_in_memory_with_no_save_box(user, monkeypatch):
    provided: list[tuple] = []
    monkeypatch.setattr(app_module, "stream_session", no_password_session([]))
    monkeypatch.setattr(
        app_module,
        "password_request",
        lambda ev: evaluation.PasswordRequest("prod", "e", "login.bigfix.com", None),
    )
    monkeypatch.setattr(
        app_module,
        "provide_password",
        lambda name, password, *, save: provided.append((name, password, save)),
    )
    await user.open("/")
    await set_text(user, "number of bes computers")

    user.find(marker="evaluate").click()

    for _ in range(40):
        if any("password-input" in e._markers for e in user.client.elements.values()):
            break
        await asyncio.sleep(0.05)
    await user.should_see("Kept in memory")
    assert not any("password-save" in e._markers for e in user.client.elements.values())
    user.find(marker="password-input").type("s3cret")
    user.find(marker="password-sign-in").click()
    assert provided == [("prod", "s3cret", False)]


# --- auto-targeting by OS (issue 51) ---------------------------------------------------------

WIN_HOST = Target(kind="ssh", name="win-box", platform="windows")
MAC_HOST = Target(kind="ssh", name="mac-box", platform="macos")
REGISTRY_TEXT = 'exists keys "HKLM\\Software" of registry'


def targeting_reason(user) -> str:
    return hidden_element(user, "targeting-reason").text


def recording_stream(seen: list[list[str]]):
    async def fake_stream(text, targets, opts, **upstream):
        seen.append([t.name for t in targets])
        for t in targets:
            yield ClientRelevanceResult(host=t.name, transport="ssh", client_relevance=text)

    return fake_stream


async def test_auto_targeting_skips_hosts_on_another_os(monkeypatch, tmp_path):
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST, MAC_HOST])
    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, REGISTRY_TEXT)

        [picker] = user.find(marker="targeting").elements
        assert picker.value == "auto"
        assert "windows only" in targeting_reason(user)
        assert "skipping 1 of 2" in targeting_reason(user)
        await count_reads(user, "1 system")

        user.find(marker="evaluate").click()
        await user.should_see("1 / 1")
        assert seen == [["win-box"]]


async def test_targeting_all_runs_every_selected_host(monkeypatch, tmp_path):
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST, MAC_HOST])
    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, REGISTRY_TEXT)
        [picker] = user.find(marker="targeting").elements

        picker.set_value("all")

        assert "set to all selected" in targeting_reason(user)
        await count_reads(user, "2 systems")
        user.find(marker="evaluate").click()
        await user.should_see("2 / 2")
        assert seen == [["win-box", "mac-box"]]


async def test_auto_targeting_follows_the_text_at_the_click(monkeypatch, tmp_path):
    # Typed then clicked within the debounce: the run uses the text as it is now.
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST, MAC_HOST])
    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, "name of operating system")
        await count_reads(user, "2 systems")

        editor(user).set_value(REGISTRY_TEXT)
        user.find(marker="evaluate").click()

        await user.should_see("1 / 1")
        assert seen == [["win-box"]]


async def test_auto_targeting_runs_all_when_none_fit_and_says_so(monkeypatch, tmp_path):
    await inventory_page(monkeypatch, tmp_path, [MAC_HOST])
    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, REGISTRY_TEXT)

        assert "running it anyway" in targeting_reason(user)
        user.find(marker="evaluate").click()

        await notified(user, "no selected target is windows")
        await user.should_see("1 / 1")
        assert seen == [["mac-box"]]


async def test_targeting_is_off_for_session_only(user):
    await user.open("/")
    [picker] = user.find(marker="targeting").elements

    await set_text(user, "names of bes computers")

    assert targeting_reason(user) == ""
    assert not picker.enabled
    await set_text(user, "name of operating system")
    assert picker.enabled


async def test_targeting_reason_is_empty_until_there_is_text(monkeypatch, tmp_path):
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST, MAC_HOST])

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await count_reads(user, "2 systems")

        assert targeting_reason(user) == ""


async def test_targets_picker_shares_the_dialect_row(user):
    await user.open("/")

    [row] = user.find(marker="pickers").elements

    assert {"dialect", "targeting"} <= {m for e in row.descendants() for m in e._markers}


def count_systems(user) -> int:
    """The header count's client systems: ``"3 systems + BigFix server"`` is 3."""
    return int(toggle(user).text.split()[0])


async def test_a_skipped_container_is_not_looked_up(monkeypatch, tmp_path):
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST])
    calls: list[str] = []
    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "resolve_container_arches", fake_arches(calls))
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, REGISTRY_TEXT)
        user.find(marker="target-container").click()  # debian:11, auto arch
        await user.should_see("skipping 1 of 2")

        await after_arch_lookup()
        await count_reads(user, "1 system")
        user.find(marker="evaluate").click()
        await user.should_see("1 / 1")

        assert seen == [["win-box"]]
        assert calls == []


async def test_the_count_matches_the_run_across_sources(monkeypatch, tmp_path):
    # Local (macOS here, unknown on Linux), a debian container, Fast Query
    # (unknown) and two inventory hosts: whatever is skipped, count == run.
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST, MAC_HOST])
    seen: list[list[str]] = []
    monkeypatch.setattr(app_module, "resolve_container_arches", fake_arches())
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))
    monkeypatch.setattr(app_module, "fastquery_connections", lambda: ["lab"])
    monkeypatch.setattr(app_module, "fastquery_session", object)

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, REGISTRY_TEXT)
        user.find(marker="target-local").click()
        user.find(marker="target-container").click()
        user.find(marker="target-fastquery").click()
        user.find(marker="fastquery-computers").type("1")
        await after_arch_lookup()
        counted = count_systems(user)

        user.find(marker="evaluate").click()
        await user.should_see(f"{counted} / {counted}")

        [ran] = seen
        assert len(ran) == counted
        assert "win-box" in ran
        assert "lab" in ran
        assert "mac-box" not in ran
        assert not any(name.startswith("debian") for name in ran)
        await user.should_see("auto-targeting: windows only; skipping")  # the activity log


async def test_both_dialects_count_and_run_the_narrowed_targets(monkeypatch, tmp_path):
    await inventory_page(monkeypatch, tmp_path, [WIN_HOST, MAC_HOST])
    seen: list[list[str]] = []
    calls: list[str] = []
    monkeypatch.setattr(app_module, "stream_results", recording_stream(seen))
    monkeypatch.setattr(app_module, "stream_session", fake_session(calls))
    text = 'exists keys "x" of registry and exists bes computers'

    async with user_simulation(root=app_module.root) as user:
        await user.open("/")
        await user.should_see(marker="inventory")
        await set_text(user, text)

        await count_reads(user, "1 system + BigFix server")
        user.find(marker="evaluate").click()
        await user.should_see("2 / 2")

        assert seen == [["win-box"]]
        assert calls == [text]


# --- hints on badges (issue 53) ------------------------------------------------------------
# Every badge without a click action of its own shows its hint in a tooltip on
# hover and in a popup on click, for touch screens where hover doesn't work.
# Asserted on the elements: should_see would also match the tooltip's text.


def hint_parts(element) -> tuple[ui.tooltip, ui.menu]:
    [tooltip] = [e for e in element.descendants() if isinstance(e, ui.tooltip)]
    [menu] = [e for e in element.descendants() if isinstance(e, ui.menu)]
    return tooltip, menu


def popup_text(menu: ui.menu) -> str:
    return " ".join(e.text for e in menu.descendants() if isinstance(e, ui.label))


async def assert_hinted(user, marker: str, hint: str) -> None:
    """The element marked ``marker`` has ``hint`` as its tooltip, and a click
    shows it in a popup."""
    element = min(user.find(marker=marker).elements, key=lambda e: e.id)  # what click() picks
    tooltip, menu = hint_parts(element)
    assert tooltip.text == hint
    assert popup_text(menu) == hint
    assert menu.value is False

    user.find(marker=marker).click()
    await asyncio.sleep(0.05)

    assert menu.value is True


async def test_each_analysis_badge_shows_its_hint_on_hover_and_click(user):
    text = 'exists key "HKLM\\x" of registry and exists wmi select "x"'
    await user.open("/")
    await set_text(user, text)

    badges = analysis.analysis_badges(analysis.summarize(text))
    assert {b.key for b in badges} >= {"dialect", "type", "type-error", "costly"}
    for badge in badges:
        await user.should_see(marker=f"badge-{badge.key}")
        assert badge.label in {e.text for e in user.find(marker=f"badge-{badge.key}").elements}
        await assert_hinted(user, f"badge-{badge.key}", badge.hint)


async def test_breakdown_outcome_badge_shows_its_hint_on_click(user, monkeypatch):
    async def fake_breakdown(view, target, opts, **upstream) -> list[LevelResult]:
        return [
            LevelResult(level, ProbeView(level.probe, "count", 1, 1, 0), None, False)
            for level in view.levels
        ]

    monkeypatch.setattr(app_module, "run_breakdown", fake_breakdown)
    await user.open("/")
    await set_text(user, "name of operating system")
    user.find(marker="target-local").click()
    user.find(marker="breakdown").click()
    await user.should_see(marker="breakdown-outcome")

    await assert_hinted(user, "breakdown-outcome", app_module._OUTCOME_HINTS["count"])


async def test_pick_chip_shows_its_hint_on_click(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")
    await user.should_see(marker="results-pick")

    await assert_hinted(user, "results-pick", app_module.PICK_HINT)


def test_session_badge_in_the_results_slot_has_a_hint_and_opens_it_on_click():
    """The slot runs only in a browser: pin its text (checked in a real run)."""
    slot = app_module._RESULTS_BODY_SLOT
    badge = slot[slot.index("<q-badge") : slot.index("</q-badge>")]

    assert f"<q-tooltip>{app_module.SESSION_HINT}</q-tooltip>" in badge
    assert "<q-menu" in badge and app_module.SESSION_HINT in badge.split("<q-menu")[1]
    assert "cursor-pointer" in badge


def test_a_hint_popup_hides_the_tooltip_it_would_sit_under():
    """CSS, so it covers the Vue-slot badges too (checked in a real run)."""
    assert "body:has(.q-menu .bfrd-hint) .q-tooltip { display: none; }" in app_module._CSS


async def test_a_second_click_on_a_badge_closes_its_popup(user):
    await user.open("/")
    await set_text(user, "name of operating system")
    [chip] = user.find(marker="badge-dialect").elements
    _tooltip, menu = hint_parts(chip)

    user.find(marker="badge-dialect").click()
    await asyncio.sleep(0.05)
    assert menu.value is True
    user.find(marker="badge-dialect").click()
    await asyncio.sleep(0.05)

    assert menu.value is False


async def test_removing_the_pick_does_not_open_the_chips_popup(user, monkeypatch):
    await evaluated_summary_fleet(user, monkeypatch, *PICK_FLEET)
    await pick(user, "Linux Debian 11")
    _tooltip, menu = hint_parts(pick_chip(user))

    pick_chip(user).set_value(False)  # what its ✕ does
    await asyncio.sleep(0.05)

    assert menu.value is False
    assert not pick_chip(user).visible
