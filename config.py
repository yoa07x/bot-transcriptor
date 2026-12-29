"""Configuración del bot cargada desde variables de entorno."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = ("gemini-flash-lite-latest",)
DEFAULT_LLM_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_GROQ_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_GROQ_MODELS = (
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)
ALLOWED_EXTENSIONS = (".pdf", ".docx", ".txt")
TELEGRAM_FILE_LIMIT_BYTES = 20 * 1024 * 1024
TELEGRAM_SAFE_TEXT_CHUNK = 3800
EXAMPLES_PAGE_SIZE = 6
DEFAULT_MAX_INPUT_CHARS = 60000


def load_dotenv_file(path: str | os.PathLike[str] | None = None) -> None:
    """Carga un archivo .env sencillo sin sobrescribir variables ya definidas."""
    env_path = Path(path) if path else Path.cwd() / ".env"
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv_file()


@dataclass(frozen=True)
class Settings:
    bot_token: str
    llm_api_key: str
    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_model: str = DEFAULT_MODEL
    llm_fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS
    groq_api_key: str = ""
    groq_base_url: str = DEFAULT_GROQ_BASE_URL
    groq_models: tuple[str, ...] = DEFAULT_GROQ_MODELS
    llm_timeout_seconds: float = 150.0
    llm_max_tokens: int = 4096
    llm_temperature: float = 0.7
    llm_reasoning_effort: str = ""
    llm_min_request_interval: float = 3.1
    llm_max_attempts_per_model: int = 2
    llm_retry_backoff_seconds: float = 2.0
    database_path: str = "data/bot.db"
    max_document_bytes: int = TELEGRAM_FILE_LIMIT_BYTES
    max_input_chars: int = DEFAULT_MAX_INPUT_CHARS
    max_example_chars: int = 24000
    max_example_item_chars: int = 20000
    max_chunk_chars: int = 8000
    http_referer: str = "https://github.com/yoa07x/bot-transcriptor"
    app_title: str = "Bot Transcriptor"

    @property
    def all_models(self) -> tuple[str, ...]:
        models: list[str] = []
        for model in (self.llm_model, *self.llm_fallback_models):
            model = model.strip()
            if model and model not in models:
                models.append(model)
        return tuple(models)


class ConfigError(RuntimeError):
    """Error de configuración de entorno."""


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} debe ser un número") from exc


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} debe ser un número entero") from exc


def load_settings(*, require_llm_key: bool = True) -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise ConfigError("Falta la variable de entorno BOT_TOKEN")

    llm_api_key = os.getenv("LLM_API_KEY", "").strip()
    if require_llm_key and not llm_api_key:
        raise ConfigError("Falta la variable de entorno LLM_API_KEY")

    fallback_raw = os.getenv("LLM_FALLBACK_MODELS")
    if fallback_raw is None:
        fallbacks = DEFAULT_FALLBACK_MODELS
    else:
        fallbacks = tuple(part.strip() for part in fallback_raw.split(",") if part.strip())

    groq_models_raw = os.getenv("GROQ_MODELS")
    if groq_models_raw is None:
        groq_models = DEFAULT_GROQ_MODELS
    else:
        groq_models = tuple(part.strip() for part in groq_models_raw.split(",") if part.strip())

    return Settings(
        bot_token=bot_token,
        llm_api_key=llm_api_key,
        llm_base_url=os.getenv("LLM_BASE_URL", DEFAULT_LLM_BASE_URL).strip().rstrip("/") or DEFAULT_LLM_BASE_URL,
        llm_model=os.getenv("LLM_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        llm_fallback_models=fallbacks,
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_base_url=os.getenv("GROQ_BASE_URL", DEFAULT_GROQ_BASE_URL).strip().rstrip("/") or DEFAULT_GROQ_BASE_URL,
        groq_models=groq_models,
        llm_timeout_seconds=_get_float("LLM_TIMEOUT_SECONDS", 150.0),
        llm_max_tokens=_get_int("LLM_MAX_TOKENS", 4096),
        llm_temperature=_get_float("LLM_TEMPERATURE", 0.7),
        llm_reasoning_effort=os.getenv("LLM_REASONING_EFFORT", "").strip(),
        llm_min_request_interval=_get_float("LLM_MIN_REQUEST_INTERVAL", 3.1),
        llm_max_attempts_per_model=max(1, _get_int("LLM_MAX_ATTEMPTS_PER_MODEL", 2)),
        llm_retry_backoff_seconds=_get_float("LLM_RETRY_BACKOFF_SECONDS", 2.0),
        database_path=os.getenv("DATABASE_PATH", "data/bot.db").strip() or "data/bot.db",
        max_document_bytes=_get_int("MAX_DOCUMENT_BYTES", TELEGRAM_FILE_LIMIT_BYTES),
        max_input_chars=_get_int("MAX_INPUT_CHARS", DEFAULT_MAX_INPUT_CHARS),
        max_example_chars=_get_int("MAX_EXAMPLE_CHARS", 24000),
        max_example_item_chars=_get_int("MAX_EXAMPLE_ITEM_CHARS", 20000),
        max_chunk_chars=_get_int("MAX_CHUNK_CHARS", 8000),
        http_referer=os.getenv("HTTP_REFERER", "https://github.com/yoa07x/bot-transcriptor"),
        app_title=os.getenv("APP_TITLE", "Bot Transcriptor"),
    )
