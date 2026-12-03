"""
AI service — wraps OpenAI and Anthropic APIs for project-level features:
  - generate_description: formulate project description from key fields
  - generate_risks: produce risks & assumptions analysis
  - generate_risk_score: AI risk scoring for operational projects
  - analyze_project: detect anomalies, compare with portfolio median

Active provider is controlled via settings_store.get_ai_provider() ('openai' | 'anthropic').
"""

import json
import logging
import re
from typing import Optional
from openai import OpenAI

from .. import settings_store
from . import anonymizer, audit_service, alert_service

logger = logging.getLogger("hermes.ai")


OPENAI_MODEL = "gpt-5.4"
ANTHROPIC_MODEL = "claude-sonnet-4-6"
ROUTERAI_BASE_URL = "https://routerai.ru/api/v1"
# Модель эмбеддингов по умолчанию (OpenAI-совместимая). Реальная берётся из
# настроек (settings_store.get_embedding_model()).
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"

SYSTEM_PROMPT = (
    "Ты — AI-ассистент инвестиционного процессора. "
    "Отвечай строго по-русски, лаконично и профессионально. "
    "Используй финансовую терминологию. "
    "Не добавляй вводных фраз вроде «Конечно!» или «С удовольствием помогу»."
)


class AIEmptyResponse(RuntimeError):
    """Провайдер ответил, но без текста (пустой content)."""


def _completion_text(response, provider: str) -> str:
    """Достать текст из ответа OpenAI-совместимого API.

    ``content`` бывает ``None`` (модель потратила весь лимит на «размышления»
    или ответ отфильтрован) или списком частей — раньше это давало пустую
    строку и оценку «по умолчанию» без объяснения причины.
    """
    choice = response.choices[0] if getattr(response, "choices", None) else None
    if choice is None:
        logger.warning("AI %s: ответ без choices", provider)
        return ""
    content = getattr(choice.message, "content", None)
    if isinstance(content, list):
        content = "".join(
            (part.get("text") if isinstance(part, dict) else getattr(part, "text", "")) or ""
            for part in content
        )
    text = (content or "").strip()
    if not text:
        usage = getattr(response, "usage", None)
        logger.warning(
            "AI %s: пустой ответ (finish_reason=%s, model=%s, usage=%s)",
            provider, getattr(choice, "finish_reason", None),
            getattr(response, "model", None), usage,
        )
    return text


def _chat_openai(prompt: str, max_tokens: int = 700) -> str:
    key = settings_store.get_openai_key()
    if not key:
        raise ValueError("OpenAI API ключ не настроен. Откройте Настройки и введите ключ.")
    response = OpenAI(api_key=key).chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        max_completion_tokens=max_tokens,
        temperature=0.4,
    )
    return _completion_text(response, "openai")


def _chat_anthropic(prompt: str, max_tokens: int = 700) -> str:
    import anthropic
    key = settings_store.get_anthropic_key()
    if not key:
        raise ValueError("Anthropic API ключ не настроен. Откройте Настройки и введите ключ.")
    message = anthropic.Anthropic(api_key=key).messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=max_tokens,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(getattr(b, "text", "") or "" for b in (message.content or [])).strip()
    if not text:
        logger.warning("AI anthropic: пустой ответ (stop_reason=%s)", getattr(message, "stop_reason", None))
    return text


def _chat_routerai(prompt: str, max_tokens: int = 700) -> str:
    key = settings_store.get_routerai_key()
    if not key:
        raise ValueError("RouterAI API ключ не настроен. Откройте Настройки и введите ключ.")
    model = settings_store.get_routerai_model()
    response = OpenAI(api_key=key, base_url=ROUTERAI_BASE_URL).chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        max_tokens=max_tokens,
        temperature=0.4,
    )
    return _completion_text(response, "routerai")


def _active_model_id(provider: str) -> str:
    """Return the model identifier for the active provider (for audit)."""
    if provider == "anthropic":
        return ANTHROPIC_MODEL
    if provider == "routerai":
        return settings_store.get_routerai_model()
    return OPENAI_MODEL


def _dispatch(provider: str, prompt: str, max_tokens: int) -> str:
    if provider == "anthropic":
        return _chat_anthropic(prompt, max_tokens)
    if provider == "routerai":
        return _chat_routerai(prompt, max_tokens)
    return _chat_openai(prompt, max_tokens)


def _chat(
    prompt: str,
    max_tokens: int = 700,
    *,
    extra_terms: Optional[dict] = None,
    actor_type: str = "user",
    actor_id: Optional[str] = None,
    action: str = "ai.chat",
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
) -> str:
    """Единая точка общения с ИИ.

    Перед отправкой во внешнего провайдера промпт обезличивается, а в ответе
    метки восстанавливаются обратно. Каждый вызов фиксируется в журнале
    аудита (без конфиденциального текста), при ошибке — оповещение в служебный
    канал. ``extra_terms`` — заранее известные чувствительные значения
    (названия, ФИО, коды МВЗ), которые нельзя надёжно распознать по тексту.
    """
    provider = settings_store.get_ai_provider()
    model = _active_model_id(provider)

    try:
        anonymize_on = settings_store.is_anonymize_enabled()
    except Exception:
        anonymize_on = True

    if anonymize_on:
        masked, mapping = anonymizer.anonymize(prompt, extra_terms)
    else:
        masked, mapping = prompt, {}

    # Безопасные метаданные — без исходного текста.
    meta = {"entities_masked": len(mapping), "max_tokens": max_tokens}

    try:
        raw = _dispatch(provider, masked, max_tokens)
    except Exception as exc:
        audit_service.log_event(
            action=action,
            actor_type=actor_type,
            actor_id=actor_id,
            result="error",
            error_message=f"{type(exc).__name__}: {exc}",
            target_type=target_type,
            target_id=target_id,
            ai_provider=provider,
            ai_model=model,
            anonymized=anonymize_on,
            meta=meta,
        )
        alert_service.send_alert(
            f"Ошибка вызова ИИ ({provider}/{model}): {type(exc).__name__}: {exc}"
        )
        raise

    result = anonymizer.deanonymize(raw, mapping) if anonymize_on else raw

    audit_service.log_event(
        action=action,
        actor_type=actor_type,
        actor_id=actor_id,
        result="ok",
        target_type=target_type,
        target_id=target_id,
        ai_provider=provider,
        ai_model=model,
        anonymized=anonymize_on,
        meta=meta,
    )
    return result


class EmbeddingsUnavailable(RuntimeError):
    """Эмбеддинги недоступны (нет ключа/провайдера или ошибка API).

    Вызывающий код (knowledge_service) перехватывает это и уходит в
    keyword-фолбэк, не роняя основной функционал."""


def _embed_client_and_model():
    """Клиент и модель для эмбеддингов.

    Эмбеддинги работают по OpenAI-совместимому API. Провайдер routerai
    использует свой ключ и base_url; для openai/anthropic берётся ключ OpenAI
    (у Anthropic нет embeddings API). Если подходящего ключа нет —
    ``EmbeddingsUnavailable``.
    """
    provider = settings_store.get_ai_provider()
    model = settings_store.get_embedding_model()
    if provider == "routerai":
        key = settings_store.get_routerai_key()
        if not key:
            raise EmbeddingsUnavailable("RouterAI API ключ не настроен.")
        return OpenAI(api_key=key, base_url=ROUTERAI_BASE_URL), model, "routerai"
    key = settings_store.get_openai_key()
    if not key:
        raise EmbeddingsUnavailable(
            "Для эмбеддингов нужен ключ OpenAI (или переключите провайдера на RouterAI)."
        )
    return OpenAI(api_key=key), model, "openai"


def embed_texts(
    texts,
    *,
    actor_type: str = "system",
    actor_id: Optional[str] = None,
) -> list:
    """Посчитать эмбеддинги для списка текстов (единая точка егресса).

    Перед отправкой во внешний провайдер тексты обезличиваются (как и в
    ``_chat``), вызов фиксируется в аудите (``action="ai.embed"``). Возвращает
    список векторов (``list[list[float]]``) в порядке входных текстов.

    Бросает ``EmbeddingsUnavailable``, если AI выключен или нет ключа —
    knowledge_service перехватывает и уходит в keyword-поиск.
    """
    if not texts:
        return []
    if not settings_store.is_ai_enabled():
        raise EmbeddingsUnavailable("AI-функции отключены в настройках.")

    client, model, provider = _embed_client_and_model()

    try:
        anonymize_on = settings_store.is_anonymize_enabled()
    except Exception:
        anonymize_on = True

    inputs = [anonymizer.anonymize(t)[0] if anonymize_on else t for t in texts]

    try:
        response = client.embeddings.create(model=model, input=inputs)
    except Exception as exc:
        audit_service.log_event(
            action="ai.embed",
            actor_type=actor_type,
            actor_id=actor_id,
            result="error",
            error_message=f"{type(exc).__name__}: {exc}",
            ai_provider=provider,
            ai_model=model,
            anonymized=anonymize_on,
            meta={"count": len(texts)},
        )
        raise EmbeddingsUnavailable(f"{type(exc).__name__}: {exc}") from exc

    vectors = [list(item.embedding) for item in response.data]
    audit_service.log_event(
        action="ai.embed",
        actor_type=actor_type,
        actor_id=actor_id,
        result="ok",
        ai_provider=provider,
        ai_model=model,
        anonymized=anonymize_on,
        meta={"count": len(texts)},
    )
    return vectors


def _strip_fences(text: str) -> str:
    """Extract a JSON payload from an LLM response robustly.

    Handles plain JSON, ```json fenced blocks, and responses with a
    preamble/trailer around the JSON (e.g. "Вот анализ:\n```json{...}```").
    Falls back to the substring between the first '{' and the last '}'.
    """
    if not text:
        return ""
    text = text.strip()

    # 1) Prefer the content of a fenced code block, if present anywhere.
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    # 2) Otherwise (or if the fenced content still has noise), narrow down to
    #    the outermost JSON object/array by the first/last brace or bracket.
    start_candidates = [i for i in (text.find("{"), text.find("[")) if i != -1]
    end_candidates = [i for i in (text.rfind("}"), text.rfind("]")) if i != -1]
    if start_candidates and end_candidates:
        start = min(start_candidates)
        end = max(end_candidates)
        if end > start:
            text = text[start:end + 1]

    return text.strip()


def _loads_lenient(text: str) -> Optional[dict]:
    """Разобрать JSON-объект из ответа модели — максимально терпимо.

    LLM часто «почти-JSON»: одинарные кавычки, незаключённые в кавычки ключи,
    висячие запятые, ``None``/``True`` вместо ``null``/``true``, обрезанный
    хвост ответа. ``json.loads`` на таком тексте падает, и вместо результата
    пользователь видел сырой JSON в интерфейсе.

    Возвращает разобранный dict или ``None``, если разобрать не удалось.
    """
    if not text:
        return None

    # 1) Строгий разбор — самый частый случай.
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, TypeError):
        pass

    # 2) Починим типичные огрехи JSON от LLM.
    fixed = text
    fixed = re.sub(r"//[^\n\r]*", "", fixed)                 # // комментарии
    fixed = re.sub(r",\s*([}\]])", r"\1", fixed)             # висячие запятые
    fixed = re.sub(r"\bNone\b", "null", fixed)               # None → null
    fixed = re.sub(r"\bTrue\b", "true", fixed)               # True → true
    fixed = re.sub(r"\bFalse\b", "false", fixed)             # False → false
    # Одинарные кавычки → двойные, но только если в тексте вообще нет
    # двойных: иначе апостроф внутри значения (например «O'Brien») был бы
    # испорчен, и разбор не удался бы вовсе.
    if '"' not in fixed:
        fixed = fixed.replace("'", '"')
    fixed = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', fixed)  # ключи без кавычек
    try:
        data = json.loads(fixed)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, TypeError):
        pass

    # 3) Обрезанный ответ — достраиваем незакрытую структуру.
    repaired = _close_truncated_json(fixed)
    if repaired is not None:
        return repaired

    # 4) Последняя попытка — вырезать внешний JSON-объект по балансу скобок
    #    (учитывая строковые литералы).
    start = fixed.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(fixed)):
        ch = fixed[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(fixed[start:i + 1])
                    if isinstance(data, dict):
                        return data
                except (json.JSONDecodeError, TypeError):
                    return None
    return None


def _close_truncated_json(text: str) -> Optional[dict]:
    """Достроить обрезанный JSON-объект.

    Модель может не успеть дописать ответ (лимит токенов обрезал его): в тексте
    остаются незакрытые скобки и/или недописанное значение.

    Стратегия: последовательно отбрасываем последний незавершённый элемент и
    закрываем скобки, пока разбор не удастся. Так сохраняется максимум
    корректных данных без мусора.
    """
    start = text.find("{")
    if start == -1:
        return None

    body = text[start:]

    # Пробуем до N раз: каждый раз отрезаем хвост и закрываем скобки.
    for _ in range(50):
        if not body.strip():
            return None
        candidate = _close_brackets(body)
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, TypeError):
            pass
        # Не сработало — отрезаем последний «кусок» и пробуем снова.
        shorter = _drop_last_element(body)
        if shorter is None or shorter == body:
            return None
        body = shorter

    return None


def _json_bracket_stack(text: str) -> list[str]:
    """Стек незакрытых скобок в тексте (строковые литералы игнорируются)."""
    stack: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
    return stack


def _close_brackets(text: str) -> str:
    """Закрыть незакрытые скобки и убрать незавершённые хвосты.

    Если текст обрывается посреди строкового литерала — закрываем кавычку.
    Висячая запятая в конце убирается.
    """
    body = text.rstrip()
    body = re.sub(r",\s*$", "", body)

    # Незакрытая строка — закрываем её.
    in_str = False
    escaped = False
    for ch in body:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
    if in_str:
        body += '"'

    # Закрываем скобки по фактическому балансу.
    for opener in reversed(_json_bracket_stack(body)):
        body += "}" if opener == "{" else "]"
    return body


def _drop_last_element(text: str) -> Optional[str]:
    """Отбросить последний незавершённый элемент JSON.

    Возвращает укороченный текст или ``None``, если укорачивать нечего.
    """
    body = text.rstrip()
    if not body:
        return None

    # Отрезаем по последней запятой на верхнем уровне.
    stack: list[str] = []
    in_str = False
    escaped = False
    last_comma = -1
    for i, ch in enumerate(body):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
        elif ch == "," and len(stack) == 1:
            last_comma = i

    if last_comma > 0:
        return body[:last_comma]

    # Запятой нет — отрезаем последний ключ вместе со значением.
    stack = []
    in_str = False
    escaped = False
    last_colon = -1
    for i, ch in enumerate(body):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
        elif ch == ":" and len(stack) == 1:
            last_colon = i

    if last_colon > 0:
        key_start = body.rfind('"', 0, last_colon)
        if key_start > 0:
            return body[:key_start].rstrip().rstrip(",").rstrip()
    return None


def _safe_commentary(text: str, limit: int = 300) -> str:
    """Подготовить текст для показа пользователю, убрав «технический» мусор.

    Сырой JSON или обрывок ответа модели не должны попадать в интерфейс —
    заменяем их человекочитаемым сообщением.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return "AI недоступен"
    # Если это явно JSON — не показываем его пользователю.
    if cleaned[0] in "{[":
        return "AI вернул ответ в неожиданном формате — оценка рисков выполнена по умолчанию. Попробуйте запустить пересчёт."
    # Многострочный «протокол» — оставляем только первые строки.
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) > 1:
        cleaned = " ".join(lines[:3])
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rsplit(" ", 1)[0] + "…"
    return cleaned


def generate_description(
    project_name: str,
    business_unit: str,
    project_type: str,
    stage: Optional[str] = None,
) -> str:
    """Generate a 2-3 paragraph project description."""
    prompt = (
        f"Сформулируй краткое описание (2-3 абзаца) инвестиционного проекта:\n"
        f"— Название: {project_name}\n"
        f"— Тип: {project_type}\n"
        f"— Бизнес-юнит: {business_unit}\n"
        f"— Стадия: {stage or 'не указана'}\n\n"
        "Опиши суть проекта, ключевой бизнес-эффект и целевую аудиторию."
    )
    return _chat(
        prompt,
        max_tokens=600,
        extra_terms={"project": [project_name], "org": [business_unit]},
    )


def generate_risks(project_name: str, metrics: dict, financial_model: dict) -> dict:
    """
    Generate risks and assumptions based on financial model data.
    Returns {"risks": [...], "assumptions": "...", "ai_assessment": {...}}
    """
    prompt = (
        f"Проанализируй инвестиционный проект «{project_name}».\n"
        f"Ключевые метрики:\n"
        f"  NPV: {metrics.get('npv', 0):,.0f} ₽\n"
        f"  IRR: {metrics.get('irr', 'н/д')}%\n"
        f"  LTV/CAC: {metrics.get('ltvCac', 0)}\n"
        f"  DPP: {metrics.get('dpp', 'н/д')} лет\n"
        f"  Средний квартальный отток: {metrics.get('avgChurn', 0)}%\n"
        f"  Модель выручки: {financial_model.get('revenueModel', 'н/д')}\n\n"
        "Верни JSON (только JSON, без Markdown):\n"
        '{"risks": ["Технические: ...", "Рыночные: ...", "Операционные: ...", "Финансовые: ..."],'
        '"assumptions": "2-3 предложения о ключевых допущениях",'
        '"ai_assessment": {"risk_level": "низкий|средний|высокий",'
        '"recommendation": "текст", "weaknesses": ["слабое место 1", "слабое место 2"]}}'
    )
    text = _strip_fences(_chat(prompt, max_tokens=900))
    data = _loads_lenient(text)
    if data is not None:
        return data
    return {
        "risks": ["Не удалось разобрать ответ AI — риски оценены по умолчанию"],
        "assumptions": _safe_commentary(text, limit=500),
        "ai_assessment": {"risk_level": "средний", "recommendation": "", "weaknesses": []},
    }


def generate_risk_score(application: dict) -> dict:
    """
    Generate AI Risk Score for a type 1.2 operational investment request.
    Returns risk levels, recommendations, routing suggestion, and manual review flag.
    """
    vs = application.get("value_score_data", {}) or {}
    prompt = (
        f"Ты — AI-инвестиционный процессор. Оцени риски операционной инвестиционной заявки.\n\n"
        f"Инициатива: {application.get('name', 'не указана')}\n"
        f"Категория: {application.get('op_category', '—')}\n"
        f"МВЗ: {application.get('op_mvz_main', '—')} / {application.get('op_mvz_sub1', '—')} / {application.get('op_mvz_sub2', '—')}\n"
        f"Тип инвестиции: {application.get('op_investment_type', '—')}\n"
        f"Запрашиваемый ресурс: {application.get('op_requested_resource', '—')}\n"
        f"Инвестиционный тезис: {application.get('op_investment_thesis', '—')}\n"
        f"Value drivers: {application.get('op_value_drivers', [])}\n"
        f"Метрики: {application.get('op_metrics', '—')}\n"
        f"Baseline: {application.get('op_baseline', '—')}\n"
        f"Target: {application.get('op_target', '—')}\n"
        f"Экономика/Payback: {application.get('op_economics', '—')}\n"
        f"Stop-loss критерии: {application.get('op_stop_loss', '—')}\n"
        f"Stage-gates: {application.get('op_stage_gates', '—')}\n\n"
    )
    budget_rows = application.get("op_budget_rows", [])
    if budget_rows:
        budget_lines = []
        for row in budget_rows:
            cat = row.get("category") or "—"
            totals = row.get("annual_totals", [])
            totals_str = ", ".join(f"Год {i+1}: {v:,.0f} ₽" for i, v in enumerate(totals))
            budget_lines.append(f"  {cat}: {totals_str}")
        prompt += "Бюджет по статьям:\n" + "\n".join(budget_lines) + "\n\n"
    prompt += (
        f"Value Score: {vs.get('total', '—')} / 50 (зона: {vs.get('band', '—')})\n"
        f"  - Влияние на EV (x3): {vs.get('ev_impact', '—')}\n"
        f"  - Срочность (x2): {vs.get('urgency', '—')}\n"
        f"  - Прогнозируемость ROI (x1): {vs.get('roi_predictability', '—')}\n"
        f"  - Масштабируемость (x2): {vs.get('scalability', '—')}\n"
        f"  - Unit-экономика (x2): {vs.get('unit_economics', '—')}\n\n"
        "Верни строго JSON (только JSON, без Markdown). Поле commentary — первым, "
        "каждый пункт списков — одно короткое предложение:\n"
        '{"commentary": "2-3 предложения с ключевым выводом",'
        '"overall_risk": "низкий|умеренный|высокий",'
        '"risk_scores": {"execution_risk": 1-5, "market_risk": 1-5, "financial_risk": 1-5, "strategic_risk": 1-5},'
        '"recommended_route": "fast_track|efficiency_play|backlog_stop",'
        '"manual_review_required": true|false,'
        '"risk_reasons": ["причина 1", "причина 2", "причина 3"],'
        '"controls": ["контроль 1", "контроль 2"],'
        '"stage_gate_recommendations": ["критерий 1", "критерий 2"]}\n\n'
        "ВАЖНЫЕ ПРАВИЛА ДЛЯ manual_review_required:\n"
        "- Устанавливай manual_review_required: TRUE только для ПОГРАНИЧНЫХ или СЛОЖНЫХ случаев: "
        "умеренный риск, неоднозначные метрики, нетипичная ситуация, требующая экспертного суждения.\n"
        "- Устанавливай manual_review_required: FALSE для ОЧЕВИДНО НЕПОДХОДЯЩИХ проектов: "
        "все risk_scores >= 4, очень низкий Value Score (< 15), отсутствие экономики, "
        "явная нежизнеспособность. Такие проекты получают recommended_route: 'backlog_stop' автоматически.\n"
        "- Устанавливай manual_review_required: FALSE и для ЯВНО ХОРОШИХ проектов (fast_track/efficiency_play).\n"
        "- recommended_route должен быть одним из: fast_track, efficiency_play, backlog_stop "
        "(НЕ используй 'manual_review' в качестве маршрута)."
    )
    risk_terms = {
        "project": [application.get("name")] if application.get("name") else [],
        "mvz": [
            application.get("op_mvz_main"),
            application.get("op_mvz_sub1"),
            application.get("op_mvz_sub2"),
        ],
    }
    # Ответ на русском «съедает» много токенов: при лимите 1000 JSON обрезался,
    # и последнее поле (commentary) терялось — в интерфейсе было «AI недоступен».
    text = _strip_fences(_chat(prompt, max_tokens=2500, extra_terms=risk_terms))
    if not text:
        # Пустой ответ (обрезан/отфильтрован у провайдера) — одна повторная попытка
        # с большим лимитом, потом честная ошибка вместо оценки «по умолчанию».
        text = _strip_fences(_chat(prompt, max_tokens=4000, extra_terms=risk_terms))
    if not text:
        raise AIEmptyResponse(
            "Модель вернула пустой ответ. Попробуйте пересчитать или выберите другую модель в Настройках."
        )
    data = _loads_lenient(text)
    if data is not None:
        return _normalize_risk_score(data)
    # Ответ разобрать не удалось — отдаём оценку по умолчанию с понятным
    # текстом. Сырой JSON в поле commentary попадать не должен: пользователь
    # видит блок «Общий уровень риска», а не отладочный вывод модели.
    return {
        "overall_risk": "умеренный",
        "risk_scores": {"execution_risk": 3, "market_risk": 3, "financial_risk": 3, "strategic_risk": 3},
        "risk_reasons": ["Не удалось разобрать ответ AI — оценка выполнена по умолчанию"],
        "controls": [],
        "stage_gate_recommendations": [],
        "recommended_route": "efficiency_play",
        "manual_review_required": True,
        "commentary": _safe_commentary(text),
    }


_RISK_LEVELS = ("низкий", "умеренный", "высокий")
_RISK_KEYS = ("execution_risk", "market_risk", "financial_risk", "strategic_risk")


def _normalize_risk_score(data: dict) -> dict:
    """Привести ответ модели к ожидаемой структуре Risk Score.

    Модель может вернуть лишние поля, пропустить категорию риска или указать
    уровень в другой форме («умеренный», «средний», «Moderate»). Приводим всё
    к предсказуемому виду, чтобы фронтенд всегда получал корректные данные.
    """
    out = dict(data)

    level = str(out.get("overall_risk", "") or "").strip().lower()
    aliases = {
        "средний": "умеренный",
        "moderate": "умеренный",
        "medium": "умеренный",
        "low": "низкий",
        "high": "высокий",
        "критический": "высокий",
    }
    level = aliases.get(level, level)
    out["overall_risk"] = level if level in _RISK_LEVELS else "умеренный"

    scores = out.get("risk_scores")
    if not isinstance(scores, dict):
        scores = {}
    normalized_scores = {}
    for key in _RISK_KEYS:
        raw = scores.get(key)
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            value = 3
        normalized_scores[key] = min(5, max(1, value))
    out["risk_scores"] = normalized_scores

    for key in ("risk_reasons", "controls", "stage_gate_recommendations"):
        value = out.get(key)
        if isinstance(value, str):
            out[key] = [value] if value.strip() else []
        elif not isinstance(value, list):
            out[key] = []
        else:
            out[key] = [str(v).strip() for v in value if str(v).strip()]

    route = str(out.get("recommended_route", "") or "").strip()
    out["recommended_route"] = route if route in (
        "fast_track", "efficiency_play", "backlog_stop"
    ) else "efficiency_play"

    out["manual_review_required"] = bool(out.get("manual_review_required", False))

    commentary = str(out.get("commentary", "") or "").strip()
    if not commentary:
        # Модель ответила, но без комментария (например, ответ обрезан по
        # лимиту токенов). Это не «AI недоступен» — собираем вывод из причин.
        reasons = out["risk_reasons"][:2]
        commentary = (
            "Ключевые риски: " + "; ".join(r.rstrip(".") for r in reasons) + "."
            if reasons
            else "Оценка рисков выполнена. Детали — по категориям ниже."
        )
    out["commentary"] = _safe_commentary(commentary)
    return out


def generate_portfolio_commentary(projects: list, stats: dict) -> str:
    """
    Generate a 3-4 sentence executive summary of the entire portfolio.
    Called only when include_ai=True in an export request.
    """
    approved_count  = stats.get("by_status", {}).get("approved", 0)
    pending_count   = stats.get("by_status", {}).get("pending_approval", 0)
    high_risk_count = stats.get("high_risk_count", 0)
    total_npv       = stats.get("total_npv", 0)
    avg_irr         = stats.get("avg_irr", "н/д")
    budget          = stats.get("investment_budget")
    approved_inv    = stats.get("approved_investment", 0)

    project_lines = "\n".join(
        f"  • {p.get('name', '—')} | статус: {p.get('status', '?')} "
        f"| NPV: {(p.get('metrics') or {}).get('npv', 'н/д')} ₽ "
        f"| IRR: {(p.get('metrics') or {}).get('irr', 'н/д')}%"
        for p in projects[:20]
    )

    budget_line = (
        f"Инвестиционный бюджет: {budget:,.0f} ₽, использовано: {approved_inv:,.0f} ₽."
        if budget else "Инвестиционный бюджет не задан."
    )

    prompt = (
        f"Ты — CFO-ассистент. Напиши краткое исполнительное резюме портфеля "
        f"(3-4 предложения) для управленческого отчёта.\n\n"
        f"Итого проектов: {stats.get('total', 0)}, "
        f"одобрено: {approved_count}, на рассмотрении: {pending_count}, "
        f"высокорисковых: {high_risk_count}.\n"
        f"Суммарный NPV: {total_npv:,.0f} ₽, средний IRR: {avg_irr}%.\n"
        f"{budget_line}\n\n"
        f"Проекты:\n{project_lines}\n\n"
        "Сформулируй ключевые выводы и рекомендации для руководства."
    )
    return _chat(prompt, max_tokens=400)


def analyze_fact_vs_plan(
    project_name: str,
    fact_rows: list,
    financial_model: dict,
    metrics: dict,
) -> dict:
    """
    Deep plan vs fact analysis: compares actual results against plan values
    and against the original financial model projections.
    Returns structured JSON with comment, key_deviations, model_comparison,
    npv_irr_risk, recommendations.
    """
    fm = financial_model or {}
    m = metrics or {}

    lines = []
    for e in fact_rows:
        fv = e.get("fact_value")
        pv = e.get("plan_value")
        if fv is None:
            continue
        if pv and pv != 0:
            dev = round((fv - pv) / pv * 100, 1)
            sign = "+" if dev >= 0 else ""
            icon = "✅" if dev >= -5 else ("⚠️" if dev >= -20 else "❌")
            dev_str = f"{sign}{dev}%"
        else:
            dev, sign, icon, dev_str = None, "", "—", "н/д"
        lines.append(
            f"  {icon} {e['metric_name']} {e['year']}/{e['month']:02d}: "
            f"план={pv}, факт={fv}, откл.={dev_str}"
        )

    fact_block = "\n".join(lines) or "Фактических данных не введено."

    inv = fm.get("initialInvestment") or 0
    num_years = fm.get("numYears") or "—"
    rev_model = fm.get("revenueModel") or "—"
    price = fm.get("price") or "—"
    conv = fm.get("conversionRate") or "—"
    churn = fm.get("churnRate") or "—"
    nwc = fm.get("nwc") or "—"

    npv = m.get("npv")
    irr = m.get("irr")
    dpp = m.get("dpp")
    ltv_cac = m.get("ltvCac")

    prompt = (
        f"Ты — AI-финансовый аналитик. Проведи детальный анализ план/факт для инвестиционного проекта.\n\n"
        f"ПРОЕКТ: «{project_name}»\n\n"
        f"═══ ДАННЫЕ ПЛАН / ФАКТ ═══\n{fact_block}\n\n"
        f"═══ ПАРАМЕТРЫ ФИНАНСОВОЙ МОДЕЛИ ═══\n"
        f"  Начальные инвестиции: {inv:,.0f} ₽\n"
        f"  Горизонт: {num_years} лет\n"
        f"  Модель выручки: {rev_model}\n"
        f"  Цена / ARPU: {price} ₽\n"
        f"  Конверсия: {conv}%\n"
        f"  Отток (churn): {churn}% в мес.\n"
        f"  NWC: {nwc} ₽\n\n"
        f"═══ РАСЧЁТНЫЕ ФИНАНСОВЫЕ МЕТРИКИ ═══\n"
        f"  NPV: {f'{npv:,.0f} ₽' if isinstance(npv, (int,float)) else 'н/д'}\n"
        f"  IRR: {f'{irr}%' if irr is not None else 'н/д'}\n"
        f"  DPP: {f'{dpp} лет' if dpp is not None else 'н/д'}\n"
        f"  LTV/CAC: {ltv_cac if ltv_cac is not None else 'н/д'}\n\n"
        "Проведи анализ по четырём направлениям:\n"
        "1. Ключевые отклонения от плана (особенно >±10%) — вероятные причины\n"
        "2. Как факт соотносится с параметрами финансовой модели (конверсия, отток, ARPU)\n"
        "3. Риск недостижения NPV и IRR при текущей динамике\n"
        "4. Конкретные рекомендации по корректирующим действиям\n\n"
        "Верни строго JSON (только JSON, без Markdown-блоков):\n"
        '{"comment": "2-3 предложения — общий вывод по исполнению плана",'
        '"key_deviations": ['
        '{"metric": "название метрики", "deviation_pct": число_или_null, '
        '"assessment": "норма|тревога|критично", "reason": "вероятная причина отклонения"}'
        '],'
        '"model_comparison": "1-2 предложения: как факт соотносится с параметрами модели",'
        '"npv_irr_risk": "низкий|средний|высокий",'
        '"npv_irr_comment": "1 предложение о риске достижения NPV/IRR",'
        '"recommendations": ["действие 1", "действие 2", "действие 3"]}'
    )

    text = _strip_fences(_chat(prompt, max_tokens=1000))
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {
            "comment": text[:500] if text else "Ошибка AI",
            "key_deviations": [],
            "model_comparison": "",
            "npv_irr_risk": "н/д",
            "npv_irr_comment": "",
            "recommendations": [],
        }


def analyze_project(project: dict, metrics: dict) -> dict:
    """Analyze anomalies and give AI commentary for project detail page."""
    project_type = project.get("project_type", "investment")
    project_terms = anonymizer.collect_project_terms(project)

    if project_type == "operational":
        fm = project.get("financial_model") or {}
        vs = project.get("value_score_data") or {}
        op_metric = fm.get("op_metrics") or project.get("op_metrics", "—")
        op_baseline = fm.get("op_baseline") or project.get("op_baseline", "—")
        op_target = fm.get("op_target") or project.get("op_target", "—")
        op_economics = fm.get("op_economics") or project.get("op_economics", "—")
        prompt = (
            f"Ты — AI-аналитик инвестиционного процессора. Проанализируй операционный проект.\n\n"
            f"Инициатива: «{project.get('name', '?')}» (статус: {project.get('status', '?')})\n"
            f"Категория: {fm.get('op_category') or project.get('op_category', '—')}\n"
            f"Тип инвестиции: {fm.get('op_investment_type') or project.get('op_investment_type', '—')}\n"
            f"Ключевая метрика: {op_metric}\n"
            f"Baseline: {op_baseline}\n"
            f"Target: {op_target}\n"
            f"Экономика/Payback: {op_economics}\n\n"
            f"Value Score: {vs.get('total', '—')} / 50 (зона: {vs.get('band', '—')})\n"
            f"  - Влияние на EV (×3): {vs.get('ev_impact', '—')}\n"
            f"  - Срочность (×2): {vs.get('urgency', '—')}\n"
            f"  - Прогнозируемость ROI (×1): {vs.get('roi_predictability', '—')}\n"
            f"  - Масштабируемость (×2): {vs.get('scalability', '—')}\n"
            f"  - Unit-экономика (×2): {vs.get('unit_economics', '—')}\n\n"
            "Проанализируй реалистичность метрики и целевых показателей. "
            "Выяви аномалии: слишком амбициозный Target, противоречие между метрикой и экономикой, "
            "несоответствие Value Score и заявленного эффекта.\n\n"
            "Верни строго JSON (только JSON, без Markdown):\n"
            '{"comment": "1-2 предложения общего вывода",'
            '"anomalies": ["аномалия или риск 1", "аномалия 2"],'
            '"comparison": "краткое сравнение с отраслевыми бенчмарками по данной метрике",'
            '"metrics_analysis": {'
            '"metric_name": "название метрики",'
            '"baseline_assessment": "оценка стартовой точки",'
            '"target_feasibility": "реалистичность цели: низкая|средняя|высокая",'
            '"target_feasibility_comment": "почему реалистично или нет",'
            '"recommended_tracking": "как отслеживать: ежемесячно/еженедельно и что именно"'
            "}}"
        )
        text = _strip_fences(_chat(prompt, max_tokens=700, extra_terms=project_terms))
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"comment": text, "anomalies": [], "comparison": "", "metrics_analysis": None}
    else:
        prompt = (
            f"Проект «{project.get('name', '?')}» (статус: {project.get('status', '?')}).\n"
            f"NPV: {metrics.get('npv', 0):,.0f} ₽, IRR: {metrics.get('irr', 'н/д')}%, "
            f"LTV/CAC: {metrics.get('ltvCac', 0)}, DPP: {metrics.get('dpp', 'н/д')} лет.\n\n"
            "Верни JSON (только JSON, без Markdown):\n"
            '{"comment": "1-2 предложения", "anomalies": ["аномалия если есть"], "comparison": "сравнение с похожими"}'
        )
        text = _strip_fences(_chat(prompt, max_tokens=400, extra_terms=project_terms))
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"comment": text, "anomalies": [], "comparison": ""}


def extract_requested_amount(text: str, budget_summary: str = "") -> str:
    """Extract requested monetary amount from operational request description."""
    budget_section = f"\n\n{budget_summary}" if budget_summary else ""
    prompt = (
        "Из данных операционной заявки определи ИТОГОВУЮ запрашиваемую сумму инвестиций.\n\n"
        "Правила приоритета (строго сверху вниз, остановись на первом совпадении):\n"
        "1. «Общий бюджет» — высший приоритет. Если есть «Общий бюджет: X» — вернуть X.\n"
        "2. «Итого», «Всего», «Суммарно» — вернуть следующее за ними число.\n"
        "3. «Требуемый план ФОТ», «Запрашивается», «Необходимо», «Требуемый бюджет» — вернуть следующее за ними число.\n"
        "4. Если есть «текущий лимит» и «требуемый план» — вернуть ТРЕБУЕМЫЙ ПЛАН, а НЕ дельту/увеличение.\n"
        "5. Если есть структурированный бюджет (раздел ниже) — использовать «ИТОГО за период» или «Среднемесячно».\n"
        "6. Только если ничего выше не найдено — взять единственную или первую сумму.\n"
        "7. Если сумма не определена — вернуть «не указана».\n\n"
        "ВАЖНО: НЕ выбирать первую встреченную сумму — искать САМУЮ ИТОГОВУЮ/АГРЕГИРОВАННУЮ.\n"
        "Если указан диапазон (например 3 360 000–3 600 000 ₽) — вернуть его целиком.\n\n"
        "Верни ТОЛЬКО сумму с валютой и периодом (например: «3 360 000–3 600 000 ₽/год» или «696 047 ₽/мес»).\n"
        "Никакого пояснительного текста — только сумма или «не указана».\n\n"
        f"Текст заявки:\n{text[:2500]}"
        f"{budget_section}"
    )
    return _chat(prompt, max_tokens=80)


# ── Смарт- и лидерские контракты: AI-помощник мастера и карточки ─────────

def _json_or_raise(raw: str) -> dict:
    data = json.loads(_strip_fences(raw))
    if not isinstance(data, dict):
        raise ValueError("Ожидался JSON-объект")
    return data


def _contract_kind(sc_type: str) -> str:
    return "лидерского контракта (оклад + премии в рублях)" if sc_type == "leadership" \
        else "смарт-контракта (вознаграждение команды в Coin по достижении этапов)"


def generate_contract_description(
    name: str,
    business_unit: str,
    sc_type: str = "smart",
    context: str = "",
    milestones: Optional[list] = None,
) -> dict:
    """Краткое описание и бизнес-эффект контракта. -> {shortDescription, businessEffect}"""
    ms = "\n".join(
        f"  • {m.get('name') or '—'}: {m.get('criteria') or ''}" for m in (milestones or []) if m.get("name")
    ) or "  (этапы ещё не заполнены)"
    prompt = (
        f"Подготовь текст для {_contract_kind(sc_type)}.\n"
        f"— Название: {name or 'не указано'}\n"
        f"— Бизнес-юнит: {business_unit or 'не указан'}\n"
        f"— Что уже написал автор: {context or '—'}\n"
        f"— Этапы:\n{ms}\n\n"
        "Верни только JSON без Markdown:\n"
        '{"shortDescription": "2-4 предложения: суть инициативы и что изменится",'
        ' "businessEffect": "2-4 предложения: измеримый ожидаемый эффект (экономия, рост, сроки), без выдуманных цифр, если их нет в исходных данных"}'
    )
    raw = _chat(prompt, max_tokens=700, extra_terms={"project": [name], "org": [business_unit]},
                action="ai.contract_description")
    data = _json_or_raise(raw)
    return {
        "shortDescription": str(data.get("shortDescription") or "").strip(),
        "businessEffect": str(data.get("businessEffect") or "").strip(),
    }


def check_smart(milestone: dict, sc_type: str = "smart") -> dict:
    """SMART-проверка критерия этапа. -> {S, M, A, R, T: bool, valid: bool, feedback: str}"""
    prompt = (
        f"Проверь критерий успеха этапа {_contract_kind(sc_type)} по SMART.\n"
        f"— Этап: {milestone.get('name') or '—'}\n"
        f"— Критерий успеха: {milestone.get('criteria') or '—'}\n"
        f"— Было (baseline): {milestone.get('baseline') or '—'}\n"
        f"— Цель (target): {milestone.get('target') or '—'}\n"
        f"— Дедлайн: {milestone.get('deadline') or '—'}; период измерения: {milestone.get('period') or '—'}\n"
        f"— Источник данных: {milestone.get('dataSource') or '—'}\n\n"
        "S — конкретность, M — измеримость (число/метрика), A — достижимость, "
        "R — связь с бизнес-целью, T — ограниченность во времени.\n"
        "Верни только JSON без Markdown:\n"
        '{"S": true, "M": true, "A": true, "R": true, "T": true,'
        ' "feedback": "1-3 коротких совета, как улучшить формулировку (или «Критерий соответствует SMART»)"}'
    )
    raw = _chat(prompt, max_tokens=400, extra_terms={"project": [milestone.get("name") or ""]},
                action="ai.contract_smart")
    data = _json_or_raise(raw)
    out = {k: bool(data.get(k)) for k in ("S", "M", "A", "R", "T")}
    out["valid"] = all(out.values())
    out["feedback"] = str(data.get("feedback") or "").strip()
    return out


def contract_summary(contract: dict) -> str:
    """Резюме контракта для согласующих (3-5 предложений)."""
    ms = "\n".join(
        f"  • {m.get('name')}: {m.get('rewardRub') or 0} ₽, до {m.get('deadline') or '—'}; критерий — {m.get('criteria') or '—'}"
        for m in contract.get("milestones") or []
    ) or "  —"
    if contract.get("scType") == "leadership":
        money = (
            f"Оклад {contract.get('fixedSalaryMonthly') or 0} ₽/мес, переменная часть "
            f"{contract.get('variableTotal') or 0} ₽ за период (0 — без премии)."
        )
    else:
        money = (
            f"Курс Coin {contract.get('navRate') or '—'} ₽; участников: {len(contract.get('team') or [])}."
        )
    prompt = (
        f"Сделай резюме {_contract_kind(contract.get('scType') or 'smart')} для согласующих "
        "(C&B, заказчик, казначей, финансовый директор): 3-5 предложений — суть, деньги, "
        "ключевые этапы и риски формулировок критериев. Без Markdown.\n"
        f"— Название: {contract.get('name') or '—'}\n"
        f"— Бизнес-юнит: {contract.get('businessUnit') or '—'}\n"
        f"— Описание: {contract.get('shortDescription') or '—'}\n"
        f"— Бизнес-эффект: {contract.get('businessEffect') or '—'}\n"
        f"— Дедлайн: {contract.get('deadline') or '—'}\n"
        f"— {money}\n"
        f"— Этапы:\n{ms}\n"
    )
    return _chat(prompt, max_tokens=600, extra_terms={"project": [contract.get("name") or ""]},
                 action="ai.contract_summary").strip()


def arbitrate_milestone(contract_name: str, milestone: dict, dispute: str) -> dict:
    """AI-арбитраж спора по этапу. -> {decision, payout_percent, reasoning}"""
    prompt = (
        "Ты — нейтральный арбитр спора по выполнению этапа контракта с вознаграждением.\n"
        f"— Контракт: {contract_name or '—'}\n"
        f"— Этап: {milestone.get('name') or '—'}\n"
        f"— Критерий успеха: {milestone.get('criteria') or '—'}\n"
        f"— Было: {milestone.get('baseline') or '—'}; цель: {milestone.get('target') or '—'}\n"
        f"— Источник данных: {milestone.get('dataSource') or '—'}\n"
        f"— Суть спора и доводы сторон: {dispute or '—'}\n\n"
        "Оцени, выполнен ли критерий, по формулировке и доводам. Если данных недостаточно — "
        "так и скажи и порекомендуй, какие данные запросить. Решение носит рекомендательный "
        "характер, окончательное решение — за куратором/CFO.\n"
        "Верни только JSON без Markdown:\n"
        '{"decision": "pay|partial|reject|need_data", "payout_percent": 0,'
        ' "reasoning": "3-6 предложений с обоснованием"}'
    )
    raw = _chat(prompt, max_tokens=700, extra_terms={"project": [contract_name or ""]},
                action="ai.contract_arbitration")
    data = _json_or_raise(raw)
    decision = str(data.get("decision") or "need_data")
    if decision not in ("pay", "partial", "reject", "need_data"):
        decision = "need_data"
    try:
        pct = max(0, min(100, int(float(data.get("payout_percent") or 0))))
    except (TypeError, ValueError):
        pct = 0
    if decision == "pay":
        pct = 100
    elif decision in ("reject", "need_data"):
        pct = 0
    return {"decision": decision, "payout_percent": pct, "reasoning": str(data.get("reasoning") or "").strip()}
