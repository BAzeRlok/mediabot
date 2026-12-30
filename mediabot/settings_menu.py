import re

from .cloud_voice import priority as voice_priority
from .models import Preferences
from .quality import QUALITY_PRESETS, quality_rules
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
    "quality_priority": ("Приоритет качества", "Выберите качества по порядку или введите их через запятую. Например, 2К HDR, 2К SDR, 1080p. «Сброс» очищает порядок."),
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
VIDEO = ("quality_priority", "preferred", "max_movie_gib", "max_episode_gib")
ADVANCED = ("min_seeds", "preferred_groups", "avoid_groups")
SCHEDULE = ("quiet", "daily_hour", "weekly_hour")
FAVORITES = ("favorite_genres", "favorite_actors")
LISTS = {"quality_priority", "preferred", "preferred_voiceovers", "preferred_groups", "avoid_groups", "favorite_genres", "favorite_actors"}
PRESETS = {"preferred": ("2160p", "1080p", "720p", "576p", "480p", "H.264", "HEVC", "AV1", "VP9", "MPEG-4", "MPEG-2"),
           "quality_priority": QUALITY_PRESETS,
           "preferred_voiceovers": tuple(NAMES)[:10]}
SPEECH_LANGUAGES = {"ru": "Русский", "en": "English"}
VOICEOVER_LIST_REQUEST = re.compile(r"(?:какие(?: озвучки)?(?: есть| доступны)?|какие (?:есть|доступны) озвучки|"
                                   r"(?:покажи(?:те)? )?(?:список(?: озвучек)?|доступные(?: озвучки)?))")


def parent(field):
    if field == "ai_prompt":
        return "assistant"
    if field == "preferred_voiceovers":
        return "audio"
    if field in ADVANCED:
        return "advanced"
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
           jellyfin_configured=False, admin=False, upload_default=True, import_kinds=()):
    if section == "main":
        return "Настройки MediaBot", keys([
            [button("Медиа", "s:media"), button("Голосовые сообщения", "s:voice")],
            [button("Уведомления", "m:notifications"), button("Ассистент", "s:assistant")],
            [back()],
        ])
    if section == "media":
        rows = [[button("Качество и размер", "s:video"), button("Озвучки релизов", "s:audio")],
                [button("Рекомендации", "s:favorites")]]
        if jellyfin_configured:
            rows[-1].append(button("Профиль Jellyfin", "s:jellyfin"))
        if admin:
            rows.append([button("Подтверждения", "s:confirmation"), button("Торренты", "s:torrents")])
        return "Медиа", keys(rows + [[button("‹ Настройки", "s:main")]])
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
                           [button("‹ Медиа", "s:media")]])
    if section == "torrents":
        enabled = prefs.get("qb_upload", upload_default)
        text = ("Прямое добавление торрентов · " + ("включено" if enabled else "выключено") +
                "\n\nПришлите .torrent или magnet, выберите категорию qBittorrent и подтвердите отправку.")
        rows = [[button("Выключить" if enabled else "Включить", "s:torrents:" + ("disable" if enabled else "enable"))]]
        for kind, label in (("series", "Импорт сериалов"), ("movie", "Импорт фильмов")):
            if kind in import_kinds:
                rows.append([button(label, "s:import:" + kind)])
        return text, keys(rows + [[button("‹ Медиа", "s:media")]])
    if section in {"video", "advanced", "favorites"}:
        names = {"video": "Качество и размер", "advanced": "Дополнительные параметры", "favorites": "Предпочтения рекомендаций"}
        fields = {"video": VIDEO, "advanced": ADVANCED, "favorites": FAVORITES}[section]
        rows = [[setting_button(f, prefs)] for f in fields]
        if section == "video":
            rows.append([button("Дополнительно", "s:advanced")])
        nav = button("‹ Качество и размер", "s:video") if section == "advanced" else button("‹ Медиа", "s:media")
        return names[section], keys(rows + [[nav]])
    if section == "audio":
        current = prefs.get("audio_preference", "ru")
        priority = " → ".join(prefs.get("preferred_voiceovers") or []) or "не задан"
        return "Озвучки релизов\n\nПриоритет — " + priority, keys([
            [button(("✓ " if name == current else "") + label, "s:audio:" + name)]
            for name, label in (("ru", "Русская"), ("original", "Оригинал"), ("any", "Любая"))
        ] + [[button(OPTIONS["preferred_voiceovers"][0], "s:presets:preferred_voiceovers")],
             [button("Доступные озвучки", "s:audio:list")],
             [button("‹ Медиа", "s:media")]])
    if section == "voice-language":
        selected = prefs.get("stt_language") or language
        rows = [[button(("✓ " if name == selected else "") + label, "s:voice-language:" + name)
                 for name, label in SPEECH_LANGUAGES.items()]]
        return "Язык распознавания голосовых сообщений", keys(rows + [[button("‹ Голос", "s:voice")]])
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
        rows.append([button("Язык распознавания · " + SPEECH_LANGUAGES.get(selected, "Русский"),
                            "s:voice-language")])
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


def setting_button(field, prefs):
    action = "presets" if field in PRESETS else "edit"
    return button(f"{OPTIONS[field][0]} · {value_label(field, prefs)}", f"s:{action}:{field}")


def preset_screen(field, prefs):
    selected = prefs.get(field) or []
    separator = " → " if field in {"preferred_voiceovers", "quality_priority"} else ", "
    title = OPTIONS[field][0] + "\n\n" + (separator.join(selected) or "Не задано")
    values = PRESETS[field]
    choices = [button(("✓ " if item in selected else "") + item, f"s:pick:{field}:{index}")
               for index, item in enumerate(values)]
    rows = [choices[index:index + 2] for index in range(0, len(choices), 2)]
    edit = "s:audio:list" if field == "preferred_voiceovers" else "s:edit:" + field
    edit_title = "Все озвучки и ручной ввод" if field == "preferred_voiceovers" else "Ввести вручную"
    rows.append([button(edit_title, edit)])
    if selected:
        rows.append([button("Сбросить", f"s:pick:{field}:clear")])
    return title, keys(rows + [[button("‹ Назад", "s:" + parent(field))]])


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
        if field == "quality_priority":
            values = quality_rules(values)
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
