import re

from .models import Preferences
from .cloud_voice import priority as voice_priority
from .telegram_ui import back, button, keys
from .voiceovers import NAMES, voiceover_preferences

OPTIONS = {
    "min_seeds": ("Минимум сидов", "Введите минимальное число сидов, например 3. Ноль сбрасывает настройку."),
    "max_movie_gib": ("Размер фильма", "Введите предел в ГиБ, например 12. Ноль снимает ограничение."),
    "max_episode_gib": ("Размер серии", "Введите предел в ГиБ, например 2.5. Ноль снимает ограничение."),
    "daily_hour": ("Дневная сводка", "Введите час от 0 до 23 или «выкл»."),
    "weekly_hour": ("Недельная сводка", "Введите час понедельника от 0 до 23 или «выкл»."),
    "quiet": ("Тихие часы", "Введите часы через дефис, например 23–8. Одинаковые часы отключают ограничение."),
    "preferred": ("Качество и кодеки", "Введите предпочтения через запятую, например 1080p, H.264. «Сброс» очищает список."),
    "preferred_voiceovers": ("Приоритет озвучек", "Введите до 15 озвучек по порядку через запятую, например RHS, ТВ-3, TVShows. «Сброс» очищает список."),
    "preferred_groups": ("Любимые релиз-группы", "Введите названия через запятую или «сброс»."),
    "avoid_groups": ("Исключённые релиз-группы", "Введите названия через запятую или «сброс»."),
    "favorite_genres": ("Любимые жанры", "Введите жанры через запятую или «сброс»."),
    "favorite_actors": ("Любимые актёры", "Введите имена через запятую или «сброс»."),
    "ai_prompt": ("Изменить промпт", "Напишите дополнительные инструкции для ответов ассистента, до 3000 символов. "
                  "«Сброс» возвращает стандартный промпт."),
}
VIDEO_HELP = (
    "Разрешение",
    "2160p — 4K UHD",
    "1080p — Full HD",
    "720p — HD",
    "576p — DVD / SD",
    "480p — SD",
    "",
    "Видеокодеки",
    "H.264 — AVC, широкая совместимость",
    "HEVC — H.265, лучшее сжатие при сходном качестве",
    "AV1 — современный кодек с высокой степенью сжатия",
    "VP9 — распространён в WebM",
    "MPEG-4 — XviD и DivX, часто в AVI",
    "MPEG-2 — DVD-Video и старые записи",
)
VIDEO = ("preferred", "min_seeds", "max_movie_gib", "max_episode_gib", "preferred_groups", "avoid_groups")
SCHEDULE = ("quiet", "daily_hour", "weekly_hour")
FAVORITES = ("favorite_genres", "favorite_actors")
LISTS = {"preferred", "preferred_voiceovers", "preferred_groups", "avoid_groups", "favorite_genres", "favorite_actors"}
VOICEOVER_LIST_REQUEST = re.compile(r"(?:какие(?: озвучки)?(?: есть| доступны)?|какие (?:есть|доступны) озвучки|"
                                   r"(?:покажи(?:те)? )?(?:список(?: озвучек)?|доступные(?: озвучки)?))")


def parent(field):
    if field == "ai_prompt":
        return "assistant"
    if field == "preferred_voiceovers":
        return "audio"
    return "video" if field in VIDEO else "schedule" if field in SCHEDULE else "favorites"


def value_label(field, prefs):
    if field == "quiet":
        start, end = prefs.get("quiet_from", 23), prefs.get("quiet_to", 8)
        return "выкл" if start == end else f"{start:02}–{end:02}"
    val = prefs.get(field)
    if field in LISTS:
        return ", ".join(val)[:28] if val else "не задано"
    if field in {"daily_hour", "weekly_hour"}:
        return f"{val:02}:00" if val is not None else "выкл"
    if field == "min_seeds":
        return str(val or 0)
    return f"{val:g} ГиБ" if val else "без лимита"


def screen(prefs, section, *, speech=None, active_voice="", language="ru",
           jellyfin_configured=False, admin=False, upload_default=True):
    if section == "main":
        rows = [
            [button("Качество и размер", "s:video"), button("Озвучка", "s:audio")],
            [button("Уведомления", "m:notifications"), button("Время уведомлений", "s:schedule")],
            [button("Рекомендации", "s:favorites"), button("Голос", "s:voice")],
            [button("Ассистент", "s:assistant")],
        ]
        if jellyfin_configured:
            rows[-1].append(button("Профиль Jellyfin", "s:jellyfin"))
        if admin:
            rows.append([button("Подтверждения", "s:confirmation"), button("Торренты", "s:torrents")])
        return "Настройки MediaBot", keys(rows + [[back()]])
    if section == "assistant":
        value = prefs.get("ai_prompt") or "Стандартный"
        return f"Дополнительный промпт ассистента\n\n{value}", keys([
            [button(OPTIONS["ai_prompt"][0], "s:edit:ai_prompt")],
            [button("‹ Настройки", "s:main")],
        ])
    if section == "confirmation":
        direct = prefs.get("direct_release", False)
        text = ("Подтверждение выбранного релиза · " + ("выключено" if direct else "включено") +
                "\n\nПри выключении кнопка «Скачать №» сразу запускает выбранный релиз. "
                "Остальные действия требуют явного подтверждения.")
        return text, keys([[button("Включить" if direct else "Выключить",
                                  "s:confirmation:" + ("enable" if direct else "disable"))],
                           [button("‹ Настройки", "s:main")]])
    if section == "torrents":
        enabled = prefs.get("qb_upload", upload_default)
        text = ("Прямое добавление торрентов · " + ("включено" if enabled else "выключено") +
                "\n\nПришлите .torrent или magnet, выберите категорию qBittorrent и подтвердите отправку.")
        return text, keys([[button("Выключить" if enabled else "Включить",
                                  "s:torrents:" + ("disable" if enabled else "enable"))],
                           [button("‹ Настройки", "s:main")]])
    if section in {"video", "schedule", "favorites"}:
        names = {"video": "Качество и размер", "schedule": "Время уведомлений", "favorites": "Предпочтения рекомендаций"}
        fields = {"video": VIDEO, "schedule": SCHEDULE, "favorites": FAVORITES}[section]
        return names[section], keys([
            [button(f"{OPTIONS[f][0]} · {value_label(f, prefs)}", "s:edit:" + f)] for f in fields
        ] + [[button("‹ Настройки", "s:main")]])
    if section == "audio":
        current = prefs.get("audio_preference", "ru")
        priority = " → ".join(prefs.get("preferred_voiceovers") or []) or "не задан"
        return "Озвучка\n\nПриоритет — " + priority, keys([
            [button(("✓ " if name == current else "") + label, "s:audio:" + name)]
            for name, label in (("ru", "Русская"), ("original", "Оригинал"), ("any", "Любая"))
        ] + [[button(OPTIONS["preferred_voiceovers"][0], "s:edit:preferred_voiceovers")],
             [button("Доступные озвучки", "s:audio:list")],
             [button("‹ Настройки", "s:main")]])
    speech = speech or {}
    stt, tts = speech.get("stt") or {}, speech.get("tts") or {}
    enabled = prefs.get("voice_reply", False)
    title = f"Голосовые ответы · {'включены' if enabled else 'выключены'}"
    rows = [[button("Выключить" if enabled else "Включить", "s:voice:toggle")]]
    if tts:
        title += f"\nГолос · {(active_voice or 'по умолчанию')[:72]}"
        if len(tts) == 1:
            rows.append([button("Выбрать голос", "s:voice:list")])
        else:
            rows.extend([button(f"Голоса · {name}", f"s:voice:list-{backend}")] for backend, name in tts.items())
    else:
        title = "Синтез речи ещё не подключён"
        rows = []
    if stt:
        selected = prefs.get("stt_language") or language
        title += "\nЯзык распознавания"
        rows.append([button(("✓ " if name == selected else "") + label, "s:voice:" + name)
                     for name, label in (("ru", "Русский"), ("en", "English"))])
    for mode, configured, label in (("stt", stt, "Распознавание"), ("tts", tts, "Синтез")):
        order = voice_priority(configured, prefs.get(mode + "_priority"))
        if order:
            title += "\n" + label + " · " + " → ".join(configured[backend] for backend in order)
        if len(order) == 2:
            rows.append([button(("✓ " if backend == order[0] else "") + f"{label} · {name}",
                                f"s:voice:{mode}-{backend}") for backend, name in configured.items()])
    if len(stt) == 2 or len(tts) == 2:
        title += "\nПри сбое используется следующий источник."
    return title, keys(rows + [[button("‹ Настройки", "s:main")]])


def wants_voiceover_list(text):
    return bool(VOICEOVER_LIST_REQUEST.fullmatch(" ".join(text.strip(" .!?").casefold().split())))


def preference_prompt(field, *, notice="", show_voiceovers=False):
    rows = []
    if field == "preferred_voiceovers" and not show_voiceovers:
        rows.append([button("Доступные озвучки", "s:audio:list")])
    rows.append([button("‹ Назад", "s:" + parent(field))])
    lines = []
    if show_voiceovers:
        lines.extend(("Доступные озвучки", ", ".join(NAMES)))
    if notice:
        lines.append(notice)
    if field == "preferred":
        lines.append("\n".join(VIDEO_HELP))
    lines.append(OPTIONS[field][1])
    return "\n\n".join(lines), keys(rows)


def preference_input(field, value):
    text = value.strip()
    if field == "ai_prompt":
        return Preferences(ai_prompt=None if text.casefold() == "сброс" else text).model_dump(exclude_unset=True)
    if field in LISTS:
        values = [] if text.casefold() == "сброс" else [s.strip() for s in text.split(",") if s.strip()]
        if field == "preferred_voiceovers":
            values = voiceover_preferences(values)
        return Preferences.model_validate({field: values}).model_dump(exclude_unset=True)
    if field == "quiet":
        match = re.fullmatch(r"(\d{1,2})(?::00)?\s*[-–—]\s*(\d{1,2})(?::00)?", text)
        if not match:
            raise ValueError
        return Preferences(quiet_from=int(match[1]), quiet_to=int(match[2])).model_dump(exclude_unset=True)
    if field in {"max_movie_gib", "max_episode_gib"}:
        parsed = float(text.replace(",", "."))
        return Preferences.model_validate({field: None if parsed == 0 else parsed}).model_dump(exclude_unset=True)
    if field in {"daily_hour", "weekly_hour"}:
        hour = None if text.casefold() in {"выкл", "выключить"} else int(text.removesuffix(":00"))
        return Preferences.model_validate({field: hour}).model_dump(exclude_unset=True)
    return Preferences(min_seeds=int(text)).model_dump(exclude_unset=True)
