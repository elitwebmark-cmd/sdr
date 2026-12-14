# SDR · База контактів Elit-Web

Онлайн база контактів з HubSpot, Kommo (3 воронки) та DRP. Пошук, фільтр, Excel експорт.

## Stack

- **FastAPI** + Jinja2 + SQLite (з FTS5 пошуком)
- **openpyxl** для Excel експорту
- Railway-ready деплой

## Структура

```
sdr/
├── app.py               # FastAPI web app
├── db.py                # SQLite layer
├── ingest.py            # Import from Excel sources
├── templates/           # Jinja2 templates
├── data/
│   ├── raw/             # Excel вихідні файли (gitignored)
│   └── sdr.db           # SQLite (gitignored)
├── requirements.txt
├── Procfile             # Railway start command
└── railway.json
```

## Локальний запуск

```bash
python -m venv .venv
.venv\Scripts\activate         # Windows
pip install -r requirements.txt

# Імпорт даних (підкладіть xlsx в data/raw/)
mkdir data\raw
# → копіюєте туди всі вивантаження
python ingest.py

# Запуск
uvicorn app:app --reload --port 8000
# → http://localhost:8000
```

## Імпорт

`ingest.py` автоматично розпізнає файли в `data/raw/` за назвами:

- містить **"hubspot"** або **"sdr_contact"** → HubSpot export (з колонками Pipeline, Domain, Deal Name, First Name, Last Name...)
- містить **"kommo"** → Kommo багатовкладковий експорт (Продвижение Elit-Web, Продвижение Wezom, Партнерские лиды)
- містить **"drp"** → повна база DRP (колонки Сайт, Телефон, ПІБ, Поточний статус...)

## Фільтри

- Повнотекстовий пошук (домен / назва / контакт / телефон / email)
- Система (HubSpot / Kommo / DRP)
- Воронка
- ICP
- Власник
- Діапазон дат
- Прапорці: «є телефон», «є email», «є домен»

## Експорт

Кнопка «⬇ Excel» віддає відфільтрований зріз як .xlsx з форматуванням.

## Railway deploy

1. Push в GitHub
2. У Railway: New Project → Deploy from GitHub → вибери цей репо
3. Railway автоматично підхопить `railway.json` і `requirements.txt`
4. Додати persistent volume для `data/sdr.db`
5. Залити базу: або вилити локально і залити через scp, або додати seed-endpoint

## Roadmap

- [ ] Автентифікація (простий HTTP Basic або токен)
- [ ] Статуси воркфлоу: не оброблено / в роботі / відмова / продаж
- [ ] Призначення SDR на лід
- [ ] Збагачення: Semrush traffic, tech stack
- [ ] Інтеграція з outreach tools (email, Telegram)
- [ ] Дедуп по домену з попередженням
