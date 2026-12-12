import asyncio
import base64
import json
import logging
import re
from urllib.parse import urlsplit

import httpx

from .clients.http import ServiceError
from .voice import FORMAT, MAX_AUDIO, ffmpeg, speech_pcm

log = logging.getLogger(__name__)
API_NAMES = {"deepseek": "DeepSeek", "google": "Google Cloud"}
DEEPSEEK_VOICES = {"stella": "Stella", "tide": "Tide"}
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
GOOGLE_TTS = "https://texttospeech.googleapis.com/v1"
GOOGLE_STT = "https://speech.googleapis.com/v2"
DEEPSEEK_SPEECH = "https://api.deepseek.com/v1/tools"
DEEPSEEK_MODELS = "https://api.deepseek.com/models"
RUSSIAN = re.compile(r"[а-яё]", re.I)
GOOGLE_PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def sources(settings, task):
    result = {}
    provider = getattr(settings, task + "_api_provider")
    if provider:
        result["api"] = API_NAMES[provider]
    if getattr(settings, task + "_host"):
        result["local"] = "Wyoming"
    return result


def priority(configured, preference):
    order = tuple(configured)
    if len(order) == 2 and preference == "local":
        return "local", "api"
    return order


def voice_key(settings, backend):
    return f"{settings.tts_api_provider}_tts_voice" if backend == "api" else "tts_voice"


async def speech_request(configured, preference, local_call, api_call):
    order = priority(configured, preference)
    if not order:
        raise ServiceError("Голос", "голосовой сервис не настроен")
    for index, name in enumerate(order):
        try:
            return await (api_call if name == "api" else local_call)()
        except ServiceError as exc:
            if index + 1 == len(order):
                raise
            log.warning("voice_fallback from=%s to=%s service=%s", name, order[index + 1], exc.service)


def language_code(language):
    return "en-US" if language == "en" else "ru-RU"


class CloudVoice:
    def __init__(self, http, settings):
        self.http, self.c = http, settings
        self.credentials = None
        self.google_project = ""
        self.auth_lock = asyncio.Lock()

    def default_voice(self):
        if self.c.tts_api_provider == "deepseek":
            return self.c.deepseek_tts_voice or "stella"
        return self.c.google_tts_voice

    def deepseek_headers(self):
        key = self.c.deepseek_audio_key
        if not key and self.c.ai_provider == "deepseek" and urlsplit(self.c.ai.url).hostname == "api.deepseek.com":
            key = self.c.ai.key
        if not key or not key.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise ServiceError("DeepSeek", "укажите DEEPSEEK_AUDIO_API_KEY")
        return {"Authorization": f"Bearer {key}"}

    def authorize_google(self, url, method):
        import google.auth
        import requests
        from google.auth.transport.requests import Request

        with requests.Session() as session:
            request = Request(session=session)

            def bounded_request(*args, **kwargs):
                kwargs["timeout"] = min(8, kwargs.get("timeout") or 8)
                return request(*args, **kwargs)

            if self.credentials is None:
                self.credentials, self.google_project = google.auth.default(scopes=GOOGLE_SCOPES, request=bounded_request)
            headers = {}
            self.credentials.before_request(bounded_request, method, url, headers)
        if project := self.c.google_cloud_project:
            headers.setdefault("x-goog-user-project", project)
        return headers, self.c.google_cloud_project or self.google_project

    async def google_headers(self, url, method):
        try:
            from google.auth.exceptions import GoogleAuthError
        except ImportError:
            raise ServiceError("Google Cloud", "компонент авторизации Google недоступен") from None
        try:
            async with asyncio.timeout(18), self.auth_lock:
                return await asyncio.to_thread(self.authorize_google, url, method)
        except (GoogleAuthError, OSError, ValueError, TimeoutError):
            raise ServiceError("Google Cloud", "не удалось получить доступ через ADC") from None

    async def body(self, service, method, url, *, limit, **kwargs):
        try:
            async with asyncio.timeout(40), self.http.stream(method, url, timeout=httpx.Timeout(30, connect=5),
                                                            follow_redirects=False, **kwargs) as result:
                if not result.is_success:
                    log.warning("speech_api_error service=%s status=%s", service, result.status_code)
                    raise ServiceError(service, f"HTTP {result.status_code}", result.status_code)
                data = bytearray()
                async for chunk in result.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise ServiceError(service, "ответ голосового сервиса слишком большой")
                    data.extend(chunk)
            return bytes(data)
        except (TimeoutError, httpx.RequestError) as exc:
            log.warning("speech_api_error service=%s type=%s", service, type(exc).__name__)
            raise ServiceError(service, "голосовой API недоступен или отвечает слишком долго") from None

    async def json_response(self, service, method, url, *, limit=512_000, **kwargs):
        try:
            result = json.loads(await self.body(service, method, url, limit=limit, **kwargs))
            if isinstance(result, dict):
                return result
        except ValueError:
            pass
        raise ServiceError(service, "голосовой API вернул неожиданный ответ")

    async def status(self, task):
        provider = getattr(self.c, task + "_api_provider")
        service = API_NAMES[provider]
        if provider == "deepseek":
            result = await self.json_response(service, "GET", DEEPSEEK_MODELS, headers=self.deepseek_headers())
            if not isinstance(result.get("data"), list):
                raise ServiceError(service, "неожиданный список моделей")
        elif task == "tts":
            await self.voices(self.c.language)
        else:
            headers, project = await self.google_headers(GOOGLE_STT, "GET")
            if not GOOGLE_PROJECT.fullmatch(project or ""):
                raise ServiceError(service, "укажите GOOGLE_CLOUD_PROJECT")
            route = f"{GOOGLE_STT}/projects/{project}/locations/global/recognizers"
            await self.json_response(service, "GET", route, headers=headers, params={"pageSize": 1})
        return f"{service} · API доступен"

    async def transcribe(self, ogg, language):
        service = API_NAMES[self.c.stt_api_provider]
        if not ogg or len(ogg) > MAX_AUDIO:
            raise ServiceError(service, "проверьте размер голосового сообщения")
        if self.c.stt_api_provider == "deepseek":
            result = await self.json_response(service, "POST", DEEPSEEK_SPEECH + "/asr",
                                              headers=self.deepseek_headers(),
                                              files={"file": ("message.ogg", ogg, "audio/ogg")})
            text = result.get("text")
        else:
            text = await self.google_transcript(ogg, language)
        if not isinstance(text, str) or not text.strip():
            raise ServiceError(service, "речь не распознана")
        return text.strip()[:2400]

    async def google_transcript(self, ogg, language):
        try:
            pcm = await speech_pcm(ogg)
        except (OSError, ValueError, TimeoutError):
            raise ServiceError("Google Cloud", "не удалось подготовить аудио для распознавания") from None
        headers, project = await self.google_headers(GOOGLE_STT, "POST")
        if not GOOGLE_PROJECT.fullmatch(project or ""):
            raise ServiceError("Google Cloud", "укажите GOOGLE_CLOUD_PROJECT")
        route = f"{GOOGLE_STT}/projects/{project}/locations/global/recognizers/_:recognize"
        chunk_size = FORMAT["rate"] * 2 * 55
        config = {"explicitDecodingConfig": {"encoding": "LINEAR16", "sampleRateHertz": FORMAT["rate"],
                                            "audioChannelCount": 1}, "languageCodes": [language_code(language)],
                  "model": "long"}
        transcripts = []
        for offset in range(0, len(pcm), chunk_size):
            response = await self.json_response("Google Cloud", "POST", route, headers=headers,
                                                json={"config": config,
                                                      "content": base64.b64encode(pcm[offset:offset + chunk_size]).decode()})
            try:
                for segment in response.get("results", []):
                    if alternatives := segment.get("alternatives"):
                        transcripts.append(alternatives[0]["transcript"].strip())
            except (TypeError, KeyError, IndexError, AttributeError):
                raise ServiceError("Google Cloud", "неожиданный формат расшифровки") from None
        return " ".join(transcripts)

    async def synthesize(self, text, voice):
        service = API_NAMES[self.c.tts_api_provider]
        voice = voice or self.default_voice()
        if self.c.tts_api_provider == "deepseek":
            if RUSSIAN.search(text):
                raise ServiceError(service, "синтез русской речи недоступен")
            if voice not in DEEPSEEK_VOICES:
                raise ServiceError(service, "голос DeepSeek должен быть stella или tide")
            audio = await self.body(service, "POST", DEEPSEEK_SPEECH + "/tts", limit=8 * MAX_AUDIO,
                                    headers=self.deepseek_headers(), json={"text": text[:900], "voice_id": voice,
                                                                         "format": "wav"})
            try:
                return await ffmpeg(audio, ("-f", "wav"), ("-c:a", "libopus", "-f", "ogg"))
            except (OSError, ValueError, TimeoutError):
                raise ServiceError(service, "не удалось преобразовать голосовой ответ") from None
        language = "-".join(voice.split("-")[:2]) if voice else "ru-RU" if RUSSIAN.search(text) else "en-US"
        selection = {"languageCode": language}
        if voice:
            selection["name"] = voice
        url = GOOGLE_TTS + "/text:synthesize"
        headers, _ = await self.google_headers(url, "POST")
        result = await self.json_response(service, "POST", url, headers=headers, limit=2 * MAX_AUDIO,
                                          json={"input": {"text": text[:900]}, "voice": selection,
                                                "audioConfig": {"audioEncoding": "OGG_OPUS"}})
        try:
            audio = base64.b64decode(result["audioContent"], validate=True)
            if audio.startswith(b"OggS") and len(audio) <= MAX_AUDIO:
                return audio
        except (KeyError, ValueError, TypeError):
            pass
        raise ServiceError(service, "сервис не вернул голос в формате Ogg Opus")

    async def voices(self, language):
        if self.c.tts_api_provider == "deepseek":
            return DEEPSEEK_VOICES
        url = GOOGLE_TTS + "/voices"
        headers, _ = await self.google_headers(url, "GET")
        result = await self.json_response("Google Cloud", "GET", url, headers=headers,
                                          params={"languageCode": language_code(language)})
        if not isinstance(result.get("voices"), list):
            raise ServiceError("Google Cloud", "неожиданный список голосов")
        return {name: name for voice in result["voices"] if isinstance(voice, dict)
                and isinstance(name := voice.get("name"), str) and 0 < len(name) <= 128}
