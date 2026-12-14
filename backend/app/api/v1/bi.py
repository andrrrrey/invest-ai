"""BI API: выгрузка плоских таблиц для внешних BI-систем (Superset и т.п.).

Только чтение. Доступ — по служебному токену из ``BI_API_TOKENS``
(``Authorization: Bearer <токен>``); пустая переменная — API выключен (404).
Каждый вызов пишется в журнал аудита (``bi.export``, ``svc:<имя>``).

Общие параметры всех наборов:

* ``format`` — ``json`` (по умолчанию) или ``csv`` (UTF-8 с BOM);
* ``updated_since`` — ISO-дата/время: только строки, созданные или
  изменённые с этого момента (инкрементальная загрузка);
* ``limit`` / ``offset`` — пагинация (по умолчанию 1000, максимум 10000).

ФИО можно обезличить переменной ``BI_ANONYMIZE=1``: вместо имени —
стабильная метка ``Сотрудник-xxxxxxxx`` (одинаковая между выгрузками).
"""

import csv
import datetime as dt
import hashlib
import hmac
import io
from typing import Callable, Iterable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ... import settings_store
from ...config import settings
from ...database import get_db
from ...models.approval_step import ApprovalStep
from ...models.fact_entry import FactEntry
from ...models.project import Project
from ...models.tranche import Tranche
from ...models.user import User
from ...services import audit_service
from ...services.contract_utils import sc_type_of

router = APIRouter(prefix="/bi", tags=["bi"])

MAX_LIMIT = 10000


# ---------- авторизация ----------

def require_bi_token(request: Request) -> str:
    """Проверить служебный токен BI API; вернуть имя клиента."""
    tokens = settings_store.get_bi_api_tokens()
    if not tokens:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    header = request.headers.get("authorization") or ""
    token = header[7:].strip() if header[:7].lower() == "bearer " else None
    client = settings_store.match_service_token(token, tokens)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недействительный токен BI API",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return client


# ---------- общие помощники ----------

def _parse_since(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        since = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="updated_since: ожидается дата/время ISO 8601")
    if since.tzinfo is None:
        since = since.replace(tzinfo=dt.timezone.utc)
    return since


def _since_naive(since: Optional[dt.datetime]):
    # SQLite хранит время без зоны (UTC) — сравниваем в UTC без tzinfo.
    return since.astimezone(dt.timezone.utc).replace(tzinfo=None) if since else None


def _ts(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.isoformat()
    return str(value)


def _num(value) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _person(name: Optional[str]) -> Optional[str]:
    """ФИО как есть или стабильная метка при BI_ANONYMIZE."""
    if not name:
        return name
    if not settings_store.is_bi_anonymize_enabled():
        return name
    digest = hmac.new(settings.SECRET_KEY.encode(), name.strip().lower().encode(), hashlib.sha256).hexdigest()
    return f"Сотрудник-{digest[:8]}"


def _persons(names: Optional[str]) -> Optional[str]:
    if not names:
        return names
    return ", ".join(_person(n.strip()) for n in names.split(",") if n.strip())


def _respond(rows: List[dict], total: int, limit: int, offset: int, fmt: str,
             dataset: str, client: str, db: Session):
    audit_service.log_event(
        action="bi.export", actor_type="service", actor_id=f"svc:{client}",
        target_type="dataset", target_id=dataset,
        meta={"rows": len(rows), "offset": offset, "format": fmt},
    )
    if fmt == "csv":
        buf = io.StringIO()
        if rows:
            writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        return Response(
            content="﻿" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{dataset}.csv"',
                "X-Total-Count": str(total),
            },
        )
    return JSONResponse({"dataset": dataset, "total": total, "limit": limit,
                         "offset": offset, "items": rows})


def _page(items: list, limit: int, offset: int) -> list:
    return items[offset: offset + limit]


class _Params:
    def __init__(
        self,
        format: str = Query("json", pattern="^(json|csv)$"),
        updated_since: Optional[str] = Query(None, description="ISO 8601"),
        limit: int = Query(1000, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ):
        self.fmt = format
        self.since = _parse_since(updated_since)
        self.limit = limit
        self.offset = offset


def _projects(db: Session, since, *, contracts_only: bool = False) -> List[Project]:
    q = db.query(Project)
    if contracts_only:
        q = q.filter(Project.project_type == "smart_contract")
    s = _since_naive(since)
    if s is not None:
        q = q.filter(or_(Project.updated_at >= s, Project.created_at >= s))
    return q.order_by(Project.id).all()


def _users(db: Session, ids: Iterable) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: u.full_name for u in db.query(User).filter(User.id.in_(ids)).all()}


# ---------- наборы данных ----------

@router.get("/projects")
def bi_projects(p: _Params = Depends(), db: Session = Depends(get_db),
                client: str = Depends(require_bi_token)):
    """Проекты и контракты: одна строка на запись."""
    rows = []
    for pr in _projects(db, p.since):
        m = pr.metrics or {}
        fm = pr.financial_model or {}
        vs = pr.value_score_data or {}
        risks = pr.risks_data or {}
        is_contract = (pr.project_type or "") == "smart_contract"
        rows.append({
            "id": pr.id,
            "project_type": pr.project_type,
            "sc_type": sc_type_of(pr) if is_contract else None,
            "name": pr.name,
            "business_unit": pr.business_unit,
            "status": pr.status,
            "stage": pr.stage,
            "owner": _person(pr.owner),
            "owner_user_id": pr.user_id,
            "created_by_id": pr.created_by_id,
            "start_date": pr.start_date,
            "decision_route": pr.decision_route,
            "initial_investment": _num(fm.get("initialInvestment")),
            "npv": _num(m.get("npv")),
            "irr": _num(m.get("irr")),
            "dpp": _num(m.get("dpp")),
            "ltv_cac": _num(m.get("ltvCac")),
            "risk_level": (risks.get("ai_assessment") or {}).get("risk_level") or risks.get("overall_risk"),
            "value_score": _num(vs.get("total")),
            "value_band": vs.get("band"),
            "created_at": _ts(pr.created_at),
            "updated_at": _ts(pr.updated_at),
        })
    return _respond(_page(rows, p.limit, p.offset), len(rows), p.limit, p.offset, p.fmt,
                    "projects", client, db)


@router.get("/contracts")
def bi_contracts(p: _Params = Depends(), db: Session = Depends(get_db),
                 client: str = Depends(require_bi_token)):
    """Смарт- и лидерские контракты (как «Реестр контрактов», плюс id участников)."""
    from ...services import route_service
    from ...services.approval_roles import ROLE_LABELS
    from ...services.contract_registry import STATUS_LABELS
    from ...services.contract_utils import curator_id

    projects = _projects(db, p.since, contracts_only=True)
    rows = []
    for pr in projects:
        scd = pr.smart_contract_data or {}
        kind = sc_type_of(pr)
        ms = scd.get("milestones") or []
        if kind == "leadership":
            reward = _num((scd.get("leadershipTotals") or {}).get("grand")) \
                or sum(_num(m.get("rewardRub")) or 0 for m in ms)
            coins = None
        else:
            reward = sum(_num(m.get("rewardRub")) or 0 for m in ms)
            coins = sum(_num(m.get("coins")) or 0 for m in ms)
        active = route_service.active_steps(db, pr.id, "contract")
        rows.append({
            "id": pr.id,
            "name": pr.name,
            "sc_type": kind,
            "status": pr.status,
            "status_label": STATUS_LABELS.get(pr.status or "draft", pr.status),
            "approval_stage": ", ".join(dict.fromkeys(
                ROLE_LABELS.get(st.role_key, st.role_key) for st in active)) or None,
            "approval_assignee": ", ".join(_person(st.assignee.full_name) for st in active
                                          if st.assignee and st.assignee.full_name) or None,
            "owner": _person(pr.owner),
            "owner_user_id": pr.user_id,
            "customer": _persons(scd.get("customerName")),
            "customer_user_ids": ",".join(str(i) for i in route_service.customer_ids(pr)),
            "curator": _person(scd.get("curator")),
            "curator_user_id": curator_id(pr),
            "business_unit": pr.business_unit,
            "reward_rub": round(reward or 0, 2),
            "coins": round(coins) if coins is not None else None,
            "nav_rate": _num(scd.get("navRate")) if kind == "smart" else None,
            "milestones_total": len(ms),
            "milestones_done": sum(1 for m in ms if m.get("status") in ("paid", "achieved")),
            "team_size": len(scd.get("team") or []),
            "start_date": scd.get("startDate"),
            "deadline": scd.get("deadline"),
            "created_at": _ts(pr.created_at),
            "updated_at": _ts(pr.updated_at),
        })
    return _respond(_page(rows, p.limit, p.offset), len(rows), p.limit, p.offset, p.fmt,
                    "contracts", client, db)


@router.get("/contract-team")
def bi_contract_team(p: _Params = Depends(), db: Session = Depends(get_db),
                     client: str = Depends(require_bi_token)):
    """Участники контрактов: строка на участника."""
    rows = []
    for pr in _projects(db, p.since, contracts_only=True):
        for idx, t in enumerate((pr.smart_contract_data or {}).get("team") or []):
            rows.append({
                "contract_id": pr.id,
                "member_index": idx,
                "member_name": _person(t.get("name")),
                "role": t.get("role"),
                "coins": _num(t.get("coins")),
                "paid": bool(t.get("paid")) if "paid" in t else None,
                "contract_updated_at": _ts(pr.updated_at or pr.created_at),
            })
    return _respond(_page(rows, p.limit, p.offset), len(rows), p.limit, p.offset, p.fmt,
                    "contract-team", client, db)


@router.get("/milestones")
def bi_milestones(p: _Params = Depends(), db: Session = Depends(get_db),
                  client: str = Depends(require_bi_token)):
    """Этапы (milestones) контрактов: строка на этап."""
    rows = []
    for pr in _projects(db, p.since, contracts_only=True):
        for idx, m in enumerate((pr.smart_contract_data or {}).get("milestones") or []):
            rows.append({
                "contract_id": pr.id,
                "milestone_index": idx,
                "name": m.get("name"),
                "deadline": m.get("deadline"),
                "period": m.get("period"),
                "reward_rub": _num(m.get("rewardRub")),
                "coins": _num(m.get("coins")),
                "status": m.get("status"),
                "verified_at": m.get("verifiedAt"),
                "contract_updated_at": _ts(pr.updated_at or pr.created_at),
            })
    return _respond(_page(rows, p.limit, p.offset), len(rows), p.limit, p.offset, p.fmt,
                    "milestones", client, db)


def _query_rows(db: Session, model, since, ts_columns, order, build: Callable, p: _Params,
                dataset: str, client: str):
    q = db.query(model)
    s = _since_naive(since)
    if s is not None:
        q = q.filter(or_(*[c >= s for c in ts_columns]))
    total = q.count()
    items = q.order_by(*order).offset(p.offset).limit(p.limit).all()
    return _respond(build(items), total, p.limit, p.offset, p.fmt, dataset, client, db)


@router.get("/cashflows")
def bi_cashflows(p: _Params = Depends(), db: Session = Depends(get_db),
                 client: str = Depends(require_bi_token)):
    """План/факт по месяцам (``fact_entries``)."""
    def build(items):
        return [{
            "id": e.id, "project_id": e.project_id, "year": e.year, "month": e.month,
            "metric_name": e.metric_name, "plan_value": e.plan_value, "fact_value": e.fact_value,
            "deviation": (e.fact_value - e.plan_value)
            if e.fact_value is not None and e.plan_value is not None else None,
            "created_at": _ts(e.created_at), "updated_at": _ts(e.updated_at),
        } for e in items]
    return _query_rows(db, FactEntry, p.since, [FactEntry.created_at, FactEntry.updated_at],
                       [FactEntry.id], build, p, "cashflows", client)


@router.get("/tranches")
def bi_tranches(p: _Params = Depends(), db: Session = Depends(get_db),
                client: str = Depends(require_bi_token)):
    """Транши инвестиционных проектов."""
    def build(items):
        return [{
            "id": t.id, "project_id": t.project_id, "amount": t.amount,
            "planned_date": t.planned_date, "status": t.status, "order_index": t.order_index,
            "created_at": _ts(t.created_at),
        } for t in items]
    return _query_rows(db, Tranche, p.since, [Tranche.created_at], [Tranche.id],
                       build, p, "tranches", client)


@router.get("/approval-steps")
def bi_approval_steps(p: _Params = Depends(), db: Session = Depends(get_db),
                      client: str = Depends(require_bi_token)):
    """Этапы маршрутов согласования: кто, когда отправлено/решено, сколько часов на этапе."""
    def build(items):
        names = _users(db, [s.assignee_id for s in items] + [s.decided_by_id for s in items])
        out = []
        for s in items:
            hours = None
            if s.sent_at and s.decided_at:
                hours = round((s.decided_at - s.sent_at).total_seconds() / 3600, 2)
            out.append({
                "id": s.id, "project_id": s.project_id, "route": s.route, "cycle": s.cycle,
                "order_index": s.order_index, "role_key": s.role_key,
                "assignee_user_id": s.assignee_id, "assignee": _person(names.get(s.assignee_id)),
                "status": s.status, "sent_at": _ts(s.sent_at), "decided_at": _ts(s.decided_at),
                "decided_by": _person(names.get(s.decided_by_id)), "hours_on_step": hours,
                "has_comment": bool(s.comment), "created_at": _ts(s.created_at),
            })
        return out
    return _query_rows(db, ApprovalStep, p.since,
                       [ApprovalStep.created_at, ApprovalStep.sent_at, ApprovalStep.decided_at],
                       [ApprovalStep.id], build, p, "approval-steps", client)


@router.get("/portfolio-stats")
def bi_portfolio_stats(format: str = Query("json", pattern="^(json|csv)$"),
                       db: Session = Depends(get_db), client: str = Depends(require_bi_token)):
    """Снимок сводных показателей портфеля (как дашборд), строками «показатель — значение»."""
    from ...services.portfolio_service import compute_stats

    stats = compute_stats(db)
    snapshot_at = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = []
    for key, value in stats.items():
        if isinstance(value, dict):
            for sub, v in value.items():
                rows.append({"snapshot_at": snapshot_at, "metric": f"{key}.{sub}", "value": v})
        elif isinstance(value, (int, float, str)) or value is None:
            rows.append({"snapshot_at": snapshot_at, "metric": key, "value": value})
    return _respond(rows, len(rows), len(rows), 0, format, "portfolio-stats", client, db)
