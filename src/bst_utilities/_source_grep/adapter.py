"""
Every use of BuildStream's private interfaces.

The other modules get plain data or objects they only pass back here. Calls are
exact for BuildStream 2.8 and later 2.x: a missing interface raises
UnsupportedBuildStream rather than trying other names.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import inspect
import os
from contextlib import contextmanager

from .records import Digest


class UnsupportedBuildStream(RuntimeError):
    """The installed BuildStream lacks a private interface this tool relies on."""

    def __init__(self, missing):
        super().__init__(
            f"BuildStream {importlib.metadata.version('BuildStream')} is not supported: "
            f"it has no {missing} (this tool supports >=2.8,<3 with the interfaces of 2.8)"
        )


def private(obj, name):
    """
    A private attribute of a BuildStream object.

    A missing one means that BuildStream changed underneath this tool. Say so
    instead of treating an element as uncached or an optional step as absent.
    """
    try:
        return getattr(obj, name)
    except AttributeError:
        raise UnsupportedBuildStream(f"{type(obj).__name__}.{name}") from None


def silence_messages(context) -> None:
    """BuildStream requires a message handler; this tool prints its own diagnostics."""
    context.messenger.set_message_handler(lambda message, is_silenced=False: None)


def element_label(element) -> str:
    return element._get_full_name()


def make_selection(choice: str):
    from buildstream.types import _PipelineSelection

    return _PipelineSelection(choice)


def element_sources(element):
    """The source plugin objects of an element."""
    return list(element.sources())


def _resolved_sources(element):
    """The element's ElementSources with its keys computed, or None without refs."""
    sources = private(element, "_Element__sources")
    # Loading with need_state=False leaves source keys uninitialized.
    sources.update_resolved_state()
    return sources if sources.is_resolved() else None


def recorded_tree(element):
    """
    The CAS digest recorded for the element's staged sources, or None when it
    has no sources, no refs or no record. Does not check that the tree is there.
    """
    if not element_sources(element):
        return None
    sources = _resolved_sources(element)
    if sources is None:
        return None
    proto = private(sources, "_elementsourcescache").load_proto(sources)
    return proto.files if proto is not None else None


def source_tree(element):
    """
    (digest, status, detail) of the element's cached source tree.

    Status is "ok", "nosources", "unresolved" or "uncached"; only "ok" has a
    digest. BuildStream itself decides whether the tree is cached.
    """
    if not element_sources(element):
        return None, "nosources", None
    try:
        sources = _resolved_sources(element)
        if sources is None:
            detail = "sources have no ref; configure refs or run bst source track"
            return None, "unresolved", detail
        element._query_source_cache()
        if not element._cached_sources():
            return None, "uncached", None
        digest = sources.get_files()._get_digest()
    except UnsupportedBuildStream:
        raise
    except Exception as exc:
        return None, "uncached", str(exc)
    return Digest(digest.hash, digest.size_bytes), "ok", None


def cas_directory(context) -> str:
    """Where the loaded user configuration keeps the local CAS."""
    return private(context, "casdir")


def local_cas_stub(cas):
    """casd's LocalCAS service, or None when a remote cache backs the local one."""
    if private(cas, "_remote_cache"):
        return None
    return private(cas, "_casd").get_local_cas()


def start_tree_check(local_cas, digest, verify_files):
    """Start casd's completeness check of a tree; returns the gRPC future."""
    from buildstream._protos.build.buildgrid import local_cas_pb2

    request = local_cas_pb2.FetchTreeRequest()
    request.root_digest.CopyFrom(digest)
    # True is what BuildStream asks for without a remote cache.
    request.fetch_file_blobs = verify_files
    return local_cas.FetchTree.future(request)


def directory_message():
    """The protobuf class of a CAS Directory record."""
    from buildstream._protos.build.bazel.remote.execution.v2 import remote_execution_pb2

    return remote_execution_pb2.Directory


def create_project(Project, context, args, fetch_subprojects=None, cli_options=None):
    # BuildStream expects a callback here, not the CLI's boolean.
    def refuse_fetch(junctions):
        names = ", ".join(sorted(element_label(j) for j in junctions)) or "unknown junction"
        raise RuntimeError(
            f"Subproject sources are missing for {names}; fetch them with bst "
            "(e.g. bst source fetch on a junction or any element inside it) "
            "or pass --fetch-subprojects to allow fetching"
        )

    callback = fetch_subprojects if args.fetch_subprojects else refuse_fetch
    if callback is None:
        raise RuntimeError("No BuildStream subproject fetch callback is available")
    return Project(
        args.directory,
        context,
        cli_options=list(dict(args.option).items()) if cli_options is None else cli_options,
        fetch_subprojects=callback,
    )


def project_element_names(project):
    """
    Every element file under the project's element path, as BuildStream lists
    them when a project has no default targets (`.bst` staging dirs skipped).
    """
    names = []
    for root, dirs, files in os.walk(project.element_path):
        dirs[:] = sorted(d for d in dirs if d != ".bst")
        rel_dir = os.path.relpath(root, project.element_path)
        for name in sorted(files):
            if name.endswith(".bst"):
                names.append(os.path.normpath(os.path.join(rel_dir, name)))
    return names


def junction_loader(project, junction: str):
    """The loaded subproject behind `junction` (e.g. "a.bst:b.bst") of `project`."""
    return project.loader.get_loader(junction, None)


def load_recipes(project, names):
    """
    (kind, full name) of each of `names` as BuildStream's loader resolves it,
    links followed, without instantiating elements or their sources.

    Dependencies are read too, so a recipe with a broken dependency fails here.
    """
    return [(element.kind, element.full_name) for element in project.loader.load(list(names))]


def reset_loader_caches(project) -> None:
    """
    Drop what a failed load left in the project's loaders.

    A successful load clears the loaders' element caches. A failed one keeps
    elements marked fully loaded whose dependencies never loaded, and junction
    searches still marked in progress; a later load would trust both.
    """
    pending = [project.loader]
    while pending:
        loader = pending.pop()
        for cache in ("_elements", "_meta_elements", "_loader_search_provenances"):
            private(loader, cache)
            setattr(loader, cache, {})
        pending += [child for child in private(loader, "_loaders").values() if child is not None]


def call_load_selection(stream, targets, selection):
    return list(
        stream.load_selection(
            tuple(targets),
            selection=selection,
            connect_artifact_cache=False,
            connect_source_cache=False,
            need_state=False,
        )
    )


def load_for_fetch(stream, targets, selection):
    """Load the selection as Stream.fetch() does, with the source cache connected."""
    return list(
        stream.load_selection(
            tuple(targets),
            selection=selection,
            connect_artifact_cache=False,
            connect_source_cache=True,
        )
    )


def fetch_loaded(stream, elements):
    """
    Fetch the sources of loaded `elements` into the local source cache
    (explicitly requested), as Stream.fetch() does after its own load.

    Fetching the elements that are then searched avoids instantiating every
    element and source a second time. Without BuildStream's frontend the
    scheduler runs every fetch job and fails only at the end, so one source
    that cannot be fetched must not discard the rest: returns {element full
    name: reason} for the elements whose fetch failed. Interruption raises.
    """
    from buildstream._exceptions import StreamError
    from buildstream._message import MessageType

    reasons = {}
    messenger = stream._context.messenger
    previous = messenger._message_handler

    def record(message, is_silenced=False):
        name = message.task_element_name or message.element_name
        # A job's final FAIL carries the error; earlier ones report retries.
        if name and message.message_type == MessageType.FAIL:
            reasons[name] = message.message
        elif name and message.message_type in (MessageType.ERROR, MessageType.BUG):
            reasons.setdefault(name, message.message)
        if previous is not None:
            previous(message, is_silenced=is_silenced)

    messenger.set_message_handler(record)
    try:
        stream.query_cache(elements, only_sources=True)
        stream._fetch(elements, announce_session=True)
    except StreamError as exc:
        if getattr(exc, "terminated", False):
            raise
        failed = set()
        for queue in stream.queues:
            failed.update(queue._task_group.failed_tasks)
        if not failed:
            raise
        return {name: reasons.get(name, "fetch failed") for name in sorted(failed)}
    finally:
        messenger.set_message_handler(previous)
    return {}


def release_load_state() -> None:
    """
    Drop BuildStream's global map of instantiated elements.

    BuildStream keeps every Element it creates in a class-level map until a
    session ends; with one load per option set that holds every set's graph.
    Elements still referenced elsewhere stay valid.
    """
    from buildstream.element import Element

    Element._reset_load_state()


def cleanup_stream(stream) -> None:
    try:
        stream.cleanup()
    except Exception:
        # The search is over; a failed cleanup must not replace its result.
        pass


# The interfaces used on every run or by a common option, checked before
# anything is loaded. Instance attributes only exist later; see private().
_INTERFACES = {
    "buildstream._context": {"Context": ("__enter__", "__exit__", "load", "get_cascache")},
    "buildstream._messenger": {"Messenger": ("set_message_handler",)},
    "buildstream._project": {"Project": ()},
    "buildstream._loader": {"Loader": ("load", "get_loader")},
    "buildstream._stream": {
        "Stream": (
            "init",
            "cleanup",
            "terminate",
            "set_project",
            "fetch_subprojects",
            "load_selection",
            "query_cache",
            "_fetch",
        )
    },
    "buildstream.types": {"_PipelineSelection": ("NONE", "BUILD", "RUN", "ALL")},
    "buildstream.element": {
        "Element": (
            "sources",
            "_get_full_name",
            "_query_source_cache",
            "_cached_sources",
            "_reset_load_state",
        )
    },
    "buildstream._elementsources": {
        "ElementSources": ("update_resolved_state", "is_resolved", "get_files")
    },
    "buildstream._elementsourcescache": {"ElementSourcesCache": ("load_proto",)},
    "buildstream._cas": {"CASCache": ("contains_directory",)},
    "buildstream.storage._casbaseddirectory": {"CasBasedDirectory": ("_get_digest",)},
}

_PARAMETERS = {
    ("buildstream._project", "Project", "__init__"): ("cli_options", "fetch_subprojects"),
    ("buildstream._stream", "Stream", "__init__"): ("interrupt_callback", "ticker_callback"),
    ("buildstream._stream", "Stream", "load_selection"): (
        "selection",
        "connect_artifact_cache",
        "connect_source_cache",
        "need_state",
    ),
}


def missing_interfaces():
    """Names among the private interfaces above that this BuildStream lacks."""
    missing = []
    for module_name, classes in _INTERFACES.items():
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise  # BuildStream is there but one of its dependencies is not.
            missing.append(module_name)
            continue
        for class_name, members in classes.items():
            cls = getattr(module, class_name, None)
            if cls is None:
                missing.append(f"{module_name}.{class_name}")
                continue
            missing += [f"{class_name}.{name}" for name in members if not hasattr(cls, name)]
            for (owner, name, method), parameters in _PARAMETERS.items():
                if (owner, name) != (module_name, class_name) or not hasattr(cls, method):
                    continue
                accepted = inspect.signature(getattr(cls, method)).parameters
                missing += [
                    f"{class_name}.{method}({parameter}=)"
                    for parameter in parameters
                    if parameter not in accepted
                ]
    return missing


def load_api():
    version = importlib.metadata.version("BuildStream")
    from packaging.version import Version

    if not Version("2.8") <= Version(version) < Version("3"):
        raise RuntimeError(f"BuildStream {version} is unsupported; use >=2.8,<3")
    missing = missing_interfaces()
    if missing:
        raise UnsupportedBuildStream(", ".join(missing))
    from buildstream._context import Context
    from buildstream._project import Project
    from buildstream._stream import Stream

    return Context, Project, Stream


def declared_options(directory):
    """
    Read the option declarations of the project containing `directory`.

    Parses project.conf with BuildStream's own YAML and option classes, without
    resolving values: an arch/os option whose host default is not listed would
    otherwise fail before any combination could be chosen. `(@)` includes of
    the project's own files are followed as BuildStream's first loading pass
    does. Files included from a junction need that subproject loaded, so
    options declared there are not visible here; see project_option_names().
    Returns (project name, declarations, junction includes left unread).
    """
    from buildstream import _yaml, utils
    from buildstream._options import OptionPool

    project_dir, _ = utils._search_upward_for_files(directory, ["project.conf"])
    if project_dir is None:
        raise RuntimeError(f"no project.conf found in {directory!r} or its parents")

    node = _yaml.load(os.path.join(project_dir, "project.conf"), shortname="project.conf")
    junction_includes = _process_local_includes(node, project_dir)
    pool = OptionPool(os.path.join(project_dir, node.get_str("element-path", default=".")))
    pool.load(node.get_mapping("options", default={}))

    from .option_space import Declaration

    declarations = []
    for name, option in pool._options.items():
        values = tuple(getattr(option, "values", None) or ())
        declarations.append(
            Declaration(name, option.OPTION_TYPE, values, _option_cli_value(option))
        )
    return node.get_str("name"), declarations, junction_includes


def _process_local_includes(node, project_dir):
    """
    Compose `(@)` includes of project-local files into `node`, in place.

    Uses BuildStream's own Includes, which resolves paths, nesting, recursion
    errors and composition order. Junction includes are recorded and replaced
    with nothing instead of loading the subproject. Returns their names.
    """
    from buildstream._includes import Includes
    from buildstream.node import Node

    junction_includes = []

    class _Project:
        directory = project_dir
        junction = None

    class _Loader:
        project = _Project()

    class _LocalIncludes(Includes):
        def _include_file(self, include, loader):
            name = include.as_str()
            if ":" in name:
                junction_includes.append(name)
                return Node.from_dict({}), f"junction include {name}", loader
            return super()._include_file(include, loader)

    _LocalIncludes(_Loader()).process(node, process_project_options=False)
    return junction_includes


def _option_cli_value(option):
    """An option's current value in the command-line form option_space uses."""
    if option.OPTION_TYPE == "bool":
        return "true" if option.value else "false"
    if option.OPTION_TYPE in ("flags", "element-mask"):
        return ",".join(sorted(option.value or ()))
    return option.value


def loaded_option_values(project, names):
    """Resolved values of `names` in a loaded project, in command-line form."""
    options = project.options._options
    return {name: _option_cli_value(options[name]) for name in names}


@contextmanager
def empty_flags_overrides(context, project_name, names):
    """
    Give flags options `names` an empty value while a project loads.

    The command line cannot express an empty flags value, and leaving the
    option out would inherit a user-configuration value instead. BuildStream
    applies user-configuration options before command-line ones, so this sets
    them through a copy of the context's project overrides.
    """
    if not names:
        yield
        return

    original = private(context, "_project_overrides")
    overrides = original.clone()
    if overrides.get_mapping(project_name, default=None) is None:
        overrides[project_name] = {}
    project = overrides.get_mapping(project_name)
    if project.get_mapping("options", default=None) is None:
        project["options"] = {}
    options = project.get_mapping("options")
    for name in names:
        options[name] = []

    context._project_overrides = overrides
    try:
        yield
    finally:
        context._project_overrides = original


def effective_options(project):
    """
    Every toplevel option's resolved value in command-line form, sorted by name.

    Options declared in project.conf resolve in BuildStream's first loading
    pass; options from junction includes only once the project fully loads.
    """
    for config in (project.config, project.first_pass_config):
        pool = getattr(config, "options", None)
        options = getattr(pool, "_options", None)
        if options:
            return {name: _option_cli_value(options[name]) for name in sorted(options)}
    return {}


def project_option_names(project):
    """Names of every option the loaded project declares, including included ones."""
    return set(private(project.options, "_options"))


def reset_toplevel_project(context) -> None:
    """
    Let the next Project created on `context` become its toplevel project.

    BuildStream treats the first project added to a Context as the toplevel
    (project.refs lookup, junction overrides). Loading another option set in
    the same session must not resolve refs through a previous set's project.
    """
    private(context, "_projects")
    context._projects = []


def is_user_assertion(exc) -> bool:
    """Whether a load failed on a project `(!)` assertion for these options."""
    return getattr(getattr(exc, "reason", None), "name", None) == "USER_ASSERTION"


def load_options_file(path):
    """The `options` mapping of an --options-file, as plain Python values."""
    from buildstream import _yaml

    node = _yaml.load(os.path.abspath(path), shortname=os.path.basename(path))
    data = node.strip_node_info()
    unknown = sorted(set(data) - {"options"})
    if unknown:
        from .option_space import OptionsFileError

        raise OptionsFileError(f"unknown top-level key(s): {', '.join(unknown)}")
    return data.get("options")
