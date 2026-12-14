"""Маршруты согласования.

* ``contract`` — смарт-контракты (Coin): C&B, заказчик(и) (согласование
  потребности), казначей системы Coin (курс и включение в резерв),
  финансовый директор. Лидерские контракты (в рублях) идут без казначея
  Coin, но с менеджером по премии. Если в контракте несколько заказчиков,
  этап создаётся на каждого.

  Согласование **веерное** (параллельное): при отправке все согласующие
  получают уведомление сразу, контракт согласован, когда согласовали все.
  «На доработку» возвращает контракт автору, но уже принятые согласования
  сохраняются: после исправления повторно решают только те, кто вернул
  контракт или ещё не успел принять решение.
* ``order`` — проект приказа (ЛНА): C&B → юрист → CEO, строго по очереди;
  «На доработку» закрывает цикл, после исправления маршрут идёт заново.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Callable, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from ..models.approval_step import ApprovalStep
from ..models.project import Project
from ..models.user import User
from . import approval_roles, audit_service, change_log, links, mattermost_service
from .contract_notifications import card_url, notify_user

logger = logging.getLogger("hermes.route")

ROUTES: Dict[str, List[str]] = {
    "contract": ["cb", "customer", "treasurer", "cfo"],
    "order": ["cb", "lawyer", "ceo"],
}

# Лидерский контракт — в рублях, казначей Coin не участвует.
LEADERSHIP_CONTRACT_ROUTE: List[str] = ["cb", "customer", "bonus_manager", "cfo"]

ROUTE_TITLES = {
    "contract": "Согласование контракта",
    "order": "Согласование проекта приказа",
}

STEP_HINTS = {
    ("contract", "cb"): "Проверка условий вознаграждения",
    ("contract", "customer"): "Согласование потребности",
    ("contract", "treasurer"): "Согласование курса и включение в резерв",
    ("contract", "bonus_manager"): "Проверка премиальной части",
    ("contract", "cfo"): "Финальное согласование",
    ("order", "cb"): "Проверка проекта приказа",
    ("order", "lawyer"): "Юридическая проверка",
    ("order", "ceo"): "Подписание",
}

OPEN_STATUSES = ("waiting", "active")

# Маршруты с веерным (параллельным) согласованием.
PARALLEL_ROUTES = frozenset({"contract"})


def is_parallel(route: str) -> bool:
    return route in PARALLEL_ROUTES

# Хуки завершения маршрута: (db, project, actor, comment) -> None
_ON_COMPLETE: Dict[str, Callable] = {}
_ON_REWORK: Dict[str, Callable] = {}


def register_hooks(route: str, *, on_complete: Callable = None, on_rework: Callable = None) -> None:
    if on_complete:
        _ON_COMPLETE[route] = on_complete
    if on_rework:
        _ON_REWORK[route] = on_rework


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _anchor(route: str) -> str:
    return "order" if route == "order" else "approval"


def route_roles(project: Project, route: str) -> List[str]:
    """Роли маршрута с учётом вида контракта."""
    if route == "contract":
        from .contract_utils import sc_type_of
        if sc_type_of(project) == "leadership":
            return list(LEADERSHIP_CONTRACT_ROUTE)
    return list(ROUTES[route])


def customer_ids(project: Project) -> List[int]:
    """Заказчики контракта (``customerUserIds``; старые — ``customerUserId``)."""
    scd = project.smart_contract_data or {}
    raw = scd.get("customerUserIds")
    if not isinstance(raw, list) or not raw:
        raw = [scd.get("customerUserId")]
    out: List[int] = []
    for uid in raw:
        try:
            uid = int(uid)
        except (TypeError, ValueError):
            continue
        if uid and uid not in out:
            out.append(uid)
    return out


def resolve_customers(db: Session, project: Project) -> List[User]:
    users = [db.get(User, uid) for uid in customer_ids(project)]
    return [u for u in users if u is not None and u.is_active]


def resolve_assignee(db: Session, project: Project, role_key: str) -> Optional[User]:
    if role_key == "customer":
        customers = resolve_customers(db, project)
        return customers[0] if customers else None
    return approval_roles.user_for(db, role_key)


def route_plan(db: Session, project: Project, route: str) -> List[tuple]:
    """Этапы маршрута по порядку: ``[(role_key, User | None), ...]``.
    Роль «заказчик» разворачивается в этап на каждого заказчика."""
    plan = []
    for role_key in route_roles(project, route):
        if role_key == "customer":
            customers = resolve_customers(db, project)
            plan.extend(("customer", u) for u in customers or [None])
        else:
            plan.append((role_key, resolve_assignee(db, project, role_key)))
    return plan


def steps_of(db: Session, project_id: int, route: str, cycle: Optional[int] = None) -> List[ApprovalStep]:
    q = db.query(ApprovalStep).filter(ApprovalStep.project_id == project_id, ApprovalStep.route == route)
    if cycle is None:
        cycle = current_cycle(db, project_id, route)
    return q.filter(ApprovalStep.cycle == cycle).order_by(ApprovalStep.order_index).all()


def current_cycle(db: Session, project_id: int, route: str) -> int:
    last = (
        db.query(ApprovalStep.cycle)
        .filter(ApprovalStep.project_id == project_id, ApprovalStep.route == route)
        .order_by(ApprovalStep.cycle.desc())
        .first()
    )
    return last[0] if last else 0


def active_steps(db: Session, project_id: int, route: str) -> List[ApprovalStep]:
    """Этапы, ожидающие решения (в веерном маршруте — все нерешённые)."""
    return (
        db.query(ApprovalStep)
        .filter(ApprovalStep.project_id == project_id, ApprovalStep.route == route,
                ApprovalStep.status == "active")
        .order_by(ApprovalStep.cycle, ApprovalStep.order_index)
        .all()
    )


def active_step(db: Session, project_id: int, route: str) -> Optional[ApprovalStep]:
    steps = active_steps(db, project_id, route)
    return steps[0] if steps else None


def approved_assignee_ids(db: Session, project_id: int, route: str) -> List[int]:
    """Кто уже согласовал в текущем цикле."""
    cycle = current_cycle(db, project_id, route)
    if not cycle:
        return []
    return [s.assignee_id for s in steps_of(db, project_id, route, cycle)
            if s.status == "approved" and s.assignee_id]


def pending_label(db: Session, project_id: int, route: str) -> Optional[str]:
    """«Роль: ФИО» ожидающих решения согласующих (для реестров и BI)."""
    parts = [
        f"{approval_roles.ROLE_LABELS.get(s.role_key, s.role_key)}: "
        f"{s.assignee.full_name if s.assignee else '—'}"
        for s in active_steps(db, project_id, route)
    ]
    return "; ".join(parts) or None


def cancel_open(db: Session, project_id: int, route: str) -> int:
    """Закрыть незавершённые этапы маршрута (отзыв, решение в обход маршрута)."""
    open_steps = (
        db.query(ApprovalStep)
        .filter(ApprovalStep.project_id == project_id, ApprovalStep.route == route,
                ApprovalStep.status.in_(OPEN_STATUSES))
        .all()
    )
    for s in open_steps:
        s.status = "cancelled"
    return len(open_steps)


def validate_route(db: Session, project: Project, route: str) -> List[tuple]:
    """Проверить, что на все роли маршрута назначены сотрудники."""
    plan = route_plan(db, project, route)
    missing = [approval_roles.ROLE_LABELS[role_key] for role_key, u in plan if u is None]
    if missing:
        hint = " (выберите заказчика в контракте)" if "Заказчик" in missing else ""
        raise HTTPException(
            status_code=400,
            detail="Не назначены согласующие: " + ", ".join(missing) + hint
                   + ". Роли согласования задаются в Настройках.",
        )
    return plan


def start_route(db: Session, project: Project, route: str, actor: User,
                *, attachment_id: Optional[int] = None) -> List[ApprovalStep]:
    """Запустить новый цикл маршрута.

    Последовательный маршрут: активен первый этап. Веерный: активны все этапы
    сразу; согласования из предыдущего цикла, закрытого возвратом на
    доработку, переносятся (тот же согласующий на той же роли повторно не
    решает)."""
    plan = validate_route(db, project, route)
    cancel_open(db, project.id, route)
    prev_cycle = current_cycle(db, project.id, route)
    carried: Dict[tuple, ApprovalStep] = {}
    if is_parallel(route) and prev_cycle:
        prev = steps_of(db, project.id, route, prev_cycle)
        if any(s.status == "rework" for s in prev):
            carried = {(s.role_key, s.assignee_id): s for s in prev if s.status == "approved"}
    cycle = prev_cycle + 1
    now = _now()
    steps = []
    for idx, (role_key, assignee) in enumerate(plan):
        old = carried.get((role_key, assignee.id))
        if old is not None:
            step = ApprovalStep(
                project_id=project.id, route=route, cycle=cycle, order_index=idx,
                role_key=role_key, assignee_id=assignee.id, status="approved",
                sent_at=old.sent_at, decided_at=old.decided_at,
                decided_by_id=old.decided_by_id, comment=old.comment,
                attachment_id=attachment_id,
            )
        else:
            starts = idx == 0 or is_parallel(route)
            step = ApprovalStep(
                project_id=project.id, route=route, cycle=cycle, order_index=idx,
                role_key=role_key, assignee_id=assignee.id,
                status="active" if starts else "waiting",
                sent_at=now if starts else None,
                attachment_id=attachment_id,
            )
        db.add(step)
        steps.append(step)
    db.commit()
    audit_service.log_event(
        action=f"route.{route}.started", actor_type="user", actor_id=str(actor.id),
        target_type="project", target_id=str(project.id),
        meta={"cycle": cycle, "parallel": is_parallel(route),
              "carried": sum(1 for st in steps if st.status == "approved")}, db=db,
    )
    active = [s for s in steps if s.status == "active"]
    if not active:
        # Все согласования перенесены из прошлого цикла — маршрут пройден.
        hook = _ON_COMPLETE.get(route)
        if hook:
            hook(db, project, actor, None)
        return steps
    for st in active:
        _notify_step(db, project, st, actor)
    return steps


def sync_customers(db: Session, project: Project, actor: User, route: str = "contract") -> bool:
    """Привести этапы «заказчик» текущего цикла к составу заказчиков контракта.

    Вызывается, когда контракт изменили во время согласования (менеджер/CFO).
    Маршрут не перезапускается:

    * решения, уже принятые по этапам, остаются в силе;
    * открытые этапы снятых заказчиков отменяются;
    * новые заказчики добавляются в очередь сразу после этапов заказчиков;
      если этап заказчиков уже пройден — встают перед текущим активным этапом;
    * активным всегда становится первый открытый этап; его согласующий
      получает уведомление.

    В веерном маршруте новые заказчики сразу получают активный этап и
    уведомление.

    Возвращает ``True``, если маршрут изменился.
    """
    steps = steps_of(db, project.id, route)
    if not any(s.status in OPEN_STATUSES for s in steps):
        return False  # маршрут не идёт — синхронизировать нечего
    wanted = [u.id for u in resolve_customers(db, project)]
    if not wanted:
        raise HTTPException(
            status_code=400,
            detail="У контракта на согласовании должен остаться хотя бы один заказчик "
                   "(выберите заказчика в контракте).",
        )

    changed = False
    for s in steps:
        if s.role_key == "customer" and s.status in OPEN_STATUSES and s.assignee_id not in wanted:
            s.status = "cancelled"
            changed = True
    present = {s.assignee_id for s in steps if s.role_key == "customer" and s.status != "cancelled"}
    new_ids = [uid for uid in wanted if uid not in present]

    if is_parallel(route):
        added = []
        cycle = steps[0].cycle
        cust_idx = [st.order_index for st in steps if st.role_key == "customer"]
        insert_after = max(cust_idx) if cust_idx else 0
        # Новые заказчики — сразу после этапов заказчиков (для порядка показа).
        for st in steps:
            if st.order_index > insert_after:
                st.order_index += len(new_ids)
        for n, uid in enumerate(new_ids):
            st = ApprovalStep(project_id=project.id, route=route, cycle=cycle,
                              order_index=insert_after + 1 + n, role_key="customer",
                              assignee_id=uid, status="active", sent_at=_now())
            db.add(st)
            added.append(st)
            changed = True
        if not changed:
            return False
        db.commit()
        audit_service.log_event(
            action=f"route.{route}.customers_synced", actor_type="user", actor_id=str(actor.id),
            target_type="project", target_id=str(project.id),
            meta={"added": new_ids, "cycle": cycle}, db=db,
        )
        db.commit()
        for st in added:
            _notify_step(db, project, st, actor)
        if not any(st.status in OPEN_STATUSES for st in steps_of(db, project.id, route, cycle)):
            hook = _ON_COMPLETE.get(route)
            if hook:
                hook(db, project, actor, None)
        return True

    ordered = list(steps)
    if new_ids:
        cust_idx = [i for i, s in enumerate(ordered) if s.role_key == "customer"]
        insert_at = (cust_idx[-1] + 1) if cust_idx else 1
        first_open = next((i for i, s in enumerate(ordered) if s.status in OPEN_STATUSES), len(ordered))
        insert_at = max(insert_at, first_open)
        cycle = steps[0].cycle if steps else current_cycle(db, project.id, route) or 1
        new_steps = [
            ApprovalStep(project_id=project.id, route=route, cycle=cycle, order_index=0,
                         role_key="customer", assignee_id=uid, status="waiting")
            for uid in new_ids
        ]
        for st in new_steps:
            db.add(st)
        ordered[insert_at:insert_at] = new_steps
        changed = True
    for idx, s in enumerate(ordered):
        s.order_index = idx

    # Активен ровно первый открытый этап.
    newly_active = None
    first = next((s for s in ordered if s.status in OPEN_STATUSES), None)
    for s in ordered:
        if s.status not in OPEN_STATUSES:
            continue
        if s is first:
            if s.status != "active":
                s.status = "active"
                s.sent_at = _now()
                newly_active = s
                changed = True
        elif s.status == "active":
            s.status = "waiting"
            s.sent_at = None
            changed = True
    if not changed:
        return False
    db.commit()
    audit_service.log_event(
        action=f"route.{route}.customers_synced", actor_type="user", actor_id=str(actor.id),
        target_type="project", target_id=str(project.id),
        meta={"added": new_ids, "cycle": ordered[0].cycle if ordered else None}, db=db,
    )
    db.commit()
    if newly_active is not None:
        _notify_step(db, project, newly_active, actor)
    return True


def _step_title(project: Project, step: ApprovalStep) -> str:
    label = approval_roles.ROLE_LABELS.get(step.role_key, step.role_key)
    what = "Проект приказа" if step.route == "order" else links.label_for(project)
    return f"{what} «{project.name or 'без названия'}» — ваш этап согласования ({label})"


def _notify_step(db: Session, project: Project, step: ApprovalStep, sender: Optional[User],
                 *, reminder: bool = False) -> None:
    assignee = db.get(User, step.assignee_id) if step.assignee_id else None
    if assignee is None:
        return
    hint = STEP_HINTS.get((step.route, step.role_key), "")
    # Отменённые этапы (снятый с маршрута заказчик) в нумерации не участвуют.
    live = [s for s in steps_of(db, project.id, step.route, step.cycle) if s.status != "cancelled"]
    total = len(live) or len(route_roles(project, step.route))
    if is_parallel(step.route):
        done = sum(1 for s in live if s.status == "approved")
        lines = [f"Параллельное согласование ({done} из {total} уже согласовали): {hint}."]
    else:
        pos = next((i for i, s in enumerate(live) if s.id == step.id), step.order_index)
        lines = [f"Этап {pos + 1} из {total}: {hint}."]
    if sender is not None:
        lines.append(f"Отправил(а): {sender.full_name}.")
    if not is_parallel(step.route) and 0 < pos < len(live):
        prev = live[pos - 1]
        if prev.comment:
            lines.append(f"Комментарий предыдущего согласующего: {prev.comment}")
    if reminder:
        lines.insert(0, "Напоминание: контракт ожидает вашего решения.")
    title = ("Напоминание: " if reminder else "") + _step_title(project, step)
    message = " ".join(lines)
    attachments = None
    if mattermost_service.is_configured():
        attachments = [mattermost_service.route_step_card(
            step.id, _step_title(project, step), message, card_url(project, _anchor(step.route))
        )]
    notify_user(db, assignee, project=project, title=title, message=message,
                anchor=_anchor(step.route), mm_attachments=attachments)


def can_decide(db: Session, step: ApprovalStep, actor: User) -> bool:
    """Решение принимает назначенный согласующий; CFO — как администратор."""
    return step.status == "active" and (step.assignee_id == actor.id or actor.role == "cfo")


def decide(db: Session, step_id: int, actor: User, decision: str,
           comment: Optional[str] = None, *, nav_rate: Optional[float] = None,
           actor_type: str = "user") -> ApprovalStep:
    if decision not in ("approve", "rework"):
        raise HTTPException(status_code=400, detail="Решение: approve или rework")
    step = db.get(ApprovalStep, step_id)
    if step is None:
        raise HTTPException(status_code=404, detail="Этап согласования не найден")
    if step.status != "active":
        raise HTTPException(status_code=409, detail="Этот этап не ожидает решения — решение уже принято или очередь ещё не дошла")
    if step.cycle != current_cycle(db, step.project_id, step.route):
        raise HTTPException(status_code=409, detail="Этап относится к прошлому циклу согласования")
    if not can_decide(db, step, actor):
        raise HTTPException(status_code=403, detail="Решение по этому этапу принимает назначенный согласующий")
    project = db.get(Project, step.project_id)
    comment = (comment or "").strip() or None

    if decision == "approve" and nav_rate is not None:
        if step.route != "contract" or step.role_key != "treasurer":
            raise HTTPException(status_code=400, detail="Курс фиксирует казначей на своём этапе")
        _apply_treasurer_rate(db, project, actor, float(nav_rate))

    step.status = "approved" if decision == "approve" else "rework"
    step.decided_at = _now()
    step.decided_by_id = actor.id
    step.comment = comment
    db.commit()
    audit_service.log_event(
        action=f"route.{step.route}.{decision}", actor_type=actor_type, actor_id=str(actor.id),
        target_type="project", target_id=str(project.id),
        meta={"step": step.role_key, "cycle": step.cycle, "has_comment": bool(comment)}, db=db,
    )

    steps = steps_of(db, project.id, step.route, step.cycle)
    if decision == "rework":
        for s in steps:
            if s.status in OPEN_STATUSES:
                s.status = "cancelled"
        db.commit()
        hook = _ON_REWORK.get(step.route)
        if hook:
            hook(db, project, actor, comment)
        return step

    if is_parallel(step.route):
        if not any(s.status in OPEN_STATUSES for s in steps):
            hook = _ON_COMPLETE.get(step.route)
            if hook:
                hook(db, project, actor, comment)
        return step

    nxt = next((s for s in steps if s.order_index > step.order_index and s.status == "waiting"), None)
    if nxt is not None:
        nxt.status = "active"
        nxt.sent_at = _now()
        db.commit()
        _notify_step(db, project, nxt, actor)
    else:
        hook = _ON_COMPLETE.get(step.route)
        if hook:
            hook(db, project, actor, comment)
    return step


def activate_waiting_parallel(db: Session) -> int:
    """Перевести на веерное согласование маршруты, запущенные ещё по очереди
    (до перехода на параллельное согласование): этапы «в очереди» текущих
    циклов становятся активными, их согласующие получают уведомление."""
    waiting = (
        db.query(ApprovalStep)
        .filter(ApprovalStep.route.in_(tuple(PARALLEL_ROUTES)), ApprovalStep.status == "waiting")
        .all()
    )
    activated = []
    for step in waiting:
        if step.cycle != current_cycle(db, step.project_id, step.route):
            continue
        step.status = "active"
        step.sent_at = _now()
        activated.append(step)
    if not activated:
        return 0
    db.commit()
    for step in activated:
        project = db.get(Project, step.project_id)
        if project is not None:
            _notify_step(db, project, step, None)
    return len(activated)


def _apply_treasurer_rate(db: Session, project: Project, actor: User, rate: float) -> None:
    if rate <= 0:
        raise HTTPException(status_code=400, detail="Курс должен быть больше нуля")
    from .coin_rate_service import recalc_contract_coins
    scd = dict(project.smart_contract_data or {})
    old = scd.get("navRate")
    if old is not None and abs(float(old) - rate) < 1e-9:
        return
    scd = recalc_contract_coins(scd, rate)
    scd["navRateManual"] = True
    scd["navRateSetBy"] = actor.full_name
    project.smart_contract_data = scd
    change_log.log(db, project.id, actor.id, "smart_contract_data.navRate",
                   "Курс Coin (зафиксирован казначеем)", old, rate)


def process_mm_action(db: Session, context: dict, actor: User) -> dict:
    """Нажатие кнопки в карточке этапа в Mattermost."""
    try:
        step = decide(db, int(context.get("step_id")), actor, context.get("decision"))
    except HTTPException as exc:
        return {"ephemeral_text": exc.detail}
    except (TypeError, ValueError):
        return {"ephemeral_text": "Некорректный этап."}
    project = db.get(Project, step.project_id)
    label = "согласовано" if step.status == "approved" else "возвращено на доработку"
    role = approval_roles.ROLE_LABELS.get(step.role_key, step.role_key)
    return {
        "update": {"message": f"«{project.name}» — этап «{role}»: {label} ({actor.full_name})."},
        "ephemeral_text": "Готово." + (" Комментарий можно добавить в карточке." if step.status == "rework" else ""),
    }


def _fmt_ts(value) -> Optional[str]:
    return value.isoformat() if value else None


def step_dict(db: Session, step: ApprovalStep, viewer: Optional[User] = None) -> dict:
    return {
        "id": step.id,
        "route": step.route,
        "cycle": step.cycle,
        "order_index": step.order_index,
        "role": step.role_key,
        "role_label": approval_roles.ROLE_LABELS.get(step.role_key, step.role_key),
        "hint": STEP_HINTS.get((step.route, step.role_key), ""),
        "assignee_id": step.assignee_id,
        "assignee": step.assignee.full_name if step.assignee else None,
        "status": step.status,
        "sent_at": _fmt_ts(step.sent_at),
        "decided_at": _fmt_ts(step.decided_at),
        "decided_by": step.decided_by.full_name if step.decided_by else None,
        "comment": step.comment,
        "attachment_id": step.attachment_id,
        "can_decide": bool(viewer is not None and can_decide(db, step, viewer)),
    }


def route_state(db: Session, project: Project, route: str, viewer: User) -> dict:
    cycle = current_cycle(db, project.id, route)
    steps = steps_of(db, project.id, route, cycle) if cycle else []
    active_all = [s for s in steps if s.status == "active"]
    # Текущий этап для зрителя: в веерном маршруте — его собственный.
    own = next((s for s in active_all if viewer is not None and can_decide(db, s, viewer)
                and s.assignee_id == viewer.id), None)
    active = own or next((s for s in active_all if viewer is not None and can_decide(db, s, viewer)), None) \
        or (active_all[0] if active_all else None)
    if not steps:
        state = "not_started"
    elif active is not None:
        state = "in_progress"
    elif any(s.status == "rework" for s in steps):
        state = "rework"
    elif all(s.status == "approved" for s in steps):
        state = "approved"
    else:
        state = "cancelled"
    preview = []
    if not steps:
        for role_key, u in route_plan(db, project, route):
            preview.append({
                "role": role_key,
                "role_label": approval_roles.ROLE_LABELS[role_key],
                "hint": STEP_HINTS.get((route, role_key), ""),
                "assignee": u.full_name if u else None,
                "status": "not_started",
            })
    return {
        "route": route,
        "title": ROUTE_TITLES[route],
        "parallel": is_parallel(route),
        "cycle": cycle,
        "state": state,
        "steps": [step_dict(db, s, viewer) for s in steps] or preview,
        "current": step_dict(db, active, viewer) if active else None,
        "pending": [step_dict(db, s, viewer) for s in active_all],
    }


def all_steps(db: Session, project_id: int) -> List[ApprovalStep]:
    return (
        db.query(ApprovalStep)
        .filter(ApprovalStep.project_id == project_id)
        .order_by(ApprovalStep.route, ApprovalStep.cycle, ApprovalStep.order_index)
        .all()
    )


def remind_overdue(db: Session, *, older_than_hours: int = 48) -> int:
    """Повторно напомнить согласующим о зависших этапах (раз в сутки)."""
    now = _now()
    threshold = now - dt.timedelta(hours=older_than_hours)
    day_ago = now - dt.timedelta(hours=24)
    sent = 0
    for step in db.query(ApprovalStep).filter(ApprovalStep.status == "active").all():
        sent_at = step.sent_at
        if sent_at is None:
            continue
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=dt.timezone.utc)
        reminded = step.reminded_at
        if reminded is not None and reminded.tzinfo is None:
            reminded = reminded.replace(tzinfo=dt.timezone.utc)
        if sent_at > threshold or (reminded is not None and reminded > day_ago):
            continue
        project = db.get(Project, step.project_id)
        if project is None:
            continue
        _notify_step(db, project, step, None, reminder=True)
        step.reminded_at = now
        db.commit()
        sent += 1
    return sent
