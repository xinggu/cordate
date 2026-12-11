"""Project membership, synchronized checkpoints and transport lifecycle."""

from __future__ import annotations
import asyncio
from bisect import bisect_right
from itertools import chain, count, islice
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field, replace
from functools import partial
import copy
import errno
import json
import logging
import sqlite3
import math
import os
import re
import tempfile
import weakref
import shutil
import threading
import time
from pathlib import Path
from stat import S_ISREG
from cordate.errors import ResearchError
from cordate.state.content import file_stamp, verify_file_digest
from cordate.state.control_rows import COLLECTIONS, has_unfinished_execution, lease_owners, lease_resources
from cordate.state.membership import admission_endpoint, certifying_view, membership_transition
from cordate.state import token_seats
from cordate.state.triggers import TRIGGER_PAGE_COMMAND
from cordate.config.loader import validate_node_profile
from cordate.util import await_owned, canonical_json, digest, lock_exclusive, new_id, utc_now
from .security import (
    SigningKey,
    b64,
    unb64,
    verify,
    create_invitation,
    verify_invitation,
    create_publication,
    open_publication,
)
from . import join_token
from .attachments import InheritedFileReader, RETRYABLE_FILE_ERRORS
from .candidates import PublicationCandidates
from .route_pages import CheckpointRouteIndex
from .publication import PublicationCache, WRITE_MARKER_PREFIX
from .directory import (
    DIRECTORY_INLINE_BYTES, DIRECTORY_PAGE_MEMBERS, DIRECTORY_PAGES_PER_PROBE, HeartbeatDirectory, MembershipCache,
)
from .transport import IrohTransport, LEASE_HEARTBEAT_SLOTS, LONG_REPLY_METHODS, MAX_FRAME
from .protocol import PROTOCOL, NetworkCommitter, state_digest

CHECKPOINT_TTL = 3600   # Idle time; serving another chunk extends the lease.
CACHE_SWEEP_INTERVAL = 300
JOURNAL_BATCH = 32
JOURNAL_BYTES = 1024 * 1024
JOURNAL_APPLY_SECONDS = 0.020
JOURNAL_IO_PAUSE_SECONDS = 0.003
PUSH_REPLICA_LIMIT = 32
BROADCAST_CONCURRENCY = 16
FILE_REPAIR_CONCURRENCY = 8
HEARTBEAT_CONCURRENCY = 32
OFFLINE_PEERS_PER_PROBE = 8
CHUNK = 256 * 1024
MAX_CHECKPOINT = 2**63 - 1
LEASE_SECONDS = 30
LEASE_PROBE_AFTER = LEASE_SECONDS / 3
REPLICA_RETRY_SECONDS = 30
CHECKPOINT_FILE_BATCH = 32
CHECKPOINT_DIRECT_DOWNLOADS = 4
_JOURNAL_FILE_REFRESH = {"content_not_shared","journal_attachment_checkpoint"}
_UNUSABLE_PUBLICATION_BUNDLE = {"invalid_signature","invalid_publication","publication_checksum",
                                "publication_decryption","publication_mismatch"}
_LOCAL_DEPLOYMENT_CONFLICTS = {"model_forbidden", "placement_forbidden"}


async def _publication_io(operation, *args):
    # The caller owns any temporary directory used by this worker until it exits.
    return await await_owned(asyncio.create_task(asyncio.to_thread(operation,*args)))


@dataclass
class _DraftPull:
    public_key: str
    own_key: str
    task: asyncio.Task
    transferring: str | None = None


@dataclass
class _DraftFileOffer:
    public_key: str
    own_key: str
    version: str
    finished: asyncio.Future


@dataclass(frozen=True)
class _DraftCursor:
    public_key: str
    after: int
    until: int | None


@dataclass
class _CheckpointRoute:
    contact: dict
    retry_at: float | None = None
    served_content: bool = False


@dataclass
class _CheckpointWait:
    position: int
    work: asyncio.Task
    reached: asyncio.Future


class _ObsoleteAttachment(Exception):
    """A newer confirmed state no longer references this file."""


@dataclass
class _CheckpointGrant:
    ticket: dict | None
    renew_at: float
    request: Callable[[], Awaitable[dict]]
    may_retry: bool = False

    refusal: ResearchError | None = field(default=None,init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock,init=False)

    async def renew(self, now):
        observed = self.ticket
        async with self._lock:
            if self.refusal is not None:
                raise self.refusal
            if self.ticket is not None and self.ticket is not observed:
                return  # Another in-flight chunk already obtained the new grant.
            self.ticket = None
            try:
                self.ticket = await self.request()
            except ResearchError as exc:
                self.refusal = exc
                raise
            self.renew_at = now + CHECKPOINT_TTL / 2
            self.may_retry = False


async def _visit_peers(peers, visit, limit, slots=None):
    """Take the next recipient only when a worker is available."""
    pending = iter(peers)
    first = list(islice(pending, limit))

    async def worker(peer):
        while True:
            if slots is None:
                await visit(peer)
            else:
                async with slots:
                    await visit(peer)
            peer = next(pending, None)
            if peer is None:
                return

    if len(first) == 1:
        await worker(first[0])
        return
    tasks = [asyncio.create_task(worker(peer)) for peer in first]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class NetworkNode:
    def __init__(
        self,
        config,
        store,
        state,
        key=None,
        transport=None,
        join_info=None,
        heartbeat_interval=5,
    ):
        self.config, self.store, self.state = config, store, state
        self.store.ensure_content_dir()
        self.workspace = Path(config.root)
        self.node_id = config.node_id
        self.project_id = config.project_id
        network = config.project.get("network", {})
        self.mode = network.get("mode", "centralized")
        self.network_config = network
        if self.mode not in ("centralized", "decentralized"):
            raise ResearchError("invalid_network", "Unknown state synchronization mode")
        deployment = config.raw.get("deployment", {}).get("network", {})
        path = deployment.get("endpoint_key_ref") or str(
            store.path.with_suffix(".endpoint.key")
        )
        self.key_path = (Path(config.root) / path).absolute()
        self._identity_preexisted = self.key_path.exists() if key is None else False
        self._genesis_marker = Path(str(self.key_path) + ".genesis-consumed")
        self.key = key or SigningKey.load(
            self.key_path, create=not store.has_shared("network_view")
        )
        self.transport = transport or IrohTransport(
            self.key.secret,
            deployment.get("iroh"),
        )
        self._join_info = join_info
        if self._join_info is None and deployment.get("join_info_file"):
            self._join_info = json.loads(
                (Path(config.root) / deployment["join_info_file"]).read_text()
            )
        if self._join_info and join_token.grant_from(self._join_info.get("invitation")):
            grant = join_token.verify_grant(self._join_info["invitation"], self._join_info["publisher"],
                                            self.project_id, self.node_id, self.key.public)
            state.join_policy = grant.get("policy")
        self.committer = NetworkCommitter(self)
        state.committer = self.committer
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_task = None
        self._lease_heartbeat_task = None
        self._closed = False
        self._close_task = None
        self._waiting_for_address = False
        self._needs_receipt_repair = False
        self._joining = False
        self._sync_lock = asyncio.Lock()
        self._checkpoint_wait = None
        self._notified_position = 0
        self._install_lock = asyncio.Lock()
        # The checkpoint file and all of its attachments share this install's observations.
        self._checkpoint_routes = {}
        self._install_direct_contacts = None
        self._route_indexes = OrderedDict()
        self._route_index_jobs = {}
        self._route_retry_view = store.get_local("checkpoint_cache","retry_routes_after_view")
        self._route_retry_task = None
        self._route_retry_after = 0
        self._checkpoint_build = None
        self._checkpoint_backfill = None
        self._journal_backfill = None
        self._inline_build = None
        self._inline_build_key = None
        self._checkpoint_stopped = False
        store.track_checkpoint_routes()
        store.index_departures()
        self._checkpoint_locks = weakref.WeakValueDictionary()
        self._download_locks = weakref.WeakValueDictionary()
        self._content_locks = weakref.WeakValueDictionary()
        self._serving_repairs = {}
        # Each file may use two outgoing reads. Leave room for other node traffic.
        self._file_repair_slots = asyncio.Semaphore(FILE_REPAIR_CONCURRENCY)
        self._next_cache_sweep = 0.0
        self._cache_sweep = None
        self._bootstrap_peers = OrderedDict()
        self._syncing_joiner = None
        self._join_install = None
        self._source_contact = None
        self._clock = time.monotonic
        self._boot_time = self._clock()
        self._membership = MembershipCache(store)
        self.contacts = {}
        self._route_is_direct = {}
        self._last_seen = {}
        self._heartbeat_keys = {}
        self._heartbeat_requests = count(1)
        self._heartbeat_reply_order = {}
        self.peer_profiles = {}
        self._profile_keys = {}
        self.peer_uids = {}
        self.local_uid = None
        self.local_profile = lambda: self.config.raw.get("deployment", {}).get("node_profile", {})
        with store.transaction(immediate=False):
            self._observation_membership = self.membership_snapshot()
            members = self._observation_membership.view.get("members",{})
            self._member_key_counts = Counter(entry["public_key"] for entry in members.values())
            self._load_member_observations(members,heartbeat=True)
            for name,entry in members.items():
                self.contacts.setdefault(name,entry["contact"])
            if self._join_info and self.node_id not in members:
                for peer in self._join_info.get("peers",[]):
                    self.contacts.setdefault(peer["node_id"],peer["contact"])
        self._leave_wait = None
        self._pending_departure = None
        self._confirmed_exit = None
        if members.get(self.node_id,{}).get("public_key") == self.key.public:
            op = self._departure_id(self._observation_membership.view)
            registered = store.operation(op)
            if registered and registered["receipt"] is None and self._owns_departure(registered,self.node_id,self.key.public):
                self._pending_departure = op
        self.on_config = None
        self._publications = PublicationCache(store)
        self._staging_lock = asyncio.Lock()
        self._publication_build_lock = asyncio.Lock()
        self._publication_submission_lock = asyncio.Lock()
        self._publication_registrations = {}
        self.accepting_publications = True
        self.preparing_candidates = set()
        from cordate.spaces import private_directory
        self._candidates = PublicationCandidates(private_directory(self.workspace)/"publication-candidates",
                                                store,self.preparing_candidates)
        self._staged_receipts = {}
        self._local_policy_failure = None
        self._publication_error = None
        self.local_config_editing = False
        self._staged_configs = OrderedDict()
        self._publication_local_choices = weakref.WeakValueDictionary()
        self._publishing = False
        self._activation_task = None
        self._activation_pending = False
        self.activation_generation = 0
        self._activated_sha = None
        self._replica_ready = {}
        self.member_names_revision = 0
        self._authority_presence = {}
        self._directory_digest = None
        self._directory_view = None
        self._page_digests = {}
        self._next_directory_page = 0
        self._heartbeat_directory = None
        self._changed_directory_members = set()
        self._replica_retry_after = ""
        self._contact_membership = self._observation_membership
        self._probe_lock = asyncio.Lock()
        self._outbox_task = None
        self._outbox_restart = False
        self._broadcast_slots = asyncio.Semaphore(BROADCAST_CONCURRENCY)
        self._unavailable = set()
        self._draft_workers = {}
        self._draft_file_offers = OrderedDict()
        self._draft_inflight = {}
        self._draft_cursors = {}
        self._draft_view_digest = None
        self._draft_after = self.node_id
        self._lock_fd = None
        self.state.control_validator = self.validate_control
        self.block("network_starting")

    def block(self, reason):
        if self._closed:
            reason = "network_closed"
        elif self._confirmed_exit is not None:
            reason = "planned_departure"
        self._network_observation = object()
        self.state.ready = False
        self.state.blocked_reason = reason
        self._cancel_outbox()
        if reason != "arbiter_unreachable":
            self._cancel_draft_workers()

    def _acquire_process_lock(self):
        path = Path(str(self.key_path) + ".node.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            lock_exclusive(fd, blocking=False)
        except (OSError, ImportError) as exc:
            os.close(fd)
            raise ResearchError(
                "node_already_running",
                "The project endpoint identity already has a running core, or its process lock is unavailable",
            ) from exc
        self._lock_fd = fd

    def _release_process_lock(self):
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    async def start(self):
        self._acquire_process_lock()
        try:
            return await self._start()
        except BaseException as exc:
            try:
                await await_owned(asyncio.create_task(self._stop_transport()))
            except BaseException as cleanup:
                exc.add_note("Network startup cleanup also failed: " + type(cleanup).__name__)
            finally:
                self._release_process_lock()
            raise

    async def _start(self):
        self._checkpoint_stopped = False
        await await_owned(asyncio.create_task(asyncio.to_thread(self._startup_housekeeping)))
        await self._connect()
        self._heartbeat_task = asyncio.create_task(self._heartbeat())
        if self._candidates.startup_backlog:
            self._next_cache_sweep = self._clock()
            self._prune_transfer_cache()
        return self

    def _startup_housekeeping(self):
        self._publications.recover_outgoing()
        self._next_cache_sweep = self._clock() + CACHE_SWEEP_INTERVAL
        try:
            self._sweep_startup_transfers()
        except (OSError, sqlite3.OperationalError):
            logging.getLogger(__name__).warning("Could not finish startup transfer-cache cleanup", exc_info=True)
        self.store.discard_applied_preparations(self._head_summary()["position"])
        self.store.prune_membership_views()
        self.store.compact_free_pages()
        self._needs_receipt_repair = self.store.has_misbound_receipts()

    async def _connect(self):
        self._cancel_draft_workers()
        self._cancel_outbox()
        membership = self.membership_snapshot()
        view = membership.view
        needs_join = not view
        if view:
            member = view["members"].get(self.node_id)
            needs_join = member is None and self._can_resume_join()
            if not needs_join and (not member or member["public_key"] != self.key.public):
                raise ResearchError("node_identity_mismatch", "Persisted membership requires its original node key")
            if not self._waiting_for_address:
                self._refresh_contacts(membership)
        try:
            await self.transport.start(self._handle)
        except ResearchError as exc:
            if not view or exc.code != "bind_address_unavailable":
                raise
            self._waiting_for_address = True
            if self.committer.coordinator(view) != self.node_id:
                self.block(exc.code)
                return
            # The existing sole arbiter retains its normal local decision and
            # lease-expiry duties while every transport route is disconnected.
        else:
            self._waiting_for_address = False
            self.contacts[self.node_id] = self.transport.contact()
            self.store.put_local("network_contacts", self.node_id, self.contacts[self.node_id])
        if self.node_id == self.committer.coordinator(view) and (
            self._lease_heartbeat_task is None or self._lease_heartbeat_task.done()
        ):
            self._lease_heartbeat_task = asyncio.create_task(self._maintain_execution_leases())
        if needs_join:
            if self._join_info:
                await self._join()
            elif self.node_id == self.network_config.get("initial_node_id"):
                await self._genesis()
            else:
                raise ResearchError("join_information_required", "Node has no authorized genesis, checkpoint or joining information")
        try:
            await self._activate_publication()
        except ResearchError as exc:
            if exc.code not in _LOCAL_DEPLOYMENT_CONFLICTS | {"local_configuration_changed","config_invalid"} or not (
                self._publication_error and self._publication_error["code"]==exc.code
            ):
                raise
            return  # Existing verified node remains available to correct its local settings.
        try:
            await self.committer.recover()
            if self.node_id == self.committer.coordinator():
                header = self.store.get_shared("control", {})
                if any(header.get(name) for name in COLLECTIONS):
                    # Change certified row boundaries only at a new signed log position.
                    head = self._head_summary()
                    command = {"kind":"normalize_control"}
                    op = "normalize_" + head["hash"]
                    receipt = await self.committer.submit({"kind":"control", "command":command, "owner":"shared",
                        "operation_id":op, "common_version":self.state.common_version, "intent_hash":digest(command)},op)
                    if receipt["status"] != "committed":
                        raise ResearchError("control_migration_pending","Could not confirm the control layout transition")
                await self._normalize_token_usage()
            ready = await self.probe(wait_for_drafts=False,wait_for_outbox=False)
            if ready and self._route_retry_task is not None:
                await asyncio.shield(self._route_retry_task)
        except ResearchError as exc:
            self.block(exc.code)

    async def _normalize_token_usage(self):
        # A replica must replay the old digest until it reaches this signed position.
        while True:
            with self.store.lock:
                row = self.store.db.execute("SELECT key FROM shared WHERE key GLOB ? ORDER BY key LIMIT 1",
                                            (token_seats.LEGACY+"*",)).fetchone()
            if row is None:
                return
            token = row[0][len(token_seats.LEGACY):]
            command = {"kind":"normalize_join_token","token_id":token}
            op = "normalize_token_" + digest([token,self._head_summary()["hash"]])
            receipt = await self.state.submit_control_change(command, operation_id=op)
            if receipt["status"] != "committed":
                raise ResearchError("token_migration_pending","Could not confirm the token usage transition")

    def _can_resume_join(self):
        info = self._join_info
        if not info or info.get("project_id") != self.project_id:
            return False
        genesis = verify(self.store.get_shared("network_genesis"))
        if genesis["publisher"] != info.get("publisher") or genesis["initial_node_id"] == self.node_id:
            return False
        pending = self.store.get_local("network_join", "pending")
        if pending is not None:
            return (pending["node_id"] == self.node_id and pending["public_key"] == self.key.public
                    and pending["hash"] == self._head_summary()["hash"])
        # Older installations did not mark the pre-admission checkpoint. Only
        # resume a first admission with the original endpoint and no confirmed departure.
        contact = self.store.get_local("network_contacts", self.node_id, {})
        if contact.get("public_key") != self.key.public:
            return False
        return self.store.confirmed_departure_id(self.project_id,self.node_id,self.key.public) is None

    def _load_member_observations(self, members, *, heartbeat=False):
        """Recover the exact endpoint bindings for these confirmed member IDs."""
        recovered_routes = set()
        if not members:
            return recovered_routes
        with self.store.transaction(immediate=False):
            saved = self.store.local_for_keys("network_contacts",members)
            hints = self.store.local_for_keys("checkpoint_route_hints",saved)
            for name,contact in saved.items():
                if isinstance(contact,dict) and contact.get("public_key") == members[name]["public_key"]:
                    self.contacts[name] = contact
                    recovered_routes.add(name)
                    self._route_is_direct[name] = name not in hints
            keys = self._member_key_counts if heartbeat else {entry["public_key"] for entry in members.values()}
            self.peer_uids.update(self.store.local_for_keys("peer_uids",keys))
            for name,row in self.store.local_for_keys("peer_profiles",members).items():
                if (isinstance(row,dict) and row.get("public_key") == members[name]["public_key"]
                        and isinstance(row.get("value"),dict)):
                    self.peer_profiles[name] = row["value"]
                    self._profile_keys[name] = row["public_key"]
            if heartbeat:
                seen = self.store.local_for_keys("last_heartbeat",members)
                self._boot_time,wall = self._clock(),time.time()
                for name,row in seen.items():
                    if isinstance(row,dict):
                        if row.get("public_key") != members[name]["public_key"]:
                            self._last_seen[name] = self._boot_time - LEASE_SECONDS
                            continue
                        self._heartbeat_keys[name] = row["public_key"]
                        row = row.get("value")
                    # An untagged observation can expire an old grant, but cannot
                    # authorize a fresh one. Future wall times are also expired.
                    age = wall-row if type(row) in (int,float) and wall-LEASE_SECONDS < row <= wall else LEASE_SECONDS
                    self._last_seen[name] = self._boot_time - age
        return recovered_routes

    def _forget_member(self, name, public):
        self._member_key_counts[public] -= 1
        if not self._member_key_counts[public]:
            del self._member_key_counts[public]
            self.peer_uids.pop(public,None)
        known = self.contacts.get(name,{})
        guest = self._bootstrap_peers.get(known.get("public_key"),{})
        if name != self.node_id and guest.get("node_id") != name:
            self.contacts.pop(name,None)
        self._route_is_direct.pop(name,None)
        for cache in (self.peer_profiles,self._profile_keys,self._last_seen,self._heartbeat_keys,
                      self._replica_ready,self._authority_presence,self._heartbeat_reply_order):
            cache.pop(name,None)
        self._unavailable.discard(name)
        self._changed_directory_members.discard(name)

    def _refresh_contacts(self, membership, *, parent=None, change=None, readmitted=()):
        previous = self._observation_membership
        aligned = self._contact_membership is previous
        if previous is not membership:
            old = previous.view.get("members",{})
            new = membership.view.get("members",{})
            entry = (change.get("add") or change.get("remove")) if change else None
            adjacent = (isinstance(entry,dict) and previous.digest == parent
                        and membership.view.get("epoch") == previous.view.get("epoch",0)+1)
            names = (entry["node_id"],) if adjacent else chain(old,(name for name in new if name not in old))
            admitted = {}
            for name in names:
                former,now = old.get(name),new.get(name)
                if former == now and name not in readmitted:
                    continue
                if former:
                    self._forget_member(name,former["public_key"])
                if now:
                    self._member_key_counts[now["public_key"]] += 1
                    admitted[name] = now
            recovered = self._load_member_observations(admitted)
            for name,now in admitted.items():
                public = now["public_key"]
                source = self._source_contact or {}
                temporary = (name == self.node_id or self._bootstrap_peers.get(public,{}).get("node_id") == name
                             or self._joining and source.get("node_id") == name
                             or (self._install_direct_contacts or {}).get(name) == public)
                if name not in recovered and not (temporary and self.contacts.get(name,{}).get("public_key") == public):
                    self._route_is_direct.pop(name,None)
                    self.contacts[name] = now["contact"]
            self._observation_membership = membership
        if self._contact_membership is not membership:
            if not aligned:
                self._load_contacts(membership.view)
            self._contact_membership = membership
            if self._draft_workers or self._draft_cursors or self._draft_file_offers:
                self._align_draft_view(membership)

    def bind_admission_route(self, change):
        """Commit the route of a new admission alongside its signed membership."""
        admission = admission_endpoint(change)
        if admission is None:
            return
        _,name,entry = admission
        contact = entry["contact"]
        saved = self.store.get_local("network_contacts",name)
        if saved is not None and saved != contact:
            self.store.put_local("network_contacts",name,contact)
            self.store.put_local("checkpoint_route_hints",name,True)

    def _load_contacts(self, view):
        for node, member in view["members"].items():
            known = self.contacts.get(node)
            if known is None:
                # The signed directory already persists this initial route.
                self._remember_contact(node, member["contact"], persist=False)
            elif known.get("public_key") != member["public_key"]:
                with self.store.transaction():
                    self.store.put_local("network_contacts", node, member["contact"])
                    self.store.put_local("checkpoint_route_hints", node, True)
                self._route_is_direct[node] = False
                self._remember_contact(node, member["contact"], persist=False)

    def _remember_contact(self, node, contact, *, persist=True):
        known = self.contacts.get(node)
        if persist:
            if self._install_direct_contacts is not None:
                self._install_direct_contacts[node] = contact["public_key"]
            hinted = self._route_is_direct.get(node) is False
            if known != contact or hinted:
                with self.store.transaction():
                    if known != contact:
                        tracking = self._route_indexes or self._route_index_jobs
                        previous = self.store.get_local("checkpoint_cache","contact_revision") if tracking else None
                        self.store.put_local("network_contacts", node, contact)
                        if previous is not None:
                            revision = self.store.get_local("checkpoint_cache","contact_revision")
                            change = node,contact,previous,revision
                            for index in self._route_indexes.values():
                                index.observe(*change)
                            for _,_,recent in self._route_index_jobs.values():
                                recent.append(change)
                    if hinted:
                        self.store.delete_local("checkpoint_route_hints", node)
            self._route_is_direct[node] = True
        if known != contact:
            if known is None or known.get("public_key") != contact["public_key"]:
                self._contact_membership = None
            self.contacts[node] = contact
            self._unavailable.discard(node)

    async def _genesis(self):
        if self._identity_preexisted or self._genesis_marker.exists():
            raise ResearchError(
                "genesis_already_consumed",
                "Existing identity without its confirmed database must restore evidence; it cannot create a second genesis",
            )
        self._genesis_marker.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._genesis_marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(
                canonical_json(
                    {
                        "project_id": self.project_id,
                        "publisher": self.key.public,
                        "authorization": new_id("genesis"),
                    }
                )
            )
            stream.flush()
            os.fsync(stream.fileno())
        # Use the validated effective snapshot, including files inherited from a shared profile.
        files = dict(getattr(self.config, "_files", {}))
        bundle, secret = create_publication(
            files, self.project_id, self.state.common_version, self.key
        )
        metadata = bundle["body"]
        view = {
            "epoch": 1,
            "members": {
                self.node_id: {
                    "public_key": self.key.public,
                    "contact": self.transport.contact(),
                }
            },
        }
        genesis = {
            "project_id": self.project_id,
            "publisher": self.key.public,
            "initial_node_id": self.node_id,
            "common_version": self.state.common_version,
            "publication_sha256": metadata["sha256"],
            "publication_md5": metadata["md5"],
            "state_digest_algorithm": "sha256-row-sum/1",
        }
        with self.store.transaction():
            self.store.put_shared("network_genesis", self.key.envelope(genesis))
            self.store.put_shared("network_view", view)
            self.store.put_local("publication", "current", bundle)
            self.store.put_local("publication", "encryption_key", b64(secret))
            root_hash = digest({"genesis": genesis, "view": view})
            self.store.put_shared(
                "protocol_head",
                {
                    "position": 0,
                    "hash": root_hash,
                    "state_digest": state_digest(self.store),
                },
            )
        self.state.ready = True
        self.state.blocked_reason = None

    def join_info(self, node_id=None, endpoint_public=None, include_publication=False, *, grant=None):
        genesis = self.store.get_shared("network_genesis")
        if not genesis:
            raise ResearchError("not_joined", "Network genesis is unavailable")
        original = verify(genesis)
        bundle = self._publications.current()
        secret = self.store.get_local("publication", "encryption_key")
        invitation = grant
        if grant is None and self.network_config.get("join", "invite") == "invite":
            if self.key.public == original["publisher"]:
                invitation = create_invitation(
                    self.key, self.project_id, node_id, endpoint_public
                )
            elif (
                self._join_info
                and not self._join_info.get("invitation", {})
                .get("body", {})
                .get("node_id")
                and not self._join_info.get("invitation", {})
                .get("body", {})
                .get("endpoint_public")
            ):
                invitation = self._join_info.get("invitation")
            else:
                raise ResearchError(
                    "publisher_invitation_required",
                    "Only the original publisher can issue a new bound invitation",
                )
        source = (
            self.committer.coordinator() if self.mode == "centralized" else self.node_id
        )
        info = {
            "format": "cordate-join/1",
            "project_id": self.project_id,
            "publisher": original["publisher"],
            "publication_md5": bundle["body"]["md5"],
            "publication_sha256": bundle["body"]["sha256"],
            "common_version": self.state.common_version,
            "encryption_key": secret,
            "invitation": invitation,
            "peers": [
                {
                    "node_id": source,
                    "contact": (
                        self.transport.contact()
                        if source == self.node_id
                        else self.contacts[source]
                    ),
                }
            ],
        }
        if include_publication:
            info["publication"] = bundle
        return info

    def validate_control(self, command, *, certified=False):
        if command.get("kind") == TRIGGER_PAGE_COMMAND:
            if command.get("view") != self.membership_snapshot().digest:
                raise ResearchError("trigger_page_view_changed", "Trigger page belongs to another member view")
            return None
        if command.get("kind") == "network_membership":
            old = self.membership_snapshot().view
            new, added, removed = membership_transition(old, command)
            members = new["members"]
            if self.committer.coordinator() in removed:
                raise ResearchError("arbiter_required", "The designated arbiter cannot leave this project")
            if len(added) == 1 and not removed:
                member = next(iter(added))
                entry = members[member]
                if (
                    not isinstance(entry, dict)
                    or set(entry) != {"public_key", "contact"}
                    or not isinstance(entry["contact"],dict)
                    or entry["contact"].get("public_key") != entry["public_key"]
                ):
                    raise ResearchError(
                        "invalid_membership",
                        "New member endpoint identity does not match",
                    )
                joining = command.get("joining", {})
                proof = verify(joining.get("ready_proof"), entry["public_key"])
                if proof != self._join_boundary(member):
                    raise ResearchError(
                        "member_not_synchronized",
                        "New member has not signed the exact current checkpoint boundary",
                    )
                self._verify_join_permission(joining.get("invitation"), member, entry["public_key"], certified=certified)
            elif len(removed) == 1 and not added:
                member = next(iter(removed))
                proof = verify(
                    command.get("departure"), old["members"][member]["public_key"]
                )
                if proof != {
                    "project_id": self.project_id,
                    "node_id": member,
                    "view_epoch": old["epoch"],
                }:
                    raise ResearchError(
                        "invalid_departure",
                        "Planned departure must be signed by the departing member",
                    )
            else:
                raise ResearchError(
                    "invalid_membership",
                    "Membership changes admit or remove one member at a time",
                )
            return new, added, removed
        if command.get("kind") in ("set_limits", "set_master"):
            raise ResearchError(
                "publication_required",
                "Network-wide limits and master changes must use the original publisher configuration channel",
            )
        if command.get("kind") == "config_update":
            metadata = command.get("publication", {})
            staged = self.store.staged_publication_header(metadata.get("sha256", ""))
            if not staged or staged["metadata"] != metadata:
                raise ResearchError(
                    "publication_not_verified",
                    "This member has not validated the exact proposed publication",
                )
            if (
                ("release_publication_pause" in command and command["release_publication_pause"] != metadata["sha256"])
                or bool(command.get("append_policy_only")) != bool(staged.get("append_policy_only"))
                or command.get("limits") != staged["limits"]
                or command.get("master_node_id") != staged["master_node_id"]
            ):
                raise ResearchError(
                    "publication_mismatch",
                    "Protected configuration effects differ from the signed package",
                )
            master = command.get("master_node_id")
            if master is not None and master not in self.committer._membership().view["members"]:
                raise ResearchError(
                    "invalid_master", "Published master must be a confirmed member"
                )
            if staged.get("baseline_version") != self.config.version:
                raise ResearchError(
                    "local_configuration_changed",
                    "Node-local configuration changed after publication staging",
                )
            candidate = self._load_staged_config(metadata["sha256"])
            if candidate.common_version != metadata["common_version"]:
                raise ResearchError(
                    "publication_mismatch", "Staged common configuration changed"
                )

    def _recover_staging_swap(self, sha):
        """Resolve an interrupted directory swap using its committed SQLite version."""
        backup = self.store.content_dir/("config-previous-"+sha)
        if not backup.is_dir():
            return
        from cordate.config import load_project
        destination = self.store.content_dir/("config-"+sha)
        meta = self.store.staged_publication_header(sha)
        valid = False
        if meta and destination.is_dir():
            try:
                valid = load_project(destination).version == meta["version"]
            except (OSError,ResearchError):
                pass
        if valid:
            shutil.rmtree(backup)
        else:
            if meta and load_project(backup).version != meta["version"]:
                raise ResearchError("publication_changed","Neither staging directory matches the committed version")
            if destination.exists():
                shutil.rmtree(destination)
            backup.rename(destination)
        self._staged_configs.pop(sha,None)
        self._staged_receipts.pop(sha,None)

    def _remember_staged_config(self, sha, candidate):
        # Keep the last two inspected snapshots in memory. Other verified
        # versions can be reconstructed from their durable staging receipts.
        self._staged_configs[sha] = candidate
        self._staged_configs.move_to_end(sha)
        while len(self._staged_configs)>2:
            self._staged_configs.popitem(last=False)

    def _load_staged_config(self, sha):
        from cordate.config import load_project

        self._recover_staging_swap(sha)
        candidate = self._staged_configs.get(sha)
        if candidate is not None:
            self._staged_configs.move_to_end(sha)
            return candidate
        meta = self.store.staged_publication_header(sha)
        if not meta:
            raise ResearchError("publication_not_verified","Published configuration was not staged on this node")
        staged_root = self.store.content_dir / ("config-" + sha)
        candidate = load_project(staged_root if staged_root.is_dir() else meta["directory"])
        if candidate.version != meta["version"] or candidate.common_version != meta["metadata"]["common_version"]:
            raise ResearchError("publication_changed","Staged configuration changed after validation")
        self._remember_staged_config(sha,candidate)
        return candidate

    async def publish_config(self, candidate, *, submitted_files=None):
        """Original publisher stages a real package on every member before common commit.

        Active execution grants are drained by a confirmed project pause. If their
        owners have not confirmed finish yet, returns pending and heartbeat resumes
        the persisted publication job; reservations are never discarded.
        """
        baseline = self.config
        key = (baseline.version,candidate.version)
        while (registration := self._publication_registrations.get(key)) is not None:
            try:
                job = await asyncio.shield(registration)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                continue  # The previous owner left before registration.
            if self._closed or not self.accepting_publications:
                raise ResearchError("network_closed","Node is closing")
            if submitted_files is not None:
                with self.store.transaction():
                    self._remember_submission(job,candidate,submitted_files)
            return self.store.publication_receipt(job["metadata"]["sha256"])
        registration = self._publication_registrations[key] = asyncio.get_running_loop().create_future()
        try:
            with self._candidates.registering_from(candidate.root):
                job = await self._prepare_publication_job(baseline,candidate,submitted_files)
            registration.set_result(job)
            return await self._advance_publication(job)
        except asyncio.CancelledError:
            registration.cancel()
            raise
        except BaseException as exc:
            if not registration.done():
                registration.set_exception(exc)
                registration.exception()
            raise
        finally:
            del self._publication_registrations[key]

    async def _prepare_publication_job(self,baseline,candidate,submitted_files):
        async with self.preparing_publication():
            self._check_submission_baseline(baseline)
            self._publications.recover_outgoing()
            try:
                return await self._register_publication(baseline,candidate,submitted_files)
            except BaseException:
                self._publications.recover_outgoing()
                raise

    @asynccontextmanager
    async def preparing_publication(self):
        async with self._publication_submission_lock:
            if self._closed or not self.accepting_publications:
                raise ResearchError("network_closed","Node is closing")
            yield

    def _check_submission_baseline(self,baseline):
        if self._closed or not self.accepting_publications:
            raise ResearchError("network_closed","Node closed during publication preparation")
        if self.config.version!=baseline.version or self.state.common_version!=baseline.common_version:
            raise ResearchError("version_conflict","Configuration changed during publication preparation")

    def _build_outgoing(self,baseline,candidate,secret):
        from cordate.config.publication import publisher_choice_changes
        bundle,_ = create_publication(candidate._files,self.project_id,candidate.common_version,self.key,secret)
        metadata = {k:bundle["body"][k] for k in ("sha256","md5","common_version","publisher")}
        changes = publisher_choice_changes(baseline,candidate)
        transfer = self._publications.prepare_outgoing(bundle)
        return metadata,transfer,changes

    @staticmethod
    def _validate_publication_candidate(baseline,candidate,initial_node_id):
        from cordate.config import validate_update
        from cordate.config.publication import same_live_deployment_setting

        validate_update(baseline, candidate, allow_common=True)
        if candidate.project["network"]["initial_node_id"] != initial_node_id:
            raise ResearchError("identity_change", "The genesis arbitration identity is immutable")
        for key in ("network", "state_storage", "execution_source"):
            if not same_live_deployment_setting(baseline,candidate,key):
                field = "state_directory" if key == "state_storage" else key
                raise ResearchError(
                    "restart_required",
                    f"Local deployment {field} changes require a node restart",
                )

    async def _register_publication(self,baseline,candidate,submitted_files):
        genesis = verify(self.store.get_shared("network_genesis"))
        if self.key.public != genesis["publisher"]:
            raise ResearchError("publisher_required","Only the original publisher can publish common configuration")
        await _publication_io(self._validate_publication_candidate,baseline,candidate,genesis["initial_node_id"])
        self._check_submission_baseline(baseline)
        if candidate.common_version == self.state.common_version:
            raise ResearchError(
                "common_config_unchanged",
                "Use local configuration reload for deployment-only edits",
            )
        for pending in self.store.pending_publications():
            if (pending["metadata"]["common_version"] != candidate.common_version
                    or pending.get("local_candidate_version",candidate.version) != candidate.version):
                raise ResearchError(
                    "publication_busy",
                    "Finish the existing publication before changing its common configuration or local choices",
                    {"operation_id":pending["operation_id"]},
                )
        job = self.store.get_local("publication_jobs", candidate.common_version)
        new_job = job is None or job.get("phase") in {"rejected","completed"}
        if new_job:
            secret = unb64(self.store.get_local("publication","encryption_key"))
            metadata,transfer,changes = await _publication_io(self._build_outgoing,baseline,candidate,secret)
            self._check_submission_baseline(baseline)
            if self._publication_to_activate():
                raise ResearchError("version_conflict","A newer signed publication is still being activated")
            job = {
                "operation_id": "publication:" + metadata["sha256"],
                "metadata": metadata,
                "transfer": transfer,
                "phase": "staging",
                "guard_pause": True,
                "local_candidate_directory": str(candidate.root),
                "local_candidate_version": candidate.version,
                "local_baseline_version": self.config.version,
                "publisher_choices": changes,
                "resume_status": self.state._control()["project"]["status"],
            }
            self._publications.begin_outgoing_install(transfer)
        if new_job or submitted_files is not None:
            with self.store.transaction():
                if new_job:
                    self.store.put_local("publication_jobs", candidate.common_version, job)
                    self._publications.install_outgoing(transfer,metadata["sha256"])
                self._remember_submission(job,candidate,submitted_files)
        if new_job:
            self._publication_local_choices[metadata["sha256"]] = candidate
        return job

    def _remember_submission(self,job,candidate,files):
        if (files is None or job.get("local_candidate_version")!=candidate.version or
                self.store.get_local_json("publication_submissions",job["operation_id"]) is not None):
            return
        # Only legacy layouts or platform text conversion need a separate original.
        overrides = {path:text for path,text in files.items() if candidate._files.get(path)!=text.encode("utf-8")}
        submission = {"metadata":job["metadata"],"transfer":job["transfer"],"created_at":utc_now(),
                      "base_version":job["local_baseline_version"],"paths":list(files)}
        if overrides:
            submission["original_hashes"] = {p:digest(t.encode("utf-8")) for p,t in overrides.items()}
            self.store.put_local("publication_source_overrides",job["operation_id"],overrides)
        if job.get("phase")=="rejected" and job.get("error"):
            self.store.put_local("publication_staging_errors",job["operation_id"],job["error"])
        self.store.put_local("publication_submissions",job["operation_id"],submission)

    async def submitted_config_files(self, operation_id):
        if not self.can_publish_common:
            raise ResearchError("forbidden","请在原发布节点查看提交文件")
        return await _publication_io(self._publications.submitted_files,operation_id,self.project_id,self.key.public)

    async def _stage_config(self, sender, peer_public, payload):
        async with self._staging_lock:
            if self._closed:
                raise ResearchError("network_closed", "Node is closing")
            return await self._stage_config_locked(sender, peer_public, payload)

    async def _stage_config_locked(self, sender, peer_public, payload):
        genesis = verify(self.store.get_shared("network_genesis"))
        if peer_public != genesis["publisher"]:
            raise ResearchError(
                "publisher_required",
                "Common configuration must come from the original publisher",
            )
        metadata = payload["metadata"]
        ref = self._publications.validate_reference(payload["transfer"])
        sha = metadata.get("sha256") if isinstance(metadata,dict) else None
        if not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha):
            raise ResearchError("invalid_publication", "Invalid publication identity")
        self._check_cached_policy(metadata,ref)
        self._recover_staging_swap(sha)
        cached = self._staged_receipts.get(sha)
        if cached is None:
            saved = self.store.staged_publication_header(sha)
            if saved and saved.get("transfer"):
                cached = {k:saved[k] for k in ("metadata","baseline_version","transfer")}
        if (cached and cached["metadata"] == metadata and cached["transfer"] == ref
                and cached["baseline_version"] == self.config.version):
            checked = self._load_staged_config(sha)
            self._staged_receipts = {sha:cached}
            return {"staged":True, "common_version":checked.common_version}
        if cached and cached["metadata"] == metadata and cached["transfer"] == ref:
            bundle = self.store.get_local("staged_publications",sha)["bundle"]
            try:
                await self._merge_publication(metadata,ref,bundle,genesis["publisher"],sender == self.node_id,refresh=True)
            except ResearchError as exc:
                if exc.code not in _UNUSABLE_PUBLICATION_BUNDLE:
                    raise
                # The stored envelope failed verification. Obtain the exact offered bytes again.
            else:
                return {"staged":True,"common_version":metadata["common_version"]}
        data = await _publication_io(self._publications.policy_retry_bytes,ref)
        downloaded = data is None
        if downloaded:
            data = await self._download(sender, "publication_chunk", ref)
        try:
            await self._merge_publication(metadata,ref,data,genesis["publisher"],sender == self.node_id,
                                    refresh=bool(cached and cached["metadata"] == metadata))
        except ResearchError as exc:
            if downloaded and exc.code in _LOCAL_DEPLOYMENT_CONFLICTS:
                try:
                    await _publication_io(self._publications.retain_policy_conflict,ref,data)
                except (OSError,sqlite3.Error,UnicodeError):
                    logging.getLogger(__name__).warning("Unable to retain the verified offer for a local configuration retry")
            raise
        return {"staged":True,"common_version":metadata["common_version"]}

    async def _refresh_publication_stage(self, metadata, *, confirmed=False):
        """Revalidate the local half of an exact, previously authenticated package."""
        if not isinstance(metadata,dict) or not isinstance(metadata.get("sha256"),str):
            raise ResearchError("publication_not_verified","Missing verified publication metadata")
        self._check_cached_policy(metadata)
        sha = metadata["sha256"]
        cached = self._staged_receipts.get(sha)
        if cached and cached["metadata"] == metadata and cached["baseline_version"] == self.config.version:
            return
        with self.store.read_view():
            staged = self.store.staged_publication_header(sha)
            if not staged or staged["metadata"] != metadata:
                raise ResearchError("publication_not_verified","The exact published package has not been staged")
            if staged["baseline_version"] == self.config.version:
                return
            bundle = self.store.get_local("staged_publications",sha)["bundle"]
        publisher = (self._join_info or {}).get("publisher") or verify(self.store.get_shared("network_genesis"))["publisher"]
        ref = staged.get("transfer") or self._publications.write(bundle)
        try:
            await self._merge_publication(metadata,ref,bundle,publisher,self.key.public==publisher,
                                    refresh=True,confirmed=confirmed)
        except ResearchError as exc:
            if exc.code not in _UNUSABLE_PUBLICATION_BUNDLE:
                raise
            raise ResearchError("publication_not_verified","Stored publication needs a fresh verified copy",exc.to_dict()) from exc

    def _check_cached_policy(self, metadata, ref=None):
        failure = self._local_policy_failure
        if failure and (metadata,self.config.version)==failure[:2] and (ref is None or ref==failure[2]):
            raise ResearchError(**failure[3])

    async def _refresh_confirmed_publication(self, metadata, *, needed):
        try:
            self._check_local_edit()
            await self._refresh_publication_stage(metadata,confirmed=True)
            self._check_local_edit()
        except ResearchError as exc:
            if self._closed:
                raise ResearchError("network_closed", "Node is closing") from exc
            if not needed():
                return
            self._block_publication(exc)
            raise

    async def _older_publisher_choices(self, metadata, job, files, publisher):
        from cordate.config import load_project
        from cordate.config.publication import _write_files, publisher_choice_changes

        saved = self.store.get_local("staged_publications",metadata["sha256"])
        if "publisher_choices" in saved:
            return saved["publisher_choices"]
        expected = saved["baseline_version"]
        base = None
        active = self.store.get_local("publication","active_digest")
        if active:
            previous = self.store.staged_publication_header(active)
            if previous and previous["version"] == expected:
                base = self._load_staged_config(active)
        bundle = self.store.get_local("publication","current") if base is None else None
        secret = unb64(self.store.get_local("publication","encryption_key")) if base is None else None
        def reconstruct():
            original_config = base
            with tempfile.TemporaryDirectory(prefix="publication-baseline-",dir=self.store.content_dir) as temporary:
                if original_config is None:
                    original,_ = open_publication(bundle,secret,publisher,bundle["body"]["md5"],self.project_id)
                    if digest({name:digest(data) for name,data in original.items()}) != expected:
                        raise ResearchError("local_configuration_changed","Cannot recover the exact local baseline of this older publication")
                    root = Path(temporary)/"original"
                    _write_files(root,original)
                    original_config = load_project(root)
                root = Path(temporary)/"submitted"
                _write_files(root,files)
                candidate = load_project(root)
                if original_config.version != expected or candidate.version != job.get("local_candidate_version"):
                    raise ResearchError("local_configuration_changed","Older publication inputs differ from their saved versions")
                return publisher_choice_changes(original_config,candidate)
        return await _publication_io(reconstruct)

    async def _merge_publication(self, metadata, ref, bundle, publisher, own, *, refresh=False, confirmed=False):
        async with self._publication_build_lock:
            if self._closed:
                raise ResearchError("network_closed", "Node is closing")
            self._check_cached_policy(metadata,ref)
            sha = metadata["sha256"]
            cached = self._staged_receipts.get(sha)
            if (cached and cached["metadata"] == metadata and cached["transfer"] == ref
                    and cached["baseline_version"] == self.config.version):
                return
            secret = unb64(self.store.get_local("publication","encryption_key"))

            def unpack():
                envelope = json.loads(bundle) if isinstance(bundle,(bytes,bytearray)) else bundle
                files, verified = open_publication(envelope,secret,publisher,metadata["md5"],self.project_id)
                if metadata != {k:verified[k] for k in ("sha256","md5","common_version","publisher")}:
                    raise ResearchError("publication_mismatch","Staging metadata does not match signed encrypted bytes")
                return envelope, files

            envelope,files = await _publication_io(unpack)
            while not self._closed:
                baseline = self.config
                temporary = Path(tempfile.mkdtemp(prefix="config-build-", dir=self.store.content_dir))
                try:
                    built = temporary/"candidate"
                    try:
                        choices,changes,save_changes,retained = await self._publication_choices(
                            metadata,files,publisher,own,refresh,confirmed)
                        if self._closed:
                            break
                        if self.config.version != baseline.version:
                            continue
                        candidate,append_only = await _publication_io(
                            self._build_publication, choices, files, built, changes, baseline, metadata["common_version"])
                    except ResearchError as exc:
                        if self._closed:
                            break
                        if self.config.version != baseline.version:
                            continue
                        if exc.code in _LOCAL_DEPLOYMENT_CONFLICTS:
                            self._local_policy_failure = metadata,baseline.version,ref,exc.to_dict()
                        raise
                    if self._closed:
                        break
                    if self.config.version != baseline.version:
                        continue
                    if confirmed:
                        self._check_local_edit()
                    destination = self.store.content_dir / ("config-" + sha)
                    info = {
                        "append_policy_only":append_only, "metadata":metadata, "directory":str(destination),
                        "version":candidate.version, "baseline_version":baseline.version,
                        "limits":dict(candidate.project.get("limits",{})),
                        "master_node_id":candidate.project.get("master_node_id"), "bundle":envelope, "transfer":ref,
                    }
                    if save_changes:
                        info["publisher_choices"] = changes
                    if retained:
                        info["legacy_local_choices_retained"] = True
                    self._install_publication_stage(sha,destination,built,candidate,info)
                    return
                finally:
                    self._candidates.discard_detached(temporary)
            raise ResearchError("network_closed", "Node is closing")

    @staticmethod
    def _build_publication(choices, files, built, changes, baseline, common_version):
        from cordate.config import merge_published_config

        candidate = merge_published_config(choices,files,built,publisher_changes=changes)
        if candidate.common_version != common_version:
            raise ResearchError("config_mismatch","Merged node configuration differs from published common constraints")

        def without_offline_append(config):
            common = json.loads(canonical_json(config._common))
            for schema in common["states"].values():
                schema.pop("offline_append", None)
            return common

        return candidate, without_offline_append(candidate) == without_offline_append(baseline)

    async def _publication_choices(self, metadata, files, publisher, own, refresh, confirmed):
        from cordate.config import load_project

        sha = metadata["sha256"]
        local_choices = self.config
        changes = None
        retained = False
        if own:
            job = self.store.get_local("publication_jobs",metadata["common_version"])
            initial = self._publication_local_choices.get(sha)
            if not job or job["metadata"] != metadata:
                if not confirmed:
                    raise ResearchError("publication_job_missing","Publisher local deployment choices are missing")
                changes, retained = [], True
            elif initial is not None and job.get("local_baseline_version") == self.config.version:
                local_choices = replace(initial,root=self.config.root)
            elif "publisher_choices" in job:
                changes = job["publisher_choices"]
            elif refresh:
                try:
                    changes = await self._older_publisher_choices(metadata,job,files,publisher)
                except ResearchError as exc:
                    if exc.code != "local_configuration_changed" or not confirmed:
                        raise
                    # The signed decision is final. Keep the live local settings
                    # when an old job cannot identify the publisher's earlier intent.
                    changes, retained = [], True
            else:
                legacy = self._publication_local_choices.get(sha) or await _publication_io(load_project,job["local_candidate_directory"])
                if legacy.version != job["local_candidate_version"]:
                    raise ResearchError("local_configuration_changed","Publisher candidate changed before staging")
                local_choices = replace(legacy,root=self.config.root)
        save_changes = own and changes is not None and (retained or "publisher_choices" not in job)
        return local_choices,changes,save_changes,retained

    def _install_publication_stage(self, sha, destination, built, candidate, info):
        # The worker validated this private tree. Swap it and bind its receipt
        # without yielding after the final comparison against the live baseline.
        self._recover_staging_swap(sha)
        backup = self.store.content_dir/("config-previous-"+sha)
        if destination.exists():
            destination.rename(backup)
        try:
            built.rename(destination)
            with self.store.transaction():
                self.store.put_local("staged_publications",sha,info)
                self.store.delete_local("publication_retry",info["transfer"]["sha256"])
        except BaseException:
            if destination.exists():
                destination.rename(built)
            if backup.exists():
                backup.rename(destination)
            raise
        if backup.exists():
            # SQLite now points to the new tree. Move the old one into the owned
            # workspace so its deletion cannot interfere with loading or rollback.
            try:
                backup.rename(built)
            except OSError:
                logging.getLogger(__name__).warning("Could not detach old staging backup; recovery will retry",
                                                    exc_info=True)
        self._staged_receipts = {sha:{k:info[k] for k in ("metadata","baseline_version","transfer")}}
        self._local_policy_failure = None
        self._remember_staged_config(sha,replace(candidate,root=destination))

    def _check_local_edit(self):
        if self.local_config_editing:
            raise ResearchError("local_edit_in_progress","A local configuration save is still being applied")

    def _block_publication(self, exc):
        self.block(exc.code)
        self._publication_error = exc.to_dict()

    @property
    def publication_error(self):
        issue = self._publication_error
        return issue if issue and issue["code"] == self.state.blocked_reason else None

    async def _advance_publication(self, job):
        pending = {"status":"pending","operation_id":job["operation_id"],"result":{"phase":job["phase"]}}
        if self._publishing or self._closed or not self.accepting_publications:
            return pending
        self._publishing = True
        try:
            if job["phase"] == "staging":
                view = self.membership_snapshot().view
                payload = {"metadata":job["metadata"], "transfer":job["transfer"]}
                async def stage(member):
                    contact = self.contacts.get(member)
                    if member != self.node_id and (not contact or contact.get("public_key") != view["members"][member]["public_key"]):
                        return
                    try:
                        reply = await self.rpc(member, "stage_config", payload)
                    except ResearchError as exc:
                        if member != self.node_id and exc.code in {"peer_unreachable","peer_address_unavailable","transport_closed","network_closed"}:
                            if self.contacts.get(member) is contact:
                                self._unavailable.add(member)
                            return
                        raise
                    if (not isinstance(reply,dict) or reply.get("staged") is not True
                            or reply.get("common_version") != job["metadata"]["common_version"]):
                        raise ResearchError("staging_failed", "Peer did not stage the specified configuration")
                try:
                    await stage(self.node_id)
                    peers = (m for m in view["members"] if m != self.node_id and m not in self._unavailable)
                    await _visit_peers(peers,stage,BROADCAST_CONCURRENCY,self._broadcast_slots)
                except Exception as exc:
                    if self._closed or not self.accepting_publications:
                        return pending
                    error = exc.to_dict() if isinstance(exc,ResearchError) else {
                        "code":"staging_failed", "message":type(exc).__name__}
                    job.update(phase="rejected",error=error)
                    with self.store.transaction():
                        self.store.put_local("publication_jobs", job["metadata"]["common_version"], job)
                        if self.store.get_local_json("publication_submissions",job["operation_id"]) is not None:
                            self.store.put_local("publication_staging_errors",job["operation_id"],error)
                    self._retire_publication_job_candidate(job)
                    return {"status":"rejected","operation_id":job["operation_id"],"error":error}
                if self._closed or not self.accepting_publications:
                    return pending
                job["phase"] = "draining"
                self.store.put_local(
                    "publication_jobs", job["metadata"]["common_version"], job
                )
            if job["phase"] in ("draining","restoring"):
                # The decision may already be durable if the publisher restarted
                # while notifying replicas or restoring the previous status.
                previous = self.store.operation_receipt(job["operation_id"])
                if previous:
                    return await self._finish_publication(job, previous)
                pause = {"kind":"project_status","status":"paused"}
                if job.get("guard_pause"):
                    pause["publication_pause"] = job["metadata"]["sha256"]
                paused = await self.state.submit_control_change(
                    pause,
                    operation_id=job["operation_id"] + ":pause",
                )
                if paused["status"] != "committed":
                    return {
                        "status": paused["status"],
                        "operation_id": job["operation_id"],
                        "error": paused.get("error"),
                    }
                staged = self.store.staged_publication_header(job["metadata"]["sha256"])
                if not staged.get("append_policy_only") and has_unfinished_execution(
                        self.state._control()["executions"], require_unfenced=True):
                    return {
                        "status": "pending",
                        "operation_id": job["operation_id"],
                        "result": {
                            "phase": "draining",
                            "message": "Waiting for owners to confirm active execution finish",
                        },
                    }
                # Keep expensive local revalidation out of the normal ordering path.
                # The arbiter checks again and signs the authoritative verdict.
                if not self.local_config_editing:
                    try:
                        await self._refresh_publication_stage(job["metadata"])
                    except ResearchError:
                        if self._closed:
                            raise
                        # Recoverable validation errors are recorded by the signed vote below.
                command = {
                    "kind": "config_update",
                    "publication": job["metadata"],
                    "append_policy_only": staged.get("append_policy_only", False),
                    "limits": staged["limits"],
                    "master_node_id": staged["master_node_id"],
                    "resume_status": job["resume_status"],
                }
                if job.get("guard_pause"):
                    command["release_publication_pause"] = job["metadata"]["sha256"]
                receipt = await self.state.submit_control_change(command, operation_id=job["operation_id"])
                return await self._finish_publication(job, receipt)
            previous = self.store.operation(job["operation_id"])
            return (
                previous["receipt"]
                if previous and previous["receipt"]
                else {"status": "unknown", "operation_id": job["operation_id"]}
            )
        finally:
            self._publishing = False

    async def _finish_publication(self, job, receipt):
        version = job["metadata"]["common_version"]
        if receipt["status"] == "rejected":
            if job["phase"] != "restoring":
                job["phase"] = "restoring"
                self.store.put_local("publication_jobs", version, job)
            status = job["resume_status"]
            restore = {"kind":"project_status","status":status if status in ("running","paused","stopped") else "paused"}
            if job.get("guard_pause"):
                restore["release_publication_pause"] = job["metadata"]["sha256"]
            restored = await self.state.submit_control_change(restore, operation_id=job["operation_id"]+":restore")
            if restored["status"] != "committed":
                return {"status":"pending","operation_id":job["operation_id"],"result":{"phase":"restoring"},
                        "error":restored.get("error")}
            job["phase"] = "rejected"
        elif receipt["status"] == "committed":
            job["phase"] = "completed"
        else:
            return receipt
        self.store.put_local("publication_jobs", version, job)
        self._retire_publication_job_candidate(job)
        return receipt

    def _retire_publication_job_candidate(self, job):
        if not self._closed and (directory := job.get("local_candidate_directory")):
            self.retire_publication_candidate(directory)

    async def _resume_publication(self):
        for job in self.store.pending_publications():
            await self._advance_publication(job)

    def _publication_to_activate(self):
        metadata = self.store.get_shared("config_publication")
        if metadata and (self._activated_sha != metadata["sha256"] or
                         self.state.common_version != metadata["common_version"]):
            return metadata

    async def _activate_publication(self):
        if self._closed:
            raise ResearchError("network_closed", "Node is closing")
        task = self._activation_task
        if task is None or task.done():
            metadata = self._publication_to_activate()
            if not metadata:
                if self._activation_pending:
                    self._activation_pending = False
                    self._changed_directory_members.add(self.node_id)
                return
            self._activation_pending = True
            self.activation_generation += 1
            self._changed_directory_members.add(self.node_id)
            self.block("activating_common_configuration")
            task = self._activation_task = asyncio.create_task(self._adopt_publications(metadata))
            task.add_done_callback(self._activation_done)
        # A disconnected sender only stops waiting. The node owns the signed installation.
        await asyncio.shield(task)

    def _activation_done(self, task):
        if self._activation_task is task:
            self._activation_task = None
        if not task.cancelled():
            task.exception()  # Also observe failures when all request handlers disconnected.

    async def _adopt_publications(self, metadata):
        while metadata:
            if await self._apply_publication(metadata):
                self._activated_sha = metadata["sha256"]
            metadata = self._publication_to_activate()
        self._activation_pending = False
        self._changed_directory_members.add(self.node_id)

    async def _install_confirmed_files(self, metadata, staged, candidate, private, local, topic_root, owned):
        from cordate.config import load_project
        from cordate.config.publication import copy_publication_topic, discard_install_temps, write_prepared_topic
        from cordate.config.sources import local_directory, reference_directory
        from cordate.spaces import write_profile

        replacement = private / "incoming-config"
        backup = private / "previous-config"
        old_topic = private / "previous-project.yaml"
        new_topic = private / "incoming-project.yaml"
        topic = topic_root / "project.yaml"

        def prepare():
            src = local_directory(candidate.root)
            expected_ref, _ = reference_directory(src)
            if not expected_ref or "snapshot" not in expected_ref:
                raise ResearchError("publication_changed", "Signed snapshot reference is missing")
            if replacement.exists():
                shutil.rmtree(replacement)
            if owned:
                write_profile(replacement, candidate._files)
            else:
                shutil.copytree(src, replacement)
            previous_topic = topic.read_bytes() if topic.is_file() else None
            topic_changed = previous_topic != candidate._files["project.yaml"]
            if topic_changed:
                write_prepared_topic(new_topic, candidate._files["project.yaml"])
            else:
                new_topic.unlink(missing_ok=True)
            if topic_changed and previous_topic is not None:
                write_prepared_topic(old_topic, previous_topic)
            else:
                old_topic.unlink(missing_ok=True)
            return expected_ref, topic_changed, previous_topic is not None

        async def move_topic(prepared):
            # On the usual single volume only a rename is needed between the
            # two directory renames and the subsequent verification of the files.
            try:
                os.replace(prepared, topic)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                await _publication_io(copy_publication_topic, prepared, topic)

        def still_selected():
            if self._closed:
                raise ResearchError("network_closed", "Node is closing")
            return self.store.get_shared("config_publication") == metadata

        try:
            expected_ref, topic_changed, had_topic = await _publication_io(prepare)
            if not still_selected():
                return None
            local.rename(backup)
            committed = False
            try:
                replacement.rename(local)
                if topic_changed:
                    await move_topic(new_topic)
                current = await _publication_io(load_project, self.workspace)
                if not still_selected():
                    return None
                if current.version != candidate.version:
                    raise ResearchError("publication_changed", "Activated configuration differs from staging")
                staged["source"] = expected_ref
                with self.store.transaction():
                    self.store.put_local("staged_publications", metadata["sha256"], staged)
                    self.store.put_local("publication", "active_digest", metadata["sha256"])
                committed = True
            finally:
                if not committed:
                    # Keep the complete rollback tree until the prior topic is restored.
                    if local.exists():
                        local.rename(replacement)
                    if topic_changed:
                        if had_topic:
                            await move_topic(old_topic)
                        else:
                            topic.unlink(missing_ok=True)
                    backup.rename(local)
            backup.rename(replacement)
            return current
        finally:
            # A failed rollback still owns the previous directory and topic. In
            # all other cases the incoming tree is disposable, including on cancellation.
            if not backup.exists():
                await _publication_io(discard_install_temps, private, topic)

    async def _apply_publication(self, metadata):
        from cordate.config.publication import recover_publication_files
        from cordate.config.sources import local_directory, reference_directory
        from cordate.spaces import location, private_directory

        self._check_local_edit()
        private = private_directory(self.workspace)
        if (private / "previous-config").exists():
            await _publication_io(partial(recover_publication_files, database=self.store.path.resolve()),
                                  self.workspace, private)
        if self._closed:
            raise ResearchError("network_closed", "Node is closing")
        def needed():
            return self.store.get_shared("config_publication") == metadata
        if not needed():
            return False
        local = local_directory(self.workspace)
        topic_root, owned = location(self.workspace)
        active = self.store.get_local("publication", "active_digest")
        if active != metadata["sha256"] or self.config.common_version != metadata["common_version"]:
            await self._refresh_confirmed_publication(metadata,needed=needed)
            if not needed():
                return False
        staged = self.store.get_local("staged_publications",metadata["sha256"])
        if owned or local != self.workspace:
            ref, _ = reference_directory(local)
            if (active == metadata["sha256"] and (owned or ref == staged.get("source"))
                and self.config.common_version == metadata["common_version"]):
                # The signed common version still matches; keep later local edits on restart.
                candidate = self.config
            else:
                candidate = await self._install_confirmed_files(metadata,staged,self._load_staged_config(metadata["sha256"]),
                                                               private,local,topic_root,owned)
                if candidate is None:
                    return False
        else:
            candidate = self._load_staged_config(metadata["sha256"])
        previous_version = self.state.common_version
        self.state.set_config(candidate)
        self.config = candidate
        self.network_config = candidate.project.get("network", {})
        self.mode = self.network_config.get("mode", "centralized")
        if previous_version != self.state.common_version:
            self.committer.notice_attachment_configuration()
        self._cancel_draft_workers()
        self._draft_cursors.clear()
        self.store.put_local("publication", "current", staged["bundle"])
        if self.on_config:
            result = self.on_config(candidate)
            if hasattr(result, "__await__"):
                await result
        self.store.put_local("publication", "active_directory", str(candidate.root))
        return True

    def _seen_at(self, member, public_key):
        owner = self._heartbeat_keys.get(member)
        if owner is not None and owner != public_key:
            return self._boot_time
        # An untagged timestamp can still expire an existing grant; restarting
        # must never grant it a fresh interval.
        return self._last_seen.get(member, self._boot_time)

    async def check_submission_lease(self, origin, command, deliveries):
        member, public_key = origin
        self._authorize_peer(member, public_key, "submit", {})
        kind = command.get("kind")
        action = command.get("command", {}).get("kind") if kind == "control" else None
        if action == "admit":
            age = self._clock() - self._seen_at(member, public_key)
            unbound = member in self._last_seen and self._heartbeat_keys.get(member) != public_key
            if unbound or age >= LEASE_SECONDS:
                await self._expire_locked({member: public_key}, deliveries)
                raise ResearchError("lease_expired", "Renew the node heartbeat before requesting work")
        elif action == "reserve_more" or (kind == "state" and "author_proof" not in command
                                          and command.get("principal", {}).get("execution_id")):
            # Record any due revocation before the write or additional reservation is evaluated.
            if not await self._expire_locked({member: public_key}, deliveries):
                raise ResearchError("lease_revocation_pending", "Confirm expired execution rights before submitting work")

    def _member_presence(self, member, public_key, now):
        if member == self.node_id:
            return ("syncing" if self._activation_pending else "online"), float("inf")
        seen = self._last_seen.get(member, self._boot_time) if self._heartbeat_keys.get(member) == public_key else self._boot_time
        if now >= seen + LEASE_SECONDS:
            return "offline", float("inf")
        if now >= seen + LEASE_SECONDS / 2:
            return "suspect", seen + LEASE_SECONDS
        ready = self._heartbeat_keys.get(member) == public_key and self._replica_ready.get(member) is True
        return ("online" if ready else "syncing"), seen + LEASE_SECONDS / 2

    def _record_liveness(self, member, public_key, ready, *, persist, observed=None, request_order=None):
        seen, wall = observed if observed is not None else (self._clock(), time.time())
        if persist:
            self.store.put_local("last_heartbeat", member, {"public_key": public_key, "value": wall})
        self._last_seen[member] = seen
        self._heartbeat_keys[member] = public_key
        self._replica_ready[member] = ready
        self._heartbeat_reply_order[member] = next(self._heartbeat_requests) if request_order is None else request_order
        cached = self._heartbeat_directory
        if cached is not None:
            status, _ = self._member_presence(member, public_key, self._clock())
            page = cached.page_for(member)
            if page and page["presence"][member] != status:
                self._changed_directory_members.add(member)

    def membership_snapshot(self):
        return self._membership.read()

    def presence(self, members=None):
        if members is None:
            members = self.membership_snapshot().view.get("members", {})
        if self.node_id != self.committer.coordinator():
            previous = self._directory_view.view["members"] if self._directory_view else {}
            return {m: self._authority_presence.get(m, "unknown")
                    if previous.get(m, {}).get("public_key") == entry["public_key"] else "unknown"
                    for m, entry in members.items()}
        now = self._clock()
        return {member: self._member_presence(member, entry["public_key"], now)[0]
                for member, entry in members.items()}

    def _directory_snapshot(self, membership, own):
        now = self._clock()
        cached = self._heartbeat_directory
        if cached and cached.membership is membership:
            page = cached.page_for(self.node_id)
            if page and (page["member_profiles"][self.node_id] != own or page["member_uids"][self.node_id] != self.local_uid):
                self._changed_directory_members.add(self.node_id)
        elif cached:
            self._changed_directory_members.add(self.node_id)

        def build_page(names):
            members = {name: membership.view["members"][name] for name in names}
            presence = {}
            until = float("inf")
            for name, entry in members.items():
                presence[name], deadline = self._member_presence(name, entry["public_key"], now)
                until = min(until, deadline)
            return {"presence": presence, "member_profiles": self._member_profiles(members, own),
                    "member_uids": self._member_uids(members)}, until

        cached = HeartbeatDirectory.refresh(membership, now, cached, self._changed_directory_members, build_page)
        self._changed_directory_members.clear()
        self._heartbeat_directory = cached
        return cached

    async def replicate(self, decision, view, *, submitter=None):
        members = view["members"]
        command = decision["candidate"]["body"]["command"]
        inner = command.get("command", {})
        execution_change = inner.get("kind") in {"admit", "end_execution", "settle", "reserve_more", "release"}
        targeted = len(members)-1 > PUSH_REPLICA_LIMIT and (command["kind"] == "state" or execution_change
                                                            or inner.get("kind") == "normalize_join_token")
        if targeted:
            owner = command.get("principal", {}).get("node_id") or inner.get("node_id")
            targets = (n for n in dict.fromkeys((submitter,owner)) if n in members)
        else:
            targets = members

        async def send(member):
            contact = self.contacts.get(member)
            if not contact or contact.get("public_key") != members[member]["public_key"]:
                departure = inner.get("departure") or {}
                if departure.get("body",{}).get("node_id") != member:
                    return
                # The final confirmation still goes to the departing endpoint.
                # Its last authenticated route survives removal from the live map.
                saved = self.store.get_local("network_contacts",member) or {}
                contact = saved if saved.get("public_key") == members[member]["public_key"] else members[member]["contact"]
            try:
                if self.contacts.get(member) is contact:
                    await self.rpc(member, "decision", {"decision":decision})
                else:
                    await self.rpc_contact(member,contact,"decision",{"decision":decision})
            except ResearchError as exc:
                if (exc.code in {"peer_unreachable","peer_address_unavailable","transport_closed"}
                        and self.contacts.get(member) is contact):
                    self._unavailable.add(member)
            else:
                if self.contacts.get(member) is contact:
                    self._unavailable.discard(member)
        peers = (n for n in targets if n != self.node_id and n not in self._unavailable)
        await _visit_peers(peers,send,BROADCAST_CONCURRENCY,None if targeted else self._broadcast_slots)

    def member_uids(self, members=None):
        if members is None:
            members = self.membership_snapshot().view.get("members", {})
        return self._member_uids(members)

    def _member_uids(self, members):
        return {name:self.local_uid if name==self.node_id else self.peer_uids.get(entry["public_key"])
                for name,entry in members.items()}

    def _remember_uid(self, public_key, uid):
        self._remember_peers([(None, public_key, uid, None)])

    def member_profiles(self, members=None, *, own=None):
        if members is None:
            members = self.membership_snapshot().view.get("members", {})
        if own is None and self.node_id in members:
            own = self.local_profile()
        return self._member_profiles(members, own)

    def _member_profiles(self, members, own):
        profiles = {member: dict(self.peer_profiles[member]) if self._profile_keys.get(member) == entry["public_key"]
                    else {} for member, entry in members.items()}
        if self.node_id in members:
            profiles[self.node_id] = dict(own)
        return profiles

    @property
    def can_publish_common(self):
        genesis = self.store.get_shared("network_genesis", {})
        return self.key.public == genesis.get("body", {}).get("publisher")

    def status(self):
        with self.store.transaction(immediate=False):
            view = self.membership_snapshot().view
            members = view.get("members", {})
            publisher = self.can_publish_common
            return {
                "node_id": self.node_id,
                "project_id": self.project_id,
                "mode": self.mode,
                "ready": self.state.ready,
                "blocked_reason": self.state.blocked_reason,
                **({"publication_error": self.publication_error} if self.publication_error else {}),
                "members": list(members),
                "member_profiles": self.member_profiles(members),
                "arbiter": self.committer.coordinator(),
                "waiting_for_bind_address": self._waiting_for_address,
                "pending_sync": self.store.db.execute(
                    "SELECT count(*) FROM local WHERE namespace='network_outbox'"
                ).fetchone()[0],
                "presence": self.presence(members) if view else {},
                "can_issue_join_tokens": publisher,
                "can_publish_common": publisher,
                "epoch": view.get("epoch"),
                "head": self._head_summary(),
                "transport": (
                    "iroh" if isinstance(self.transport, IrohTransport) else "memory-test"
                ),
                "path": "unknown",
                "contact": self.transport.contact() if not (self._closed or self._waiting_for_address) else None,
            }

    def _peer_status(self, sender, payload):
        with self.store.transaction(immediate=False):
            summary = {
                "challenge": payload.get("challenge"),
                "protocol": PROTOCOL,
                "journal_batch": True,
                "head": self._head_summary(),
                "common_version": self.state.common_version,
            }
            if payload.get("publication_metadata") is True:
                summary["publication_metadata"] = self.store.get_shared("config_publication")
            if payload.get("trigger_scan_pages") is True:
                summary["trigger_scan_pages"] = self.membership_snapshot().digest
            if payload.get("summary_only") is True:
                return summary
            if payload.get("probe") is True:
                membership = self._membership.read()
                if not membership.view:
                    raise ResearchError("not_joined", "Node has no confirmed member view")
                own = self.local_profile()
                summary.update(view_digest=membership.digest, node_profile=own, node_uid=self.local_uid)
                if self._activation_pending:
                    summary["config_activating"] = True
                if self.node_id == self.committer.coordinator() and sender != self.node_id:
                    directory = self._directory_snapshot(membership, own)
                    summary["directory_digest"] = directory.digest
                    if directory.digest != payload.get("directory_digest"):
                        if payload.get("directory_paging") is True and (
                            len(directory.pages) > 1 or directory.size > DIRECTORY_INLINE_BYTES
                        ):
                            summary["directory_pages"] = directory.page_digests
                        else:
                            summary.update(directory.contents)
                return summary
            view = self.store.get_shared("network_view")
            members = (view or {}).get("members", {})
            arbiter = self.node_id == self.committer.coordinator()
            own = self.local_profile()
            return {
                **summary,
                "presence": self.presence(members) if arbiter else {},
                "member_profiles": self.member_profiles(members, own=own) if arbiter else {},
                "node_profile": own,
                "node_uid": self.local_uid,
                "member_uids": self.member_uids(members) if arbiter else {},
                "view": view,
                "contact": None if self._waiting_for_address else self.transport.contact(),
                "active": bool(self.store.get_local("protocol", "active")),
            }

    def _head_summary(self):
        return self.store.protocol_head_summary()

    async def _probe_trigger_page_support(self, member, membership, version):
        """Use a fresh signed status from the member's current view."""
        entry = membership.view["members"][member]
        if self.contacts.get(member, {}).get("public_key") != entry["public_key"]:
            raise ResearchError("trigger_pages_unconfirmed", "A trigger capability identity is unavailable")

        async def status(**profile):
            challenge = new_id("trigger_page")
            try:
                result = await self.rpc(member, "status", {
                    **profile, "trigger_scan_pages": True, "challenge": challenge,
                })
            except ResearchError as exc:
                raise ResearchError("trigger_pages_unconfirmed", "A trigger capability reply is unavailable") from exc
            if (not isinstance(result, dict) or result.get("protocol") != PROTOCOL
                    or result.get("challenge") != challenge):
                raise ResearchError("trigger_pages_unconfirmed", "A trigger capability reply did not confirm its probe")
            if (self.membership_snapshot().digest != membership.digest or self.state.common_version != version
                    or result.get("common_version") != version):
                raise ResearchError("trigger_page_view_changed", "Refresh the confirmed member view before trigger catch-up")
            return result

        reply = await status(summary_only=True)
        if "trigger_scan_pages" not in reply:
            # Older compact replies do not identify their member view. Check
            # the ordinary signed status before treating this as legacy support.
            known = self._directory_digest if self._directory_view is membership else None
            reply = await status(probe=True, directory_paging=True, directory_digest=known)
        if "trigger_scan_pages" in reply:
            view = reply["trigger_scan_pages"]
        elif isinstance(reply.get("view"), dict) and "view_digest" not in reply:
            view = digest(reply["view"])
        else:
            view = reply.get("view_digest")
        if view != membership.digest:
            raise ResearchError("trigger_page_view_changed", "Refresh the confirmed member view before trigger catch-up")
        return "trigger_scan_pages" in reply

    async def confirm_trigger_page_view(self):
        """Negotiate against the current signed identities before taking the commit lock."""
        membership = self.membership_snapshot()
        version = self.state.common_version
        members = membership.view.get("members", {})
        if self.node_id not in members:
            raise ResearchError("trigger_page_view_changed", "Refresh the confirmed member view before trigger catch-up")
        replies = {self.node_id: True}

        async def verify_peer(member):
            try:
                replies[member] = await self._probe_trigger_page_support(member, membership, version)
            except ResearchError:
                return

        await _visit_peers((member for member in members if member != self.node_id), verify_peer, HEARTBEAT_CONCURRENCY)
        if self.membership_snapshot().digest != membership.digest or self.state.common_version != version:
            raise ResearchError("trigger_page_view_changed", "Refresh the confirmed member view before trigger catch-up")
        if replies.keys() != members.keys():
            raise ResearchError("trigger_pages_unconfirmed", "Trigger capability is not confirmed for every current member")
        return membership.digest, version, all(replies.values())

    async def rpc(self, node_id, method, payload, *, lease_heartbeat=False):
        failure = self._local_policy_failure
        if method == "status" and failure and self.config.version == failure[1]:
            payload = {**payload,"publication_metadata":True}
        if node_id == self.node_id:
            return await self._dispatch(self.node_id, self.key.public, method, payload)
        status_order = self._heartbeat_reply_order.get(node_id, 0) if method == "status" else None
        contact = self.contacts.get(node_id)
        if not contact:
            raise ResearchError(
                "peer_address_unavailable",
                "No authenticated contact for required member",
            )
        request = self.rpc_contact
        if lease_heartbeat:
            request = partial(request, lease_heartbeat=True)
        try:
            return await request(node_id,contact,method,payload)
        except ResearchError as exc:
            if (method != "status" or self._closed or self._joining or self._waiting_for_address or self.transport.closed
                    or exc.code not in {"peer_unreachable","peer_address_unavailable"} or self.contacts.get(node_id) is not contact):
                raise
            # An older database may retain an address learned before a same-key
            # readmission. A read-only status request can try the signed route.
            member = self.membership_snapshot().view.get("members",{}).get(node_id)
            if not member or member["public_key"] != contact.get("public_key") or member["contact"] == contact:
                raise
        signed_route = member["contact"]
        result = await request(node_id,signed_route,method,payload)
        current = self.membership_snapshot().view.get("members",{}).get(node_id)
        if not current or current["public_key"] != member["public_key"]:
            raise ResearchError("synchronization_required","The member identity changed during the status request")
        if (not isinstance(result,dict) or result.get("protocol") != PROTOCOL
                or result.get("challenge") != payload.get("challenge")):
            raise ResearchError("invalid_response","The signed route did not confirm the status request")
        if (current == member and self.contacts.get(node_id) is contact
                and self._heartbeat_reply_order.get(node_id, 0) == status_order):
            self._remember_contact(node_id,signed_route)
            self._observed_checkpoint_route(node_id,signed_route)
        return result

    def _request_envelope(self, method, payload):
        return self.key.envelope({
            "project_id": self.project_id,
            "sender": self.node_id,
            "method": method,
            "protocol": PROTOCOL,
            "payload": payload,
            "contact": self.transport.contact(),
        })

    def _response_envelope(self, result):
        return self.key.envelope({"project_id": self.project_id, "sender": self.node_id, "result": result})

    async def rpc_contact(self, node_id, contact, method, payload, *, lease_heartbeat=False):
        if self._waiting_for_address:
            raise ResearchError("peer_unreachable", "Configured network address is offline")
        if method == "content_chunk":
            # This reader handles damaged sources through its transfer/recovery path.
            payload = {**payload, "direct_read":True}
        if method in ("checkpoint_manifest", "join"):
            payload = {**payload, "checkpoint_receipts_by_id": True, "checkpoint_route_pages": True}
        if method in ("decision_at", "decision_batch", "join"):
            payload = {**payload, "trigger_scan_pages": True}
        request = self.transport.request
        if lease_heartbeat and method == "status":
            request = getattr(self.transport, "request_lease_heartbeat", request)
        response = await request(
            contact,
            self._request_envelope(method, payload),
            timeout=(
                300
                if method in LONG_REPLY_METHODS
                else 3 if method == "status" else None
            ),
        )
        result = verify(response, contact["public_key"])
        if (
            result.get("project_id") != self.project_id
            or result.get("sender") != node_id
        ):
            raise ResearchError(
                "peer_identity", "Response belongs to another project or node"
            )
        if "error" in result:
            error = result["error"]
            raise ResearchError(error["code"], error["message"], error.get("details"))
        return result["result"]

    def _authorize_peer(self, sender, peer_public, method, payload):
        view = self._membership.read().view
        member = view.get("members", {}).get(sender)
        if method == "departure_confirmation":
            # Its own signed exit is available to a former endpoint, including
            # after its name was readmitted. This read never announces a route.
            return None
        if member:
            if member["public_key"] != peer_public:
                if (method == "status" and self.node_id == self.committer.coordinator()
                        and self.store.confirmed_departure_id(self.project_id,sender,peer_public)):
                    # An older reader asks for its own exit only on not_member.
                    raise ResearchError("not_member","This endpoint left the project")
                raise ResearchError("peer_identity", "Endpoint is not bound to this member")
        elif (
            self._joining
            and self._source_contact
            and self._source_contact["node_id"] == sender
            and self._source_contact["contact"]["public_key"] == peer_public
        ):
            if method not in (
                "install_checkpoint",
                "decision",
            ):
                raise ResearchError(
                    "not_member", "Only synchronization is accepted during joining"
                )
        elif method == "recover_content" and self._may_fetch_join_chunk(sender,peer_public,"content_chunk",payload):
            pass
        elif method == "publication_chunk" and self._may_fetch_join_chunk(sender,peer_public,method,payload):
            pass
        elif method in ("checkpoint_replica", "checkpoint_chunk", "content_chunk") and payload.get("transfer_ticket"):
            kind = "content_read/1" if method == "content_chunk" else "checkpoint_read/1"
            self._verify_transfer_ticket(sender, peer_public, payload, kind)
        elif method in ("checkpoint_read_ticket","checkpoint_content_ticket","checkpoint_content_tickets"):
            self._check_guest_checkpoint(sender,peer_public,payload.get("checkpoint"))
        elif method in ("checkpoint_chunk", "checkpoint_routes", "content_chunk") and self._may_fetch_join_chunk(
            sender, peer_public, method, payload
        ):
            pass
        elif method not in ("bootstrap", "join", "redeem_join_token", "join_token_chunk"):
            raise ResearchError(
                "not_member", "Endpoint is not an accepted project member"
            )
        return member

    async def _handle(self, peer_public, message):
        body = verify(message, peer_public)
        try:
            if body.get("project_id") != self.project_id:
                raise ResearchError(
                    "wrong_project", "Network message belongs to another project"
                )
            if body.get("protocol") != PROTOCOL:
                raise ResearchError("protocol_upgrade_required", "Network peers must use the same arbitrated protocol revision")
            sender = body["sender"]
            method = body["method"]
            payload = body["payload"]
            if self._confirmed_exit is not None and method != "decision":
                raise ResearchError("not_member","This endpoint completed its departure")
            if self._pending_departure is not None and method == "status":
                raise ResearchError("synchronization_required","This endpoint is resolving its own departure")
            member = self._authorize_peer(sender, peer_public, method, payload)
            bootstrap = method in ("bootstrap", "join")
            contact = body.get("contact")
            if (
                not isinstance(contact, dict)
                or contact.get("public_key") != peer_public
            ):
                raise ResearchError(
                    "peer_identity",
                    "Advertised contact does not match authenticated endpoint",
                )
            if bootstrap and not member:
                self._check_invite(sender, peer_public, payload)
            if member:
                self._remember_contact(sender,contact)
                self._unavailable.discard(sender)
                self._observed_checkpoint_route(sender, contact)
            elif bootstrap:
                # The confirmed member view will persist the initial route on admission.
                self.contacts[sender] = contact
            result = await self._dispatch(sender, peer_public, method, payload)
            return self._response_envelope(result)
        except ResearchError as exc:
            return self.key.envelope(
                {
                    "project_id": self.project_id,
                    "sender": self.node_id,
                    "error": exc.to_dict(),
                }
            )

    async def _dispatch(self, sender, peer_public, method, payload):
        if method in ("redeem_join_token", "join_token_chunk"):
            return join_token.exchange(self, sender, peer_public, payload, chunk=method == "join_token_chunk")
        if method == "departure_confirmation":
            if not isinstance(payload,dict):
                raise ResearchError("invalid_operation","Departure confirmation requires an operation ID")
            return self._departure_confirmation(sender,peer_public,payload.get("operation_id"),payload.get("voting_view"))
        if method == "status":
            return self._peer_status(sender, payload)
        if method == "directory_page":
            if self.node_id != self.committer.coordinator():
                raise ResearchError("source_restricted", "The member directory is served by the arbiter")
            membership = self._membership.read()
            if membership.digest != payload.get("view_digest"):
                return {"view_digest": membership.digest}
            index = payload.get("page")
            if type(index) is not int or not 0 <= index < membership.page_count:
                raise ResearchError("invalid_cursor", "Member directory page is outside the current view")
            directory = self._directory_snapshot(membership, self.local_profile())
            return {"view_digest": membership.digest, "page": index, "contents": directory.page(index)}
        if method == "submit":
            command = payload["command"]
            if self.node_id != self.committer.coordinator():
                raise ResearchError("not_coordinator", "Submit to the project arbiter")
            await self.expire_leases([sender])
            inner = command.get("command", {})
            if command.get("kind") == "control":
                if "publication_pause" in inner or "release_publication_pause" in inner:
                    raise ResearchError("publisher_required", "Only the publisher manages a publication pause")
                if inner.get("kind") == "normalize_join_token":
                    raise ResearchError("forbidden", "Only the arbiter normalizes a token ledger")
                if inner.get("kind") == "expire_leases":
                    raise ResearchError("forbidden", "Only the arbiter expires execution rights")
                if inner.get("kind") == "admit" and inner.get("node_id") != sender:
                    raise ResearchError("identity_mismatch", "An admission must originate at its owner")
                if inner.get("kind") == "release":
                    slot = self.state._control()["slots"].get(inner.get("instance_id"))
                    if slot and slot["node_id"] != sender:
                        raise ResearchError("identity_mismatch", "Only the owning node may release an instance")
                if inner.get("kind") in {"end_execution","settle","reserve_more"}:
                    ex = self.state._control()["executions"].get(inner.get("execution_id"))
                    if ex and ex["node_id"] != sender:
                        raise ResearchError("identity_mismatch", "Execution accounting belongs to its origin")
            if command.get("kind") == "state":
                if "author_proof" not in command and command.get("principal", {}).get("node_id") != sender:
                    raise ResearchError("identity_mismatch", "Relayed state requires the original author's signature")
                return await self.committer.submit_state(command,payload["operation_id"],origin=(sender,peer_public))
            page_view = (await self.confirm_trigger_page_view()
                         if inner.get("kind") == TRIGGER_PAGE_COMMAND and self.store.operation_receipt(payload["operation_id"]) is None
                         else None)
            async with self.committer.ordered() as deliveries:
                if (inner.get("kind") == "network_membership" and inner.get("departure")
                        and "departure_head" in payload and
                        (payload["departure_head"] != self._head_summary() or self.store.get_local("protocol", "active"))):
                    raise ResearchError("synchronization_required", "Catch up before confirming departure")
                return await self.committer.coordinate(command, payload["operation_id"], deliveries=deliveries,
                                                       origin=(sender,peer_public), page_view=page_view)
        if method == "prepare":
            if sender != self.committer.coordinator():
                raise ResearchError(
                    "not_coordinator", "Only current coordinator may prepare"
                )
            return self.committer.prepare(payload["candidate"])
        if method == "decision":
            # Certificates, not sender alone, determine validity; needed for relay and recovery.
            original = payload["decision"]["candidate"]["body"]["command"]
            body = payload["decision"]["candidate"]["body"]
            self._check_exit_boundary(body)
            if (not self._joining and sender == self.committer.coordinator()
                    and body["position"] > self._head_summary()["position"] + 1):
                self.committer.verify_gap_notice(payload["decision"])
                self._notified_position = max(self._notified_position, body["position"])
                # A notified replica may still be catching up on batched work. Fence new
                # online work until its heartbeat has validated the missing sequence.
                self.block("synchronization_required")
                raise ResearchError("synchronization_required", "Fetch earlier confirmed decisions first")
            content_access = None
            if (payload["decision"]["outcome"]=="committed" and body["position"]>self._head_summary()["position"]
                    and original.get("kind")=="control" and original["command"].get("kind")=="config_update"):
                self.committer.check_decision(payload["decision"])
                await self._refresh_confirmed_publication(original["command"].get("publication"),
                    needed=lambda: body["position"] > self._head_summary()["position"])
            attachment = self.command_attachment(original) if payload["decision"]["outcome"] == "committed" else None
            if attachment and body["position"] > self._head_summary()["position"]:
                # Validate before any file I/O. The apply transaction checks again after the await.
                self.committer.check_decision(payload["decision"])
                content_access = await self.prepare_contents(original, source=sender, grant_access=False,
                                                            attachment=attachment, certified=True)
            notice = self._pending_head_notice(body["position"])
            wait = self._checkpoint_wait
            replaying_trigger = (wait is not None and wait.work is asyncio.current_task() and not self._joining
                                 and original.get("kind") == "control"
                                 and original.get("command", {}).get("kind") == TRIGGER_PAGE_COMMAND
                                 and self._checkpoint_backfill is None and self._journal_backfill is None)
            checkpoint_pages = None
            with self.store.lock:
                replaying_trigger = replaying_trigger and not self.store.db.in_transaction
                try:
                    with self.store.transaction():
                        self._check_exit_boundary(body)  # File and configuration reads can yield to a departure.
                        advancing = body["position"] > self._head_summary()["position"]
                        if content_access and advancing:
                            self.store.grant_content_access(**content_access)
                        result = self.committer.apply_decision(payload["decision"])
                        if replaying_trigger and advancing and result["status"] == "committed":
                            created = result["result"]["created"]
                            if created:
                                pages = self.store.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
                                if (0 < pages <= created
                                        and self.store.db.execute("PRAGMA main.journal_mode").fetchone()[0] == "wal"):
                                    # The receipt is written. FULL still flushes the WAL at COMMIT;
                                    # the independent backfill can copy database pages afterward.
                                    checkpoint_pages = pages
                                    self.store.db.execute("PRAGMA wal_autocheckpoint=0")
                finally:
                    if checkpoint_pages is not None:
                        self.store.resume_wal_autocheckpoint(checkpoint_pages)
            backfill = None
            if checkpoint_pages is not None:
                backfill = self._journal_backfill = asyncio.create_task(self._backfill_journal_wal())
            try:
                if result["status"] == "committed":
                    if (advancing and not self._joining and original.get("command",{}).get("departure")
                            and self._owns_departure({"command":original},self.node_id,self.key.public)):
                        self._confirmed_exit = body["position"],body["operation_id"]
                        self._pending_departure = None
                        self.block("planned_departure")
                    self.committer._notice_attachment_revision(original)
                if original.get("command", {}).get("kind") == "network_membership":
                    self._refresh_contacts(self.membership_snapshot(),parent=body["view_digest"],change=original["command"])
                await self._activate_publication()
                self._notice_confirmed_head(notice)
                return result
            finally:
                if backfill is not None:
                    await await_owned(backfill)
        if method == "stage_config":
            return await self._stage_config(sender, peer_public, payload)
        if method in ("draft_manifest","draft_fetch","draft_batch") and self.mode != "decentralized":
            raise ResearchError("source_restricted","Peer draft exchange requires decentralized synchronization")
        if method == "draft_manifest":
            return self._draft_manifest(payload)
        if method == "draft_fetch":
            op = payload.get("operation_id")
            if not isinstance(op,str):
                raise ResearchError("invalid_cursor","Invalid draft ID")
            raw = self.store.queued_draft_json(op)
            return json.loads(raw) if raw is not None else None
        if method == "draft_batch":
            return self._draft_batch(payload)
        if method == "decision_batch":
            if self.node_id != self.committer.coordinator():
                raise ResearchError("source_restricted", "Only the arbiter serves journal recovery")
            start, end = payload.get("start"), payload.get("end")
            if (type(start) is not int or type(end) is not int or start < 1
                    or not start <= end < start + JOURNAL_BATCH):
                raise ResearchError("invalid_cursor", "Invalid recovery journal range")
            return {"decisions": self._journal_page(start, end, check_files=payload.get("journal_file_recovery") is not True,
                                                    trigger_pages=payload.get("trigger_scan_pages") is True)}
        if method == "decision_at":
            if self.node_id != self.committer.coordinator():
                raise ResearchError("source_restricted", "Only the arbiter serves journal recovery")
            decision = self.store.get_local("protocol_decisions", str(payload["position"]))
            if payload.get("trigger_scan_pages") is not True and self._is_trigger_page(decision):
                return None  # Existing readers already fall back to a signed checkpoint on a journal gap.
            if payload.get("journal_file_recovery") is not True and self._journal_body(decision) is not None:
                if self._journal_file_retired(decision):
                    return None
            return decision
        if method == "current_config":
            if self.node_id != self.committer.coordinator():
                raise ResearchError("source_restricted", "Obtain the signed publication from the arbiter")
            meta = self.store.get_shared("config_publication")
            if not meta:
                raise ResearchError("config_mismatch","No updated publication is available")
            return {"metadata": meta, "transfer": self._confirmed_transfer(meta)}
        if method == "checkpoint_manifest":
            if (
                self.mode == "centralized"
                and self.node_id != self.committer.coordinator()
            ):
                raise ResearchError(
                    "source_restricted",
                    "Centralized synchronization comes from the current master",
                )
            if sender != self.node_id and self._requires_journal_only(payload):
                await self._advance_legacy_replica(sender)
            minimum = payload.get("min_position", 0)
            if type(minimum) is not int or not 0 <= minimum <= self._head_summary()["position"]:
                raise ResearchError("invalid_cursor", "Checkpoint boundary is outside the confirmed log")
            return await self._checkpoint_manifest(min_position=minimum, inline_routes=payload.get("checkpoint_route_pages") is not True)
        if method == "checkpoint_read_ticket":
            sha = payload.get("checkpoint")
            self._check_guest_checkpoint(sender,peer_public,sha)
            if not await self._renew_checkpoint(sha):
                raise ResearchError("checkpoint_expired","The offered checkpoint is no longer staged")
            self._check_guest_checkpoint(sender,peer_public,sha)
            return self._transfer_ticket("checkpoint_read/1",sender,peer_public,sha)
        if method in ("checkpoint_content_ticket","checkpoint_content_tickets"):
            self._check_guest_checkpoint(sender,peer_public,payload.get("checkpoint"))
            single = method == "checkpoint_content_ticket"
            hashes = [payload.get("sha256")] if single else payload.get("hashes")
            if (not isinstance(hashes,list) or not 1 <= len(hashes) <= CHECKPOINT_FILE_BATCH
                    or any(not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha) for sha in hashes)):
                raise ResearchError("invalid_content","Invalid checkpoint attachment digest list")
            rows = self.store.db.execute("""SELECT value FROM json_each(?) AS requested WHERE EXISTS (
                SELECT 1 FROM records WHERE owner='shared' AND json_extract(body,'$.content_ref.sha256')=requested.value)""",
                (canonical_json(list(dict.fromkeys(hashes))),))
            tickets = {sha:self._transfer_ticket("content_read/1", sender, peer_public, sha) for (sha,) in rows}
            if single:
                if not tickets:
                    raise ResearchError("content_not_shared", "Attachment is unavailable for this checkpoint transfer")
                return tickets[hashes[0]]
            return tickets
        if method == "checkpoint_replica":
            if self.mode != "decentralized" or self._needs_receipt_repair:
                raise ResearchError("source_restricted", "This node cannot serve a replica checkpoint")
            sha = payload["sha256"]
            if not await self._renew_checkpoint(sha):
                if self._head_summary() != payload["head"]:
                    raise ResearchError("checkpoint_expired", "Requested boundary is unavailable here")
                local = await self._checkpoint_manifest(inline_routes=payload.get("checkpoint_route_pages") is not True)
                if local["body"]["sha256"] != sha:
                    raise ResearchError("checkpoint_expired", "Replica has different checkpoint bytes")
            if self.mode != "decentralized" or self._needs_receipt_repair:
                raise ResearchError("source_restricted", "This node cannot serve a replica checkpoint")
            self._authorize_peer(sender,peer_public,method,payload)
            return {"sha256":sha}
        if method == "checkpoint_chunk":
            self._chunk_bounds(payload)
            if not await self._renew_checkpoint(payload.get("sha256"), recheck=lambda:
                    self._authorize_peer(sender,peer_public,method,payload)):
                raise ResearchError("checkpoint_expired", "Request a new checkpoint manifest")
            return self._read_chunk("checkpoints", payload)
        if method == "checkpoint_routes":
            return await self._checkpoint_route_page(sender,peer_public,payload)
        if method == "publication_chunk":
            return self._read_chunk("publications", payload)
        if method == "recover_content":
            return await self._recover_published_content(sender,peer_public,payload)
        if method == "content_chunk":
            if (not payload.get("direct_read") and not payload.get("transfer_ticket") and sender != self.node_id
                    and self.node_id == self.committer.coordinator()):
                # Older readers only retry the source of a signed decision. Serve
                # them a checked local copy when the file is currently shared.
                self._chunk_bounds(payload)
                sha = payload.get("sha256")
                if not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha):
                    raise ResearchError("invalid_content","Invalid content identifier")
                if not self.state._content_verifier.known_good(sha):
                    size = self.store.shared_content_size(sha)
                    if size is not None:
                        await self._recover_published_content(sender,peer_public,{"sha256":sha,"size":size},serve_here=True)
            if self.mode == "centralized" and self.committer.coordinator() not in (sender,self.node_id):
                return self._read_chunk("content",payload,allow_pending=False)
            return self._read_chunk("content", payload)
        if method == "install_checkpoint":
            if not self._joining:
                raise ResearchError(
                    "not_joining", "Unsolicited checkpoint install is not allowed"
                )
            if not self._source_contact or self._source_contact["node_id"] != sender or self._source_contact["contact"]["public_key"] != peer_public:
                raise ResearchError("source_restricted", "Admission must come from the authenticated arbiter")
            if "decisions" in payload:
                page = payload["decisions"]
                if not isinstance(page, list) or not 1 <= len(page) <= JOURNAL_BATCH:
                    raise ResearchError("invalid_journal", "Admission requires one bounded journal page")
                for decision in page:
                    await self._dispatch(sender, peer_public, "decision", {"decision": decision})
            else:
                await self._install_manifest(sender, payload["manifest"])
            ready = self._join_boundary(self.node_id)
            return {
                "head": ready["head"],
                "state_digest": ready["state_digest"],
                "ready_proof": self.key.envelope(ready),
            }
        if method == "bootstrap":
            return self._bootstrap(sender, peer_public, payload)
        if method == "join":
            return await self._admit_member(sender, peer_public, payload)
        raise ResearchError("unknown_message", "Unknown project network message")

    def _verify_join_permission(self, invitation, sender, public_key, *, certified=False):
        genesis = verify(self.store.get_shared("network_genesis"))
        if join_token.grant_from(invitation):
            grant = join_token.verify_grant(invitation, genesis["publisher"], self.project_id, sender, public_key)
            join_token.check_seat(self.store,grant,sender,public_key)
        elif self.network_config.get("join", "invite") == "invite":
            # A verified YES certifies the original admission. Signature, project,
            # endpoint and seat still apply when a replica later replays that decision.
            verify_invitation(invitation, genesis["publisher"], self.project_id, sender, public_key,
                              None if certified else time.time())
        return genesis

    def _check_invite(self, sender, peer_public, payload):
        genesis = self._verify_join_permission(payload.get("invitation"), sender, peer_public)
        if payload.get("common_version") != self.state.common_version:
            raise ResearchError(
                "config_mismatch", "Joining node has a different common configuration"
            )
        self._prune_bootstrap_peers()
        self._bootstrap_peers[peer_public] = {"node_id":sender,"time":self._clock()}
        self._bootstrap_peers.move_to_end(peer_public)
        return genesis

    def _prune_bootstrap_peers(self):
        if not self._bootstrap_peers:
            return
        cutoff = self._clock()-CHECKPOINT_TTL
        members = self.membership_snapshot().view.get("members",{})
        for _ in range(64):
            if not self._bootstrap_peers:
                break
            key, grant = next(iter(self._bootstrap_peers.items()))
            if grant["time"]>cutoff:
                break
            node = grant["node_id"]
            if self._syncing_joiner == (node,key):
                self._touch_bootstrap_peer(key)
                continue
            self._bootstrap_peers.pop(key)
            if node not in members and self.contacts.get(node,{}).get("public_key")==key:
                self.contacts.pop(node,None)

    def _touch_bootstrap_peer(self, key):
        grant = self._bootstrap_peers.get(key)
        if grant is not None:
            grant["time"] = self._clock()
            self._bootstrap_peers.move_to_end(key)

    async def _join_offer(self, sender, public, payload, manifest):
        sha = manifest["body"]["sha256"]
        routes = await self._replica_routes(self.node_id, sender, sha)
        # The build and replica selection can outlive an idle guest grant or a configuration.
        # Issue the offer and refresh its grant together after the final await.
        if manifest["body"]["common_version"] != self.state.common_version:
            raise ResearchError("config_mismatch", "Retry with the current signed configuration")
        members = self.membership_snapshot().view["members"]
        if sender in members and members[sender]["public_key"] != public:
            raise ResearchError("node_identity_mismatch", "Node ID already has another endpoint key")
        self._check_invite(sender, public, payload)
        self._bootstrap_peers[public]["checkpoint"] = sha
        self._bootstrap_peers[public]["checkpoint_view_digest"] = manifest["body"]["view_digest"]
        self._bootstrap_peers[public]["checkpoint_version"] = manifest["body"]["common_version"]
        if self.mode == "decentralized" and len(members) > 1:
            offered = {**manifest["body"], "replicas":dict(routes)}
            if routes:
                offered["transfer_ticket"] = self._transfer_ticket("checkpoint_read/1", sender, public, sha)
                offered["content_ticket_batch"] = CHECKPOINT_FILE_BATCH
                offered["checkpoint_ticket_renewal"] = True
            manifest = self.key.envelope(offered)
        return {"status":"checkpoint_required", "manifest":manifest}

    def _check_guest_checkpoint(self, sender, public, sha):
        grant = self._bootstrap_peers.get(public, {})
        if (self.mode != "decentralized" or self.node_id != self.committer.coordinator()
                or not sha or grant.get("node_id") != sender or grant.get("checkpoint") != sha
                or grant.get("checkpoint_version") != self.state.common_version
                or not self._may_fetch_join_chunk(sender,public,"checkpoint_chunk",{"sha256":sha})):
            raise ResearchError("not_member","A current grant for this checkpoint is required")

    def _transfer_ticket(self, kind, sender, public, sha):
        return self.key.envelope({"type":kind, "project_id":self.project_id, "reader":sender,
            "public_key":public, "sha256":sha, "common_version":self.state.common_version,
            "expires":time.time()+CHECKPOINT_TTL})

    def _bound_transfer_ticket(self, sender, public, payload, kind):
        genesis = self.store.get_shared("network_genesis")
        if self.mode != "decentralized" or not genesis:
            raise ResearchError("not_member", "A verified checkpoint grant is required")
        ticket = verify(payload["transfer_ticket"], verify(genesis)["publisher"])
        if (ticket.get("type") != kind or ticket.get("project_id") != self.project_id
                or ticket.get("common_version") != self.state.common_version
                or ticket.get("reader") != sender or ticket.get("public_key") != public
                or ticket.get("sha256") != payload.get("sha256") or type(ticket.get("expires")) not in (int,float)):
            raise ResearchError("not_member", "Checkpoint read grant does not apply")
        return ticket

    def _verify_transfer_ticket(self, sender, public, payload, kind="checkpoint_read/1"):
        ticket = self._bound_transfer_ticket(sender,public,payload,kind)
        if ticket["expires"] <= time.time():
            raise ResearchError("not_member", "Checkpoint read grant does not apply")

    def _join_boundary(self, member):
        return {"project_id": self.project_id, "node_id": member,
                "common_version": self.state.common_version, "head": self._head_summary(),
                "state_digest": state_digest(self.store)}

    def _may_fetch_join_chunk(self, sender, key, method, payload):
        if method not in ("publication_chunk","checkpoint_routes") and self._syncing_joiner == (sender, key):
            return True
        grant = self._bootstrap_peers.get(key, {})
        if grant.get("node_id") != sender or self._clock() - grant["time"] >= CHECKPOINT_TTL:
            return False
        sha = payload.get("sha256")
        if not isinstance(sha, str):
            return False
        if method == "publication_chunk":
            allowed = grant.get("publication") == sha
        elif method == "content_chunk" and sha in grant.get("journal_contents", ()):
            allowed = True  # _read_chunk also verifies the reference is still shared.
        elif not grant.get("checkpoint"):
            return False
        elif method == "checkpoint_routes":
            allowed = grant["checkpoint"] == sha and grant.get("checkpoint_view_digest") == payload.get("view_digest")
        elif method == "checkpoint_chunk":
            allowed = grant["checkpoint"] == sha
        else:
            allowed = self.store.shared_content_referenced(sha)
        if allowed:
            self._touch_bootstrap_peer(key)
        return allowed

    def _bootstrap(self, sender, peer_public, payload):
        self._check_invite(sender, peer_public, payload)
        if self.mode == "centralized" and self.node_id != self.committer.coordinator():
            raise ResearchError(
                "source_restricted", "Obtain centralized configuration from the master"
            )
        transfer = self._publication_transfer()
        self._bootstrap_peers[peer_public]["publication"] = transfer["sha256"]
        return {
            "publication": transfer,
            "coordinator": {"node_id": self.committer.coordinator(),
                            "contact": self.contacts[self.committer.coordinator()]},
            "genesis": self.store.get_shared("network_genesis"),
        }

    def _publication_transfer(self):
        return self._publications.transfer()

    def _confirmed_transfer(self, metadata):
        # The signed decision can reach the journal before this node installs
        # its files. Pair the advertised metadata with its exact staged envelope.
        sha = metadata["sha256"]
        if self._publications.current()["body"]["sha256"] == sha:
            return self._publication_transfer()
        staged = self._staged_receipts.get(sha)
        if not staged or staged["metadata"] != metadata:
            staged = self.store.staged_publication_header(sha)
        if not staged or staged["metadata"] != metadata:
            raise ResearchError("publication_not_verified","The confirmed publication is unavailable")
        ref = staged.get("transfer")
        if ref:
            published = self.store.get_local("publications",ref["sha256"])
            if published and published.get("source") == sha and published["size"] == ref["size"]:
                # The normal chunk reader verifies or reconstructs this exact file.
                return dict(ref)
        staged = self.store.get_local("staged_publications",sha)
        if not staged or staged["metadata"] != metadata:
            raise ResearchError("publication_not_verified","The confirmed publication is unavailable")
        return self._publications.write(staged["bundle"])

    async def _join(self):
        info = self._join_info
        if info.get("project_id") != self.project_id:
            raise ResearchError("wrong_project", "Join file belongs to another project")
        self._joining = True
        error = None
        for peer in info.get("peers", []):
            try:
                payload = {
                    "invitation": info.get("invitation"),
                    "common_version": self.state.common_version,
                }
                self._source_contact = peer
                bootstrap = await self.rpc_contact(
                    peer["node_id"], peer["contact"], "bootstrap", payload
                )
                genesis = verify(bootstrap["genesis"], info["publisher"])
                data = await self._download(
                    peer["node_id"], "publication_chunk", bootstrap["publication"]
                )
                bundle = json.loads(data)
                files, metadata = open_publication(
                    bundle,
                    unb64(info["encryption_key"]),
                    info["publisher"],
                    info["publication_md5"],
                    self.project_id,
                )
                if (
                    metadata["sha256"] != info["publication_sha256"]
                    or metadata["common_version"] != self.state.common_version
                ):
                    raise ResearchError(
                        "config_mismatch",
                        "Original publication and common configuration do not match",
                    )
                self.store.put_local("publication", "current", bundle)
                self.store.put_local(
                    "publication", "encryption_key", info["encryption_key"]
                )
                published_meta = {
                    k: metadata[k]
                    for k in ("sha256", "md5", "common_version", "publisher")
                }
                self.store.put_local(
                    "staged_publications",
                    metadata["sha256"],
                    {
                        "metadata": published_meta,
                        "directory": str(self.config.root),
                        "version": self.config.version,
                        "baseline_version": self.config.version,
                        "limits": dict(self.config.project.get("limits", {})),
                        "master_node_id": self.config.project.get("master_node_id"),
                        "bundle": bundle,
                    },
                )
                self._remember_staged_config(metadata["sha256"],self.config)
                coordinator = bootstrap["coordinator"]
                self.contacts[coordinator["node_id"]] = coordinator["contact"]
                self._source_contact = coordinator
                file_gap_position = None
                requested_fresh = False
                while True:
                    request = {**payload,"journal_file_recovery":True}
                    if file_gap_position is not None:
                        # A legacy arbiter understands this as a request for a locked
                        # snapshot. A current arbiter can offer the first refresh
                        # outside ordering. A second racing revision takes the cutover.
                        request["checkpoint_refreshed"] = True
                        if not requested_fresh:
                            request["refresh_journal_checkpoint"] = True
                            requested_fresh = True
                    elif self.store.get_shared("network_view"):
                        request["ready_proof"] = self.key.envelope(self._join_boundary(self.node_id))
                    try:
                        response = await self.rpc_contact(coordinator["node_id"], coordinator["contact"], "join", request)
                    except ResearchError as exc:
                        if exc.code not in _JOURNAL_FILE_REFRESH or file_gap_position is not None or not request.get("ready_proof"):
                            raise
                        # An older arbiter may have pushed a journal page and
                        # returned the receiver's file error through the join RPC.
                        file_gap_position = self._head_summary()["position"] + 1
                        payload.pop("previous_gap", None)
                        continue
                    if response.get("status") == "journal_required":
                        page = response["decisions"]
                        gap = response.get("remaining")
                        previous = payload.get("previous_gap")
                        if (file_gap_position is not None or type(gap) is not int or not 1 <= len(page) <= min(gap, JOURNAL_BATCH)
                                or previous is not None and gap >= previous):
                            raise ResearchError("invalid_journal", "Unexpected admission journal page")
                        for decision in page:
                            try:
                                await self._dispatch(coordinator["node_id"], coordinator["contact"]["public_key"],
                                                     "decision", {"decision": decision})
                            except ResearchError as exc:
                                if exc.code not in _JOURNAL_FILE_REFRESH:
                                    raise
                                file_gap_position = decision["candidate"]["body"]["position"]
                                payload.pop("previous_gap", None)
                                break
                        else:
                            payload["previous_gap"] = gap
                        continue
                    if response.get("status") != "checkpoint_required":
                        break
                    signed = response["manifest"]
                    if file_gap_position is not None and self._verified_checkpoint_manifest(
                            coordinator["node_id"],signed)["head"]["position"] < file_gap_position:
                        raise ResearchError("invalid_checkpoint","Checkpoint precedes the unavailable journal attachment")
                    await self._install_manifest(coordinator["node_id"], signed)
                    file_gap_position = None
                    payload["checkpoint_refreshed"] = True
                    payload.pop("previous_gap", None)
                if response.get("status") != "joined":
                    raise ResearchError(
                        "join_pending", "Membership decision has not finished"
                    )
                if response.get("decision"):
                    await self._dispatch(coordinator["node_id"], coordinator["contact"]["public_key"],
                                         "decision", {"decision": response["decision"]})
                self._joining = False
                membership = self.membership_snapshot()
                if self.node_id not in membership.view["members"]:
                    # Admission already committed while this node was offline.
                    await self.synchronize()
                    membership = self.membership_snapshot()
                member = membership.view["members"].get(self.node_id)
                if not member or member["public_key"] != self.key.public:
                    raise ResearchError("join_pending", "Local membership is not yet confirmed")
                self._refresh_contacts(membership)
                self.store.delete_local("network_join", "pending")
                return
            except ResearchError as exc:
                self._joining = True
                error = exc
        raise error or ResearchError(
            "join_information_required", "Join information has no usable peer"
        )

    async def _admit_member(self, sender, peer_public, payload):
        self._check_invite(sender, peer_public, payload)
        inline_routes = payload.get("checkpoint_route_pages") is not True
        check_files = payload.get("journal_file_recovery") is not True
        trigger_pages = payload.get("trigger_scan_pages") is True
        if self.committer.coordinator() != self.node_id:
            raise ResearchError(
                "not_coordinator", "Only the current ordered channel admits members"
            )
        contact = self.contacts[sender]
        if contact["public_key"] != peer_public:
            raise ResearchError("peer_identity", "Join route no longer belongs to the applicant")
        proof = payload.get("ready_proof")
        ready = verify(proof, peer_public) if proof is not None else None
        if proof is not None and (not isinstance(ready, dict) or ready.get("node_id") != sender
                or ready.get("project_id") != self.project_id
                or ready.get("common_version") != self.state.common_version):
            raise ResearchError("member_not_synchronized", "Join proof belongs to a different identity or configuration")
        if self._syncing_joiner == (sender, peer_public) and self._join_install is not None:
            # The same authenticated endpoint restarted while its old RPC was in flight.
            self._join_install.cancel()
        fresh = payload.get("refresh_journal_checkpoint") is True
        if ready is None and (fresh or not payload.get("checkpoint_refreshed")) and not self._requires_journal_only(payload):
            minimum = self._head_summary()["position"] if fresh else 0
            manifest = await self._checkpoint_manifest(reuse_recent=not fresh, min_position=minimum, inline_routes=inline_routes)
            return await self._join_offer(sender, peer_public, payload, manifest)
        async with self.committer.ordered() as deliveries:
            active = self.store.get_local("protocol", "active")
            if active:
                await self.committer._drive(active, deliveries=deliveries)
                if self.store.get_local("protocol", "active"):
                    raise ResearchError(
                        "candidate_unresolved",
                        "Finish preceding candidate before member admission",
                    )
            view = self.membership_snapshot().view
            if (self._requires_journal_only(payload)
                    and (ready is None or sender not in view["members"] and ready != self._join_boundary(sender))):
                raise ResearchError("checkpoint_upgrade_required", "Upgrade this joining node to install operation receipts by ID")
            if sender in view["members"]:
                if view["members"][sender]["public_key"] != peer_public:
                    raise ResearchError(
                        "node_identity_mismatch",
                        "Node ID already has another endpoint key",
                    )
                self._bootstrap_peers.pop(peer_public,None)
                if ready is None:
                    await self.rpc_contact(sender, contact, "install_checkpoint", {
                        "manifest": await self._checkpoint_manifest(exact=True, inline_routes=inline_routes)})
                return {"status":"joined"}
            # Recheck the seat and renew the guest grant after waiting for the commit lock.
            self._check_invite(sender, peer_public, payload)
            if ready is not None and ready == self._join_boundary(sender):
                installed = {**ready, "ready_proof": proof}
            elif ready is not None and (journal := self._join_journal(
                    ready, peer_public, check_files=check_files, trigger_pages=trigger_pages)):
                previous = payload.get("previous_gap")
                if previous is None or type(previous) is int and journal["remaining"] < previous:
                    return journal
                installed = await self._finish_join_journal(sender, peer_public, contact, journal,
                                                            inline_routes=inline_routes, check_files=check_files,
                                                            trigger_pages=trigger_pages)
            elif not payload.get("checkpoint_refreshed"):
                manifest = await self._checkpoint_manifest(exact=True, inline_routes=inline_routes)
                return await self._join_offer(sender, peer_public, payload, manifest)
            else:
                # If writes overtook even the refreshed checkpoint, use the
                # ordinary locked admission so sustained activity cannot starve the join.
                installed = await self._push_join_checkpoint(sender, peer_public, contact, inline_routes=inline_routes)
            if installed["head"] != self._head_summary() or installed[
                "state_digest"
            ] != state_digest(self.store):
                raise ResearchError(
                    "checkpoint_mismatch",
                    "New member has not applied the current boundary",
                )
            command = {
                "kind": "network_membership", "epoch": view["epoch"] + 1,
                "add": {"node_id":sender, "public_key":peer_public, "contact":contact},
                "joining": {
                    "ready_proof": installed["ready_proof"],
                    "invitation": payload.get("invitation"),
                },
            }
            op = new_id("join")
            envelope = {
                "kind": "control",
                "command": command,
                "owner": "shared",
                "operation_id": op,
                "common_version": self.state.common_version,
                "intent_hash": digest(command),
            }
            self.store.register_operation(op, envelope)
            receipt = await self.committer.coordinate(envelope, op, deliveries=deliveries)
            if receipt["status"] != "committed":
                return {"status": "pending", "receipt": receipt}
            # The new endpoint has just proved the current boundary. Start its
            # first interval here; retries for existing members never renew it.
            known = self.contacts.get(sender,{})
            if known == contact or known.get("public_key") != peer_public:
                self._remember_contact(sender,contact)
            self._unavailable.discard(sender)
            self._record_liveness(sender, peer_public, False, persist=True)
            decision = self.store.get_local("protocol_decisions", str(self._head_summary()["position"]))
        self._bootstrap_peers.pop(peer_public,None)
        if ready is not None:
            return {"status":"joined", "decision":decision}
        await self.rpc(sender, "decision", {"decision": decision})
        return {"status":"joined"}

    def _join_journal(self, ready, peer_public, *, check_files=False, trigger_pages=True):
        # Keep paging while the gap shrinks. Constant write pressure still has a bounded cutover path.
        boundary = ready.get("head", {})
        position = boundary.get("position") if isinstance(boundary, dict) else None
        target = self._head_summary()["position"]
        if type(position) is not int or not 0 <= position < target:
            return None
        gap = target - position
        page = self._journal_page(position + 1, min(target, position + JOURNAL_BATCH), join_gap=gap,
                                  check_files=check_files, trigger_pages=trigger_pages)
        if (not page or page[0]["candidate"]["body"]["previous"] != boundary.get("hash")
                or any(d["candidate"]["body"]["common_version"] != self.state.common_version for d in page)):
            return None
        self._bootstrap_peers[peer_public]["journal_contents"] = {sha for decision in page
                                                                  if (sha := self._journal_file(decision))}
        return {"status": "journal_required", "remaining": gap, "decisions": page}

    async def _finish_join_journal(self, sender, public, contact, journal, *, inline_routes, check_files, trigger_pages):
        # Caller holds the commit lock. Transfer only missing pages while the boundary is fixed.
        while journal:
            decisions = journal["decisions"]
            try:
                installed = await self._push_join_checkpoint(sender, public, contact, decisions=decisions)
            except ResearchError as exc:
                if exc.code != "frame_too_large" and exc.code not in _JOURNAL_FILE_REFRESH:
                    raise
                break  # Install the exact signed snapshot at the locked boundary.
            ready = verify(installed["ready_proof"], public)
            last = decisions[-1]
            expected = {"position":last["candidate"]["body"]["position"], "hash":self.committer.decision_hash(last),
                        "state_digest":last["state_digest"]}
            if (ready.get("node_id") != sender or ready.get("project_id") != self.project_id
                    or ready.get("head") != expected or ready.get("state_digest") != expected["state_digest"]
                    or ready.get("common_version") != self.state.common_version):
                raise ResearchError("checkpoint_mismatch", "Joining endpoint did not confirm the delivered journal page")
            if ready == self._join_boundary(sender):
                return installed
            journal = self._join_journal(ready, public, check_files=check_files, trigger_pages=trigger_pages)
        return await self._push_join_checkpoint(sender, public, contact, inline_routes=inline_routes)

    async def _push_join_checkpoint(self, sender, public, contact, *, decisions=None, inline_routes=False):
        payload = ({"decisions":decisions} if decisions is not None else
                   {"manifest":await self._checkpoint_manifest(exact=True, inline_routes=inline_routes)})
        if "manifest" in payload and public in self._bootstrap_peers:
            manifest = payload["manifest"]["body"]
            self._bootstrap_peers[public].update(checkpoint=manifest["sha256"], checkpoint_view_digest=manifest["view_digest"],
                                                 checkpoint_version=manifest["common_version"])
            self._touch_bootstrap_peer(public)
        self._syncing_joiner = (sender, public)
        self._join_install = asyncio.create_task(self.rpc_contact(
            sender, contact, "install_checkpoint", payload,
        ))
        try:
            return await self._join_install
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ResearchError("join_pending", "Checkpoint transfer was superseded by a new join request")
        finally:
            self._syncing_joiner = None
            self._join_install = None

    def _departure_id(self, view):
        return self.store.get_local("departure_attempts", str(view["epoch"]),
                                    "leave_" + digest([self.project_id, self.node_id, view["epoch"]]))

    def _check_exit_boundary(self, candidate):
        if self._confirmed_exit is not None and (candidate["position"],candidate["operation_id"]) != self._confirmed_exit:
            raise ResearchError("planned_departure","Later decisions belong to a different participation")

    def _owns_departure(self, record, member, public):
        if not record:
            return False
        command = record["command"]
        control = command.get("command",{})
        proof = control.get("departure") if isinstance(control,dict) else None
        if (not isinstance(control,dict) or command.get("kind") != "control" or command.get("owner") != "shared"
                or control.get("kind") != "network_membership" or not isinstance(proof,dict)
                or proof.get("public_key") != public):
            return False
        body = verify(proof,public)
        return isinstance(body,dict) and body.get("project_id") == self.project_id and body.get("node_id") == member

    def _departure_confirmation(self, sender, public, op, voting_view=None):
        if self.node_id != self.committer.coordinator() or not isinstance(op,str):
            raise ResearchError("not_member", "No confirmed departure for this endpoint")
        if self.store.confirmed_departure_id(self.project_id,sender,public,operation_id=op) is None:
            raise ResearchError("not_member", "No confirmed departure for this endpoint")
        record = self.store.operation(op)
        if (not self._owns_departure(record,sender,public)
                or (record["receipt"] or {}).get("status") != "committed"):
            raise ResearchError("not_member", "No confirmed departure for this endpoint")
        decision = self.store.departure_certificate(op)
        if decision is None:
            raise ResearchError("decision_missing", "Confirmed departure certificate is unavailable")
        candidate = self.committer.departure_candidate(decision,self.key.public)
        if (decision.get("outcome") != "committed" or candidate.get("project_id") != self.project_id
                or candidate.get("coordinator_id") != self.node_id or candidate.get("operation_id") != op or candidate.get("command_hash") != record["digest"]
                or digest(candidate.get("command")) != record["digest"] or candidate.get("command") != record["command"]):
            raise ResearchError("decision_conflict","Stored certificate differs from the confirmed departure")
        self.committer.check_departure_certificate(decision,candidate,self.key.public,voting_view)
        return decision

    async def _read_departure_certificate(self, member, request):
        contact = self.contacts.get(member)
        try:
            return await self.rpc(member,"departure_confirmation",request)
        except ResearchError as exc:
            endpoint = self.membership_snapshot().view.get("members",{}).get(member)
            if (exc.code not in {"peer_unreachable","peer_address_unavailable"} or self._closed
                    or not endpoint or not contact or contact.get("public_key") != endpoint["public_key"]
                    or self.contacts.get(member) is not contact or contact == endpoint["contact"]):
                raise
        return await self.rpc_contact(member,endpoint["contact"],"departure_confirmation",request)

    async def _recover_departure(self, op):
        record = self.store.operation(op)
        if not self._owns_departure(record,self.node_id,self.key.public):
            return None
        if record["receipt"] is not None:
            return record["receipt"] if record["receipt"]["status"] == "committed" else None
        member = self.committer.coordinator()
        request = {"operation_id":op}
        try:
            decision = await self._read_departure_certificate(member,request)
        except ResearchError as exc:
            if exc.code in {"not_member","peer_identity","unknown_message"}:
                return None
            if exc.code != "departure_view_required":
                raise
            request["voting_view"] = self.membership_snapshot().view
            decision = await self._read_departure_certificate(member,request)
        public = self.membership_snapshot().view["members"][member]["public_key"]
        candidate = self.committer.departure_candidate(decision,public)
        if (candidate.get("operation_id") != op or candidate.get("command_hash") != record["digest"]
                or digest(candidate.get("command")) != record["digest"]):
            raise ResearchError("decision_conflict", "Departure reply belongs to another operation")
        return await self._dispatch(member,public,"decision",{"decision":decision})

    async def leave(self):
        """Planned removal only. Unreachable peers are never automatically removed."""
        while self._leave_wait is not None:
            try:
                return copy.deepcopy(await asyncio.shield(self._leave_wait))
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                # The submitting caller stopped. A remaining caller may recover
                # the registered operation or submit it if it never reached the arbiter.
        pending = self._leave_wait = asyncio.get_running_loop().create_future()
        try:
            receipt = await self._leave()
            pending.set_result(copy.deepcopy(receipt))
            return receipt
        except asyncio.CancelledError:
            pending.cancel()
            raise
        except BaseException as exc:
            pending.set_exception(exc)
            pending.exception()
            raise
        finally:
            self._leave_wait = None

    async def _leave(self):
        view = self.membership_snapshot().view
        if view["members"].get(self.node_id,{}).get("public_key") != self.key.public:
            op = self.store.confirmed_departure_id(self.project_id,self.node_id,self.key.public)
            previous = self.store.operation(op) if op else None
            if self._owns_departure(previous,self.node_id,self.key.public):
                return previous["receipt"]
            raise ResearchError("not_member", "This node is not a member of the current view")
        if self._pending_departure is not None:
            pending = self._pending_departure
            try:
                recovered = await self._recover_departure(pending)
            except ResearchError as exc:
                return self.store.operation_receipt(pending) or {"status":"unknown","operation_id":pending,"error":exc.to_dict()}
            if recovered is not None:
                self._pending_departure = None
                if recovered["status"] == "committed":
                    self.block("planned_departure")
                    await self.close()
                return recovered
        if len(view["members"]) == 1:
            raise ResearchError(
                "last_member", "Stop the project to close its last member"
            )
        control = self.state._control()
        if has_unfinished_execution(control["executions"], node_id=self.node_id):
            raise ResearchError(
                "node_busy", "Finish or settle every local execution before leaving"
            )
        if control["project"].get("master_node_id") == self.node_id:
            raise ResearchError(
                "master_busy", "Transfer master before planned departure"
            )
        with self.store.transaction():
            op = self._departure_id(view)
            previous = self.store.operation(op)
            if previous and (previous["receipt"] or {}).get("status") == "rejected":
                op = new_id("leave")
                self.store.put_local("departure_attempts", str(view["epoch"]), op)
        command = {
            "kind":"network_membership", "epoch":view["epoch"]+1, "remove":{"node_id":self.node_id, **view["members"][self.node_id]},
            "departure": self.key.envelope({
                "project_id": self.project_id, "node_id": self.node_id, "view_epoch": view["epoch"],
            }),
        }
        self._pending_departure = op
        receipt = await self.state.submit_control_change(command, op)
        if receipt.get("error", {}).get("code") == "synchronization_required":
            await self.synchronize(operation_id=op)
            receipt = self.store.operation_receipt(op) or receipt
            if receipt["status"] == "unknown" and self.committer.view() == view:
                receipt = await self.state.submit_control_change(command, op)
        if receipt["status"] == "unknown":
            try:
                receipt = await self._recover_departure(op) or receipt
            except ResearchError as exc:
                receipt = {"status":"unknown","operation_id":op,"error":exc.to_dict()}
        if receipt["status"] in {"committed","rejected"}:
            self._pending_departure = None
        if receipt["status"] == "committed":
            self.block("planned_departure")
            await self.close()
        return receipt

    def retire_publication_candidate(self, directory):
        return self._candidates.retire(directory)

    def release_publication_candidate(self, directory):
        return self._candidates.release(directory)

    async def _prune_publication_candidates(self):
        await self._candidates.sweep(time.time()-CHECKPOINT_TTL)

    def _prune_transfer_cache(self):
        if self._closed or self._heartbeat_task is None:
            return
        if self._cache_sweep is not None:
            return self._cache_sweep
        if self._clock() < self._next_cache_sweep:
            return
        self._next_cache_sweep = self._clock() + CACHE_SWEEP_INTERVAL
        self._cache_sweep = asyncio.create_task(self._sweep_online())
        return self._cache_sweep

    def _transfer_file_batches(self, startup):
        prefixes = ("publication-", "checkpoint-", "download-", "incoming-")
        if startup:
            prefixes += ("config-", "checkpoint_", ".config-", WRITE_MARKER_PREFIX)
        with os.scandir(self.store.content_dir) as entries:
            # Use a larger bounded read for sparse matches and keep the cleanup batches small.
            while group := list(islice(entries, 4096)):
                paths = [entry.path for entry in group if entry.name.startswith(prefixes)]
                if not paths:
                    yield []
                for start in range(0, len(paths), 256):
                    yield [Path(path) for path in paths[start:start + 256]]

    async def _sweep_online(self):
        batches = self._transfer_file_batches(False)
        try:
            await self._prune_publication_candidates()
            cutoff = time.time() - CHECKPOINT_TTL
            reclaimed = 0
            while True:
                # The worker enumerates names only. Recheck locks, file age and publication
                # ownership on the event loop immediately before removing a candidate.
                worker = asyncio.create_task(asyncio.to_thread(next,batches,None))
                paths = await await_owned(worker)
                if paths is None:
                    break
                reclaimed = self._clean_transfer_batch(paths,False,cutoff,reclaimed)
            for _ in self._repair_transfer_rows():
                await asyncio.sleep(0)
        except (OSError, sqlite3.OperationalError):
            logging.getLogger(__name__).warning("Could not finish transfer-cache cleanup; will retry",exc_info=True)
        finally:
            batches.close()
            self._cache_sweep = None

    def _sweep_startup_transfers(self):
        self._candidates.recover()
        cutoff = time.time() - CHECKPOINT_TTL
        reclaimed = 0
        for paths in self._transfer_file_batches(True):
            reclaimed = self._clean_transfer_batch(paths,True,cutoff,reclaimed)
        for _ in self._repair_transfer_rows():
            pass

    def _clean_transfer_batch(self, paths, startup, cutoff, reclaimed):
        pending_transfers = None
        for path in paths:
            if path.is_symlink():
                continue
            name = path.name
            publication = re.fullmatch(r"publication-([0-9a-f]{64})",name)
            if publication:
                if reclaimed<4 and path.is_file() and path.stat().st_mtime<cutoff:
                    if pending_transfers is None:
                        pending_transfers = {job.get("transfer", {}).get("sha256") for job in self.store.pending_publications()}
                    if (publication[1] not in pending_transfers
                            and self._publications.discard_transfer(publication[1], cutoff=cutoff)):
                        reclaimed+=1
                continue
            checkpoint = re.fullmatch(r"checkpoint-([0-9a-f]{64})", name)
            download = re.fullmatch(r"download-([0-9a-f]{64})", name)
            incoming = re.fullmatch(r"incoming-([0-9a-f]{64})", name)
            if checkpoint or download or incoming:
                active_download = self._download_locks.get(download[1]) if download else None
                active_check = self._checkpoint_locks.get(checkpoint[1]) if checkpoint else None
                if (checkpoint and self._inline_build is not None and not self._inline_build.done()
                        and self._inline_build_key[0] == checkpoint[1]):
                    continue  # The route writer is reading this base outside the event loop.
                if ((active_download is not None and active_download.locked())
                        or (active_check is not None and active_check.locked())):
                    continue
                if path.is_file() and (info := path.stat()).st_mtime < cutoff:
                    if checkpoint:
                        meta = self.store.get_local("checkpoints", checkpoint[1], {})
                        # Reads within one write interval share a persisted lease sample.
                        last_sample = meta.get("last_used", info.st_mtime)
                        if meta.get("stamp") == list(file_stamp(info)) and last_sample + CACHE_SWEEP_INTERVAL >= cutoff:
                            continue
                    path.unlink()
                    if checkpoint:
                        self.store.delete_local("checkpoints", checkpoint[1])
                    if incoming:
                        self.store.delete_local("incoming_blobs", incoming[1])
                continue
            if startup and re.fullmatch(r"config-previous-[0-9a-f]{64}",name):
                self._recover_staging_swap(name.removeprefix("config-previous-"))
                continue
            # The process lock makes scratch workspaces from a previous boot idle.
            if startup:
                if name.startswith(WRITE_MARKER_PREFIX):
                    sha = name.removeprefix(WRITE_MARKER_PREFIX)
                    if re.fullmatch(r"[0-9a-f]{64}", sha):
                        self._publications.recover_write(sha)
                elif re.fullmatch(r"(?:config-build|checkpoint-import|publication-baseline)-[a-z0-9_]{8}", name) and path.is_dir():
                    shutil.rmtree(path)
                elif re.fullmatch(r"checkpoint_[0-9a-f]{32}-content", name) and path.is_dir():
                    if not any(path.iterdir()):
                        path.rmdir()
                elif re.fullmatch(r"\.config-[a-z0-9_]{8}|checkpoint_[0-9a-f]{32}\.sqlite(?:-wal|-shm)?|checkpoint-stage_[0-9a-f]{32}", name) and path.is_file():
                    path.unlink()
        return reclaimed

    def _repair_transfer_rows(self):
        # Repair interrupted file/metadata removal without loading every row body.
        for namespace,prefix in (("checkpoints","checkpoint-"), ("incoming_blobs","incoming-")):
            after = ""
            while True:
                with self.store.lock:
                    keys = self.store.db.execute("SELECT key FROM local WHERE namespace=? AND key>? ORDER BY key LIMIT 64",
                                                 (namespace,after)).fetchall()
                for (sha,) in keys:
                    if re.fullmatch(r"[0-9a-f]{64}", sha) and not (self.store.content_dir / (prefix+sha)).is_file():
                        self.store.delete_local(namespace,sha)
                if len(keys) < 64:
                    break
                after = keys[-1][0]
                yield

    async def _renew_checkpoint(self, sha, *, recheck=None):
        """Coalesce disk checks and record access time separately from file identity."""
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            return False
        lock = self._checkpoint_locks.get(sha)
        # An unlocked lock can still have a previously awakened waiter ahead of us.
        recheck_access = lock is not None
        if lock is None:
            lock = asyncio.Lock()
            self._checkpoint_locks[sha] = lock
        async with lock:
            if self._closed:
                raise ResearchError("transport_closed", "Checkpoint service is closed")
            meta = self.store.get_local("checkpoints", sha)
            if not meta:
                return False
            path = self.store.content_dir / ("checkpoint-" + sha)
            try:
                info = path.lstat()
                if not S_ISREG(info.st_mode) or info.st_size != meta["size"]:
                    return False
                stamp = file_stamp(info)
                changed = list(stamp) != meta.get("stamp")
                if changed:
                    if meta.get("invalid_stamp") == list(stamp):
                        return False
                    recheck_access = True
                    worker = asyncio.create_task(asyncio.to_thread(verify_file_digest, path, sha, stamp))
                    try:
                        await await_owned(worker)
                    except ValueError:
                        if file_stamp(path.lstat()) == stamp:
                            self.store.put_local("checkpoints", sha, {**meta, "invalid_stamp":list(stamp)})
                        return False
                    if file_stamp(path.lstat()) != stamp:
                        return False
            except OSError:
                return False
            if self._closed:
                raise ResearchError("transport_closed", "Checkpoint service is closed")
            if recheck_access and recheck is not None:
                recheck()
            now = time.time()
            elapsed = now - meta.get("last_used", info.st_mtime)
            if changed or elapsed < 0 or elapsed >= CACHE_SWEEP_INTERVAL:
                meta.pop("invalid_stamp", None)
                self.store.put_local("checkpoints", sha, {**meta, "stamp":list(stamp), "last_used":now, "path":str(path)})
            return True

    def _check_checkpoint_service(self):
        if self._closed or self._checkpoint_stopped:
            raise ResearchError("transport_closed", "Checkpoint service is closed")
        if self._needs_receipt_repair:
            raise ResearchError("receipt_mismatch", "Repair local receipts before serving a checkpoint")

    @staticmethod
    def _valid_route_layout(base):
        layout = base.get("route_layout")
        return (isinstance(layout,dict) and type(layout.get("members")) is int and type(layout.get("routes")) is int
                and 0 <= layout["members"] < layout["routes"] <= base["manifest"]["body"]["size"]
                and base.get("layout_checksum") == digest([base["sha256"],layout]))

    async def _await_checkpoint_configuration(self):
        while True:
            self._check_checkpoint_service()
            published = self.store.get_shared("config_publication",{})
            if not published or published["common_version"] == self.state.common_version:
                return
            activation = self._activation_task
            if activation is None or activation.done() or activation is asyncio.current_task():
                raise ResearchError("synchronization_required","Checkpoint source has not adopted the confirmed configuration")
            try:
                await asyncio.shield(activation)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                self._check_checkpoint_service()
                raise ResearchError("synchronization_required","Pending configuration installation was interrupted") from None
            except Exception as exc:
                self._check_checkpoint_service()
                raise ResearchError("synchronization_required","Pending configuration installation failed") from exc

    async def _usable_checkpoint(self, cached, head, exact, reuse_recent, minimum):
        meta = cached["manifest"]["body"]
        old = cached["head"]
        if (not meta.get("view_digest") or cached["common_version"] != self.state.common_version
                or old["position"] < minimum):
            return False
        if old != head:
            gap = head["position"] - old["position"]
            if exact or not reuse_recent or not 0 < gap <= JOURNAL_BATCH:
                return False
            page = self._journal_page(old["position"] + 1, head["position"])
            if (len(page) != gap or page[0]["candidate"]["body"]["previous"] != old["hash"]
                    or any(d["candidate"]["body"]["common_version"] != self.state.common_version for d in page)):
                return False
        if not await self._renew_checkpoint(cached["sha256"]):
            return False
        self._check_checkpoint_service()
        return cached["common_version"] == self.state.common_version and (not exact or old == self._head_summary())

    async def _checkpoint_manifest(self, *, exact=False, reuse_recent=False, min_position=0, inline_routes=False):
        self._prune_transfer_cache()
        failed_base = None
        while True:
            await self._await_checkpoint_configuration()
            head = self._head_summary()
            if min_position > head["position"]:
                raise ResearchError("invalid_cursor","Checkpoint boundary is outside the confirmed log")
            if inline_routes:
                cached = self.store.get_local("checkpoint_cache","latest_inline",{})
                # A frequently downloaded inline file can outlive its backing base.
                if (cached.get("base_sha") and cached.get("contact_revision")
                        and cached["contact_revision"] == self.store.get_local("checkpoint_cache","contact_revision")
                        and await self._usable_checkpoint(cached,head,exact,reuse_recent,min_position)):
                    return cached["manifest"]
            base = self.store.get_local("checkpoint_cache","latest",{})
            if not (base.get("manifest",{}).get("body",{}).get("route_pages") is True
                    and (not inline_routes or self._valid_route_layout(base))
                    and await self._usable_checkpoint(base,head,exact,reuse_recent,min_position)):
                self._check_checkpoint_service()
                task = self._checkpoint_build
                if task is None or task.done():
                    task = self._checkpoint_build = asyncio.create_task(self._build_checkpoint())
                    task.add_done_callback(self._observe_checkpoint)
                base = await asyncio.shield(task)
            self._check_checkpoint_service()
            if base["common_version"] != self.state.common_version:
                if not self.store.get_shared("config_publication"):
                    raise ResearchError("config_mismatch","Local configuration differs from the certified checkpoint")
                continue
            if base["head"]["position"] < min_position or (exact and base["head"] != self._head_summary()):
                continue
            if not inline_routes:
                return base["manifest"]
            try:
                manifest = await self._checkpoint_with_routes(base)
            except ResearchError as exc:
                if exc.code not in {"checkpoint_source_changed","checkpoint_base_checksum","invalid_route_layout"}:
                    raise
                if failed_base == base["sha256"]:
                    raise
                failed_base = base["sha256"]
                if exc.code != "checkpoint_source_changed":
                    with self.store.transaction():
                        if self.store.get_local("checkpoint_cache","latest") == base:
                            self.store.delete_local("checkpoint_cache","latest")
                        if exc.code == "checkpoint_base_checksum":
                            info = self.store.get_local("checkpoints",failed_base,{})
                            if info.get("stamp") == exc.details["stamp"]:
                                self.store.put_local("checkpoints",failed_base,
                                                     {**info,"stamp":None,"invalid_stamp":info["stamp"]})
                continue  # The normal cache check revalidates a replaced or missing file.
            self._check_checkpoint_service()
            if (manifest is not None and base["common_version"] == self.state.common_version
                    and (not exact or base["head"] == self._head_summary())):
                return manifest

    @staticmethod
    def _observe_checkpoint(task):
        if not task.cancelled():
            task.exception()  # All requesters may have disconnected.

    async def _build_checkpoint(self):
        path = self.store.content_dir / ("checkpoint-" + new_id("stage"))
        layout = {}
        try:
            worker = asyncio.create_task(asyncio.to_thread(self.store.export_checkpoint, path, MAX_CHECKPOINT,
                                        network_boundary=True, include_routes=False, route_layout=layout))
            transfer = await await_owned(worker)
            transfer["route_pages"] = True
            return self._save_checkpoint("latest",path,transfer,{"route_layout":layout,
                                         "layout_checksum":digest([transfer["sha256"],layout])})
        finally:
            path.unlink(missing_ok=True)

    async def _checkpoint_with_routes(self, base):
        sha = base["sha256"]
        revision = self.store.get_local("checkpoint_cache","contact_revision")
        cached = self.store.get_local("checkpoint_cache","latest_inline",{})
        reusable = None
        if (cached.get("base_sha") == sha and cached.get("route_digest")
                and (cached["sha256"] == sha or await self._renew_checkpoint(cached["sha256"]))):
            self._check_checkpoint_service()
            if revision is not None and cached.get("contact_revision") == revision:
                return cached["manifest"]
            prior = self.store.get_local("checkpoints",cached["sha256"])
            if prior:
                reusable = {"sha256":cached["sha256"],"size":prior["size"],"stamp":prior["stamp"],
                            "route_digest":cached["route_digest"]}
        self._check_checkpoint_service()
        key = sha,revision
        task = self._inline_build
        if task is None or task.done():
            self._inline_build_key = key
            task = self._inline_build = asyncio.create_task(self._build_inline_checkpoint(base,reusable))
            task.add_done_callback(self._observe_checkpoint)
        elif self._inline_build_key != key:
            # Only one derivative copies a large file at a time. Failures of a
            # preceding boundary or address generation do not decide this request.
            await asyncio.shield(asyncio.gather(task,return_exceptions=True))
            return None
        return await asyncio.shield(task)

    async def _build_inline_checkpoint(self, base, reusable):
        sha = base["sha256"]
        source = self.store.content_dir/("checkpoint-"+sha)
        meta = self.store.get_local("checkpoints",sha)
        if not meta or not meta.get("stamp"):
            raise ResearchError("checkpoint_source_changed","Base checkpoint is unavailable")
        layout = base["route_layout"]
        boundary = base["manifest"]["body"]
        membership = self.membership_snapshot()
        members = membership.view["members"] if membership.digest == boundary["view_digest"] else None
        path = self.store.content_dir / ("checkpoint-" + new_id("stage"))
        try:
            worker = asyncio.create_task(asyncio.to_thread(self.store.export_checkpoint_routes,source,path,
                        boundary,layout,meta["stamp"],members,reusable=reusable,max_bytes=MAX_CHECKPOINT))
            target,size,revision,route_digest = await await_owned(worker)
            stage = path if path.is_file() else None
            if stage is None:
                expected = meta["stamp"] if target == sha else reusable["stamp"]
                target_path = self.store.content_dir/("checkpoint-"+target)
                if not target_path.is_file() or list(file_stamp(target_path.stat())) != expected:
                    return None
            transfer = dict(boundary,sha256=target,size=size)
            transfer.pop("route_pages")
            transfer.pop("project_id")
            result = self._save_checkpoint("latest_inline",stage,transfer,
                        {"base_sha":sha,"contact_revision":revision,"route_digest":route_digest})
            return result["manifest"]
        finally:
            path.unlink(missing_ok=True)

    def _save_checkpoint(self, key, stage, transfer, details):
        sha = transfer["sha256"]
        final = self.store.content_dir/("checkpoint-"+sha)
        meta = self.store.get_local("checkpoints",sha)
        if stage is not None:
            existing = list(file_stamp(final.lstat())) if final.is_file() and not final.is_symlink() else None
            if not (meta and existing and meta.get("stamp") == existing and meta.get("invalid_stamp") != existing
                    and meta.get("size") == transfer["size"]):
                stage.replace(final)
                meta = None
        manifest = self.key.envelope({"project_id":self.project_id, **transfer})
        cached = {"sha256":sha,"head":transfer["head"],"common_version":transfer["common_version"],
                  "manifest":manifest,**details}
        with self.store.transaction():
            info = meta or {"path":str(final),"size":transfer["size"],"stamp":list(file_stamp(final.stat()))}
            if key == "latest":
                info = {**info,"route_view":transfer["view_digest"],"route_layout":details["route_layout"],
                        "layout_checksum":details["layout_checksum"]}
            if info != meta:
                self.store.put_local("checkpoints",sha,info)
            self.store.put_local("checkpoint_cache",key,cached)
        return cached

    @staticmethod
    def _chunk_bounds(payload):
        offset = payload.get("offset", 0)
        size = payload.get("size", CHUNK)
        if (
            type(offset) is not int
            or not 0 <= offset <= MAX_CHECKPOINT
            or type(size) is not int
            or not 1 <= size <= CHUNK
        ):
            raise ResearchError("invalid_chunk", "Invalid chunk bounds")
        return offset, size

    def _read_chunk(self, namespace, payload, *, allow_pending=True):
        sha = payload.get("sha256", "")
        offset, size = self._chunk_bounds(payload)
        if namespace == "content":
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                raise ResearchError("invalid_content", "Invalid content identifier")
            if not self.store.shared_content_referenced(sha):
                if not allow_pending or payload.get("transfer_ticket"):
                    raise ResearchError("content_not_shared", "Only published shared attachments may be mirrored")
                pending = self.store.db.execute(
                    "SELECT command FROM operations WHERE receipt IS NULL AND json_extract(command,'$.owner')='shared' "
                    "AND coalesce(json_extract(command,'$.args.entry.content_ref.sha256'),"
                    "json_extract(command,'$.args.replacement.content_ref.sha256'))=?", (sha,),
                )
                allowed = False
                from cordate.models import Principal
                from cordate.state.permissions import Permissions

                for row in pending:
                    command = json.loads(row["command"])
                    args = command.get("args", {})
                    entry = args.get("entry") or args.get("replacement") or {}
                    ref = entry.get("content_ref")
                    if ref and ref.get("sha256") == sha:
                        self.state._content_authorized(
                            ref,
                            Permissions(
                                self.state, Principal.from_dict(command["principal"])
                            ),
                        )
                        allowed = True
                        break
                if not allowed:
                    raise ResearchError(
                        "content_not_shared",
                        "Content is not referenced by shared state or an authorized shared operation",
                    )
            path = self.store.content_dir / sha
        elif namespace == "publications":
            path = self._publications.read_path(sha)
        else:
            meta = self.store.get_local(namespace, sha)
            if not meta:
                raise ResearchError(
                    "checkpoint_expired", "Requested transfer is no longer staged"
                )
            if namespace == "checkpoints":
                # The checkpoint_chunk RPC verifies and renews this file before reading.
                path = self.store.content_dir / ("checkpoint-" + sha)
            else:
                path = self.store.content_dir / ("publication-"+sha)
                if not path.exists():
                    path = Path(meta["path"])
        if not path.is_file():
            raise ResearchError("content_not_ready", "Content is not staged")
        with path.open("rb") as stream:
            stream.seek(offset)
            chunk = stream.read(size)
        return {
            "offset": offset,
            "data": b64(chunk),
            "sha256": digest(chunk),
            "eof": offset + len(chunk) == path.stat().st_size,
        }

    @staticmethod
    def _chunk_bytes(result, request):
        data = unb64(result["data"])
        if (result["offset"] != request["offset"] or not data or len(data) > request["size"]
                or digest(data) != result["sha256"]):
            raise ResearchError("invalid_chunk", "Transfer chunk integrity failed")
        return data

    async def _download(self, source, method, reference, *, destination=None, contact=None, ticket=None, request_chunk=None,
                        check=None, read_chunk=None):
        if not isinstance(reference,dict):
            raise ResearchError("invalid_transfer", "Invalid transfer manifest")
        sha = reference.get("sha256")
        size = reference.get("size")
        if (
            type(size) is not int
            or not 0 <= size <= MAX_CHECKPOINT
            or not isinstance(sha, str)
            or len(sha) != 64
            or any(c not in "0123456789abcdef" for c in sha)
        ):
            raise ResearchError("invalid_transfer", "Invalid transfer manifest")
        if read_chunk is None:
            if request_chunk is None:
                request_chunk = (partial(self.rpc, source, method) if contact is None else
                                 partial(self.rpc_contact, source, contact, method))
            async def read_chunk(request):
                return self._chunk_bytes(await request_chunk(request),request)
        lock = self._download_locks.setdefault(sha, asyncio.Lock())
        async with lock:
            prefix = self.store.content_dir/("download-"+sha)
            resumed = prefix.is_file() and prefix.stat().st_size > 0
            try:
                return await self._download_chunks(read_chunk,sha,size,destination,ticket,check)
            except ResearchError as exc:
                if exc.code != "checkpoint_checksum" or not resumed:
                    raise
                # The failed hash removed the old prefix. Retry once from zero.
                return await self._download_chunks(read_chunk,sha,size,destination,ticket,check)

    async def _download_chunks(self, read_chunk, sha, size, destination, ticket, check=None):
        path = self.store.content_dir / ("download-" + sha)
        offset = path.stat().st_size if path.exists() else 0
        if offset > size:
            path.unlink()
            offset = 0
        if size - offset > shutil.disk_usage(self.store.content_dir).free:
            raise ResearchError(
                "insufficient_storage", "Insufficient free disk for replicated content"
            )
        try:
            with path.open("ab") as stream:
                while offset < size:
                    if check is not None:
                        check()
                    request = {"sha256":sha, "offset":offset, "size":min(CHUNK, size-offset)}
                    if ticket:
                        request["transfer_ticket"] = ticket
                    data = await read_chunk(request)
                    if asyncio.current_task().cancelling():
                        raise asyncio.CancelledError
                    stream.write(data)
                    stream.flush()
                    offset += len(data)
        except BaseException:
            if offset == 0:
                path.unlink(missing_ok=True)
            raise

        if check is not None:
            check()
        info = path.lstat()
        stamp = file_stamp(info)

        def verify_download():
            if destination is None:
                data = path.read_bytes()
                if len(data) != size or digest(data) != sha:
                    raise ValueError("Downloaded bytes differ")
                return data
            if info.st_size != size:
                raise ValueError("Downloaded size differs")
            verify_file_digest(path, sha, stamp)

        try:
            data = await await_owned(asyncio.create_task(asyncio.to_thread(verify_download)))
            if destination is not None and file_stamp(path.lstat()) != stamp:
                raise ValueError("Downloaded file changed before installation")
        except (FileNotFoundError, ValueError) as exc:
            path.unlink(missing_ok=True)
            raise ResearchError("checkpoint_checksum", "Transferred content checksum failed") from exc
        if check is not None:
            check()
        if destination is not None:
            # Transfer ownership before another consumer can reuse the resumable prefix.
            return path.replace(destination)
        path.unlink()
        return data

    def _can_install_version(self, version):
        return version == self.state.common_version or self.store.has_staged_publication_version(version)

    async def _replica_routes(self, source, reader, sha, *, arbiter_repair=False, after=None):
        mode = self.mode
        if mode != "decentralized" and not arbiter_repair:
            return []
        membership = self.membership_snapshot()
        names = membership.ordered_members
        count = len(names)
        if not count:
            return []
        # A coprime stride visits each member exactly once. Both offsets depend on
        # the reader and checkpoint so different readers can use different replicas.
        seed = int(digest([reader, sha]), 16)
        offset = seed % count
        stride = (seed // count) % count or 1
        while math.gcd(stride, count) != 1:
            stride += 1
        if after is not None:
            last = bisect_right(names, after)-1
            if last >= 0 and names[last] == after:
                offset = (last+stride) % count
        routes = []
        members = membership.view["members"]
        for visited in range(count):
            if visited and visited % 256 == 0:
                await asyncio.sleep(0)
                if self.mode != mode or self.membership_snapshot() is not membership:
                    return []
            name = names[offset]
            offset = (offset + stride) % count
            if name in (source, reader) or name in self._unavailable:
                continue
            member = members[name]
            contact = self.contacts.get(name)
            if not contact or contact["public_key"] != member["public_key"]:
                contact = member["contact"]
            if contact["public_key"] == member["public_key"]:
                routes.append((name,contact))
                if len(routes) == 2:
                    break
        return routes

    async def _transfer_peers(self, source, manifest):
        if self.mode != "decentralized":
            return []
        if "replicas" in manifest:
            return list(manifest["replicas"].items())
        return await self._replica_routes(source, self.node_id, manifest["sha256"])

    def _observed_checkpoint_route(self, name, contact):
        if not self._checkpoint_routes:
            return
        key = (name, contact["public_key"])
        if key in self._checkpoint_routes:
            # A late failure can only update the old attempt's object.
            previous = self._checkpoint_routes[key]
            self._checkpoint_routes[key] = _CheckpointRoute(
                contact, served_content=previous.contact == contact and previous.served_content)

    def _checkpoint_route(self, name, offered):
        if self.mode != "decentralized":
            return None
        public = offered["public_key"]
        key = (name, public)
        route = self._checkpoint_routes.get(key)
        if route is not None and route.retry_at is not None and self._clock() < route.retry_at:
            return None
        if not self._joining:
            member = self.membership_snapshot().view.get("members", {}).get(name)
            if not member or member["public_key"] != public:
                return None
        if route is None:
            route = self._checkpoint_routes[key] = _CheckpointRoute(offered)
        return route

    async def _checkpoint_replica_request(self, name, offered, method, payload):
        route = self._checkpoint_route(name, offered)
        if route is None:
            raise ResearchError("source_restricted", "Replica is unavailable for this checkpoint transfer")
        try:
            result = await self.rpc_contact(name, route.contact, method, payload)
        except ResearchError as exc:
            if exc.code in {"peer_unreachable", "peer_address_unavailable", "transport_closed"}:
                route.retry_at = self._clock() + REPLICA_RETRY_SECONDS
                route.served_content = False
            raise
        route.retry_at = None
        return result

    async def _checkpoint_granted_request(self, name, contact, method, payload, *, grant):
        now = self._clock()
        if grant.ticket is None or now >= grant.renew_at:
            if self._checkpoint_route(name,contact) is None:
                raise ResearchError("source_restricted","Replica is unavailable for this checkpoint transfer")
            await grant.renew(now)
        try:
            result = await self._checkpoint_replica_request(name,contact,method,{**payload,"transfer_ticket":grant.ticket})
        except ResearchError as exc:
            if exc.code != "not_member" or not grant.may_retry or self._checkpoint_route(name,contact) is None:
                raise
            await grant.renew(self._clock())
            result = await self._checkpoint_replica_request(name,contact,method,{**payload,"transfer_ticket":grant.ticket})
        grant.may_retry = True
        return result

    async def _checkpoint_file_ticket(self, source, manifest, sha, page, peers):
        checkpoint = manifest["sha256"]
        single = partial(self.rpc,source,"checkpoint_content_ticket",{"checkpoint":checkpoint,"sha256":sha})
        now = self._clock()
        cached = page.pop(sha, None) if page is not None else None
        if cached is not None:
            ticket, renew_at = cached
            if now < renew_at:
                return _CheckpointGrant(ticket,renew_at,single,may_retry=True)
            # One slow attachment can age the entire page. Renew the remaining
            # needed digests together when the selected replica is still usable.
            for key, stored in page.items():
                if stored is not None and stored[1] <= now:
                    page[key] = None
        renew_at = now + CHECKPOINT_TTL / 2
        limit = manifest.get("content_ticket_batch")
        if (not page or type(limit) is not int or limit < 2 or not any(
                self._checkpoint_routes[name,contact["public_key"]].served_content for name,contact in peers)):
            return _CheckpointGrant(await single(),renew_at,single)
        upcoming = (key for key,ticket in page.items() if ticket is None)
        hashes = [sha, *islice(upcoming, min(limit,CHECKPOINT_FILE_BATCH)-1)]
        if len(hashes) == 1:
            return _CheckpointGrant(await single(),renew_at,single)
        try:
            tickets = await self.rpc(source,"checkpoint_content_tickets",{"checkpoint":checkpoint,"hashes":hashes})
        except ResearchError:
            return _CheckpointGrant(await single(),renew_at,single)
        if (not isinstance(tickets,dict) or tickets.keys() - set(hashes)
                or any(not isinstance(token,dict) or not isinstance(token.get("body"),dict)
                       or token["body"].get("sha256") != key for key,token in tickets.items())):
            raise ResearchError("invalid_transfer","Invalid checkpoint attachment ticket response")
        for key in hashes[1:]:
            if key in tickets:
                page[key] = (tickets[key], renew_at)
            else:
                page.pop(key,None)
        return _CheckpointGrant(tickets[sha],renew_at,single) if sha in tickets else None

    async def _fetch_verified(self, source, method, reference, manifest, peers, destination, *, ticket_page=None, check=None):
        if check is not None:
            check()
        peers = [(name,contact) for name,contact in peers if self._checkpoint_route(name,contact) is not None]
        ticket = manifest.get("transfer_ticket")
        grant = None
        if method == "content_chunk" and ticket and peers:
            try:
                grant = await self._checkpoint_file_ticket(source,manifest,reference["sha256"],ticket_page,peers)
            except ResearchError:
                pass
            if grant is None:
                peers = []
        elif method == "checkpoint_chunk" and ticket and manifest.get("checkpoint_ticket_renewal") is True:
            renewal = partial(self.rpc,source,"checkpoint_read_ticket",{"checkpoint":manifest["sha256"]})
            grant = _CheckpointGrant(ticket,self._clock()+CHECKPOINT_TTL/2,renewal,may_retry=True)
        for name, contact in peers:
            request_peer = (partial(self._checkpoint_replica_request,name,contact) if grant is None else
                            partial(self._checkpoint_granted_request,name,contact,grant=grant))
            try:
                if method == "checkpoint_chunk":
                    request = {"sha256":reference["sha256"], "head":manifest["head"]}
                    if manifest.get("route_pages"):
                        request["checkpoint_route_pages"] = True
                    if ticket:
                        request["transfer_ticket"] = ticket
                    await request_peer("checkpoint_replica",request)
                result = await self._download(name,method,reference,destination=destination,contact=contact,check=check,
                                              ticket=ticket if grant is None else None,request_chunk=partial(request_peer,method))
                if method == "content_chunk":
                    self._checkpoint_routes[name,contact["public_key"]].served_content = True
                return result
            except ResearchError as exc:
                if exc.code == "insufficient_storage":
                    raise
                if grant is not None and grant.ticket is None:
                    break
        if method == "content_chunk":
            return await self._fetch_certified_attachment(source,reference,destination,check=check,journal=False)
        return await self._download(source, method, reference, destination=destination, check=check)

    def _verified_checkpoint_manifest(self, source, signed):
        authority = (self._join_info or {}).get("publisher") or verify(self.store.get_shared("network_genesis"))["publisher"]
        manifest = verify(signed, authority)
        if self.contacts[source]["public_key"] != authority:
            raise ResearchError("source_restricted", "Checkpoint metadata must come from the arbiter")
        if (
            manifest.get("project_id") != self.project_id
            or not self._can_install_version(manifest.get("common_version"))
        ):
            raise ResearchError(
                "config_mismatch",
                "Checkpoint belongs to another project or an unverified common configuration",
            )
        head = manifest.get("head")
        if (not isinstance(head,dict) or type(head.get("position")) is not int or head["position"] < 0
                or not isinstance(head.get("hash"),str) or not isinstance(head.get("state_digest"),str)):
            raise ResearchError("invalid_checkpoint", "Invalid signed checkpoint boundary")
        return manifest

    async def _install_manifest(self, source, signed):
        await self._install_checkpoint_body(source, self._verified_checkpoint_manifest(source,signed))

    async def _install_checkpoint_body(self, source, manifest, *, repair_from=None):
        from cordate.state.store import SQLiteStore

        def still_participating():
            if self._confirmed_exit is not None:
                raise ResearchError("planned_departure","The endpoint has already confirmed its departure")

        async with self._install_lock:
            still_participating()
            local, target = self._head_summary(), manifest["head"]
            if ((local["position"] > target["position"] and repair_from is None)
                    or (local["state_digest"] is not None and local["position"] == target["position"] and local != target)):
                raise ResearchError("checkpoint_rollback","Checkpoint is older than or conflicts with the local boundary")
            peers = await self._transfer_peers(source, manifest)
            with tempfile.TemporaryDirectory(prefix="checkpoint-import-", dir=self.store.content_dir) as temp:
                self._install_direct_contacts = {}
                try:
                    path = Path(temp) / "checkpoint.ndjson"
                    await self._fetch_verified(source,"checkpoint_chunk",manifest,manifest,peers,path,check=still_participating)
                    still_participating()
                    with closing(SQLiteStore(Path(temp) / "staging.sqlite")) as staging:
                        previous_epoch = self._observation_membership.view.get("epoch")
                        with self.store.lock:
                            cold = self.store.db.execute("SELECT 1 FROM operations LIMIT 1").fetchone() is None
                        def importer(file, *, stopped):
                            staging.import_checkpoint(file, membership_after=previous_epoch, stopped=stopped)
                            if cold and not stopped.is_set():
                                # Match the live operation indexes so a cold copy can
                                # transfer them directly instead of rebuilding them.
                                staging.index_departures()
                        await self._checkpoint_io(importer,path,interrupt=staging.db.interrupt)
                        applied = await self._apply_checkpoint(source,manifest,staging,repair_from=repair_from)
                        if applied is not False and self.mode == "decentralized":
                            final = self.store.content_dir / ("checkpoint-" + manifest["sha256"])
                            path.replace(final)
                            stat = final.stat()
                            self.store.put_local("checkpoints", manifest["sha256"], {"path":str(final), "size":stat.st_size,
                                "stamp":list(file_stamp(stat))})
                finally:
                    self._install_direct_contacts = None
                    self._checkpoint_routes.clear()

    def _route_member_source(self, sha, view_digest):
        if not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha):
            return None
        meta = self.store.get_local("checkpoints",sha,{})
        if meta.get("route_view") != view_digest:
            # The previous release stored the layout on its latest base only.
            base = self.store.get_local("checkpoint_cache","latest",{})
            if (base.get("sha256") != sha or base["manifest"]["body"].get("view_digest") != view_digest
                    or not self._valid_route_layout(base)):
                return None
            layout = base["route_layout"]
        else:
            layout = meta.get("route_layout")
            if (not isinstance(layout,dict) or type(layout.get("members")) is not int
                    or not 0 <= layout["members"] < meta.get("size",0)
                    or meta.get("layout_checksum") != digest([sha,layout])):
                return None
        return self.store.content_dir/("checkpoint-"+sha),layout["members"]

    async def _checkpoint_route_page(self, sender, public, payload):
        after = payload.get("after","")
        if not isinstance(after,str):
            raise ResearchError("invalid_cursor","Invalid checkpoint route cursor")
        if self.node_id != self.committer.coordinator():
            raise ResearchError("source_restricted","Obtain checkpoint routes from the arbiter")
        base_digest = payload.get("view_digest")
        if not isinstance(base_digest,str):
            raise ResearchError("invalid_cursor","Invalid checkpoint member view")
        while True:
            self._check_checkpoint_service()
            self._authorize_peer(sender,public,"checkpoint_routes",payload)
            live = self.membership_snapshot()
            index = self._route_indexes.get(base_digest)
            members = live.view["members"] if live.digest == base_digest else None
            location = None
            if members is None:
                location = self._route_member_source(payload.get("sha256"),base_digest)
                if location is None:
                    return {"routes":{},"next":None}
                if index is not None:
                    members = index.base_members
            revision = self.store.get_local("checkpoint_cache","contact_revision")
            key = base_digest,live.digest,revision
            if index is None or index.live.digest != live.digest or index.revision != revision:
                historical = live.digest != base_digest
                running = self._route_index_jobs.get(historical)
                if running is None or running[1].done():
                    recent = deque(maxlen=DIRECTORY_PAGE_MEMBERS)
                    task = asyncio.create_task(self._build_route_index(base_digest,live,members,location,recent))
                    self._route_index_jobs[historical] = key,task,recent
                    task.add_done_callback(lambda worker,lane=historical: self._route_index_done(lane,worker))
                else:
                    _,task,_ = running
                if self._route_index_jobs[historical][0] != key:
                    await asyncio.shield(asyncio.gather(task,return_exceptions=True))
                    continue
                try:
                    index = await asyncio.shield(task)
                except ResearchError as exc:
                    if exc.code != "checkpoint_expired":
                        raise
                    self._check_checkpoint_service()
                    self._authorize_peer(sender,public,"checkpoint_routes",payload)
                    return {"routes":{},"next":None}
                self._check_checkpoint_service()
            self._authorize_peer(sender,public,"checkpoint_routes",payload)
            sparse = payload.get("sparse_routes") is True
            reply = index.page(after,DIRECTORY_PAGE_MEMBERS,JOURNAL_BYTES,sparse=sparse)
            current = self.membership_snapshot()
            if current.digest != live.digest:
                # Membership can change faster than a cold scan. Send the safe
                # part of this page without restarting the scan or implying resets.
                actual = current.view.get("members",{})
                reply["routes"] = {name:contact for name,contact in reply["routes"].items()
                                   if actual.get(name,{}).get("public_key") == contact["public_key"]}
            if sparse and (current.digest != live.digest or
                           self.store.get_local("checkpoint_cache","contact_revision") != index.revision):
                reply["partial_routes"] = True
            return reply

    async def _build_route_index(self, base_digest, live, members, location, recent):
        index = await await_owned(asyncio.create_task(asyncio.to_thread(
            CheckpointRouteIndex.build,self.store,base_digest,live,members,location)))
        for change in recent:
            index.observe(*change)
        self._route_indexes[base_digest] = index
        self._route_indexes.move_to_end(base_digest)
        if len(self._route_indexes) > 2:
            keep = {base_digest,self.membership_snapshot().digest}
            oldest = next(key for key in self._route_indexes if key not in keep)
            del self._route_indexes[oldest]
        return index

    def _route_index_done(self, lane, worker):
        running = self._route_index_jobs.get(lane)
        if running and running[1] is worker:
            del self._route_index_jobs[lane]
        self._observe_checkpoint(worker)

    async def _checkpoint_contacts(self, source, manifest, staging, members):
        initial = staging.list_local("checkpoint_routes")
        return await self._read_route_hints(source,manifest,members,initial)

    async def _read_route_hints(self, source, manifest, members, initial):
        contacts = {}
        finished = manifest.get("route_pages") is not True
        empty_legacy = False
        def collect(routes):
            for member, contact in routes.items():
                if (member not in members or not isinstance(contact, dict)
                        or contact.get("public_key") != members[member]["public_key"]):
                    raise ResearchError("invalid_contact", "Checkpoint contact does not match confirmed membership")
                if member != self.node_id and (self.contacts.get(member) != contact or
                        contact != members[member]["contact"]):
                    contacts[member] = contact
        collect(initial)
        after = ""
        revision = None
        restarted = False
        complete = True
        seen = set()
        while manifest.get("route_pages") is True:
            try:
                request = {"view_digest":manifest["view_digest"],"after":after,"sparse_routes":True}
                if "sha256" in manifest:
                    request["sha256"] = manifest["sha256"]
                page = await self.rpc(source,"checkpoint_routes",request)
            except ResearchError as exc:
                if exc.code in {"peer_unreachable","peer_address_unavailable","transport_closed","frame_too_large","not_member"}:
                    break  # Preserve existing hints when a page could not be read.
                raise
            if not isinstance(page, dict) or "next" not in page:
                raise ResearchError("invalid_cursor", "Invalid checkpoint route page")
            routes, following = page.get("routes"), page["next"]
            if (not isinstance(routes, dict) or len(routes) > DIRECTORY_PAGE_MEMBERS
                    or following is not None and (not isinstance(following, str) or following <= after)
                    or any(not isinstance(member,str) or member <= after or following is not None and member > following for member in routes)):
                raise ResearchError("invalid_cursor", "Invalid checkpoint route page")
            sparse = page.get("sparse_routes") is True
            if sparse:
                version = page.get("route_revision")
                partial_page = page.get("partial_routes") is True
                if partial_page:
                    complete = False
                if (not isinstance(version,str) or not re.fullmatch("[0-9a-f]{64}",version)
                        or not partial_page and following is not None and max(routes,default=None) != following):
                    raise ResearchError("invalid_cursor","Invalid sparse checkpoint route page")
                if revision is not None and revision != version:
                    if not restarted:
                        after,revision,restarted = "",None,True
                        seen.clear()
                        contacts.clear()
                        collect(initial)
                        continue
                    # Under sustained address changes, finish with explicit hints
                    # only. Missing entries are no longer evidence of a reset.
                    complete = False
                revision = version
                seen.update(routes)
            else:
                complete = False
            collect(routes)
            if following is None:
                finished = not sparse or complete
                empty_legacy = not sparse and not after and not routes
                if sparse and complete:
                    # The whole set describes deviations from the signed member
                    # directory. A previous hint can now return to that directory.
                    candidates = self._unavailable.union(member for member,direct in self._route_is_direct.items() if not direct)
                    for member in candidates - seen:
                        if member != self.node_id and member in members:
                            base = members[member]["contact"]
                            if self.contacts.get(member) != base:
                                contacts[member] = base
                break
            after = following
        return contacts,finished,empty_legacy

    def _usable_route_hints(self, contacts):
        return {member:contact for member,contact in contacts.items()
                if self.contacts.get(member) != contact and (not self._route_is_direct.get(member)
                or member in self._unavailable or self.contacts.get(member,{}).get("public_key") != contact["public_key"])}

    def _write_route_hints(self, contacts):
        for member,contact in contacts.items():
            self.store.put_local("network_contacts",member,contact)
            self.store.put_local("checkpoint_route_hints",member,True)

    def _accept_route_hints(self, contacts):
        for member,contact in contacts.items():
            self._route_is_direct[member] = False
            self._remember_contact(member,contact,persist=False)

    def _start_route_retry(self):
        if (not self._route_retry_view or self._checkpoint_stopped or self._closed or self._joining
                or self._clock() < self._route_retry_after
                or self._route_retry_task is not None and not self._route_retry_task.done()):
            return
        membership = self.membership_snapshot()
        if (membership.digest == self._route_retry_view or self.node_id == self.committer.coordinator()
                or membership.view["members"].get(self.node_id,{}).get("public_key") != self.key.public):
            return
        self._route_retry_task = asyncio.create_task(self._retry_route_hints(membership,self._route_retry_view))
        self._route_retry_task.add_done_callback(self._route_retry_done)

    def _route_retry_done(self, task):
        if self._route_retry_task is task:
            self._route_retry_task = None
        self._observe_checkpoint(task)

    async def _retry_route_hints(self, membership, pending):
        # An old arbiter can return an unmarked empty page for an older member
        # view. After admission it accepts an ordinary member's current view
        # without exporting a checkpoint or extending a guest's download grant.
        self._route_retry_after = self._clock() + REPLICA_RETRY_SECONDS
        manifest = {"route_pages":True,"view_digest":membership.digest}
        try:
            contacts,finished,empty = await self._read_route_hints(
                self.committer.coordinator(),manifest,membership.view["members"],{})
        except ResearchError:
            return  # A failed optional route refresh never changes the confirmed state.
        if (not finished or self._closed or self._joining or self._route_retry_view != pending
                or self.membership_snapshot().digest != membership.digest):
            return
        contacts = self._usable_route_hints(contacts)
        retry = membership.digest if empty else None
        with self.store.transaction():
            self._write_route_hints(contacts)
            if retry:
                self.store.put_local("checkpoint_cache","retry_routes_after_view",retry)
            else:
                self.store.delete_local("checkpoint_cache","retry_routes_after_view")
        self._route_retry_view = retry
        self._accept_route_hints(contacts)

    @staticmethod
    async def _checkpoint_io(operation, *args, interrupt=None):
        stopped = threading.Event()
        worker = asyncio.create_task(asyncio.to_thread(operation,*args,stopped=stopped))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            stopped.set()
            if interrupt is not None and not worker.done():
                interrupt()
            await await_owned(asyncio.gather(worker,return_exceptions=True))
            raise

    def _checkpoint_file_page(self, rows, stopped):
        pending = []
        seen = set()
        for row in rows:
            if stopped.is_set():
                break
            ref = json.loads(row[0])
            identity = self.state._content_identity(ref)
            if identity in seen:
                continue
            seen.add(identity)
            try:
                self.state._content_exists(ref)
            except ResearchError as exc:
                if exc.code != "content_not_ready":
                    raise
                pending.append(ref)
        return pending

    def _repair_from_ancestor(self, staging, boundary, before):
        if before is None or not self._needs_receipt_repair:
            return False
        with self.store.transaction():
            current = self._head_summary()
            if current["position"] <= boundary["position"]:
                return False
            matches = self._matches_polled_head(boundary,before,current)
            if matches is None:
                raise ResearchError("synchronization_required","A current checkpoint is needed to repair these receipts")
            if not matches:
                raise ResearchError("checkpoint_rollback","Cannot establish the checkpoint as a confirmed ancestor")
            self.store.repair_receipts_from(staging)
            self.store.delete_local("checkpoint_cache","latest")
            self.store.delete_local("checkpoint_cache","latest_inline")
        self._needs_receipt_repair = False
        return True

    def _keep_checkpoint_work(self):
        wait = self._checkpoint_wait
        if wait is not None and wait.work is asyncio.current_task():
            self._checkpoint_wait = None

    async def _backfill_wal(self):
        try:
            await await_owned(asyncio.create_task(asyncio.to_thread(self.store.backfill_wal)))
        except sqlite3.Error as exc:
            if (getattr(exc,"sqlite_errorcode",0) & 255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                logging.getLogger(__name__).warning("Could not backfill the WAL", exc_info=True)

    async def _backfill_journal_wal(self):
        try:
            await self._backfill_wal()
        finally:
            self._journal_backfill = None

    async def _backfill_checkpoint_wal(self, pages):
        try:
            await self._backfill_wal()
        finally:
            try:
                self.store.resume_wal_autocheckpoint(pages)
            finally:
                self._checkpoint_backfill = None

    async def _restore_checkpoint_attachment(self, source, manifest, peers, ref, ticket_page):
        needed = partial(self.store.checkpoint_content_needed,manifest["head"]["position"],ref)
        def check():
            if not needed():
                raise _ObsoleteAttachment
        try:
            await self._ensure_content(ref, lambda destination: self._fetch_verified(
                source,"content_chunk",ref,manifest,peers,destination,ticket_page=ticket_page,check=check),needed=needed)
        except _ObsoleteAttachment:
            pass
        except ResearchError:
            if needed():
                raise

    async def _restore_checkpoint_files(self, source, manifest, peers, pending):
        # Replica transfers share route health and a rolling page of ticket
        # renewals. Keep that path ordered. On the direct path, fall back to
        # sequential reads if a concurrent page could overcommit free space.
        if (peers or len(pending) < 2 or
                sum(ref["size"] for ref in pending) > shutil.disk_usage(self.store.content_dir).free):
            ticket_page = dict.fromkeys(ref["sha256"] for ref in pending)
            for ref in pending:
                await self._restore_checkpoint_attachment(source,manifest,peers,ref,ticket_page)
                ticket_page.pop(ref["sha256"],None)
            return
        remaining = iter(pending)

        async def download_files():
            for ref in remaining:
                await self._restore_checkpoint_attachment(source,manifest,peers,ref,None)

        workers = [asyncio.create_task(download_files())
                   for _ in range(min(CHECKPOINT_DIRECT_DOWNLOADS,len(pending)))]
        work = asyncio.gather(*workers)
        try:
            await asyncio.shield(work)
        finally:
            for worker in workers:
                if not worker.done() and not worker.cancelling():
                    worker.cancel()
            # Keep ownership of resumable files and their locks until all
            # active reads and background verification have drained.
            await await_owned(asyncio.gather(work,*workers,return_exceptions=True))

    async def _apply_checkpoint(self, source, manifest, staging, *, repair_from=None):
        def check_departure():
            if self._confirmed_exit is not None:
                raise ResearchError("planned_departure","This endpoint already confirmed its departure")
            if self._pending_departure is not None and not self._joining:
                receipt = staging.operation_receipt(self._pending_departure)
                if receipt and receipt["status"] == "committed":
                    raise ResearchError("departure_pending","Recover the endpoint's final decision before installing a checkpoint")
        check_departure()
        head = staging.get_shared("protocol_head")
        view = staging.get_shared("network_view")
        signed_genesis = staging.get_shared("network_genesis")
        if not head or not view or not signed_genesis:
            raise ResearchError("invalid_checkpoint", "Checkpoint is missing its confirmed network metadata")
        position = head.get("position")
        certificate = head.get("certificate")
        if (type(position) is not int or position < 0 or (position == 0 and certificate is not None)
                or (position > 0 and not isinstance(certificate, dict))):
            raise ResearchError("invalid_checkpoint", "Checkpoint certificate does not match its position")
        calculated = staging.shared_digest()
        boundary = {key: head[key] for key in ("position", "hash", "state_digest")}
        if (calculated != head["state_digest"] or boundary != manifest["head"]
                or digest(view) != manifest["view_digest"]):
            raise ResearchError(
                "checkpoint_checksum",
                "Checkpoint does not match its confirmed boundary",
            )
        trusted = (self._join_info or {}).get("publisher") or verify(
            self.store.get_shared("network_genesis")
        )["publisher"]
        genesis = verify(signed_genesis, trusted)
        if position:
            body = certificate["candidate"]["body"]
            historical = (staging.get_local("protocol_views", str(body["view_epoch"]))
                          if body["view_epoch"] != view["epoch"] and "view" in body["command"].get("command", {}) else None)
            old_view = certifying_view(view, certificate, historical)
            verify(
                certificate["candidate"],
                old_view["members"][body["coordinator_id"]]["public_key"],
            )
            if (
                digest(old_view) != body["view_digest"]
                or body["position"] != head["position"]
                or self.committer.decision_hash(certificate) != head["hash"]
                or certificate["state_digest"] != head["state_digest"]
            ):
                raise ResearchError(
                    "invalid_checkpoint",
                    "Checkpoint certificate does not bind its boundary",
                )
            self.committer.check_certificate(certificate, body, old_view, trusted)
            confirmed = staging.operation(body["operation_id"])
            if (not confirmed or confirmed["digest"] != digest(body["command"])
                    or (confirmed["receipt"] or {}).get("status") != certificate["outcome"]):
                raise ResearchError("checkpoint_missing_operation", "Checkpoint lacks its final operation receipt")
        else:
            expected = digest({"genesis": genesis, "view": view})
            if head["hash"] != expected:
                raise ResearchError("invalid_checkpoint", "Genesis boundary differs")
        local = self._head_summary()
        if local["position"] > position and self._repair_from_ancestor(staging,boundary,repair_from):
            return False
        if local["position"] > position or (local["state_digest"] is not None and local["position"] == position and local != boundary):
            raise ResearchError(
                "checkpoint_rollback",
                "Checkpoint cannot replace a newer or conflicting confirmed boundary",
            )
        publication = staging.get_shared("config_publication")
        async def refresh_configuration():
            if publication and (self._activated_sha != publication["sha256"]
                                or self.state.common_version != publication["common_version"]):
                await self._refresh_confirmed_publication(publication,
                    needed=lambda: self._head_summary()["position"] <= position)
        try:
            await refresh_configuration()
        except ResearchError as exc:
            if exc.code != "publication_not_verified":
                raise
            package = await self.rpc(source,"current_config",{})
            if package["metadata"] != publication:
                raise ResearchError("synchronization_required","Retry against the latest published checkpoint")
            await self._stage_config(source,trusted,package)
        peers = (await self._transfer_peers(source, manifest)
                 if self.node_id in view["members"] or manifest.get("transfer_ticket") else [])
        refs = staging.db.execute("SELECT ref FROM temp.checkpoint_content_refs")
        while rows := refs.fetchmany(CHECKPOINT_FILE_BATCH):
            pending = await self._checkpoint_io(self._checkpoint_file_page,rows)
            if pending:
                # These known missing files still need attention if live decisions win.
                self._keep_checkpoint_work()
                await self._restore_checkpoint_files(source,manifest,peers,pending)
        members = view["members"]
        contacts,finished_routes,empty_legacy = await self._checkpoint_contacts(source, manifest, staging, members)
        if self._head_summary()["position"] <= position:
            await refresh_configuration()  # Local choices may have changed during the file transfer.

        # Recheck after the last asynchronous configuration refresh as well as
        # after pagination. A usable direct announcement wins until commit.
        offered = contacts
        contacts = self._usable_route_hints(offered)
        readmitted = set()
        direct_routes = {}
        if manifest["view_digest"] != self._observation_membership.digest:
            previous = self._observation_membership.view.get("members",{})
            epoch = self._observation_membership.view.get("epoch",0)
            readmitted = {name for name,public in staging.db.execute(
                "SELECT member,public FROM temp.checkpoint_admissions WHERE epoch>? AND epoch<=?",(epoch,view["epoch"]))
                if members.get(name,{}).get("public_key") == public}
            changed = {name:entry for name,entry in members.items() if name != self.node_id and
                       (name in readmitted or previous.get(name) != entry)}
            saved = self.store.local_for_keys("network_contacts",changed)
            observed = self._install_direct_contacts or {}
            for name,entry in changed.items():
                if observed.get(name) == entry["public_key"] and name not in self._unavailable:
                    contacts.pop(name,None)
                    known = self.contacts[name]
                    if name in saved or known != entry["contact"]:
                        direct_routes[name] = known
                    continue
                target = offered.get(name,entry["contact"])
                if name in saved or target != entry["contact"]:
                    contacts[name] = target
        retry_view = self._route_retry_view
        if empty_legacy:
            retry_view = manifest["view_digest"]
        elif finished_routes:
            retry_view = None

        def can_install():
            if self._closed:
                raise ResearchError("network_closed","Node is closing")
            check_departure()
            current = self._head_summary()
            if current["position"] <= position and not self._can_install_version(manifest["common_version"]):
                raise ResearchError("config_mismatch","Checkpoint configuration is no longer available for installation")
            if current == local or current["position"] < position:
                return True
            if current["position"] == position:
                if current != boundary:
                    raise ResearchError("checkpoint_rollback", "Concurrent checkpoint conflicts with local decision")
                return self._needs_receipt_repair
            return False

        def persist_evidence():
            self.store.db.execute(
                "DELETE FROM local WHERE namespace='network_outbox' AND EXISTS "
                "(SELECT 1 FROM operations WHERE id=local.key AND receipt IS NOT NULL)"
            )
            if self._joining and self.node_id not in members:
                self.store.put_local("network_join", "pending", {
                    "node_id": self.node_id, "public_key": self.key.public, "hash": head["hash"],
                })
            if self._needs_receipt_repair:
                if self.store.has_misbound_receipts():
                    raise ResearchError("checkpoint_missing_operation", "Checkpoint leaves damaged receipts unresolved")
                self.store.delete_local("checkpoint_cache", "latest")
                self.store.delete_local("checkpoint_cache", "latest_inline")
            if head.get("certificate"):
                self.store.put_local("protocol_decisions", str(head["position"]), head["certificate"])
                if old_view["epoch"] != view["epoch"] and "view" in body["command"].get("command", {}):
                    self.store.put_local("protocol_views", str(old_view["epoch"]), old_view)
            active = self.store.get_local("protocol", "active")
            if active and active["body"]["position"] <= head["position"]:
                registered = staging.operation(active["body"]["operation_id"])
                if (not registered or not registered["receipt"]
                        or registered["digest"] != digest(active["body"]["command"])):
                    raise ResearchError("checkpoint_missing_operation", "Checkpoint does not settle the locked candidate")
                self.store.delete_local("protocol", "active")
            self.store.prune_membership_views()
            self._write_route_hints(contacts)
            for member,contact in direct_routes.items():
                self.store.put_local("network_contacts",member,contact)
                self.store.delete_local("checkpoint_route_hints",member)
            if retry_view != self._route_retry_view:
                if retry_view:
                    self.store.put_local("checkpoint_cache","retry_routes_after_view",retry_view)
                else:
                    self.store.delete_local("checkpoint_cache","retry_routes_after_view")

        notice = self._pending_head_notice(position)
        pages = (self.store.defer_wal_backfill(staging.db.execute("PRAGMA page_count").fetchone()[0])
                 if self._journal_backfill is None else None)
        backfill = None
        try:
            if self.store.install_staged_store(staging.path,persist_evidence=persist_evidence,can_install=can_install) is False:
                self._repair_from_ancestor(staging,boundary,repair_from)
                return False
            if pages is not None:
                backfill = self._checkpoint_backfill = asyncio.create_task(self._backfill_checkpoint_wal(pages))
            # Finish the synchronous part of the handoff before other requests run.
            self.state.invalidate_trigger_catch_up()
            self._keep_checkpoint_work()
            self._needs_receipt_repair = False
            if self._route_retry_view != retry_view:
                self._route_retry_after = 0
            self._route_retry_view = retry_view
            self._accept_route_hints(contacts)
            self._refresh_contacts(self.membership_snapshot(),readmitted=readmitted)
            await self._activate_publication()
            self.store.discard_applied_preparations(head["position"])
            self._notice_confirmed_head(notice)
        finally:
            if backfill is not None:
                await await_owned(backfill)
            elif pages is not None:
                self.store.resume_wal_autocheckpoint(pages)

    @staticmethod
    def _shared_content_refs(snapshot):
        found = {}
        for row in snapshot["records"]:
            record = json.loads(row["body"])
            if "content_ref" in record:
                found[record["content_ref"]["sha256"]] = record["content_ref"]
        return list(found.values())

    def _requires_journal_only(self, payload):
        return payload.get("checkpoint_receipts_by_id") is not True and self.store.has_multiple_shared_receipts()

    def _single_decision_fits(self, size, join_gap):
        if size > MAX_FRAME:
            return False
        result = {"decisions": []}
        if join_gap is not None:
            # During admission the same page can travel as a reply or as a push.
            request = self._request_envelope("install_checkpoint", result)
            if size + len(canonical_json(request).encode()) > MAX_FRAME:
                return False
            result = {**result, "status": "journal_required", "remaining": join_gap}
        return size + len(canonical_json(self._response_envelope(result)).encode()) <= MAX_FRAME

    @staticmethod
    def _journal_file(decision):
        if decision["outcome"] == "committed":
            args = decision["candidate"]["body"]["command"].get("args",{})
            entry = args.get("entry") or args.get("replacement") or {}
            return (entry.get("content_ref") or {}).get("sha256")

    def _journal_file_retired(self, decision):
        sha = self._journal_file(decision)
        return bool(sha and not self.store.shared_content_referenced(sha))

    @classmethod
    def _is_trigger_page(cls, decision):
        body = cls._journal_body(decision)
        return body is not None and body["command"].get("command", {}).get("kind") == TRIGGER_PAGE_COMMAND

    def _journal_page(self, start, end, *, join_gap=None, check_files=False, trigger_pages=True):
        decisions = []
        last = min(end,self._head_summary()["position"],start + JOURNAL_BATCH - 1)
        page = self.store.decision_json_page(start,last,JOURNAL_BYTES,
                                             lambda size: self._single_decision_fits(size,join_gap))
        with closing(page):
            for raw in page:
                decision = json.loads(raw)
                if (self._journal_body(decision) is None or check_files and self._journal_file_retired(decision)
                        or not trigger_pages and self._is_trigger_page(decision)):
                    break
                decisions.append(decision)
        return decisions

    @staticmethod
    def _journal_body(decision):
        if not isinstance(decision, dict) or not decision.get("arbitration"):
            return None
        candidate = decision.get("candidate")
        body = candidate.get("body") if isinstance(candidate, dict) else None
        if (not isinstance(body, dict) or type(body.get("position")) is not int
                or "common_version" not in body or not isinstance(body.get("command"), dict)
                or "kind" not in body["command"] or "outcome" not in decision):
            return None
        return body

    async def _advance_legacy_replica(self, member):
        # Older readers can misassign receipts when installing a multi-operation
        # checkpoint. Deliver a bounded batch through their normal signed-decision RPC.
        if self.node_id == self.committer.coordinator():
            status = await self.rpc(member, "status", {"summary_only": True})
            start = status["head"]["position"] + 1
            target = min(start + JOURNAL_BATCH - 1, self._head_summary()["position"])
            if start <= target and status["common_version"] == self.state.common_version:
                page = await self._dispatch(self.node_id, self.key.public, "decision_batch",
                                            {"start": start, "end": target})
                if page["decisions"]:
                    for decision in page["decisions"]:
                        await self.rpc(member, "decision", {"decision": decision})
                    raise ResearchError("journal_retry", "Signed decisions delivered; resume from the local journal")
        raise ResearchError("checkpoint_upgrade_required", "Upgrade this node to install operation receipts by ID")

    async def _replay_journal(self, member, public_key, target, batched):
        clock = asyncio.get_running_loop().time
        while (start := self._head_summary()["position"] + 1) <= target:
            end = min(start + JOURNAL_BATCH - 1, target)
            method, payload = (("decision_batch", {"start": start, "end": end}) if batched
                               else ("decision_at", {"position": start}))
            try:
                reply = await self.rpc(member, method, {**payload,"journal_file_recovery":True})
            except ResearchError as exc:
                if exc.code == "frame_too_large":
                    return  # Recover from a verified checkpoint if the peer cannot frame this page.
                raise
            if batched:
                decisions = reply.get("decisions") if isinstance(reply, dict) else None
                if not isinstance(decisions, list):
                    return
                if len(decisions) > end - start + 1:
                    raise ResearchError("invalid_journal", "Response exceeds requested decision range")
            else:
                decisions = [reply] if reply else []
            if not decisions:
                return  # Missing, legacy, or oversized first entry: use a checkpoint.
            apply_seconds = 0.0
            for position, decision in enumerate(decisions, start):
                if self._confirmed_exit is not None:
                    return
                body = self._journal_body(decision)
                if body is None:
                    return
                if body["position"] != position:
                    raise ResearchError("invalid_journal", "Journal positions are not contiguous")
                if self._head_summary()["position"] >= position:
                    continue  # A live push applied it during the RPC.
                if body["common_version"] != self.state.common_version:
                    return
                started = clock()
                try:
                    await self._dispatch(member, public_key, "decision", {"decision": decision})
                except ResearchError as exc:
                    if exc.code != "publication_not_verified" and exc.code not in _JOURNAL_FILE_REFRESH:
                        raise
                    # A verified current snapshot can span a retired file or an
                    # unstaged intermediate configuration. Other read errors stay visible.
                    return
                apply_seconds += clock() - started
                # Run ready callbacks between durable decisions. After a long
                # application slice, also give Iroh time for successive I/O callbacks.
                if apply_seconds >= JOURNAL_APPLY_SECONDS:
                    apply_seconds = 0.0
                    await asyncio.sleep(JOURNAL_IO_PAUSE_SECONDS)
                else:
                    await asyncio.sleep(0)

    def _pending_head_notice(self, position):
        wait = self._checkpoint_wait
        if (wait is not None and position >= wait.position and not wait.reached.done()
                and wait.work is not asyncio.current_task() and self._head_summary()["position"] < wait.position):
            return wait

    def _notice_confirmed_head(self, wait):
        if wait is not None and wait is self._checkpoint_wait and not wait.reached.done():
            wait.reached.set_result(self._head_summary())

    async def _until_confirmed(self, before, target, run, *args):
        """During ordinary catch-up a verified live decision can finish this stage first."""
        def check(current):
            if current["position"] < target["position"]:
                return False
            matches = self._matches_polled_head(target,before,current)
            if matches is None:
                raise ResearchError("synchronization_required","A newer installed checkpoint requires a fresh signed status")
            if not matches:
                raise ResearchError("state_divergence","Local decisions do not confirm the signed recovery boundary")
            return True

        if check(self._head_summary()):
            return None
        reached = asyncio.get_running_loop().create_future()
        work = asyncio.create_task(run(*args))
        watch = self._checkpoint_wait = _CheckpointWait(target["position"],work,reached)
        try:
            await asyncio.wait((work,reached),return_when=asyncio.FIRST_COMPLETED)
            if self._checkpoint_wait is not watch:
                return await asyncio.shield(work)
            if reached.done() and check(reached.result()):
                # A completed manifest may advertise a newer boundary. Keep that
                # success, but an obsolete download is no longer needed.
                if not work.done() or work.cancelled():
                    return None
            if work.done() and not work.cancelled() and isinstance(error := work.exception(),ResearchError):
                if error.code in {"checkpoint_rollback","checkpoint_expired","peer_unreachable","transport_closed",
                                  "peer_address_unavailable","content_not_ready","content_not_shared"} and check(self._head_summary()):
                    return None
            return work.result()
        finally:
            self._checkpoint_wait = None
            reached.cancel()
            if not work.done():
                work.cancel()
                await await_owned(asyncio.gather(work,return_exceptions=True))
            elif not work.cancelled():
                work.exception()  # Observe errors even when a conflicting live boundary raised first.

    async def synchronize(self, *, status=None, operation_id=None):
        member = self.committer.coordinator()
        if self._joining or self._confirmed_exit is not None or member == self.node_id:
            return
        async with self._sync_lock:
            # A preceding catch-up or live push may have applied this submitter's
            # decision while it waited. Unrelated callers still check a fresh head.
            if self._confirmed_exit is not None:
                return
            if (status is None and operation_id is not None and not self._needs_receipt_repair
                    and self.store.operation_receipt(operation_id)):
                return
            membership = self.membership_snapshot()
            if not membership.view:
                raise ResearchError("not_joined", "Node has no confirmed member view")
            self._refresh_contacts(membership)
            public = membership.view["members"][member]["public_key"]
            if status is None:
                try:
                    status = await self.rpc(member, "status", {"summary_only": True})
                except ResearchError as exc:
                    if exc.code not in {"peer_unreachable", "peer_address_unavailable", "transport_closed"}:
                        raise
                    return
            target = status["head"]
            local = self._head_summary()
            stale_status = target["position"] < local["position"]
            if stale_status:
                if not self._needs_receipt_repair:
                    return  # A live decision overtook this signed status response.
                # A later decision did not repair the older receipt. Ask the
                # arbiter to attest at least the boundary we now have.
                target = local
            if target["position"] == local["position"] and target != local:
                raise ResearchError("state_divergence", "Peers have conflicting confirmed heads")
            if not stale_status and status["common_version"] != self.state.common_version:
                try:
                    self._check_local_edit()
                    offered = status.get("publication_metadata")
                    if isinstance(offered,dict) and offered.get("common_version") == status["common_version"]:
                        self._check_cached_policy(offered)
                    publication = await self.rpc(member, "current_config", {})
                    if publication["metadata"]["common_version"] != status["common_version"]:
                        raise ResearchError("config_mismatch", "Retry against the current signed publication")
                    await self._stage_config(member, public, publication)
                except ResearchError as exc:
                    self._block_publication(exc)
                    raise
            if target == local and not self._needs_receipt_repair:
                return
            self.block("synchronizing")
            if not self._needs_receipt_repair and (status["common_version"] == self.state.common_version
                                                   or target["position"]-local["position"]<=JOURNAL_BATCH):
                await self._until_confirmed(local,target,self._replay_journal,
                                            member,public,target["position"],status.get("journal_batch") is True)
            if self._confirmed_exit is not None:
                return
            if self._needs_receipt_repair or self._head_summary()["position"] < target["position"]:
                request = (member, "checkpoint_manifest", {"min_position":target["position"]})
                repair = self._needs_receipt_repair
                signed = (await self.rpc(*request) if repair else
                          await self._until_confirmed(local,target,self.rpc,*request))
                if signed is not None:
                    manifest = self._verified_checkpoint_manifest(member,signed)
                    boundary = manifest["head"]
                    if boundary["position"] < target["position"]:
                        raise ResearchError("invalid_checkpoint","Checkpoint does not reach the requested log position")
                    if boundary["position"] == target["position"] and boundary != target:
                        raise ResearchError("state_divergence","Checkpoint conflicts with the signed status")
                    if repair:
                        await self._install_checkpoint_body(member,manifest,repair_from=local)
                    else:
                        await self._until_confirmed(local,boundary,self._install_checkpoint_body,member,manifest)
            current = self._head_summary()
            if current["position"] < target["position"]:
                raise ResearchError("synchronization_required","Replica has not reached the requested log position")
            if current["position"] == target["position"] and current != target:
                raise ResearchError("state_divergence", "Recovered journal conflicts with signed head")

    def _draft_manifest(self, payload):
        after = payload.get("after", 0)
        if type(after) != int or not 0 <= after < 2**63:
            raise ResearchError("invalid_cursor", "Draft cursor must be a nonnegative SQLite row ID")
        until = payload.get("until")
        if until is not None and (type(until) is not int or not after <= until < 2**63):
            raise ResearchError("invalid_cursor","Invalid draft scan boundary")
        kind = payload.get("draft_kind")
        if kind not in (None,"notes","files"):
            raise ResearchError("invalid_cursor","Invalid draft kind")
        where = "WHERE namespace='network_outbox' AND json_extract(value,'$.type')='append'"
        queue = f"FROM local INDEXED BY network_draft_order {where}"
        params = ()
        extra = {}
        if kind:
            queue = f"FROM local INDEXED BY network_draft_file_order {where} AND (json_type(value,'$.record.content_ref') IS 'object')=?"
            params = (int(kind=="files"),)
            extra["draft_kind"] = kind
        with self.store.read_view():
            if kind=="notes":
                extra["has_file_drafts"] = self.store.db.execute("SELECT 1 "+queue+" LIMIT 1",(1,)).fetchone() is not None
            if until is None:
                until = self.store.db.execute("SELECT max(rowid) "+queue,params).fetchone()[0] or 0
            rows = (self.store.db.execute("SELECT rowid,key "+queue+" AND rowid>? AND rowid<=? ORDER BY rowid LIMIT 33",
                                          (*params,after,until)).fetchall() if until>after else [])
        return {"operations": [r["key"] for r in rows[:32]], "draft_batch": True,
                "next": rows[31]["rowid"] if len(rows)>32 else 0, "until":until, **extra}

    def _draft_batch(self, payload):
        ids = payload.get("operations")
        if (not isinstance(ids,list) or not 1 <= len(ids) <= JOURNAL_BATCH
                or not all(isinstance(op,str) for op in ids) or len(set(ids)) != len(ids)):
            raise ResearchError("invalid_cursor","Invalid list of requested drafts")
        commands, size, processed = [], 0, 0
        for op in ids:
            raw = self.store.queued_draft_json(op)
            if raw is not None:
                length = len(raw) if raw.isascii() else len(raw.encode())
                if commands and size + length > JOURNAL_BYTES:
                    break
                command = json.loads(raw)
                if length > JOURNAL_BYTES:
                    # A legal single draft can exceed the target once its author signature is included.
                    overhead = len(canonical_json(self._response_envelope({"commands":[],"processed":processed+1})).encode())
                    if length + overhead > MAX_FRAME and len(canonical_json(command).encode()) + overhead > MAX_FRAME:
                        processed += 1
                        continue
                commands.append(command)
                size += length
            processed += 1
            if size >= JOURNAL_BYTES:
                break
        return {"commands":commands,"processed":processed}

    async def _read_draft_bodies(self, peer, missing, batched, check):
        while missing:
            check()
            if not batched or len(missing)==1:
                op = missing[0]
                try:
                    cmd = await self.rpc(peer,"draft_fetch",{"operation_id":op})
                except ResearchError as exc:
                    if exc.code != "frame_too_large":
                        raise
                else:
                    if isinstance(cmd,dict) and cmd.get("operation_id")==op:
                        yield cmd
                missing = missing[1:]
                continue
            try:
                page = await self.rpc(peer,"draft_batch",{"operations":missing})
            except ResearchError as exc:
                if exc.code not in {"frame_too_large","unknown_message"}:
                    raise
                batched = False
                continue
            count = page.get("processed") if isinstance(page,dict) else None
            if type(count) is not int or not 1 <= count <= len(missing):
                raise ResearchError("invalid_cursor","Invalid draft body page")
            selected, missing = missing[:count], missing[count:]
            commands = page.get("commands")
            if (not isinstance(commands,list) or len(commands)>count
                    or any(not isinstance(cmd,dict) or cmd.get("operation_id") not in selected for cmd in commands)):
                raise ResearchError("invalid_cursor","Draft response differs from requested IDs")
            by_id = {cmd["operation_id"]:cmd for cmd in commands}
            if len(by_id)!=len(commands):
                raise ResearchError("invalid_cursor","Duplicate draft in response")
            for op in selected:
                if op in by_id:
                    yield by_id[op]

    async def _save_peer_drafts(self,peer,assigned,batched,kind,check):
        saw_file = False
        async for cmd in self._read_draft_bodies(peer,assigned,batched,check):
            check()
            try:
                access = None
                args = cmd.get("args")
                entry = args.get("entry") if isinstance(args,dict) else None
                has_file = isinstance(entry,dict) and bool(entry.get("content_ref"))
                saw_file |= has_file
                if has_file != (kind=="files"):
                    continue  # Older peers send mixed pages. Only the file worker owns file transfers.
                if has_file:
                    self.committer.verify_append(cmd)
                    worker = self._draft_workers[peer,kind]
                    worker.transferring = cmd["operation_id"]
                    try:
                        access = await self.prepare_contents(cmd,source=peer,grant_access=False,check=check)
                    finally:
                        worker.transferring = None
                    check()
                self.committer.save_authored_append(cmd,content_access=access)
            except ResearchError:
                # This draft's author, permission or attachment can be checked again on a later pass.
                continue
        return saw_file

    def _cancel_draft_workers(self):
        for offer in self._draft_file_offers.values():
            offer.finished.cancel()
        self._draft_file_offers.clear()
        for source in self._draft_workers.values():
            if not source.task.done() and not source.task.cancelling():
                source.task.cancel()

    def _draft_worker_done(self, key, finished, task):
        source = self._draft_workers.get(key)
        if source is not None and source.task is task:
            del self._draft_workers[key]
        error = None if task.cancelled() else task.exception()
        if finished is not None:
            if error is None:
                finished.set_result(None)
            else:
                finished.set_exception(error)
                finished.exception()  # A periodic heartbeat does not await optional drafts.
        if error is not None:
            logging.getLogger(__name__).error("Offline draft transfer failed for %s",key,
                                              exc_info=(type(error),error,error.__traceback__))
        self._start_offered_draft_files()

    def _start_draft_worker(self, peer, kind, public_key, own_key, version, finished=None):
        key = (peer,kind)
        task = asyncio.create_task(self._pull_peer_drafts(peer,kind,public_key,own_key,version))
        self._draft_workers[key] = _DraftPull(public_key,own_key,task)
        task.add_done_callback(partial(self._draft_worker_done,key,finished))

    def _start_offered_draft_files(self):
        # Keep at least half the capacity available for manifests and ordinary notes.
        # Waiting sources retain only their identity and configuration, never draft bodies.
        if not self._draft_file_offers:
            return
        files = sum(kind=="files" for _,kind in self._draft_workers)
        slots = min(OFFLINE_PEERS_PER_PROBE-len(self._draft_workers), OFFLINE_PEERS_PER_PROBE//2-files)
        for _ in range(min(slots,len(self._draft_file_offers))):
            peer, offer = self._draft_file_offers.popitem(last=False)
            self._start_draft_worker(peer,"files",offer.public_key,offer.own_key,offer.version,offer.finished)

    def _withdraw_draft_file_offer(self, peer):
        offer = self._draft_file_offers.pop(peer,None)
        if offer is not None:
            offer.finished.cancel()

    async def _pull_peer_drafts(self, peer, kind, public_key, own_key, version):
        owner = asyncio.current_task()
        key = (peer,kind)

        def check():
            if (owner.cancelling() or self._closed or self._activation_pending
                    or self.mode != "decentralized" or self.state.common_version != version):
                raise ResearchError("source_restricted","Draft exchange has stopped or changed configuration")
            members = self.membership_snapshot().view.get("members",{})
            if (members.get(self.node_id,{}).get("public_key") != own_key
                    or members.get(peer,{}).get("public_key") != public_key):
                raise ResearchError("not_member","Draft exchange membership changed")

        try:
            cursor = self._draft_cursors.get(key)
            after = cursor.after if cursor and cursor.public_key == public_key else 0
            request = {"after":after, "draft_kind":kind}
            if cursor and cursor.public_key == public_key and cursor.until is not None:
                request["until"] = cursor.until
            check()
            listing = await self.rpc(peer, "draft_manifest", request)
            check()
            ids = listing.get("operations") if isinstance(listing, dict) else None
            if (not isinstance(ids, list) or len(ids) > 32 or not all(isinstance(key, str) for key in ids)
                    or type(listing.get("next")) is not int or not 0 <= listing["next"] < 2**63
                    or listing["next"] and listing["next"] <= after):
                raise ResearchError("invalid_cursor", "Invalid draft manifest page")
            if listing.get("draft_kind") not in (None,kind):
                raise ResearchError("invalid_cursor","Peer returned another kind of draft page")
            until = listing.get("until")
            if until is not None and (type(until) is not int or not 0 <= until < 2**63
                    or ("until" in request and request["until"] != until)
                    or (ids and until <= after)
                    or (listing["next"] and listing["next"] >= until)):
                raise ResearchError("invalid_cursor","Inconsistent draft scan boundary")
            file_key = (peer,"files")
            if listing.get("draft_kind") is None:
                needs_files = file_key in self._draft_cursors
                active = self._draft_workers.get(file_key)
                if kind=="notes" and active and active.transferring is not None:
                    # A mixed legacy manifest may advertise a file we are already receiving.
                    ids = [op for op in ids if op != active.transferring]
            else:
                needs_files = listing.get("has_file_drafts") is True
                if kind=="notes" and listing.get("has_file_drafts") is False and file_key not in self._draft_workers:
                    self._withdraw_draft_file_offer(peer)
                    self._draft_cursors.pop(file_key,None)
            inflight = self._draft_inflight
            while missing := self.store.missing_drafts(ids):
                # Claims span overlapping heartbeats. Release our own before waiting on another source.
                ids = [op for op in missing if (kind,op) in inflight]
                waiting = {inflight[kind,op] for op in ids}
                assigned = [op for op in missing if (kind,op) not in inflight]
                if assigned:
                    finished = asyncio.get_running_loop().create_future()
                    for op in assigned:
                        inflight[kind,op] = finished
                    try:
                        saw_file = await self._save_peer_drafts(peer,assigned,listing.get("draft_batch") is True,kind,check)
                        needs_files |= saw_file
                    finally:
                        for op in assigned:
                            del inflight[kind,op]
                        finished.set_result(None)
                if not waiting:
                    break
                _, pending = await asyncio.wait(waiting,timeout=self._heartbeat_interval)
                if pending:
                    if until is None:
                        return  # An older sender has no fixed end: retain this cursor.
                    break  # Revisit overlaps on the next bounded sweep; later pages can progress.
                check()
            check()
            if listing["next"]:
                self._draft_cursors[key] = _DraftCursor(public_key, listing["next"], until)
            else:
                self._draft_cursors.pop(key,None)
            if kind=="notes" and needs_files:
                if file_key in self._draft_workers:
                    return self._draft_workers[file_key].task
                offer = self._draft_file_offers.get(peer)
                if offer is None:
                    offer = _DraftFileOffer(public_key,own_key,version,asyncio.get_running_loop().create_future())
                    self._draft_file_offers[peer] = offer
                    self._start_offered_draft_files()
                return offer.finished
        except ResearchError:
            return

    def _align_draft_view(self, membership):
        if membership.digest == self._draft_view_digest:
            return
        members = membership.view["members"]
        own_key = members.get(self.node_id,{}).get("public_key")
        self._draft_cursors = {key:cursor for key,cursor in self._draft_cursors.items()
                               if members.get(key[0],{}).get("public_key") == cursor.public_key}
        for name,offer in list(self._draft_file_offers.items()):
            if own_key != offer.own_key or members.get(name,{}).get("public_key") != offer.public_key:
                self._withdraw_draft_file_offer(name)
        for (name,_),source in self._draft_workers.items():
            if own_key != source.own_key or members.get(name,{}).get("public_key") != source.public_key:
                if not source.task.done() and not source.task.cancelling():
                    source.task.cancel()
        self._draft_view_digest = membership.digest

    def _schedule_draft_pulls(self, membership):
        if (self._closed or self.transport.closed or self._waiting_for_address or self._activation_pending or self.mode != "decentralized"
                or not any(schema.get("offline_append") for schema in self.config.states.values())):
            self._cancel_draft_workers()
            return
        self._align_draft_view(membership)
        members = membership.view["members"]
        own_key = members.get(self.node_id,{}).get("public_key")
        if own_key != self.key.public:
            self._cancel_draft_workers()
            return
        if len(self._draft_workers) >= OFFLINE_PEERS_PER_PROBE:
            return
        excluded = {self.node_id,self.committer.coordinator()}
        ordered = membership.ordered_members
        start = bisect_right(ordered,self._draft_after)
        for offset in range(min(len(ordered),OFFLINE_PEERS_PER_PROBE + len(excluded))):
            peer = ordered[(start + offset) % len(ordered)]
            if peer in excluded or (peer,"notes") in self._draft_workers:
                continue
            public = members[peer]["public_key"]
            self._start_draft_worker(peer,"notes",public,own_key,self.state.common_version)
            self._draft_after = peer
            if len(self._draft_workers) == OFFLINE_PEERS_PER_PROBE:
                break

    async def pull_authored_appends(self, membership):
        self._schedule_draft_pulls(membership)
        await self._wait_draft_pulls([source.task for source in self._draft_workers.values()])

    async def _wait_draft_pulls(self, tasks, deadline=None):
        # An explicit probe can also observe a fast attachment pass discovered by
        # its manifests. It never owns those tasks or holds the heartbeat lock.
        while tasks:
            timeout = None if deadline is None else max(0,deadline-asyncio.get_running_loop().time())
            done,pending = await asyncio.wait(tasks,timeout=timeout)
            if deadline is not None and self.state.blocked_reason != "arbiter_unreachable":
                return
            # A note reader returns only its own offered file pass. File passes
            # return None, so another heartbeat cannot extend this caller's work.
            tasks = set()
            for task in done:
                if not task.cancelled():
                    following = task.result()
                    if following is not None:
                        tasks.add(following)
            if pending:
                return

    def _remember_peers(self, observations):
        profiles, uids = {}, {}
        for member, key, uid, profile in observations:
            if key not in self.peer_uids and isinstance(uid, str) and re.fullmatch("[0-9a-f]{32}", uid):
                uids[key] = uid
            if profile is None or (profile == {} and member not in self.peer_profiles):
                continue
            if self._profile_keys.get(member) != key or self.peer_profiles.get(member) != profile:
                profiles[member] = {"public_key": key, "value": validate_node_profile(profile)}
        if uids or profiles:
            with self.store.transaction():
                for key, uid in uids.items():
                    self.store.put_if_absent("peer_uids", key, uid)
                    uids[key] = self.store.get_local("peer_uids", key)
                for member, observation in profiles.items():
                    if observation["value"]:
                        self.store.put_local("peer_profiles", member, observation)
                    else:
                        self.store.delete_local("peer_profiles", member)
            if uids or any(
                self._profile_keys.get(member) != observation["public_key"]
                or any(self.peer_profiles.get(member, {}).get(field) != observation["value"].get(field)
                       for field in ("display_name", "owner_name"))
                for member, observation in profiles.items()
            ):
                self.member_names_revision += 1
            self.peer_uids.update(uids)
            for member, observation in profiles.items():
                if observation["value"]:
                    self.peer_profiles[member] = observation["value"]
                    self._profile_keys[member] = observation["public_key"]
                else:
                    self.peer_profiles.pop(member, None)
                    self._profile_keys.pop(member, None)
            if self._heartbeat_directory:
                self._changed_directory_members.update(profiles)
                for key in uids:
                    self._changed_directory_members.update(self._heartbeat_directory.membership.members_by_key.get(key, ()))

    def _accept_directory_entries(self, membership, contents):
        members = membership.view["members"]
        uids = contents.get("member_uids", {})
        profiles = contents.get("member_profiles", {})
        self._remember_peers((m, members[m]["public_key"], uids.get(m), profiles.get(m))
                             for m in contents["presence"] if m != self.node_id and m in members)
        self._authority_presence.update(contents["presence"])

    def _use_directory_view(self, membership):
        previous = self._directory_view
        if previous is membership:
            return
        self._directory_view = membership
        self._directory_digest = None
        if previous is None:
            self._page_digests.clear()
            self._next_directory_page = 0
            self._authority_presence = {}
        else:
            self._page_digests = {i: value for i, value in self._page_digests.items()
                                  if i < membership.page_count and membership.same_page(previous, i)}
            self._authority_presence = {name: status for name, status in self._authority_presence.items()
                                        if membership.same_member(previous, name)}

    async def _receive_directory(self, arbiter, membership, result):
        if self._membership.read() is not membership:
            return
        self._use_directory_view(membership)
        if "presence" in result:
            self._accept_directory_entries(membership, result)
            self._directory_digest = result.get("directory_digest")
            self._page_digests.clear()
            return
        if "directory_pages" not in result:
            return
        announced = result["directory_pages"]
        count = membership.page_count
        if (not isinstance(announced, (list, tuple)) or len(announced) != count
                or not all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in announced)):
            raise ResearchError("invalid_directory", "Directory manifest does not match confirmed membership")

        self._directory_digest = None
        needed = []
        for offset in range(count):
            index = (self._next_directory_page + offset) % count
            if self._page_digests.get(index) != announced[index]:
                needed.append(index)
                if len(needed) == DIRECTORY_PAGES_PER_PROBE:
                    break
        if needed:
            self._next_directory_page = (needed[-1] + 1) % count
            replies = await asyncio.gather(*(self.rpc(arbiter, "directory_page", {
                "view_digest": membership.digest, "page": index}) for index in needed), return_exceptions=True)
            current = self._membership.read()
            if current is not membership:
                if not current.view or not all(current.same_member(membership, name) for name in (arbiter, self.node_id)):
                    return
                self._use_directory_view(current)
            for index, reply in zip(needed, replies):
                if isinstance(reply, ResearchError) and reply.code in {
                    "peer_unreachable", "peer_address_unavailable", "transport_closed"
                }:
                    continue  # Informational data can be retried without revoking confirmed state.
                if isinstance(reply, BaseException):
                    raise reply
                if reply.get("view_digest") != membership.digest:
                    continue
                if current is not membership and not current.same_page(membership, index):
                    continue
                page = reply.get("contents")
                expected = set(membership.page_members(index))
                if (reply.get("page") != index or not isinstance(page, dict)
                        or set(page) != {"presence", "member_profiles", "member_uids"}
                        or any(not isinstance(rows, dict) or rows.keys() != expected for rows in page.values())):
                    raise ResearchError("invalid_directory", "Directory page differs from the confirmed member range")
                if (any(status not in ("online", "syncing", "suspect", "offline") for status in page["presence"].values())
                        or any(not isinstance(profile, dict) for profile in page["member_profiles"].values())
                        or any(uid is not None and (not isinstance(uid, str) or not re.fullmatch("[0-9a-f]{32}", uid))
                               for uid in page["member_uids"].values())):
                    raise ResearchError("invalid_directory", "Invalid observation in member directory")
                # A page can be newer than the manifest. Keep its actual digest so that
                # another change during transfer does not restart the other pages.
                self._accept_directory_entries(current, page)
                self._page_digests[index] = digest(page)
        if self._directory_view is membership and all(self._page_digests.get(i) == h for i, h in enumerate(announced)):
            self._directory_digest = result["directory_digest"]

    def _cancel_outbox(self):
        self._outbox_restart = False
        task = self._outbox_task
        if task is not None and not task.done() and not task.cancelling() and task is not asyncio.current_task():
            task.cancel()

    def _start_outbox(self):
        if self._outbox_task is not None and not self._outbox_task.done():
            if self._outbox_task.cancelling():
                self._outbox_restart = True
            return self._outbox_task
        if not self.committer.has_pending_outbox():
            return None
        self._outbox_restart = False
        task = self._outbox_task = asyncio.create_task(self._replay_outbox())
        task.add_done_callback(self._outbox_done)
        return task

    def _outbox_done(self, task):
        owner = self._outbox_task is task
        restart = owner and self._outbox_restart
        if owner:
            self._outbox_task = None
            self._outbox_restart = False
        if not task.cancelled() and (error := task.exception()) is not None:
            if owner and not self._closed and not task.cancelling():
                self.block(error.code if isinstance(error,ResearchError) else "sync_storage_error")
            logging.getLogger(__name__).error("Outbox replay failed",exc_info=(type(error),error,error.__traceback__))
        if restart and not self._closed and self.state.ready and not self._activation_pending:
            self._start_outbox()

    def _outbox_needs_probe(self):
        return (not self._closed and not self._activation_pending and not asyncio.current_task().cancelling()
                and (self.state.blocked_reason in {"synchronizing","synchronization_required"}
                     or self.state.ready and self._notified_position))

    async def _replay_outbox(self):
        await self.committer.flush_outbox()
        await self._confirm_after_outbox()

    async def _confirm_after_outbox(self):
        if self._outbox_needs_probe():
            # Applying a receipt or receiving a gap can require a fresh signed head.
            # Another heartbeat may already have reconciled it while we waited.
            async with self._probe_lock:
                if self._outbox_needs_probe():
                    await self._probe()

    async def probe(self, *, wait_for_drafts=True, wait_for_outbox=True, limit_replica_retries=False):
        deadline = asyncio.get_running_loop().time() + self._heartbeat_interval
        if self._closed:
            return False
        if self._activation_pending:
            if self._activation_task is not None and not self._activation_task.done():
                return False
            await self._activate_publication()
        async with self._probe_lock:
            if self._closed:
                return False
            ready = await self._probe(limit_replica_retries=limit_replica_retries)
            # A confirmed newer decision overtook the signed heartbeat. Ask once more
            # before waiting for the next scheduled heartbeat in a busy project.
            if ready is None:
                ready = await self._probe(limit_replica_retries=limit_replica_retries)
            replay = self._start_outbox() if ready and self.node_id != self.committer.coordinator() else None
            drafts = ([source.task for source in self._draft_workers.values()] if wait_for_drafts
                      and self.state.blocked_reason == "arbiter_unreachable" else [])
        if ready:
            self._start_route_retry()
        if replay is not None and wait_for_outbox:
            while replay is not None:
                remaining = deadline-asyncio.get_running_loop().time()
                done,_ = await asyncio.wait((replay,),timeout=max(0,remaining))
                if not done:
                    break
                if replay.cancelled():
                    # A gap notice from another task may have cancelled this pass.
                    await self._confirm_after_outbox()
                else:
                    replay.result()
                if not replay.cancelling() or remaining <= 0 or self._outbox_task is replay:
                    break
                replay = self._outbox_task  # A newer signed probe requested a replacement after cleanup.
            return self.state.ready
        if drafts:
            await self._wait_draft_pulls(drafts,deadline)
            return self.state.ready
        return bool(ready)

    async def _observe_probe(self, member, membership, payload, *, verify_lease, lease_heartbeat=False):
        key = membership.view["members"][member]["public_key"]
        contact = self.contacts.get(member)
        if lease_heartbeat and (contact is None or contact.get("public_key") != key):
            return None, "synchronization_required"
        request_order = next(self._heartbeat_requests)
        seen_before = self._seen_at(member, key)
        reason = None
        try:
            if lease_heartbeat:
                result = await self.rpc(member, "status", payload, lease_heartbeat=True)
            else:
                result = await self.rpc(member, "status", payload)
            if (not isinstance(result, dict) or result.get("challenge") != payload["challenge"]
                    or result.get("protocol") != PROTOCOL):
                reason = "protocol_upgrade_required"
        except ResearchError as exc:
            reason = exc.code
        except Exception:
            reason = "protocol_upgrade_required"

        observed = self._clock(), time.time()
        current = self._membership.read()
        if ((lease_heartbeat and current is not membership)
                or current.view.get("members", {}).get(member, {}).get("public_key") != key):
            return None, "synchronization_required"
        # A delayed signed reply can describe the old head or profile. The
        # request order also distinguishes replies received on the same clock tick.
        if self._heartbeat_reply_order.get(member, 0) > request_order:
            return None, "synchronization_required"
        if reason:
            if self.contacts.get(member) is not contact or self._seen_at(member, key) > seen_before:
                return None, "synchronization_required"
            self._unavailable.add(member)
            return None, reason
        if verify_lease and observed[0] - self._seen_at(member, key) >= LEASE_SECONDS:
            if lease_heartbeat:
                # Waiting on an ordered fence here could occupy every renewal worker.
                return None, "lease_expired"
            if not await self.expire_leases([member]):
                return None, "lease_revocation_pending"
            current = self._membership.read()
            if ((lease_heartbeat and current is not membership)
                    or current.view.get("members", {}).get(member, {}).get("public_key") != key):
                return None, "synchronization_required"
            if (self._heartbeat_reply_order.get(member, 0) > request_order
                    or self._seen_at(member, key) > observed[0]):
                return None, "synchronization_required"
        if contact is not None and self.contacts.get(member) is contact:
            self._unavailable.discard(member)
            self._observed_checkpoint_route(member, contact)
        self._remember_peers([(member, key, result.get("node_uid"), result.get("node_profile", {}))])
        remote_view = result.get("view_digest") or digest(result.get("view"))
        same = (result.get("config_activating") is not True and
                result["common_version"] == self.state.common_version and remote_view == current.digest)
        self._record_liveness(member, key, same and result["head"] == self._head_summary(),
                              persist=verify_lease, observed=observed, request_order=request_order)
        return result, None

    async def _probe_replicas(self, membership, payload, *, limit_retries):
        members = (member for member in membership.view["members"] if member != self.node_id)
        if limit_retries and self._unavailable:
            # An established partition must not occupy several waves of timeouts
            # between renewals for reachable replicas.
            names = membership.ordered_members
            offset = bisect_right(names, self._replica_retry_after)
            indexes = chain(range(offset, len(names)), range(offset))
            retries = tuple(islice((names[i] for i in indexes if names[i] != self.node_id
                                    and names[i] in self._unavailable), HEARTBEAT_CONCURRENCY))
            if retries:
                self._replica_retry_after = retries[-1]
            retry_members = set(retries)
            members = chain((m for m in members if m not in self._unavailable and m not in retry_members), retries)

        async def poll(member):
            await self._observe_probe(member, membership, payload, verify_lease=True)
        await _visit_peers(members,poll,HEARTBEAT_CONCURRENCY)

    async def _probe(self, *, limit_replica_retries=False):
        membership = self._membership.read()
        view = membership.view
        if not view:
            raise ResearchError("not_joined", "Node has no confirmed member view")
        if self._closed or self.transport.closed:
            self.block("network_closed")
            return False
        if self._confirmed_exit is not None:
            self.block("planned_departure")
            return False
        if self._pending_departure is not None:
            op = self._pending_departure
            try:
                recovered = await self._recover_departure(op)
            except ResearchError as exc:
                self.block(exc.code)
                return False
            if recovered is not None:
                self._pending_departure = None
                if recovered["status"] == "committed":
                    self.block("planned_departure")
                    return False
            if self.store.operation_receipt(op) is not None:
                self._pending_departure = None
        if view["members"].get(self.node_id, {}).get("public_key") != self.key.public:
            if self.state.blocked_reason != "planned_departure":
                self.block("not_member")
            return False
        arbiter = self.committer.coordinator()
        self._refresh_contacts(membership)
        before_poll = self._head_summary() if self.node_id != arbiter else None
        known = self._directory_digest if self._directory_view is membership else None
        payload = {"challenge": new_id("heartbeat"), "probe": True, "directory_digest": known, "directory_paging": True}
        result, reason = await self._observe_probe(arbiter, membership, payload, verify_lease=False)
        if reason:
            self._authority_presence = {}
            self._directory_view = None
            self._directory_digest = None
            self.block("arbiter_unreachable" if reason in {"peer_unreachable", "peer_address_unavailable"} else reason)
            if self.state.blocked_reason == "arbiter_unreachable":
                self._schedule_draft_pulls(membership)
            return False

        self._cancel_draft_workers()
        if self.node_id == arbiter:
            # Each worker processes a reply as it arrives, before taking another member.
            await self._probe_replicas(membership, payload, limit_retries=limit_replica_retries)
            await self.expire_leases(view["members"])
        else:
            if (result["head"]["position"] > self._head_summary()["position"] or self._needs_receipt_repair
                    or result["common_version"] != self.state.common_version):
                self._cancel_outbox()
                try:
                    await self.synchronize(status=result)
                except ResearchError as exc:
                    if exc.code != "synchronization_required":
                        raise
                    self.block("synchronization_required")
                    return None
            current = self._membership.read()
            if current.view.get("members", {}).get(self.node_id, {}).get("public_key") != self.key.public:
                self.block("not_member")
                return False
            remote_view = result.get("view_digest") or digest(result.get("view"))
            head = self._head_summary()
            matches = self._matches_polled_head(result["head"], before_poll, head)
            if not matches:
                self.block("synchronization_required")
                return None if matches is None else False
            if head["position"] < self._notified_position:
                self.block("synchronization_required")
                return None
            if remote_view != current.digest or result["common_version"] != self.state.common_version:
                self.block("synchronization_required")
                return None if result["head"]["position"] < head["position"] else False
            self._notified_position = 0
        if self._needs_receipt_repair:
            self.block("receipt_mismatch")
            return False
        if not self._mark_ready_after_probe():
            return False
        if self.node_id != arbiter:
            await self._receive_directory(arbiter, current, result)
            latest = self._membership.read()
            if latest is not current and latest.view.get("members", {}).get(self.node_id, {}).get("public_key") != self.key.public:
                self.block("not_member")
            elif self._notified_position:
                self.block("synchronization_required")
                return None
        return self.state.ready

    def _mark_ready_after_probe(self):
        if self._confirmed_exit is not None:
            self.block("planned_departure")
            return False
        if self._closed or self.transport.closed:
            self.block("network_closed")
            return False
        if self._activation_pending:
            self.block("activating_common_configuration")
            return False
        if self._pending_departure is not None:
            record = self.store.operation(self._pending_departure)
            if (not record or record["receipt"] is not None
                    or self._owns_departure(record,self.node_id,self.key.public) and
                    record["command"]["command"]["departure"]["body"]["view_epoch"] != self.membership_snapshot().view["epoch"]):
                self._pending_departure = None
        self.state.ready = True
        self.state.blocked_reason = None
        self._publication_error = None
        self._network_observation = object()
        return True

    def _matches_polled_head(self, remote, before, current):
        """None means a newer snapshot skipped the journal evidence for the earlier poll."""
        if remote == current:
            return True
        position = remote["position"]
        if not before["position"] <= position < current["position"]:
            return False
        if position == before["position"]:
            return remote == before
        # A live decision may have arrived after the arbiter signed its reply.
        decision = self.store.get_local("protocol_decisions", str(position))
        if decision is None:
            return None
        return remote["state_digest"] == decision["state_digest"] and remote["hash"] == self.committer.decision_hash(decision)

    async def expire_leases(self, members):
        """Return whether every due fence was confirmed or had no resources to revoke."""
        now = self._clock()
        entries = self._membership.read().view.get("members", {})
        candidates = {m: entries[m]["public_key"] for m in members if m != self.node_id and m in entries
                      and now - self._seen_at(m, entries[m]["public_key"]) >= LEASE_SECONDS}
        if not candidates:
            return True
        async with self.committer.ordered() as deliveries:
            return await self._expire_locked(candidates, deliveries)

    def _expiring_resources(self, candidates):
        entries = self._membership.read().view.get("members", {})
        now = self._clock()
        expired = {m for m, key in candidates.items() if entries.get(m, {}).get("public_key") == key
                   and now - self._seen_at(m, key) >= LEASE_SECONDS}
        return lease_resources(self.state._control(), expired) if expired else ([], [])

    async def _expire_locked(self, candidates, deliveries):
        ids, instances = self._expiring_resources(candidates)
        if not ids and not instances:
            return True
        active = self.store.get_local("protocol", "active")
        if active:
            if not await self.committer.resolve_active(active, deliveries=deliveries):
                return False
            ids, instances = self._expiring_resources(candidates)
            if not ids and not instances:
                return True
        command = {"kind":"expire_leases","executions":ids,"instances":instances}
        op = new_id("expire")
        envelope = {"kind":"control","command":command,"owner":"shared","operation_id":op,
                    "common_version":self.state.common_version,"intent_hash":digest(command)}
        receipt = await self.committer.coordinate(envelope, op, deliveries=deliveries)
        return receipt["status"] == "committed"

    def _lease_heartbeat_targets(self, attempts):
        membership = self._membership.read()
        members = membership.view.get("members", {})
        if (self.transport.closed or self._waiting_for_address or self._joining
                or self._confirmed_exit is not None or self._pending_departure is not None
                or members.get(self.node_id, {}).get("public_key") != self.key.public
                or self.node_id != self.committer.coordinator(membership.view)):
            attempts.clear()
            return membership, deque()
        with self.store.read_view():
            owners = lease_owners(self.state._control()) & members.keys()
        owners.discard(self.node_id)
        for member in attempts.keys() - owners:
            del attempts[member]
        now = self._clock()
        ordered = []
        for member in owners:
            key = members[member]["public_key"]
            seen = self._seen_at(member, key)
            if LEASE_PROBE_AFTER <= now - seen < LEASE_SECONDS:
                attempted_key, attempted_at = attempts.get(member, (None, 0))
                # Give every due lease a first chance before spending more slots
                # retrying the same unreachable owners.
                ranking = (1, attempted_at) if attempted_key == key and attempted_at > seen else (0, seen)
                ordered.append((ranking, member))
        return membership, deque(member for _, member in sorted(ordered))

    async def _maintain_execution_leases(self):
        """Renew grants while ordinary membership maintenance is waiting on peers."""
        loop = asyncio.get_running_loop()
        scan_at = loop.time() + self._heartbeat_interval
        attempts, active = {}, {}
        pending = deque()
        membership = None
        try:
            while not self._closed:
                for member, task in tuple(active.items()):
                    if task.done():
                        del active[member]
                        if not task.cancelled():
                            try:
                                task.result()
                            except Exception:
                                logging.getLogger(__name__).exception("Could not confirm an execution lease")
                try:
                    if loop.time() >= scan_at:
                        scan_at = loop.time() + self._heartbeat_interval
                        membership, pending = self._lease_heartbeat_targets(attempts)
                    if pending and membership is not self._membership.read():
                        pending.clear()
                except (ResearchError, OSError, sqlite3.OperationalError):
                    pending.clear()
                    logging.getLogger(__name__).exception("Could not read committed execution leases")
                while pending and len(active) < LEASE_HEARTBEAT_SLOTS:
                    member = pending.popleft()
                    if member in active:
                        continue
                    key = membership.view["members"][member]["public_key"]
                    now = self._clock()
                    if not LEASE_PROBE_AFTER <= now - self._seen_at(member, key) < LEASE_SECONDS:
                        continue
                    attempts[member] = (key, now)
                    payload = {"challenge": new_id("heartbeat"), "probe": True, "directory_paging": True}
                    active[member] = asyncio.create_task(self._observe_probe(
                        member, membership, payload, verify_lease=True, lease_heartbeat=True))
                delay = max(0, scan_at - loop.time())
                if active:
                    await asyncio.wait(active.values(), timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(delay)
        finally:
            for task in active.values():
                if not task.done() and not task.cancelling():
                    task.cancel()
            if active:
                await asyncio.gather(*active.values(), return_exceptions=True)

    async def _heartbeat(self):
        try:
            next_probe = self._clock() + self._heartbeat_interval
            while not self._closed:
                await asyncio.sleep(max(0, next_probe - self._clock()))
                next_probe = self._clock() + self._heartbeat_interval
                try:
                    self._prune_bootstrap_peers()
                    self._prune_transfer_cache()
                    self.store.prune_membership_views()
                    if self._waiting_for_address or self.transport.closed:
                        await self._connect()
                        continue
                    await self._activate_publication()
                    await self.committer.recover()
                    if self.node_id == self.committer.coordinator():
                        await self._normalize_token_usage()
                    await self._resume_publication()
                    await self.probe(wait_for_drafts=False,wait_for_outbox=False,limit_replica_retries=True)
                except ResearchError as exc:
                    self.block(exc.code)
                except (OSError, sqlite3.OperationalError):
                    self.block("sync_storage_error")
                    logging.getLogger(__name__).exception("Local I/O failed during sync; will retry")
        except asyncio.CancelledError:
            pass

    def _verified_content_if_present(self, ref):
        # Handle an ordinary cache miss on the checking thread. Its traceback
        # must not retain the waiting coroutine and transfer lock after success.
        try:
            return self.state._content_exists(ref)
        except ResearchError as exc:
            if exc.code != "content_not_ready":
                raise
            return None

    async def _ensure_content(self, ref, fetch, *, needed=None):
        sha, _ = self.state._content_identity(ref)
        lock = self._content_locks.setdefault(sha, asyncio.Lock())
        async with lock:
            existing = await await_owned(asyncio.create_task(asyncio.to_thread(self._verified_content_if_present, ref)))
            if existing is not None:
                return existing
            if needed is not None and not needed():
                return None
            await fetch(self.store.content_dir / sha)
            return await await_owned(asyncio.create_task(asyncio.to_thread(self.state._content_exists, ref)))

    def command_attachment(self, command):
        """Return the file reference and whether the command explicitly supplied it."""
        if command.get("kind") != "state":
            return None
        args = command.get("args")
        if not isinstance(args, dict):
            return None
        action, material = command.get("action"), args.get("material")
        entry = args.get("entry") or args.get("replacement") or {}
        if isinstance(entry, dict) and entry.get("content_ref"):
            if (action == "replace" or action == "propose" and "id" in args) and command.get("owner") == "shared":
                record_id = args.get("id")
                if not isinstance(material,str) or not isinstance(record_id,str):
                    return None
                if not self.store.attachment_edit_target(material,record_id,command.get("expected_revision"),
                                                         action,args.get("expected_revision")):
                    return None  # The ordered evaluator will issue the original conflict or visibility result.
            return entry["content_ref"], True
        if command.get("owner") != "shared":
            return None
        if action == "replace" and "patch" in args:
            record_state = "active"
        elif action == "set_status" and isinstance(material,str):
            schema = self.config.states.get(material, {})
            if not schema.get("proposal") or args.get("status") != schema.get("initial_status"):
                return None
            record_state = "proposal"
        else:
            return None
        ref = self.store.shared_attachment(material, args.get("id"), command.get("expected_revision"), record_state)
        return (ref, False) if ref else None

    async def _restore_shared_attachment(self, source, ref, destination, *, alternatives_only=False,
                                         grant=None, ticket=None, check_reference=None):
        sha = ref["sha256"]
        arbiter = self.committer.coordinator()
        if self.mode == "centralized" and self.node_id != arbiter:
            source = arbiter
        members = self.membership_snapshot().view["members"]
        keys = {}
        if not alternatives_only and source != self.node_id and source in members:
            keys[source] = members[source]["public_key"]
        optional = []

        async def alternatives():
            optional.extend(await self._replica_routes(source,self.node_id,sha,arbiter_repair=self.node_id==arbiter,
                                                       after=self.store.attachment_repair_after(sha)))
            keys.update((member,contact["public_key"]) for member,contact in optional)
            choices = [member for member,_ in optional]
            if arbiter not in (self.node_id,source) and arbiter not in choices:
                authority = self.membership_snapshot().view["members"].get(arbiter)
                if authority is not None:
                    keys[arbiter] = authority["public_key"]
                    choices.append(arbiter)
            return choices

        def check():
            if self._closed:
                raise ResearchError("network_closed","Node closed during attachment repair")
            current = self.membership_snapshot().view.get("members",{})
            if check_reference is not None:
                check_reference()
            if grant is not None and grant.refusal is not None:
                raise grant.refusal
            if grant is not None and self.mode != "decentralized":
                raise ResearchError("source_restricted","Replica file grants require decentralized mode")
            if not (grant is not None and self._joining) and current.get(self.node_id,{}).get("public_key") != self.key.public:
                raise ResearchError("not_member","Attachment reader no longer belongs to the project")
            return current

        async def read(member, request):
            current = check().get(member)
            if (not current or current["public_key"] != keys[member]
                    or self.mode=="centralized" and arbiter not in (self.node_id,member)):
                raise ResearchError("source_restricted","Attachment source is no longer eligible")
            contact = self.contacts.get(member)
            if grant is not None:
                if not contact or contact["public_key"] != keys[member]:
                    contact = current["contact"]
                try:
                    reply = await self._checkpoint_granted_request(member,contact,"content_chunk",request,grant=grant)
                except ResearchError as exc:
                    if exc.code == "not_member" and grant.ticket is not None:
                        # The issuer granted this reader access but this source
                        # declined. A different confirmed member may serve it.
                        raise ResearchError("source_restricted","Replica declined the current file grant") from exc
                    raise
            elif member == source and contact and contact["public_key"] == keys[member]:
                reply = await self.rpc(member,"content_chunk",request)
            else:
                if not contact or contact["public_key"] != keys[member]:
                    contact = current["contact"]
                reply = await self.rpc_contact(member,contact,"content_chunk",request)
            if check().get(member,{}).get("public_key") != keys[member]:
                raise ResearchError("source_restricted","Attachment source changed during its reply")
            return self._chunk_bytes(reply,request)

        can_repair = self.mode == "decentralized" or self.node_id == arbiter
        reader = InheritedFileReader(keys,read,self._heartbeat_interval,alternatives if can_repair else None,
                                     authorized=(lambda: grant.ticket is not None) if grant is not None else None)
        download = partial(self._download,source,"content_chunk",ref,destination=destination,check=check,ticket=ticket)
        try:
            return await reader.restore(download)
        except ResearchError as exc:
            if exc.code == "content_not_ready" and optional:
                self.store.record_attachment_repair(sha,optional[-1][0])
            raise

    async def _recover_published_content(self, sender, public, ref, *, serve_here=False):
        if self.node_id != self.committer.coordinator():
            raise ResearchError("source_restricted","Only the arbiter can authorize attachment recovery")
        sha,size = self.state._content_identity(ref)
        if size > MAX_CHECKPOINT:
            raise ResearchError("invalid_content","Attachment size exceeds the transfer range")

        def check_reference():
            if self._closed:
                raise ResearchError("network_closed","Node closed during attachment recovery")
            if not self.store.shared_content_matches(sha,size):
                raise ResearchError("content_not_shared","The exact file is no longer referenced by shared state")

        check_reference()
        if self.mode == "decentralized" and not serve_here:
            return {"transfer_ticket":self._transfer_ticket("content_read/1",sender,public,sha)}
        task = self._serving_repairs.get(sha)
        if task is None or task.done():
            # Even older donors enforce shared-only reads on a ticketed request.
            ticket = self._transfer_ticket("content_read/1",self.node_id,self.key.public,sha)
            async def fetch(destination):
                async with self._file_repair_slots:
                    check_reference()
                    await self._restore_shared_attachment(sender,ref,destination,alternatives_only=True,
                                                          ticket=ticket,check_reference=check_reference)
            task = self._serving_repairs[sha] = asyncio.create_task(self._ensure_content(ref,fetch))
            def finished(worker):
                if self._serving_repairs.get(sha) is worker:
                    del self._serving_repairs[sha]
                if not worker.cancelled():
                    worker.exception()
            task.add_done_callback(finished)
        try:
            await asyncio.shield(task)
        except ResearchError:
            check_reference()  # A revision can retire the file while the donor is replying.
            raise
        check_reference()
        self._authorize_peer(sender,public,"recover_content",ref)
        self._clear_attachment_repair(sha)
        return {"at_arbiter":True}

    def _clear_attachment_repair(self, sha):
        if self.store.attachment_repair_after(sha) is not None:
            self.store.record_attachment_repair(sha,None)

    async def _fetch_certified_attachment(self, source, ref, destination, *, check=None, journal=True):
        arbiter = self.committer.coordinator()
        if self.node_id != arbiter:
            if self.mode == "decentralized" and source not in (self.node_id,arbiter):
                # A relay can deliver a valid decision before applying it locally.
                # Its file refusal says nothing about the arbiter's current records.
                try:
                    return await self._download(source,"content_chunk",ref,destination=destination,check=check)
                except ResearchError as exc:
                    if exc.code not in RETRYABLE_FILE_ERRORS:
                        raise
            source = arbiter
        try:
            return await self._download(source,"content_chunk",ref,destination=destination,check=check)
        except ResearchError as original:
            if original.code not in {"content_not_ready","invalid_chunk","checkpoint_checksum"}:
                raise
            if self._closed or self.node_id == arbiter:
                raise  # The local caller already owns this file's preparation lock.
            if check is not None:
                check()
            request = {"sha256":ref["sha256"],"size":ref["size"]}
            primary_error = original
            try:
                recovery = await self.rpc(arbiter,"recover_content",request)
            except ResearchError as exc:
                if exc.code == "content_not_ready" and original.code in {"invalid_chunk","checkpoint_checksum"}:
                    raise original from exc
                if exc.code != "unknown_message" and not (self._joining and exc.code == "not_member"):
                    raise
                if journal and self.mode == "decentralized":
                    # The preceding protocol can distribute current checkpoint
                    # files from replicas, including to an authenticated joiner.
                    raise ResearchError("journal_attachment_checkpoint","Use the current signed checkpoint to find the file") from exc
                raise original
        if check is not None:
            check()
        if not isinstance(recovery,dict):
            raise ResearchError("invalid_transfer","Invalid attachment recovery response")
        if recovery.get("at_arbiter") is True:
            return await self._download(arbiter,"content_chunk",ref,destination=destination,check=check)

        def verified_ticket(reply):
            if not isinstance(reply,dict):
                raise ResearchError("invalid_transfer","Invalid attachment recovery response")
            if reply.get("at_arbiter") is True:
                raise ResearchError("source_restricted","The arbiter now serves this file directly")
            ticket = reply.get("transfer_ticket")
            # Check the issuer and binding here. The serving endpoint checks
            # expiry; renewal uses elapsed time on the reader.
            self._bound_transfer_ticket(self.node_id,self.key.public,{**request,"transfer_ticket":ticket},"content_read/1")
            return ticket
        async def renew():
            return verified_ticket(await self.rpc(arbiter,"recover_content",request))
        grant = _CheckpointGrant(verified_ticket(recovery),self._clock()+CHECKPOINT_TTL/2,renew,may_retry=True)
        try:
            await self._restore_shared_attachment(arbiter,ref,destination,alternatives_only=True,grant=grant,check_reference=check)
        except ResearchError as exc:
            if exc.code not in {"content_not_ready","source_restricted"}:
                raise
            # A current grant can outlive a proposal revision or a mode switch.
            # The issuer can distinguish a retired file from missing donor bytes.
            response = await self.rpc(arbiter,"recover_content",request)
            if response.get("at_arbiter") is not True:
                if primary_error.code in {"invalid_chunk","checkpoint_checksum"}:
                    raise primary_error from exc
                raise
            await self._download(arbiter,"content_chunk",ref,destination=destination,check=check)
        self._clear_attachment_repair(ref["sha256"])

    def _needs_inherited_file(self, command):
        # A missing blob must not mask an ordinary rejection (stale edit, field
        # restriction, etc.). The signed vote still evaluates the real command.
        try:
            self.state.evaluate(command)
        except ResearchError as exc:
            return exc.code == "content_not_ready"
        return False

    async def prepare_contents(self, command, *, source=None, grant_access=True, attachment=None, certified=False, check=None):
        attachment = attachment or self.command_attachment(command)
        if not attachment:
            return
        ref, supplied = attachment
        p = command["principal"]
        source = source or p["node_id"]
        if not supplied:
            path = await self._ensure_content(ref, lambda destination: self._restore_shared_attachment(source, ref, destination),
                                              needed=None if certified else lambda: self._needs_inherited_file(command))
            if path is not None:
                self._clear_attachment_repair(ref["sha256"])
            return  # The original record retains its normal visibility; nothing new was uploaded.
        actor = {"kind": p["kind"], "id": p.get("instance_id") or p.get("subject_id") or p["node_id"]}
        fetch = (partial(self._fetch_certified_attachment,source,ref) if certified else
                 lambda destination: self._download(source,"content_chunk",ref,destination=destination,check=check))
        await self._ensure_content(ref,fetch)
        if grant_access:
            self.store.grant_content_access(ref["sha256"], actor)
        return {"sha": ref["sha256"], "actor": actor}

    async def close(self):
        if self._close_task is None:
            self._closed = True
            self.block("network_closed")
            self._close_task = asyncio.create_task(self._finish_close())
        await await_owned(self._close_task)

    async def _stop_transport(self):
        self._checkpoint_stopped = True
        self._cancel_draft_workers()
        self._cancel_outbox()
        pending = [source.task for source in self._draft_workers.values()]
        if self._lease_heartbeat_task is not None:
            self._lease_heartbeat_task.cancel()
            pending.append(self._lease_heartbeat_task)
        if self._route_retry_task is not None:
            self._route_retry_task.cancel()
            pending.append(self._route_retry_task)
        for repair in self._serving_repairs.values():
            repair.cancel()
            pending.append(repair)
        pending.extend(self.committer.cancel_attachment_stages())
        if self._outbox_task is not None:
            pending.append(self._outbox_task)
        try:
            await self.transport.close()
        finally:
            if pending:
                await await_owned(asyncio.gather(*pending,return_exceptions=True))
            activation = self._activation_task
            if activation is not None:
                activation.cancel()
                await asyncio.gather(activation, return_exceptions=True)
            # A disconnected request may leave a shared checkpoint export running.
            route_builds = [task for _,task,_ in self._route_index_jobs.values()]
            for builder in (self._checkpoint_build,self._inline_build,self._checkpoint_backfill,self._journal_backfill,*route_builds):
                if builder is not None:
                    await asyncio.gather(builder,return_exceptions=True)
            # In-process callers may outlive transport shutdown. Drain their
            # private build trees before closing SQLite or releasing the node identity.
            async with self._publication_build_lock:
                pass
            async with self._publication_submission_lock:
                pass
            await self._candidates.drain()

    async def _finish_close(self):
        try:
            if self._heartbeat_task:
                self._heartbeat_task.cancel()
                await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            if self._cache_sweep is not None:
                sweep = self._cache_sweep
                sweep.cancel()
                await asyncio.gather(sweep,return_exceptions=True)
                self._cache_sweep = None
            await self._stop_transport()
            self._route_indexes.clear()
            self._staged_configs.clear()
            self._publication_local_choices.clear()
            self._staged_receipts.clear()
            self._release_process_lock()
        except BaseException:
            self._close_task = None
            raise


def start_network(config, store, state):
    if config.project.get("participation", "standalone") not in (
        "network",
        "distributed",
    ):
        raise ResearchError(
            "not_network_project",
            "Explicit standalone projects do not start a network transport",
        )
    return NetworkNode(config, store, state)
