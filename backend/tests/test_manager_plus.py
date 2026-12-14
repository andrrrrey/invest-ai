"""Роль «Менеджер плюс»: правка смарт- и лидерских контрактов на любом этапе."""

from _helpers import client, mk_user, auth, get_project, setup_route_roles
from app.database import SessionLocal
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.services import mattermost_service


def _assign_manager_plus(uid):
    cfo = mk_user("cfo")
    return client.put("/api/v1/approval-roles", headers=auth(cfo), json={"manager_plus": uid})


def _contract(author, customer, **scd):
    data = {"scType": "smart", "customerUserId": customer, "navRate": 10.0,
            "milestones": [{"name": "Этап", "rewardRub": 1000, "coins": 100}],
            "team": [{"name": "А", "coins": 100}]}
    data.update(scd)
    r = client.post("/api/v1/projects/", headers=auth(author), json={
        "project_type": "smart_contract", "name": "Плюс", "status": "draft",
        "smart_contract_data": data})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _approve_all(author, pid, roles, customer):
    assert client.patch(f"/api/v1/projects/{pid}/status", headers=auth(author),
                        json={"status": "pending_approval"}).status_code == 200
    steps = client.get(f"/api/v1/projects/{pid}/route?route=contract", headers=auth(author)).json()["steps"]
    for st in steps:
        uid = customer if st["role"] == "customer" else roles[st["role"]]
        r = client.post(f"/api/v1/projects/{pid}/route/steps/{st['id']}/decision",
                        headers=auth(uid), json={"decision": "approve"})
        assert r.status_code == 200, r.text
    assert get_project(pid).status == "approved"


def _amounts(uid, pid, body):
    return client.patch(f"/api/v1/projects/{pid}/contract-amounts", headers=auth(uid), json=body)


def test_manager_plus_requires_manager_or_cfo_role(monkeypatch):
    setup_route_roles()
    assert _assign_manager_plus(mk_user("owner")).status_code == 400
    plus = mk_user("manager", full_name="Менеджер Плюс")
    r = _assign_manager_plus(plus)
    assert r.status_code == 200
    assert any(x["role"] == "manager_plus" and x["user_id"] == plus for x in r.json())
    me = client.get("/api/v1/approval-roles/me", headers=auth(plus)).json()
    assert "manager_plus" in me["roles"]


def test_manager_plus_edits_approved_smart_contract(monkeypatch):
    monkeypatch.setattr(mattermost_service, "is_configured", lambda: False)
    roles = setup_route_roles()
    author, customer = mk_user("owner"), mk_user("manager")
    pid = _contract(author, customer)
    _approve_all(author, pid, roles, customer)

    plain_manager, plus = mk_user("manager"), mk_user("manager")
    assert _assign_manager_plus(plus).status_code == 200

    # Обычный менеджер согласованный контракт не правит.
    r = client.put(f"/api/v1/projects/{pid}", headers=auth(plain_manager),
                   json={"project_type": "smart_contract", "name": "Нельзя"})
    assert r.status_code == 403
    assert _amounts(plain_manager, pid, {"milestones": [{"index": 0, "rewardRub": 2000}]}).status_code == 403

    # «Менеджер плюс» правит и контракт, и суммы — статус не меняется.
    r = client.put(f"/api/v1/projects/{pid}", headers=auth(plus),
                   json={"project_type": "smart_contract", "name": "Изменено плюсом"})
    assert r.status_code == 200, r.text
    r = _amounts(plus, pid, {"milestones": [{"index": 0, "rewardRub": 2000}],
                             "team": [{"index": 0, "coins": 100}]})
    assert r.status_code == 200, r.text
    p = get_project(pid)
    assert p.status == "approved" and p.name == "Изменено плюсом"
    assert p.smart_contract_data["milestones"][0]["rewardRub"] == 2000

    s = SessionLocal()
    try:
        assert s.query(AuditLog).filter_by(action="contract.edited_after_decision", target_id=str(pid)).count() >= 1
        # Согласовавшие узнают об изменении.
        assert s.query(Notification).filter(Notification.project_id == pid, Notification.user_id == roles["cb"],
                                            Notification.title.contains("Менеджер плюс")).count() >= 1
    finally:
        s.close()


def test_manager_plus_edits_leadership_amounts_on_any_stage(monkeypatch):
    monkeypatch.setattr(mattermost_service, "is_configured", lambda: False)
    roles = setup_route_roles()
    author, customer = mk_user("owner"), mk_user("manager")
    pid = _contract(author, customer, scType="leadership", fixedSalaryMonthly=100000, variableTotal=1000,
                    milestones=[{"name": "Этап", "deadline": "2026-12-31", "rewardRub": 1000}],
                    monthlyBreakdown=[{"key": "2026-12"}])
    plus = mk_user("manager")
    assert _assign_manager_plus(plus).status_code == 200

    # Черновик.
    assert _amounts(plus, pid, {"fixedSalaryMonthly": 120000}).status_code == 200
    # На согласовании (без перезапуска маршрута).
    assert client.patch(f"/api/v1/projects/{pid}/status", headers=auth(author),
                        json={"status": "pending_approval"}).status_code == 200
    assert _amounts(plus, pid, {"variableTotal": 5000,
                                "milestones": [{"index": 0, "rewardRub": 5000}]}).status_code == 200
    state = client.get(f"/api/v1/projects/{pid}/route?route=contract", headers=auth(author)).json()
    assert state["cycle"] == 1 and state["state"] == "in_progress"
    scd = get_project(pid).smart_contract_data
    assert scd["fixedSalaryMonthly"] == 120000
    assert scd["leadershipTotals"]["totalBonus"] == 5000

    # Снятие роли — права пропадают.
    cfo = mk_user("cfo")
    client.put("/api/v1/approval-roles", headers=auth(cfo), json={"manager_plus": None})
    assert _amounts(plus, pid, {"variableTotal": 1}).status_code == 403
