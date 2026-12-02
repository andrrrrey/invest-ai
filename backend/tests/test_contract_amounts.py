"""C&B правит суммы контракта, пока он на согласовании."""

from _helpers import client, mk_user, auth, get_project, setup_route_roles
from app.database import SessionLocal
from app.models.project_change import ProjectChange
from app.services import mattermost_service


def _pending_contract(author, customer):
    r = client.post("/api/v1/projects/", headers=auth(author), json={
        "project_type": "smart_contract", "name": "Суммы", "status": "draft",
        "smart_contract_data": {
            "scType": "smart", "customerUserId": customer, "navRate": 10.0,
            "milestones": [{"name": "Этап", "rewardRub": 1000, "coins": 100}],
            "team": [{"name": "А", "coins": 100}]}})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert client.patch(f"/api/v1/projects/{pid}/status", headers=auth(author),
                        json={"status": "pending_approval"}).status_code == 200
    return pid


def _patch(uid, pid, body):
    return client.patch(f"/api/v1/projects/{pid}/contract-amounts", headers=auth(uid), json=body)


def test_cb_edits_amounts_while_pending(monkeypatch):
    monkeypatch.setattr(mattermost_service, "is_configured", lambda: False)
    roles = setup_route_roles()
    author, customer = mk_user("owner"), mk_user("manager")
    pid = _pending_contract(author, customer)
    rate = float(get_project(pid).smart_contract_data["navRate"])

    # Автор и заказчик суммы на согласовании не правят.
    assert _patch(author, pid, {"milestones": [{"index": 0, "rewardRub": 5000}]}).status_code == 403
    assert _patch(customer, pid, {"milestones": [{"index": 0, "rewardRub": 5000}]}).status_code == 403

    r = _patch(roles["cb"], pid, {
        "milestones": [{"index": 0, "rewardRub": 5000}],
        "team": [{"index": 0, "coins": round(5000 / rate)}],
        "comment": "Скорректировано по грейду",
    })
    assert r.status_code == 200, r.text
    scd = get_project(pid).smart_contract_data
    assert scd["milestones"][0]["rewardRub"] == 5000
    assert scd["milestones"][0]["coins"] == round(5000 / rate)
    assert scd["team"][0]["coins"] == round(5000 / rate)
    assert get_project(pid).status == "pending_approval"

    s = SessionLocal()
    try:
        fields = {c.field for c in s.query(ProjectChange).filter_by(project_id=pid).all()}
    finally:
        s.close()
    assert "smart_contract_data.milestones" in fields
    assert "amounts_comment" in fields


def test_team_cannot_exceed_milestone_coins(monkeypatch):
    monkeypatch.setattr(mattermost_service, "is_configured", lambda: False)
    roles = setup_route_roles()
    pid = _pending_contract(mk_user("owner"), mk_user("manager"))
    r = _patch(roles["cb"], pid, {"team": [{"index": 0, "coins": 10 ** 9}]})
    assert r.status_code == 400


def test_draft_amounts_not_editable_here():
    roles = setup_route_roles()
    author = mk_user("owner")
    r = client.post("/api/v1/projects/", headers=auth(author), json={
        "project_type": "smart_contract", "name": "Черновик", "status": "draft",
        "smart_contract_data": {"scType": "smart", "milestones": [{"name": "Э", "rewardRub": 1}]}})
    pid = r.json()["id"]
    assert _patch(roles["cb"], pid, {"milestones": [{"index": 0, "rewardRub": 5}]}).status_code == 403
