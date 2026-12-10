"""BI API (выгрузка для Superset): служебный токен, JSON/CSV, инкремент, аудит."""

import datetime as dt

from _helpers import client, mk_user, mk_contract, auth
from app.database import SessionLocal
from app.models.audit_log import AuditLog
from app.models.fact_entry import FactEntry

TOKEN = "bi-secret-token-123"
H = {"Authorization": f"Bearer {TOKEN}"}


def _enable(monkeypatch, anonymize=False):
    monkeypatch.setenv("BI_API_TOKENS", f"superset={TOKEN}")
    monkeypatch.setenv("BI_ANONYMIZE", "1" if anonymize else "0")


def test_disabled_without_tokens(monkeypatch):
    monkeypatch.delenv("BI_API_TOKENS", raising=False)
    assert client.get("/api/v1/bi/projects", headers=H).status_code == 404


def test_requires_valid_service_token(monkeypatch):
    _enable(monkeypatch)
    assert client.get("/api/v1/bi/projects").status_code == 401
    assert client.get("/api/v1/bi/projects", headers={"Authorization": "Bearer wrong"}).status_code == 401
    # Пользовательский JWT не подходит — только служебный токен.
    assert client.get("/api/v1/bi/projects", headers=auth(mk_user("cfo"))).status_code == 401


def test_contracts_json_team_and_audit(monkeypatch):
    _enable(monkeypatch)
    owner = mk_user("owner")
    pid = mk_contract(owner, status="pending_approval", curator="Куратор Петров",
                      team=[{"name": "Иванов", "role": "dev", "coins": 10}, {"name": "Сидоров", "coins": 5}],
                      milestones=[{"name": "Этап", "rewardRub": 1000, "coins": 100}])
    r = client.get("/api/v1/bi/contracts", headers=H, params={"limit": 10000})
    assert r.status_code == 200
    body = r.json()
    row = next(i for i in body["items"] if i["id"] == pid)
    assert row["status"] == "pending_approval" and row["reward_rub"] == 1000 and row["team_size"] == 2
    assert row["curator"] == "Куратор Петров"

    team = client.get("/api/v1/bi/contract-team", headers=H, params={"limit": 10000}).json()["items"]
    assert [t["member_name"] for t in team if t["contract_id"] == pid] == ["Иванов", "Сидоров"]

    s = SessionLocal()
    try:
        assert s.query(AuditLog).filter_by(action="bi.export", actor_id="svc:superset", target_id="contracts").count() >= 1
    finally:
        s.close()


def test_anonymize_names(monkeypatch):
    _enable(monkeypatch, anonymize=True)
    pid = mk_contract(mk_user("owner"), team=[{"name": "Иванов Иван", "coins": 1}])
    team = client.get("/api/v1/bi/contract-team", headers=H, params={"limit": 10000}).json()["items"]
    names = [t["member_name"] for t in team if t["contract_id"] == pid]
    assert names[0].startswith("Сотрудник-") and "Иванов" not in names[0]
    # Метка стабильна между выгрузками.
    again = client.get("/api/v1/bi/contract-team", headers=H, params={"limit": 10000}).json()["items"]
    assert [t["member_name"] for t in again if t["contract_id"] == pid] == names


def test_csv_pagination_and_updated_since(monkeypatch):
    _enable(monkeypatch)
    pid = mk_contract(mk_user("owner"))
    s = SessionLocal()
    try:
        for m in (1, 2, 3):
            s.add(FactEntry(project_id=pid, year=2026, month=m, metric_name="revenue",
                            plan_value=100.0, fact_value=90.0 + m))
        s.commit()
    finally:
        s.close()

    r = client.get("/api/v1/bi/cashflows", headers=H, params={"format": "csv", "limit": 10000})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8")
    assert text.startswith("﻿id,project_id,year,month,metric_name")
    total = int(r.headers["X-Total-Count"])
    assert total >= 3

    page = client.get("/api/v1/bi/cashflows", headers=H, params={"limit": 2, "offset": 0}).json()
    assert page["total"] == total and len(page["items"]) == 2

    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
    assert client.get("/api/v1/bi/cashflows", headers=H, params={"updated_since": future}).json()["total"] == 0
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat()
    assert client.get("/api/v1/bi/projects", headers=H,
                      params={"updated_since": past, "limit": 10000}).json()["total"] >= 1
    assert client.get("/api/v1/bi/projects", headers=H, params={"updated_since": "вчера"}).status_code == 400


def test_other_datasets_respond(monkeypatch):
    _enable(monkeypatch)
    for path in ("projects", "milestones", "tranches", "approval-steps", "portfolio-stats"):
        r = client.get(f"/api/v1/bi/{path}", headers=H)
        assert r.status_code == 200, (path, r.text)
        assert "items" in r.json()
    assert client.get("/api/v1/bi/portfolio-stats", headers=H, params={"format": "csv"}).status_code == 200
