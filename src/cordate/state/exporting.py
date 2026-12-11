"""Stream material exports on independent SQLite read snapshots."""

import asyncio
import copy
import threading

from cordate.errors import ResearchError
from cordate.util import digest, new_id


def authority(service, principal, material, *, snapshot=False):
    acl, stamp = service._read_authority(principal, material, snapshot=snapshot)
    if not all(spec.get("allow_export", False) for spec in acl.specs("read", material)):
        raise ResearchError("permission_denied", "Export is not granted")
    return acl, stamp


def _file_may_exist(path):
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        # Let the normal integrity check handle uncertain filesystem errors.
        pass
    return True


async def prepare(service, principal, *, args=None, expected_sha=None):
    if service._closing:
        raise ResearchError("state_not_ready", "State service is closing")
    task = asyncio.current_task()
    service._export_jobs.add(task)
    try:
        return await _prepare(service, principal, args=args, expected_sha=expected_sha)
    finally:
        service._export_jobs.discard(task)


async def _prepare(service, principal, *, args, expected_sha):
    args = copy.deepcopy(args)
    async with service._export_slots:
        binding = copy.copy(service)
        stopped = threading.Event()
        temporary = None
        published = None

        def check_cancelled():
            if stopped.is_set():
                raise ResearchError("export_cancelled", "Export was cancelled")

        def render():
            nonlocal temporary
            with service.store.read_snapshot() as store:
                reader = copy.copy(binding)
                reader.store = store
                selected = args
                if expected_sha is not None:
                    selected = store.get_local("exports", expected_sha + ":" + digest(principal.to_dict()))
                    if (not selected or digest(selected["principal"]) != digest(principal.to_dict())
                            or selected["auth_version"] != reader.common_version):
                        raise ResearchError("not_found_or_not_visible", "Export is absent or no longer authorized")
                acl, stamp = authority(reader, principal, selected["material"], snapshot=True)
                if expected_sha is not None:
                    reader._content_identity({"sha256": expected_sha, "size": 0})
                # For an absent file the same snapshot can hash it as it writes.
                if expected_sha is not None and _file_may_exist(store.content_dir / expected_sha):
                    result = reader._render_export(selected, acl, stopped=stopped)
                    if result["content_ref"]["sha256"] != expected_sha:
                        raise ResearchError("export_expired", "Material changed; export again")
                    try:
                        reader._content_exists(result["content_ref"], check=check_cancelled)
                    except ResearchError as exc:
                        if exc.code != "content_not_ready":
                            raise
                    else:
                        return selected, result, stamp, False
                temporary = store.ensure_content_staging() / new_id("export")
                with temporary.open("xb") as stream:
                    result = reader._render_export(selected, acl, stream, stopped=stopped)
                if expected_sha is not None and result["content_ref"]["sha256"] != expected_sha:
                    raise ResearchError("export_expired", "Material changed; export again")
                return selected, result, stamp, True

        worker = asyncio.create_task(asyncio.to_thread(render))
        try:
            try:
                selected, result, stamp, created = await asyncio.shield(worker)
            except asyncio.CancelledError:
                stopped.set()
                drained = asyncio.gather(worker, return_exceptions=True)
                while not drained.done():
                    try:
                        await asyncio.shield(drained)
                    except asyncio.CancelledError:
                        continue
                raise
            with service.store.transaction():
                _, current = authority(service, principal, selected["material"])
                if current != stamp:
                    raise ResearchError("export_expired", "Export authorization changed; export again")
                sha = result["content_ref"]["sha256"]
                final = service.store.content_dir / sha
                if expected_sha is None:
                    service._register_export(selected, principal, sha)
                if created:
                    existing = final.exists()
                    owned = temporary.stat()
                    temporary.replace(final)
                    if not existing:
                        published = final, owned.st_dev, owned.st_ino
            published = None
            return final if expected_sha is not None else result
        except BaseException:
            if published:
                path, device, inode = published
                try:
                    current = path.stat()
                    if (current.st_dev, current.st_ino) == (device, inode):
                        path.unlink()
                except OSError:
                    pass
            raise
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
