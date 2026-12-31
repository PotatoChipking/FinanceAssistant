"""竞价早盘票池 API：导入、锁定、手动执行与累计统计。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.core import auction_plan as core
from src.web.database import get_db
from src.web.models import AuctionPlan

router = APIRouter()


class HandoffBody(BaseModel):
    text: str = Field(max_length=400_000)
    remove_codes: list[str] = []


class RunBody(BaseModel):
    phase: str
    target_date: str
    notify: bool = False


@router.get("")
def get_plan(date: str | None = None, db: Session = Depends(get_db)) -> dict | None:
    """取某一天的票池与结论；不传日期取最近一份。"""
    query = db.query(AuctionPlan)
    plan = query.filter(AuctionPlan.target_date == date).first() if date else query.order_by(AuctionPlan.target_date.desc()).first()
    return core.serialize_plan(plan, core.snapshots_of(db, plan.id)) if plan else None


@router.get("/dates")
def list_dates(db: Session = Depends(get_db)) -> list[str]:
    return [d for (d,) in db.query(AuctionPlan.target_date).order_by(AuctionPlan.target_date.desc()).limit(60)]


@router.get("/stats")
def get_stats() -> dict:
    return core.stats()


@router.post("/preview")
def preview(body: HandoffBody) -> dict:
    """只解析校验，不保存。"""
    try:
        return core.public_payload(core.parse_handoff(body.text))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("")
def save(body: HandoffBody) -> dict:
    """保存并锁定。"""
    try:
        return core.save_plan(body.text, body.remove_codes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/run")
async def run(body: RunBody) -> dict:
    """手动补做一个阶段，默认不推送。"""
    try:
        return await core.run_phase(body.phase, target_date=body.target_date, notify=body.notify)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
