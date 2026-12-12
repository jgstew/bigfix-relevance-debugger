"""Evaluation glue: target form -> Targets, streamed results, session relevance, breakdown.

Async, but free of NiceGUI so it can be tested without a browser. Every
upstream keyword (``transport_factory``, ``resolver``, ``compat_memory``, ...)
passes straight through ``**upstream``, which is how the tests run the real
orchestrator against fakes.
"""

from __future__ import annotations

import asyncio
import csv
import dataclasses
import functools
import heapq
import io
import logging
import re
from collections import OrderedDict
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from bigfix_relevance_analyzer import summarize_count_results
from bigfix_remote_client_relevance import (
    SUPPORTED_ARCHS,
    ClientRelevanceResult,
    InventoryError,
    SessionContext,
    Target,
    count_work,
    evaluate_client_relevance_stream,
    evaluate_many_stream,
    load_inventory,
    published_arches,
    target_platform,
)
from bigfix_remote_client_relevance.bootstrap.targets import host_arch, normalize_arch
from bigfix_remote_client_relevance.discovery import ImageSource, default_image_source
from bigfix_remote_client_relevance.inventory import EmptyInventoryError
from bigfix_remote_client_relevance.render import display_host
from bigfix_remote_session_relevance import (
    AsyncSessionRelevanceClient,
    CertInfo,
    Config,
    ConfigError,
    SaasSessionPool,
    SecretStore,
    SessionRelevanceResult,
    TrustStore,
)

from bigfix_relevance_debugger.analysis import AnalysisView, LevelView
from bigfix_relevance_debugger.connections import (
    FASTQUERY_BACKENDS,
    AppConnections,
    ConnectionsError,
    ConnectionSource,
    LibraryConfig,
    SystemPasswords,
    SystemSecrets,
)

logger = logging.getLogger(__name__)

DEFAULT_CONTAINER_IMAGE = "debian:11"
# One list for the arch picker and the "auto" lookup, so they can't drift.
ARCHES = SUPPORTED_ARCHS
AUTO_ARCH = "auto"
"""Every arch the image's registry manifest publishes (this machine's if unknown)."""


# --- targets ---------------------------------------------------------------------


class TargetFormError(ValueError):
    """The target picker describes nothing runnable; the message is user-facing."""


class NoTargetsError(TargetFormError):
    """Nothing is selected at all, as opposed to a selected target with a bad field.

    A run that has session relevance to do goes ahead without client targets
    on this one; a bad field is still a mistake to fix.
    """


@dataclass
class TargetForm:
    """What the target picker holds. Mutable: the UI binds widgets to it."""

    local: bool = False

    container: bool = False
    container_images: str = DEFAULT_CONTAINER_IMAGE
    """Comma-separated, so one run can compare several images."""
    container_arches: list[str] = field(default_factory=lambda: [AUTO_ARCH])
    rebuild_image: bool = False

    ssh: bool = False
    ssh_host: str = ""
    """A host name or an alias from ``~/.ssh/config`` (which is also where a
    key or port goes: the library's default transport factory doesn't pass
    those through from a Target)."""
    ssh_user: str = ""
    ssh_become: bool = False
    ssh_verify_host_key: bool = True

    inventory_selected: list[int] | None = field(default_factory=list)
    """Indexes into the loaded inventory's targets. None when the picker is cleared."""

    fastquery: bool = False
    fastquery_connection: str | None = None
    """A REST or BigFix SaaS connection by name (:func:`fastquery_connections`)."""
    fastquery_computers: str = ""
    """BigFix computer ids, comma-separated."""
    fastquery_query: str = ""
    """Session relevance selecting computers, merged with the ids."""


def _images(form: TargetForm) -> list[str]:
    return [i.strip() for i in form.container_images.split(",") if i.strip()]


def _computer_ids(text: str) -> tuple[int, ...]:
    ids = []
    for part in text.replace(",", " ").split():
        if not part.isdecimal():
            raise TargetFormError(f"Fast Query computer ids are whole numbers, not {part!r}.")
        ids.append(int(part))
    return tuple(ids)


def build_targets(
    form: TargetForm,
    inventory: Sequence[Target] = (),
    image_arches: Mapping[str, Sequence[str]] | None = None,
) -> list[Target]:
    """Turn the picker into Targets, the way the library CLI builds them.

    ``image_arches`` is what :func:`resolve_container_arches` found for the
    ``auto`` arch; an image missing from it runs as this machine's arch.
    """
    targets: list[Target] = []

    if form.local:
        # become stays None: default_transport_factory resolves it, with the
        # macOS-needs-root rule the CLI relies on too.
        targets.append(Target(kind="local", name="local"))

    if form.container:
        images = _images(form)
        if not images:
            raise TargetFormError("Container target needs an image, e.g. debian:11.")
        if not form.container_arches:
            raise TargetFormError("Container target needs at least one arch.")
        for image in images:
            arches: list[str] = []
            for choice in form.container_arches:
                if choice == AUTO_ARCH:
                    arches.extend((image_arches or {}).get(image) or [host_arch()])
                else:
                    arches.append(choice)
            arches = list(dict.fromkeys(arches))
            targets.extend(
                Target(
                    kind="container",
                    name=f"{image}@{arch}" if len(arches) > 1 else image,
                    image=image,
                    arch=arch,
                    rebuild_image=form.rebuild_image,
                )
                for arch in arches
            )

    if form.ssh:
        host = form.ssh_host.strip()
        if not host:
            raise TargetFormError("SSH target needs a host (an ~/.ssh/config alias works).")
        targets.append(
            Target(
                kind="ssh",
                name=host,
                user=form.ssh_user.strip() or None,
                become=form.ssh_become,
                verify_host_key=form.ssh_verify_host_key,
            )
        )

    if form.fastquery:
        connection = (form.fastquery_connection or "").strip()
        if not connection:
            raise TargetFormError("Fast Query target needs a BigFix server connection.")
        ids = _computer_ids(form.fastquery_computers)
        query = form.fastquery_query.strip() or None
        if not ids and not query:
            raise TargetFormError("Fast Query target needs computer ids or a computer query.")
        targets.append(
            Target(
                kind="fastquery",
                name=connection,
                connection=connection,
                computer_ids=ids,
                computer_query=query,
            )
        )

    targets.extend(inventory[i] for i in inventory_indexes(form, inventory))

    if not targets:
        raise NoTargetsError("Pick at least one target.")
    return targets


def _ticked(form: TargetForm) -> bool:
    return form.local or form.container or form.ssh or form.fastquery


def inventory_indexes(form: TargetForm, inventory: Sequence[Target]) -> list[int]:
    """The inventory hosts a run uses: the picked ones, or all when nothing at all is picked.

    Picking nothing means the default, every configured host, not an empty
    run; ticking Local, Container or SSH alone runs just that.
    """
    if not form.inventory_selected and not _ticked(form):
        return list(range(len(inventory)))
    return [i for i in form.inventory_selected or [] if 0 <= i < len(inventory)]


def needs_discovery(
    form: TargetForm, inventory: Sequence[Target], *, discoverable: bool, session: bool = False
) -> bool:
    """Whether Evaluate runs auto-discovery first: client-only relevance, nothing
    picked and no host configured.

    ``discoverable``: the inventory loaded with no hosts (or there is no
    file), and discovery hasn't already been tried on it. ``session``: the
    run evaluates session relevance too; then it runs on what is configured
    (the BigFix servers) rather than discover clients first.
    """
    return discoverable and not session and not inventory and not _ticked(form)


# --- choosing the breakdown target --------------------------------------------------

# Library platform key -> analyzer platform. The analyzer folds Raspberry Pi
# OS into debian and has no SUSE at all, so a SUSE target's fit is unknown.
_ANALYZER_PLATFORMS = {
    "macos": "macos",
    "windows": "windows",
    "debian": "debian",
    "raspbian": "debian",
    "ubuntu": "ubuntu",
    "rhel": "rhel",
}

# Tie-break among equally suitable targets: containers are the reliable path,
# the online evaluator sends the relevance to a third-party service.
_KIND_PREFERENCE = ("container", "ssh", "local", "fastquery", "online_evaluator")


def analyzer_platform(target: Target) -> str | None:
    """The target's platform in the analyzer's vocabulary; None when unknown."""
    platform = target_platform(target)
    return _ANALYZER_PLATFORMS.get(platform) if platform is not None else None


EVERY_ANALYZER_PLATFORM = frozenset(_ANALYZER_PLATFORMS.values())
"""Every client platform the analyzer and the library both know."""


# --- auto-targeting by OS -------------------------------------------------------------

TARGETING_AUTO = "auto"
TARGETING_ALL = "all"
TARGETING_MODES = {TARGETING_AUTO: "Auto", TARGETING_ALL: "All selected"}
"""The targets picker: auto narrows to the OSes the relevance runs on; all doesn't."""


@dataclass(frozen=True)
class AutoTargets:
    """Which of the selected client targets a run uses, and why."""

    kept: tuple[int, ...]
    """Indexes into the targets given, in order."""
    skipped: tuple[Target, ...]
    reason: str
    """User-facing, e.g. ``"windows only; skipping 2 of 3 (macos, rhel)"``."""
    fallback: bool = False
    """Auto would have skipped every target, so all of them run."""


def _os_names(platforms: Iterable[str]) -> str:
    return " / ".join(sorted(set(platforms)))


def auto_target(
    targets: Sequence[Target], platforms: Sequence[str], mode: str = TARGETING_AUTO
) -> AutoTargets:
    """Narrow ``targets`` to the OSes the analyzer says the relevance runs on.

    ``platforms`` is :attr:`AnalysisView.platforms`. Only a target whose OS is
    known and not among them is skipped: an unknown OS (an SSH host with no
    recorded platform, Fast Query, SUSE) is kept. No platforms at all (a
    parse error) is no signal, so nothing is skipped; and when every target
    would be, all of them run instead (``fallback``). ``mode`` is the picker:
    ``"all"`` keeps everything.
    """
    if mode not in TARGETING_MODES:
        raise ValueError(f"unknown targeting mode {mode!r}")
    every = tuple(range(len(targets)))
    if mode == TARGETING_ALL:
        return AutoTargets(every, (), "set to all selected")
    wanted = set(platforms)
    if not wanted:
        return AutoTargets(every, (), "can't tell which OS it runs on; running all selected")
    if wanted >= EVERY_ANALYZER_PLATFORM:
        return AutoTargets(every, (), "runs on every OS; running all selected")

    def fits(target: Target) -> bool:
        platform = analyzer_platform(target)
        return platform is None or platform in wanted

    kept = tuple(i for i in every if fits(targets[i]))
    names = _os_names(wanted)
    only = f"{names} only"
    if not kept:
        running = "it" if len(targets) == 1 else f"all {len(targets)}"
        return AutoTargets(
            every,
            (),
            f"{only}, and no selected target is {names}; running {running} anyway",
            fallback=True,
        )
    keep = set(kept)
    skipped = tuple(t for i, t in enumerate(targets) if i not in keep)
    if not skipped:
        return AutoTargets(kept, (), f"{only}; every selected target fits or its OS is unknown")
    # A skipped target's OS is always known: an unknown one is kept.
    oses = _os_names(cast(str, analyzer_platform(t)) for t in skipped)
    return AutoTargets(kept, skipped, f"{only}; skipping {len(skipped)} of {len(targets)} ({oses})")


def _native_container(target: Target, arch: str) -> bool:
    # An unset container arch runs as x86_64, the library's default.
    return target.kind == "container" and normalize_arch(target.arch or "x86_64") == arch


@dataclass(frozen=True)
class BreakdownChoice:
    target: Target
    reason: str
    """User-facing: why this target, e.g. which platform it matched."""


def choose_breakdown_target(analysis: AnalysisView, targets: Sequence[Target]) -> BreakdownChoice:
    """Pick the selected target a breakdown is most likely to be meaningful on.

    Ranked by platform fit with the expression (a known match, then unknown,
    then a known mismatch), then by kind (see ``_KIND_PREFERENCE``), then by
    selection order. Selecting a single target is how a user overrides this.
    """
    if not targets:
        raise NoTargetsError("Pick at least one target.")
    if len(targets) == 1:
        return BreakdownChoice(targets[0], "the only selected target")

    wanted = set(analysis.platforms)
    native_arch = host_arch()

    def rank(item: tuple[int, Target]) -> tuple[int, int, int, int]:
        index, target = item
        platform = analyzer_platform(target)
        fit = 1 if platform is None else (0 if platform in wanted else 2)
        kind = (
            _KIND_PREFERENCE.index(target.kind)
            if target.kind in _KIND_PREFERENCE
            else len(_KIND_PREFERENCE)
        )
        # A container in this machine's arch runs natively, not emulated.
        emulated = 0 if target.kind != "container" or _native_container(target, native_arch) else 1
        return fit, kind, emulated, index

    _, best = min(enumerate(targets), key=rank)
    platform = analyzer_platform(best)
    portable = wanted >= EVERY_ANALYZER_PLATFORM
    if platform is not None and platform in wanted:
        why = f"its platform ({platform}) supports this expression"
        if portable:
            why = f"a {best.kind} target; this expression runs on every platform"
    elif platform is None:
        why = (
            f"no selected target is known to be {' / '.join(sorted(wanted))}; "
            "this one's platform is unknown"
        )
    else:
        why = (
            f"no selected target matches {' / '.join(sorted(wanted)) or 'this expression'}; "
            "expect empty or error counts"
        )
    if _native_container(best, native_arch):
        why += f" (native {native_arch})"
    return BreakdownChoice(best, f"picked from {len(targets)} selected: {why}")


async def resolve_container_arches(
    form: TargetForm,
    *,
    images_factory: Callable[[], ImageSource | None] | None = None,
    known: Mapping[str, Sequence[str]] | None = None,
    only: Collection[str] | None = None,
) -> dict[str, list[str]]:
    """Look up the ``auto`` arch for each container image; {} when not needed.

    ``only`` limits it to those images, e.g. the ones auto-targeting keeps
    (:func:`running_images`).

    Asks the container engine (and through it the registry) in a worker
    thread, since both block, and only about images missing from ``known``
    (arches found earlier; an image's published arches rarely change). The
    default engine is looked up at call time, so the tests can refuse it.
    """
    if not form.container or AUTO_ARCH not in form.container_arches:
        return {}
    known = known or {}
    wanted = [image for image in _images(form) if only is None or image in only]
    missing = [image for image in wanted if image not in known]

    def lookup() -> dict[str, list[str]]:
        images = (images_factory or default_image_source)()
        return {image: published_arches(image, images) for image in missing}

    found = await asyncio.to_thread(lookup) if missing else {}
    return {image: list(known[image]) if image in known else found[image] for image in wanted}


def running_images(targets: Iterable[Target]) -> set[str]:
    """The container images among ``targets``, e.g. the ones a run keeps."""
    return {t.image for t in targets if t.kind == "container" and t.image}


@dataclass(frozen=True)
class InventoryLoad:
    path: Path | None
    targets: list[Target]
    error: str | None
    empty: bool = False
    """No file, or one that parsed fine with no hosts: auto-discovery may add
    to it. A broken file is never discovered into."""


def load_inventory_targets(path: Path | None) -> InventoryLoad:
    """Load an inventory for the picker. A bad file is reported, never raised."""
    if path is None:
        return InventoryLoad(path=None, targets=[], error=None, empty=True)
    try:
        return InventoryLoad(path=path, targets=load_inventory(path), error=None)
    except EmptyInventoryError as exc:
        return InventoryLoad(path=path, targets=[], error=str(exc), empty=True)
    except InventoryError as exc:
        return InventoryLoad(path=path, targets=[], error=str(exc))
    except Exception as exc:  # noqa: BLE001 - the picker must not take the page down
        logger.debug("inventory load failed: %r", exc)
        return InventoryLoad(path=path, targets=[], error=f"{type(exc).__name__}: {exc}")


def inventory_table_row(key: int, target: Target) -> Cells:
    """One row of the inventory picker: enough to tell hosts apart before ticking them."""
    version = target.qna_version
    platform = target_platform(target) or "?"
    return {
        "id": key,
        "label": target.label,
        "kind": target.kind,
        "platform": platform,
        "about": f"{target.kind} · {platform}",
        "qna": version if isinstance(version, str) else ", ".join(version or ()),
    }


# --- target preview -------------------------------------------------------------------

SESSION_TARGET = "BigFix server"
"""How the target count names a deployment session relevance runs on."""


def waits_for_inventory(form: TargetForm, *, pending: bool) -> bool:
    """Whether Evaluate waits for the inventory load before building targets.

    It does when hosts are selected, or while discovery is still going and
    nothing else is ticked (its hosts will be the default). A first-run
    Local/Container/SSH evaluation starts at once.
    """
    return bool(form.inventory_selected) or (pending and not _ticked(form))


@dataclass(frozen=True)
class TargetPreview:
    """What Evaluate would run on right now, for the target count."""

    systems: int | None
    """Client targets; None while Evaluate would wait for inventory discovery."""
    exact: bool = True
    """False while an ``auto``-arch image hasn't been looked up: it counts as one."""
    runs: int = 0
    """Results the run yields: a host listing several qna versions runs once per version."""
    sources: tuple[tuple[str, int], ...] = ()
    """Where the systems come from, e.g. ``(("inventory", 10), ("local", 1))``."""
    problem: str | None = None
    """Why nothing would run (the ``TargetFormError`` message)."""
    unresolved_images: tuple[str, ...] = ()
    session: bool = False
    """Session relevance runs on the BigFix servers too (or only, with no systems)."""
    session_servers: int = 1
    """Session results the run yields: one per configured deployment."""
    discovers: bool = False
    """No client target is configured, so Evaluate runs auto-discovery first."""
    skipped: int = 0
    """Selected client targets auto-targeting leaves out (:func:`auto_target`)."""
    targeting: str = ""
    """Why the client targets are what they are (:attr:`AutoTargets.reason`)."""
    targeting_fallback: bool = False
    """Auto-targeting would have skipped every target, so all of them run."""

    @property
    def session_text(self) -> str:
        """``"BigFix server"`` for one, ``"2 BigFix servers"`` for several."""
        if self.session_servers == 1:
            return SESSION_TARGET
        return _plural(self.session_servers, SESSION_TARGET)

    @property
    def text(self) -> str:
        """Short, for the header: ``"12 systems"``, ``"≥ 2 systems"``, ``"BigFix server"``."""
        if self.systems is None:
            text = "finding inventory …"
        elif self.discovers:
            text = "auto-discovery"
        elif self.session and self.systems == 0:
            return self.session_text
        else:
            bound = "" if self.exact else "≥ "
            text = f"{bound}{_plural(self.systems, 'system')}"
        return f"{text} + {self.session_text}" if self.session else text

    @property
    def detail(self) -> str:
        """Long, for the tooltip and the side panel: where they come from and caveats."""
        parts = []
        if self.problem:
            parts.append(self.problem)
        if self.systems is None:
            parts.append("waiting for inventory auto-discovery")
        if self.discovers:
            parts.append(
                "no client targets configured: Evaluate runs auto-discovery first "
                "and adds what it finds to the inventory"
            )
        if self.sources:
            parts.append(" · ".join(f"{n} {name}" for name, n in self.sources))
        if self.systems and self.runs != self.systems:
            parts.append(f"{self.runs} runs: some hosts list several qna versions")
        if self.unresolved_images:
            parts.append(f"arches of {', '.join(self.unresolved_images)} not looked up yet")
        if self.skipped or self.targeting_fallback:
            parts.append(f"auto-targeting: {self.targeting}")
        if self.session:
            on = "the " if self.session_servers == 1 else ""
            parts.append(f"session relevance on {on}{self.session_text}")
        return "; ".join(parts)


def preview_targets(
    form: TargetForm,
    inventory: Sequence[Target],
    image_arches: Mapping[str, Sequence[str]],
    *,
    qna_spec: str | None,
    inventory_pending: bool,
    client: bool = True,
    session: bool = False,
    session_servers: int = 1,
    session_problem: str | None = None,
    discoverable: bool = False,
    platforms: Sequence[str] = (),
    targeting: str = TARGETING_AUTO,
) -> TargetPreview:
    """What Evaluate would target right now, by its own rules.

    Builds the targets with ``build_targets``, so the count can't drift from
    the run. ``client=False`` (session relevance only) needs no targets; with
    ``session``, having none selected isn't a problem either (the run goes
    ahead as session only), but a selected target with a bad field still is.
    ``session_servers`` is ``expected_session_results()``, as progress uses.
    ``session_problem`` is :func:`session_config_problem`: with no BigFix
    server, session relevance would only yield the ``config`` row, so having
    no client target is the problem it is for client relevance alone (and
    discovery runs as it would for client relevance).
    ``discoverable`` is as for :func:`needs_discovery`. ``platforms`` and
    ``targeting`` narrow the targets as :func:`auto_target`, as the run does.
    """
    if not client:
        return TargetPreview(systems=0, session=session, session_servers=session_servers)
    if inventory_pending and waits_for_inventory(form, pending=True):
        return TargetPreview(systems=None, session=session, session_servers=session_servers)
    try:
        targets = build_targets(form, inventory, image_arches)
    except NoTargetsError as exc:
        serves = session and session_problem is None
        if needs_discovery(form, inventory, discoverable=discoverable, session=serves):
            # No "+ BigFix server" when there is none to run on.
            return TargetPreview(
                systems=0, discovers=True, session=serves, session_servers=session_servers
            )
        if serves:
            return TargetPreview(systems=0, session=True, session_servers=session_servers)
        if session:
            return TargetPreview(systems=0, problem=f"{exc} {session_problem}")
        return TargetPreview(systems=0, problem=str(exc))
    except TargetFormError as exc:
        return TargetPreview(
            systems=0, problem=str(exc), session=session, session_servers=session_servers
        )

    auto = auto_target(targets, platforms, targeting)
    unresolved: tuple[str, ...] = ()
    if form.container and AUTO_ARCH in form.container_arches:
        # Skipping goes by the image's OS, so a skipped image's arch doesn't matter.
        running = running_images([targets[i] for i in auto.kept])
        unresolved = tuple(i for i in _images(form) if i not in image_arches and i in running)
    # build_targets puts the inventory hosts last.
    first_inventory = len(targets) - len(inventory_indexes(form, inventory))
    from_inventory = sum(1 for i in auto.kept if i >= first_inventory)
    explicit = [targets[i] for i in auto.kept if i < first_inventory]
    sources = [("inventory", from_inventory)] + [
        (kind, sum(1 for t in explicit if t.kind == kind))
        for kind in ("local", "container", "ssh", "fastquery")
    ]
    kept = [targets[i] for i in auto.kept]
    return TargetPreview(
        systems=len(kept),
        exact=not unresolved,
        runs=count_work(kept, qna_spec),
        sources=tuple((name, n) for name, n in sources if n),
        unresolved_images=unresolved,
        session=session,
        session_servers=session_servers,
        skipped=len(auto.skipped),
        targeting=auto.reason,
        targeting_fallback=auto.fallback,
    )


# --- options -----------------------------------------------------------------------


@dataclass(frozen=True)
class EvalOptions:
    qna_version: str = ""
    """Free text; blank means latest."""
    timeout_s: float = 30.0
    max_parallel: int = 8

    def __post_init__(self) -> None:
        if not self.timeout_s > 0:
            raise ValueError("timeout must be greater than 0 seconds")
        if self.max_parallel < 1:
            raise ValueError("max parallel must be at least 1")

    @property
    def qna_spec(self) -> str | None:
        return self.qna_version.strip() or None

    def upstream_kwargs(self) -> dict[str, Any]:
        return {
            "qna_version": self.qna_spec,
            "timeout_s": self.timeout_s,
            "max_parallel": self.max_parallel,
        }


def total_work(targets: Sequence[Target], opts: EvalOptions) -> int:
    """The progress-bar denominator: how many results a run will yield."""
    return count_work(targets, opts.qna_spec)


# --- streaming evaluation ------------------------------------------------------------


def _generator(
    stream: AsyncIterator[ClientRelevanceResult],
) -> AsyncGenerator[ClientRelevanceResult, None]:
    """Type the upstream streams as what they are, so ``aclosing`` accepts them.

    They are async generators annotated as ``AsyncIterator``; closing one is
    what cancels its remaining work, so it has to be closable.
    """
    return cast("AsyncGenerator[ClientRelevanceResult, None]", stream)


async def stream_results(
    client_relevance: str,
    targets: Sequence[Target],
    opts: EvalOptions,
    **upstream: Any,
) -> AsyncIterator[ClientRelevanceResult]:
    """Yield results in completion order.

    Cancelling the consuming task (or abandoning this iterator) closes the
    upstream stream, which cancels the remaining work and cleans up containers
    and SSH sessions.
    """
    stream = _generator(
        evaluate_client_relevance_stream(
            client_relevance, targets, **opts.upstream_kwargs(), **upstream
        )
    )
    async with aclosing(stream):
        async for result in stream:
            yield result


# --- session relevance ----------------------------------------------------------------

SESSION_CONNECT_TIMEOUT_S = 5.0
"""Connect timeout for session queries, so a dead server fails fast; the read
timeout is the run's own."""
SESSION_HOST_UNKNOWN = "BigFix server"
"""The session row's host when no connection says which server it is."""

NO_SESSION_CONFIG = (
    "No BigFix server is configured for session relevance. Run "
    "`uvx bigfix-remote-session-relevance --setup`, or set BES_ROOT_SERVER, "
    "BES_USER_NAME and BES_PASSWORD, or add them to a [besapi] section in ~/.besapi.conf."
)


@dataclass(frozen=True)
class SessionEvaluation:
    """One deployment's answer to a session relevance query, ready to show."""

    session_relevance: str
    host: str
    answers: tuple[str, ...] = ()
    answer_types: tuple[str, ...] = ()
    plural: bool | None = None
    evaluation_time: str | None = None
    """The server's own evaluation time, e.g. ``"0.31ms"``."""
    error: str | None = None
    error_kind: str | None = None
    """The library's ``ResultError.kind`` (``"session_relevance"``,
    ``"authentication"``, ``"connection"``, ``"tls"``, ...), or this app's
    ``"config"``: nothing configured, or the config file is broken."""
    error_code: str | None = None
    """The library's ``ResultError.code``, e.g. ``"totp_required"`` (a SaaS
    account wants a TOTP code) or ``"pin_mismatch"``."""
    elapsed_ms: int | None = None
    """Wall time of the query, including connecting when it had to."""
    connection: str | None = None
    """The configured connection that answered: which deployment this is."""
    backend: str | None = None
    """``rest``, ``explorer``, ``webreports`` or ``saas``."""
    deployment_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _config_problem(session_relevance: str, message: str) -> SessionEvaluation:
    return SessionEvaluation(
        session_relevance, SESSION_HOST_UNKNOWN, error=message, error_kind="config"
    )


def _server_host(server: str | None) -> str:
    """``https://h:52311`` -> ``h``; the library may also hand back a bare ``h:52311``."""
    if not server:
        return SESSION_HOST_UNKNOWN
    try:
        host = urlsplit(server if "://" in server else f"//{server}").hostname
    except ValueError:
        host = None
    return host or SESSION_HOST_UNKNOWN


def session_evaluation(result: SessionRelevanceResult) -> SessionEvaluation:
    """The library's result as the app shows it."""
    error = result.error
    return SessionEvaluation(
        result.session_relevance,
        _server_host(result.server),
        answers=tuple(result.answer_strings),
        # One type for the whole result, e.g. "( integer, string )".
        answer_types=(result.type,) if result.type else (),
        plural=result.plural,
        evaluation_time=(
            None if result.evaluation_time_ms is None else _ms_text(result.evaluation_time_ms)
        ),
        error=None if error is None else error.message,
        error_kind=None if error is None else error.kind,
        error_code=None if error is None else error.code,
        elapsed_ms=None if result.elapsed_ms is None else round(result.elapsed_ms),
        connection=result.connection,
        backend=result.backend,
        deployment_id=result.deployment_id,
    )


def _ms_text(ms: float) -> str:
    """``0.049`` -> ``"0.049ms"``, ``4.0`` -> ``"4ms"``; never scientific notation."""
    return f"{ms:.3f}".rstrip("0").rstrip(".") + "ms"


def session_config(config: Config, opts: EvalOptions) -> Config:
    """``config`` with this run's timeouts on every connection, as the library's CLI does."""
    return dataclasses.replace(
        config,
        connections=tuple(
            dataclasses.replace(
                c, connect_timeout=SESSION_CONNECT_TIMEOUT_S, read_timeout=opts.timeout_s
            )
            for c in config.connections
        ),
    )


# --- the desktop's trust, passwords and SaaS sign-ins -------------------------------------

TrustAsker = Callable[[CertInfo], Awaitable[bool]]

_trust_asker: ContextVar[TrustAsker | None] = ContextVar("trust_asker", default=None)


async def ask_trust(info: CertInfo) -> bool:
    """The desktop ``TrustStore``'s callback: ask the page running this query.

    The page sets its dialog with :func:`asking_trust` around its run; the
    library calls this inside the run's tasks, which inherit it. With no page
    to ask (a query nobody is watching), the certificate is refused.
    """
    asker = _trust_asker.get()
    if asker is None:
        logger.warning(
            "refused the certificate %s presented (sha256 %s): no page to ask",
            info.host_port,
            info.sha256,
        )
        return False
    return await asker(info)


@contextmanager
def asking_trust(asker: TrustAsker) -> Iterator[None]:
    """Queries started inside the block ask ``asker`` about a certificate on first use."""
    token = _trust_asker.set(asker)
    try:
        yield
    finally:
        _trust_asker.reset(token)


_desktop_trust: TrustStore | None = None
_desktop_connections: SystemPasswords | None = None
_saas_pool: SaasSessionPool | None = None


def desktop_trust() -> TrustStore:
    """The process's trust store: pins shared with the library's CLI (``~/.bigfix``),
    and a certificate no CA vouches for is pinned only once the page's dialog says so."""
    global _desktop_trust
    if _desktop_trust is None:
        _desktop_trust = TrustStore(callback=ask_trust)
    return _desktop_trust


def desktop_connections() -> SystemPasswords:
    """The process's connections: the library's lookup, with passwords from the OS store."""
    global _desktop_connections
    if _desktop_connections is None:
        _desktop_connections = SystemPasswords(LibraryConfig(), SystemSecrets())
    return _desktop_connections


def _secrets_of(source: ConnectionSource) -> SecretStore | None:
    if isinstance(source, SystemPasswords | AppConnections):
        return source.secrets
    return None


def default_session_client(
    opts: EvalOptions, *, source: ConnectionSource | None = None, **client_kwargs: Any
) -> AsyncSessionRelevanceClient:
    """A client over ``source``'s connections. Raises ``ConfigError``.

    ``source`` defaults to :func:`desktop_connections` (the library's own
    config lookup, passwords from the OS store); the mobile app passes its
    ``AppConnections``. Either one's secret store also keeps the library's
    saved SaaS sessions.

    Never prompts (a missing password is an ``authentication`` result: the
    page asks for it, :func:`password_request`). A certificate no CA vouches
    for is trusted only if the page's dialog says so (:func:`desktop_trust`).
    """
    client_kwargs.setdefault("prompt", None)
    if "trust" not in client_kwargs:
        client_kwargs["trust"] = desktop_trust()
    source = source or desktop_connections()
    secrets = _secrets_of(source)
    if secrets is not None:
        client_kwargs.setdefault("secrets", secrets)
    config = source.config()
    return AsyncSessionRelevanceClient(session_config(config, opts), **client_kwargs)


def is_changed_certificate(ev: SessionEvaluation) -> bool:
    """A pinned server presented another certificate: possible interception."""
    return ev.error_code == "pin_mismatch"


def _connection(source: ConnectionSource, name: str):
    try:
        config = source.config()
    except (ConfigError, ConnectionsError, OSError):
        return None
    return next((c for c in config.connections if c.name == name), None)


_CHANGED_CERT = re.compile(r"certificate for (\S+) changed")


def forget_changed_certificate(
    connection: str,
    *,
    error: str | None = None,
    source: ConnectionSource | None = None,
    trust: TrustStore | None = None,
    clients: SessionClients | None = None,
) -> str | None:
    """Forget the pin of ``connection``'s server, once the user has checked the
    change out of band; the next run asks about the new certificate as on
    first use. ``error`` is the row's message, which names the host:port the
    backend pinned (BigFix SaaS pins its API host, not the configured server).
    Returns the host:port forgotten, or None when nothing was pinned there."""
    found = _CHANGED_CERT.search(error or "")
    if found:
        host_port = found.group(1)
    else:
        conn = _connection(source or desktop_connections(), connection)
        if conn is None:
            return None
        host_port = conn.address.host_port
    if not (trust or desktop_trust()).known.forget(host_port):
        return None
    (clients or session_clients()).reset()
    return host_port


@dataclass(frozen=True)
class PasswordRequest:
    """A connection whose password the page may ask for."""

    connection: str
    username: str
    server: str
    store: str | None
    """Where a saved password goes, e.g. ``keychain``; None when it can't be
    saved (BigFix SaaS: a saved session may answer without it)."""


def password_request(
    ev: SessionEvaluation, *, source: SystemPasswords | None = None
) -> PasswordRequest | None:
    """What to ask for after ``ev`` failed to sign in, if the app may supply the password."""
    if ev.error_kind != "authentication" or ev.connection is None:
        return None
    if ev.error_code == "totp_required":
        return None
    source = source or desktop_connections()
    conn = _connection(source.source, ev.connection)
    if conn is None or not source.can_supply(conn):
        return None
    store = source.store_name if source.can_save(conn) else None
    return PasswordRequest(conn.name, conn.username or "", conn.server, store)


def provide_password(
    connection: str,
    password: str,
    *,
    save: bool,
    source: SystemPasswords | None = None,
    clients: SessionClients | None = None,
) -> None:
    """Use a typed password from the next run on; save it once the server accepts it."""
    (source or desktop_connections()).provide(connection, password, save=save)
    (clients or session_clients()).reset()


def settle_password(ev: SessionEvaluation, *, source: SystemPasswords | None = None) -> str | None:
    """After a session row: save a typed password that worked (returning the
    store's name) or forget one the server refused."""
    if ev.connection is None:
        return None
    if ev.ok:
        accepted = True
    elif ev.error_kind == "authentication":
        accepted = False
    else:
        return None  # unreachable, a query error: says nothing about the password
    # No desktop connections built yet: nothing was typed, and no need to ask the OS.
    source = source or _desktop_connections
    return None if source is None else source.settle(ev.connection, accepted=accepted)


def forget_unconfirmed_passwords(*, source: SystemPasswords | None = None) -> None:
    """After a run's session rows: a typed password no row judged is forgotten."""
    source = source or _desktop_connections
    if source is not None:
        source.forget_unconfirmed()


def fastquery_connections(source: ConnectionSource | None = None) -> list[str]:
    """The connections Fast Query can use (REST and BigFix SaaS); none if the config is broken."""
    try:
        config = (source or desktop_connections()).config()
    except (ConfigError, ConnectionsError, OSError):
        return []
    return [c.name for c in config.enabled_connections() if c.backend in FASTQUERY_BACKENDS]


def fastquery_session(
    source: ConnectionSource | None = None,
    *,
    trust: TrustStore | None = None,
    saas_sessions: SaasSessionPool | None = None,
    **context: Any,
) -> SessionContext:
    """How Fast Query targets reach their server: ``source``'s connections, the
    desktop's trust and one SaaS sign-in pool for the process (it belongs to
    the event loop, and the app has one). ``context`` passes through, e.g.
    ``prompt`` and ``http_transport``. A broken config leaves the lookup to
    the library, which reports it per target."""
    global _saas_pool
    try:
        config: Config | None = (source or desktop_connections()).config()
    except (ConfigError, ConnectionsError, OSError):
        logger.debug("Fast Query connections could not be read", exc_info=True)
        config = None
    if saas_sessions is None:
        if _saas_pool is None:
            _saas_pool = SaasSessionPool()
        saas_sessions = _saas_pool
    return SessionContext(
        config=config, trust=trust or desktop_trust(), saas_sessions=saas_sessions, **context
    )


SessionClientFactory = Callable[[EvalOptions], AsyncSessionRelevanceClient]


SESSION_CLIENTS_KEPT = 4
"""Clients kept open, one per run timeout, least recently used closed first."""


class SessionClients:
    """The process's session relevance clients, shared by every page and run.

    Shared because BigFix SaaS signs in per client (and failed sign-ins lock
    the account), and deployment discovery is per client. The library sets
    timeouts per connection when a client is built, so there is one client
    per run timeout: pages with different timeouts each keep theirs instead
    of evicting each other's (up to ``SESSION_CLIENTS_KEPT``). Built on first
    use, and retried on the next run after the config failed to load or had
    nothing in it, so running ``--setup`` needs no restart. A client that is
    dropped is closed once no stream is using it. Building one is cheap: it
    signs in on its first query. No threads: everything runs on the event loop.
    """

    def __init__(self, factory: SessionClientFactory | None = None) -> None:
        self._factory = factory
        self._clients: OrderedDict[float, AsyncSessionRelevanceClient] = OrderedDict()
        """By run timeout, least recently used first."""
        self._users: dict[AsyncSessionRelevanceClient, int] = {}
        self._retired: set[AsyncSessionRelevanceClient] = set()
        self._problem: str | None = None
        """Why the last build gave no client, until one succeeds."""

    def _build(self, opts: EvalOptions) -> AsyncSessionRelevanceClient | str:
        """The client for ``opts``, building it if needed; else what's wrong."""
        client = self._clients.get(opts.timeout_s)
        if client is not None:
            self._clients.move_to_end(opts.timeout_s)
            return client
        # Looked up on each call (not bound at import) so tests can replace it.
        factory = self._factory or default_session_client
        try:
            client = factory(opts)
        except ConfigError as exc:
            self._problem = str(exc)
            return self._problem
        except OSError as exc:  # e.g. ~/.bigfix unreadable
            logger.debug("session config could not be read", exc_info=True)
            self._problem = f"{type(exc).__name__}: {exc}"
            return self._problem
        if not client.connections:
            # Nothing configured any more: the other clients are stale too.
            for old in [client, *self._clients.values()]:
                self._retire(old)
            self._clients.clear()
            self._problem = NO_SESSION_CONFIG
            return self._problem
        self._clients[opts.timeout_s] = client
        self._problem = None
        while len(self._clients) > SESSION_CLIENTS_KEPT:
            _, oldest = self._clients.popitem(last=False)
            self._retire(oldest)
        return client

    def discard(self, client: AsyncSessionRelevanceClient) -> None:
        """Stop handing out ``client`` (its config turned out bad); the next run rebuilds."""
        for timeout_s, kept in list(self._clients.items()):
            if kept is client:
                del self._clients[timeout_s]
                self._retire(client)

    def reset(self) -> None:
        """Forget every client (the connections changed); the next run builds anew.

        A client a stream is still using is closed when that stream ends.
        """
        for client in self._clients.values():
            self._retire(client)
        self._clients.clear()
        self._problem = None

    def _retire(self, client: AsyncSessionRelevanceClient) -> None:
        if self._users.get(client):
            self._retired.add(client)
        else:
            _close_soon(client)

    def expected(self, opts: EvalOptions | None = None) -> int:
        """Session results a run yields: one per deployment, or the one ``config`` row.

        Asks the most recently used client, building one if there is none
        yet, but doesn't retry a config that failed: that's for the next run.
        """
        if self._clients:
            client = next(reversed(self._clients.values()))
        elif self._problem is not None:
            return 1
        else:
            built = self._build(opts or EvalOptions())
            if isinstance(built, str):
                return 1
            client = built
        count = client.result_count()
        return len(client.connections) if count is None else count

    def problem(self, opts: EvalOptions | None = None) -> str | None:
        """Why a run would yield only the ``config`` row (no BigFix server), else None.

        As :meth:`expected`: builds a client if there is none yet, but doesn't
        retry a config that failed.
        """
        if self._clients:
            return None
        if self._problem is not None:
            return self._problem
        built = self._build(opts or EvalOptions())
        return built if isinstance(built, str) else None

    @asynccontextmanager
    async def lease(self, opts: EvalOptions) -> AsyncIterator[AsyncSessionRelevanceClient | str]:
        """The client to run on, kept open until the block ends; else what's wrong."""
        built = self._build(opts)
        if isinstance(built, str):
            yield built
            return
        self._users[built] = self._users.get(built, 0) + 1
        try:
            yield built
        finally:
            self._users[built] -= 1
            if not self._users[built]:
                del self._users[built]
                if built in self._retired:
                    self._retired.discard(built)
                    await built.aclose()

    async def aclose(self) -> None:
        """Close every client, in use or not: the app is stopping."""
        clients = {*self._retired, *self._users, *self._clients.values()}
        self._clients.clear()
        self._retired.clear()
        await asyncio.gather(*(c.aclose() for c in clients), return_exceptions=True)


def _close_soon(client: AsyncSessionRelevanceClient) -> None:
    """Close a client nobody uses; ``aclose`` is async, but building is not."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No loop (a sync caller): it never opened a connection on one either.
        return
    task = loop.create_task(client.aclose())
    _closing.add(task)
    task.add_done_callback(_closing.discard)


_closing: set[asyncio.Task[None]] = set()
_session_clients: SessionClients | None = None


def session_clients() -> SessionClients:
    """The process's clients, so every page and run shares one sign-in."""
    global _session_clients
    if _session_clients is None:
        _session_clients = SessionClients()
    return _session_clients


async def close_session_clients() -> None:
    """Close the process's clients (at app shutdown), so httpx connections close cleanly."""
    global _session_clients
    clients, _session_clients = _session_clients, None
    if clients is not None:
        await clients.aclose()


def expected_session_results(
    clients: SessionClients | None = None, opts: EvalOptions | None = None
) -> int:
    """How many session results a run yields, for the target count and progress.

    ``result_count()`` once deployment ids are known, else the connection
    count (the run corrects it), and 1 for the ``config`` row.
    """
    return (clients or session_clients()).expected(opts)


def session_config_problem(
    clients: SessionClients | None = None, opts: EvalOptions | None = None
) -> str | None:
    """Why session relevance has no BigFix server to run on (the ``config``
    row's message), or None when one is configured."""
    return (clients or session_clients()).problem(opts)


async def stream_session(
    session_relevance: str,
    opts: EvalOptions,
    *,
    clients: SessionClients | None = None,
) -> AsyncIterator[SessionEvaluation]:
    """One result per deployment, as each answers; one ``config`` result when
    nothing is configured. Failures come back as results. Leaving early (or
    cancelling the consumer) cancels the queries still running."""
    clients = clients or session_clients()
    async with clients.lease(opts) as client:
        if isinstance(client, str):
            yield _config_problem(session_relevance, client)
            return
        stream = client.evaluate_stream(session_relevance)
        try:
            async with aclosing(stream):
                async for result in stream:
                    yield session_evaluation(result)
        except ConfigError as exc:
            # Some mistakes surface only when the library builds a connection
            # (e.g. a BES_ROOT_SERVER with a path): a config row, not a crash.
            clients.discard(client)
            yield _config_problem(session_relevance, str(exc))
        except Exception as exc:
            # The library reports failures as results; anything else (an
            # OSError pinning a certificate, a bug) becomes one too, so the
            # run's other rows and its progress still finish. The client is
            # kept: rebuilding would sign in again and forget discovered ids.
            logger.debug("session relevance stream failed", exc_info=True)
            yield SessionEvaluation(
                session_relevance,
                SESSION_HOST_UNKNOWN,
                error=f"{type(exc).__name__}: {exc}",
                error_kind="error",
            )


def session_row_wanted(ev: SessionEvaluation, *, optional: bool) -> bool:
    """Whether a session result gets a results row.

    ``optional`` means nobody asked for session relevance (auto added it beside
    client relevance that has targets). Then "no server configured" isn't an
    error to show; anything else, a connection failure included, still is.
    """
    return not (optional and ev.error_kind == "config")


def session_result_to_dict(ev: SessionEvaluation) -> dict[str, Any]:
    """An export entry; ``"dialect"`` tells it apart from the client results beside it."""
    return {
        "dialect": "session",
        "host": ev.host,
        "connection": ev.connection,
        "backend": ev.backend,
        "deployment_id": ev.deployment_id,
        "session_relevance": ev.session_relevance,
        "answers": list(ev.answers),
        "answer_types": list(ev.answer_types),
        "plural": ev.plural,
        "evaluation_time": ev.evaluation_time,
        "error": ev.error,
        "error_kind": ev.error_kind,
        "elapsed_ms": ev.elapsed_ms,
    }


@dataclass(frozen=True)
class ResultRow:
    """One evaluation result, preformatted for a table row."""

    status: str
    """``"ok"`` or the ``error_kind``."""
    ok: bool
    host: str
    display_host: str
    """``host`` with its transport where that's ambiguous (``ssh:`` / ``fastquery:``):
    an inventory can list both for one address. Rows group and show by this."""
    answers: tuple[str, ...]
    answer_types_text: str
    qna_version_text: str
    platform_text: str
    elapsed_ms: int | None
    error: str | None
    raw_qna_output: str
    dialect: str = "client"
    """``"client"`` (qna on a target) or ``"session"`` (a BigFix server)."""
    detail_text: str = ""
    """The expanded row's run details: qna version, or the server's evaluation."""

    @classmethod
    def from_session(cls, ev: SessionEvaluation) -> ResultRow:
        details = []
        if ev.backend:
            details.append(f"via {ev.backend}")
        if ev.evaluation_time:
            details.append(f"evaluated in {ev.evaluation_time} on the server")
        if ev.plural is not None:
            details.append("plural" if ev.plural else "singular")
        return cls(
            status="ok" if ev.ok else (ev.error_kind or "error"),
            ok=ev.ok,
            host=ev.host,
            # The connection says which deployment answered; rows group by it.
            display_host=ev.connection or ev.host,
            answers=ev.answers,
            answer_types_text=", ".join(dict.fromkeys(ev.answer_types)),
            qna_version_text="",
            platform_text="session",
            elapsed_ms=ev.elapsed_ms,
            error=ev.error,
            raw_qna_output="",
            dialect="session",
            detail_text=" · ".join(details) or "session relevance",
        )

    @classmethod
    def from_result(cls, result: ClientRelevanceResult) -> ResultRow:
        qna_version = result.qna_version or ""
        if result.qna_fallback_from:
            qna_version = f"{qna_version} (fell back from {result.qna_fallback_from})"
        return cls(
            status="ok" if result.ok else (result.error_kind or "error"),
            ok=result.ok,
            host=result.host,
            display_host=display_host(result),
            answers=tuple(result.answers),
            # Usually all one type; showing each repeat would only add noise.
            answer_types_text=", ".join(dict.fromkeys(result.answer_types)),
            qna_version_text=qna_version,
            platform_text="/".join(p for p in (result.platform, result.arch) if p),
            elapsed_ms=result.elapsed_ms,
            error=result.error,
            raw_qna_output=result.raw_qna_output or "",
            detail_text=f"qna {qna_version or '?'}",
        )

    @property
    def group(self) -> tuple[str, str]:
        """What results group by: one block per dialect and displayed host."""
        return self.dialect, self.display_host

    @property
    def answer_count(self) -> int:
        return len(self.answers)

    @property
    def rank(self) -> tuple[int, int]:
        """Sort key, best first: answered (most answers first), then ok but empty, then errors."""
        if not self.ok:
            return 2, 0
        return (0, -self.answer_count) if self.answers else (1, 0)

    def matches(self, query: str) -> bool:
        """Whether an answer or the error contains ``query``, ignoring case. Blank matches all.

        An error with no message matches on its status, which is what the
        preview shows for it. Host, platform and qna version are left out on
        purpose: in a debian:11 / qna 11.x run, ``11`` would otherwise match
        every row.
        """
        needle = query.strip().casefold()
        if not needle:
            return True
        error = self.error or ("" if self.ok else self.status)
        return any(needle in text.casefold() for text in (*self.answers, error))

    @functools.cached_property
    def tally_keys(self) -> tuple[str, ...]:
        """The answer-summary rows this result counts under, in answer order.

        Cached: a pick tests every row on every render. (A frozen dataclass
        still has a ``__dict__``, which is where ``cached_property`` stores it.)
        """
        return tuple(_row_keys(self))

    @functools.cached_property
    def _tally_key_set(self) -> frozenset[str]:
        return frozenset(self.tally_keys)

    def has_key(self, key: str) -> bool:
        """Whether this result is counted under the answer-summary row ``key``.

        Exact, unlike ``matches``: a pick shows exactly the systems its row
        counted.
        """
        return key in self._tally_key_set


# --- results view ---------------------------------------------------------------------

NO_ANSWERS = "(no answers)"

PREVIEW_CHARS = 60
"""Longest answers preview in a collapsed results-table row: about one line of
the results column in the native window's default size."""


def order_results(rows: Sequence[ResultRow]) -> list[int]:
    """Indexes into ``rows`` in display order.

    Session results come first, then client results. Grouped by
    ``display_host``, since a host listing several qna versions yields one
    result per version and they belong together (while an ssh and a fastquery
    entry for one address stay apart, as do a root server's session result and
    its own client result). Hosts are ranked by their best result (see
    ``ResultRow.rank``), then by name ignoring case, then by first arrival; a
    host's own results stay in arrival order.
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(rows):
        groups.setdefault(row.group, []).append(index)

    def host_key(
        item: tuple[tuple[str, str], list[int]],
    ) -> tuple[bool, tuple[int, int], str, int]:
        (dialect, host), indexes = item
        first = dialect != "session"
        return first, min(rows[i].rank for i in indexes), host.casefold(), indexes[0]

    return [i for _, indexes in sorted(groups.items(), key=host_key) for i in indexes]


def visible_results(rows: Sequence[ResultRow], query: str, pick: str | None = None) -> list[int]:
    """``order_results``, keeping only hosts with at least one matching result.

    A matching host keeps *all* its results, so a search shows each
    computer's whole answer set rather than just the matching rows. ``pick``
    is an answer-summary row key; with it, a host also needs a result counted
    under that row (see ``ResultRow.has_key``).
    """
    groups = {row.group for row in rows if row.matches(query)}
    if pick is not None:
        groups &= {row.group for row in rows if row.has_key(pick)}
    return [i for i in order_results(rows) if rows[i].group in groups]


def _shown(answer: str) -> str:
    # relevance like "" answers one empty string; that's an answer, so show it.
    return answer or '""'


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def answers_preview(row: ResultRow, limit: int = PREVIEW_CHARS) -> str:
    """One line for a collapsed row: as many whole answers as fit, then ``(+N more)``.

    An error is cut to fit too; the expanded row has it whole.
    """
    if not row.ok:
        return _cut(row.error or row.status, limit)
    if not row.answers:
        return NO_ANSWERS
    answers = [_shown(a) for a in row.answers]
    shown: list[str] = []
    length = 0
    for answer in answers:
        extra = len(answer) + (2 if shown else 0)
        if length + extra > limit:
            break
        shown.append(answer)
        length += extra
    if not shown:
        # Not even the first answer fits: cut it.
        shown = [_cut(answers[0], limit)]
    text = "; ".join(shown)
    hidden = row.answer_count - len(shown)
    return f"{text} (+{hidden} more)" if hidden else text


Cells = dict[str, str | int | float | bool | None]
"""A results-table row. Scalars only: NiceGUI warns list cells can crash the browser."""


def results_table_row(key: int, row: ResultRow) -> Cells:
    """The cells of a collapsed row. A row never changes once it has arrived,
    so build this once per result."""
    return {
        "id": key,
        "ok": row.ok,
        "status": row.status,
        "host": row.display_host,
        "count": row.answer_count,
        "preview": answers_preview(row),
        "platform": row.platform_text,
        "qna": row.qna_version_text,
        "elapsed_ms": row.elapsed_ms,
        "dialect": row.dialect,
    }


def results_row_details(row: ResultRow) -> Cells:
    """What an expanded row adds. Kept off collapsed rows: the whole table is
    resent on each update, and raw qna output is the bulk of it."""
    return {
        "answers": "\n".join(_shown(a) for a in row.answers) or NO_ANSWERS,
        "types": row.answer_types_text,
        "detail": row.detail_text,
        "error": row.error,
        "raw": row.raw_qna_output,
        "copy": result_copy_text(row),
    }


def result_copy_text(row: ResultRow) -> str:
    """What a row's copy button copies: the answers verbatim, one per line, or the error."""
    if not row.ok:
        return row.error or row.status
    return "\n".join(row.answers)


_TSV_HEADER = ("Target", "Dialect", "Status", "Count", "Answers", "Error", "Platform", "qna", "ms")


def results_tsv(rows: Sequence[ResultRow], order: Sequence[int]) -> str:
    """The rows at ``order`` as tab-separated text that pastes into a spreadsheet.

    A cell with several answers keeps them one per line, quoted, so it pastes
    as one cell.
    """
    out = io.StringIO()
    writer = csv.writer(out, dialect="excel-tab", lineterminator="\n")
    writer.writerow(_TSV_HEADER)
    for i in order:
        row = rows[i]
        writer.writerow(
            (
                row.display_host,
                row.dialect,
                row.status,
                row.answer_count,
                "\n".join(row.answers),
                row.error or "",
                row.platform_text,
                row.qna_version_text,
                "" if row.elapsed_ms is None else row.elapsed_ms,
            )
        )
    return out.getvalue()


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def results_summary(
    rows: Sequence[ResultRow], shown: int, query: str, pick: str | None = None
) -> str:
    """The line above the results table; says so when a search or a pick hides some."""
    if not rows:
        return ""
    needle = query.strip()
    showing = f"Showing {shown} of {_plural(len(rows), 'result')}"
    if pick is not None:
        also = f' and an answer or error containing "{needle}"' if needle else ""
        return f"{showing}: systems {pick_phrase(pick)}{also}"
    if needle:
        return f'{showing}: systems with an answer or error containing "{needle}"'
    answered = sum(1 for r in rows if r.ok and r.answers)
    empty = sum(1 for r in rows if r.ok and not r.answers)
    errors = len(rows) - answered - empty
    return (
        f"{_plural(len(rows), 'result')}: {answered} with answers, {empty} empty, "
        f"{_plural(errors, 'error')}"
    )


# --- answer summary -------------------------------------------------------------------

TALLY_LIMIT = 50
"""Most answer rows the summary shows; plural relevance on a fleet can have thousands."""

ANSWER, EMPTY, ERROR = "answer", "empty", "error"
_TALLY_KINDS = (ANSWER, EMPTY, ERROR)


@dataclass(frozen=True)
class TallyRow:
    """One row of the answer summary: how many systems gave this answer."""

    kind: str
    """``"answer"``, ``"empty"`` (ok, no answers) or ``"error"``."""
    value: str
    """The answer; ``""`` for empty; the error kind (``ResultRow.status``) for errors."""
    systems: int

    @property
    def key(self) -> str:
        """Identifies the row in the table and as the results pick."""
        return f"{self.kind}:{self.value}"

    @property
    def label(self) -> str:
        if self.kind == EMPTY:
            return NO_ANSWERS
        if self.kind == ERROR:
            # ResultRow.status is "error" itself when the result had no kind.
            return "error" if self.value == ERROR else f"error: {self.value}"
        return _shown(self.value)


def _split_key(key: str) -> tuple[str, str]:
    # The kind never contains ":", so an answer that does survives the split.
    kind, _, value = key.partition(":")
    return kind, value


def pick_label(key: str) -> str:
    """The summary-row label of a pick, e.g. for the chip saying what's picked."""
    kind, value = _split_key(key)
    return TallyRow(kind, value, 0).label


def pick_phrase(key: str) -> str:
    """How the results summary describes the systems a pick keeps."""
    kind, value = _split_key(key)
    if kind == EMPTY:
        return "with no answers"
    if kind == ERROR:
        return "with an error" if value == ERROR else f"with an error ({value})"
    return f'answering "{_shown(value)}"'


def _row_keys(row: ResultRow) -> list[str]:
    if row.dialect == "session" and row.status == "config":
        return []  # says how to add a server; no system answered
    if not row.ok:
        return [TallyRow(ERROR, row.status, 0).key]
    if not row.answers:
        return [TallyRow(EMPTY, "", 0).key]
    return [TallyRow(ANSWER, a, 0).key for a in dict.fromkeys(row.answers)]


class AnswerTally:
    """Distinct systems per answer, built as results stream in: one ``add`` per result.

    A system is a ``ResultRow.group``: a client host by ``display_host``, so
    one listing several qna versions counts once per answer, and one whose
    versions disagree counts under each; a BigFix deployment's session result
    is one system too, apart from that root server's own client result. The
    ``config`` row (no BigFix server) isn't a system, so it isn't counted.
    """

    def __init__(self) -> None:
        # key -> groups, in arrival order (the last tie-break).
        self._hosts: dict[str, dict[tuple[str, str], None]] = {}
        self._systems: dict[tuple[str, str], None] = {}
        # Per key, what rows() sorts on that never changes: (kind, value, casefold).
        self._parts: dict[str, tuple[str, str, str]] = {}
        # The last rows(), by limit; any add changes it.
        self._rows: dict[int, tuple[list[TallyRow], int]] = {}

    def add(self, row: ResultRow) -> None:
        if not row.tally_keys:
            return
        self._rows.clear()
        self._systems[row.group] = None
        for key in row.tally_keys:
            hosts = self._hosts.get(key)
            if hosts is None:
                hosts = self._hosts[key] = {}
                kind, value = _split_key(key)
                self._parts[key] = kind, value, value.casefold()
            hosts[row.group] = None

    @property
    def systems(self) -> int:
        return len(self._systems)

    def rows(self, limit: int = TALLY_LIMIT) -> tuple[list[TallyRow], int]:
        """(rows in display order, distinct answers left out by ``limit``).

        Answers by systems, highest first, then text ignoring case, then
        arrival; then no answers; then errors by kind. Empty and error rows
        are never cut and always go last: they aren't answers.

        Reused until the next ``add``: the page asks after every result, and
        one session result can bring thousands of distinct answers, so this
        picks the top ``limit`` rather than sorting them all.
        """
        cached = self._rows.get(limit)
        if cached is not None:
            return cached
        by_kind: dict[str, list[tuple[int, str, int, str]]] = {kind: [] for kind in _TALLY_KINDS}
        for arrival, (key, hosts) in enumerate(self._hosts.items()):
            kind, _, folded = self._parts[key]
            by_kind[kind].append((-len(hosts), folded, arrival, key))
        answers = by_kind[ANSWER]
        top = heapq.nsmallest(limit, answers) + sorted(by_kind[EMPTY]) + sorted(by_kind[ERROR])
        shown = [TallyRow(*self._parts[key][:2], -negative) for negative, _, _, key in top]
        result = self._rows[limit] = shown, max(0, len(answers) - limit)
        return result


def tally_table_row(row: TallyRow, total_systems: int, pick: str | None) -> Cells:
    """The cells of one answer-summary row; ``share`` is of the systems in the run."""
    share = row.systems / total_systems if total_systems else 0.0
    return {
        "key": row.key,
        "kind": row.kind,
        "label": row.label,
        "systems": row.systems,
        "share": share,
        "percent": round(share * 100),
        "picked": row.key == pick,
    }


# --- breakdown ------------------------------------------------------------------------

FAILURE_OUTCOMES = frozenset({"empty-or-error", "not-evaluable", "error", "no-context"})


@dataclass(frozen=True)
class ProbeView:
    """One probe's answer, reduced to what the breakdown table shows.

    ``outcome`` is one of:

    - ``"count"``: the level produced ``total`` objects (summed over contexts)
    - ``"empty-or-error"``: 0, which relevance also returns for an error in a
      plural context -- the ambiguity is the probe design's, so it is named
    - ``"not-evaluable"``: -1, e.g. a singular reference to a missing object
    - ``"no-context"``: the probe answered nothing, i.e. its context was empty
    - ``"error"``: qna or the transport failed; see ``error``/``error_kind``
    """

    relevance: str
    outcome: str
    total: int | None
    contexts: int
    """How many context objects answered (one row each)."""
    not_evaluable: int
    error: str | None = None
    error_kind: str | None = None
    qna_version: str | None = None


@dataclass(frozen=True)
class LevelResult:
    level: LevelView
    filtered: ProbeView
    unfiltered: ProbeView | None
    is_first_failure: bool

    @property
    def qna_version(self) -> str | None:
        return self.filtered.qna_version

    @property
    def count_text(self) -> str:
        def one(p: ProbeView) -> str:
            return str(p.total) if p.total is not None else p.outcome

        # "N of M" only reads as selectivity when the filtered side has a number.
        if self.unfiltered is None or self.filtered.total is None:
            return one(self.filtered)
        return f"{one(self.filtered)} of {one(self.unfiltered)}"


def _probe_view(relevance: str, result: ClientRelevanceResult | None) -> ProbeView:
    if result is None:
        # The orchestrator owes one result per expression; this only happens
        # if the run was cut short.
        return ProbeView(relevance, "error", None, 0, 0, error="no result returned")
    version = result.qna_version
    if not result.ok:
        return ProbeView(
            relevance,
            "error",
            None,
            len(result.answers),
            0,
            error=result.error,
            error_kind=result.error_kind,
            qna_version=version,
        )
    try:
        summary = summarize_count_results(result.answers)
    except ValueError as exc:
        return ProbeView(
            relevance, "error", None, len(result.answers), 0, error=str(exc), qna_version=version
        )
    return ProbeView(
        relevance,
        summary.outcome,
        summary.total,
        summary.contexts,
        summary.not_evaluable,
        qna_version=version,
    )


def _listed_versions(target: Target) -> list[str]:
    version = target.qna_version
    return [] if version is None or isinstance(version, str) else list(version)


def breakdown_qna_note(target: Target) -> str | None:
    """Which qna a breakdown pins when the host lists several; None when it doesn't."""
    listed = _listed_versions(target)
    if len(listed) < 2:
        return None
    return f"qna {listed[0]} (first of {', '.join(listed)} listed for this host)"


async def run_breakdown(
    analysis: AnalysisView,
    target: Target,
    opts: EvalOptions,
    **upstream: Any,
) -> list[LevelResult]:
    """Evaluate every level's count probe on one target, through one transport.

    Errors come back inside the ``LevelResult``s; only an unparseable analysis
    (nothing to probe) raises.
    """
    if not analysis.can_breakdown:
        raise ValueError(analysis.breakdown_disabled_reason or "cannot break down")
    if target.kind == "fastquery" and (target.computer_query or len(target.computer_ids) != 1):
        # Each probe would answer once per computer, and levels would mix them.
        raise ValueError("Breakdown on a Fast Query target needs exactly one computer id.")

    # A host can list several qna versions, and its own list beats the
    # run-wide spec, so every probe would answer once per version. Pin the
    # first, or levels would silently mix builds (see breakdown_qna_note).
    listed = _listed_versions(target)
    if len(listed) > 1:
        target = dataclasses.replace(target, qna_version=listed[0])

    # Probe text can repeat (the same sub-expression twice), so evaluate each
    # distinct text once and fan the answer back out to every level using it.
    probes = list(
        dict.fromkeys(
            p
            for level in analysis.levels
            for p in (level.probe, level.unfiltered_probe)
            if p is not None
        )
    )

    by_text: dict[str, ClientRelevanceResult] = {}
    stream = _generator(
        evaluate_many_stream(probes, [target], **opts.upstream_kwargs(), **upstream)
    )
    async with aclosing(stream):
        async for result in stream:
            by_text[result.client_relevance] = result

    first_failure: int | None = None
    views: list[tuple[LevelView, ProbeView, ProbeView | None]] = []
    for level in analysis.levels:
        filtered = _probe_view(level.probe, by_text.get(level.probe))
        unfiltered = (
            _probe_view(level.unfiltered_probe, by_text.get(level.unfiltered_probe))
            if level.unfiltered_probe is not None
            else None
        )
        views.append((level, filtered, unfiltered))

    # The whole expression is level 0 and fails whenever anything does, so it
    # only answers "where" when nothing else does. The rest come innermost
    # first (post-order: an object before the level consuming it), so the first
    # failure among them is the innermost one, i.e. the root cause.
    failing = [lv.index for lv, f, _ in views if f.outcome in FAILURE_OUTCOMES]
    deeper = [i for i in failing if i != 0]
    if deeper:
        first_failure = deeper[0]
    elif failing:
        first_failure = failing[0]

    return [
        LevelResult(level, f, u, is_first_failure=level.index == first_failure)
        for level, f, u in views
    ]
