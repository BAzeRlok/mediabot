import asyncio
import json
import logging
import socket

from .clients.http import ServiceError

FORMAT = {"rate": 16000, "width": 2, "channels": 1}
MAX_AUDIO = 3 * 1024**2
MAX_SECONDS = 90
MAX_EVENT_DATA = 64_000
MAX_INFO_DATA = 256 * 1024
log = logging.getLogger(__name__)


async def connect_wyoming(service, host, port):
    try:
        async with asyncio.timeout(6):
            return await asyncio.open_connection(host, port)
    except (OSError, TimeoutError) as exc:
        log.debug("wyoming_connection_failed service=%s host=%s port=%s error=%s",
                  service, host, port, type(exc).__name__)
        if host.casefold() in {"localhost", "127.0.0.1", "::1"}:
            reason = ("проверьте опубликованный порт. В сети bridge укажите адрес Wyoming-сервиса "
                      "или IP Docker-хоста")
        elif isinstance(exc, socket.gaierror):
            reason = "имя хоста не найдено"
        elif isinstance(exc, TimeoutError):
            reason = "тайм-аут соединения"
        elif isinstance(exc, ConnectionRefusedError):
            reason = "порт отклонил соединение"
        else:
            reason = "соединение недоступно"
        raise ServiceError(service, f"{host}:{port} — {reason}") from None


async def write_event(writer, event, data=None, payload=b""):
    header = {"type": event, "data": data or {}}
    if payload:
        header["payload_length"] = len(payload)
    writer.write(json.dumps(header).encode() + b"\n" + payload)
    await writer.drain()


async def read_event(reader):
    line = await reader.readline()
    if not line:
        raise EOFError
    header = json.loads(line)
    length = header.get("data_length", 0)
    payload = header.get("payload_length", 0)
    data_limit = MAX_INFO_DATA if header.get("type") == "info" else MAX_EVENT_DATA
    if (not isinstance(length, int) or not 0 <= length <= data_limit
            or not isinstance(payload, int) or not 0 <= payload <= MAX_AUDIO):
        raise ValueError("Недопустимый размер ответа Wyoming")
    data = header.get("data") or {}
    if length:
        data.update(json.loads(await reader.readexactly(length)))
    return header["type"], data, await reader.readexactly(payload) if payload else b""


async def ffmpeg(data, input_args, output_args):
    async with asyncio.timeout(18):
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
            "-filter_threads", "1", "-protocol_whitelist", "pipe", *input_args, "-i", "pipe:0",
            *output_args, "pipe:1", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await proc.communicate(data)
            if proc.returncode or not stdout or len(stdout) > MAX_AUDIO:
                raise ValueError("FFmpeg не смог обработать сообщение")
            return stdout
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


async def speech_pcm(ogg):
    return await ffmpeg(ogg, ("-f", "ogg"), ("-t", str(MAX_SECONDS), "-f", "s16le", "-ac", "1",
                                            "-ar", str(FORMAT["rate"])))


async def transcribe(settings, ogg):
    if not settings.stt_host:
        raise ServiceError("Whisper", "распознавание не настроено")
    if len(ogg) > MAX_AUDIO:
        raise ServiceError("Whisper", "голосовое сообщение слишком большое")
    try:
        pcm = await speech_pcm(ogg)
        async with asyncio.timeout(75):
            reader, writer = await connect_wyoming("Whisper", settings.stt_host, settings.stt_port)
            try:
                await write_event(writer, "transcribe", {"language": settings.language})
                await write_event(writer, "audio-start", FORMAT)
                for offset in range(0, len(pcm), 32000):
                    await write_event(writer, "audio-chunk", FORMAT, pcm[offset:offset+32000])
                await write_event(writer, "audio-stop")
                for _ in range(400):
                    event, data, _ = await read_event(reader)
                    if event == "transcript":
                        text = data["text"].strip()
                        if text:
                            return text[:2400]
                        break
                    if event == "error":
                        break
            finally:
                writer.close()
    except TimeoutError:
        raise ServiceError("Whisper", "истекло время распознавания речи") from None
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        log.info("wyoming_transcribe_failed error=%s", type(exc).__name__)
        raise ServiceError("Whisper", "не удалось обработать голосовое сообщение") from None
    raise ServiceError("Whisper", "речь не распознана")


async def synthesize(settings, text, *, voice=None):
    try:
        async with asyncio.timeout(30):
            reader, writer = await connect_wyoming("Wyoming TTS", settings.tts_host, settings.tts_port)
            try:
                args = {"text": text[:900]}
                if name := voice or settings.tts_voice:
                    args["voice"] = {"name": name}
                await write_event(writer, "synthesize", args)
                audio, fmt = bytearray(), None
                for _ in range(500):
                    event, data, payload = await read_event(reader)
                    if event == "audio-start":
                        fmt = data
                    elif event == "audio-chunk":
                        audio.extend(payload)
                        if len(audio) > MAX_AUDIO:
                            raise ValueError
                    elif event == "audio-stop":
                        break
                    elif event == "error":
                        raise ValueError
                if not fmt or not audio or fmt["width"] not in (1, 2, 4):
                    raise ValueError
                formats = {1: "u8", 2: "s16le", 4: "s32le"}
                return await ffmpeg(audio, ("-f", formats[fmt["width"]], "-ar", str(fmt["rate"]),
                                            "-ac", str(fmt["channels"])), ("-c:a", "libopus", "-f", "ogg"))
            finally:
                writer.close()
    except TimeoutError:
        raise ServiceError("Wyoming TTS", "истекло время синтеза речи") from None
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        log.info("wyoming_synthesis_failed error=%s", type(exc).__name__)
        raise ServiceError("Wyoming TTS", "не удалось синтезировать ответ") from None


async def service_info(host, port, *, service="Wyoming"):
    async with asyncio.timeout(6):
        reader, writer = await connect_wyoming(service, host, port)
        try:
            await write_event(writer, "describe")
            event, data, _ = await read_event(reader)
            return event, data
        finally:
            writer.close()


async def voice_status(service, host, port, capability):
    try:
        event, data = await service_info(host, port, service=service)
    except TimeoutError:
        raise ServiceError(service, f"{host}:{port} — нет ответа Wyoming вовремя") from None
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError):
        raise ServiceError(service, f"{host}:{port} — некорректный ответ Wyoming") from None
    if event != "info" or not isinstance(data, dict) or not data.get(capability):
        raise ServiceError(service, f"{host}:{port} — сервис не объявил возможность {capability}")
    log.debug("wyoming_status_ok service=%s host=%s port=%s", service, host, port)
    return "доступен"


async def available_voices(settings):
    try:
        event, data = await service_info(settings.tts_host, settings.tts_port, service="Wyoming TTS")
        if event != "info":
            raise ValueError
        voices = {}
        for program in data.get("tts") or []:
            for row in program.get("voices") or []:
                name = row.get("name")
                if isinstance(name, str) and 0 < len(name) <= 128 and row.get("installed") is not False:
                    label = row.get("description")
                    voices[name] = " ".join(label.split())[:55] if isinstance(label, str) and label.strip() else name[:55]
        return voices
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, TimeoutError):
        raise ServiceError("Wyoming TTS", "список голосов сейчас недоступен") from None
