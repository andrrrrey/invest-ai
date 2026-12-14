"""Маршрут согласования контракта / приказа и полная история изменений."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...auth import get_current_user
from ...database import get_db
from ...models.project_change import ProjectChange
from ...models.user import User
from ...services import approval_roles, route_service
from .projects import get_accessible_project

router = APIRouter(prefix="/projects", tags=["approval-route"])

_STATUS_LABELS = {
    "draft": "Черновик",
    "pending_approval": "Отправлен на согласование",
    "approved": "Согласован",
    "rejected": "Отклонён",
    "rework_needed": "Возвращён на доработку",
}


class DecisionIn(BaseModel):
    decision: str  # approve | rework
    comment: Optional[str] = None
    nav_rate: Optional[float] = None


@router.get("/{project_id}/route")
def get_route(
    project_id: int,
    route: str = "contract",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if route not in route_service.ROUTES:
        raise HTTPException(status_code=400, detail="Неизвестный маршрут")
    project = get_accessible_project(project_id, db, current_user)
    return route_service.route_state(db, project, route, current_user)


@router.post("/{project_id}/route/steps/{step_id}/decision")
def decide_step(
    project_id: int,
    step_id: int,
    body: DecisionIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = get_accessible_project(project_id, db, current_user)
    from ...models.approval_step import ApprovalStep
    step = db.get(ApprovalStep, step_id)
    if step is None or step.project_id != project_id:
        raise HTTPException(status_code=404, detail="Этап согласования не найден")
    if body.decision == "rework" and not (body.comment or "").strip():
        raise HTTPException(status_code=400, detail="Укажите, что нужно доработать")
    route_service.decide(db, step_id, current_user, body.decision, body.comment, nav_rate=body.nav_rate)
    db.refresh(project)
    return route_service.route_state(db, project, step.route, current_user)


@router.get("/{project_id}/history")
def project_history(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Хронология: статусы, этапы согласования (отправка/решение), изменения полей."""
    project = get_accessible_project(project_id, db, current_user)
    return history_events(db, project)


@router.get("/{project_id}/pdf")
def contract_pdf(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """PDF-документ по контракту: паспорт, этапы, команда/доход, согласование, история."""
    from urllib.parse import quote
    from fastapi.responses import StreamingResponse
    from ...services.export_pdf import build_pdf
    from .export import _project_to_dict

    project = get_accessible_project(project_id, db, current_user)
    data = _project_to_dict(project)
    if (project.project_type or "") == "smart_contract":
        data["approval_route"] = route_service.route_state(db, project, "contract", current_user)
        data["history"] = history_events(db, project)
    buf = build_pdf([data], {}, "full", False, "", {}, "", current_user.full_name)
    kind = "Контракт" if (project.project_type or "") == "smart_contract" else "Проект"
    safe_name = "".join(ch for ch in (project.name or "") if ch.isalnum() or ch in " -_")[:60].strip()
    filename = f"{kind}_{project.id}" + (f"_{safe_name}" if safe_name else "") + ".pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=\"{kind.encode('ascii', 'ignore').decode() or 'contract'}_{project.id}.pdf\"; filename*=UTF-8''{quote(filename)}"},
    )


def history_events(db: Session, project) -> list:
    events = []
    if project.created_at:
        events.append({"ts": project.created_at.isoformat(), "kind": "created",
                       "title": "Создан", "by": None, "comment": None})
    for h in project.status_history or []:
        events.append({
            "ts": h.get("changed_at"), "kind": "status",
            "title": "Статус: " + _STATUS_LABELS.get(h.get("status"), h.get("status") or ""),
            "by": h.get("changed_by"), "comment": h.get("comment"),
        })
    for s in route_service.all_steps(db, project.id):
        role = approval_roles.ROLE_LABELS.get(s.role_key, s.role_key)
        what = "приказ" if s.route == "order" else "контракт"
        if s.sent_at:
            events.append({
                "ts": s.sent_at.isoformat(), "kind": "route_sent",
                "title": f"Отправлен на согласование ({what}): {role}",
                "by": s.assignee.full_name if s.assignee else None, "comment": None,
                "route": s.route, "cycle": s.cycle,
            })
        if s.decided_at:
            verdict = "согласовано" if s.status == "approved" else "возвращено на доработку"
            events.append({
                "ts": s.decided_at.isoformat(), "kind": "route_" + s.status,
                "title": f"{role}: {verdict}" + (" (приказ)" if s.route == "order" else ""),
                "by": s.decided_by.full_name if s.decided_by else None, "comment": s.comment,
                "route": s.route, "cycle": s.cycle,
            })
    changes = (
        db.query(ProjectChange)
        .filter(ProjectChange.project_id == project.id)
        .order_by(ProjectChange.created_at)
        .all()
    )
    for c in changes:
        events.append({
            "ts": c.created_at.isoformat() if c.created_at else None, "kind": "change",
            "title": f"Изменено: {c.label or c.field}",
            "by": c.user.full_name if c.user else None,
            "old": c.old_value, "new": c.new_value, "comment": None,
        })
    events.sort(key=lambda e: e["ts"] or "", reverse=True)
    return events


# ── Корректировка сумм на этапе согласования ─────────────────────────────────

class MilestoneAmountIn(BaseModel):
    index: int
    rewardRub: float


class TeamAmountIn(BaseModel):
    index: int
    coins: float


class ContractAmountsIn(BaseModel):
    milestones: list[MilestoneAmountIn] = []
    team: list[TeamAmountIn] = []
    fixedSalaryMonthly: Optional[float] = None
    variableTotal: Optional[float] = None
    comment: Optional[str] = None


def can_edit_amounts(db: Session, project, user: User) -> bool:
    """Суммы контракта на согласовании правят C&B (назначенный в ролях
    согласования) и CFO как администратор; «Менеджер плюс» — на любом этапе."""
    if (project.project_type or "") != "smart_contract":
        return False
    if approval_roles.is_manager_plus(db, user):
        return True
    if (project.status or "draft") != "pending_approval":
        return False
    return user.role == "cfo" or "cb" in approval_roles.roles_of(db, user)


def _recalc_leadership(scd: dict) -> None:
    """Пересчитать помесячную разбивку и итоги лидерского контракта."""
    ms = scd.get("milestones") or []
    salary = float(scd.get("fixedSalaryMonthly") or 0)
    months = []
    for row in scd.get("monthlyBreakdown") or []:
        row = dict(row)
        bonus = sum(float(m.get("rewardRub") or 0) for m in ms
                    if (m.get("deadline") or "")[:7] == row.get("key"))
        row.update({"bonus": bonus, "salary": salary, "total": salary + bonus})
        months.append(row)
    scd["monthlyBreakdown"] = months
    total_salary = salary * len(months)
    total_bonus = sum(float(m.get("rewardRub") or 0) for m in ms)
    grand = total_salary + total_bonus
    scd["leadershipTotals"] = {
        "numMonths": len(months), "totalSalary": total_salary, "totalBonus": total_bonus,
        "grand": grand, "avgMonthly": round(grand / (len(months) or 1)),
        "variableDiff": float(scd.get("variableTotal") or 0) - total_bonus,
    }


@router.patch("/{project_id}/contract-amounts")
def update_contract_amounts(
    project_id: int,
    body: ContractAmountsIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Правка сумм контракта, пока он на согласовании (без возврата на доработку).

    Меняются только суммы: вознаграждение по этапам (Coin пересчитываются по
    курсу контракта), Coin участников, оклад и переменная часть лидерского
    контракта. Каждое изменение пишется в историю контракта.
    """
    project = get_accessible_project(project_id, db, current_user)
    if not can_edit_amounts(db, project, current_user):
        raise HTTPException(
            status_code=403,
            detail="Править суммы контракта на согласовании может C&B, CFO или «Менеджер плюс»",
        )
    from ...services import change_log, audit_service

    scd = dict(project.smart_contract_data or {})
    leadership = scd.get("scType") == "leadership"
    milestones = [dict(m) for m in scd.get("milestones") or []]
    team = [dict(t) for t in scd.get("team") or []]
    rate = float(scd.get("navRate") or 0)

    for item in body.milestones:
        if not 0 <= item.index < len(milestones):
            raise HTTPException(status_code=400, detail=f"Нет этапа №{item.index + 1}")
        if item.rewardRub < 0:
            raise HTTPException(status_code=400, detail="Сумма не может быть отрицательной")
        m = milestones[item.index]
        m["rewardRub"] = item.rewardRub
        m["bonusRub"] = item.rewardRub
        m["coins"] = 0 if leadership or not rate else round(item.rewardRub / rate)
    for item in body.team:
        if not 0 <= item.index < len(team):
            raise HTTPException(status_code=400, detail=f"Нет участника №{item.index + 1}")
        if item.coins < 0:
            raise HTTPException(status_code=400, detail="Coin не могут быть отрицательными")
        team[item.index]["coins"] = round(item.coins)

    if not leadership:
        total = sum(float(m.get("coins") or 0) for m in milestones)
        distributed = sum(float(t.get("coins") or 0) for t in team)
        if distributed > total:
            raise HTTPException(
                status_code=400,
                detail=f"Распределено участникам {distributed:,.0f} Coin — больше, "
                       f"чем по этапам ({total:,.0f}). Уменьшите доли или увеличьте суммы.".replace(",", " "),
            )
        scd["totalCoins"] = total

    for key in ("fixedSalaryMonthly", "variableTotal"):
        value = getattr(body, key)
        if value is not None:
            if value < 0:
                raise HTTPException(status_code=400, detail="Сумма не может быть отрицательной")
            scd[key] = value

    before = change_log.snapshot(project)
    scd["milestones"] = milestones
    scd["team"] = team
    if leadership:
        _recalc_leadership(scd)
    project.smart_contract_data = scd
    changes = change_log.diff(project, before)
    for field, label, old, new in changes:
        change_log.log(db, project.id, current_user.id, field, label, old, new)
    changed = len(changes)
    comment = (body.comment or "").strip()
    if changed and comment:
        change_log.log(db, project.id, current_user.id, "amounts_comment",
                       "Комментарий к правке сумм", None, comment)
    db.commit()
    db.refresh(project)
    if changed:
        audit_service.log_event(
            action="contract.amounts.update", actor_type="user", actor_id=str(current_user.id),
            target_type="project", target_id=str(project.id), meta={"changes": changed}, db=db,
        )
        # Согласующие (и уже согласовавшие) видят, что суммы изменились.
        from .projects import _after_edit_after_decision, _after_edit_on_approval
        if project.status == "pending_approval":
            _after_edit_on_approval(db, project, current_user, changes)
        elif project.status in ("approved", "rejected"):
            _after_edit_after_decision(db, project, current_user, changes)
        db.refresh(project)
    return {"smart_contract_data": project.smart_contract_data, "changes": changed}
