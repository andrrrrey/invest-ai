import os

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Optional

from ... import settings_store
from ...auth import require_cfo
from ...services import alert_service

router = APIRouter(prefix="/settings", tags=["settings"])

OPENAI_MODEL = "gpt-5.4"
ANTHROPIC_MODEL = "claude-sonnet-4-6"
ROUTERAI_BASE_URL = "https://routerai.ru/api/v1"

ROUTERAI_MODELS = {
    "anthropic/claude-opus-4.8": "Claude Opus 4.8",
    "anthropic/claude-sonnet-4.6": "Claude Sonnet 4.6",
    "anthropic/claude-haiku-4.5": "Claude Haiku 4.5",
}


class SettingsUpdate(BaseModel):
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    routerai_api_key: Optional[str] = None
    routerai_model: Optional[str] = None
    ai_provider: Optional[str] = None  # "openai" | "anthropic" | "routerai"
    ai_enabled: Optional[bool] = None
    investment_budget: Optional[float] = None
    registration_domain: Optional[str] = None
    # Hermes / Mattermost
    mattermost_base_url: Optional[str] = None
    mattermost_integration_url: Optional[str] = None
    app_base_url: Optional[str] = None
    mattermost_command_token: Optional[str] = None
    mattermost_bot_token: Optional[str] = None
    mattermost_alert_webhook: Optional[str] = None
    anonymize_enabled: Optional[bool] = None
    anonymize_round_amounts: Optional[bool] = None
    reminders_enabled: Optional[bool] = None
    hermes_write_enabled: Optional[bool] = None
    hermes_chat_enabled: Optional[bool] = None
    digest_enabled: Optional[bool] = None
    knowledge_enabled: Optional[bool] = None
    mcp_anonymize_enabled: Optional[bool] = None
    embedding_model: Optional[str] = None


def _mask_key(key: str | None) -> str | None:
    if not key:
        return None
    visible = key[-4:] if len(key) >= 4 else key
    return "sk-..." + visible


@router.get("/")
def get_settings(_=Depends(require_cfo)) -> dict:
    """Return current settings (API keys are masked). CFO only."""
    openai_key = settings_store.get_openai_key()
    anthropic_key = settings_store.get_anthropic_key()
    routerai_key = settings_store.get_routerai_key()
    routerai_model = settings_store.get_routerai_model()
    provider = settings_store.get_ai_provider()
    if provider == "anthropic":
        active_model = ANTHROPIC_MODEL
    elif provider == "routerai":
        active_model = routerai_model
    else:
        active_model = OPENAI_MODEL
    return {
        "openai_api_key_set": bool(openai_key),
        "openai_api_key_masked": _mask_key(openai_key),
        "anthropic_api_key_set": bool(anthropic_key),
        "anthropic_api_key_masked": _mask_key(anthropic_key),
        "routerai_api_key_set": bool(routerai_key),
        "routerai_api_key_masked": _mask_key(routerai_key),
        "routerai_model": routerai_model,
        "routerai_models": ROUTERAI_MODELS,
        "ai_provider": provider,
        "ai_model": active_model,
        "ai_enabled": settings_store.is_ai_enabled(),
        "investment_budget": settings_store.get_investment_budget(),
        "registration_domain": settings_store.get_registration_domain(),
        # Hermes / Mattermost
        "mattermost_base_url": settings_store.get_mattermost_base_url(),
        "mattermost_integration_url": settings_store.get_mattermost_integration_url(),
        "app_base_url": settings_store.get_app_base_url(),
        "mattermost_command_token_set": bool(settings_store.get_mattermost_command_token()),
        "mattermost_command_token_masked": _mask_key(settings_store.get_mattermost_command_token()),
        "mattermost_bot_token_set": bool(settings_store.get_mattermost_bot_token()),
        "mattermost_bot_token_masked": _mask_key(settings_store.get_mattermost_bot_token()),
        "mattermost_alert_webhook_set": bool(settings_store.get_mattermost_alert_webhook()),
        "mattermost_alert_webhook_masked": _mask_key(settings_store.get_mattermost_alert_webhook()),
        "anonymize_enabled": settings_store.is_anonymize_enabled(),
        "anonymize_round_amounts": settings_store.get_anonymize_round_amounts(),
        "reminders_enabled": settings_store.is_reminders_enabled(),
        "hermes_write_enabled": settings_store.is_hermes_write_enabled(),
        "hermes_chat_enabled": settings_store.is_hermes_chat_enabled(),
        "digest_enabled": settings_store.is_digest_enabled(),
        "knowledge_enabled": settings_store.is_knowledge_enabled(),
        "mcp_anonymize_enabled": settings_store.is_mcp_anonymize_enabled(),
        "embedding_model": settings_store.get_embedding_model(),
        # Признак, что значение задано переменной окружения (env приоритетнее файла).
        "env_overrides": {
            "mattermost_base_url": bool(os.getenv("MATTERMOST_BASE_URL")),
            "mattermost_integration_url": bool(os.getenv("MATTERMOST_INTEGRATION_URL")),
            "mattermost_command_token": bool(os.getenv("MATTERMOST_COMMAND_TOKEN")),
            "mattermost_bot_token": bool(os.getenv("MATTERMOST_BOT_TOKEN")),
            "mattermost_alert_webhook": bool(os.getenv("MATTERMOST_ALERT_WEBHOOK")),
            "app_base_url": bool(os.getenv("APP_BASE_URL")),
            "hermes_chat_enabled": os.getenv("HERMES_CHAT_ENABLED") is not None,
            "knowledge_enabled": os.getenv("HERMES_KNOWLEDGE_ENABLED") is not None,
            "mcp_anonymize_enabled": os.getenv("MCP_ANONYMIZE_ENABLED") is not None,
        },
    }


@router.post("/")
def update_settings(body: SettingsUpdate, _=Depends(require_cfo)) -> dict:
    """Save new settings. CFO only."""
    if body.openai_api_key is not None:
        settings_store.set_openai_key(body.openai_api_key)
    if body.anthropic_api_key is not None:
        settings_store.set_anthropic_key(body.anthropic_api_key)
    if body.routerai_api_key is not None:
        settings_store.set_routerai_key(body.routerai_api_key)
    if body.routerai_model is not None:
        settings_store.set_routerai_model(body.routerai_model)
    if body.ai_provider is not None:
        if body.ai_provider not in ("openai", "anthropic", "routerai"):
            raise HTTPException(status_code=400, detail="Неверное значение ai_provider. Допустимо: openai, anthropic, routerai")
        settings_store.set_ai_provider(body.ai_provider)
    if body.ai_enabled is not None:
        settings_store.set_ai_enabled(body.ai_enabled)
    if body.investment_budget is not None:
        settings_store.set_investment_budget(body.investment_budget)
    if body.registration_domain is not None:
        domain = body.registration_domain.strip().lstrip("@").lower()
        settings_store.set_registration_domain(domain)
    # Hermes / Mattermost
    if body.mattermost_base_url is not None:
        settings_store.set_mattermost_base_url(body.mattermost_base_url)
    if body.mattermost_integration_url is not None:
        settings_store.set_mattermost_integration_url(body.mattermost_integration_url)
    if body.app_base_url is not None:
        settings_store.set_app_base_url(body.app_base_url)
    if body.mattermost_command_token is not None:
        settings_store.set_mattermost_command_token(body.mattermost_command_token)
    if body.mattermost_bot_token is not None:
        settings_store.set_mattermost_bot_token(body.mattermost_bot_token)
    if body.mattermost_alert_webhook is not None:
        settings_store.set_mattermost_alert_webhook(body.mattermost_alert_webhook)
    if body.anonymize_enabled is not None:
        settings_store.set_anonymize_enabled(body.anonymize_enabled)
    if body.anonymize_round_amounts is not None:
        settings_store.set_anonymize_round_amounts(body.anonymize_round_amounts)
    if body.reminders_enabled is not None:
        settings_store.set_reminders_enabled(body.reminders_enabled)
    if body.digest_enabled is not None:
        settings_store.set_digest_enabled(body.digest_enabled)
        if body.digest_enabled:
            try:
                from ...services.scheduler_service import start_scheduler
                start_scheduler()
            except Exception:
                pass
    if body.knowledge_enabled is not None:
        settings_store.set_knowledge_enabled(body.knowledge_enabled)
    if body.mcp_anonymize_enabled is not None:
        settings_store.set_mcp_anonymize_enabled(body.mcp_anonymize_enabled)
    if body.embedding_model is not None:
        settings_store.set_embedding_model(body.embedding_model)
    if body.hermes_write_enabled is not None:
        settings_store.set_hermes_write_enabled(body.hermes_write_enabled)
    if body.hermes_chat_enabled is not None:
        settings_store.set_hermes_chat_enabled(body.hermes_chat_enabled)
    # Поднять слушатель сразу, если его ещё нет (без рестарта сервера). Уже
    # работающий слушатель сам подхватит новый адрес/токен и переподключится.
    if (body.hermes_chat_enabled or body.mattermost_base_url is not None
            or body.mattermost_bot_token is not None):
        try:
            from ...services.mattermost_bot_service import start_bot_listener
            start_bot_listener()
        except Exception:
            pass
    return {"success": True}


_routerai_models_cache: dict = {"at": 0.0, "models": None}
_ROUTERAI_MODELS_TTL = 600  # секунд


def _model_label(model_id: str, name: str | None) -> str:
    if name:
        return name
    tail = model_id.split("/", 1)[-1]
    return tail.replace("-", " ").title()


@router.get("/routerai-models")
def list_routerai_models(
    provider: Optional[str] = None,
    refresh: bool = False,
    _=Depends(require_cfo),
) -> dict:
    """Актуальный список моделей RouterAI (OpenAI-совместимый ``GET /models``).

    ``provider`` — фильтр по префиксу id (например ``anthropic``). Результат
    кэшируется на 10 минут; ``refresh=true`` — принудительное обновление.
    Если запрос не удался, возвращается встроенный список (``source=builtin``).
    """
    import time
    import httpx

    key = settings_store.get_routerai_key()
    if not key:
        raise HTTPException(status_code=503, detail="RouterAI API ключ не настроен. Введите ключ в настройках.")

    now = time.time()
    cached = _routerai_models_cache["models"]
    error = None
    if refresh or cached is None or now - _routerai_models_cache["at"] > _ROUTERAI_MODELS_TTL:
        try:
            resp = httpx.get(
                f"{ROUTERAI_BASE_URL}/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("data", payload) if isinstance(payload, dict) else payload
            models = []
            for it in items or []:
                if isinstance(it, str):
                    mid, name, ctx = it, None, None
                elif isinstance(it, dict) and it.get("id"):
                    mid, name = it["id"], it.get("name")
                    ctx = it.get("context_length") or it.get("context_window")
                else:
                    continue
                models.append({"id": mid, "name": _model_label(mid, name), "context_length": ctx})
            models.sort(key=lambda m: m["id"])
            _routerai_models_cache.update({"at": now, "models": models})
            cached = models
        except Exception as exc:  # сеть/ключ/формат — отдаём встроенный список
            error = f"{type(exc).__name__}: {exc}"

    if cached is None:
        models = [{"id": k, "name": v, "context_length": None} for k, v in ROUTERAI_MODELS.items()]
        source = "builtin"
    else:
        models = cached
        source = "routerai"
    if provider:
        prefix = provider.strip().lower().rstrip("/") + "/"
        models = [m for m in models if m["id"].lower().startswith(prefix)]
    return {
        "models": models,
        "source": source,
        "current": settings_store.get_routerai_model(),
        "error": error,
    }


@router.post("/test-mattermost-bot")
def test_mattermost_bot(_=Depends(require_cfo)) -> dict:
    """Проверить бота Hermes: токен (запрос профиля) и состояние слушателя. CFO only."""
    from ...services import mattermost_service, mattermost_bot_service

    check = mattermost_service.check_bot()
    me = check.get("me") or {}
    status = mattermost_bot_service.read_status() or {}
    state = status.get("state")
    return {
        "token_ok": check["ok"],
        "token_error": check.get("error"),
        "bot_username": me.get("username"),
        "chat_enabled": settings_store.is_hermes_chat_enabled(),
        "listener_state": state,
        "listener_text": mattermost_bot_service._STATE_TEXT.get(state, "слушатель не запущен"),
        "listener_detail": status.get("detail") or None,
        "listener_updated_at": status.get("ts"),
    }


@router.post("/test-mattermost")
def test_mattermost(_=Depends(require_cfo)) -> dict:
    """Отправить тестовое оповещение в служебный канал Mattermost. CFO only."""
    if not settings_store.get_mattermost_alert_webhook():
        raise HTTPException(status_code=503, detail="Webhook служебного канала не настроен.")
    ok = alert_service.send_alert("Тестовое оповещение из настроек Hermes ✅")
    if not ok:
        raise HTTPException(status_code=502, detail="Не удалось отправить оповещение. Проверьте webhook.")
    return {"success": True}


@router.post("/test-connection")
def test_connection(_=Depends(require_cfo)) -> dict:
    """Test that the active provider's API key works. CFO only."""
    provider = settings_store.get_ai_provider()

    if provider == "anthropic":
        key = settings_store.get_anthropic_key()
        if not key:
            raise HTTPException(status_code=503, detail="Anthropic API ключ не настроен. Введите ключ в настройках.")
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=key)
            msg = client.messages.create(
                model=ANTHROPIC_MODEL,
                max_tokens=5,
                messages=[{"role": "user", "content": "Ответь словом OK"}],
            )
            return {"success": True, "model": ANTHROPIC_MODEL, "response": msg.content[0].text}
        except Exception as e:
            raise HTTPException(status_code=503, detail=str(e))

    elif provider == "routerai":
        key = settings_store.get_routerai_key()
        if not key:
            raise HTTPException(status_code=503, detail="RouterAI API ключ не настроен. Введите ключ в настройках.")
        model = settings_store.get_routerai_model()
        try:
            from openai import OpenAI
            client = OpenAI(api_key=key, base_url=ROUTERAI_BASE_URL)
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Ответь словом OK"}],
                max_tokens=5,
            )
            return {"success": True, "model": model, "response": resp.choices[0].message.content}
        except Exception as e:
            raise HTTPException(status_code=503, detail=str(e))

    else:
        key = settings_store.get_openai_key()
        if not key:
            raise HTTPException(status_code=503, detail="OpenAI API ключ не настроен. Введите ключ в настройках.")
        try:
            from openai import OpenAI
            client = OpenAI(api_key=key)
            resp = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[{"role": "user", "content": "Ответь словом OK"}],
                max_completion_tokens=5,
            )
            return {"success": True, "model": resp.model, "response": resp.choices[0].message.content}
        except Exception as e:
            raise HTTPException(status_code=503, detail=str(e))
