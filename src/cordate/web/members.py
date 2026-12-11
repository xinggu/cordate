"""Bounded workbench reads of the confirmed project member directory."""
from bisect import bisect_right
from functools import lru_cache

from cordate.node_info import display_names
from cordate.util import digest, new_id

PAGE_SIZE = 24


class WorkbenchMembers:
    def __init__(self, node):
        self.node = node
        self.membership = None
        self.label_key = None
        self.labels = {}
        self.ordered = ()
        self.version = None
        self.matches = lru_cache(maxsize=4)(self._matches)

    def refresh(self):
        network = self.node.network
        membership = network.membership_snapshot() if network else None
        own = self.node.local_profile()
        key = (self.node.config.node_id, own.get("display_name"), own.get("owner_name"),
               network.member_names_revision if network else None)
        if membership is not self.membership or key != self.label_key:
            if network:
                members = membership.view.get("members", {})
                self.labels = display_names(network.member_profiles(members, own=own), network.member_uids(members))
                self.ordered = membership.ordered_members
            else:
                self.ordered = (self.node.config.node_id,)
                self.labels = display_names({self.ordered[0]: own})
            self.matches.cache_clear()
            self.membership = membership
            self.label_key = key
            self.version = new_id("names")
        return own

    def _matches(self, search):
        return tuple(member for member in self.ordered if search in self.labels[member].casefold())

    def page(self, after, search, known):
        own = self.refresh()
        search = search.strip().casefold()
        members = self.matches(search) if search else self.ordered
        start = bisect_right(members, after)
        names = members[start:start + PAGE_SIZE]
        if self.node.network:
            entries = self.membership.view.get("members", {})
            selected = {member: entries[member] for member in names}
            profiles = self.node.network.member_profiles(selected, own=own)
            presence = self.node.network.presence(selected)
        else:
            profiles = {self.node.config.node_id: own}
            presence = {self.node.config.node_id: "online"}
        items = [{"id": member, "name": self.labels[member], "profile": profiles[member], "presence": presence[member]}
                 for member in names]
        end = start + len(items)
        page = {"items": items, "total": len(members), "start": start, "next": names[-1] if end < len(members) else None}
        version = digest(page)
        if version == known:
            return {"version": version, "unchanged": True}
        return {**page, "version": version}
