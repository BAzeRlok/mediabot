import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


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
    ai_provider: str = "deepseek"
    ai: Endpoint = field(default_factory=Endpoint)
    model: str = "deepseek-flash"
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
    qb_upload: bool = False
    qb_trackers: frozenset[str] = frozenset()
    stt_host: str = ""
    stt_port: int = 10300
    tts_host: str = ""
    tts_port: int = 10200
    tts_voice: str = ""
    ha_token: str = field(default="", repr=False)
    ha_user: int = 0
    poll_seconds: int = 90
    low_disk_gib: int = 25
    confirmation_seconds: int = 300
    mount_root: Path = Path("/media-ro")
    log_level: str = "INFO"

    @classmethod
    def load(cls):
        def endpoint(name: str) -> Endpoint:
            return Endpoint(url(env(name + "_URL")), env(name + "_API_KEY"))

        providers = {
            "deepseek": "https://api.deepseek.com", "openrouter": "https://openrouter.ai/api/v1",
            "ollama": "http://ollama:11434/v1", "openai": "https://api.openai.com/v1",
            "compatible": "",
        }
        provider = env("AI_PROVIDER", "deepseek").lower()
        if provider not in providers:
            raise ValueError("AI_PROVIDER: deepseek, openrouter, ollama, openai или compatible")
        allowed, admins = ids("TELEGRAM_ALLOWED_USERS"), ids("TELEGRAM_ADMIN_USERS")
        if not admins <= allowed:
            raise ValueError("TELEGRAM_ADMIN_USERS должен быть подмножеством TELEGRAM_ALLOWED_USERS")
        if not flag("REQUIRE_CONFIRMATION", "true"):
            raise ValueError("REQUIRE_CONFIRMATION должен быть включён")
        mapping = {int(k): v for k, v in json.loads(env("JELLYFIN_USERS_JSON", "{}")).items()}
        ha_user = int(env("HOME_ASSISTANT_USER_ID", "0"))
        if any((k not in allowed and k != ha_user) or not isinstance(v, str)
               or not re.fullmatch(r"[a-fA-F0-9-]{32,36}", v) for k, v in mapping.items()):
            raise ValueError("JELLYFIN_USERS_JSON: требуется соответствие разрешённых ID и Jellyfin User ID")
        timezone = env("TZ", "Europe/Moscow")
        ZoneInfo(timezone)
        token = env("HOME_ASSISTANT_API_TOKEN")
        if token and len(token) < 32:
            raise ValueError("HOME_ASSISTANT_API_TOKEN: минимальная длина 32 символа")
        prompt = env("AI_PROMPT_FILE")
        return cls(
            data=Path(env("DATA_DIR", "/data")), telegram=env("TELEGRAM_BOT_TOKEN"), allowed=allowed,
            admins=admins, ai_provider=provider, ai=Endpoint(url(env("OPENAI_BASE_URL") or providers[provider]),
            env("OPENAI_API_KEY")), model=env("MODEL") or ("deepseek-flash" if provider == "deepseek" else ""),
            prompt_file=Path(prompt) if prompt else None, language=env("LANGUAGE", "ru"), timezone=timezone,
            sonarr=endpoint("SONARR"), radarr=endpoint("RADARR"), prowlarr=endpoint("PROWLARR"),
            jellyfin=endpoint("JELLYFIN"), jellyfin_public=url(env("JELLYFIN_PUBLIC_URL")),
            jellyfin_users=mapping, qb_url=url(env("QB_URL")),
            qb_username=env("QB_USERNAME"), qb_password=env("QB_PASSWORD"), qb_upload=flag("QB_ALLOW_UPLOAD"),
            qb_trackers=frozenset(env("QB_ALLOWED_TRACKER_HOSTS").lower().replace(",", " ").split()),
            stt_host=env("WYOMING_STT_HOST"), stt_port=int(env("WYOMING_STT_PORT", "10300")),
            tts_host=env("WYOMING_TTS_HOST"), tts_port=int(env("WYOMING_TTS_PORT", "10200")),
            tts_voice=env("WYOMING_TTS_VOICE"), ha_token=token, ha_user=ha_user,
            poll_seconds=max(30, int(env("POLL_SECONDS", "90"))),
            low_disk_gib=max(1, int(env("LOW_DISK_GIB", "25"))),
            confirmation_seconds=min(900, max(30, int(env("CONFIRMATION_SECONDS", "300")))),
            mount_root=Path(env("MEDIA_ROOT", "/media-ro")), log_level=env("LOG_LEVEL", "INFO"),
        )

    def secrets(self) -> tuple[str, ...]:
        keys = (self.telegram, self.ai.key, self.sonarr.key, self.radarr.key, self.prowlarr.key,
                self.jellyfin.key, self.qb_password, self.ha_token)
        return tuple(sorted({key for key in keys if key}, key=len, reverse=True))
