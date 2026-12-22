"""Общие хелперы для смарт- и лидерских контрактов.

Контракты хранятся в таблице ``projects`` (``project_type='smart_contract'``),
а их вид — смарт-контракт с вознаграждением в Coin или лидерский контракт —
лежит в ``smart_contract_data.scType``.
"""

from __future__ import annotations

import math

SC_TYPES = ("smart", "leadership")

SC_TYPE_LABELS = {
    "smart": "Смарт-контракт",
    "leadership": "Лидерский контракт",
}


def sc_type_of(project) -> str:
    """Вид контракта: ``smart`` (по умолчанию) или ``leadership``."""
    scd = getattr(project, "smart_contract_data", None) or {}
    return "leadership" if scd.get("scType") == "leadership" else "smart"


def to_number(value) -> float:
    """Число из JSON контракта: понимает «1 000,5»; мусор, NaN и inf — это 0."""
    if isinstance(value, str):
        value = "".join(value.split()).replace(",", ".")
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) else 0.0


def normalized_data(scd) -> dict:
    """Копия ``smart_contract_data``, безопасная для отчётов.

    JSON контракта свободной формы, и одна запись с неожиданной структурой не
    должна ронять выгрузку всех остальных контрактов.
    """
    data = dict(scd) if isinstance(scd, dict) else {}
    for key in ("milestones", "team"):
        items = data.get(key)
        data[key] = [dict(i) for i in items if isinstance(i, dict)] if isinstance(items, list) else []
        for item in data[key]:
            for field in ("rewardRub", "coins"):
                if item.get(field) is not None:
                    item[field] = to_number(item[field])
    if not isinstance(data.get("leadershipTotals"), dict):
        data["leadershipTotals"] = {}
    if data.get("variableTotal") is not None:
        data["variableTotal"] = to_number(data["variableTotal"])
    return data


def is_contract(project) -> bool:
    return (getattr(project, "project_type", None) or "") == "smart_contract"


def contract_label(project) -> str:
    return SC_TYPE_LABELS[sc_type_of(project)]


def filter_by_sc_type(projects, sc_type: str | None):
    """Отфильтровать список контрактов по виду (``None`` — без фильтра)."""
    if sc_type not in SC_TYPES:
        return list(projects)
    return [p for p in projects if sc_type_of(p) == sc_type]


def is_contract_author(project, user) -> bool:
    """Автор контракта (создатель; для старых записей без автора — ответственный).
    Только автор с ролью «Заявитель» редактирует контракт и отправляет его
    на согласование; ответственный, заказчики и куратор видят контракт
    в режиме просмотра (с комментариями)."""
    created_by = getattr(project, "created_by_id", None)
    if created_by is not None:
        return created_by == user.id
    return getattr(project, "user_id", None) == user.id


def curator_id(project):
    scd = getattr(project, "smart_contract_data", None) or {}
    try:
        return int(scd.get("curatorUserId")) or None
    except (TypeError, ValueError):
        return None


def member_ids(project) -> set:
    """Сотрудники, которым контракт виден: ответственный, автор, заказчики, куратор."""
    from .route_service import customer_ids
    ids = {getattr(project, "user_id", None), getattr(project, "created_by_id", None), curator_id(project)}
    ids.update(customer_ids(project))
    ids.discard(None)
    return ids
