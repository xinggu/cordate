"""Bounded RPC over the official iroh 1.2.0 Python endpoint binding."""

from __future__ import annotations
import asyncio
from contextlib import nullcontext
import errno
import socket
import importlib.metadata
import json
from urllib.parse import urlsplit
from cordate.errors import ResearchError
from cordate.util import canonical_json

MAX_FRAME = 8 * 1024 * 1024
LONG_REPLY_METHODS = {"join","install_checkpoint","stage_config","checkpoint_manifest","checkpoint_replica","recover_content"}
LEASE_HEARTBEAT_SLOTS = 16


def normalize_url(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ResearchError(
            "invalid_relay",
            "Relay URL must be an absolute HTTP(S) origin without credentials",
        )
    host = parsed.hostname.lower().rstrip(".")
    if ":" in host:
        host = "[" + host + "]"
    try:
        port = parsed.port
    except ValueError as exc:
        raise ResearchError("invalid_relay", "Invalid relay port") from exc
    default = 443 if parsed.scheme == "https" else 80
    netloc = host + ((":" + str(port)) if port is not None and port != default else "")
    return parsed.scheme.lower() + "://" + netloc + parsed.path.rstrip("/")


class IrohTransport:
    def __init__(
        self, secret, profile=None, alpn="cordate-network/1", timeout=8
    ):
        self.secret = secret
        self.profile = profile or {
            "relay_profile": "public_free",
            "address_lookup": "public_default",
        }
        self.alpn = alpn.encode()
        self.timeout = timeout
        self.endpoint = None
        self.handler = None
        self._accept_task = None
        self._tasks = set()
        self._requests = set()
        self._lifecycle_lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(32)
        self._lease_semaphore = asyncio.Semaphore(LEASE_HEARTBEAT_SLOTS)
        self.closed = False
        self._allowed_relays = set()
        self.public_lookup = False

    async def start(self, handler):
        async with self._lifecycle_lock:
            if self.endpoint is not None:
                if not self.closed and self._accept_task is not None and not self._accept_task.done():
                    self.handler = handler
                    return self.contact()
                await self._close_endpoint()
            return await self._start_endpoint(handler)

    async def _start_endpoint(self, handler):
        try:
            import iroh

            if importlib.metadata.version("iroh") != "1.2.0":
                raise ResearchError(
                    "unsupported_iroh_version", "This build requires iroh==1.2.0"
                )
        except ImportError as exc:
            raise ResearchError(
                "missing_iroh",
                "Install the network extra (iroh==1.2.0); no local fallback is allowed",
            ) from exc
        self.iroh = iroh
        self.handler = handler
        relay = self.profile.get("relay_profile", "public_free")
        lookup = self.profile.get("address_lookup", "public_default")
        allowed = {"relay_profile", "address_lookup", "relay_urls", "bind_addr"}
        if set(self.profile) - allowed:
            raise ResearchError(
                "unsupported_transport_option",
                "An iroh option is not implemented by the pinned binding",
            )
        if lookup not in ("disabled", "public_default"):
            raise ResearchError("invalid_lookup", "Unsupported address lookup policy")
        if relay == "disabled":
            if self.profile.get("relay_urls"):
                raise ResearchError(
                    "invalid_relay", "Disabled relay profile cannot contain relay URLs"
                )
            mode = iroh.RelayMode.disabled()
            preset = (
                iroh.preset_minimal()
                if lookup == "disabled"
                else iroh.preset_n0_disable_relay()
            )
        elif relay == "public_free":
            if self.profile.get("relay_urls"):
                raise ResearchError(
                    "invalid_relay", "Public profile cannot override relay URLs"
                )
            mode = iroh.RelayMode.default_mode()
            preset = (
                iroh.preset_n0()
                if lookup == "public_default"
                else iroh.preset_minimal()
            )
            self._allowed_relays = {
                normalize_url(str(x)) for x in mode.relay_map().urls()
            }
        elif relay == "custom":
            urls = self.profile.get("relay_urls", [])
            if not urls:
                raise ResearchError(
                    "invalid_relay", "Custom relay profile requires URLs"
                )
            if lookup != "disabled":
                raise ResearchError(
                    "unsupported_transport_option",
                    "Custom relay allowlisting requires address_lookup: disabled in this release",
                )
            self._allowed_relays = {normalize_url(x) for x in urls}
            mode = iroh.RelayMode.custom_from_urls(list(self._allowed_relays))
            preset = iroh.preset_minimal()
        else:
            raise ResearchError("invalid_relay", "Unknown relay profile")
        self.public_lookup = lookup == "public_default"
        bind_addr = self.profile.get("bind_addr")
        if bind_addr:
            host = bind_addr.rsplit(":", 1)[0].strip("[]")
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            try:
                with socket.socket(family, socket.SOCK_DGRAM) as probe:
                    probe.bind((host, 0))
            except OSError as exc:
                if exc.errno == errno.EADDRNOTAVAIL:
                    raise ResearchError("bind_address_unavailable", "Configured network address is offline") from exc
                raise
        self.endpoint = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=preset,
                secret_key=self.secret,
                alpns=[self.alpn],
                relay_mode=mode,
                bind_addr=self.profile.get("bind_addr"),
            )
        )
        self.closed = False
        self._accept_task = asyncio.create_task(self._accept_loop())
        self._accept_task.add_done_callback(self._accept_stopped)
        return self.contact()

    def _accept_stopped(self, task):
        if task is self._accept_task:
            self.closed = True

    def contact(self):
        if not self.endpoint:
            raise ResearchError(
                "transport_not_started", "Network endpoint is not started"
            )
        addr = self.endpoint.addr()
        addresses = list(addr.direct_addresses())
        # Explicit bound loopback sockets are useful in deterministic local tests and LAN starts.
        for address in self.endpoint.bound_sockets():
            if (
                not address.startswith(("0.0.0.0:", "[::]:"))
                and address not in addresses
            ):
                addresses.append(address)
        relay = addr.relay_url()
        return {
            "endpoint_id": str(self.endpoint.id()),
            "public_key": self.endpoint.id().to_bytes().hex(),
            "addresses": addresses,
            "relay_url": str(relay) if relay else None,
        }

    def _address(self, contact):
        relay = contact.get("relay_url")
        if relay and normalize_url(relay) not in self._allowed_relays:
            relay = None
        addresses = contact.get("addresses", [])
        if (
            not isinstance(addresses, list)
            or len(addresses) > 32
            or any(not isinstance(a, str) for a in addresses)
        ):
            raise ResearchError("invalid_contact", "Invalid direct contact addresses")
        if not addresses and not relay and not self.public_lookup:
            raise ResearchError(
                "peer_address_unavailable",
                "No permitted direct address or relay is available",
            )
        endpoint_id = self.iroh.EndpointId.from_string(contact["endpoint_id"])
        if (
            contact.get("public_key")
            and endpoint_id.to_bytes().hex() != contact["public_key"]
        ):
            raise ResearchError(
                "peer_identity", "Contact endpoint does not match its public key"
            )
        return self.iroh.EndpointAddr(endpoint_id, relay, addresses)

    async def request(self, contact, payload, timeout=None):
        return await self._request(contact, payload, timeout, self._semaphore)

    async def request_lease_heartbeat(self, contact, payload, timeout=None):
        return await self._request(contact, payload, timeout, self._lease_semaphore)

    async def _request(self, contact, payload, timeout, slots):
        if self.closed or not self.endpoint:
            raise ResearchError("transport_closed", "Transport is not active")
        connection = None
        task = asyncio.current_task()
        endpoint = self.endpoint
        self._requests.add(task)
        try:
            async with asyncio.timeout(self.timeout if timeout is None else timeout), slots:
                if self.closed or self.endpoint is not endpoint:
                    raise ResearchError("transport_closed","Transport closed while request was queued")
                data = canonical_json(payload).encode()
                if len(data) > MAX_FRAME:
                    raise ResearchError("frame_too_large", "Network frame is too large")
                # Building a checkpoint or recovering a file can take a long time
                # after connection. An unreachable source still has a short dial deadline.
                dial_deadline = nullcontext()
                if self.timeout is not None and timeout is not None and timeout > self.timeout and isinstance(payload, dict):
                    body = payload.get("body")
                    if isinstance(body,dict) and body.get("method") in {"checkpoint_replica","recover_content"}:
                        dial_deadline = asyncio.timeout(self.timeout)
                async with dial_deadline:
                    connection = await endpoint.connect(self._address(contact), self.alpn)
                if str(connection.remote_id()) != contact["endpoint_id"]:
                    raise ResearchError(
                        "peer_identity", "Connected endpoint differs from expected peer"
                    )
                stream = await connection.open_bi()
                send = stream.send()
                recv = stream.recv()
                await send.write_all(data)
                await send.finish()
                raw = await recv.read_to_end(MAX_FRAME)
                result = json.loads(raw)
                if "transport_error" in result:
                    e = result["transport_error"]
                    raise ResearchError(e["code"], e["message"], e.get("details"))
                return result
        except ResearchError:
            raise
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise ResearchError(
                "peer_unreachable", "Peer request exceeded its deadline"
            ) from exc
        except Exception as exc:
            raise ResearchError(
                "peer_unreachable", f"Peer connection failed: {type(exc).__name__}"
            ) from exc
        finally:
            self._requests.discard(task)
            if connection:
                connection.close(0, b"done")

    async def _accept_loop(self):
        try:
            while not self.closed:
                incoming = await self.endpoint.accept_next()
                if incoming is None:
                    break
                if len(self._tasks) >= 64:
                    await incoming.refuse()
                    continue
                task = asyncio.create_task(self._serve(incoming))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            self.closed = True

    async def _serve(self, incoming):
        connection = None
        work = closed = None
        try:
            async with asyncio.timeout(self.timeout):
                accepting = await incoming.accept()
                connection = await accepting.connect()
                stream = await connection.accept_bi()
                send, recv = stream.send(), stream.recv()
                payload = json.loads(await recv.read_to_end(MAX_FRAME))
            body = payload.get("body") if isinstance(payload,dict) else None
            method = body.get("method") if isinstance(body,dict) else None
            duration = 300 if method in LONG_REPLY_METHODS else self.timeout*2
            async with asyncio.timeout(duration):
                work = asyncio.create_task(self.handler(connection.remote_id().to_bytes().hex(),payload))
                closed = asyncio.create_task(connection.closed())
                await asyncio.wait((work,closed),return_when=asyncio.FIRST_COMPLETED)
                if closed.done():
                    return
                try:
                    result = await work
                except ResearchError as exc:
                    result = {"transport_error":exc.to_dict()}
                except (ValueError,TypeError,KeyError):
                    result = {"transport_error":{"code":"invalid_message","message":"Invalid network message"}}
                data = canonical_json(result).encode()
                if len(data)>MAX_FRAME:
                    data = canonical_json({"transport_error":{"code":"frame_too_large",
                                                               "message":"Response requires chunking"}}).encode()
                await send.write_all(data)
                await send.finish()
            async with asyncio.timeout(self.timeout):
                await asyncio.shield(closed)
        except (asyncio.CancelledError,TimeoutError):
            pass
        except Exception:
            pass
        finally:
            # Draining lets cancelled checkpoint imports finish using their own
            # SQLite handle before the node closes its store.
            pending = [task for task in (work,closed) if task is not None]
            for task in pending:
                if not task.done() and not task.cancelling():
                    task.cancel()
            if pending:
                drained = asyncio.gather(*pending,return_exceptions=True)
                while not drained.done():
                    try:
                        await asyncio.shield(drained)
                    except asyncio.CancelledError:
                        # A peer disconnect can race node shutdown. The first
                        # cancellation already asked the handler to finish cleanup.
                        continue
            if connection:
                connection.close(0,b"done")

    async def _close_endpoint(self):
        self.closed = True
        current = asyncio.current_task()
        tasks = self._tasks | self._requests
        if self._accept_task is not None:
            tasks.add(self._accept_task)
        tasks.discard(current)
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks,return_exceptions=True)
        if self.endpoint is not None:
            await self.endpoint.close()
            self.endpoint = None
        self._accept_task = None

    async def close(self):
        async with self._lifecycle_lock:
            await self._close_endpoint()


class MemoryTransport:
    """Explicit deterministic test transport. Never selected from production config."""

    def __init__(self, public_key, registry):
        self.public_key = public_key
        self.registry = registry
        self.handler = None
        self.closed = False
        self.blocked = set()

    async def start(self, handler):
        self.closed = False
        self.handler = handler
        self.registry[self.public_key] = self
        return self.contact()

    def contact(self):
        return {
            "endpoint_id": self.public_key,
            "public_key": self.public_key,
            "addresses": ["memory:test"],
            "relay_url": None,
        }

    async def request(self, contact, payload, timeout=None):
        peer = self.registry.get(contact["public_key"])
        if (
            self.closed
            or not peer
            or peer.closed
            or contact["public_key"] in self.blocked
            or self.public_key in peer.blocked
        ):
            raise ResearchError("peer_unreachable", "Test partition")
        return await peer.handler(self.public_key, json.loads(canonical_json(payload)))

    async def close(self):
        self.closed = True
        if self.registry.get(self.public_key) is self:
            self.registry.pop(self.public_key, None)
