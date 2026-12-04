"""ServiceNow customer exclusion: the per-user name list and the manual corrections to its result."""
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
_MAX_TERMS = 500
_MAX_TERM_LEN = 100
_MAX_OVERRIDES = 5000
_OVERRIDE_DAYS = 90
_MAX_SAMPLES = 200


class SnOverride(BaseModel):
    number: str
    # keep: the rule excluded it but it should count; exclude: the rule kept it but it should not count
    action: Literal["keep", "exclude"]
    at: str = ""


class SnExclusions(BaseModel):
    enabled: bool = True
    terms: list[str] = []
    overrides: list[SnOverride] = []


def _default() -> SnExclusions:
    return SnExclusions(terms=list(sn_exclusions.DEFAULT_TERMS))


def _load(user_id: str) -> SnExclusions:
    return _load_model_setting(user_id, _EXCLUSIONS_KEY, SnExclusions, _default)


def load_active_terms(user_id: str) -> list[str]:
    """The names the worker should exclude by; empty when the exclusion is off."""
    cfg = _load(user_id)
    return sn_exclusions.clean_terms(cfg.terms) if cfg.enabled else []


def _clean(cfg: SnExclusions) -> SnExclusions:
    terms = sn_exclusions.clean_terms(cfg.terms)
    if len(terms) > _MAX_TERMS or any(len(t) > _MAX_TERM_LEN for t in terms):
        raise HTTPException(status_code=400, detail=f"最多 {_MAX_TERMS} 个客户名，每个不超过 {_MAX_TERM_LEN} 个字符")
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
    return SnExclusions(enabled=cfg.enabled, terms=terms, overrides=overrides)


@router.get("/api/servicenow/exclusions")
def get_exclusions(user: User = Depends(require_user)) -> SnExclusions:
    return _load(user.id)


@router.post("/api/servicenow/exclusions")
def save_exclusions(body: SnExclusions, user: User = Depends(require_user)) -> SnExclusions:
    cfg = _clean(body)
    _set_user_setting(user.id, _EXCLUSIONS_KEY, cfg.model_dump_json())
    return cfg


class SnExclusionTest(BaseModel):
    terms: list[str] = []
    samples: list[str] = []


@router.post("/api/servicenow/exclusions/test")
def test_exclusions(body: SnExclusionTest, user: User = Depends(require_user)) -> list[dict]:
    """Classify pasted short descriptions with the given names, without touching ServiceNow."""
    samples = [s for s in (x.strip() for x in body.samples) if s][:_MAX_SAMPLES]
    return sn_exclusions.classify([{"short_description": s} for s in samples], body.terms)
