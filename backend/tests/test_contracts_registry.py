"""Пункт 11 КП: отчёт «Реестр контрактов»."""

import io

from openpyxl import load_workbook

from _helpers import client, mk_user, auth, mk_contract


def test_registry_excel_with_filters():
    cfo = mk_user("cfo")
    owner = mk_user("owner")
    smart = mk_contract(owner, "smart", "approved", navRate=10.0, customerName="Заказчиков",
                        milestones=[{"name": "Э1", "rewardRub": 1000, "coins": 100, "status": "paid"},
                                    {"name": "Э2", "rewardRub": 500, "coins": 50}])
    lead = mk_contract(owner, "leadership", "draft", leadershipTotals={"grand": 900000})

    r = client.post("/api/v1/export/contracts-registry", headers=auth(cfo),
                    json={"format": "excel", "owner_id": owner})
    assert r.status_code == 200, r.text
    assert "filename*=UTF-8''" in r.headers["content-disposition"]
    ws = load_workbook(io.BytesIO(r.content)).active
    header = [c.value for c in ws[4]]
    assert header[:5] == ["№", "Контракт", "Тип", "Статус", "Этап согласования"]
    rows = [[c.value for c in row] for row in ws.iter_rows(min_row=5, max_row=6)]
    by_type = {row[2]: row for row in rows}
    assert by_type["Смарт-контракт"][9] == 1500 and by_type["Смарт-контракт"][10] == 150
    assert by_type["Смарт-контракт"][12] == "1/2"
    assert by_type["Лидерский контракт"][9] == 900000

    r = client.post("/api/v1/export/contracts-registry", headers=auth(cfo),
                    json={"format": "excel", "owner_id": owner, "sc_type": "leadership", "statuses": ["draft"]})
    ws = load_workbook(io.BytesIO(r.content)).active
    names = [ws.cell(row=i, column=3).value for i in range(5, ws.max_row)]
    assert names == ["Лидерский контракт"]


def test_registry_pdf_and_owner_blocked():
    cfo = mk_user("cfo")
    r = client.post("/api/v1/export/contracts-registry", headers=auth(cfo), json={"format": "pdf"})
    assert r.status_code == 200 and r.content[:4] == b"%PDF"
    owner = mk_user("owner")
    assert client.post("/api/v1/export/contracts-registry", headers=auth(owner), json={}).status_code == 403


# Одна запись с нестандартными данными не должна ронять выгрузку всех контрактов.
_ODD = [
    {"customerName": "Рога\x0bКопыта", "shortDescription": "a\x0bb"},
    {"customerName": "=1+x"},
    {"customerName": {"id": 1}, "curator": ["Иванов", "Петров"]},
    {"milestones": [None, {"name": "Э", "rewardRub": "1 000", "coins": "nan"}]},
    {"milestones": {"a": 1}, "team": "x", "leadershipTotals": "x"},
]


def _all_contracts(cfo, fmt):
    registry = client.post("/api/v1/export/contracts-registry", headers=auth(cfo), json={"format": fmt})
    detailed = client.post("/api/v1/export/", headers=auth(cfo),
                           json={"format": fmt, "project_kind": "smart", "include_ai": True})
    assert registry.status_code == 200, registry.text
    assert detailed.status_code == 200, detailed.text
    return registry, detailed


def test_all_contracts_export_survives_odd_data():
    cfo = mk_user("cfo")
    owner = mk_user("owner")
    ids = [mk_contract(owner, "leadership" if i == 4 else "smart", "approved", **d) for i, d in enumerate(_ODD)]
    ids.append(mk_contract(owner, "smart", "rejected",
                           milestones=[{"name": "Этап А", "deadline": "2026-05-01", "rewardRub": 5}]))

    registry, detailed = _all_contracts(cfo, "excel")
    ws = load_workbook(io.BytesIO(registry.content)).active
    assert "за всё время" in ws["A2"].value
    customers = [(c.value, c.data_type) for c in ws["G"]]
    assert ("=1+x", "s") in customers and ("Рога Копыта", "s") in customers
    assert 1000 in [c.value for c in ws["J"]]

    wb = load_workbook(io.BytesIO(detailed.content))
    exported = {c.value for c in wb["Смарт-контракты"]["A"]}
    assert set(ids) <= exported
    assert "AI-комментарии" not in wb.sheetnames
    stages = [[c.value for c in row] for row in wb["Milestones"].iter_rows(min_row=2)]
    assert any(row[1] == "Этап А" and row[3] == "2026-05-01" for row in stages)

    for r in _all_contracts(cfo, "pdf"):
        assert r.content[:4] == b"%PDF"


def test_bulk_export_only_for_contracts():
    cfo = mk_user("cfo")
    for kind in ("all", "regular"):
        r = client.post("/api/v1/export/", headers=auth(cfo), json={"format": "excel", "project_kind": kind})
        assert r.status_code == 400
