"""Ordered shared commits certified by the project's fixed arbitration identity."""

from __future__ import annotations
import asyncio
import copy
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from cordate.errors import ResearchError
from cordate.util import await_owned, digest, file_stamp
from cordate.state.membership import certifying_view
from cordate.state.store import SHARED_WRITE_BATCH
from cordate.state.triggers import TRIGGER_PAGE_COMMAND
from .security import verify


# All peers must agree on the shared rows covered by token admissions.
PROTOCOL = "cordate-arbitrated/5"
DRAFT_RETRY_SECONDS = 30
OUTBOX_PAGE = 32
_RESTAGE_ATTACHMENT = object()
OUTBOX_LANE = """FROM local INDEXED BY network_outbox_retry_order WHERE namespace='network_outbox'
    AND (json_extract(value,'$.last_deferred_code') IS NOT NULL)=?"""


@dataclass
class _DraftRetry:
    until: float
    version: str
    attachment: str | None
    author: str | None
    observed: tuple | str | None


@dataclass(eq=False)
class _AttachmentStage:
    work: asyncio.Task
    command: dict
    retired: bool = False

    def retire(self):
        self.retired = True
        if not self.work.done() and not self.work.cancelling():
            self.work.cancel()


@dataclass(frozen=True)
class _CheckedDecision:
    body: dict
    view: dict | None
    votes: list
    receipt: dict | None = None
    candidate_hash: str | None = None
    local_vote: dict | None = None


def state_digest(store):
    return store.shared_digest()


class NetworkCommitter:
    def __init__(self, node):
        self.node = node
        self.state = node.state
        self.store = node.store
        self.lock = asyncio.Lock()
        self._outbox_after = 0
        self._outbox_until = 0
        self._prefer_deferred = False
        self._draft_retries = OrderedDict()
        self._publication_observation = object()
        self._submitting = {}
        self._attachment_stages = {}

    @asynccontextmanager
    async def ordered(self):
        deliveries = []
        failure = None
        async with self.lock:
            try:
                yield deliveries
            except ResearchError as exc:
                # An earlier recovery or lease revocation may already be committed.
                failure = exc
        # Each entry is already applied and recoverable from the signed journal.
        # Wait for its pushes without holding up the next ordered operation.
        for decision, view, submitter in deliveries:
            await self.node.replicate(decision, view, submitter=submitter)
        if failure is not None:
            raise failure

    def view(self):
        view = self.store.get_shared("network_view")
        if not view:
            raise ResearchError("not_joined", "Node has no confirmed member view")
        return view

    async def trigger_page_view(self):
        membership = self._membership()
        coordinator = self.coordinator(membership.view)
        if coordinator == self.node.node_id:
            return membership.digest  # The coordinator probes all peers before ordering each page.
        version = self.state.common_version
        if await self.node._probe_trigger_page_support(coordinator, membership, version):
            return membership.digest
        # A legacy coordinator cannot perform the current negotiations for us.
        view, _, supported = await self.node.confirm_trigger_page_view()
        return view if supported else None

    def _membership(self):
        membership = self.node.membership_snapshot()
        if not membership.view:
            raise ResearchError("not_joined", "Node has no confirmed member view")
        return membership

    def head(self):
        return self.store.get_shared(
            "protocol_head", {"position": 0, "hash": "genesis"}
        )

    def coordinator(self, view=None):
        # The initial node owns the genesis signing key. This networking duty is
        # independent of scientific placement (the project master may be None).
        genesis = self.store.get_shared("network_genesis")
        return genesis["body"]["initial_node_id"] if genesis else self.node.network_config["initial_node_id"]

    def _author_body(self, command):
        return {"type": "research-append/1", "project_id": self.node.project_id,
                "node_id": command["principal"]["node_id"],
                "command_hash": digest({k: v for k, v in command.items() if k != "author_proof"})}

    def sign_append(self, command):
        return self.node.key.envelope(self._author_body(command))

    def _accepts_offline_material(self, material):
        return isinstance(material,str) and self.state.config.states.get(material,{}).get("offline_append",False)

    def _attachment_config_allows(self, command):
        if not self.state.accepts_command_version(command):
            return False
        if command.get("kind") != "state" or "author_proof" not in command:
            return True
        args = command.get("args")
        return isinstance(args,dict) and self._accepts_offline_material(args.get("material"))

    def verify_append(self, command):
        args, principal = command.get("args"), command.get("principal")
        if (not isinstance(args,dict) or not isinstance(args.get("material"),str) or not isinstance(principal,dict)
                or not isinstance(principal.get("node_id"),str) or command.get("kind") != "state" or command.get("owner") != "shared"):
            raise ResearchError("invalid_author_proof", "Only shared state appends may be relayed")
        member = self._membership().view["members"].get(principal["node_id"])
        append = command.get("action") == "append" or (command.get("action") == "propose" and "id" not in args)
        if (not append or not member or
            not self._accepts_offline_material(args["material"]) or
            verify(command.get("author_proof"), member["public_key"]) != self._author_body(command)):
            raise ResearchError("invalid_author_proof", "Research append must bind the author, material and original record")
        return member["public_key"]

    def save_authored_append(self, command, *, content_access=None):
        with self.store.transaction():
            operation_id = command["operation_id"]
            receipt = self.store.register_operation(operation_id, command)
            if receipt:
                return
            if self.store.db.execute("SELECT 1 FROM local WHERE namespace='network_outbox' AND key=?", (operation_id,)).fetchone():
                # The original command is already queued. Its current eligibility
                # is decided on submission, shared by foreground and replay callers.
                return
            self.verify_append(command)
            if content_access:
                self.store.grant_content_access(**content_access)
            effects = self.state.evaluate(command)
            material, _, record = effects["records"][0]
            self.store.put_if_absent("network_outbox", operation_id, {
                "type": "append", "material": material, "record": record,
            })

    def _draft_observation(self, attachment, author):
        if attachment is None:
            member = self.node.membership_snapshot().view.get("members",{}).get(author)
            return member["public_key"] if member else None
        try:
            return file_stamp((self.store.content_dir/attachment).stat())
        except OSError:
            return None

    def _deferred_draft(self, operation_id):
        return {"deferred_draft":operation_id,"deferred_common_version":self.state.common_version}

    def _defer_draft(self, command, code, authority_version, observation):
        op = command["operation_id"]
        self.store.note_deferred_draft(op,code)
        self._draft_retries.pop(op,None)
        if observation is not self._publication_observation:
            return  # A late reply still explains the attempt, but no longer delays another one.
        attachment = None
        author = command["principal"]["node_id"]
        if code in {"content_not_ready","content_not_shared"}:
            ref = command["args"]["entry"].get("content_ref")
            if not ref:
                return
            attachment,_ = self.state._content_identity(ref)
            author = None
        version = authority_version if isinstance(authority_version,str) else self.state.common_version
        self._draft_retries[op] = _DraftRetry(self.node._clock()+DRAFT_RETRY_SECONDS,version,
                                             attachment,author,self._draft_observation(attachment,author))
        if len(self._draft_retries)>4096:
            self._draft_retries.popitem(last=False)  # Eviction makes an earlier retry eligible.

    def _waiting_for_draft(self, op, observations):
        hint = self._draft_retries.get(op)
        if hint is None:
            return False
        if self.node._clock()<hint.until and self.state.common_version==hint.version:
            key = (hint.attachment,hint.author)
            if key not in observations:
                observations[key] = self._draft_observation(*key)
            if observations[key]==hint.observed:
                return True
        self._draft_retries.pop(op,None)
        return False

    def has_pending_outbox(self):
        if self.store.db.execute("SELECT 1 FROM local WHERE namespace='network_outbox' LIMIT 1").fetchone():
            return True
        self._draft_retries.clear()
        self._outbox_after = self._outbox_until = 0
        return False

    async def flush_outbox(self):
        # The deferred cursor has a fixed insertion boundary. Ready work keeps FIFO order.
        now = self.node._clock()
        while self._draft_retries and next(iter(self._draft_retries.values())).until <= now:
            self._draft_retries.popitem(last=False)
        if not self._outbox_until:
            self._outbox_until = self.store.db.execute(
                "SELECT MAX(rowid) FROM local INDEXED BY network_outbox_order WHERE namespace='network_outbox'"
            ).fetchone()[0] or 0
            if not self._outbox_until:
                self._draft_retries.clear()
                return
        ready = deque(self.store.db.execute("SELECT rowid,key "+OUTBOX_LANE+" ORDER BY rowid LIMIT ?",(0,OUTBOX_PAGE)))
        deferred = deque()
        if self._outbox_until:
            deferred.extend(self.store.db.execute("SELECT rowid,key "+OUTBOX_LANE+
                " AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",(1,self._outbox_after,self._outbox_until,OUTBOX_PAGE)))
        deferred_count = len(deferred)
        deadline = now + self.node._heartbeat_interval
        observations = {}
        for _ in range(OUTBOX_PAGE):
            if (not self.state.ready or self.node._closed or asyncio.current_task().cancelling() or self.node._activation_pending
                    or self.node._notified_position or not ready and not deferred):
                break
            take_deferred = bool(deferred) and (self._prefer_deferred or not ready)
            rowid, operation_id = (deferred if take_deferred else ready).popleft()
            if not (take_deferred and self._waiting_for_draft(operation_id,observations)):
                op = self.store.operation(operation_id)
                if op is None:
                    raise ResearchError("invalid_operation", "Missing original command for a queued operation")
                if op["receipt"]:
                    self.store.delete_local("network_outbox", operation_id)
                else:
                    self._prefer_deferred = take_deferred
                    receipt = await self._submit_saved(op["command"], operation_id, self.coordinator())
                    if receipt["status"] not in {"committed", "rejected"} and not receipt.get("draft_deferred"):
                        return  # A global or ambiguous failure retries this group's same position.
            if take_deferred:
                self._outbox_after = rowid
            self._prefer_deferred = not take_deferred
            if self.node._clock() >= deadline:
                break
        if not deferred and (deferred_count<OUTBOX_PAGE or self._outbox_after==self._outbox_until):
            self._outbox_after = self._outbox_until = 0

    async def submit(self, command, operation_id):
        previous = self.store.operation_receipt(operation_id)
        if previous:
            self.store.register_operation(operation_id, command)
            return previous
        if command.get("owner") != "shared":
            raise ResearchError(
                "private_not_replicated",
                "Private operations cannot enter the network commit channel",
            )
        self.store.register_operation(operation_id, command)
        coordinator = self.coordinator()
        locally_saved = False
        if coordinator != self.node.node_id:
            draft = "author_proof" in command
            account = command.get("command", {}).get("kind") in {"end_execution", "settle"}
            if draft:
                try:
                    self.save_authored_append(command)
                    locally_saved = True
                except ResearchError:
                    # The normal commit channel also returns authoritative rejection receipts.
                    pass
            elif account:
                self.store.put_if_absent("network_outbox", operation_id, {"type": "accounting"})
                locally_saved = True
        if locally_saved:
            return await self._submit_saved(command,operation_id,coordinator)
        return await self._submit_registered(command, operation_id, coordinator, locally_saved=False)

    async def _submit_saved(self, command, operation_id, coordinator):
        # Callers registered the same command digest before reaching this point.
        # A queue pass may overlap the foreground call that first saved this operation.
        pending = self._submitting.get(operation_id)
        if pending is not None:
            result = await asyncio.shield(pending)
            return copy.deepcopy(result)
        pending = self._submitting[operation_id] = asyncio.get_running_loop().create_future()
        try:
            result = await self._submit_registered(command,operation_id,coordinator,locally_saved=True)
            # The owner may edit its receipt before the waiting callers resume.
            pending.set_result(copy.deepcopy(result))
            return result
        except asyncio.CancelledError:
            try:
                receipt = self.store.operation_receipt(operation_id)
            except Exception as exc:
                pending.set_exception(exc)
                pending.exception()
            else:
                pending.set_result(receipt or {"status":"saved_locally","operation_id":operation_id,
                                              "record_id":command.get("record_id")})
            raise
        except BaseException as exc:
            pending.set_exception(exc)
            pending.exception()  # The owner also propagates the error when nobody is waiting.
            raise
        finally:
            del self._submitting[operation_id]

    async def _submit_registered(self, command, operation_id, coordinator, *, locally_saved):
        observation = self.node._network_observation
        publication = self._publication_observation
        try:
            if coordinator == self.node.node_id:
                if command.get("kind") == "state":
                    return await self.submit_state(command,operation_id)
                page_view = (await self.node.confirm_trigger_page_view()
                             if command.get("command", {}).get("kind") == TRIGGER_PAGE_COMMAND else None)
                async with self.ordered() as deliveries:
                    return await self.coordinate(command, operation_id, deliveries=deliveries, page_view=page_view)
            payload = {"command": command, "operation_id": operation_id}
            control = command.get("command", {})
            if control.get("kind") == "network_membership" and control.get("departure"):
                payload["departure_head"] = self.node._head_summary()
            try:
                receipt = await self.node.rpc(coordinator, "submit", payload)
            except ResearchError as exc:
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError
                details = exc.details
                if (locally_saved and "author_proof" in command and isinstance(details, dict)
                        and exc.code in {"invalid_author_proof", "invalid_signature", "content_not_ready", "content_not_shared"}
                        and details.get("deferred_draft") == operation_id):
                    confirmed = self.store.operation_receipt(operation_id)
                    if confirmed:
                        return confirmed
                    self._defer_draft(command,exc.code,details.get("deferred_common_version"),publication)
                    return {
                        "status":"saved_locally", "operation_id":operation_id, "record_id":command.get("record_id"),
                        "draft_deferred":True, "error":exc.to_dict(),
                    }
                raise
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            local = self.store.operation_receipt(operation_id)
            if local is not None:
                self._draft_retries.pop(operation_id,None)
                return local
            if receipt.get("status") in ("committed", "rejected"):
                # A remote receipt is insufficient: caller must apply its certificate first.
                if not self.node._closed:
                    if receipt["status"] == "committed" and control.get("departure"):
                        # Once the endpoint has left it can still retrieve this
                        # certificate, but cannot perform ordinary state catch-up.
                        local = await self.node._recover_departure(operation_id)
                    else:
                        await self.node.synchronize(operation_id=operation_id)
                        local = self.store.operation_receipt(operation_id)
                if local:
                    self._draft_retries.pop(operation_id,None)
                    return local  # Journal and checkpoint application retire the outbox atomically.
            return {
                "status": "unknown",
                "operation_id": operation_id,
                "error": {
                    "code": "awaiting_local_application",
                    "message": "Confirmed result has not yet been applied locally",
                },
            }
        except ResearchError as exc:
            self._draft_retries.pop(operation_id,None)
            if (command.get("command", {}).get("kind") == TRIGGER_PAGE_COMMAND
                    and exc.code in {"trigger_pages_unavailable", "trigger_pages_unconfirmed", "trigger_page_view_changed"}):
                if exc.code == "trigger_pages_unavailable" and coordinator != self.node.node_id:
                    view = command["command"].get("view")
                    version = command.get("common_version")
                    if view != self.node.membership_snapshot().digest or version != self.state.common_version:
                        exc = ResearchError("trigger_page_view_changed", "Refresh the confirmed member view before trigger catch-up")
                    elif exc.details != {"legacy_view":view,"common_version":version}:
                        # Previous paged arbiters sent this error for outages as
                        # well. Only a current signed legacy reply can justify fallback.
                        try:
                            _, _, supported = await self.node.confirm_trigger_page_view()
                            if supported:
                                exc = ResearchError("trigger_pages_unconfirmed", "No current member reported legacy trigger support")
                        except ResearchError as verification:
                            exc = verification
                return {"status": "unknown", "operation_id": operation_id, "error": exc.to_dict()}
            ambiguous = exc.code in {"peer_unreachable","peer_address_unavailable","transport_closed","awaiting_local_application"}
            if ambiguous:
                confirmed = self.store.operation_receipt(operation_id)
                if confirmed is not None:
                    return confirmed
            if (exc.code == "content_not_ready" and isinstance(exc.details, dict)
                    and exc.details.get("pending_attachment") == operation_id):
                return self.store.operation_receipt(operation_id) or {
                    "status":"unknown", "operation_id":operation_id, "error":exc.to_dict()}
            if not ambiguous or self.node._network_observation is observation:
                self.node.block("arbiter_unreachable" if exc.code in {"peer_unreachable","peer_address_unavailable"} else exc.code)
            if locally_saved and ambiguous:
                return {"status": "saved_locally", "operation_id": operation_id, "record_id": command.get("record_id")}
            return {
                "status": "unknown",
                "operation_id": operation_id,
                "error": exc.to_dict(),
            }

    async def stage_remote_contents(self, command, operation_id, sender):
        if command.get("owner") != "shared" or command.get("operation_id") != operation_id:
            raise ResearchError("invalid_operation", "Network commands must bind a shared operation ID")
        relay_author_key = None
        if sender is not None and command.get("principal", {}).get("node_id") != sender:
            try:
                relay_author_key = self.verify_append(command)
            except ResearchError as exc:
                if exc.code not in {"invalid_author_proof", "invalid_signature"}:
                    raise
                with self.store.read_view():
                    if self.store.operation_receipt(operation_id) is not None:
                        # Bind the existing decision to the exact original command.
                        self.store.register_operation(operation_id,command)
                        return True,None
                raise ResearchError(exc.code, exc.message, self._deferred_draft(operation_id)) from exc
        prepared = self._attachment_config_allows(command)
        if prepared:
            attachment = self.node.command_attachment(command)
            if attachment and not self.store.register_operation(operation_id,command):
                prepared = await self._stage_attachment(command,attachment,source=sender)
        return prepared,relay_author_key

    async def submit_state(self, command, operation_id, *, origin=None):
        sender = origin[0] if origin is not None else None
        while True:
            if self.node._closed:
                raise ResearchError("network_closed","Node closed before ordering the state operation")
            prepared,relay_author_key = await self.stage_remote_contents(command,operation_id,sender)
            async with self.ordered() as deliveries:
                if self.node._closed:
                    raise ResearchError("network_closed","Node closed before ordering the state operation")
                receipt = await self.coordinate(command,operation_id,deliveries=deliveries,origin=origin,
                                                relay_author_key=relay_author_key,file_prepared=prepared)
            if receipt is not _RESTAGE_ATTACHMENT:
                return receipt

    async def _stage_attachment(self, command, attachment, *, source=None):
        """Retire pre-order file work when its revision or configuration no longer applies."""
        args = command["args"]
        revision = command.get("expected_revision")
        material, record = args.get("material"), args.get("id")
        if self.node._closed:
            raise ResearchError("network_closed","Node closed during attachment preparation")
        key = (material,record) if type(revision) is int and isinstance(material,str) and isinstance(record,str) else None
        work = asyncio.create_task(self._prepare_submission_contents(command,source=source,attachment=attachment))
        stage = _AttachmentStage(work,command)
        stages = self._attachment_stages.setdefault(key,set())
        stages.add(stage)
        try:
            prepared = await asyncio.shield(work)
        except (asyncio.CancelledError,ResearchError):
            if asyncio.current_task().cancelling():
                raise
            if self.node._closed:
                raise ResearchError("network_closed","Node closed during attachment preparation")
            if not stage.retired:
                if self.store.db.in_transaction:
                    raise
                if self._attachment_config_allows(command) and (key is None or self.store.record_revision(*key,"shared") == revision):
                    raise
            # A commit overtook the I/O. Normal ordering now decides the original command.
            prepared = False
        finally:
            try:
                if not work.done():
                    if not work.cancelling():
                        work.cancel()
                    await await_owned(asyncio.gather(work,return_exceptions=True))
                elif not work.cancelled():
                    work.exception()
            finally:
                stages.remove(stage)
                if not stages:
                    self._attachment_stages.pop(key)
        if self.node._closed:
            raise ResearchError("network_closed","Node closed during attachment preparation")
        return prepared and not stage.retired

    def _notice_attachment_revision(self, command):
        if not self._attachment_stages or command.get("kind") != "state":
            return
        args = command["args"]
        key = (args.get("material"),args.get("id"))
        self._retire_stale_stages(key)

    def _retire_stale_stages(self, key):
        stages = self._attachment_stages.get(key)
        if not stages or self.node._closed:
            return
        if self.store.db.in_transaction:
            # An enclosing batch may still roll this decision back. Only evaluate
            # the final row once the owning transaction has settled.
            self.store.when_transaction_ends(asyncio.get_running_loop().call_soon_threadsafe,self._retire_stale_stages,key)
            return
        actual = self.store.record_revision(*key,"shared")
        for stage in stages:
            if actual != stage.command["expected_revision"]:
                stage.retire()

    def notice_attachment_configuration(self):
        if self.node._closed:
            return
        if self.store.db.in_transaction:
            self.store.when_transaction_ends(asyncio.get_running_loop().call_soon_threadsafe,self.notice_attachment_configuration)
            return
        publication = self.store.get_shared("config_publication",{})
        if publication.get("common_version") != self.state.common_version:
            return  # A surrounding batch did not confirm this publication.
        self._publication_observation = object()
        self._draft_retries.clear()
        for stages in self._attachment_stages.values():
            for stage in stages:
                if not self._attachment_config_allows(stage.command):
                    stage.retire()

    def cancel_attachment_stages(self):
        tasks = [stage.work for stages in self._attachment_stages.values() for stage in stages]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        return tasks

    async def _prepare_submission_contents(self, command, *, source=None, attachment=None):
        if command.get("kind") != "state" or not self._attachment_config_allows(command):
            return False
        try:
            await self.node.prepare_contents(command,source=source,attachment=attachment,grant_access=False)
            return True
        except ResearchError as exc:
            if exc.code == "content_not_ready" and "author_proof" not in command:
                # This request has not occupied a journal position. Its unavailable
                # attachment should not stop unrelated work while the author retries.
                raise ResearchError(exc.code, exc.message, {"pending_attachment":command["operation_id"]}) from exc
            if "author_proof" not in command or exc.code not in {"content_not_ready", "content_not_shared"}:
                raise
            # Annotate only a dependency of this draft before an active candidate
            # is recorded. Certificate and journal failures retain their usual scope.
            raise ResearchError(exc.code, exc.message, self._deferred_draft(command["operation_id"])) from exc

    async def coordinate(self, command, operation_id, *, deliveries, origin=None, relay_author_key=None, file_prepared=True,
                         page_view=None):
        """Caller holds the coordinator lock, including membership admission."""
        if self.coordinator() != self.node.node_id:
            raise ResearchError(
                "not_coordinator", "Current coordinator must serialize this operation"
            )
        if (
            command.get("owner") != "shared"
            or command.get("operation_id") != operation_id
        ):
            raise ResearchError(
                "invalid_operation", "Network commands must bind a shared operation ID"
            )
        self.store.register_operation(operation_id, command)
        active = self.store.get_local("protocol", "active")
        if active and not await self.resolve_active(active, deliveries=deliveries):
            return {
                "status": "unknown",
                "operation_id": operation_id,
                "error": {
                    "code": "candidate_unresolved",
                    "message": "Earlier candidate must close before another position is used",
                },
            }
        previous = self.store.operation_receipt(operation_id)
        if previous:
            return previous
        if command.get("kind")=="control" and command["command"].get("kind")=="config_update" and self.node.local_config_editing:
            return {"status":"pending","operation_id":operation_id,"result":{"phase":"draining"}}
        if relay_author_key is not None:
            member = self._membership().view["members"].get(command["principal"]["node_id"])
            if not member or member["public_key"] != relay_author_key or not self._accepts_offline_material(command["args"]["material"]):
                raise ResearchError("invalid_author_proof","The original author's draft is no longer eligible for relay",
                                    self._deferred_draft(operation_id))
        if not file_prepared and self._attachment_config_allows(command) and self.node.command_attachment(command):
            # A later publication restored this command while its old reader was
            # draining or waiting for the lock. Acquire the bytes outside ordering.
            return _RESTAGE_ATTACHMENT
        await self._prepare_submission_contents(command)
        # Queueing or preparing an attachment can consume a lease. Revoking one
        # advances the journal, so read the candidate's parent only afterwards.
        if origin is not None and origin[0] != self.node.node_id:
            await self.node.check_submission_lease(origin, command, deliveries)
        membership = self._membership()
        view = membership.view
        inner = command.get("command", {})
        if inner.get("kind") == TRIGGER_PAGE_COMMAND:
            if page_view is None:
                raise ResearchError("trigger_pages_unconfirmed", "Trigger capability is not confirmed for every current member")
            negotiated, version, supported = page_view
            if (inner.get("view") != membership.digest or negotiated != membership.digest
                    or version != self.state.common_version or version != command.get("common_version")):
                raise ResearchError("trigger_page_view_changed", "The member view changed before trigger catch-up")
            if not supported:
                raise ResearchError("trigger_pages_unavailable", "A legacy member is confirmed in the current member view",
                                    {"legacy_view":negotiated,"common_version":version})
        head = self.store.protocol_head_summary()
        candidate = {
            "project_id": self.node.project_id,
            "view_epoch": view["epoch"],
            "view_digest": membership.digest,
            "position": head["position"] + 1,
            "previous": head["hash"],
            "common_version": self.state.common_version,
            "operation_id": operation_id,
            "command_hash": digest(command),
            "command": command,
            "coordinator_id": self.node.node_id,
            "state_digest_algorithm": "sha256-row-sum/1",
            "confirmation": "arbiter/1",
            "control_layout": "items/1",
        }
        if inner.get("kind") == "normalize_join_token" or inner.get("kind") == "network_membership" and inner.get("joining"):
            candidate["token_layout"] = "seats/1"
        signed = self.node.key.envelope(candidate)
        self.store.put_local("protocol", "active", signed)
        return await self._drive(signed, deliveries=deliveries, submitter=origin[0] if origin else None)

    async def resolve_active(self, active, *, deliveries):
        """Try to close the current candidate while the caller holds ordering."""
        await self._drive(active, deliveries=deliveries)
        return not self.store.get_local("protocol", "active")

    async def _drive(self, signed, *, deliveries, submitter=None):
        body = verify(signed)
        position = body["position"]
        operation_id = body["operation_id"]
        if body["command"].get("command",{}).get("kind")=="config_update" and self.node.local_config_editing:
            return {"status":"pending","operation_id":operation_id,"result":{"phase":"draining"}}
        # An already decided candidate is redistributed; never replace a durable YES.
        decision = self.store.get_local("protocol_decisions", str(position))
        if decision:
            return await self._distribute(decision, signed, deliveries=deliveries, submitter=submitter)
        membership = self._membership()
        view = membership.view
        if body["view_digest"] != membership.digest:
            raise ResearchError(
                "view_conflict", "Unresolved candidate belongs to another member view"
            )
        # Failures on replicas do not change the authoritative verdict. The
        # arbitrator must itself own the bytes before certifying a content ref.
        command = body["command"]
        content_access = None
        if command.get("kind") == "state" and self._attachment_config_allows(command):
            content_access = await self.node.prepare_contents(command,grant_access=False)
        publication_error = None
        if command.get("kind")=="control" and command["command"].get("kind")=="config_update":
            try:
                await self.node._refresh_publication_stage(command["command"].get("publication"))
            except ResearchError as exc:
                publication_error = exc
            if self.node._closed:
                raise ResearchError("network_closed","Node is closing")
            if self.node.local_config_editing:
                return {"status":"pending","operation_id":operation_id,"result":{"phase":"draining"}}
        vote = self.prepare(signed,content_access=content_access,publication_error=publication_error)
        checked = self._validate_vote(vote,body,self.node.node_id,view["members"][self.node.node_id]["public_key"])
        decision = {
            "candidate": signed, "votes": [vote],
            "outcome": "committed" if checked["vote"] == "YES" else "rejected",
            "state_digest": checked["state_digest"],
        }
        # A separate seal also permits recovery of an existing, unchanged
        # legacy candidate without recycling its operation ID or log position.
        decision["arbitration"] = self.node.key.envelope(self.seal_body(decision))
        # Save before any application or send. Recovery can always finish the exact decision.
        self.store.put_local("protocol_decisions", str(position), decision)
        return await self._distribute(decision, signed, deliveries=deliveries, submitter=submitter)

    async def _distribute(self, decision, signed, *, deliveries, submitter=None):
        body = signed["body"]
        membership = self._membership()
        old_view = membership.view
        if membership.digest != body["view_digest"]:
            historical = self.store.get_local("protocol_views", str(body["view_epoch"])) if "view" in body["command"].get("command", {}) else None
            old_view = certifying_view(membership.view, decision, historical)
        receipt = self.apply_decision(decision)
        if receipt["status"] == "committed":
            self._notice_attachment_revision(body["command"])
            change = body["command"].get("command",{})
            if change.get("kind") == "network_membership":
                self.node._refresh_contacts(self._membership(),parent=body["view_digest"],change=change)
        await self.node._activate_publication()
        with self.store.transaction():
            active = self.store.get_local("protocol", "active")
            if active and digest(active["body"]) == digest(body):
                self.store.delete_local("protocol", "active")
        deliveries.append((decision,old_view,submitter))
        return receipt

    @staticmethod
    def seal_body(decision, *, candidate_hash=None):
        return {
            "type": "arbitration/1",
            "candidate_hash": digest(decision["candidate"]["body"]) if candidate_hash is None else candidate_hash,
            "outcome": decision["outcome"],
            "state_digest": decision["state_digest"],
        }

    def check_certificate(self, decision, body, view, publisher, *, candidate_hash=None):
        membership = self.node.membership_snapshot()
        view_digest = membership.digest if view is membership.view else digest(view)
        if body["project_id"] != self.node.project_id or view_digest != body["view_digest"]:
            raise ResearchError("invalid_certificate", "Certificate does not match project and view")
        return self._check_certificate_votes(decision,body,view["members"],publisher,candidate_hash=candidate_hash)

    @staticmethod
    def departure_candidate(decision, publisher):
        if (not isinstance(decision,dict) or decision.get("outcome") not in ("committed","rejected")
                or not isinstance(decision.get("state_digest"),str)):
            raise ResearchError("invalid_certificate","Incomplete departure decision")
        body = verify(decision.get("candidate"),publisher)
        if (not isinstance(body,dict) or type(body.get("position")) is not int
                or type(body.get("view_epoch")) is not int or not {"previous","view_digest"} <= body.keys()):
            raise ResearchError("invalid_certificate","Incomplete signed departure candidate")
        return body

    def check_departure_certificate(self, decision, body, publisher, supplied_view=None):
        """Validate archived evidence already bound to the signer's committed exit."""
        if decision.get("arbitration") is not None or body.get("confirmation") is not None:
            # The arbiter's candidate signs the historic view digest. Each vote
            # must bind that exact digest and the arbitrator is the only voter.
            members = {self.coordinator():{"public_key":publisher}}
        else:
            epoch = body["view_epoch"]
            historical = self.store.get_local("protocol_views",str(epoch))
            if historical is None:
                historical = supplied_view
            if historical is not None:
                return self.check_certificate(decision,body,historical,publisher)
            change = body["command"]["command"]
            after = change.get("view")
            proof = change["departure"]
            name = proof["body"]["node_id"]
            if (isinstance(after,dict) and after.get("epoch")==epoch+1 and isinstance(after.get("members"),dict)
                    and name not in after["members"]):
                # The signed legacy command carries the entire post-departure
                # electorate. Its one removed voter signed the departure.
                members = {**after["members"],name:{"public_key":proof["public_key"]}}
            else:
                current = self._membership().view
                if current["epoch"] == epoch:
                    return self.check_certificate(decision,body,current,publisher)
                if current["epoch"] == epoch+1:
                    historical = certifying_view(current,decision)
                    return self.check_certificate(decision,body,historical,publisher)
                raise ResearchError("departure_view_required","Provide the original voting view to verify this legacy departure")
        if members.get(self.coordinator(),{}).get("public_key") != publisher:
            raise ResearchError("invalid_certificate","Historical arbiter identity differs")
        return self._check_certificate_votes(decision,body,members,publisher)

    def _check_certificate_votes(self, decision, body, members, publisher, *, candidate_hash=None):
        votes = {}
        envelopes = decision.get("votes")
        if not isinstance(envelopes,list) or not isinstance(decision.get("state_digest"),str):
            raise ResearchError("invalid_certificate","Missing certified state or vote list")
        # The candidate can contain the complete record body. Every signed vote
        # binds the same hash, so serialize it only once for this verification.
        if candidate_hash is None:
            candidate_hash = digest(body)
        for envelope in envelopes:
            ballot = envelope.get("body") if isinstance(envelope,dict) else None
            member = ballot.get("member") if isinstance(ballot,dict) else None
            if not isinstance(member,str) or member not in members or member in votes:
                raise ResearchError("invalid_certificate", "Unknown or duplicate member vote")
            votes[member] = self._validate_vote(envelope,body,member,members[member]["public_key"],
                                                candidate_hash=candidate_hash)
        seal = decision.get("arbitration")
        if seal is not None:
            signer = self.coordinator()
            seal_hash = candidate_hash if body is decision["candidate"]["body"] else None
            if (verify(seal, publisher) != self.seal_body(decision,candidate_hash=seal_hash) or
                body["coordinator_id"] != signer or set(votes) != {signer} or
                members[signer]["public_key"] != publisher):
                raise ResearchError("invalid_certificate", "Missing or incorrect arbitration evidence")
        elif body.get("confirmation") is not None:
            raise ResearchError("invalid_certificate", "Missing arbitration seal")
        elif set(votes) != set(members):
            raise ResearchError("invalid_certificate", "Legacy certificate requires the complete voting view")
        if decision["outcome"] == "committed":
            if any(v["vote"] != "YES" or v.get("state_digest") != decision["state_digest"] for v in votes.values()):
                raise ResearchError("invalid_certificate", "Vote does not certify committed state")
        elif decision["outcome"] != "rejected" or not any(v["vote"]=="NO" for v in votes.values()):
            raise ResearchError("invalid_certificate", "Missing rejection evidence")
        return list(votes.values())

    def _candidate(self, signed):
        membership = self._membership()
        view = membership.view
        head = self.store.protocol_head_summary()
        body = verify(signed, view["members"][self.coordinator(view)]["public_key"])
        checks = (
            body.get("project_id") == self.node.project_id,
            body.get("view_epoch") == view["epoch"],
            body.get("view_digest") == membership.digest,
            body.get("position") == head["position"] + 1,
            body.get("previous") == head["hash"],
            body.get("common_version") == self.state.common_version,
            body.get("coordinator_id") == self.coordinator(view),
            body.get("command_hash") == digest(body.get("command")),
            body.get("operation_id") == body.get("command", {}).get("operation_id"),
            body.get("command", {}).get("owner") == "shared",
            body.get("state_digest_algorithm") == "sha256-row-sum/1",
            body.get("control_layout") in (None, "items/1"),
            body.get("token_layout") in (None, "seats/1"),
        )
        if not all(checks):
            raise ResearchError(
                "candidate_conflict",
                "Candidate does not extend the current view, configuration and head",
            )
        return body, view

    def prepare(self, signed, *, content_access=None, publication_error=None):
        with self.store.transaction():
            body, view = self._candidate(signed)
            position = str(body["position"])
            candidate_hash = digest(body)
            stored = self.store.get_local("protocol_votes", position)
            if stored:
                if stored["body"]["candidate_hash"] != candidate_hash:
                    raise ResearchError(
                        "candidate_locked",
                        "A different candidate already owns this position",
                    )
                return stored
            old_candidate = self.store.get_local("protocol_candidates", position)
            if old_candidate and digest(old_candidate["body"]) != candidate_hash:
                raise ResearchError(
                    "candidate_locked", "A durable candidate already owns this position"
                )
            self.store.put_local("protocol_candidates", position, signed)
            self.store.register_operation(body["operation_id"], body["command"])
            vote = "YES"
            error = None
            try:
                if publication_error is not None:
                    raise publication_error
                self.store.db.execute("SAVEPOINT prospective_state")
                try:
                    if content_access:
                        self.store.grant_content_access(**content_access)
                    effects = self.state.evaluate(body["command"], itemized=body.get("control_layout") == "items/1",
                                                  token_rows=body.get("token_layout") == "seats/1")
                    command = body["command"]
                    if (command["kind"] == "control" and command["command"]["kind"] in {"sync_triggers", TRIGGER_PAGE_COMMAND}
                            and len(effects["shared"]) >= SHARED_WRITE_BATCH and not content_access
                            and not effects["records"] and not effects.get("removed_keys")
                            and not {"token_seat", "normalize_token"}.intersection(effects)):
                        # Catch-up introduces only evaluator-generated shared keys. Peers
                        # that apply and roll back the full effects calculate the same digest.
                        prospective = self.store.shared_digest_with_updates(effects["shared"])
                    else:
                        self.state.apply_effects(effects)
                        prospective = state_digest(self.store)
                finally:
                    self.store.db.execute("ROLLBACK TO prospective_state")
                    self.store.db.execute("RELEASE prospective_state")
            except ResearchError as exc:
                vote = "NO"
                error = exc.to_dict()
                prospective = state_digest(self.store)
            payload = {
                "project_id": self.node.project_id,
                "member": self.node.node_id,
                "view_epoch": body["view_epoch"],
                "view_digest": body["view_digest"],
                "position": body["position"],
                "previous": body["previous"],
                "candidate_hash": candidate_hash,
                "operation_id": body["operation_id"],
                "command_hash": body["command_hash"],
                "vote": vote,
                "state_digest": prospective,
            }
            if error:
                payload["error"] = error
            if vote == "YES":
                prepared = {"candidate_hash":candidate_hash,"effects":effects}
                if content_access:
                    prepared["content_access"] = content_access
                self.store.put_local(
                    "protocol_effects",
                    position,
                    prepared,
                )
            signed_vote = self.node.key.envelope(payload)
            self.store.put_local("protocol_votes", position, signed_vote)
            return signed_vote

    def _validate_vote(self, signed, body, member, public, *, candidate_hash=None):
        vote = verify(signed,public)
        expected = {
            "project_id": self.node.project_id,
            "member": member,
            "view_epoch": body["view_epoch"],
            "view_digest": body["view_digest"],
            "position": body["position"],
            "previous": body["previous"],
            "candidate_hash": digest(body) if candidate_hash is None else candidate_hash,
            "operation_id": body["operation_id"],
            "command_hash": body["command_hash"],
        }
        if any(vote.get(k) != v for k, v in expected.items()) or vote.get(
            "vote"
        ) not in ("YES", "NO"):
            raise ResearchError(
                "invalid_vote", "Vote is not bound to this exact candidate and member"
            )
        return vote

    def verify_gap_notice(self, decision):
        """Authenticate a future decision without relying on a not-yet-known view."""
        publisher = verify(self.store.get_shared("network_genesis"))["publisher"]
        body = verify(decision["candidate"], publisher)
        if (body.get("project_id") != self.node.project_id
                or body.get("coordinator_id") != self.coordinator()
                or type(body.get("position")) is not int
                or body["position"] <= self.store.protocol_head_summary()["position"] + 1
                or decision.get("outcome") not in {"committed", "rejected"}
                or verify(decision.get("arbitration"), publisher) != self.seal_body(decision)):
            raise ResearchError("invalid_certificate", "Gap notice lacks a matching arbitration decision")
        return body

    def check_decision(self, decision):
        """Read-only validation before fetching content; apply rechecks after awaits."""
        checked = self._check_decision(decision)
        return checked.body, checked.view, checked.votes, checked.receipt

    def _check_decision(self, decision):
        signed = decision["candidate"]
        body = signed["body"]
        position = body["position"]
        head = self.store.protocol_head_summary()
        if position <= head["position"]:
            existing = self.store.get_local("protocol_decisions", str(position))
            receipt = self.store.operation_receipt(body["operation_id"])
            if (
                not existing
                or self.decision_hash(existing) != self.decision_hash(decision)
                or not receipt
            ):
                raise ResearchError(
                    "decision_conflict", "Late decision does not match stored evidence"
                )
            return _CheckedDecision(body, None, [], receipt=receipt)
        body, view = self._candidate(signed)
        candidate_hash = digest(body)
        publisher = verify(self.store.get_shared("network_genesis"))["publisher"]
        votes = self.check_certificate(decision, body, view, publisher,candidate_hash=candidate_hash)
        local_vote = self._check_local_decision(body, decision, candidate_hash)
        return _CheckedDecision(body, view, votes, candidate_hash=candidate_hash, local_vote=local_vote)

    def _check_local_decision(self, body, decision, candidate_hash):
        local_vote = self.store.get_local("protocol_votes", str(body["position"]))
        if local_vote and local_vote["body"]["candidate_hash"] != candidate_hash:
            raise ResearchError("candidate_locked", "Decision contradicts a locally locked candidate")
        if decision["outcome"] == "committed" and local_vote and local_vote["body"]["vote"] != "YES":
            raise ResearchError("invalid_certificate", "Decision contradicts local NO")
        registered = self.store.db.execute("SELECT digest FROM operations WHERE id=?", (body["operation_id"],)).fetchone()
        if registered and registered["digest"] != body["command_hash"]:
            raise ResearchError("operation_conflict", "Operation ID has another registered command")
        return local_vote

    def apply_decision(self, decision):
        with self.store.transaction():
            # Reuse checks only inside this synchronous transaction; a caller's
            # prior read-only check may have happened before fetching content.
            checked = self._check_decision(decision)
            if checked.receipt:
                return checked.receipt
            body, view = checked.body, checked.view
            position = body["position"]
            outcome = decision["outcome"]
            self.store.register_operation(body["operation_id"], body["command"])
            if outcome == "committed":
                prepared = self.store.get_local("protocol_effects", str(position))
                if checked.local_vote:
                    if not prepared or prepared["candidate_hash"] != checked.candidate_hash:
                        raise ResearchError(
                            "prepared_effect_missing",
                            "Restore the durable prepared effects before applying this YES",
                        )
                    effects = prepared["effects"]
                    if prepared.get("content_access"):
                        self.store.grant_content_access(**prepared["content_access"])
                else:
                    if not decision.get("arbitration") and self.node.node_id in view["members"]:
                        raise ResearchError(
                            "prepared_vote_missing",
                            "A current member cannot replace missing durable vote evidence",
                        )
                    effects = self.state.evaluate(body["command"], itemized=body.get("control_layout") == "items/1",
                                                  token_rows=body.get("token_layout") == "seats/1", certified=True)
                self.state.apply_effects(effects)
                if state_digest(self.store) != decision["state_digest"]:
                    raise ResearchError(
                        "state_divergence",
                        "Applied state does not match certified digest",
                    )
                receipt = {
                    "status": "committed",
                    "operation_id": body["operation_id"],
                    "result": effects["result"],
                }
            else:
                if state_digest(self.store) != decision["state_digest"]:
                    raise ResearchError(
                        "state_divergence",
                        "Rejection does not match the preceding state",
                    )
                errors = [v.get("error", {}) for v in checked.votes if v["vote"] == "NO"]
                receipt = {
                    "status": "rejected",
                    "operation_id": body["operation_id"],
                    "error": {
                        "code": "candidate_rejected",
                        "message": "A current member rejected the candidate",
                        "details": errors,
                    },
                }
            change = body["command"].get("command", {})
            if outcome == "committed" and change.get("kind") == "network_membership":
                self.node.bind_admission_route(change)
                if "view" in change:
                    self.store.put_local("protocol_views", str(view["epoch"]), view)
            self.store.put_local("protocol_decisions", str(position), decision)
            confirmed_hash = self.decision_hash(decision,candidate_hash=checked.candidate_hash)
            self.store.put_shared(
                "protocol_head",
                {
                    "position": position,
                    "hash": confirmed_hash,
                    "state_digest": decision["state_digest"],
                    "certificate": decision,
                },
            )
            if self.node._joining:
                pending = self.store.get_local("network_join", "pending")
                if pending and pending["hash"] == body["previous"]:
                    self.store.put_local("network_join", "pending", {**pending, "hash":confirmed_hash})
            self.store.prune_membership_views()
            self.store.save_receipt(body["operation_id"], receipt)
            if outcome == "committed":
                self.state.remember_committed_trigger_sync(body["command"])
            self.store.delete_local("protocol_effects", str(position))
            if checked.local_vote:
                # The applied decision now owns the signed candidate. Keep any
                # legacy local evidence that differs from that exact envelope.
                key = str(position)
                self.store.db.execute("""DELETE FROM local WHERE namespace='protocol_candidates' AND key=?
                    AND value=(SELECT json_extract(value,'$.candidate') FROM local
                               WHERE namespace='protocol_decisions' AND key=?)""", (key,key))
            self.store.delete_local("network_outbox", body["operation_id"])
            return receipt

    @staticmethod
    def decision_hash(decision, *, candidate_hash=None):
        # Evidence arrival order and the choice of a valid NO cannot change the next position's parent.
        return digest(
            {
                "candidate_hash": digest(decision["candidate"]["body"]) if candidate_hash is None else candidate_hash,
                "outcome": decision["outcome"],
                "state_digest": decision["state_digest"],
            }
        )

    async def recover(self):
        if self.coordinator() != self.node.node_id:
            return
        async with self.ordered() as deliveries:
            active = self.store.get_local("protocol", "active")
            if not active:
                # A restart may have a local vote/candidate without the active marker.
                active = self.store.get_local(
                    "protocol_candidates", str(self.store.protocol_head_summary()["position"] + 1)
                )
                if active:
                    self.store.put_local("protocol", "active", active)
            if active:
                await self._drive(active, deliveries=deliveries)
