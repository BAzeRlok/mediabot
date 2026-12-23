# MediaBot

MediaBot — Telegram-бот для домашнего медиасервера. Ищет фильмы, сериалы и раздачи, показывает постеры и помогает управлять загрузками. Подключается к Sonarr, Radarr, Prowlarr, Jellyfin и qBittorrent через их API.

- **Поиск.** По названию, году, актёру или описанию сюжета. Например, «Поищи новые фильмы с Рэдклиффом» или «Посоветуй сериал про космос». Для свежих работ актёра бот использует фильмографию Wikidata и сверяет подборку с каталогами. Без указанного периода поиск свежих работ охватывает текущий и два предыдущих календарных года.
- **Ассистент.** Понимает свободные формулировки и отвечает на общие вопросы, если подключён ИИ-провайдер.
- **Загрузки.** Бот показывает качество, формат, сведения о русской озвучке и папку импорта. Можно выбрать раздачу вручную или подобрать недостающие сезоны и подтвердить их одним действием.
- **Медиатека.** Наличие фильма, скачанные серии и сезоны, последние просмотры Jellyfin, свободное место и размеры импортированных файлов.
- **Новинки.** Фильмы и сериалы за последние 90 дней с постером, рейтингом, страной и описанием, если данные доступны. «Искать ещё» расширяет период. Из карточки можно открыть подробности, найти трейлер или добавить позицию в Sonarr либо Radarr.

[Установка](#установка) · [Параметры контейнера](#параметры-контейнера) · [Провайдеры ИИ](#провайдеры-ии) · [Голос](#голос)

## Установка

Готовый образ для Linux `amd64` — `bazerlok/mediabot:latest`. Для закрепления версии укажите `bazerlok/mediabot:1.3.5` в поле `image`. [Теги на Docker Hub](https://hub.docker.com/r/bazerlok/mediabot/tags)

### Docker Compose

Скачайте шаблон и заполните блок `environment`. Для запуска нужны токен Telegram-бота и список разрешённых Telegram ID. Подключите только те сервисы, которыми пользуетесь. [Шаблон compose.hub.yaml](compose.hub.yaml)

```bash
mkdir -p mediabot
cd mediabot
curl -fsSL https://raw.githubusercontent.com/BAzeRlok/mediabot/main/compose.hub.yaml -o compose.yaml
chmod 600 compose.yaml
```

В шаблоне с `network_mode: host` используйте `127.0.0.1` и опубликованные порты, если сервисы работают на том же Linux-хосте. Для другого сервера укажите его IP или DNS-имя. Адрес включает путь, если у сервиса настроен URL Base.

```yaml
SONARR_URL: "http://127.0.0.1:8989/sonarr"
SONARR_API_KEY: ""

RADARR_URL: "http://127.0.0.1:7878/radarr"
RADARR_API_KEY: ""
```

В общей Docker bridge-сети можно использовать имена контейнеров, например `http://sonarr:8989/sonarr` и `http://radarr:7878/radarr`. Если URL Base пуст, адрес заканчивается на номере порта.

```bash
docker compose pull
docker compose up -d --wait
docker compose logs -f --tail=100 mediabot
```

Том `mediabot-data` хранит настройки, историю, состояние загрузок и журнал. При обновлении используйте тот же том или bind-mount на `/data`. Повторите `docker compose pull` и `docker compose up -d --wait`, чтобы скачать и запустить актуальный образ. Telegram работает через Long Polling. Для одного токена запускайте один экземпляр бота и отключите webhook, если он настроен.

### Portainer

1. Откройте **Stacks → Add stack**, задайте имя `mediabot` и вставьте шаблон в **Web editor**. [compose.hub.yaml](compose.hub.yaml)
2. Заполните `environment` и нажмите **Deploy the stack**. В списке контейнеров проверьте состояние `healthy`.
3. Для обновления откройте **Update the stack** и включите повторное скачивание образа. Сохраните подключение к прежнему тому с данными.

## Параметры контейнера

Переменные задаются в `environment` файла Compose. После изменения пересоздайте контейнер. В таблицах `""` означает пустое значение. URL сервисов начинаются с `http://` или `https://` и могут включать базовый путь. Пустой URL отключает соответствующую интеграцию.

### Telegram и общие параметры

| Переменная | По умолчанию | Что указать |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | `""` | Токен бота от BotFather. Обязателен. |
| `TELEGRAM_ALLOWED_USERS` | `""` | Положительные числовые Telegram ID через запятую или пробел. Нужен хотя бы один ID. |
| `TELEGRAM_ADMIN_USERS` | `""` | ID пользователей с правом управлять загрузками и подтверждать действия. Каждый из них должен входить в список разрешённых. |
| `TZ` | `Europe/Moscow` | Часовой пояс IANA, например `Europe/Moscow` или `UTC`. Используется для дат просмотров, уведомлений и журнала. |
| `DATA_DIR` | `/data` | Записываемый каталог внутри контейнера. При смене пути подключите постоянный том к новому каталогу. Контейнер работает от UID/GID `1000:1000`. |
| `CONFIRMATION_SECONDS` | `300` | Время на подтверждение, в секундах. Значения ограничиваются диапазоном 30–900. |
| `POLL_SECONDS` | `90` | Интервал фонового опроса, в секундах. Минимум 30. Часть проверок выполняется реже. |
| `LOW_DISK_GIB` | `25` | Порог свободного места для уведомления, целое число в ГиБ. Минимум 1. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` или `CRITICAL`. Нераспознанное значение даёт `INFO`. |

### Sonarr, Radarr, Prowlarr, Jellyfin и qBittorrent

| Переменная | По умолчанию | Что указать |
|---|---|---|
| `SONARR_URL` | `""` | Базовый URL Sonarr. Нужен для сериалов, эпизодов и мониторинга сезонов. |
| `SONARR_API_KEY` | `""` | API-ключ Sonarr. |
| `RADARR_URL` | `""` | Базовый URL Radarr. Нужен для фильмов, профилей и корневых папок. |
| `RADARR_API_KEY` | `""` | API-ключ Radarr. |
| `PROWLARR_URL` | `""` | Базовый URL Prowlarr. Нужен для поиска по индексаторам. |
| `PROWLARR_API_KEY` | `""` | API-ключ Prowlarr. |
| `JELLYFIN_URL` | `""` | Внутренний URL Jellyfin для запросов из контейнера. |
| `JELLYFIN_API_KEY` | `""` | API-ключ Jellyfin. |
| `JELLYFIN_PUBLIC_URL` | `""` | Адрес Jellyfin для ссылок в Telegram. При пустом значении ссылки на карточки скрыты. |
| `JELLYFIN_USERS_JSON` | `{}` | Необязательное соответствие Telegram ID и Jellyfin User ID в виде JSON-объекта. Для обычной настройки выберите пользователя в **Настройки → Медиа → Профиль Jellyfin**. Без явного выбора используется первый активный профиль Jellyfin. |
| `QB_URL` | `""` | Базовый URL Web UI qBittorrent, например `http://127.0.0.1:8080`. |
| `QB_USERNAME` | `""` | Имя пользователя Web UI qBittorrent. |
| `QB_PASSWORD` | `""` | Пароль пользователя Web UI qBittorrent. |
| `QB_ALLOW_UPLOAD` | `true` | Разрешение на прямую отправку файлов `.torrent` и magnet. Принимает `true`, `false`, `1` или `0`. Личный выбор администратора в **Настройки → Медиа → Торренты** имеет приоритет. |

### ИИ-ассистент

| Переменная | По умолчанию | Что указать |
|---|---|---|
| `AI_PROVIDER` | `deepseek` | Профиль из [таблицы провайдеров](#провайдеры-ии). Пустое значение выбирает DeepSeek. |
| `MODEL` | По профилю | ID модели у выбранного провайдера. `""` подставляет модель из таблицы, если она задана для профиля. |
| `OPENAI_BASE_URL` | По профилю | Базовый URL совместимого API без конечного пути `/chat/completions`. Укажите свой URL для прокси или локального сервера. `""` использует адрес из таблицы. |
| `OPENAI_API_KEY` | `""` | API-ключ выбранного провайдера. Для облачных профилей укажите ключ. Локальный или совместимый сервер без авторизации может работать с пустым значением. |
| `AI_PROMPT_FILE` | `""` | Путь внутри контейнера к доступному текстовому файлу с дополнительным промптом. Бот читает первые 3000 символов. Личный промпт в **Настройки → Ассистент** имеет приоритет. |

### Голосовые параметры

| Переменная | По умолчанию | Что указать |
|---|---|---|
| `LANGUAGE` | `ru` | Язык распознавания голосовых сообщений по умолчанию. Поддерживаются `ru` и `en`. Личный выбор доступен в **Настройки → Голосовые сообщения → Язык распознавания**. |
| `WYOMING_STT_HOST` | `""` | Адрес распознавания в формате `хост:порт`, например `127.0.0.1:10300`. Для хоста без порта используется `10300`. Пустое поле отключает локальное распознавание. |
| `WYOMING_TTS_HOST` | `""` | Адрес синтеза в формате `хост:порт`, например `127.0.0.1:10202`. Для хоста без порта используется `10200`. Пустое поле отключает локальный синтез. |
| `WYOMING_TTS_VOICE` | `""` | ID голоса, установленного на сервере Wyoming, например `aidar`. При пустом значении используется голос сервера. Личный выбор в Telegram имеет приоритет. |
| `STT_API_PROVIDER` | `""` | Внешнее распознавание. `deepseek`, `google` или пусто для Wyoming. |
| `TTS_API_PROVIDER` | `""` | Внешний синтез. `deepseek`, `google` или пусто для Wyoming. |
| `DEEPSEEK_AUDIO_API_KEY` | `""` | Ключ DeepSeek для речи. Пустое поле использует `OPENAI_API_KEY`, если ИИ-ассистент подключён к DeepSeek напрямую. |
| `DEEPSEEK_TTS_VOICE` | `stella` | `stella` или `tide`. Пустое поле выбирает `stella`. Личный выбор в Telegram имеет приоритет. |
| `GOOGLE_CLOUD_PROJECT` | `""` | ID проекта Google Cloud. При пустом поле используется проект из Application Default Credentials, если он доступен. |
| `GOOGLE_APPLICATION_CREDENTIALS` | Не задана | Путь внутри контейнера к файлу учётных данных Google ADC. Подключите файл отдельным томом в режиме чтения. Без переменной Google ищет ADC в окружении. |
| `GOOGLE_TTS_VOICE` | `""` | ID голоса для выбранного языка, например `ru-RU-Chirp3-HD-Aoede`. Пустое поле использует голос Google по умолчанию. Личный выбор в Telegram имеет приоритет. |

### Настройки Docker Compose

| Поле | В шаблоне Docker Hub | Что можно задать |
|---|---|---|
| `image` | `bazerlok/mediabot:latest` | Номерной тег для закрепления версии. |
| `container_name` | `mediabot` | Имя контейнера. |
| `restart` | `unless-stopped` | Политику перезапуска Docker. |
| `network_mode` | `host` | Для общей bridge-сети используйте `networks` с именем вашей сети вместо режима `host`. |
| `volumes` | `mediabot-data:/data` | Именованный том или каталог на Docker-хосте. При Google ADC можно добавить отдельный bind-mount для файла учётных данных. |
| `read_only`, `tmpfs`, `cap_drop`, `security_opt`, `stop_grace_period`, `logging`, `init` | Значения Docker | При необходимости задайте их в Compose. Образ запускается через Tini и содержит проверку здоровья. При `read_only` оставьте записываемый `/tmp`. |

[Справочник Docker Compose](https://docs.docker.com/reference/compose-file/services/)

## Провайдеры ИИ

`AI_PROVIDER` выбирает базовый адрес API и настройку модели по умолчанию. `OPENAI_API_KEY` содержит ключ именно выбранного провайдера. Для DeepSeek можно явно указать следующую конфигурацию.

```yaml
AI_PROVIDER: "deepseek"
MODEL: "deepseek-flash"
OPENAI_API_KEY: "ключ"
OPENAI_BASE_URL: ""
```

Для DeepSeek достаточно указать ключ. При пустых `MODEL` и `OPENAI_BASE_URL` MediaBot подставит `deepseek-flash` и `https://api.deepseek.com`. С пустым ключом облачный ассистент выключен. Для собственного шлюза задайте `AI_PROVIDER: "compatible"`, адрес и модель.

| `AI_PROVIDER` | Базовый URL | Модель при `MODEL: ""` |
|---|---|---|
| `deepseek` | `https://api.deepseek.com` | `deepseek-flash`. Можно указать `deepseek-v4-pro`. [DeepSeek](https://api-docs.deepseek.com/api/create-chat-completion/) |
| `openai` | `https://api.openai.com/v1` | `gpt-4.1-mini`. [OpenAI](https://developers.openai.com/api/docs/models/gpt-4.1-mini) |
| `openrouter` | `https://openrouter.ai/api/v1` | `openrouter/auto`. Для закрепления модели укажите её ID из каталога OpenRouter. [OpenRouter](https://openrouter.ai/docs/guides/routing/routers/auto-router) |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-4-hydrogen`. Используйте ключ из Google AI Studio. [Gemini](https://ai.google.dev/gemini-api/docs/openai) |
| `anthropic` | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`. Используйте Developer API key Claude Console для слоя совместимости. [Anthropic](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk) |
| `xai` | `https://api.x.ai/v1` | `grok-4.7`. [xAI](https://grok.com/product/api) |
| `groq` | `https://api.groq.com/openai/v1` | `llama-3.1-8b-instant`. [Groq](https://console.groq.com/docs/tool-use/overview) |
| `mistral` | `https://api.mistral.ai/v1` | `mistral-small-latest`. [Mistral](https://docs.mistral.ai/inference/conversations/function-calling) |
| `together` | `https://api.together.ai/v1` | `Qwen/Qwen3.5-9B`. [Together AI](https://docs.together.ai/docs/inference/function-calling/single-call) |
| `fireworks` | `https://api.fireworks.ai/inference/v1` | `accounts/fireworks/models/kimi-k2-instruct-0905`. [Fireworks AI](https://docs.fireworks.ai/guides/function-calling) |
| `ollama` | `http://ollama:11434/v1` | Укажите установленную модель. В режиме host для сервиса на том же хосте задайте `OPENAI_BASE_URL: "http://127.0.0.1:11434/v1"`. [Ollama](https://docs.ollama.com/api/openai-compatibility) |
| `lmstudio` | `http://127.0.0.1:1234/v1` | Укажите модель, доступную в LM Studio. [LM Studio](https://lmstudio.ai/docs/developer/openai-compat/tools) |
| `vllm` | `http://127.0.0.1:8000/v1` | Укажите имя модели, обслуживаемой vLLM, и включите вызовы инструментов. [vLLM](https://docs.vllm.ai/en/latest/features/tool_calling/) |
| `compatible` | Укажите `OPENAI_BASE_URL` | Укажите ID модели для любого шлюза с OpenAI-совместимым Chat Completions API. |

Строка AI в **Состоянии сервисов** показывает провайдера, модель и результат проверки API без генерации ответа. Для работы с медиатекой модель должна поддерживать вызов функций (`tools`). Проверьте соединение и вызов функции командой `docker compose exec mediabot python -m mediabot --probe --ai`.

## Использование в Telegram

### Поиск и загрузки

- Напишите «Найди Бэтмана с Кристианом Бейлом», «Сколько сезонов X-Files скачано?» или «Скачай Конёк-Горбунок 1947». Выбранный сериал сохраняется для следующих сообщений в диалоге.
- Для сериала можно указать несколько сезонов, например «10 и 11 сезон». Кнопка «Автоподбор всех сезонов» предлагает раздачи для сезонов без файлов и частично скачанных сезонов. Для полного сезона доступна кнопка «Скачать заново».
- «Релизы» открывает детали поиска и ручной выбор. Сортировка учитывает качество, озвучку и наличие сидов. Подходящую раздачу без сидов можно выбрать вручную. В Telegram администратор управляет дополнительным подтверждением ручного выбора в **Настройки → Медиа → Подтверждения**.
- «Включи мониторинг всех сезонов» предлагает изменить мониторинг текущего сериала в Sonarr. `/reset` очищает контекст, `/cancel` отменяет ожидающие подтверждения.
- В **Настройки → Медиа → Озвучки релизов** можно задать порядок предпочтений, например `RHS, ТВ-3, TVShows`. Если первой озвучки нет, MediaBot проверит остальные по порядку.
- В **Настройки → Медиа → Качество и размер** и **Настройки → Медиа → Озвучки релизов** можно выбрать значения кнопками или ввести список вручную. Для «Оригинала» бот ищет явное указание оригинальной дорожки. Лимит размера серии применяется к пакету сезона по среднему размеру эпизода из известного числа серий. Предпочтительные и исключённые релиз-группы находятся в **Качество и размер → Дополнительно**.

### Прямое добавление в qBittorrent

Администратор может прислать файл `.torrent` до 1 МБ или magnet до 3500 символов. Выберите существующую категорию qBittorrent и подтвердите отправку. Бот принимает публичные адреса трекеров, а для magnet без трекера поиск пиров зависит от DHT и настроек клиента. [API qBittorrent](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-(qBittorrent-5.0)#add-new-torrent)

Для автоматического импорта настройте одинаковую категорию клиента qBittorrent в Prowlarr и соответствующем Sonarr или Radarr. Регистр имеет значение. Для каждой категории используйте один включённый клиент в Prowlarr без переопределений категории. MediaBot сам выбирает единственное совпадение. Если совпадений несколько, администратор задаёт нужное в **Настройки → Медиа → Торренты → Импорт сериалов** или **Импорт фильмов**. В Sonarr и Radarr включите обработку завершённых загрузок.

### Медиатека и состояние сервера

| Команда или меню | Что показывает |
|---|---|
| **Медиатека → Последние просмотры** | Фильмы и эпизоды из личной истории Jellyfin с датой и временем. Профиль выбирается в настройках. |
| `/movies`, `/tv`, `/missing` | Коллекции, очереди, ошибки, историю, профили качества и отсутствующие позиции. |
| `/downloads`, `/speed`, `/status` | Загрузки, скорость и доступность сервисов. |
| `/disk`, `/files`, `/organize` | Сводку дисков, крупнейшие импортированные файлы и ожидающий импорт. Объём загрузок qBittorrent может включать уже импортированные файлы. |
| `/recent`, `/recommend`, `/calendar` | Новое в Jellyfin, рекомендации и календарь. |
| `/settings` | Качество, озвучки, уведомления, подтверждения и голос. |

Категории, часы сводок и тихие часы находятся в одном разделе **Настройки → Уведомления**. При временной сетевой ошибке уведомление остаётся в очереди и отправляется повторно. Если Telegram успел принять запрос до обрыва связи, повтор может создать дубликат.

Сводка дисков использует API Sonarr и Radarr. Бот объединяет пути с одинаковым объёмом после совпадения трёх разных значений свободного места. Замеры выполняются при открытии сводки и при фоновой проверке. Пока данных мало, пути отображаются отдельно. Найденные группы сохраняются в SQLite. При небольшом или кратком расхождении группа сохраняется, а сводка показывает меньшее значение свободного места. При разных объёмах или после трёх разнесённых по времени замеров с существенным расхождением пути снова отображаются отдельно.

## Голос

MediaBot принимает голосовые сообщения OGG/Opus до 90 секунд и 3 МиБ. Для локального распознавания и синтеза укажите адрес Wyoming в формате `IP:порт`. Для IPv6 с портом используйте форму `[::1]:10200`. Для внешних API можно выбрать разные провайдеры для STT и TTS.

Когда настроены внешний API и Wyoming, бот сначала обращается к внешнему API. В **Настройки → Голосовые сообщения** можно отдельно изменить приоритет распознавания и синтеза, выбрать голос и включить голосовые ответы. При сбое бот пробует второй источник. Язык распознавания выбирается в одноимённом подменю, интерфейс MediaBot русскоязычный. Внешнему STT передаётся аудио, внешнему TTS — текст ответа.

- **DeepSeek.** Распознаёт русский и английский. Для русского синтеза подключите Google или Wyoming. [Распознавание](https://api-docs.deepseek.com/guides/asr/) · [Синтез](https://api-docs.deepseek.com/guides/tts/)
- **Google Cloud.** Включите Speech-to-Text V2 и Cloud Text-to-Speech в своём проекте в зависимости от выбранных функций. Настройте ADC. Для файла учётных данных в Compose есть пример подключения в режиме чтения. [Google ADC](https://docs.cloud.google.com/docs/authentication/application-default-credentials) · [Список голосов](https://docs.cloud.google.com/text-to-speech/docs/list-voices-and-types)

## Журнал и диагностика

Журнал доступен через Docker и в `/data/logs/mediabot.log`. Файл ротируется по 5 МиБ, сохраняются три предыдущих файла. При старте журнал показывает версию MediaBot и состояние Telegram, медиасервисов, AI и подключённых голосовых API. Изменения доступности тоже записываются. Уровень `DEBUG` показывает HTTP-коды и попытки подключения.

```bash
docker compose ps
docker compose logs --tail=100 mediabot
docker compose exec mediabot tail -n 100 /data/logs/mediabot.log
docker compose exec mediabot python -m mediabot --probe
```

## Сборка из исходников

```bash
git clone https://github.com/BAzeRlok/mediabot.git
cd mediabot
install -m 600 .env.example .env
install -d -m 700 data
sudo chown 1000:1000 data
docker network inspect shared-network >/dev/null 2>&1 || docker network create shared-network
```

Заполните `.env` и подключите сервисы к общей Docker-сети. Затем запустите `docker compose up -d --build --wait`. Для локального Portainer можно использовать свой собранный образ `mediabot:local`. [Шаблон .env](.env.example) · [Шаблон Portainer](compose.portainer.yaml)

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `MEDIABOT_NETWORK` | `shared-network` | Имя существующей внешней Docker-сети для локальных шаблонов. |
| `MEDIABOT_BUILD_CONTEXT` | `.` | Путь к исходникам для локальной сборки. |
| `MEDIABOT_DATA_DIR` | Требуется для локального Portainer | Абсолютный путь к каталогу данных на Docker-хосте. |
| `MEDIABOT_INSTALL_DIR` | Каталог репозитория | Путь к отдельному каталогу развёртывания для скриптов установки, обновления, диагностики и резервного копирования. |
| `MEDIABOT_VERSION` | `dev` | Аргумент сборки для версии в метаданных Docker-образа. |

Для отдельного каталога развёртывания задайте `MEDIABOT_INSTALL_DIR=/path/to/runtime/mediabot` при запуске `./scripts/install.sh` и `./scripts/update.sh`. `./scripts/backup.sh` создаёт резервную копию SQLite. Для восстановления остановите контейнер, сохраните текущий каталог данных, положите копию как `bot.sqlite3` в каталог данных с владельцем UID 1000 и запустите контейнер.

### Тесты

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -q
```

Для голосовых тестов нужен FFmpeg. Сетевые тесты используют локальные имитаторы и HTTP-моки.

### Публикация образа

Номерной тег и `latest` назначаются одной сборке.

```bash
version=1.3.5
docker build --build-arg MEDIABOT_VERSION="$version" -t "bazerlok/mediabot:$version" -t bazerlok/mediabot:latest .
docker push "bazerlok/mediabot:$version"
docker push bazerlok/mediabot:latest
```
