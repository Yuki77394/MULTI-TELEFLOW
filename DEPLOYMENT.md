# TeleFlow SaaS — Setup, Local Testing & Deployment

This is the **isolated multi-tenant SaaS build** of TeleFlow. It runs
independently of the original deployment: its own code, its own database, its
own environment. One dedicated Telegram account (the operator's) serves all
tenants; customer data is isolated at the application layer.

---

## 1. Requirements

* Python 3.10+ (3.12 tested)
* A Telegram **user account** for the shared forwarding engine
  (API_ID / API_HASH from https://my.telegram.org)
* A **bot token** from @BotFather (the customer-facing dashboard)
* SQLite (default, zero-config) or MongoDB (set `MONGO_URI`)

## 2. Local setup

```bash
# 1. unpack / clone this project into a fresh directory
cd teleflow-saas

# 2. virtual environment
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 3. runtime + test dependencies
pip install pytest pytest-asyncio mongomock

# 4. configure
cp .env.example .env
# fill in API_ID, API_HASH, OWNER_ID (your Telegram numeric id), BOT_TOKEN

# 5. generate the shared account's session string
python3 login.py          # logs in as the DEDICATED TeleFlow account
# copy the printed SESSION_STRING into .env
```

## 3. Local testing

```bash
# whole suite: engine regression (unchanged original tests) + SaaS tests
python3 -m pytest tests/ -q

# only the SaaS isolation / subscription / onboarding tests
python3 -m pytest tests/test_tenant_isolation.py tests/test_saas_subscriptions.py \
                   tests/test_saas_dashboard.py tests/test_channel_auth.py \
                   tests/test_saas_store.py tests/test_startup_smoke.py -q
```

No Telegram credentials or network access are needed for the tests — they run
against temporary SQLite databases and a mocked MongoDB (mongomock).

## 4. Running locally

```bash
python3 bot.py
```

On start the bot:
1. initializes the database (engine + SaaS schema, automatic migration),
2. bootstraps the SaaS layer (owner tenant from `OWNER_ID`, default plans),
3. starts the subscription scanner (every `SAAS_SCAN_INTERVAL` seconds),
4. connects the shared account and the Assistant Bot,
5. sends the startup report to the owner.

Open a chat with your bot and press **/start** — as the owner you get the
workspace menu **plus the ♛ Owner Console**. Any other user that starts the
bot is registered as a customer with **no subscription** (status *Pending*,
see `SAAS_AUTO_REGISTER`). They can already connect channels with
**⊕ Join Channel** (invite link / @username), but cannot create routes until
you approve a plan. Set `OWNER_USERNAME` so the ✉ Contact Owner button in
their Subscription screen opens a direct chat with you.

## 5. Deployment (separate environment)

### Heroku

The repository ships `heroku.yml`, `Procfile.txt`, `app.json` and `runtime.txt`.
Either Deploy-to-Heroku via the button in the README, or:

```bash
heroku create teleflow-saas
heroku stack:set container        # uses heroku.yml → Dockerfile
git init && git add . && git commit -m "TeleFlow SaaS"
git push heroku master
heroku config:set API_ID=... API_HASH=... SESSION_STRING=... OWNER_ID=... BOT_TOKEN=...
heroku config:set MONGO_URI=...   # recommended on Heroku (free MongoDB Atlas tier)
```

> Do **not** reuse the original deployment's Heroku app, config vars or
> database. Create a fresh app and a fresh database.

### Docker

```bash
docker build -t teleflow-saas .
docker run -d --name teleflow-saas \
  --env-file .env \
  -v teleflow-data:/app/data \
  teleflow-saas
```

(`data/` holds the SQLite file and logs; mount a volume or use MongoDB.)

### Any VPS (systemd)

```ini
# /etc/systemd/system/teleflow-saas.service
[Unit]
Description=TeleFlow SaaS
After=network-online.target

[Service]
WorkingDirectory=/opt/teleflow-saas
EnvironmentFile=/opt/teleflow-saas/.env
ExecStart=/opt/teleflow-saas/.venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

## 6. Operating the platform

| Task | How |
|---|---|
| Add a customer | they press /start on the bot (auto-registration) or you invite them — they start **Pending** with no plan |
| Approve / assign a plan | ♛ Owner Console → Customers → customer → ▸ Approve 30d, ◷ Trial 7d or ◈ Assign <plan> |
| Renew a subscription | ♛ Owner Console → Customers → customer → ↺ Renew 30d |
| Subscription requests | the customer's ✉ Contact Owner button opens your chat (or relays a request to you) |
| Suspend a customer | Owner Console → customer → ▮▮ Suspend (routes pause, data preserved) |
| Block a user | Owner Console → ♙ Users → ⊘ Block |
| Watch activity | Owner Console → ❱ Recent Logs (audit trail) |
| Change plan limits | plans live in `saas_plans`; create one via a startup script or edit the row (an admin UI for plan editing is a known limitation) |
| Backup | ▣ DB Dashboard → Backup (includes SaaS collections); a daily automatic backup also runs |

## 7. Security checklist for production

* `SESSION_STRING`, `BOT_TOKEN`, `API_HASH`, database credentials: environment
  variables only — never in code, never in the repository (`.env` is gitignored).
* Set `OWNER_ID` to your numeric Telegram id — it grants the Owner Console.
* Keep `SAAS_RATE_LIMIT_PER_MINUTE` enabled to blunt callback spam.
* Run the daily backups; they contain channel ids and statistics (no secrets).
* The shared account sees every connected channel by design — only grant it
  the channels customers actually route (see AUDIT_REPORT §9).
