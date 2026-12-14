"""Менеджер/CFO меняют контракт на этапе согласования: маршрут продолжается."""

from _helpers import client, mk_user, auth, get_project, setup_route_roles
from app.database import SessionLocal
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.project_change import ProjectChange
from app.services import mattermost_service


def _scd(customers, **extra):
    data = {"scType": "smart", "customerUserIds": customers, "customerUserId": customers[0] if customers else None,
            "navRate": 10.0, "curator": "Старый куратор",
            "milestones": [{"name": "Этап", "rewardRub": 1000, "coins": 100}],
            "team": [{"name": "А", "coins": 100}]}
    data.update(extra)
    return data


def _submitted_contract(monkeypatch, customers):
    monkeypatch.setattr(mattermost_service, "is_configured", lambda: False)
    roles = setup_route_roles()
    author = mk_user("owner")
    r = client.post("/api/v1/projects/", headers=auth(author), json={
        "project_type": "smart_contract", "name": "На согласовании", "status": "draft",
        "smart_contract_data": _scd(customers)})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    r = client.patch(f"/api/v1/projects/{pid}/status", headers=auth(author), json={"status": "pending_approval"})
    assert r.status_code == 200, r.text
    return roles, author, pid


def _route(uid, pid):
    return client.get(f"/api/v1/projects/{pid}/route?route=contract", headers=auth(uid)).json()


def _decide(uid, pid, step_id):
    return client.post(f"/api/v1/projects/{pid}/route/steps/{step_id}/decision",
                       headers=auth(uid), json={"decision": "approve"})


def _put(uid, pid, scd, **extra):
    return client.put(f"/api/v1/projects/{pid}", headers=auth(uid),
                      json={"project_type": "smart_contract", "smart_contract_data": scd, **extra})


def test_manager_edits_team_and_curator_route_continues(monkeypatch):
    customer = mk_user("owner", full_name="Заказчик Один")
    roles, author, pid = _submitted_contract(monkeypatch, [customer])
    steps = {s["role"]: s["id"] for s in _route(author, pid)["steps"]}
    assert _decide(roles["cb"], pid, steps["cb"]).status_code == 200

    manager = mk_user("manager")
    curator = mk_user("owner", full_name="Новый Куратор")
    scd = _scd([customer], curator="Новый Куратор", curatorUserId=curator,
               team=[{"name": "А", "coins": 50}, {"name": "Б", "coins": 50}])
    r = _put(manager, pid, scd)
    assert r.status_code == 200, r.text

    p = get_project(pid)
    assert p.status == "pending_approval"
    assert p.smart_contract_data["curatorUserId"] == curator
    assert len(p.smart_contract_data["team"]) == 2
    # Маршрут не перезапущен: согласование C&B сохранено, остальные решают.
    state = _route(author, pid)
    assert state["cycle"] == 1
    assert [s["status"] for s in state["steps"]] == ["approved", "active", "active", "active"]

    s = SessionLocal()
    try:
        fields = {c.field for c in s.query(ProjectChange).filter_by(project_id=pid).all()}
        assert {"smart_contract_data.team", "smart_contract_data.curator"} <= fields
        assert s.query(AuditLog).filter_by(action="contract.edited_on_approval", target_id=str(pid)).count() == 1
        titles = [n.title for n in s.query(Notification).filter_by(project_id=pid, user_id=customer).all()]
        assert any("изменён на этапе согласования" in t for t in titles)
        assert s.query(Notification).filter(Notification.project_id == pid, Notification.user_id == author,
                                            Notification.title.contains("изменён")).count() == 1
        # Уже согласовавший C&B тоже узнаёт об изменении.
        assert s.query(Notification).filter(Notification.project_id == pid, Notification.user_id == roles["cb"],
                                            Notification.title.contains("изменён")).count() == 1
    finally:
        s.close()


def test_cfo_can_edit_on_approval_owner_and_ceo_cannot(monkeypatch):
    customer = mk_user("owner")
    _, author, pid = _submitted_contract(monkeypatch, [customer])
    assert _put(author, pid, _scd([customer]), name="X").status_code == 403
    assert _put(mk_user("ceo"), pid, _scd([customer]), name="X").status_code == 403
    assert _put(mk_user("cfo"), pid, _scd([customer]), name="Новое имя").status_code == 200
    assert get_project(pid).name == "Новое имя"


def test_replace_customer_rebuilds_route(monkeypatch):
    old, new = mk_user("owner", full_name="Старый Заказчик"), mk_user("owner", full_name="Новый Заказчик")
    roles, author, pid = _submitted_contract(monkeypatch, [old])
    steps = {s["role"]: s["id"] for s in _route(author, pid)["steps"]}
    _decide(roles["cb"], pid, steps["cb"])

    manager = mk_user("manager")
    assert _put(manager, pid, _scd([new])).status_code == 200
    state = _route(author, pid)
    by = [(s["role"], s["assignee"], s["status"]) for s in state["steps"]]
    assert by[0][2] == "approved"
    assert ("customer", "Старый Заказчик", "cancelled") in by
    assert ("customer", "Новый Заказчик", "active") in by
    assert [s["status"] for s in state["steps"] if s["role"] in ("treasurer", "cfo")] == ["active", "active"]

    s = SessionLocal()
    try:
        assert s.query(Notification).filter_by(project_id=pid, user_id=new).count() >= 1
    finally:
        s.close()
    # Новый заказчик согласует — его этап закрыт, остальные ещё решают.
    active = next(st for st in state["steps"] if st["status"] == "active" and st["role"] == "customer")
    assert _decide(new, pid, active["id"]).status_code == 200
    assert [st["role"] for st in _route(author, pid)["steps"] if st["status"] == "active"] == ["treasurer", "cfo"]


def test_added_customer_gets_active_step_at_once(monkeypatch):
    first, extra = mk_user("owner"), mk_user("owner", full_name="Доп Заказчик")
    roles, author, pid = _submitted_contract(monkeypatch, [first])
    steps = {s["role"]: s["id"] for s in _route(author, pid)["steps"]}
    _decide(roles["cb"], pid, steps["cb"])
    _decide(first, pid, steps["customer"])
    assert _put(mk_user("manager"), pid, _scd([first, extra])).status_code == 200
    state = _route(author, pid)
    assert [(s["role"], s["status"]) for s in state["steps"]] == [
        ("cb", "approved"), ("customer", "approved"), ("customer", "active"),
        ("treasurer", "active"), ("cfo", "active"),
    ]
    assert state["steps"][2]["assignee"] == "Доп Заказчик"


def test_removing_all_customers_rejected(monkeypatch):
    customer = mk_user("owner")
    _, author, pid = _submitted_contract(monkeypatch, [customer])
    r = _put(mk_user("manager"), pid, _scd([], customerUserId=None))
    assert r.status_code == 400
    assert get_project(pid).smart_contract_data["customerUserIds"] == [customer]


def test_treasurer_rate_kept_when_wizard_omits_flags(monkeypatch):
    customer = mk_user("owner")
    roles, author, pid = _submitted_contract(monkeypatch, [customer])
    steps = {s["role"]: s["id"] for s in _route(author, pid)["steps"]}
    _decide(roles["cb"], pid, steps["cb"])
    _decide(customer, pid, steps["customer"])
    r = client.post(f"/api/v1/projects/{pid}/route/steps/{steps['treasurer']}/decision",
                    headers=auth(roles["treasurer"]), json={"decision": "approve", "nav_rate": 25.0})
    assert r.status_code == 200
    # Мастер не присылает navRateManual — курс казначея должен сохраниться.
    assert _put(mk_user("manager"), pid, _scd([customer], navRate=25.0, curator="Другой")).status_code == 200
    scd = get_project(pid).smart_contract_data
    assert scd["navRate"] == 25.0 and scd["navRateManual"] is True


def _approve_all(roles, customer, author, pid):
    for st in _route(author, pid)["steps"]:
        uid = {"cb": roles["cb"], "customer": customer, "treasurer": roles["treasurer"], "cfo": roles["cfo"]}[st["role"]]
        assert _decide(uid, pid, st["id"]).status_code == 200
    assert get_project(pid).status == "approved"


def test_approved_contract_editable_only_by_cfo(monkeypatch):
    customer = mk_user("owner")
    roles, author, pid = _submitted_contract(monkeypatch, [customer])
    _approve_all(roles, customer, author, pid)
    assert _put(mk_user("manager"), pid, _scd([customer]), name="X").status_code == 403
    assert _put(author, pid, _scd([customer]), name="X").status_code == 403

    # Исполнение уже идёт: статус и отчёт по этапу, отметка о выплате участнику.
    s = SessionLocal()
    try:
        from app.models.project import Project
        p = s.get(Project, pid)
        scd = dict(p.smart_contract_data)
        scd["milestones"] = [{**scd["milestones"][0], "status": "achieved", "report": "готово"}]
        scd["team"] = [{**scd["team"][0], "paid": True}]
        p.smart_contract_data = scd
        s.commit()
    finally:
        s.close()

    cfo = mk_user("cfo")
    new_scd = _scd([customer], team=[{"name": "А", "coins": 60}, {"name": "Б", "coins": 40}])
    r = _put(cfo, pid, new_scd)
    assert r.status_code == 200, r.text
    p = get_project(pid)
    assert p.status == "approved"
    team = p.smart_contract_data["team"]
    assert [t["name"] for t in team] == ["А", "Б"] and team[0]["paid"] is True and "paid" not in team[1]
    ms = p.smart_contract_data["milestones"][0]
    assert ms["status"] == "achieved" and ms["report"] == "готово"

    s = SessionLocal()
    try:
        assert s.query(ProjectChange).filter_by(project_id=pid, field="smart_contract_data.team").count() == 1
        assert s.query(AuditLog).filter_by(action="contract.edited_after_decision", target_id=str(pid)).count() == 1
        assert s.query(Notification).filter(Notification.project_id == pid, Notification.user_id == author,
                                            Notification.title.contains("CFO изменил")).count() == 1
    finally:
        s.close()


def test_rejected_contract_editable_only_by_cfo(monkeypatch):
    customer = mk_user("owner")
    _, author, pid = _submitted_contract(monkeypatch, [customer])
    cfo = mk_user("cfo")
    r = client.patch(f"/api/v1/projects/{pid}/status", headers=auth(cfo),
                     json={"status": "rejected", "comment": "нет бюджета"})
    assert r.status_code == 200
    assert _put(mk_user("manager"), pid, _scd([customer]), name="X").status_code == 403
    assert _put(cfo, pid, _scd([customer]), name="Переименован").status_code == 200
    p = get_project(pid)
    assert p.status == "rejected" and p.name == "Переименован"
