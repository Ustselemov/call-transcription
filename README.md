<div align="center">

# CALLREC Assistant

Записывает встречи в Яндекс Телемосте и присылает расшифровку в Telegram.

</div>

## Подключить своего Telegram-бота

1. В Telegram откройте **@BotFather** и выполните `/newbot`. Задайте отображаемое имя и уникальный username, который заканчивается на `bot`.
   Для переименования используйте `/setname` и `/setusername`.
2. Скопируйте `.env.example` в `.env` и вставьте токен от BotFather в `CALLREC_TELEGRAM_TOKEN`.
3. Запустите `Запустить-Docker.bat`.
4. Отправьте боту ссылку на встречу в Телемосте. В группе добавьте бота и вызовите его ссылкой.

Имя и username меняются через BotFather. Токен хранится только в локальном `.env`, который исключён из Git.

## Настройки

Все пользовательские параметры находятся в `.env`:

- `CALLREC_TELEGRAM_TOKEN` — обязательный токен своего бота.
- `CALLREC_MEETING_WORKERS` — число одновременно обрабатываемых встреч; пустое значение использует стандартную конфигурацию.
- `CALLREC_BACKUPS_DIR` — необязательная локальная копия аудиозаписей.

Для групп отправляйте ссылку командой `/join@username_бота https://telemost.yandex.ru/j/номер`.
Участников встречи нужно заранее уведомить о записи.

## Как устроен сервис

Windows запускает Ubuntu в WSL2, затем Docker Compose поднимает Telegram-бота и обработчики встреч. Встречи распределяются через общую очередь. Обработчики захватывают входящий звук из WebRTC и распознают его локальной моделью Whisper. Очередь хранится в SQLite, записи и результаты — в постоянных Docker-томах.

Подписи активного говорящего считываются со страницы Телемоста через Playwright и JavaScript и сопоставляются с таймкодами распознанных слов.

**Стек:** Python · WSL2 · Ubuntu · Docker Compose · Playwright · Chromium · JavaScript · WebRTC · MediaRecorder · WebM/Opus · faster-whisper · CTranslate2 · PyAV · CUDA/cuBLAS · Telegram Bot API · SQLite.
