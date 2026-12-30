from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

MENU = (
    ("🔍 Найти и скачать", "search"), ("🆕 Новинки", "premieres"),
    ("📥 Загрузки", "downloads"), ("🍿 Медиатека", "library"),
    ("📊 Состояние", "status"), ("⚙️ Настройки", "settings"),
)

COMMANDS = {
    "start": "Главное меню", "help": "Справка", "movie": "Поиск фильма", "series": "Поиск сериала",
    "search": "Найти фильм или сериал для загрузки", "downloads": "Загрузки", "speed": "Скорость загрузки и отдачи",
    "batch": "Загрузить список фильмов и сериалов",
    "movies": "Каталог фильмов", "tv": "Каталог сериалов", "missing": "Чего нет в каталоге",
    "calendar": "Календарь релизов", "recommend": "Рекомендации из медиатеки",
    "recent": "Недавно добавленное", "files": "Самые большие фильмы и сериалы",
    "organize": "Проверка импорта", "scan": "Запросить обновление Jellyfin", "disk": "Место на дисках",
    "status": "Состояние сервисов", "notifications": "Категории уведомлений",
    "settings": "Предпочтения", "cancel": "Отменить подтверждения", "reset": "Сбросить диалог",
}

FIELDS = {"id": "ID", "tmdbId": "TMDB", "tvdbId": "TVDB", "Id": "Jellyfin ID", "title": "Название",
          "Name": "Название", "year": "Год", "ProductionYear": "Год", "version": "Версия",
          "name": "Название", "status": "Статус", "state": "Состояние", "hash": "Хеш",
          "qualityProfileId": "Профиль", "monitored": "Мониторинг", "hasFile": "Файл доступен",
          "size": "Размер", "байты": "Размер", "dlspeed": "Приём", "upspeed": "Отдача",
          "dl_info_speed": "Приём", "up_info_speed": "Отдача", "num_seeds": "Сиды", "num_leechs": "Пиры",
          "ETA_сек": "Осталось", "процент": "Готово", "CommunityRating": "Оценка", "Genres": "Жанры",
          "OfficialRating": "Возрастной рейтинг", "Type": "Тип", "statusMessages": "Ошибки",
          "seasonNumber": "Сезон", "episodeNumber": "Серия", "airDate": "Выход", "LastPlayedDate": "Последний просмотр",
          "date": "Дата", "eventType": "Событие", "sourceTitle": "Релиз", "movie": "Фильмы", "series": "Сериалы"}


def button(label, data=None, url=None):
    return InlineKeyboardButton(text=str(label)[:70], callback_data=data, url=url)


def keys(rows):
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def menu():
    return keys([[button(label, "m:" + value) for label, value in MENU[idx:idx+2]]
                 for idx in range(0, len(MENU), 2)])


def back():
    return button("‹ Назад", "m:start")


def label(row, index=None):
    if not isinstance(row, dict):
        return str(row)[:90]
    title = next((str(row[k]) for k in ("title", "Name", "name", "название", "sourceTitle", "раздел", "сериал", "DeviceName")
                  if row.get(k)), None)
    if not title:
        title = next((str(v) for v in row.values() if isinstance(v, (str, int))), "Позиция")
    year = row.get("year") or row.get("ProductionYear")
    tag = f" ({year})" if year else ""
    return ((f"{index}. " if index is not None else "") + title + tag)[:90]


def unit(n, suffix=""):
    for unit_ in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if abs(n) < 1024 or unit_ == "ТиБ":
            return f"{n:.1f} {unit_}{suffix}"
        n /= 1024


def disk_size(size):
    if size is None:
        return "—"
    for symbol in ("Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ"):
        if size < 1000 or symbol == "ПБ":
            precision = 1 if symbol in {"ТБ", "ПБ"} or 0 < size < 10 and symbol != "Б" else 0
            amount = f"{size:.{precision}f}".removesuffix(".0")
            return f"{amount} {symbol}"
        size /= 1000


def disk_overview(result):
    blocks = []
    disks = result["disks"]
    for index, disk in enumerate(disks, 1):
        total, free = (disk_size(disk[key]) for key in ("total_bytes", "free_bytes"))
        name = f" · {disk['label']}" if disk.get("label") else ""
        lines = [f"Диск {index}{name}"] if len(disks) > 1 else []
        labels = [f"{c['name']} {disk_size(c['bytes'])}" for c in disk["categories"]]
        blocks.append("\n".join([*lines, f"Свободно - {free} из {total}", *labels]))
    notes = []
    if blocks:
        notes.append("По данным Sonarr и Radarr. Размеры категорий включают импортированные файлы.")
    if "torrent_bytes" in result:
        downloaded = result["torrent_bytes"]
        size = disk_size(downloaded) if downloaded is not None else "данные недоступны"
        blocks.append(f"Загружено по qBittorrent · {size}")
    return "\n\n".join(blocks + notes) or "Данных о дисках медиатеки пока нет."


def release_summary(release, number):
    seeds = release.seeds if release.seeds is not None else "—"
    audio = release.audio or "Озвучка не указана"
    source = f" · поиск через {release.source}" if release.source else ""
    picture = " ".join(filter(None, (release.quality, release.dynamic_range))) or "качество не указано"
    return "\n".join((f"{number}. {release.title[:200]}",
                      f"{picture} · {release.video or 'формат не указан'} · {disk_size(release.size)}",
                      f"{release.indexer} · сиды {seeds}{source}", audio, release.status))


def view_time(value):
    return datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M")


def history_preview(row, index):
    watch = row.get("просмотр", {})
    if not watch.get("LastPlayedDate"):
        return preview(row, index)
    title = row["Name"]
    if row.get("Type") == "Episode" and row.get("SeriesName"):
        parts = [row["SeriesName"]]
        if isinstance(row.get("ParentIndexNumber"), int) and isinstance(row.get("IndexNumber"), int):
            parts.append(f"S{row['ParentIndexNumber']:02d}E{row['IndexNumber']:02d}")
        parts.append(title)
        title = " · ".join(parts)
    state = " · не досмотрено" if watch.get("Played") is False else ""
    return f"{index}. {title[:165]}\n   {view_time(watch['LastPlayedDate'])}{state}"


def render(value, depth=0):
    if depth >= 5:
        return "…"
    if isinstance(value, dict):
        lines = []
        for key, child in value.items():
            if child is None or child == "" or key in {"выбор", "подтверждение", "повторить", "ссылка"}:
                continue
            title = FIELDS.get(key, key.replace("_", " ")).capitalize()
            if key in {"байты", "size", "sizeOnDisk", "freeSpace", "amount_left"} and isinstance(child, int):
                child = unit(child)
            elif key in {"dl_info_speed", "up_info_speed", "dlspeed", "upspeed"} and isinstance(child, int):
                child = unit(child, "/с")
            elif key == "процент":
                child = f"{child}%"
            elif key == "ETA_сек" and isinstance(child, int):
                child = f"{child // 3600} ч {(child // 60) % 60} мин" if child >= 3600 else f"{child // 60} мин {child % 60} с"
            content = render(child, depth + 1)
            sep = "\n" if isinstance(child, (dict, list)) else " · "
            lines.append(f"{title}{sep}{content}")
        return "\n".join(lines) or "Нет данных"
    if isinstance(value, list):
        return "\n".join(f"• {render(item, depth + 1)}" for item in value[:15]) or "Нет записей"
    if isinstance(value, bool):
        return "да" if value else "нет"
    return str(value)[:1000]


def preview(row, index):
    title = label(row, index)
    if not isinstance(row, dict):
        return title
    if row.get("название"):
        info = [row.get("качество"), row.get("индексатор")]
        if isinstance(row.get("байты"), int):
            info.append(unit(row["байты"]))
        if row.get("раздают") is not None:
            info.append(f"сидов {row['раздают']}")
        facts = " · ".join(item for item in info if item)
        audio = row.get("озвучка") or ", ".join(row.get("озвучка_по_названию", []))
        return "\n   ".join(line for line in (title, facts, audio) if line)
    if "процент" in row:
        eta = row.get("ETA_сек")
        left = f", ещё ~{max(1, eta // 60)} мин" if eta else ""
        return title + f"\n   {row['процент']}% · {unit(row.get('dlspeed', 0), '/с')}{left}"
    if row.get("airDate"):
        return title + f" · {row['airDate']}"
    return title
