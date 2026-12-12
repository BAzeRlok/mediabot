from urllib.parse import urlsplit

from .http import API, ServiceError


class ChatAPI(API):
    def __init__(self, http, settings):
        super().__init__(http, "AI", settings.ai, "Authorization")
        self.headers = {"Authorization": f"Bearer {settings.ai.key}"} if settings.ai.key else {}
        self.provider = settings.ai_provider
        self.model = settings.model

    @property
    def configured(self):
        return bool(self.endpoint.url and self.model and (
            self.endpoint.key or self.provider in {"ollama", "lmstudio", "vllm", "compatible"}
        ))

    async def status(self):
        if not self.configured:
            return "не настроен"
        # OpenRouter's model catalog is public. Read key metadata to check authorization.
        openrouter = self.provider == "openrouter" and urlsplit(self.endpoint.url).hostname == "openrouter.ai"
        label = f"{self.provider} · {' '.join(self.model.split())[:90]}"
        try:
            result = await self.request("GET", "/key" if openrouter else "/models", retry=False)
        except ServiceError as exc:
            if exc.status in {404, 405, 501}:
                raise ServiceError(self.service, f"{label} · API не поддерживает эту проверку", exc.status) from None
            raise ServiceError(self.service, f"{label} · {exc.reason}", exc.status) from None
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict if openrouter else list):
            raise ServiceError(self.service, f"{label} · неожиданный ответ API")
        return f"{label} · API доступен"
