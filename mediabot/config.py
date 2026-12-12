import json
import os
import re
from dataclasses import dataclass, field
from ipaddress import IPv6Address
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


DEFAULT_AI_PROVIDER = "deepseek"
AI_DEFAULTS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-flash"),
    "openai": ("https://api.openai.com/v1", "gpt-4.1-mini"),
    "openrouter": ("https://openrouter.ai/api/v1", "openrouter/auto"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-hydrogen"),
    "anthropic": ("https://api.anthropic.com/v1", "claude-sonnet-4-6"),
    "xai": ("https://api.x.ai/v1", "grok-4.7"),
    "groq": ("https://api.groq.com/openai/v1", "llama-3.1-8b-instant"),
    "mistral": ("https://api.mistral.ai/v1", "mistral-small-latest"),
    "together": ("https://api.together.ai/v1", "Qwen/Qwen3.5-9B"),
    "fireworks": ("https://api.fireworks.ai/inference/v1", "accounts/fireworks/models/kimi-k2-instruct-0905"),
    "ollama": ("http://ollama:11434/v1", ""),
    "lmstudio": ("http://127.0.0.1:1234/v1", ""),
    "vllm": ("http://127.0.0.1:8000/v1", ""),
    "compatible": ("", ""),
}


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def flag(name: str, default: str = "false") -> bool:
    value = env(name, default).lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(f"{name}: ожидается true или false")
    return value in {"true", "1"}


def ids(name: str) -> frozenset[int]:
    result = frozenset(int(value) for value in re.split(r"[,\s]+", env(name)) if value)
    if any(value <= 0 for value in result):
        raise ValueError(f"{name}: ожидаются положительные Telegram ID")
    return result


def url(value: str) -> str:
    if not value:
        return ""
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or "\\" in value
            or any(ord(char) <= 32 for char in value)):
        raise ValueError("URL сервиса должен содержать http(s), хост и необязательный базовый путь")
    return value.rstrip("/")


class WyomingConfigError(ValueError):
    pass


def wyoming_address(name: str, default_port: int) -> tuple[str, int]:
    host = env(name)
    port = str(default_port)
    if host:
        match = re.fullmatch(r"([a-zA-Z0-9._-]+|\[[a-zA-Z0-9._:%-]+\])(?::([0-9]+))?", host)
        if match:
            host = match[1].removeprefix("[").removesuffix("]")
            port = match[2] or port
        if not match or match[1].startswith("["):
            try:
                if not re.fullmatch(r"[a-zA-Z0-9._:%-]+", host):
                    raise ValueError
                IPv6Address(host)
            except ValueError:
                raise WyomingConfigError(f"{name}: укажите имя хоста или IP-адрес с необязательным портом") from None
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise WyomingConfigError(f"{name}: порт должен быть целым числом от 1 до 65535")
    return host, int(port)


def speech_provider(name):
    value = env(name).lower()
    if value not in {"", "deepseek", "google"}:
        raise ValueError(f"{name}: deepseek, google или пустое значение")
    return value


def disk_aliases(value):
    aliases = {}
    for entry in value.split(",") if value else ():
        source, sep, alias = entry.rpartition("=")
        service, colon, path = source.strip().partition(":")
        if (not sep or not colon or service not in {"sonarr", "radarr"} or not path.strip()
                or not re.fullmatch(r"[\w .-]{1,60}", alias.strip())):
            raise ValueError("MEDIA_DISK_ALIASES: ожидается sonarr:/путь=имя,radarr:/путь=имя")
        aliases[f"{service}:{path.strip()}"] = alias.strip()
    return aliases


@dataclass(frozen=True)
class Endpoint:
    url: str = ""
    key: str = field(default="", repr=False)


@dataclass(frozen=True)
class Settings:
    data: Path = Path("/data")
    telegram: str = field(default="", repr=False)
    allowed: frozenset[int] = frozenset()
    admins: frozenset[int] = frozenset()
    ai_provider: str = DEFAULT_AI_PROVIDER
    ai: Endpoint = field(default_factory=Endpoint)
    model: str = AI_DEFAULTS[DEFAULT_AI_PROVIDER][1]
    prompt_file: Path | None = None
    language: str = "ru"
    timezone: str = "Europe/Moscow"
    sonarr: Endpoint = field(default_factory=Endpoint)
    radarr: Endpoint = field(default_factory=Endpoint)
    prowlarr: Endpoint = field(default_factory=Endpoint)
    jellyfin: Endpoint = field(default_factory=Endpoint)
    jellyfin_public: str = ""
    jellyfin_users: dict[int, str] = field(default_factory=dict, repr=False)
    qb_url: str = ""
    qb_username: str = field(default="", repr=False)
    qb_password: str = field(default="", repr=False)
    qb_upload: bool = True
    stt_host: str = ""
    stt_port: int = 10300
    tts_host: str = ""
    tts_port: int = 10200
    tts_voice: str = ""
    stt_api_provider: str = ""
    tts_api_provider: str = ""
    deepseek_audio_key: str = field(default="", repr=False)
    google_cloud_project: str = ""
    google_tts_voice: str = ""
    deepseek_tts_voice: str = ""
    poll_seconds: int = 90
    low_disk_gib: int = 25
    media_disk_aliases: dict[str, str] = field(default_factory=dict)
    confirmation_seconds: int = 300
    log_level: str = "INFO"

    @classmethod
    def load(cls):
        def endpoint(name: str) -> Endpoint:
            return Endpoint(url(env(name + "_URL")), env(name + "_API_KEY"))

        provider = env("AI_PROVIDER").lower() or DEFAULT_AI_PROVIDER
        if provider not in AI_DEFAULTS:
            raise ValueError("AI_PROVIDER: ожидается " + ", ".join(AI_DEFAULTS))
        default_url, default_model = AI_DEFAULTS[provider]
        allowed, admins = ids("TELEGRAM_ALLOWED_USERS"), ids("TELEGRAM_ADMIN_USERS")
        if not admins <= allowed:
            raise ValueError("TELEGRAM_ADMIN_USERS должен быть подмножеством TELEGRAM_ALLOWED_USERS")
        mapping = {int(k): v for k, v in json.loads(env("JELLYFIN_USERS_JSON", "{}")).items()}
        if any(not isinstance(v, str) or not re.fullmatch(r"[a-fA-F0-9-]{32,36}", v) for v in mapping.values()):
            raise ValueError("JELLYFIN_USERS_JSON: требуется соответствие разрешённых ID и Jellyfin User ID")
        timezone = env("TZ", "Europe/Moscow")
        ZoneInfo(timezone)
        prompt = env("AI_PROMPT_FILE")
        stt_host, stt_port = wyoming_address("WYOMING_STT_HOST", 10300)
        tts_host, tts_port = wyoming_address("WYOMING_TTS_HOST", 10200)
        return cls(
            data=Path(env("DATA_DIR", "/data")), telegram=env("TELEGRAM_BOT_TOKEN"), allowed=allowed,
            admins=admins, ai_provider=provider, ai=Endpoint(url(env("OPENAI_BASE_URL") or default_url),
            env("OPENAI_API_KEY")), model=env("MODEL") or default_model,
            prompt_file=Path(prompt) if prompt else None, language=env("LANGUAGE", "ru"), timezone=timezone,
            sonarr=endpoint("SONARR"), radarr=endpoint("RADARR"), prowlarr=endpoint("PROWLARR"),
            jellyfin=endpoint("JELLYFIN"), jellyfin_public=url(env("JELLYFIN_PUBLIC_URL")),
            jellyfin_users={key: value for key, value in mapping.items() if key in allowed},
            qb_url=url(env("QB_URL")),
            qb_username=env("QB_USERNAME"), qb_password=env("QB_PASSWORD"), qb_upload=flag("QB_ALLOW_UPLOAD", "true"),
            stt_host=stt_host, stt_port=stt_port, tts_host=tts_host, tts_port=tts_port,
            tts_voice=env("WYOMING_TTS_VOICE"),
            stt_api_provider=speech_provider("STT_API_PROVIDER"), tts_api_provider=speech_provider("TTS_API_PROVIDER"),
            deepseek_audio_key=env("DEEPSEEK_AUDIO_API_KEY"), google_cloud_project=env("GOOGLE_CLOUD_PROJECT"),
            google_tts_voice=env("GOOGLE_TTS_VOICE"), deepseek_tts_voice=env("DEEPSEEK_TTS_VOICE"),
            poll_seconds=max(30, int(env("POLL_SECONDS", "90"))),
            low_disk_gib=max(1, int(env("LOW_DISK_GIB", "25"))),
            media_disk_aliases=disk_aliases(env("MEDIA_DISK_ALIASES")),
            confirmation_seconds=min(900, max(30, int(env("CONFIRMATION_SECONDS", "300")))),
            log_level=env("LOG_LEVEL", "INFO"),
        )

    def secrets(self) -> tuple[str, ...]:
        keys = (self.telegram, self.ai.key, self.sonarr.key, self.radarr.key, self.prowlarr.key,
                self.jellyfin.key, self.qb_password, self.deepseek_audio_key)
        return tuple(sorted({key for key in keys if key}, key=len, reverse=True))
