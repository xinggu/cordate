"""Local read models for confirmed membership and heartbeat directory replies."""

from dataclasses import dataclass
from functools import cached_property
import json

from cordate.config.loader import FrozenDict, freeze
from cordate.util import canonical_json, digest

DIRECTORY_PAGE_MEMBERS = 128
DIRECTORY_INLINE_BYTES = 1024 * 1024
DIRECTORY_PAGES_PER_PROBE = 4


@dataclass(frozen=True)
class Membership:
    view: dict
    digest: str

    @cached_property
    def ordered_members(self):
        return tuple(sorted(self.view.get("members", {})))

    @property
    def page_count(self):
        return (len(self.view.get("members", {})) + DIRECTORY_PAGE_MEMBERS - 1) // DIRECTORY_PAGE_MEMBERS

    def page_members(self, index):
        start = index * DIRECTORY_PAGE_MEMBERS
        return self.ordered_members[start:start + DIRECTORY_PAGE_MEMBERS]

    @cached_property
    def member_offsets(self):
        return {name: offset for offset, name in enumerate(self.ordered_members)}

    def page_index(self, member):
        offset = self.member_offsets.get(member)
        return None if offset is None else offset // DIRECTORY_PAGE_MEMBERS

    @cached_property
    def members_by_key(self):
        indexed = {}
        for name, member in self.view["members"].items():
            indexed.setdefault(member["public_key"], []).append(name)
        return indexed

    def same_member(self, previous, name):
        current = self.view["members"].get(name)
        old = previous.view["members"].get(name)
        return current is not None and old is not None and current["public_key"] == old["public_key"]

    def same_page(self, previous, index):
        names = self.page_members(index)
        if names != previous.page_members(index):
            return False
        return all(self.same_member(previous, name) for name in names)


class MembershipCache:
    def __init__(self, store):
        self.store = store
        self.revision = None
        self.current = None
        # The token changes in the same transaction as the view, including
        # checkpoint installs and writes made through a different connection.
        with store.transaction():
            for event, condition in (
                ("INSERT", "NEW.key='network_view'"),
                ("DELETE", "OLD.key='network_view'"),
                ("UPDATE", "OLD.key='network_view' OR NEW.key='network_view'"),
            ):
                store.db.execute(f"""CREATE TRIGGER IF NOT EXISTS membership_revision_{event}
                    AFTER {event} ON shared WHEN {condition} BEGIN
                    INSERT INTO local(namespace,key,value) VALUES('membership_cache','revision',json_quote(hex(randomblob(16))))
                    ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value;
                    END""")
            store.db.execute("""INSERT OR IGNORE INTO local(namespace,key,value)
                VALUES('membership_cache','revision',json_quote(hex(randomblob(16))))""")

    def read(self):
        with self.store.lock:
            revision, body = self.store.db.execute("""WITH stamp(revision) AS MATERIALIZED
                (SELECT (SELECT value FROM local WHERE namespace='membership_cache' AND key='revision'))
                SELECT revision, CASE WHEN revision IS NULL OR revision IS NOT ?
                    THEN (SELECT value FROM shared WHERE key='network_view') END FROM stamp""",
                (self.revision,)).fetchone()
            if revision is None or revision != self.revision:
                view = freeze(json.loads(body) if body is not None else {})
                self.current = Membership(view, digest(view))
                self.revision = revision
            return self.current


DIRECTORY_FIELDS = ("presence", "member_profiles", "member_uids")
_EMPTY_SIZE = len(canonical_json(dict.fromkeys(DIRECTORY_FIELDS, {})).encode())


@dataclass(frozen=True)
class DirectoryPage:
    contents: dict
    digest: str
    size: int
    until: float

    @classmethod
    def build(cls, contents, until, previous):
        # A renewed lease can move the deadline without changing any wire data.
        if previous and contents == previous.contents:
            return cls(previous.contents, previous.digest, previous.size, until)
        encoded = canonical_json(contents).encode()
        return cls(freeze(contents), digest(encoded), len(encoded), until)


@dataclass(frozen=True)
class HeartbeatDirectory:
    membership: Membership
    since: float
    until: float
    pages: tuple
    capacity: int

    @classmethod
    def refresh(cls, membership, now, previous, changed_members, build_page):
        if previous and (previous.capacity != DIRECTORY_PAGE_MEMBERS or now < previous.since):
            previous = None
        if previous and previous.membership is membership and not changed_members and now < previous.until:
            return previous
        dirty = {membership.page_index(member) for member in changed_members}
        pages = []
        for index in range(membership.page_count):
            page = previous.pages[index] if previous and index < len(previous.pages) else None
            if page and previous.membership is not membership and not membership.same_page(previous.membership, index):
                page = None
            if page is None or index in dirty or now >= page.until:
                contents, until = build_page(membership.page_members(index))
                page = DirectoryPage.build(contents, until, page)
            pages.append(page)
        return cls(membership, now, min((p.until for p in pages), default=float("inf")),
                   tuple(pages), DIRECTORY_PAGE_MEMBERS)

    def page(self, index):
        return self.pages[index].contents

    def page_for(self, member):
        offset = self.membership.member_offsets.get(member)
        return self.page(offset // self.capacity) if offset is not None else None

    @cached_property
    def contents(self):
        if len(self.pages) == 1:
            return self.page(0)
        return FrozenDict({field: FrozenDict({name: value for page in self.pages
                                             for name, value in page.contents[field].items()})
                           for field in DIRECTORY_FIELDS})

    @cached_property
    def size(self):
        # Joining nonempty pages removes one envelope and adds a comma per map.
        count = len(self.pages)
        if not count:
            return _EMPTY_SIZE
        duplicate_bytes = (count - 1) * (_EMPTY_SIZE - len(DIRECTORY_FIELDS))
        return sum(p.size for p in self.pages) - duplicate_bytes

    @cached_property
    def page_digests(self):
        return tuple(page.digest for page in self.pages)

    @cached_property
    def digest(self):
        return digest(self.page_digests)
