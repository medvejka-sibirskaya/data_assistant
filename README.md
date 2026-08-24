# Data Assistant — ИИ-аналитик по данным и документам

Веб-приложение на **FastAPI + Jinja2 + HTMX**, которое работает как чат-ассистент:
загружает таблицы, документы и изображения, анализирует их через **OpenAI API**,
локально строит графики, собирает DOCX-отчёты и сохраняет сводки в markdown.
Всё хранится локально на сервере — внешние сервисы используются только для вызова модели.

---

## Возможности

**Работа с файлами**
- Таблицы: `CSV`, `XLSX`, `XLS`, `JSON`
- Документы: `DOCX` (текст, параграфы и таблицы)
- Изображения: `PNG`, `JPG`, `JPEG`, `BMP`, `GIF`, `WEBP`
- Старые `.doc` не поддерживаются — конвертируйте в `.docx`

**Анализ**
- Статистика по числовым колонкам (mean / median / std / min / max)
- Профиль колонок, поиск пропусков (NaN)
- Частотный анализ текста документов (топ-термины со стоп-словами)
- Метрики изображений (разрешение, яркость, каналы)

**Графики** (matplotlib, единая тёплая палитра)
- `histogram`, `bar`, `line`, `pie`, `scatter`
- Русские заголовки и подписи, защита от утечки памяти (контекстный менеджер фигур)
- Графики строятся только по табличным данным

**Отчёты и экспорт**
- DOCX-отчёт с превью, статистикой, выводами и графиками
- Markdown-сводка с ключевыми выводами и историей чата
- Скачивание артефактов прямо из диалога

**Интерфейс**
- Чат с историей, активным файлом и переключением между вложениями
- Разворачиваемые панели: справка, активный файл, файлы чата, сохранённые артефакты
- Быстрые кнопки: Preview / Анализ / График / DOCX / Summary
- Палитра «кофе с молоком», адаптивная вёрстка

**Надёжность**
- Логирование в `storage/logs/app.log` (ротация 5 МБ × 3) + HTTP- middleware
- Обработка ошибок загрузки, чтения и построения графиков
- Резервный локальный сценарий при недоступности OpenAI

---

## Стек

| Слой | Технологии |
|------|------------|
| Backend | FastAPI, Uvicorn, Python 3.11 |
| Frontend | Jinja2, HTMX, нативный CSS |
| AI | OpenAI API (через ProxyAPI), Responses API |
| Данные | pandas, numpy, openpyxl |
| Графики | matplotlib (backend Agg) |
| Документы | python-docx |
| Изображения | Pillow |
| Контейнер | Docker, docker-compose |

---

## Архитектура

Сервисный слой (`app/services/`) — каждый отвечает за свою область:

```
file_service      — сохранение загрузок, чтение таблиц/документов/изображений, превью
analysis_service  — статистика таблиц, частотный анализ документов, метрики изображений
chart_service     — построение графиков (палитра, заголовки, cleanup фигур)
report_service    — сборка DOCX-отчётов
export_service    — markdown-сводки
ai_service        — вызов OpenAI, разбор плана действий
chat_service      — оркестрация: контекст файла, план ИИ, применение действий
```

Поток одного хода чата:
1. Загрузка файла → `file_service.save_upload`
2. Построение превью и контекста → `file_service` + `_build_ai_file_context`
3. Запрос плана к OpenAI → `ai_service.plan_response`
4. Применение действий (`preview` / `analyze` / `generate_chart` / `generate_report` / `save_summary`) → `_apply_actions`
5. Сохранение чата в `storage/chats/<id>.json`

Анализ вычисляется один раз за ход и переиспользуется между действиями — без дублей чтения.

---

## Структура проекта

```
data_assistant/
├── app/
│   ├── core/            # config, logging
│   ├── routes/          # pages, chat, upload, actions
│   └── services/        # бизнес-логика (см. выше)
├── templates/           # Jinja2: base, chat, partials
├── static/              # css, js
├── examples/            # демонстрационные CSV
├── storage/             # uploads / outputs / chats / logs (не в git)
├── .env.example         # шаблон переменных окружения
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

---

## Установка и запуск

### Локально

```bash
python -m venv venv
venv\Scripts\activate            # Windows (PowerShell)
# source venv/bin/activate       # Linux/macOS
pip install -r requirements.txt
```

Создайте `.env` по шаблону:

```bash
cp .env.example .env             # затем подставьте свой OPENAI_API_KEY
```

Запуск:

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Откройте `http://localhost:8000`.

### Docker

```bash
docker-compose up --build -d
```

Контейнер подхватит `.env` через `env_file` и пробросит папки `storage/uploads` и
`storage/outputs` томами.

---

## Переменные окружения

| Переменная | Назначение | По умолчанию |
|------------|------------|--------------|
| `APP_HOST` / `APP_PORT` | хост и порт сервера | `0.0.0.0` / `8000` |
| `MAX_FILE_SIZE` | лимит размера загрузки | `10MB` |
| `LOG_LEVEL` | уровень логирования | `INFO` |
| `OPENAI_API_KEY` | ключ OpenAI-совместимого API | — |
| `OPENAI_BASE_URL` | endpoint API | ProxyAPI |
| `OPENAI_MODEL` | модель | `gpt-5-mini` |
| `OPENAI_MAX_HISTORY_MESSAGES` | глубина истории в запросе | `8` |

---

## Демонстрационные данные

В папке `examples/` лежат `sample_sales.csv` и `sample_chart_data.csv` —
подходят для первого запуска: загрузите CSV и попросите «проанализируй файл»
или «построй pie по колонке „Город“».

## Примеры команд

- `проанализируй файл` / `проанализируй документ`
- `покажи предпросмотр`
- `построй histogram` / `построй line chart x: date y: revenue`
- `сформируй отчёт`
- `сохрани summary`

---

## Безопасность и приватность

- Все загруженные файлы и результаты хранятся **локально** в `storage/` — в git не попадают.
- `.env` с ключами игнорируется git; шаблон лежит в `.env.example`.
- Ключи не хардкодятся в исходниках — только через переменные окружения.
- Перед публикацией собственного форка ротируйте API-ключ на стороне провайдера.

---

## Автор

**medvejka-sibirskaya** — [GitHub](https://github.com/medvejka-sibirskaya)

Проект из серии учебных работ по Prompt Engineering и AI-интеграциям.