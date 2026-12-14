from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import or_
from sqlalchemy.orm import Session
from typing import List

from ...database import get_db
from ...models.project import Project
from ...models.user import User
from ...schemas.project import ProjectCreate, ProjectUpdate, ProjectRead
from ...schemas.finance import FinancialModelInput
from ...services.finance_service import calculate_metrics
from ...auth import get_current_user
from ...services.email_service import (
    send_approval_request_emails,
    send_status_notification_email,
)

router = APIRouter(prefix="/projects", tags=["projects"])


def _monthly_to_quarterly(monthly: list, num_years: int) -> list:
    """Convert a [year][month] users table to [year][quarter] by summing months."""
    result = []
    for y in range(num_years):
        year_data = monthly[y] if y < len(monthly) else []
        row = []
        for q in range(4):
            ms = [year_data[3*q + m] if 3*q + m < len(year_data) else 0 for m in range(3)]
            row.append(sum(ms))
        result.append(row)
    return result


def _recalc_and_save(project: Project, db: Session) -> None:
    """Recalculate financial metrics and persist them."""
    import logging
    _log = logging.getLogger(__name__)

    fm = project.financial_model
    if not fm:
        return
    try:
        # The frontend stores the entire form inside financial_model,
        # which may include empty-string values for numeric fields
        # (e.g. nwc: '').  Sanitise known numeric fields so that
        # Pydantic validation does not fail silently.
        clean = dict(fm)
        for key in ("nwc", "initialInvestment", "keyRate", "riskPremium",
                     "conversionRate", "churnRate", "quarterlyChurnIncrease",
                     "indexationRate", "numYears"):
            val = clean.get(key)
            if val is None or val == "":
                clean.pop(key, None)          # let Pydantic use the default

        # granularity and usersMonthly are now passed directly to the calculation
        # engine which handles monthly granularity internally.
        model_input = FinancialModelInput(**clean)
        metrics = calculate_metrics(model_input)
        project.metrics = metrics.model_dump()
    except Exception:
        _log.exception("Failed to recalculate metrics for project %s", project.id)


def _get_project_or_404(project_id: int, db: Session) -> Project:
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")
    return project


def _is_own(project: Project, user: User) -> bool:
    """Проект «свой»: пользователь — ответственный или тот, кто его создал."""
    return project.user_id == user.id or project.created_by_id == user.id


def _is_route_participant(db: Session, project: Project, user: User) -> bool:
    """Согласующий (или заказчик) контракта/приказа и сотрудник, упомянутый
    в комментарии, видят карточку — иначе ссылка из уведомления не откроется."""
    from ...models.approval_step import ApprovalStep
    from ...models.comment import Comment
    from ...services.contract_utils import is_contract, member_ids
    # Ответственный, заказчики и куратор контракта — просмотр и комментарии.
    if is_contract(project) and user.id in member_ids(project):
        return True
    if (
        db.query(ApprovalStep.id)
        .filter(ApprovalStep.project_id == project.id, ApprovalStep.assignee_id == user.id)
        .first()
        is not None
    ):
        return True
    mentions = db.query(Comment.mentions).filter(Comment.project_id == project.id).all()
    return any(
        any(m.get("id") == user.id for m in (row[0] or []))
        for row in mentions
    )


def _check_project_access(project: Project, current_user: User, db: Session | None = None):
    """Owner can only access their own projects (and ones they approve)."""
    if current_user.role != "owner" or _is_own(project, current_user):
        return
    if db is not None and _is_route_participant(db, project, current_user):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Нет доступа к этому проекту",
    )


def get_accessible_project(project_id: int, db: Session, current_user: User) -> Project:
    """Load a project by id (404 if missing) and enforce access control.

    Reusable across all nested resource endpoints (attachments, comments,
    tranches, fact, export) so that an owner cannot reach another owner's
    project via a direct id (IDOR).
    """
    project = _get_project_or_404(project_id, db)
    _check_project_access(project, current_user, db)
    return project


@router.get("/", response_model=List[ProjectRead])
def list_projects(
    status: str | None = None,
    project_type: str | None = None,
    sc_type: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Список проектов.

    ``sc_type`` (``smart`` | ``leadership``) — вид контракта; применяется
    только вместе с ``project_type=smart_contract`` и разделяет реестры
    смарт-контрактов и лидерских контрактов.
    """
    q = db.query(Project)
    # Owners see only their own projects, except approved projects are visible system-wide
    if current_user.role == "owner" and status != "approved":
        from ...models.approval_step import ApprovalStep
        approving = db.query(ApprovalStep.project_id).filter(ApprovalStep.assignee_id == current_user.id)
        q = q.filter(
            or_(
                Project.user_id == current_user.id,
                Project.created_by_id == current_user.id,
                Project.id.in_(approving),
            )
        )
    if status:
        q = q.filter(Project.status == status)
    if project_type:
        q = q.filter(Project.project_type == project_type)
    else:
        # Smart contracts live in the same table but have their own dedicated
        # section. They must never leak into the general projects list.
        # (NULL project_type means a legacy investment project — keep it.)
        q = q.filter(
            or_(
                Project.project_type.is_(None),
                Project.project_type != "smart_contract",
            )
        )
    projects = q.order_by(Project.created_at.desc()).all()
    if current_user.role == "owner" and status != "approved" and project_type == "smart_contract":
        # Контракты, где сотрудник — заказчик или куратор (хранятся в JSON).
        from ...services.contract_utils import member_ids
        seen = {p.id for p in projects}
        extra_q = db.query(Project).filter(Project.project_type == "smart_contract")
        if status:
            extra_q = extra_q.filter(Project.status == status)
        extra = [p for p in extra_q.all() if p.id not in seen and current_user.id in member_ids(p)]
        if extra:
            projects = sorted(projects + extra, key=lambda p: p.created_at.timestamp() if p.created_at else 0, reverse=True)
    if project_type == "smart_contract" and sc_type:
        from ...services.contract_utils import filter_by_sc_type
        projects = filter_by_sc_type(projects, sc_type)
    return projects


@router.post("/", response_model=ProjectRead, status_code=201)
def create_project(
    data: ProjectCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # CEO cannot create projects
    if current_user.role == "ceo":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CEO не может создавать проекты",
        )

    project_data = data.model_dump()
    # owner_user_id is not a column — pull it out before constructing the model.
    owner_user_id = project_data.pop("owner_user_id", None)

    # Auto-assign owner from current user by default.
    project_data["user_id"] = current_user.id
    project_data["created_by_id"] = current_user.id
    if not project_data.get("owner"):
        project_data["owner"] = current_user.full_name

    # CFO may file an application on behalf of another employee: the named
    # employee becomes the responsible owner (both the FK and the display name).
    # Contracts: any author may name the responsible employee (a contract is
    # often drafted by someone on the leader's behalf).
    is_contract = project_data.get("project_type") == "smart_contract"
    target = None
    if owner_user_id is not None and (current_user.role == "cfo" or is_contract):
        target = _active_user_or_400(db, owner_user_id)
        project_data["user_id"] = target.id
        project_data["owner"] = target.full_name

    if is_contract:
        from ...services.coin_rate_service import apply_creation_rate
        project_data["smart_contract_data"] = apply_creation_rate(
            db, project_data.get("smart_contract_data")
        )

    project = Project(**project_data)
    db.add(project)
    db.flush()
    _recalc_and_save(project, db)
    db.commit()
    db.refresh(project)
    if is_contract and target is not None:
        from ...services.contract_notifications import notify_assigned_responsible
        notify_assigned_responsible(db, project, current_user, target)
    return project


def _active_user_or_400(db: Session, user_id) -> User:
    target = db.get(User, user_id) if user_id is not None else None
    if not target or not target.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Указан несуществующий или неактивный ответственный",
        )
    return target


@router.get("/{project_id}", response_model=ProjectRead)
def get_project(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = _get_project_or_404(project_id, db)
    _check_project_access(project, current_user, db)
    return project


@router.put("/{project_id}", response_model=ProjectRead)
def update_project(
    project_id: int,
    data: ProjectUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = _get_project_or_404(project_id, db)
    _check_project_access(project, current_user)

    # CEO cannot edit projects
    if current_user.role == "ceo":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CEO не может редактировать проекты",
        )
    is_contract = (project.project_type or "") == "smart_contract"
    if is_contract and current_user.role == "owner":
        from ...services.contract_utils import is_contract_author
        if not is_contract_author(project, current_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Контракт доступен вам в режиме просмотра — редактирует автор контракта",
            )
    # Owner can only edit their own draft or pending_approval projects
    # (contracts: draft or returned for rework — they are edited in the wizard).
    owner_editable = ("draft", "rework_needed") if is_contract else ("draft", "pending_approval")
    if current_user.role == "owner" and (project.status or "draft") not in owner_editable:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Заявитель может редактировать только черновики и контракты на доработке"
                if is_contract
                else "Заявитель может редактировать только черновики и заявки на согласовании"
            ),
        )

    contract_status = project.status or "draft"
    # Согласованный/отклонённый контракт правит только CFO (с записью в
    # историю и аудит) — иначе условия меняются в обход согласующих.
    # «Менеджер плюс» правит контракт на любом этапе (с историей и аудитом).
    from ...services.approval_roles import is_manager_plus
    manager_plus = is_contract and is_manager_plus(db, current_user)
    decided = is_contract and contract_status in ("approved", "rejected")
    if decided and current_user.role != "cfo" and not manager_plus:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Согласованный или отклонённый контракт может изменять только CFO или «Менеджер плюс»",
        )
    # На согласовании контракт правят только менеджер и CFO (маршрут продолжается).
    on_approval = is_contract and contract_status == "pending_approval"
    if on_approval and current_user.role not in ("manager", "cfo") and not manager_plus:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Контракт на согласовании могут изменять только менеджер и CFO",
        )

    update_data = data.model_dump(exclude_unset=True)
    if (on_approval or decided) and isinstance(update_data.get("smart_contract_data"), dict):
        # Мастер присылает не все ключи: служебные поля, проставленные на
        # маршруте и при исполнении (курс казначея, статусы и отчёты этапов,
        # отметки о выплатах), сохраняем.
        update_data["smart_contract_data"] = _merge_contract_data(
            project.smart_contract_data or {}, update_data["smart_contract_data"]
        )
    if on_approval and "smart_contract_data" in update_data:
        # Проверяем заранее, чтобы не сохранить контракт без заказчиков.
        from types import SimpleNamespace
        from ...services import route_service
        probe = SimpleNamespace(smart_contract_data=update_data["smart_contract_data"] or {})
        if not route_service.resolve_customers(db, probe):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="У контракта на согласовании должен остаться хотя бы один заказчик "
                       "(выберите заказчика в контракте).",
            )
    # Never allow changing the ownership via update
    update_data.pop("user_id", None)
    new_owner_id = update_data.pop("owner_user_id", None)
    new_owner = None
    # Contract drafts: the responsible employee can be changed while editing.
    if (
        is_contract
        and new_owner_id is not None
        and new_owner_id != project.user_id
        and (contract_status in ("draft", "rework_needed") or on_approval or decided)
    ):
        new_owner = _active_user_or_400(db, new_owner_id)
        project.user_id = new_owner.id
        update_data["owner"] = new_owner.full_name
    if is_contract:
        # Статус контракта меняется только через PATCH /status и маршрут
        # согласования — иначе PUT позволял бы обойти согласующих.
        update_data.pop("status", None)

    before = None
    if is_contract:
        from ...services import change_log
        before = change_log.snapshot(project)

    if is_contract and "smart_contract_data" in update_data:
        from ...services.coin_rate_service import apply_creation_rate
        update_data["smart_contract_data"] = apply_creation_rate(
            db, update_data["smart_contract_data"], project.created_at
        )

    for field, value in update_data.items():
        setattr(project, field, value)

    _recalc_and_save(project, db)
    changes = []
    if before is not None:
        changes = change_log.diff(project, before)
        for field, label, old, new in changes:
            change_log.log(db, project.id, current_user.id, field, label, old, new)
    db.commit()
    db.refresh(project)
    if new_owner is not None:
        from ...services.contract_notifications import notify_assigned_responsible
        notify_assigned_responsible(db, project, current_user, new_owner)
    if on_approval:
        _after_edit_on_approval(db, project, current_user, changes)
        db.refresh(project)
    elif decided and changes:
        _after_edit_after_decision(db, project, current_user, changes)
    return project


def _merge_items(old_items, new_items) -> list:
    """Сохранить в элементах списка (этапы, участники) ключи, которых нет в
    новом варианте. Пара ищется по названию, иначе — по позиции."""
    if not isinstance(old_items, list) or not isinstance(new_items, list):
        return new_items
    old_dicts = [o for o in old_items if isinstance(o, dict)]
    by_name = {}
    for o in old_dicts:
        by_name.setdefault(o.get("name"), o)
    used = set()
    out = []
    for i, n in enumerate(new_items):
        if not isinstance(n, dict):
            out.append(n)
            continue
        old = by_name.get(n.get("name")) if n.get("name") else None
        if old is None or id(old) in used:
            old = old_dicts[i] if i < len(old_dicts) and id(old_dicts[i]) not in used else None
        if old is not None:
            used.add(id(old))
            n = {**old, **n}
        out.append(n)
    return out


def _merge_contract_data(old: dict, new: dict) -> dict:
    merged = {**old, **new}
    for key in ("milestones", "team"):
        if key in new:
            merged[key] = _merge_items(old.get(key), new.get(key))
    return merged


def _after_edit_after_decision(db: Session, project: Project, actor: User, changes: list) -> None:
    """CFO или «Менеджер плюс» изменил согласованный/отклонённый контракт:
    аудит и уведомление автору, ответственному и согласовавшим (история
    изменений уже записана)."""
    from ...services import audit_service
    from ...services.contract_notifications import notify_user

    audit_service.log_event(
        action="contract.edited_after_decision", actor_type="user", actor_id=str(actor.id),
        target_type="project", target_id=str(project.id),
        meta={"status": project.status, "fields": [f for f, *_ in changes]}, db=db,
    )
    db.commit()
    state = "согласованный" if project.status == "approved" else "отклонённый"
    who = "CFO" if actor.role == "cfo" else "Менеджер плюс"
    title = f"{who} изменил {state} контракт «{project.name or 'без названия'}»"
    message = f"{actor.full_name} изменил(а): {', '.join(label for _, label, _, _ in changes)}."
    from ...services import route_service
    recipients = ({project.created_by_id, project.user_id}
                  | set(route_service.approved_assignee_ids(db, project.id, "contract"))) - {None, actor.id}
    for uid in recipients:
        notify_user(db, db.get(User, uid), project=project, title=title, message=message)


def _after_edit_on_approval(db: Session, project: Project, actor: User, changes: list) -> None:
    """Контракт изменён во время согласования: маршрут продолжается,
    заказчики в маршруте синхронизируются, событие — в аудит, автор и
    текущий согласующий получают уведомление."""
    from ...services import audit_service, route_service
    from ...services.contract_notifications import notify_user

    # Сверяем по id (имя заказчика могло не измениться) — без изменений ничего не делает.
    synced = route_service.sync_customers(db, project, actor)
    if not changes and not synced:
        return
    labels = [label for _, label, _, _ in changes] or ["состав заказчиков"]
    audit_service.log_event(
        action="contract.edited_on_approval", actor_type="user", actor_id=str(actor.id),
        target_type="project", target_id=str(project.id),
        meta={"fields": [f for f, *_ in changes]}, db=db,
    )
    db.commit()
    title = f"Контракт «{project.name or 'без названия'}» изменён на этапе согласования"
    message = (f"{actor.full_name} изменил(а): {', '.join(labels)}. "
               "Согласование продолжается, уже принятые решения сохраняются.")
    # Веерный маршрут: уведомляем всех, кто ещё решает, и тех, кто уже
    # согласовал (их решение остаётся в силе — пусть видят, что изменилось).
    recipients = {}
    for st in route_service.active_steps(db, project.id, "contract"):
        if st.assignee_id:
            recipients[st.assignee_id] = None
    for uid in route_service.approved_assignee_ids(db, project.id, "contract"):
        recipients[uid] = None
    author_id = project.created_by_id or project.user_id
    if author_id:
        recipients[author_id] = None
    recipients.pop(actor.id, None)
    for uid in recipients:
        notify_user(db, db.get(User, uid), project=project, title=title,
                    message=message, anchor="approval")


@router.patch("/{project_id}/status", response_model=ProjectRead)
def change_status(
    project_id: int,
    body: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change project status with role-based permission checks."""
    allowed_statuses = {"draft", "pending_approval", "approved", "rejected", "rework_needed"}
    new_status = body.get("status")
    if new_status not in allowed_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"Недопустимый статус. Разрешены: {allowed_statuses}",
        )

    project = _get_project_or_404(project_id, db)

    # Причина решения (для отклонения) — попадает в таблицу проектов и
    # уходит заявителю, CFO и CEO.
    comment = body.get("comment")

    # Единая логика смены статуса (права, история, уведомления, карточки
    # согласования в Mattermost, аудит) — та же, что и для нажатий кнопок.
    from ...services import approval_service
    return approval_service.apply_status_change(
        db, project, new_status, current_user, comment=comment
    )


@router.patch("/{project_id}/reassign", response_model=ProjectRead)
def reassign_project(
    project_id: int,
    body: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Сменить ответственного (владельца) заявки. Только для CFO."""
    if current_user.role != "cfo":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Менять ответственного может только CFO",
        )

    project = _get_project_or_404(project_id, db)
    target = _active_user_or_400(db, body.get("user_id"))

    if (project.project_type or "") == "smart_contract" and project.owner != target.full_name:
        from ...services import change_log
        change_log.log(db, project.id, current_user.id, "owner", "Ответственный",
                       project.owner, target.full_name)
    project.user_id = target.id
    project.owner = target.full_name
    db.commit()
    db.refresh(project)
    if (project.project_type or "") == "smart_contract":
        from ...services.contract_notifications import notify_assigned_responsible
        notify_assigned_responsible(db, project, current_user, target)
    return project


@router.patch("/{project_id}/recalculate", response_model=ProjectRead)
def recalculate_project(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Force-recalculate and persist financial metrics without touching any
    other project fields.  Available to CFO and Manager for all projects;
    Owner can recalculate only their own projects."""
    project = _get_project_or_404(project_id, db)
    _check_project_access(project, current_user)

    if current_user.role not in ("cfo", "manager", "owner"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недостаточно прав для пересчёта метрик",
        )

    _recalc_and_save(project, db)
    db.commit()
    db.refresh(project)
    return project


@router.post("/{project_id}/copy", response_model=ProjectRead, status_code=201)
def copy_project(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a draft copy of an existing project."""
    if current_user.role == "ceo":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CEO не может создавать проекты",
        )

    source = _get_project_or_404(project_id, db)
    _check_project_access(source, current_user)

    import copy as _copy
    new_project = Project(
        name="Копия: " + (source.name or ""),
        project_type=source.project_type,
        status="draft",
        description=source.description,
        owner=current_user.full_name or source.owner,
        start_date=source.start_date,
        platform=source.platform,
        stage=source.stage,
        business_unit=source.business_unit,
        financial_model=_copy.deepcopy(source.financial_model) if source.financial_model else None,
        user_id=current_user.id,
    )
    db.add(new_project)
    db.flush()
    _recalc_and_save(new_project, db)
    db.commit()
    db.refresh(new_project)
    return new_project


@router.delete("/{project_id}", status_code=204)
def delete_project(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    project = _get_project_or_404(project_id, db)

    role = current_user.role
    # CEO is an observer — never deletes.
    if role == "ceo":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недостаточно прав для удаления проекта",
        )
    # Applicant (owner) may delete only their OWN draft.
    own = _is_own(project, current_user)
    if (project.project_type or "") == "smart_contract":
        from ...services.contract_utils import is_contract_author
        own = is_contract_author(project, current_user)
    if role == "owner" and (not own or (project.status or "draft") != "draft"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Заявитель может удалять только собственные черновики",
        )
    # CFO and Manager may delete any project.

    db.delete(project)
    db.commit()
