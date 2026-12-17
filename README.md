# mailru-aj-export

Инструмент на Python 3 (без сторонних зависимостей) для переноса писем из почты **VK WorkSpace (`biz.mail.ru`)** и **Mail.ru** на любой хостинг (Beget, Timeweb, Reg.ru, SprintHost, собственный VPS) **в обход закрытого IMAP** на бесплатном тарифе.

> **Полная пошаговая инструкция с разбором тарифов, многопоточным переносом, настройкой MX / SPF / DKIM / DMARC и сверкой:**
> [Бесплатный тариф VK WorkSpace (biz.mail.ru) перестаёт действовать: как перенести почту и все письма на хостинг без IMAP](https://wp.org.ru/administrirovanie/perenos-pochty-vk-workspace-mail-ru-na-hosting-bez-imap/)

---

## Зачем это нужно

На бесплатном (архивном) тарифе «С рекламой» в VK WorkSpace доступ по протоколам IMAP/POP3 закрыт, а создать пароль приложения нельзя — поэтому `imapsync`, Thunderbird и встроенные сборщики почты хостингов не работают.

При этом официальное мобильное приложение Mail.ru продолжает работать через мобильный HTTPS API (`aj-https.mail.ru`). Скрипт использует этот интерфейс в режиме **только чтения** (`mark_read=false`), собирает корректные `.eml` с сохранением папок, оригинальных дат, флагов и вложений (до 70 МБ) и загружает их на ваш хостинг через стандартный `IMAP APPEND`.

## Состав репозитория

- `mailru_aj_export.py` — основной скрипт (`probe` — разведка папок, `dump` — локальный бэкап в `.eml`, `sync` — прямой перенос на целевой IMAP-сервер с поддержкой `--resume` и многопоточности через `--start-offset` / `--max-offset`).
- `verify.py` — сверка количества писем по каждой папке между источником (мобильный API Mail.ru) и целевым сервером (IMAP).
- `dedupe.py` — поиск и удаление дублей писем на целевом IMAP-сервере по заголовку `Message-ID` (по умолчанию только отчёт; удаление только с флагом `--apply`).

## Требования

- Python 3.8+ (только стандартная библиотека, `pip install` не нужен).
- Временно отключённая 2FA на переносимом ящике (нужен вход по обычному логину и паролю).

## Быстрый старт

### 1. Разведка ящика (`probe`)

Ничего не переносит и не меняет — показывает список папок и количество писем:

```bash
MAILRU_PASSWORD='ПАРОЛЬ_ОТ_MAILRU' \
  python3 mailru_aj_export.py probe --login zakaz@example.ru
```

В Windows (PowerShell):

```powershell
$env:PYTHONIOENCODING = "utf-8"
$env:MAILRU_PASSWORD  = "ПАРОЛЬ_ОТ_MAILRU"
python mailru_aj_export.py probe --login zakaz@example.ru
```

### 2. Перенос на хостинг (`sync`)

```bash
MAILRU_PASSWORD='ПАРОЛЬ_ОТ_MAILRU' IMAP_PASSWORD='ПАРОЛЬ_ОТ_ХОСТИНГА' \
  python3 mailru_aj_export.py sync \
    --login zakaz@example.ru \
    --imap-host imap.beget.com \
    --imap-user zakaz@example.ru \
    --delay 0.4 \
    --resume state-zakaz.json
```

Прогресс сохраняется в `state-zakaz.json` каждые 10 писем и по завершении папки. При обрыве связи просто повторите команду — уже перенесённые письма будут пропущены.

### 3. Ускорение для больших ящиков (10 000+ писем)

Разбейте большие папки на несколько параллельных потоков (у каждого потока должен быть свой `--resume` файл):

```bash
# Входящие (id=0): 2 потока
python3 mailru_aj_export.py sync --login zakaz@example.ru --imap-host imap.beget.com --imap-user zakaz@example.ru --delay 0.4 --folders 0 --start-offset 0 --max-offset 4000 --resume state-in1.json &
python3 mailru_aj_export.py sync --login zakaz@example.ru --imap-host imap.beget.com --imap-user zakaz@example.ru --delay 0.4 --folders 0 --start-offset 4000 --resume state-in2.json &
```

### 4. Сверка после переноса (`verify.py`)

```bash
MAILRU_PASSWORD='ПАРОЛЬ_ОТ_MAILRU' IMAP_PASSWORD='ПАРОЛЬ_ОТ_ХОСТИНГА' \
  python3 verify.py --login zakaz@example.ru --imap-host imap.beget.com --imap-user zakaz@example.ru
```

### 5. Проверка дублей (`dedupe.py`)

```bash
# Только отчёт
IMAP_PASSWORD='ПАРОЛЬ_ОТ_ХОСТИНГА' python3 dedupe.py --host imap.beget.com --user zakaz@example.ru

# Удалить дубли
IMAP_PASSWORD='ПАРОЛЬ_ОТ_ХОСТИНГА' python3 dedupe.py --host imap.beget.com --user zakaz@example.ru --apply
```

## Подробная инструкция

Полное руководство по переезду с VK WorkSpace (`biz.mail.ru`) на хостинг, включая настройку DNS (`MX`, `SPF`, `DKIM`, `DMARC`), досинхронизацию после смены MX и сравнение тарифов 2026 года, читайте в статье на сайте [wp.org.ru](https://wp.org.ru/administrirovanie/perenos-pochty-vk-workspace-mail-ru-na-hosting-bez-imap/).

## Лицензия

MIT
