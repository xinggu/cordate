"""Load explicitly selected project scripts from immutable configuration bytes.

This is a Python plugin loader, not an OS sandbox. Project owners authorize the
referenced code and its imports. Unreferenced source archives are never scanned
for entry points or executed. Python source is compiled from the pinned snapshot,
while a verified cache supplies normal __file__ / relative-resource semantics.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache, wraps
import hashlib
import importlib
import importlib.abc
import importlib.util
import inspect
import keyword
import logging
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
from time import monotonic
from types import SimpleNamespace
import weakref

from cordate.errors import ResearchError

PREFIX = "tools/scripts/"
_LOCK = threading.RLock()
_SNAPSHOTS = {}
_GUARDED = set()


def _fail(code, message, **details):
    raise ResearchError(code, message, details or None)


def _relative_path(path, *, python=False):
    if (
        not isinstance(path, str)
        or not path.startswith(PREFIX)
        or "\\" in path
        or "\x00" in path
        or ":" in path
    ):
        _fail("script_reference", "Scripts must use a relative tools/scripts/ path")
    parsed = PurePosixPath(path)
    if (
        parsed.is_absolute()
        or any(part in {".", ".."} for part in path.split("/"))
        or str(parsed) != path
    ):
        _fail(
            "script_reference",
            "Script paths cannot contain traversal or empty components",
        )
    if not path[len(PREFIX) :]:
        _fail("script_reference", "Script path must name a file")
    if python:
        if not path.endswith(".py"):
            _fail(
                "script_reference",
                "Referenced project modules must be Python source files",
            )
        modules = path[len(PREFIX) : -3].split("/")
        if any(not part.isidentifier() or keyword.iskeyword(part) for part in modules):
            _fail(
                "script_reference",
                "Each script module path component must be a Python identifier",
            )
    return path


def parse_reference(reference):
    """Return (project-relative Python path, exported identifier)."""
    if not isinstance(reference, str) or not reference.startswith("script:"):
        _fail("script_reference", "Expected script:tools/scripts/<module>.py:<export>")
    value = reference[len("script:") :]
    if value.count(":") != 1:
        _fail(
            "script_reference", "Script reference needs exactly one exported identifier"
        )
    path, export = value.split(":")
    _relative_path(path, python=True)
    if not export.isidentifier() or keyword.iskeyword(export):
        _fail("script_reference", "Script export must be a Python identifier")
    return path, export


def _snapshot_files(config):
    files = {}
    for name, content in config._files.items():
        if not isinstance(name, str) or not name.startswith(PREFIX):
            continue
        _relative_path(name)
        if not isinstance(content, bytes):
            _fail(
                "script_snapshot",
                "Script snapshot entries must be immutable bytes",
                path=name,
            )
        files[name[len(PREFIX) :]] = content
    return files


def _hash_header(hasher, name, size):
    encoded = name.encode("utf-8")
    hasher.update(len(encoded).to_bytes(8, "big"))
    hasher.update(encoded)
    hasher.update(size.to_bytes(8, "big"))


def _digest(files):
    hasher = hashlib.sha256()
    for name, content in sorted(files.items()):
        _hash_header(hasher, name, len(content))
        hasher.update(content)
    return hasher.hexdigest()


def snapshot_digest(config):
    """Hash all tools/scripts content, including imported modules and resources."""
    return _digest(_snapshot_files(config))


def _safe_directory(path):
    # Do not follow a cache directory symlink into another project or location.
    if path.is_symlink():
        _fail(
            "script_cache_changed",
            "Script cache directory cannot be a symlink",
            path=str(path),
        )
    try:
        path.mkdir(exist_ok=True)
    except OSError as exc:
        _fail(
            "script_cache",
            "Cannot create script cache directory",
            path=str(path),
            reason=str(exc),
        )
    if not path.is_dir() or path.is_symlink():
        _fail(
            "script_cache_changed",
            "Script cache location is not an ordinary directory",
            path=str(path),
        )


def _layout_digest(sorted_sizes):
    hasher = hashlib.sha256()
    for name, size in sorted_sizes:
        _hash_header(hasher, name, size)
    return hasher.digest()


@dataclass(frozen=True)
class _CacheLayout:
    count: int
    digest: bytes


def _cache_paths(directory, layout):
    if directory.is_symlink() or not directory.is_dir():
        _fail("script_cache_changed", "Script cache was replaced", path=str(directory))
    paths = []
    def unreadable(exc):
        raise exc
    for current, directories, filenames in os.walk(directory, followlinks=False, onerror=unreadable):
        current = Path(current)
        for name in directories:
            if (current / name).is_symlink():
                _fail(
                    "script_cache_changed", "Script cache contains a directory symlink"
                )
        for name in filenames:
            path = current / name
            relative = path.relative_to(directory).as_posix()
            info = path.lstat()
            if len(paths) >= layout.count or not stat.S_ISREG(info.st_mode):
                _fail(
                    "script_cache_changed",
                    "Script cache contains an unrecognized file",
                    path=relative,
                )
            paths.append((relative, path, info.st_size))
    paths.sort()
    # Check the entire name/size inventory before opening any file body. Only its
    # digest and count have to cross the spawn boundary, even for many tiny files.
    if len(paths) != layout.count or _layout_digest((name, size) for name, _, size in paths) != layout.digest:
        _fail("script_cache_changed", "Cached file names or sizes differ from the pinned configuration")
    return paths


def _verify_cache(directory, expected_digest, layout, *, capture_sources=False):
    hasher = hashlib.sha256()
    sources = {}
    try:
        for name, path, size in _cache_paths(directory, layout):
            with path.open("rb") as stream:
                if os.fstat(stream.fileno()).st_size != size:
                    _fail("script_cache_changed", "Cached file size differs from the pinned configuration", path=name)
                _hash_header(hasher, name, size)
                if capture_sources and name.endswith(".py"):
                    sources[name] = stream.read(size + 1)
                    hasher.update(sources[name])
                    read = len(sources[name])
                else:
                    if capture_sources:
                        sources[name] = None
                    read = 0
                    while block := stream.read(min(256 * 1024, size - read + 1)):
                        hasher.update(block)
                        read += len(block)
                        if read > size:
                            break
                if read != size:
                    _fail("script_cache_changed", "Script cache changed during verification", path=name)
    except OSError as exc:
        _fail("script_cache_changed", "Cannot verify script cache", path=str(directory), reason=str(exc))
    if hasher.hexdigest() != expected_digest:
        _fail("script_cache_changed", "Cached content differs from the pinned configuration", path=str(directory))
    return sources


def _cache_directory(root):
    from cordate.spaces import private_directory
    working = private_directory(root)
    _safe_directory(working)
    cache = working / "script-cache"
    _safe_directory(cache)
    return cache


def _materialize(cache, code_digest, files, layout):
    destination = cache / code_digest
    if destination.exists() or destination.is_symlink():
        _verify_cache(destination, code_digest, layout)
        return destination
    staged = Path(tempfile.mkdtemp(prefix="." + code_digest + "-", dir=cache))
    try:
        for relative, content in files.items():
            target = staged / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        try:
            os.rename(staged, destination)
        except OSError:
            # Another process may have materialized the same snapshot. Never
            # replace an existing cache with unchecked local content.
            if not destination.exists() and not destination.is_symlink():
                raise
        _verify_cache(destination, code_digest, layout)
    finally:
        if staged.exists():
            shutil.rmtree(staged)
    return destination


def _lock_db(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        _fail("script_cache_changed", "Script cache lock must be an ordinary file", path=str(path))
    return sqlite3.connect(path, isolation_level=None, check_same_thread=False)


@contextmanager
def _cache_guard(cache):
    # Serialize opening and unlinking the per-version lock files across processes.
    with _LOCK:
        if cache in _GUARDED:
            # A Python finalizer may return an older lease on this same thread.
            yield
            return
        if cache.is_symlink() or cache.parent.is_symlink():
            _fail("script_cache_changed", "Script cache directory was replaced")
        with closing(_lock_db(cache / ".usage")) as guard:
            guard.execute("BEGIN IMMEDIATE")
            _GUARDED.add(cache)
            try:
                yield
            finally:
                _GUARDED.remove(cache)


def _can_prune_version(cache, marker):
    directory = cache / marker.stem
    if directory.is_symlink() or marker.is_symlink() or not marker.is_file():
        return False
    with closing(_lock_db(marker)) as probe:
        probe.execute("PRAGMA busy_timeout=0")
        try:
            probe.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 255) == sqlite3.SQLITE_BUSY:
                return False
            raise
    return True


def _remove_version(cache, marker, staged_paths):
    directory = cache / marker.stem
    # All other acquirers are still excluded by the cache guard.
    keep = marker.with_suffix(".raw-import")
    if not keep.exists() and directory.is_dir():
        shutil.rmtree(directory)
    for staged in staged_paths:
        if staged.is_dir() and not staged.is_symlink():
            shutil.rmtree(staged)
    marker.unlink(missing_ok=True)
    # Once unmarked, raw imports retain ordinary identity with no file held open.
    keep.unlink(missing_ok=True)


def _prune_version(cache, marker):
    if _can_prune_version(cache, marker):
        _remove_version(cache, marker, cache.glob("." + marker.stem + "-*"))


@lru_cache(maxsize=64)
def _sweep_orphans(cache, minute):
    # Claim idle versions before enumerating their staging paths. A live
    # lease holder can still finish materializing while we hold the guard.
    retired = []
    for marker in cache.glob("*.use"):
        if len(marker.stem) != 64 or any(c not in "0123456789abcdef" for c in marker.stem):
            continue
        try:
            if _can_prune_version(cache, marker):
                retired.append(marker)
        except (OSError, sqlite3.Error, ResearchError):
            logging.getLogger(__name__).warning("Could not retire script cache lock %s", marker, exc_info=True)
    if not retired:
        return
    staged_paths = {marker.stem: [] for marker in retired}
    try:
        with os.scandir(cache) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith(".") and name[65:66] == "-":
                    if (paths := staged_paths.get(name[1:65])) is not None:
                        paths.append(Path(entry.path))
    except OSError:
        logging.getLogger(__name__).warning("Could not enumerate abandoned script cache stages", exc_info=True)
        return
    for marker in retired:
        try:
            _remove_version(cache, marker, staged_paths[marker.stem])
        except (OSError, sqlite3.Error, ResearchError):
            logging.getLogger(__name__).warning("Could not retire script cache lock %s", marker, exc_info=True)


def _pin_directory(cache, code_digest):
    marker = cache / (code_digest + ".use")
    with _cache_guard(cache):
        if marker.with_suffix(".raw-import").exists() or (not marker.exists() and (cache / code_digest).exists()):
            # Unmarked caches may already have raw module users in another process.
            return None
        lease = _lock_db(marker)
        try:
            lease.execute("BEGIN")
            lease.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            _sweep_orphans(cache, int(monotonic() // 60))
        except BaseException:
            lease.close()
            raise
    return lease


def _unpin_directory(directory, lease):
    if lease is None:
        return
    lease.close()
    if not directory.parent.is_dir():
        return
    try:
        with _cache_guard(directory.parent):
            marker = directory.with_suffix(".use")
            if marker.exists():
                _prune_version(directory.parent, marker)
    except (OSError, sqlite3.Error, ResearchError):
        logging.getLogger(__name__).warning("Could not retire script cache %s", directory, exc_info=True)


@dataclass
class _Snapshot:
    namespace: str
    directory: Path
    files: dict
    code_digest: str
    layout: _CacheLayout
    lease: sqlite3.Connection | None
    modules: set = field(default_factory=set)
    owners: int = 0
    imported: bool = False


def _keep_import(snapshot):
    if snapshot.lease is not None:
        cache = snapshot.directory.parent
        with _cache_guard(cache):
            marker = snapshot.directory.with_suffix(".use")
            keep = marker.with_suffix(".raw-import")
            if not keep.exists():
                keep.open("xb").close()
            snapshot.lease.close()
            snapshot.lease = None
            _prune_version(cache, marker)
    snapshot.imported = True


def _release(snapshot):
    with _LOCK:
        snapshot.owners -= 1
        if snapshot.owners or snapshot.imported:
            return
        _SNAPSHOTS.pop(snapshot.namespace)
        for name in snapshot.modules:
            loader = getattr(getattr(sys.modules.get(name), "__spec__", None), "loader", None)
            if isinstance(loader, _SnapshotLoader) and loader.snapshot is snapshot:
                del sys.modules[name]
        _unpin_directory(snapshot.directory, snapshot.lease)


class _SnapshotLoader(importlib.abc.Loader):
    def __init__(self, snapshot, relative, package):
        self.snapshot, self.relative, self.package = snapshot, relative, package

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        snapshot = self.snapshot
        if self.relative is None:
            # A namespace directory does not cause unrelated files to execute.
            return
        source = snapshot.files[self.relative]
        filename = snapshot.directory / self.relative
        module.__file__ = str(filename)
        # Compile pinned bytes, not mutable local files or stale .pyc files.
        code = compile(source, str(filename), "exec", dont_inherit=True)
        exec(code, module.__dict__)


class _SnapshotFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        namespace, _, tail = fullname.partition(".")
        snapshot = _SNAPSHOTS.get(namespace)
        if snapshot is None:
            return None
        base = tail.replace(".", "/")
        package_file = (base + "/" if base else "") + "__init__.py"
        module_file = base + ".py"
        if package_file in snapshot.files:
            relative, package = package_file, True
        elif base and module_file in snapshot.files:
            relative, package = module_file, False
        elif not base or any(name.startswith(base + "/") for name in snapshot.files):
            relative, package = None, True
        else:
            # Do not fall back to files injected into the materialized cache.
            raise ModuleNotFoundError(
                "Module is absent from the pinned project snapshot: " + fullname
            )
        loader = _SnapshotLoader(snapshot, relative, package)
        snapshot.modules.add(fullname)
        origin = str(snapshot.directory / relative) if relative else None
        spec = importlib.util.spec_from_loader(
            fullname, loader, origin=origin, is_package=package
        )
        if package:
            spec.submodule_search_locations = [str(snapshot.directory / base)]
        return spec


_FINDER = _SnapshotFinder()


def _namespace(root, code_digest):
    project_key = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:20]
    return "_research_project_" + project_key + "_" + code_digest


def _prepare_snapshot(namespace, directory, code_digest, layout, files=None):
    previous = _SNAPSHOTS.get(namespace)
    if previous is not None and previous.directory != directory:
        _fail("script_snapshot", "Project namespace conflicts with another snapshot")
    lease = None
    if previous is None:
        try:
            lease = _pin_directory(directory.parent, code_digest)
        except sqlite3.Error as exc:
            _fail("script_cache", "Cannot acquire the script cache lock", reason=str(exc))
    try:
        if files is None:
            sources = _verify_cache(directory, code_digest, layout, capture_sources=previous is None)
        else:
            _materialize(directory.parent, code_digest, files, layout)
        if previous is not None:
            return previous
        if files is not None:
            sources = {name: content if name.endswith(".py") else None for name, content in files.items()}
        snapshot = _Snapshot(namespace, directory, sources, code_digest, layout, lease)
    except BaseException:
        _unpin_directory(directory, lease)
        raise
    _SNAPSHOTS[namespace] = snapshot
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)
    return _SNAPSHOTS[namespace]


def _prepared(config):
    root = Path(config.root).resolve()
    if not root.is_dir():
        _fail("script_snapshot", "Project root must be an existing directory")
    files = _snapshot_files(config)
    code_digest = _digest(files)
    layout = _CacheLayout(len(files), _layout_digest((name, len(data)) for name, data in sorted(files.items())))
    return _prepare_snapshot(_namespace(root, code_digest), _cache_directory(root) / code_digest,
                             code_digest, layout, files)


@contextmanager
def _opened_module(prepare, path):
    _relative_path(path, python=True)
    relative = path[len(PREFIX) :]
    with _LOCK:
        snapshot = prepare()
        snapshot.owners += 1
        try:
            yield _import_module(snapshot, relative, path), snapshot
        finally:
            _release(snapshot)


def _import_module(snapshot, relative, path):
    if relative not in snapshot.files:
        _fail(
            "script_missing",
            "Referenced module is absent from the pinned configuration",
            path=path,
        )
    pieces = relative[:-3].split("/")
    if pieces[-1] == "__init__":
        pieces.pop()
    elif "/".join(pieces) + "/__init__.py" in snapshot.files:
        _fail(
            "script_reference",
            "A module and package cannot share the referenced path",
            path=path,
        )
    fullname = snapshot.namespace + ("." + ".".join(pieces) if pieces else "")
    existing = sys.modules.get(fullname)
    if existing is not None:
        loader = getattr(getattr(existing, "__spec__", None), "loader", None)
        if (
            not isinstance(loader, _SnapshotLoader)
            or loader.snapshot is not snapshot
            or loader.relative != relative
        ):
            _fail("script_snapshot", "Project module namespace has been replaced")
    return importlib.import_module(fullname)


def load_module(config, path):
    """Return a raw Python module with ordinary process-lifetime import semantics."""
    with _opened_module(lambda: _prepared(config), path) as (module, snapshot):
        _keep_import(snapshot)
        return module


class _BoundExport:
    def __init__(self, handler, snapshot):
        self.handler = handler
        snapshot.owners += 1
        weakref.finalize(self, _release, snapshot).atexit = False


def load_callable(config, reference, *, managed=False):
    """Managed bindings release their namespace after the last call or owner exits."""
    return _load_callable(lambda: _prepared(config), reference, managed)


def _load_callable(prepare, reference, managed):
    path, export = parse_reference(reference)
    with _opened_module(prepare, path) as (module, snapshot):
        handler = getattr(module, export, None)
        if not callable(handler):
            _fail("script_export", "Referenced export is not callable", path=path, export=export)
        if not managed:
            _keep_import(snapshot)
            return handler, snapshot.code_digest
        owner = _BoundExport(handler, snapshot)
        if inspect.iscoroutinefunction(handler):
            @wraps(handler)
            async def bound(*args, **kwargs):
                return await owner.handler(*args, **kwargs)
        else:
            @wraps(handler)
            def bound(*args, **kwargs):
                return owner.handler(*args, **kwargs)
        return bound, snapshot.code_digest


def _call_synchronous(handler, arguments, context):
    result = handler(arguments, context)
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        _fail("tool_contract", "Process project scripts must expose synchronous handlers")
    return result


@dataclass(frozen=True)
class _CachedProcessHandler:
    reference: str
    namespace: str
    directory: Path
    code_digest: str
    layout: _CacheLayout

    def _prepare(self):
        return _prepare_snapshot(self.namespace, self.directory, self.code_digest, self.layout)

    def __call__(self, arguments, context):
        handler, _ = _load_callable(self._prepare, self.reference, managed=True)
        return _call_synchronous(handler, arguments, context)


@dataclass(frozen=True)
class _ProcessHandler:
    root: str
    reference: str
    files: tuple
    code_digest: str

    def pinned_worker(self, expected_digest):
        # A bound process tool keeps this version alive even across config edits.
        with _LOCK:
            snapshot = _SNAPSHOTS.get(_namespace(self.root, self.code_digest))
            if snapshot is None or self.code_digest != expected_digest:
                _fail("script_snapshot", "Script configuration changed while binding the process worker")
            return _CachedProcessHandler(self.reference, snapshot.namespace, snapshot.directory, self.code_digest,
                                         snapshot.layout)

    def __call__(self, arguments, context):
        config = SimpleNamespace(root=Path(self.root), _files=dict(self.files))
        if snapshot_digest(config) != self.code_digest:
            _fail("script_snapshot", "Process script snapshot digest does not match")
        handler, _ = load_callable(config, self.reference, managed=True)
        return _call_synchronous(handler, arguments, context)


def process_handler(config, reference):
    """Return a spawn-pickleable synchronous handler carrying its source snapshot."""
    path, _ = parse_reference(reference)
    files = _snapshot_files(config)
    if path[len(PREFIX) :] not in files:
        _fail(
            "script_missing",
            "Referenced module is absent from the pinned configuration",
            path=path,
        )
    entries = tuple((PREFIX + name, content) for name, content in sorted(files.items()))
    return _ProcessHandler(
        str(Path(config.root).resolve()), reference, entries, _digest(files)
    )
