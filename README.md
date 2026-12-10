# Запись звонков

Бот записывает встречи в Яндекс Телемосте и присылает расшифровку в Telegram.

## Подключение

1. Создайте бота через @BotFather.
2. Скопируйте .env.example в .env и укажите CALLREC_TELEGRAM_TOKEN.
3. Запустите Запустить-Docker.bat.

В .env также настраиваются число одновременных встреч и папка резервных копий.

## Как работает

Windows запускает Ubuntu в WSL2. Docker Compose поднимает Telegram-бота и обработчики встреч. Они получают звук из WebRTC, записывают его и распознают локально с помощью Whisper. Очередь заданий хранится в SQLite, записи и расшифровки — в Docker-томах. Playwright и JavaScript считывают подпись активного говорящего на странице Телемоста и связывают её с таймкодами распознанных слов.

## Технологии

Windows · WSL2 · Ubuntu · Docker Compose · Python · Playwright · Chromium · JavaScript · WebRTC · MediaRecorder · WebM/Opus · faster-whisper · CTranslate2 · PyAV · CUDA/cuBLAS · Telegram Bot API · SQLite
