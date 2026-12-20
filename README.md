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

ClipDock — портативная программа без установщика: все файлы лежат в одной папке, куда вы её положите (в примерах ниже это `C:\Clipdock`).

Что понадобится:
- Python 3.11+ (рекомендуется 3.12+), доступный как `py -3` или `python`;
- `ffmpeg` в `PATH` (проверка: команда `ffmpeg -version` должна работать в терминале);
- Deno вручную ставить не нужно — его скачает `start_clipdock.cmd`.

Установка и первый запуск:
1. Скачайте проект в отдельную папку, например `C:\Clipdock`:
   ```powershell
   git clone https://github.com/User11009955/Clipdock.git C:\Clipdock
   ```
   (можно и просто распаковать архив с проектом в эту папку). Внутри должны оказаться `app.py`, `requirements.txt`, `start_clipdock.cmd` и папки `templates`, `static`.
2. Откройте терминал в этой папке и запустите скрипт:
   ```powershell
   cd C:\Clipdock
   .\start_clipdock.cmd
   ```
   Путь `C:\Clipdock` — пример, подставьте свою папку. Также можно дважды кликнуть по `start_clipdock.cmd` в проводнике или запустить его полным путём из любого места.
3. При первом запуске `start_clipdock.cmd` сам:
   - создаст `venv` рядом со скриптом и установит зависимости из `requirements.txt`;
   - скачает актуальный `deno.exe` в `bin`;
   - обновит `yt-dlp` и `yt-dlp-ejs`, запустит ClipDock и откроет `http://localhost:8899` в Edge.

Что где лежит:
- `venv`, `bin`, `downloads` и `history.json` создаются рядом со скриптом, в папке программы, а не в папке, где открыт терминал (скрипт сам переходит в `%~dp0`);
- готовые файлы по умолчанию сохраняются в `%USERPROFILE%\Downloads\ClipDock` (можно изменить переменной `CLIPDOCK_SAVE_DIR`);
- автообновление yt-dlp при запуске отключается переменной `CLIPDOCK_NO_UPDATE=1`.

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
