# Railway deploy — покрокова інструкція

## 1. Залити код в GitHub

GitHub Desktop → Commit → Push. Переконайся що запушені:
- `app.py`, `db.py`, `ingest.py`, `dedupe.py`
- `templates/` (base, index, lead, admin)
- `requirements.txt`, `Procfile`, `railway.json`
- `.gitignore`, `README.md`, `DEPLOY.md`

**Що НЕ потрапляє в git** (бо .gitignore):
- `data/sdr.db` (89 МБ — завеликий)
- `data/raw/*.xlsx` (29 МБ) — завантажиш через Admin UI після деплою

## 2. Railway Setup

1. Зайди на [railway.app](https://railway.app) → **New Project** → **Deploy from GitHub repo**
2. Вибери `elitwebmark-cmd/sdr`
3. Railway сам побачить `railway.json` і почне білдити (Nixpacks, Python)

### Environment Variables

У проекті → **Variables** → додай:

```
# Початковий admin (створиться на першому старті)
SDR_ADMIN_EMAIL=твій@email.com
SDR_ADMIN_PASS=починковийПарольАдміна
SDR_ADMIN_NAME=Serg

# Session cookie signing key (згенеруй довгу випадкову строку)
SDR_SECRET_KEY=випадкова_довга_строка_мінімум_32_символи

SDR_DB=/data/sdr.db
SDR_RAW=/data/raw

# Для посилань на угоди в CRM:
SDR_HUBSPOT_PORTAL=12345678         # portal ID (з URL коли залогінений: app.hubspot.com/contacts/XXXXX/...)
SDR_KOMMO_SUBDOMAIN=elitweb         # піддомен (https://elitweb.kommo.com)

# Опціонально — для Semrush збагачення (organic traffic):
SEMRUSH_API_KEY=твій_semrush_api_key
SEMRUSH_DB=ua           # регіональна база
SEMRUSH_CONCURRENCY=5   # конкурентні запити
SEMRUSH_CACHE_DAYS=30   # не чіпати домени що оновлені < 30 днів тому
```

### Persistent Volume

У проекті → **Settings** → **Volumes** → **New Volume**:
- **Mount path**: `/data`
- **Size**: 1 ГБ (вистачить з головою)

Це збереже базу і raw-файли між деплоями.

### Redeploy

Після додавання змінних і volume — **Redeploy**.

## 3. Домен

Railway дає `*.up.railway.app`. У проекті → **Settings** → **Networking** → **Generate Domain**.

## 4. Залити дані

1. Відкрий `https://твій-домен.up.railway.app/admin`
2. Залогінься (admin / твій пароль з SDR_PASS)
3. **⬆ Завантажити** → почерзі 3 файли:
   - `sdr_contact_base.xlsx` (HubSpot, ~1.3 МБ)
   - `База контактов KOMMO все воронки (2).xlsx` (~27 МБ — може зайняти хвилину)
   - `Вся база DRP (1).xlsx` (~0.5 МБ)
4. Натисни **▶ Запустити імпорт + дедуп** — зачекай 2-5 хв.
5. Готово — йди на `/` і працюй з базою.

## 5. Моніторинг

- **Logs**: Railway → Deployments → останній деплой → Logs
- **Resources**: Railway → Metrics (CPU, RAM, Volume usage)

## Troubleshooting

- **401 на `/`** — перевір `SDR_USER` / `SDR_PASS` в env vars
- **500 на старті** — глянь logs. Швидше за все `/data` ще не створився, бо volume не примонтований. Передеплой після додавання volume.
- **Upload дає 413 "Request entity too large"** — Railway/Nixpacks обмежують body за замовчуванням. Збільш в `app.py` через `client_max_body_size` або розбий файл.
- **Ingest зависає** — 30к+ лідів з FTS індексом це 2-5 хв. Якщо після 10 хв нічого — перезапусти процес через Railway.

## Оновлення

Будь-який `git push` → Railway сам редеплоїть. Дані в `/data` зберігаються.
