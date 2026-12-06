"""ServiceNow customer exclusion: the per-user customer list and the manual corrections to its result."""
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core import sn_exclusions
from app.core.auth import require_user
from app.core.db import User
from app.core.settings import _set_user_setting

from .common import _load_model_setting

router = APIRouter()

_EXCLUSIONS_KEY = "servicenow_exclusions"
_MAX_ENTRIES = 500
_MAX_NAME_LEN = 100
_MAX_ALIASES = 30
_MAX_OVERRIDES = 5000
_OVERRIDE_DAYS = 90
_MAX_SAMPLES = 200
_MAX_IMPORT_CHARS = 100_000
_CATEGORY_ORDER = {c: i for i, c in enumerate(sn_exclusions.CATEGORIES)}


class SnOverride(BaseModel):
    number: str
    # keep: the rule excluded it but it should count; exclude: the rule kept it but it should not count
    action: Literal["keep", "exclude"]
    at: str = ""


class SnEntry(BaseModel):
    name: str = ""
    aliases: list[str] = []
    category: str = ""


class SnExclusions(BaseModel):
    enabled: bool = True
    entries: list[SnEntry] = []
    # The list before the last import, for undoing it
    previous_entries: list[SnEntry] = []
    overrides: list[SnOverride] = []
    # Lists of `name | alias | @category` lines, how the customers used to be saved: read once, then replaced
    terms: list[str] = []
    previous_terms: list[str] = []


def _entry_models(items) -> list[SnEntry]:
    return [SnEntry(**sn_exclusions.entry_dict(e)) for e in sn_exclusions.parse_entries(items)]


def _migrate(cfg: SnExclusions) -> SnExclusions:
    if not cfg.entries and cfg.terms:
        cfg.entries = _entry_models(cfg.terms)
    if not cfg.previous_entries and cfg.previous_terms:
        cfg.previous_entries = _entry_models(cfg.previous_terms)
    cfg.terms, cfg.previous_terms = [], []
    return cfg


def _default() -> SnExclusions:
    return SnExclusions(terms=list(sn_exclusions.DEFAULT_TERMS))


def _load(user_id: str) -> SnExclusions:
    return _migrate(_load_model_setting(user_id, _EXCLUSIONS_KEY, SnExclusions, _default))


def _view(cfg: SnExclusions) -> dict:
    """The config as the screen needs it: with, per entry, the derived aliases and the warnings."""
    entries = [e.model_dump() for e in cfg.entries]
    return {**cfg.model_dump(exclude={"terms", "previous_terms"}), "analysis": sn_exclusions.analyze(entries)}


def load_active_terms(user_id: str) -> list[dict]:
    """The customers the worker should exclude by; empty when the exclusion is off."""
    cfg = _load(user_id)
    return [e.model_dump() for e in cfg.entries] if cfg.enabled else []


def _clean_entries(items: list[SnEntry]) -> list[SnEntry]:
    entries = sn_exclusions.parse_entries([e.model_dump() for e in items])
    if (
        len(entries) > _MAX_ENTRIES
        or any(len(e.name) > _MAX_NAME_LEN or len(e.aliases) > _MAX_ALIASES for e in entries)
        or any(len(a) > _MAX_NAME_LEN for e in entries for a in e.aliases)
    ):
        raise HTTPException(
            status_code=400,
            detail=f"最多 {_MAX_ENTRIES} 个客户，每个客户最多 {_MAX_ALIASES} 个别名，名字和别名都不超过 {_MAX_NAME_LEN} 个字符",
        )
    entries.sort(key=lambda e: (_CATEGORY_ORDER.get(e.category, len(_CATEGORY_ORDER)), sn_exclusions.normalize(e.name)))
    return [SnEntry(**sn_exclusions.entry_dict(e)) for e in entries]


def _clean(cfg: SnExclusions) -> SnExclusions:
    cfg = _migrate(cfg)
    entries = _clean_entries(cfg.entries)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=_OVERRIDE_DAYS)
    kept: dict[str, SnOverride] = {}
    for o in cfg.overrides:
        number = o.number.strip()
        if not number or len(number) > 40:
            continue
        stamp = o.at
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except ValueError:
            stamp, when = now.isoformat(), now
        if when >= cutoff:
            kept[number] = SnOverride(number=number, action=o.action, at=stamp)
    overrides = list(kept.values())[-_MAX_OVERRIDES:]
    return SnExclusions(
        enabled=cfg.enabled, entries=entries, previous_entries=_clean_entries(cfg.previous_entries), overrides=overrides,
    )


def _save(user_id: str, cfg: SnExclusions) -> SnExclusions:
    _set_user_setting(user_id, _EXCLUSIONS_KEY, cfg.model_dump_json(exclude={"terms", "previous_terms"}))
    return cfg


@router.get("/api/servicenow/exclusions")
def get_exclusions(user: User = Depends(require_user)) -> dict:
    return _view(_load(user.id))


@router.post("/api/servicenow/exclusions")
def save_exclusions(body: SnExclusions, user: User = Depends(require_user)) -> dict:
    return _view(_save(user.id, _clean(body)))


class SnEntries(BaseModel):
    entries: list[SnEntry] = []


@router.post("/api/servicenow/exclusions/preview")
def preview_exclusions(body: SnEntries, user: User = Depends(require_user)) -> list[dict]:
    """Derived aliases and warnings for each entry as edited on screen (same order, nothing is saved)."""
    return sn_exclusions.analyze([e.model_dump() for e in body.entries[:_MAX_ENTRIES]])


class SnExclusionText(BaseModel):
    text: str = ""


@router.post("/api/servicenow/exclusions/parse")
def parse_exclusion_text(body: SnExclusionText, user: User = Depends(require_user)) -> list[SnEntry]:
    """Entries from lines of `name | alias | @category`, or pasted `name<TAB>category` rows."""
    if len(body.text) > _MAX_IMPORT_CHARS:
        raise HTTPException(status_code=400, detail="文本太长")
    lines = [ln for ln in body.text.splitlines() if ln.strip()]
    return _entry_models(sn_exclusions.parse_entry(ln, bare_category=True) for ln in lines)


class SnExclusionTest(BaseModel):
    entries: list[SnEntry] = []
    samples: list[str] = []


@router.post("/api/servicenow/exclusions/test")
def test_exclusions(body: SnExclusionTest, user: User = Depends(require_user)) -> list[dict]:
    """Classify pasted short descriptions with the given customers, without touching ServiceNow."""
    samples = [s for s in (x.strip() for x in body.samples) if s][:_MAX_SAMPLES]
    return sn_exclusions.classify([{"short_description": s} for s in samples], [e.model_dump() for e in body.entries])


class SnExclusionImport(BaseModel):
    entries: list[SnEntry] = []
    text: str = ""


@router.post("/api/servicenow/exclusions/import")
def import_exclusions(body: SnExclusionImport, user: User = Depends(require_user)) -> dict:
    """Compare a pasted customer list with the given entries: same customer, only new, only current."""
    if len(body.text) > _MAX_IMPORT_CHARS:
        raise HTTPException(status_code=400, detail="粘贴的名单太长")
    return sn_exclusions.diff_lists([e.model_dump() for e in body.entries], body.text)


class SnExclusionAlias(BaseModel):
    name: str
    alias: str


@router.post("/api/servicenow/exclusions/alias")
def add_exclusion_alias(body: SnExclusionAlias, user: User = Depends(require_user)) -> dict:
    """Teach the list another way of writing a customer (from a review of a ticket)."""
    cfg = _load(user.id)
    updated = sn_exclusions.add_alias([e.model_dump() for e in cfg.entries], body.name, body.alias)
    cfg.entries = [SnEntry(**sn_exclusions.entry_dict(e)) for e in updated]
    return _view(_save(user.id, _clean(cfg)))
