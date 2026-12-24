"""Typed plan operations and the dedup planner. Pure (no IO)."""
from collections import defaultdict
from dataclasses import dataclass, field

from . import identity, models


@dataclass
class DeleteOp:
    """Soft-delete an exact-duplicate loser. payload kept for record only."""
    item_id: str
    payload: dict
    destructive: bool = field(default=True, init=False)

    def inverse(self) -> dict:
        return {"action": "restore", "item_id": self.item_id}


@dataclass
class MergeOp:
    """Keep keep_id with unioned uris (+merged notes); soft-delete each drop_id."""
    keep_id: str
    drop_ids: list
    uris: list
    keep_before: dict                         # pre-edit snapshot of keep, for undo
    destructive: bool = field(default=True, init=False)

    def inverse(self) -> dict:
        return {"action": "edit", "item_id": self.keep_id, "item": self.keep_before,
                "restore_ids": list(self.drop_ids)}


@dataclass
class ClearPersonalDupOp:
    """Soft-delete a PERSONAL login that is identical to an org item (org is authoritative).
    Org data is never touched; only the redundant personal copy is removed."""
    item_id: str
    payload: dict
    destructive: bool = field(default=True, init=False)

    def inverse(self) -> dict:
        return {"action": "restore", "item_id": self.item_id}


def reused_passwords(items: list[dict]) -> set[str]:
    """Passwords used on >1 distinct domain. Computed over the FULL item set so a
    preserved/passkey item sharing a password still triggers a flag on its twin."""
    pw_domains: dict[str, set[str]] = defaultdict(set)
    for e in items:
        if not models.is_login(e):
            continue
        login = e["login"]
        pw = login.get("password")
        if not (pw and isinstance(pw, str) and pw.strip()):
            continue
        for u in (login.get("uris") or []):
            pw_domains[pw.strip()].add(identity.normalize_uri(u.get("uri")))
    return {pw for pw, doms in pw_domains.items() if len(doms) > 1}


@dataclass
class Plan:
    ops: list = field(default_factory=list)
    preserved_ids: set = field(default_factory=set)
    kept_ids: set = field(default_factory=set)            # group winners we kept/edited
    flagged_passkey_ids: set = field(default_factory=set)
    flagged_guard_ids: set = field(default_factory=set)

    @property
    def gated_ops(self):
        return [o for o in self.ops if o.destructive]

    def removed_ids(self) -> set:
        out = set()
        for o in self.ops:
            if isinstance(o, (DeleteOp, ClearPersonalDupOp)):
                out.add(o.item_id)
            elif isinstance(o, MergeOp):
                out.update(o.drop_ids)
        return out

    def check_invariant(self, input_ids: set) -> bool:
        """Cornerstone 4: nothing silently lost.
        (a) we only removed inputs; (b) every input is accounted for as
        removed, preserved, or a kept group-winner."""
        removed = self.removed_ids()
        accounted = self.preserved_ids | self.kept_ids | removed
        return removed <= input_ids and input_ids <= accounted


def build_dedup_plan(items: list[dict], folders: list[dict], org_reference: list | None = None) -> Plan:
    p = Plan()
    reused = reused_passwords(items)                       # keeper-scoring only (prefer unique pw)

    dedup_input = []
    for it in items:
        if models.is_login(it) and models.has_passkey(it):
            p.preserved_ids.add(it["id"])
            p.flagged_passkey_ids.add(it["id"])
            p.flagged_guard_ids.add(it["id"])
        elif models.item_type(it) == 5:
            p.preserved_ids.add(it["id"])
            p.flagged_guard_ids.add(it["id"])
        elif models.is_login(it) and models.has_uris(it):
            dedup_input.append(it)
        else:                                              # non-login / no-URI login / unknown
            p.preserved_ids.add(it["id"])

    for group in identity.group_logins_dedup(dedup_input).values():
        if len(group) == 1:
            kept = group[0]
        else:
            # Pure-delete is only safe when merging would change nothing: every member shares the same
            # URI set, custom fields, notes, TOTP seed and password (timestamps are irrelevant —
            # identical dates do NOT imply identical content). Otherwise MERGE so no unique URI/note/
            # field is ever lost. A differing password keeps a group out of this shortcut so the older
            # credential is preserved (de-emphasized in a field) instead of being dropped like before.
            # Members that differ only in URI match rules keep the same survivor but MERGE their rules.
            def _content(e):
                login = e["login"]
                return (frozenset(u["uri"] for u in (login.get("uris") or []) if u.get("uri")),
                        tuple(sorted((str(f.get("name")), str(f.get("value")), str(f.get("type")))
                                     for f in (e.get("fields") or []))),
                        (e.get("notes") or "").strip(),
                        login.get("totp"),
                        login.get("password") or "")
            identical_content = len({_content(e) for e in group}) == 1
            identical_matches = all(identity.merge_uri_matches([e]) == identity.merge_uri_matches(group[:1])
                                    for e in group)
            if identical_content and identical_matches:
                kept = group[0]
                for e in group[1:]:
                    p.ops.append(DeleteOp(item_id=e["id"], payload=e))
            else:                                          # variants -> merge uris+notes into best
                kept = group[0] if identical_content else identity.pick_best(group, reused)
                losers = [e for e in group if e["id"] != kept["id"]]
                p.ops.append(MergeOp(keep_id=kept["id"], drop_ids=[e["id"] for e in losers],
                                     uris=identity.merge_uris(group), keep_before=kept))
        p.kept_ids.add(kept["id"])

    # cross-boundary: clear personal logins that already exist in an org (org authoritative,
    # read-only). Applies to surviving personal logins (group winners), never to org items.
    if org_reference:
        org_fps = {identity.fingerprint(o) for o in org_reference
                   if models.is_login(o) and models.has_uris(o)}
        by_id = {it["id"]: it for it in items}
        for kid in list(p.kept_ids):
            it = by_id.get(kid)
            if it and models.is_login(it) and models.has_uris(it) and identity.fingerprint(it) in org_fps:
                p.ops.append(ClearPersonalDupOp(item_id=kid, payload=it))
                p.kept_ids.discard(kid)
    return p
