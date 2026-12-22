"""
Export API — POST /api/v1/export/
Generates a PDF or Excel management report for the portfolio.
Accessible to CEO, CFO, manager (owner role is blocked via require_not_owner).
"""

from typing import List, Literal, Optional
from datetime import date as _date
import datetime as _dt
import json
import math
import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ...database import get_db
from ...models.project import Project
from ...models.fact_entry import FactEntry
from ...models.user import User
from ...auth import require_not_owner
from ... import settings_store
from ...services import ai_service
from ...services.contract_utils import is_contract, normalized_data, to_number
from ...services.export_excel import build_excel
from ...services.export_pdf import build_pdf

router = APIRouter(prefix="/export", tags=["export"])


def _clean_ai_text(value) -> str:
    """
    Return human-readable text from an AI value that may be a dict, a JSON
    string, a truncated/broken JSON string, or plain text.

    AI helpers (analyze_project / generate_risk_score) sometimes fall back to
    returning the raw model output when JSON parsing fails or the response was
    truncated. Without this, that raw `{"comment": "...", "anomalies": [...]}`
    blob would be rendered verbatim in the report.
    """
    if value is None:
        return ""
    if isinstance(value, dict):
        value = value.get("comment") or ""
    s = str(value).strip()
    if not s:
        return ""
    # Strip markdown code fences (```json ... ```)
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s).strip()
    # Looks like a JSON object — extract the human-readable "comment"
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and obj.get("comment"):
                return str(obj["comment"]).strip()
        except json.JSONDecodeError:
            pass
        # Salvage the "comment" field from broken/truncated JSON
        m = re.search(r'"comment"\s*:\s*"((?:[^"\\]|\\.)*)"', s)
        if m:
            return (
                m.group(1)
                .replace('\\"', '"')
                .replace("\\n", "\n")
                .replace("\\/", "/")
                .replace("\\\\", "\\")
                .strip()
            )
        # Could not salvage anything readable — drop the JSON noise
        return ""
    return s



class ExportRequest(BaseModel):
    format: Literal["pdf", "excel"]
    # Без project_ids выгружаются все записи вида project_kind:
    # "smart" — все контракты, "regular" — все обычные проекты.
    project_ids: list[int] | None = None
    project_kind: Literal["all", "regular", "smart"] = "all"
    period_label: str = "Весь период"
    detail_level: Literal["summary", "full"] = "summary"
    include_ai: bool = False


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _regular_fields(p: Project) -> dict:
    """JSON-поля проекта, приведённые к ожидаемой структуре: одна запись с
    неожиданными данными не должна ронять выгрузку всех проектов."""
    fm = dict(_as_dict(p.financial_model))
    rows = fm.get("op_budget_rows")
    if rows is not None:
        fm["op_budget_rows"] = [
            {**r, "annual_totals": [to_number(v) for v in r["annual_totals"]]
                if isinstance(r.get("annual_totals"), list) else []}
            for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)
        ]
    if not isinstance(fm.get("op_value_drivers"), (list, type(None))):
        fm["op_value_drivers"] = [fm["op_value_drivers"]]

    metrics = dict(_as_dict(p.metrics))
    for key in ("annualRevenue", "totalCosts", "netCashFlow", "discountedCF",
                "cumulativeDcfSeries", "paidUsers", "revenue"):
        if key in metrics and not isinstance(metrics[key], list):
            metrics[key] = []

    risks = dict(_as_dict(p.risks_data))
    for key in ("ai_assessment", "risk_scores"):
        if key in risks:
            risks[key] = _as_dict(risks[key])
    for key in ("risks", "risk_reasons", "controls", "stage_gate_recommendations"):
        if risks.get(key) and not isinstance(risks[key], list):
            risks[key] = [risks[key]]

    return {
        "financial_model": fm,
        "metrics": metrics,
        "risks_data": risks,
        "value_score_data": _as_dict(p.value_score_data),
    }


def _compute_stats(projects: list[Project]) -> dict:
    """Compute portfolio stats from a list of Project ORM objects."""
    by_status = {"draft": 0, "pending_approval": 0, "approved": 0, "rejected": 0}
    by_type   = {"investment": 0, "operational": 0, "smart_contract": 0}
    total_npv = 0.0
    irr_values: list[float] = []
    high_risk_count = 0

    for p in projects:
        st = p.status or "draft"
        by_status[st] = by_status.get(st, 0) + 1

        pt = p.project_type or "investment"
        by_type[pt] = by_type.get(pt, 0) + 1

        metrics = _as_dict(p.metrics)
        if metrics and pt == "investment" and st != "rejected":
            total_npv += to_number(metrics.get("npv"))
            irr = metrics.get("irr")
            if irr is not None:
                try:
                    irr = float(irr)
                except (TypeError, ValueError):
                    irr = math.nan
                if math.isfinite(irr):
                    irr_values.append(irr)

        risks = _as_dict(p.risks_data)
        if risks:
            ai = _as_dict(risks.get("ai_assessment"))
            if ai.get("risk_level") == "высокий":
                high_risk_count += 1
                continue
            if risks.get("overall_risk") == "высокий":
                high_risk_count += 1

    avg_irr = round(sum(irr_values) / len(irr_values), 2) if irr_values else None

    investment_budget   = settings_store.get_investment_budget()
    approved_investment = 0.0
    for p in projects:
        if p.status == "approved":
            fm = _as_dict(p.financial_model)
            try:
                capex = abs(float(fm.get("initialInvestment") or 0))
                approved_investment += capex
            except (TypeError, ValueError):
                pass

    available = (
        (investment_budget - approved_investment) if investment_budget is not None else None
    )

    return {
        "total":               len(projects),
        "by_status":           by_status,
        "by_type":             by_type,
        "total_npv":           round(total_npv, 2),
        "avg_irr":             avg_irr,
        "high_risk_count":     high_risk_count,
        "investment_budget":   investment_budget,
        "approved_investment": round(approved_investment, 2),
        "available_for_investment": round(available, 2) if available is not None else None,
    }


def _project_to_dict(p: Project) -> dict:
    return {
        "id":             p.id,
        "name":           p.name,
        "business_unit":  p.business_unit,
        "description":    p.description,
        "owner":          p.owner,
        "stage":          p.stage,
        "start_date":     str(p.start_date) if p.start_date else None,
        "platform":       p.platform,
        # NULL — старые инвестиционные проекты
        "project_type":   p.project_type or "investment",
        **_regular_fields(p),
        "smart_contract_data": (
            normalized_data(p.smart_contract_data) if is_contract(p) else p.smart_contract_data
        ),
        "status":         p.status,
        "decision_route": p.decision_route,
        "forecast_data":  p.forecast_data,
        "status_history": p.status_history,
    }


def _fact_entries_for(db: Session, project_id: int) -> list[dict]:
    """Load the Факт/План metrics for a project (plan, fact, deviation)."""
    rows = (
        db.query(FactEntry)
        .filter(FactEntry.project_id == project_id)
        .order_by(FactEntry.metric_name, FactEntry.year, FactEntry.month)
        .all()
    )
    facts: list[dict] = []
    for e in rows:
        pv, fv = e.plan_value, e.fact_value
        dev_abs = (fv - pv) if (pv is not None and fv is not None) else None
        dev_pct = (
            round((fv - pv) / pv * 100, 1)
            if (pv not in (None, 0) and fv is not None)
            else None
        )
        facts.append({
            "metric_name": e.metric_name,
            "year": e.year,
            "month": e.month,
            "plan_value": pv,
            "fact_value": fv,
            "deviation_abs": dev_abs,
            "deviation_pct": dev_pct,
        })
    return facts


@router.post("/")
def export_report(
    req: ExportRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_not_owner),
):
    # A report is built for the selected project(s), or in bulk for one kind:
    # all contracts ("smart") or all regular projects ("regular").
    bulk = not req.project_ids
    if bulk and req.project_kind == "all":
        raise HTTPException(status_code=400, detail="Необходимо выбрать проект")

    # Load projects
    q = db.query(Project)
    if bulk and req.project_kind == "smart":
        q = q.filter(Project.project_type == "smart_contract")
    elif bulk:
        q = q.filter(or_(Project.project_type.is_(None), Project.project_type != "smart_contract"))
    else:
        q = q.filter(Project.id.in_(req.project_ids))

    # An owner may only export their own projects — never another owner's data
    # via a directly-supplied project_id (IDOR). CEO/CFO/manager see the whole
    # portfolio by design.
    if current_user.role == "owner":
        q = q.filter(Project.user_id == current_user.id)

    projects_orm = q.order_by(Project.created_at.desc()).all()

    if not projects_orm:
        raise HTTPException(status_code=404, detail="Контракты не найдены" if bulk and req.project_kind == "smart" else "Проекты не найдены")

    projects = [_project_to_dict(p) for p in projects_orm]
    # Attach the Факт/План metrics so the PDF report can include them.
    for p in projects:
        p["fact_entries"] = _fact_entries_for(db, p["id"])
    stats    = _compute_stats(projects_orm)

    # Sanitize any AI-stored commentary already on the project (risk-score output
    # may contain truncated JSON) so the report never renders raw JSON blobs.
    for p in projects:
        rd = p.get("risks_data")
        if isinstance(rd, dict) and rd.get("commentary"):
            rd["commentary"] = _clean_ai_text(rd["commentary"])

    # AI generation (optional) — per-project commentary only.
    # Respect the global AI egress gate: never call external providers when
    # AI is disabled, even if the client requested include_ai.
    # Bulk reports skip AI: one model call per project would run
    # past the proxy timeout.
    include_ai = req.include_ai and not bulk
    ai_commentaries: dict[int, str] = {}
    portfolio_commentary = ""

    if include_ai and settings_store.is_ai_enabled():
        for p in projects:
            try:
                result = ai_service.analyze_project(p, p.get("metrics") or {})
                ai_commentaries[p["id"]] = _clean_ai_text(result)
            except Exception:
                ai_commentaries[p["id"]] = ""

    # Build and return the file
    if req.format == "excel":
        buf = build_excel(
            projects=projects,
            stats=stats,
            detail_level=req.detail_level,
            include_ai=include_ai,
            ai_commentaries=ai_commentaries,
            period_label=req.period_label,
        )
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename   = "report.xlsx"
    else:
        buf = build_pdf(
            projects=projects,
            stats=stats,
            detail_level=req.detail_level,
            include_ai=include_ai,
            portfolio_commentary=portfolio_commentary,
            ai_commentaries=ai_commentaries,
            period_label=req.period_label,
            generated_by=current_user.full_name or current_user.username,
        )
        media_type = "application/pdf"
        filename   = "report.pdf"

    if bulk:
        ext = "xlsx" if req.format == "excel" else "pdf"
        name = f"{'Все_контракты' if req.project_kind == 'smart' else 'Все_проекты'}_{_dt.date.today():%Y-%m-%d}.{ext}"
        return StreamingResponse(buf, media_type=media_type, headers=_attachment_headers(name))

    return StreamingResponse(
        buf,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Реестр контрактов ───────────────────────────────────────────────────

class ContractsRegistryRequest(BaseModel):
    format: Literal["pdf", "excel"] = "excel"
    sc_type: Optional[str] = None             # smart | leadership | None — все
    statuses: List[str] = []
    date_from: Optional[_date] = None
    date_to: Optional[_date] = None
    owner_id: Optional[int] = None


@router.post("/contracts-registry")
def export_contracts_registry(
    req: ContractsRegistryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_not_owner),
):
    """Выгрузка реестра контрактов (все контракты по фильтрам, без выбора проекта)."""
    from ...services import contract_registry
    rows = contract_registry.collect(
        db, current_user, sc_type=req.sc_type, statuses=req.statuses,
        date_from=req.date_from, date_to=req.date_to, owner_id=req.owner_id,
    )
    owner_name = db.get(User, req.owner_id).full_name if req.owner_id and db.get(User, req.owner_id) else None
    filters_text = contract_registry.describe_filters(
        req.sc_type, req.statuses, req.date_from, req.date_to, owner_name
    )
    stamp = _dt.date.today().strftime("%Y-%m-%d")
    if req.format == "excel":
        buf = contract_registry.build_excel(rows, filters_text)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        name = f"Реестр_контрактов_{stamp}.xlsx"
    else:
        buf = contract_registry.build_pdf(rows, filters_text, current_user.full_name)
        media_type = "application/pdf"
        name = f"Реестр_контрактов_{stamp}.pdf"
    return StreamingResponse(buf, media_type=media_type, headers=_attachment_headers(name))


def _attachment_headers(filename: str) -> dict:
    """Content-Disposition с кириллическим именем файла (RFC 5987)."""
    from urllib.parse import quote
    ascii_name = filename.encode("ascii", "ignore").decode() or "report"
    return {"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"}
