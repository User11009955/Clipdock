# ClipDock

Локальный загрузчик видео и аудио с веб-интерфейсом. Сервер на Flask, скачивание через yt-dlp и ffmpeg. Поддерживаются YouTube, Twitch и другие сайты из списка yt-dlp.

После запуска интерфейс открывается в Edge по адресу `http://localhost:8899`.

## Что умеет

- Видео в MP4, выбор разрешения на карточке (до 2160p, если доступно).
- Аудио в MP3 или M4A/Opus. M4A сохраняет исходный поток без перекодирования.
- Субтитры: ручные и автоматические, выбор языка на карточке. Форматы SRT, VTT, ASS, TXT и встраивание в MP4.
- Несколько ссылок за раз и плейлисты YouTube.
- Обрезка по времени Start/End (чип Trim).
- SponsorBlock для YouTube, теги и обложка для MP3/M4A.
- Очередь загрузок (4 задачи одновременно), прогресс, скорость, ETA и отмена.
- Автоматический повтор при временных ошибках 403, 429 и 5xx.
- Сохранение готовых файлов в `Downloads\ClipDock` и кнопка Open in Explorer.
- История загрузок в `history.json` и очистка старых файлов из `downloads`.
- Работа без cookies. Если YouTube просит вход, подключаются `cookies.txt` или cookies браузера.

## Запуск на Windows

Нужны Python 3.11+ (рекомендуется 3.12+) и ffmpeg в PATH. Для YouTube нужен Deno, но ставить его вручную не обязательно: `start_clipdock.cmd` сам скачает актуальный `deno.exe` в папку `bin`, если его там ещё нет.

```powershell
cd C:\Clipdock
.\start_clipdock.cmd
```

Где `C:\Clipdock` — папка с ClipDock (пример пути). При первом запуске `start_clipdock.cmd` сам создаст `venv`, установит зависимости из `requirements.txt` и скачает Deno. Перед каждым запуском он также обновляет yt-dlp и yt-dlp-ejs; автообновление можно отключить переменной `CLIPDOCK_NO_UPDATE=1`. Скрипт работает в собственной папке (`%~dp0`), поэтому `venv`, `bin` и `downloads` всегда создаются рядом с ним, а не в папке, где открыт терминал.

## Docker

```bash
docker compose up -d --build
```

Сервер будет доступен на `http://localhost:8899`.

## Переменные окружения

| Переменная | По умолчанию | Описание |
|---|---|---|
| `CLIPDOCK_SAVE_DIR` | пусто | Папка для готовых файлов. Пустое значение отдаёт файл через браузер. |
| `CLIPDOCK_COOKIE_MODE` | `fallback` | `fallback`: сначала без cookies, потом с ними. `off`: никогда. `always`: сначала с cookies. |
| `CLIPDOCK_COOKIES_FILE` | `cookies.txt` | Путь к файлу cookies в формате Netscape. |
| `CLIPDOCK_COOKIES_BROWSER` | авто | Браузер для чтения cookies: `brave`, `edge`, `chrome`, `chromium`, `firefox`. |
| `CLIPDOCK_YOUTUBE_CLIENTS` | пусто | Список player_client для yt-dlp, например `visionos,ios_producer`. |
| `CLIPDOCK_PROXY` | пусто | Прокси для запросов yt-dlp. |
| `CLIPDOCK_CONCURRENT_FRAGMENTS` | `8` | Число параллельных фрагментов при скачивании. |
| `CLIPDOCK_HTTP_CHUNK_SIZE` | `10M` | Размер HTTP-чанка. |
| `CLIPDOCK_DOWNLOAD_TIMEOUT` | `86400` | Таймаут одной загрузки в секундах. |
| `CLIPDOCK_DOWNLOAD_RETRIES` | `2` | Повторы при временных ошибках скачивания. |
| `CLIPDOCK_MAX_WORKERS` | `4` | Сколько загрузок идёт одновременно. |
| `CLIPDOCK_INFO_CACHE_TTL` | `300` | Время жизни кэша информации о видео в секундах. |
| `CLIPDOCK_CLEANUP_MAX_AGE` | `3600` | Через сколько секунд удалять старые файлы из `downloads`. |
| `CLIPDOCK_CLEANUP_INTERVAL` | `600` | Интервал фоновой очистки в секундах. |

## Структура

- `app.py`: сервер, очередь загрузок, работа с yt-dlp, история и очистка.
- `templates/index.html`: веб-интерфейс.
- `static/favicon.svg`: иконка.
- `start_clipdock.cmd`: запуск на Windows.
- `clipdock.sh`: запуск на Linux и macOS.
- `Dockerfile`, `docker-compose.yml`, `docker-entrypoint.sh`: запуск в Docker.
- `venv`, `bin`, `downloads`, `history.json`, `cookies.txt`: локальные файлы, в репозиторий не входят.

## Ограничения

- Видео с возрастным ограничением, приватные и платные ролики без аккаунта не скачиваются.
- YouTube периодически меняет API. Лаунчер обновляет yt-dlp при запуске.
- Скачивать стоит только тот контент, который разрешено сохранять для личного использования.

## Лицензия

MIT. Подробности в файле `LICENSE`.
