"""Массовая выгрузка всех обычных (не контрактных) проектов."""

import io

from openpyxl import load_workbook

from app.database import SessionLocal
from app.models.project import Project
from _helpers import client, mk_user, auth, mk_contract

_ROWS = [
    {"project_type": "investment", "status": "approved",
     "metrics": {"npv": 100, "irr": 12.5, "annualRevenue": [1, 2, 3]}},
    {"project_type": None, "metrics": {"npv": 5}},  # старые записи без типа
    {"project_type": "operational", "status": "rejected",
     "financial_model": {"op_budget_rows": [{"category": "ФОТ", "annual_totals": ["1 000", 5]}]}},
    # Нестандартные данные не должны ронять выгрузку остальных.
    {"project_type": "investment", "name": "=1+x\x0b", "metrics": {"npv": "x", "irr": "н/д", "revenue": 5, "totalCosts": 1},
     "risks_data": {"ai_assessment": "x", "risks": 5}},
    {"project_type": "investment", "metrics": [1], "risks_data": "x", "financial_model": "x", "value_score_data": [1]},
    {"project_type": "operational",
     "financial_model": {"op_budget_rows": [None, {"annual_totals": 7}], "op_value_drivers": 3},
     "risks_data": {"risk_scores": "x", "controls": 4}},
]


def _mk(**kw) -> int:
    with SessionLocal() as s:
        p = Project(**{"name": "Проект", "status": "draft", **kw})
        s.add(p)
        s.commit()
        return p.id


def test_all_regular_projects_export():
    cfo = mk_user("cfo")
    owner = mk_user("owner")
    ids = {_mk(**row) for row in _ROWS}
    contract = mk_contract(owner, "smart", "approved")
    body = {"project_kind": "regular", "detail_level": "full", "include_ai": True}

    r = client.post("/api/v1/export/", headers=auth(cfo), json={"format": "excel", **body})
    assert r.status_code == 200, r.text
    assert "filename*=UTF-8''" in r.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(r.content))
    exported = {c.value for c in wb["Все проекты"]["A"]}
    assert ids <= exported and contract not in exported
    assert {"Денежные потоки", "Заявки (операционные)", "Бюджет заявок"} <= set(wb.sheetnames)
    assert "AI-комментарии" not in wb.sheetnames
    assert 1005 in [c.value for row in wb["Бюджет заявок"].iter_rows() for c in row]

    r = client.post("/api/v1/export/", headers=auth(cfo), json={"format": "pdf", **body})
    assert r.status_code == 200 and r.content[:4] == b"%PDF"

    assert client.post("/api/v1/export/", headers=auth(owner), json={"format": "pdf", **body}).status_code == 403
