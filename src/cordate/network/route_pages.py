"""Address hints relative to a specific signed checkpoint membership."""
from bisect import bisect_left, bisect_right, insort
from itertools import islice
from heapq import merge
import hashlib
import json

from cordate.errors import ResearchError
from cordate.util import canonical_json, digest


def read_checkpoint_members(path, offset, expected_digest):
    """Read the member section only; the authority already bound its digest to this file."""
    limit = 8 * 1024 * 1024
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            header = json.loads(stream.readline(limit + 1))
            if header.get("table") != "network_view" or type(header.get("count")) is not int or header["count"] < 1:
                raise ValueError
            members = {}
            for _ in range(header["count"]):
                row = json.loads(stream.readline(limit + 1))
                if row.get("table") != "member" or row["id"] in members:
                    raise ValueError
                members[row["id"]] = row["entry"]
            if digest({**header["meta"],"members":members}) != expected_digest:
                raise ValueError
            return members
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        raise ResearchError("checkpoint_expired","The checkpoint membership is unavailable") from exc


class CheckpointRouteIndex:
    def __init__(self, base_digest, base_members, live, revision):
        self.base_digest = base_digest
        self.base_members = base_members
        self.live = live
        self.revision = revision
        self.routes = {}
        self.names = []
        self.defaults = []  # Only IDs: an older reader needs explicitly observed defaults.
        self.fingerprint = 0

    @staticmethod
    def _entry(member, contact):
        wire = canonical_json({member:contact}).encode()
        return contact,len(wire)-2,int.from_bytes(hashlib.sha256(wire).digest(),"big")

    def _difference(self, member, observed):
        base = self.base_members.get(member)
        current = self.live.view["members"].get(member)
        if not base or not current or base["public_key"] != current["public_key"]:
            return None
        contact = observed if observed and observed.get("public_key") == current["public_key"] else current["contact"]
        if contact != base["contact"]:
            return contact

    @classmethod
    def build(cls, store, base_digest, live, base_members, file_and_offset):
        if base_members is None:
            path, offset = file_and_offset
            base_members = read_checkpoint_members(path,offset,base_digest)
        with store._checkpoint_reader(True) as db:
            token = db.execute("SELECT value FROM local WHERE namespace='checkpoint_cache' AND key='contact_revision'").fetchone()
            index = cls(base_digest,base_members,live,json.loads(token[0]) if token else None)
            current = live.view["members"]
            smaller = base_members if len(base_members) <= len(current) else current
            if base_members is not current:
                for member in smaller:
                    if contact := index._difference(member,None):
                        index.routes[member] = index._entry(member,contact)

            def collect(rows):
                for member,raw in rows:
                    base = base_members.get(member)
                    endpoint = current.get(member)
                    if not base or not endpoint or base["public_key"] != endpoint["public_key"]:
                        continue
                    observed = json.loads(raw)
                    if not isinstance(observed,dict) or observed.get("public_key") != endpoint["public_key"]:
                        continue
                    if observed == base["contact"]:
                        index.routes.pop(member,None)
                        index.defaults.append(member)
                    else:
                        index.routes[member] = index._entry(member,observed)

            collect(store.selected_local_rows(db,"network_contacts",smaller))
        index.names = sorted(index.routes)
        index.defaults.sort()
        index.fingerprint = sum(entry[2] for entry in index.routes.values()) % 2**256
        return index

    def observe(self, member, contact, previous, revision):
        if self.revision != previous:
            return  # A separate connection changed the table; reload on demand.
        difference = self._difference(member,contact)
        base = self.base_members.get(member)
        endpoint = self.live.view["members"].get(member)
        is_default = bool(base and endpoint and endpoint["public_key"] == base["public_key"] and contact == base["contact"])
        offset = bisect_left(self.defaults,member)
        was_default = offset < len(self.defaults) and self.defaults[offset] == member
        if is_default and not was_default:
            self.defaults.insert(offset,member)
        elif was_default and not is_default:
            self.defaults.pop(offset)
        old = self.routes.get(member)
        if difference is None:
            if old is not None:
                del self.routes[member]
                self.names.pop(bisect_right(self.names,member)-1)
                self.fingerprint -= old[2]
        elif old is None or old[0] != difference:
            entry = self._entry(member,difference)
            if old is None:
                insort(self.names,member)
            else:
                self.fingerprint -= old[2]
            self.routes[member] = entry
            self.fingerprint += entry[2]
        self.fingerprint %= 2**256
        self.revision = revision

    def page(self, after, count, budget, *, sparse):
        routes = {}
        reply = {"routes":routes,"next":None}
        if sparse:
            # Unrelated admissions and edits do not change the effective revision.
            reply.update(sparse_routes=True,route_revision=digest(
                [self.base_digest,len(self.names),f"{self.fingerprint:064x}"]))
        size = len(canonical_json(reply).encode())
        start = bisect_right(self.names,after)
        names = self.names[start:start+count+1]
        if not sparse:
            first = bisect_right(self.defaults,after)
            names = list(islice(merge(names,self.defaults[first:first+count+1]),count+1))
        for index,member in enumerate(names[:count]):
            if member in self.routes:
                contact,length,_ = self.routes[member]
            else:
                contact = self.base_members[member]["contact"]
                length = len(canonical_json({member:contact}).encode())-2
            amount = length + bool(routes)
            cursor_bytes = len(canonical_json(member).encode()) - 4 if index+1 < len(names) else 0
            if routes and size + amount + cursor_bytes > budget:
                break
            size += amount
            routes[member] = contact
            after = member
        if len(routes) < len(names):
            reply["next"] = after
        return reply
