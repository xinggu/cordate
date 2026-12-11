"""Apply one membership change to the confirmed view preceding a decision."""
from cordate.errors import ResearchError
from cordate.util import digest


def admission_endpoint(change):
    """Extract one admission from a committed membership command in either stored format."""
    if not isinstance(change,dict) or change.get("kind") != "network_membership":
        return None
    joining = change.get("joining")
    proof = joining.get("ready_proof") if isinstance(joining,dict) else None
    body = proof.get("body") if isinstance(proof,dict) else None
    name = body.get("node_id") if isinstance(body,dict) else None
    if not isinstance(name,str):
        return None
    if "add" in change:
        entry = change["add"]
        if not isinstance(entry,dict) or entry.get("node_id") != name:
            return None
        epoch = change.get("epoch")
    else:
        view = change.get("view")
        if not isinstance(view,dict) or not isinstance(view.get("members"),dict):
            return None
        entry = view["members"].get(name)
        epoch = view.get("epoch")
    if (not isinstance(entry,dict) or not isinstance(entry.get("public_key"),str)
            or proof.get("public_key") != entry["public_key"] or not isinstance(entry.get("contact"),dict)
            or type(epoch) is not int or not 0 < epoch < 2**63):
        return None
    return epoch,name,entry


def membership_transition(old, command):
    old_members = (old or {}).get("members", {})
    if "view" in command:
        # Existing signatures bind the original full-view command byte for byte.
        view = command["view"]
        if (any(k in command for k in ("epoch","add","remove")) or not isinstance(view,dict)
                or not isinstance(view.get("members"),dict) or not view["members"]
                or old and view.get("epoch") != old["epoch"] + 1):
            raise ResearchError("invalid_membership","Invalid membership view")
        members = view["members"]
        added = members.keys() - old_members.keys()
        removed = old_members.keys() - members.keys()
        if old and (len(added) + len(removed) != 1 or
                    any(members[m] != old_members[m] for m in members.keys() & old_members.keys())):
            raise ResearchError("invalid_membership","Only one membership identity may be added or removed")
        return view, added, removed

    epoch = command.get("epoch")
    if not old or type(epoch) is not int or epoch != old["epoch"] + 1 or ("add" in command) == ("remove" in command):
        raise ResearchError("invalid_membership","Membership change must extend the current epoch once")
    adding = "add" in command
    entry = command["add" if adding else "remove"]
    if not isinstance(entry,dict) or set(entry) != {"node_id","public_key","contact"}:
        raise ResearchError("invalid_membership","Invalid member entry")
    member = entry["node_id"]
    if not isinstance(member,str) or not member:
        raise ResearchError("invalid_membership","Invalid member identity")
    endpoint = {"public_key":entry["public_key"],"contact":entry["contact"]}
    members = dict(old_members)
    if adding:
        if member in members or "departure" in command:
            raise ResearchError("invalid_membership","Membership addition requires a new member")
        members[member] = endpoint
        return {**old,"epoch":epoch,"members":members}, {member}, set()
    if members.get(member) != endpoint or len(members) == 1 or "joining" in command:
        raise ResearchError("invalid_membership","Departure must match the confirmed endpoint")
    del members[member]
    return {**old,"epoch":epoch,"members":members}, set(), {member}


def certifying_view(current, decision, historical=None):
    """Reconstruct the voting view and verify it against the signed candidate."""
    body = decision["candidate"]["body"]
    epoch = body["view_epoch"]
    if current["epoch"] == epoch:
        view = current
    else:
        envelope = body["command"]
        change = envelope.get("command", {})
        if (current["epoch"] != epoch + 1 or decision["outcome"] != "committed"
                or envelope.get("kind") != "control" or change.get("kind") != "network_membership"):
            raise ResearchError("view_conflict","Certificate does not precede the installed membership")
        if "view" in change:
            # Old signed membership commands did not carry the removed endpoint.
            view = historical
        else:
            if change.get("epoch") != current["epoch"] or ("add" in change) == ("remove" in change):
                raise ResearchError("view_conflict","Unexpected membership change in certificate")
            adding = "add" in change
            entry = change["add" if adding else "remove"]
            if not isinstance(entry,dict) or set(entry) != {"node_id","public_key","contact"} or not isinstance(entry["node_id"],str):
                raise ResearchError("view_conflict","Incomplete certified member entry")
            member = entry["node_id"]
            endpoint = {"public_key":entry["public_key"],"contact":entry["contact"]}
            members = dict(current["members"])
            if adding and members.get(member) == endpoint:
                del members[member]
            elif not adding and member not in members:
                members[member] = endpoint
            else:
                raise ResearchError("view_conflict","Installed member differs from certified change")
            view = {**current,"epoch":epoch,"members":members}
    if not isinstance(view,dict) or view.get("epoch") != epoch or digest(view) != body["view_digest"]:
        raise ResearchError("view_conflict","Membership does not match the certificate's original view digest")
    return view
