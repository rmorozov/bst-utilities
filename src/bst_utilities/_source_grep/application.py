"""Own the BuildStream session and dispatch the selected search backend."""

from __future__ import annotations

import os
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import (
    adapter,
    broken,
    catalogue,
    cli,
    discovery,
    matching,
    mounts,
    option_space,
    output,
    search_blobs,
    search_cas,
    search_fuse,
    source_cache,
    submodules,
)
from . import stats as metrics
from .ledger import RunLedger


class SetupError(RuntimeError):
    """Why the search cannot start, in words for the user; reported without a traceback."""


@dataclass
class Session:
    """One run's BuildStream session: what every load in it shares."""

    args: cli.Request
    choice: option_space.Choice
    ledger: RunLedger
    ctx: Any
    Project: Any
    Stream: Any
    selection: Any
    streams: list = field(default_factory=list)
    """Every Stream created, so that the end of the run cleans them up."""


def _load_selection(session, cli_options):
    """Create a Stream and toplevel Project for one option set and load the target."""
    args, ledger = session.args, session.ledger
    # The scheduler only runs for --fetch-subprojects; it calls both
    # callbacks unconditionally, so provide non-interactive ones.
    stream = session.Stream(
        session.ctx,
        datetime.now(),
        interrupt_callback=lambda: stream.terminate(),
        ticker_callback=lambda: None,
    )
    # Owned by the session from here, so a failed load is still cleaned up.
    session.streams.append(stream)
    stream.init()
    project = adapter.create_project(
        session.Project, session.ctx, args, stream.fetch_subprojects, cli_options
    )
    stream.set_project(project)
    ledger.project = project
    targets = _targets(args, project)
    load_names = adapter.load_for_fetch if args.fetch_sources else adapter.call_load_selection

    def load(names):
        return load_names(stream, names, session.selection)

    if args.all_elements:
        elements = _load_isolated(
            ledger, project, _element_targets(args, ledger, project, targets), load
        )
    else:
        elements = load(targets)
    if args.fetch_sources:
        # Elements whose sources failed to fetch are searched as uncached.
        for name, reason in adapter.fetch_loaded(stream, elements).items():
            _report_broken(ledger, "fetch", name, reason)
    return project, elements


_BROKEN_MESSAGES = {
    "read": "could not load {}",
    "load": "could not load {}",
    "subproject": "could not load subproject {}",
    "fetch": "could not fetch sources of {}",
}


def _report_broken(ledger, stage, name, error):
    """Report an element, subproject or fetch that failed; the search goes on without it."""
    message = f"ERROR: {_BROKEN_MESSAGES[stage].format(name)}: {broken.error_text(error)}"
    ledger.fail("load_errors", message, error, stage=stage, name=name)


def _load_isolated(ledger, project, targets, load):
    """
    Load --all-elements targets, skipping the ones that cannot be loaded.

    Listing reads recipes only; plugin and configuration errors appear when
    elements are instantiated. If the whole selection fails, halves are
    loaded until each failing target is found and reported, then the rest is
    loaded once more as one graph.
    """
    try:
        return load(targets)
    except Exception as exc:
        _drop_partial_load(project)
        loadable = _loadable_targets(ledger, project, targets, load, exc)
    if not loadable:
        raise RuntimeError("none of the listed elements could be loaded")
    return load(loadable)


def _loadable_targets(ledger, project, names, load, error):
    """The targets among `names`, which failed together with `error`, that load."""
    if len(names) == 1:
        _report_broken(ledger, "load", names[0], error)
        return []
    loadable = []
    middle = len(names) // 2
    for half in (names[:middle], names[middle:]):
        try:
            load(half)
        except Exception as exc:
            _drop_partial_load(project)
            loadable += _loadable_targets(ledger, project, half, load, exc)
        else:
            adapter.release_load_state()
            loadable += half
    return loadable


def _drop_partial_load(project):
    """Forget what a failed load left in the loaders and the element map."""
    adapter.reset_loader_caches(project)
    adapter.release_load_state()


def _element_targets(args, ledger, project, names):
    """
    --all-elements targets without junction elements, plus with
    --include-subprojects every element of each junctioned subproject.

    A junction's sources are a whole subproject, not a recipe's sources; the
    subproject elements that are used are reached as dependencies. Junction
    targets, including links to junctions, are dropped before fetching, so an
    unused one is never fetched. A recipe or subproject that cannot load is
    reported and skipped; the rest is still searched.
    """
    targets = []
    seen_loaders = set()
    batches = [names]
    while batches:
        subprojects = []
        for batch in batches:
            roots = _load_roots(ledger, project, batch)
            targets += [name for name, (kind, _) in roots if kind != "junction"]
            if not args.include_subprojects:
                continue
            junctions = {full_name for _, (kind, full_name) in roots if kind == "junction"}
            for junction in sorted(junctions):
                try:
                    loader = adapter.junction_loader(project, junction)
                except Exception as exc:
                    adapter.reset_loader_caches(project)
                    _report_broken(ledger, "subproject", junction, exc)
                    continue
                if id(loader) in seen_loaders:
                    continue
                seen_loaders.add(id(loader))
                subprojects.append(
                    [f"{junction}:{name}" for name in adapter.project_element_names(loader.project)]
                )
        batches = subprojects
    if not targets:
        raise RuntimeError(
            f"no loadable elements other than junctions under {project.element_path}"
        )
    return targets


def _load_roots(ledger, project, names):
    """
    (name, (kind, full name)) for each of `names` that loads, links resolved.

    Reads recipes with BuildStream's loader only: no element or source is
    instantiated, so listing a large project stays cheap. A batch that fails
    is split in halves until each failing name is found and reported; the
    partial loader state of every failure is dropped before the next load.
    """
    try:
        return list(zip(names, adapter.load_recipes(project, names)))
    except Exception as exc:
        adapter.reset_loader_caches(project)
        if len(names) == 1:
            _report_broken(ledger, "read", names[0], exc)
            return []
    middle = len(names) // 2
    return _load_roots(ledger, project, names[:middle]) + _load_roots(
        ledger, project, names[middle:]
    )


def _targets(args, project):
    if not args.all_elements:
        return (args.target,)
    targets = adapter.project_element_names(project)
    if not targets:
        raise RuntimeError(f"no elements found under {project.element_path}")
    return targets


def _load_plain(session):
    """Load the target with the options asked for, without enumerating any."""
    choice = session.choice
    with adapter.empty_flags_overrides(session.ctx, choice.project_name, choice.pinned_empty):
        return _load_selection(session, choice.pinned)


def _load_option_set(session, option_set):
    """Load one --all-options set as the toplevel project and check it took effect."""
    choice = session.choice
    adapter.reset_toplevel_project(session.ctx)
    empty = option_space.empty_flags(option_set, choice.set_options) + choice.pinned_empty
    with adapter.empty_flags_overrides(session.ctx, choice.project_name, empty):
        project, elements = _load_selection(
            session, option_space.cli_options(choice.pinned, option_set, choice.set_options)
        )
    loaded = adapter.loaded_option_values(project, option_set)
    if loaded != option_set:
        raise RuntimeError(f"project resolved options to [{option_space.label(loaded)}]")
    return project, elements


def _choose_options(args):
    """
    Read the project's declarations and merge --options-file with -o, which wins.

    Raises for a file that does not fit the project or needs --all-options.
    """
    project_name, declarations, junction_includes = adapter.declared_options(args.directory)
    for name in junction_includes:
        print(
            f"NOTE: project.conf includes {name} from a junction; options declared "
            "there are not listed or enumerated",
            file=sys.stderr,
        )
    pins, restrictions = {}, {}
    if args.options_file:
        try:
            raw = adapter.load_options_file(args.options_file)
            pins, restrictions = option_space.parse_options_file(raw, declarations)
        except option_space.OptionsFileError as exc:
            raise SetupError(f"{args.options_file}: {exc}") from exc

    for name, value in args.option:
        pins[name] = value
        restrictions.pop(name, None)

    if not (args.all_options or args.list_options or args.options_template):
        # Without enumeration, a one-value list is just a pin.
        for name in [name for name, values in restrictions.items() if len(values) == 1]:
            pins[name] = restrictions.pop(name)[0]
        if restrictions:
            raise SetupError(
                f"{args.options_file} lists several values for {', '.join(restrictions)}; "
                "that needs --all-options"
            )

    return option_space.Choice(pins, restrictions, declarations, project_name)


def _describe_options(args):
    """--list-options and --options-template: print and exit."""
    try:
        adapter.load_api()
        choice = _choose_options(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.options_template:
        text = option_space.render_template(
            choice.project_name, choice.declarations, choice.pins, choice.restrictions
        )
    else:
        text = option_space.render_listing(
            choice.declarations, choice.pins, choice.restrictions, _only_listed(args)
        )
    sys.stdout.write(text)
    return 0


def _only_listed(args):
    """Whether options the options file leaves out are held, not enumerated."""
    return bool(args.options_file) and args.unlisted_options == "keep"


def _plan_option_sets(args, choice, stats):
    """The option sets --all-options loads; raises when there are too many."""
    axes, held = option_space.plan(
        choice.declarations, choice.pins, choice.restrictions, _only_listed(args)
    )

    for name, reason in held:
        if reason not in ("pinned", option_space.NOT_IN_FILE):
            print(f"NOTE: option {name} is held at its configured value: {reason}", file=sys.stderr)
    kept = [name for name, reason in held if reason == option_space.NOT_IN_FILE]
    if kept:
        print(
            f"NOTE: {len(kept)} option(s) not in {args.options_file} keep their configured "
            f"value: {', '.join(kept)} (--unlisted-options vary tries every value)",
            file=sys.stderr,
        )

    size = option_space.space_size(axes)
    if size > args.max_option_sets:
        counts = ", ".join(f"{axis.name}={axis.count}" for axis in axes)
        raise SetupError(
            f"--all-options would load {size} option sets ({counts}), more than "
            f"--max-option-sets {args.max_option_sets}\n"
            "hint: pin or narrow options with -o KEY VALUE or --options-file "
            "(start from --options-template), or raise --max-option-sets"
        )

    stats["option_sets_planned"] = size
    # Lazily: a large --max-option-sets must not materialize every set up front.
    return option_space.iter_option_sets(axes, choice.declarations)


def _duration(seconds):
    seconds = int(seconds + 0.5)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h{minutes:02d}m"
    days = hours / 24
    if days < 730:
        return f"{days:.0f} days"
    return f"{days / 365:.0f} years"


class _Progress:
    """Estimate and report how long the remaining option sets will take."""

    INTERVAL = 30.0

    def __init__(self, total, clock=time.monotonic, stream=None):
        self.total = total
        self.done = 0
        self.clock = clock
        self.stream = stream
        self.start = clock()
        self.last_report = self.start

    def step(self):
        self.done += 1
        if self.total <= 1 or self.done >= self.total:
            return
        now = self.clock()
        if self.done > 1 and now - self.last_report < self.INTERVAL:
            return
        self.last_report = now
        elapsed = now - self.start
        left = elapsed / self.done * (self.total - self.done)
        print(
            f"NOTE: loaded {self.done}/{self.total} option sets in {_duration(elapsed)}; "
            f"about {_duration(left)} left",
            file=self.stream or sys.stderr,
        )


def _report_option_set_failure(args, ledger, option_set, exc):
    label = option_space.label(option_set)
    # A set that failed before its project was created has only its own values.
    options = ledger.options() or option_set
    if adapter.is_user_assertion(exc):
        # The project declares this combination unsupported with (!).
        ledger.record("option-set", None, exc, options)
        ledger.stats["option_sets_skipped"] += 1
        print(f"NOTE: skipped option set [{label}]: {exc}", file=sys.stderr)
        return

    if args.traceback:
        traceback.print_exc()
    ledger.fail(
        "option_set_errors",
        f"ERROR: could not load option set [{label}]: {broken.error_text(exc)}",
        exc,
        options=options,
    )


def _warn_unplanned_options(project, known):
    """Options declared in junction includes were not enumerated; say so once each."""
    for name in sorted(adapter.project_option_names(project) - known):
        known.add(name)
        print(
            f"NOTE: option {name} is declared in a file included from a junction "
            "and was not enumerated; pin it with -o to search another value",
            file=sys.stderr,
        )


def _report_destination_problem(path):
    """Why --report-broken cannot be published at path, or None."""
    if os.path.lexists(path) and not os.path.isfile(path):
        return f"--report-broken {path} exists and is not a regular file"
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        return f"--report-broken directory {directory} does not exist"
    if not os.access(directory, os.W_OK | os.X_OK):
        return f"cannot write --report-broken into {directory}"
    return None


def _publish_report(args, report) -> bool:
    """Write the --report-broken file; False when it was requested but not written."""
    if report is None:
        return True
    try:
        report.write(args.report_broken)
    except OSError as exc:
        print(f"error: could not write {args.report_broken}: {exc}", file=sys.stderr)
        return False
    return True


def _main() -> int:
    args = cli.parse_args()

    if args.list_options or args.options_template:
        return _describe_options(args)

    report = None
    if args.report_broken:
        # Fail before searching rather than lose the report at the end.
        problem = _report_destination_problem(args.report_broken)
        if problem is not None:
            print(f"error: {problem}", file=sys.stderr)
            return 2
        report = broken.BrokenReport()

    # Publish the report on every exit path, including a closed stdout and an
    # interrupt, independently of flushing search output.
    try:
        status = _search(args, RunLedger(report))
    finally:
        published = _publish_report(args, report)
    return status if published else 2


def _load_api():
    try:
        return adapter.load_api()
    except adapter.UnsupportedBuildStream:
        raise
    except Exception as exc:
        raise SetupError(f"unable to import BuildStream internals: {exc}") from exc


def _choose_backend(args):
    """
    "names" lists filenames and "blobs" searches contents, both straight from
    CAS; "fuse" mounts the trees and runs rg on them.
    """
    if args.find is not None and args.backend in ("auto", "cas"):
        return "names"
    if args.backend == "cas" or (args.backend == "auto" and matching.blob_search_supported(args)):
        return "blobs"
    return "fuse"


def _find_tools(args, backend):
    """Check the programs `backend` runs; returns the buildbox-fuse path, if it needs one."""
    if backend == "names":
        return None
    if shutil.which("rg") is None:
        search = "FUSE/content search" if backend == "fuse" else "content search"
        raise SetupError(f"ripgrep (`rg`) is required for {search} but was not found")
    if backend == "blobs":
        return None

    buildbox_fuse = discovery.find_buildbox_fuse(args)
    if buildbox_fuse is None or not os.path.isfile(buildbox_fuse):
        raise SetupError(
            "could not find buildbox-fuse.\n"
            "hint: pass --buildbox-fuse /path/to/buildbox-fuse\n"
            "hint: or set BUILDBOX_FUSE=/path/to/buildbox-fuse"
        )
    if not os.access(buildbox_fuse, os.X_OK):
        raise SetupError(
            f"buildbox-fuse found but is not executable: {buildbox_fuse}\n"
            "hint: chmod +x that file, or provide an executable wrapper via --buildbox-fuse"
        )
    return buildbox_fuse


def _find_cas_dir(args, ctx, backend):
    """The local CAS that --cas-dir names or BuildStream uses."""
    if args.cas_dir:
        cas_dir = os.path.abspath(os.path.expanduser(args.cas_dir))
    else:
        cas_dir = adapter.cas_directory(ctx)
    if backend == "fuse":
        if not os.path.isdir(cas_dir):
            raise SetupError(
                f"CAS directory does not exist: {cas_dir}\n"
                "hint: use --cas-dir to specify it explicitly"
            )
    elif not os.path.isdir(os.path.join(cas_dir, "objects")):
        raise SetupError(
            f"no local CAS objects directory in {cas_dir}\nhint: use --cas-dir to specify it"
        )
    return cas_dir


def _load_trees(session, backend):
    """Load the target, once per option set, and catalogue its cached source trees."""
    args, choice, ledger = session.args, session.choice, session.ledger
    stats = ledger.stats
    load_start = time.monotonic()
    session.ctx.load(args.config)

    option_sets = [None]
    if args.all_options:
        option_sets = _plan_option_sets(args, choice, stats)
    known_options = {d.name for d in choice.declarations} | set(choice.pins)
    progress = _Progress(stats.get("option_sets_planned", 1))

    trees = {}
    loaded_any = False
    discover_seconds = 0.0
    for option_set in option_sets:
        ledger.project = None
        try:
            if option_set is None:
                project, elements = _load_plain(session)
            else:
                project, elements = _load_option_set(session, option_set)
        except adapter.UnsupportedBuildStream:
            raise
        except Exception as exc:
            if option_set is None or isinstance(exc, BrokenPipeError):
                raise
            _report_option_set_failure(args, ledger, option_set, exc)
            progress.step()
            continue
        if option_set is not None:
            stats["option_sets"] += 1
            _warn_unplanned_options(project, known_options)
        elapsed = time.monotonic() - load_start
        stats["project_load_seconds"] = elapsed - stats["cache_check_seconds"] - discover_seconds

        phase_start = time.monotonic()
        stats["cache_checks"] += source_cache.prefetch_source_cache_state(
            elements,
            session.ctx,
            min(source_cache.CACHE_CHECK_WORKERS, 2 * (os.cpu_count() or 1)),
            shared=args.all_options,
            # Direct CAS searches notice a missing file blob when they
            # need it; a mount or an explicit fetch wants whole trees.
            verify_files=backend == "fuse" or args.fetch_sources,
        )
        stats["cache_check_seconds"] += time.monotonic() - phase_start
        phase_start = time.monotonic()
        catalogue.discover_trees(elements, args, ledger, trees, option_set)
        discover_seconds += time.monotonic() - phase_start
        loaded_any = True
        if option_set is not None:
            # Drop this set's element graph, so memory does not grow with
            # every option set.
            del project, elements
            adapter.release_load_state()
            del session.streams[1:]
        progress.step()

    if not loaded_any:
        raise SetupError("no option set could be loaded")
    return trees


def _search_trees(session, backend, buildbox_fuse, trees, cas_dir, out):
    """Run the backend over the catalogued trees; returns the exit status."""
    args, ledger = session.args, session.ledger
    submodules.check_trees(trees, ledger, cas_dir)
    emitter = output.ResultEmitter(args, out, ledger.stats)
    if backend == "blobs":
        return search_blobs.search_blobs(trees, args, ledger, cas_dir, emitter)
    if backend == "names":
        return search_cas.search_cas(trees, args, ledger, cas_dir, emitter)

    mount_manager = mounts.FuseMountManager(
        buildbox_fuse=buildbox_fuse,
        cas_dir=cas_dir,
        mount_base=args.mount_dir,
        digest_function=args.digest_function,
        keep_mounts=args.keep_mounts,
        force_unmount=args.force_unmount,
    )
    try:
        return search_fuse.search_fuse(trees, args, ledger, mount_manager, emitter)
    finally:
        mount_manager.cleanup()
        ledger.stats["peak_mounts"] = mount_manager.peak
        ledger.stats["fuse_processes"] = mount_manager.started


def _run_session(session, backend, buildbox_fuse, out):
    """Load, catalogue and search inside an open BuildStream context."""
    start = time.monotonic()
    trees = _load_trees(session, backend)
    cas_dir = _find_cas_dir(session.args, session.ctx, backend)
    session.ledger.stats["load_seconds"] = time.monotonic() - start
    if not trees:
        return session.ledger.exit_status()
    return _search_trees(session, backend, buildbox_fuse, trees, cas_dir, out)


def _report_abort(args, exc) -> int:
    """Print the exception that ended the run; returns the exit status."""
    if isinstance(exc, (SetupError, adapter.UnsupportedBuildStream)):
        print(f"error: {exc}", file=sys.stderr)
    elif args.traceback:
        traceback.print_exc()
    else:
        print(f"ERROR: {exc!r}", file=sys.stderr)
        print("Hint: rerun with --traceback for details.", file=sys.stderr)
    return 2


def _search(args, ledger) -> int:
    for stream_name in (sys.stdout, sys.stderr):
        if hasattr(stream_name, "reconfigure"):
            try:
                stream_name.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    start_time = time.monotonic()
    backend = _choose_backend(args)

    try:
        buildbox_fuse = _find_tools(args, backend)
        Context, Project, Stream = _load_api()
        choice = option_space.Choice(dict(args.option))
        if args.all_options or args.options_file:
            choice = _choose_options(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    context = Context()
    adapter.silence_messages(context)
    session = Session(
        args, choice, ledger, context, Project, Stream, adapter.make_selection(args.deps)
    )
    exit_code = 2
    out = output.LineBuffer()

    try:
        with context:
            try:
                exit_code = _run_session(session, backend, buildbox_fuse, out)
            except BrokenPipeError:
                raise
            except Exception as exc:
                exit_code = _report_abort(args, exc)
            finally:
                for stream in session.streams:
                    adapter.cleanup_stream(stream)

    except BrokenPipeError:
        raise

    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        exit_code = 130

    except Exception as exc:
        exit_code = _report_abort(args, exc)

    finally:
        out.flush()
        sys.stdout.flush()

        ledger.stats["total_seconds"] = time.monotonic() - start_time
        ledger.stats["peak_rss_mib"] = metrics.peak_rss_mib()

        if args.stats:
            metrics.print_stats(ledger.stats)

    return exit_code


def main() -> int:
    try:
        return _main()
    except BrokenPipeError:
        # Prevent interpreter shutdown from flushing the broken stdout again.
        try:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 141
