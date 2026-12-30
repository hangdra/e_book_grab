"""Small in-process rendezvous for explicit quality-review commits.
No GPU operation or normal encoder path takes this lock. Exactly one synthesis
owner consumes each ledger's notification; API threads only publish immutable events.
"""
from __future__ import annotations
import threading,weakref
from collections import deque

gate=threading.RLock()
_ledgers=weakref.WeakSet()
_active=None

def attach(ledger):
    with gate:
        ledger.manual_inbox=deque()
        ledger.manual_events={}
        ledger.manual_epoch=0
        ledger.manual_version=0
        _ledgers.add(ledger)

def set_active(ledger):
    global _active
    with gate:
        ledger.regen_requests=[]
        _active=ledger

def reserve_request():
    # Caller holds gate through commit and registration.
    if _active is None:
        raise RuntimeError("批次已结束，请重新提交")
    return _active.regen_requests

def clear_active(ledger):
    global _active
    with gate:
        if _active is ledger:_active=None

def active():
    with gate:return _active is not None

def publish(cp,ident,asset,hard_key=None):
    key=(cp["owner"],cp["generation"],tuple(ident))
    event=dict(asset_id=asset,identity=key,hard_key=hard_key,scope=cp["scope"])
    with gate:
        for ledger in list(_ledgers):
            ledger.manual_events[key]=event
            ledger.manual_inbox.append(event)
            ledger.manual_epoch+=1

def sync(ledger):
    """Called only by current synthesis state owner, never by HTTP thread."""
    with gate:
        if not ledger.manual_inbox:return False
        while ledger.manual_inbox:
            e=ledger.manual_inbox.popleft()
            key=e["identity"];hard=e["hard_key"]
            if hard in ledger.rows:
                if hard in ledger.matched:
                    if not hasattr(ledger,"soft_finalized_unreported"):ledger.soft_finalized_unreported=set()
                    ledger.soft_finalized_unreported.add(key)
                ledger.rows.pop(hard,None);ledger.matched.discard(hard)
                group=ledger.group_id(hard);members=ledger.by_group.get(group)
                if members:
                    members.discard(hard)
                    if not members:ledger.by_group.pop(group,None)
            pending=getattr(ledger,"soft_pending_ids",set())
            if key in pending:
                pending.discard(key)
                ledger.soft_finalized_unreported.add(key)
            for family,members in list(getattr(ledger,"soft_members",{}).items()):
                members.pop(key,None)
                if not members:ledger.soft_members.pop(family,None)
            for source,req in list(getattr(ledger,"soft_source_map",{}).items()):
                cp=req["checkpoint"];ident=(cp["owner"],cp["generation"],tuple(req["ident"]))
                if ident==key:ledger.soft_source_map.pop(source,None)
        ledger.manual_version=ledger.manual_epoch
        return True

