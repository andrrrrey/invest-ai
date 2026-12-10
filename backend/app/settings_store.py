"""
File-based settings store.
Stores configuration (OpenAI/Anthropic API keys, active AI provider, etc.) in a JSON file on disk.
Environment variables OPENAI_API_KEY / ANTHROPIC_API_KEY always take precedence over file-stored keys.

Secret fields (``*_api_key``) are encrypted at rest with Fernet when the
``SETTINGS_ENCRYPTION_KEY`` environment variable is set. Any passphrase works —
it is stretched to a valid Fernet key via SHA-256. Values written before a key
was configured (or plaintext values) are read transparently and re-encrypted on
the next save (backward compatible).
"""

import base64
import hashlib
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

_SETTINGS_FILE = Path(os.getenv("SETTINGS_PATH", "/data/settings.json"))

# Fields that must be encrypted at rest.
_SECRET_FIELDS = (
    "openai_api_key",
    "anthropic_api_key",
    "routerai_api_key",
    "mattermost_alert_webhook",
    "mattermost_command_token",
    "mattermost_bot_token",
)
_ENC_PREFIX = "enc:v1:"

_warned_no_key = False


def _get_fernet():
    """Return a Fernet instance if SETTINGS_ENCRYPTION_KEY is configured, else None."""
    global _warned_no_key
    passphrase = os.getenv("SETTINGS_ENCRYPTION_KEY")
    if not passphrase:
        if not _warned_no_key:
            logger.warning(
                "SETTINGS_ENCRYPTION_KEY не задан — API-ключи AI хранятся в открытом "
                "виде. Задайте SETTINGS_ENCRYPTION_KEY для шифрования на диске."
            )
            _warned_no_key = True
        return None
    try:
        from cryptography.fernet import Fernet
        # Stretch any passphrase into a 32-byte urlsafe-base64 Fernet key.
        digest = hashlib.sha256(passphrase.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))
    except Exception:
        logger.exception("Не удалось инициализировать шифрование настроек")
        return None


def _decrypt_secrets(data: dict) -> dict:
    """Decrypt secret fields in-place-ish and return the dict (for reading)."""
    fernet = _get_fernet()
    for field in _SECRET_FIELDS:
        val = data.get(field)
        if isinstance(val, str) and val.startswith(_ENC_PREFIX):
            token = val[len(_ENC_PREFIX):]
            if fernet is None:
                # Cannot decrypt without the key — treat as unavailable.
                data[field] = None
                continue
            try:
                data[field] = fernet.decrypt(token.encode("utf-8")).decode("utf-8")
            except Exception:
                logger.exception("Не удалось расшифровать поле %s", field)
                data[field] = None
    return data


def _encrypt_secrets(data: dict) -> dict:
    """Return a copy of data with secret fields encrypted (when a key is set)."""
    fernet = _get_fernet()
    if fernet is None:
        return data  # no key configured — store as-is (plaintext, dev fallback)
    out = dict(data)
    for field in _SECRET_FIELDS:
        val = out.get(field)
        if isinstance(val, str) and val and not val.startswith(_ENC_PREFIX):
            token = fernet.encrypt(val.encode("utf-8")).decode("utf-8")
            out[field] = _ENC_PREFIX + token
    return out


def _load() -> dict:
    if _SETTINGS_FILE.exists():
        try:
            return _decrypt_secrets(json.loads(_SETTINGS_FILE.read_text(encoding="utf-8")))
        except Exception:
            return {}
    return {}


def _save(data: dict) -> None:
    _SETTINGS_FILE.write_text(
        json.dumps(_encrypt_secrets(data), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def get_openai_key() -> str | None:
    """Return the effective OpenAI API key (env var takes priority)."""
    env_key = os.getenv("OPENAI_API_KEY")
    if env_key:
        return env_key
    return _load().get("openai_api_key") or None


def set_openai_key(key: str) -> None:
    data = _load()
    data["openai_api_key"] = key.strip()
    _save(data)


def get_investment_budget() -> float | None:
    return _load().get("investment_budget") or None


def set_investment_budget(budget: float) -> None:
    data = _load()
    data["investment_budget"] = budget
    _save(data)


def get_nav_rate() -> float:
    """Return the current NAV exchange rate (rubles per coin). Default 10.1."""
    val = _load().get("nav_rate")
    try:
        return float(val) if val else 10.1
    except (TypeError, ValueError):
        return 10.1


def set_nav_rate(rate: float) -> None:
    data = _load()
    data["nav_rate"] = float(rate)
    _save(data)


def get_registration_domain() -> str | None:
    """Return the allowed email domain for self-registration."""
    return _load().get("registration_domain") or None


def set_registration_domain(domain: str) -> None:
    data = _load()
    data["registration_domain"] = domain.strip().lstrip("@").lower()
    _save(data)


def get_anthropic_key() -> str | None:
    """Return the effective Anthropic API key (env var takes priority)."""
    env_key = os.getenv("ANTHROPIC_API_KEY")
    if env_key:
        return env_key
    return _load().get("anthropic_api_key") or None


def set_anthropic_key(key: str) -> None:
    data = _load()
    data["anthropic_api_key"] = key.strip()
    _save(data)


def get_routerai_key() -> str | None:
    """Return the effective RouterAI API key (env var takes priority)."""
    env_key = os.getenv("ROUTERAI_API_KEY")
    if env_key:
        return env_key
    return _load().get("routerai_api_key") or None


def set_routerai_key(key: str) -> None:
    data = _load()
    data["routerai_api_key"] = key.strip()
    _save(data)


def get_routerai_model() -> str:
    """Return selected RouterAI model (default: anthropic/claude-sonnet-4.5)."""
    return _load().get("routerai_model") or "anthropic/claude-sonnet-4.5"


def set_routerai_model(model: str) -> None:
    data = _load()
    data["routerai_model"] = model.strip()
    _save(data)


def is_ai_enabled() -> bool:
    """Whether outbound calls to external AI providers are allowed.

    Sending project data (financial models, risks, plan/fact) to OpenAI /
    Anthropic / RouterAI is a data-egress decision. It is therefore opt-in:
    disabled by default in production (must be enabled explicitly by the CFO in
    Settings), enabled by default only in development for convenience.
    """
    from .config import settings
    val = _load().get("ai_enabled")
    if val is None:
        return not settings.is_production
    return bool(val)


def set_ai_enabled(enabled: bool) -> None:
    data = _load()
    data["ai_enabled"] = bool(enabled)
    _save(data)


def get_ai_provider() -> str:
    """Return active AI provider: 'openai' (default), 'anthropic', or 'routerai'."""
    return _load().get("ai_provider") or "openai"


def set_ai_provider(provider: str) -> None:
    if provider not in ("openai", "anthropic", "routerai"):
        raise ValueError(f"Unknown AI provider: {provider}")
    data = _load()
    data["ai_provider"] = provider
    _save(data)


# ── Hermes: обезличивание и оповещения ────────────────────────────

def get_mattermost_alert_webhook() -> str | None:
    """Incoming webhook служебного канала Mattermost для оповещений об ошибках.

    Переменная окружения MATTERMOST_ALERT_WEBHOOK имеет приоритет над файлом.
    """
    env = os.getenv("MATTERMOST_ALERT_WEBHOOK")
    if env:
        return env
    return _load().get("mattermost_alert_webhook") or None


def set_mattermost_alert_webhook(url: str) -> None:
    data = _load()
    data["mattermost_alert_webhook"] = (url or "").strip()
    _save(data)


def is_anonymize_enabled() -> bool:
    """Включено ли обезличивание перед отправкой в ИИ (по умолчанию ДА)."""
    val = _load().get("anonymize_enabled")
    if val is None:
        return True
    return bool(val)


def set_anonymize_enabled(enabled: bool) -> None:
    data = _load()
    data["anonymize_enabled"] = bool(enabled)
    _save(data)


def get_anonymize_round_amounts() -> bool:
    """Округлять ли финансовые суммы при обезличивании (по умолчанию НЕТ)."""
    return bool(_load().get("anonymize_round_amounts"))


def set_anonymize_round_amounts(enabled: bool) -> None:
    data = _load()
    data["anonymize_round_amounts"] = bool(enabled)
    _save(data)


def get_mattermost_command_token() -> str | None:
    """Токен верификации входящих slash-команд/вебхуков Mattermost.

    Env-переменная MATTERMOST_COMMAND_TOKEN имеет приоритет над файлом.
    """
    env = os.getenv("MATTERMOST_COMMAND_TOKEN")
    if env:
        return env
    return _load().get("mattermost_command_token") or None


def set_mattermost_command_token(token: str) -> None:
    data = _load()
    data["mattermost_command_token"] = (token or "").strip()
    _save(data)


def get_mattermost_bot_token() -> str | None:
    """Токен бота Mattermost (для карточек согласования).

    Env-переменная MATTERMOST_BOT_TOKEN имеет приоритет над файлом.
    """
    env = os.getenv("MATTERMOST_BOT_TOKEN")
    if env:
        return env
    return _load().get("mattermost_bot_token") or None


def set_mattermost_bot_token(token: str) -> None:
    data = _load()
    data["mattermost_bot_token"] = (token or "").strip()
    _save(data)


def get_mattermost_base_url() -> str | None:
    """Базовый URL сервера Mattermost (для вызовов bot API)."""
    env = os.getenv("MATTERMOST_BASE_URL")
    if env:
        return env
    return _load().get("mattermost_base_url") or None


def set_mattermost_base_url(url: str) -> None:
    data = _load()
    data["mattermost_base_url"] = (url or "").strip().rstrip("/")
    _save(data)


def get_mattermost_integration_url() -> str | None:
    """Внешне доступный базовый URL этого бэкенда для callback-ов кнопок
    Mattermost (integration actions). Если не задан — используется base_url
    самого приложения на стороне интеграции."""
    env = os.getenv("MATTERMOST_INTEGRATION_URL")
    if env:
        return env
    return _load().get("mattermost_integration_url") or None


def set_mattermost_integration_url(url: str) -> None:
    data = _load()
    data["mattermost_integration_url"] = (url or "").strip().rstrip("/")
    _save(data)


def get_app_base_url() -> str | None:
    """Публичный базовый URL приложения (для ссылок на карточки проектов в
    сообщениях бота и ответах агента). Env ``APP_BASE_URL`` имеет приоритет;
    при отсутствии — фолбэк на внешний URL бэкенда (в типовом развёртывании
    фронтенд и API на одном домене)."""
    env = os.getenv("APP_BASE_URL")
    if env:
        return env.rstrip("/")
    val = _load().get("app_base_url")
    if val:
        return val
    return get_mattermost_integration_url()


def set_app_base_url(url: str) -> None:
    data = _load()
    data["app_base_url"] = (url or "").strip().rstrip("/")
    _save(data)


def is_reminders_enabled() -> bool:
    """Включены ли фоновые напоминания по дедлайнам (по умолчанию НЕТ)."""
    return bool(_load().get("reminders_enabled"))


def set_reminders_enabled(enabled: bool) -> None:
    data = _load()
    data["reminders_enabled"] = bool(enabled)
    _save(data)


def is_digest_enabled() -> bool:
    """Включён ли еженедельный дайджест руководству в Mattermost (по умолчанию НЕТ)."""
    return bool(_load().get("digest_enabled"))


def set_digest_enabled(enabled: bool) -> None:
    data = _load()
    data["digest_enabled"] = bool(enabled)
    _save(data)


def is_hermes_chat_enabled() -> bool:
    """Отвечает ли бот на обычные сообщения/DM (не только на slash-команду).

    По умолчанию ВКЛЮЧЕНО. Переменная окружения HERMES_CHAT_ENABLED
    (1/0/true/false) имеет приоритет над файлом настроек.
    """
    env = os.getenv("HERMES_CHAT_ENABLED")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes", "on")
    val = _load().get("hermes_chat_enabled")
    if val is None:
        return True
    return bool(val)


def set_hermes_chat_enabled(enabled: bool) -> None:
    data = _load()
    data["hermes_chat_enabled"] = bool(enabled)
    _save(data)


def is_hermes_write_enabled() -> bool:
    """Разрешены ли действия помощника на ЗАПИСЬ (факт, статус майлстоунов).

    По умолчанию ВЫКЛЮЧЕНО: включается ответственным лицом «позже, под
    контролем». Согласование (решения) помощнику недоступно в любом случае.
    """
    return bool(_load().get("hermes_write_enabled"))


def set_hermes_write_enabled(enabled: bool) -> None:
    data = _load()
    data["hermes_write_enabled"] = bool(enabled)
    _save(data)


def is_knowledge_enabled() -> bool:
    """Подключена ли база знаний Hermes (pinned-блок в промпте + инструмент
    ``search_knowledge``). По умолчанию ВКЛЮЧЕНО. Переменная окружения
    HERMES_KNOWLEDGE_ENABLED (1/0/true/false) имеет приоритет над файлом.
    """
    env = os.getenv("HERMES_KNOWLEDGE_ENABLED")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes", "on")
    val = _load().get("knowledge_enabled")
    if val is None:
        return True
    return bool(val)


def is_mcp_anonymize_enabled() -> bool:
    """Обезличивать ли данные, которые отдаёт ВНЕШНИЙ MCP-сервер (stdio и HTTP).

    По умолчанию ВКЛЮЧЕНО: внешний ИИ-клиент получает метки вместо названий
    проектов, ФИО, кодов МВЗ и контактов. Переменная окружения
    MCP_ANONYMIZE_ENABLED (1/0/true/false) имеет приоритет над файлом.
    """
    env = os.getenv("MCP_ANONYMIZE_ENABLED")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes", "on")
    val = _load().get("mcp_anonymize_enabled")
    if val is None:
        return True
    return bool(val)


def set_mcp_anonymize_enabled(enabled: bool) -> None:
    data = _load()
    data["mcp_anonymize_enabled"] = bool(enabled)
    _save(data)


def get_mcp_http_tokens() -> dict:
    """СЛУЖЕБНЫЕ токены HTTP MCP-эндпоинта: ``{имя_клиента: токен}``.

    Нужны только для интеграций, не привязанных к пользователю. Обычные
    пользователи (CEO/CFO/менеджер) создают личные токены сами в профиле
    (``services.mcp_token_service``). Задаются ТОЛЬКО переменной окружения
    ``MCP_HTTP_TOKENS`` — списком через запятую: ``имя=токен`` (в аудит
    пишется ``svc:имя``) или просто ``токен`` (имя ``client1``, ``client2``…).
    """
    return parse_service_tokens(os.getenv("MCP_HTTP_TOKENS") or "")


def get_bi_api_tokens() -> dict:
    """СЛУЖЕБНЫЕ токены BI API (``/api/v1/bi/*``, выгрузка для Superset):
    ``{имя_клиента: токен}``. Задаются ТОЛЬКО переменной окружения
    ``BI_API_TOKENS`` в том же формате, что ``MCP_HTTP_TOKENS``. Пусто —
    BI API выключен."""
    return parse_service_tokens(os.getenv("BI_API_TOKENS") or "")


def is_bi_anonymize_enabled() -> bool:
    """Обезличивать ли ФИО в BI-выгрузке (``BI_ANONYMIZE``, по умолчанию нет)."""
    return (os.getenv("BI_ANONYMIZE") or "").strip().lower() in ("1", "true", "yes", "on")


def match_service_token(token, tokens: dict):
    """Имя клиента по токену (сравнение за постоянное время) или ``None``."""
    import hmac
    if not token:
        return None
    found = None
    for name, expected in tokens.items():
        if hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            found = name
    return found


def parse_service_tokens(raw: str) -> dict:
    """Разобрать ``имя=токен,токен2`` в ``{имя: токен}`` (без имени — ``clientN``)."""
    tokens: dict = {}
    for i, item in enumerate(raw.split(","), start=1):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            name, token = item.split("=", 1)
            name, token = name.strip(), token.strip()
        else:
            name, token = f"client{i}", item
        if token:
            tokens[name or f"client{i}"] = token
    return tokens


def set_knowledge_enabled(enabled: bool) -> None:
    data = _load()
    data["knowledge_enabled"] = bool(enabled)
    _save(data)


def get_embedding_model() -> str:
    """Модель эмбеддингов для семантического поиска по базе знаний.

    По умолчанию OpenAI-совместимая ``text-embedding-3-small``. Работает через
    активного провайдера openai/routerai (у anthropic нет embeddings API —
    используется ключ OpenAI при его наличии)."""
    return _load().get("embedding_model") or "text-embedding-3-small"


def set_embedding_model(model: str) -> None:
    data = _load()
    data["embedding_model"] = model.strip()
    _save(data)


def get_all() -> dict:
    return _load()


# ── Справочник МВЗ ─────────────────────────────────────────────────

def get_mvz_reference() -> dict:
    """Вернуть справочник МВЗ (круги → подкруги).

    Если справочник не задан в настройках, возвращается эталонный набор
    ``services.mvz_reference.DEFAULT_MVZ`` — система работает сразу после
    установки, без обязательной настройки.
    """
    from .services.mvz_reference import DEFAULT_MVZ

    raw = _load().get("mvz_reference")
    if not isinstance(raw, dict) or not raw:
        return DEFAULT_MVZ
    return raw


def set_mvz_reference(reference: dict) -> None:
    """Сохранить справочник МВЗ (уже провалидированный)."""
    data = _load()
    data["mvz_reference"] = reference
    _save(data)


# ── Роли согласования контрактов и приказов ──────────────────────────────
# Назначение конкретных сотрудников (user_id) на роли маршрутов согласования:
# cb — C&B, treasurer — казначей системы Coin, bonus_manager — менеджер по премии
# (лидерские контракты), cfo — финансовый директор,
# lawyer — юрист, ceo — CEO. Основная роль пользователя (ceo/cfo/manager/owner)
# при этом не меняется.

def get_approval_roles() -> dict:
    raw = _load().get("approval_roles") or {}
    out = {}
    for key, val in raw.items():
        try:
            out[key] = int(val) if val not in (None, "") else None
        except (TypeError, ValueError):
            out[key] = None
    return out


def set_approval_roles(roles: dict) -> None:
    data = _load()
    current = data.get("approval_roles") or {}
    current.update(roles)
    data["approval_roles"] = current
    _save(data)
