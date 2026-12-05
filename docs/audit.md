# Аудит совместимости

На сервере обнаружены Docker и Compose 5.8.1. Sonarr, Radarr, Prowlarr, qBittorrent и Jellyfin подключены к `shared-network`. Home Assistant использует сеть хоста. Whisper работает в `ai_speech_default`, TCP 10300 опубликован на хосте.

| Сервис | Точка подключения | Монтирования внутри существующих контейнеров |
|---|---|---|
| Sonarr | `http://sonarr:8989/sonarr` | `/tv`, `/downloads` |
| Radarr | `http://radarr:7878/radarr` | `/movies`, `/downloads` |
| Prowlarr | `http://prowlarr:9696/prowlarr` | `/downloads` |
| Jellyfin | `http://jellyfin:8096` | `/media` |
| qBittorrent | `http://qbittorrent:8080` | `/downloads` |
| Whisper | `host.docker.internal:10300` | `/data` |

## qBittorrent

На сервере установлен qBittorrent **5.3.1**.

Клиент Python сохраняет cookies штатным cookie jar, на 401/403 обновляет сессию под блокировкой и использует маршруты `stop/start` для qBittorrent 5. Проверяется только имя cookie. [qBittorrent WebUI API](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-(qBittorrent-5.0)).

## Источники интеграций

- API Servarr и обработчики запросов. [Sonarr](https://sonarr.tv/docs/api/), [Radarr](https://radarr.video/docs/api/), [Prowlarr](https://prowlarr.com/docs/api/), [Prowlarr SearchController](https://github.com/Prowlarr/Prowlarr/blob/develop/src/Prowlarr.Api.V1/Search/SearchController.cs).
- Методы Jellyfin и отдельные пользовательские запросы. [Jellyfin API Controllers](https://github.com/jellyfin/jellyfin/tree/master/Jellyfin.Api/Controllers).
- Модель `deepseek-flash`, вызовы функций и режим thinking. [DeepSeek Tool Calls](https://api-docs.deepseek.com/guides/tool_calls/), [Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode/).
- Форматы событий аудио. [Wyoming protocol](https://github.com/OHF-Voice/wyoming).

## Проверка установленного приложения

- Sonarr 4.0.20.3014: статус, календарь и поиск. Radarr 7.0.3.10918: статус, поиск «Интерстеллар» и очередь. Prowlarr 3.1.0.5799: статус и список индексаторов.
- Jellyfin 12.4.0: авторизация текущим ключом в заголовке `Authorization: MediaBrowser`, поиск, недавние добавления, персональные маршруты Resume и NextUp. Устаревший `X-Emby-Token` на этом экземпляре возвращает 401.
- qBittorrent 5.3.1 / Web API 2.16.2: HTTP 204, имя cookie `QBT_SID_8080`, чтение списка и статистики.
- DeepSeek `deepseek-flash`: ответ с вызовом функции и русский диалог с искусственными значениями. Рабочие данные медиасервера проверялись отдельно, локально.
- Wyoming Silero и Whisper распознали контрольную фразу «Сколько свободного места на диске?» после синтеза, конвертации OGG/Opus → PCM и передачи по Wyoming.
- Оба Compose-файла прошли проверку. Контейнер прошёл healthcheck после пересоздания. Home Assistant получил ответ от `127.0.0.1:8077/health`. Синтаксис отдельного YAML-пакета проверен в контейнере Home Assistant.
- 21 автоматический тест прошли на хосте и в Python 3.13 внутри Docker. Создана локальная резервная копия SQLite с проверкой целостности.
- При отключённом Telegram разовое измерение показало около 113 МиБ RAM и 0,18% CPU. Telegram ожидает токен и разрешённые ID.
