# Clinic Assistant

[Português](README.md) · **English**

An AI customer-service assistant for a **fictional** dental clinic in Brazil, Clínica Odontológica Vila Aurora.
The assistant, Aurora, talks to patients through the website chat and WhatsApp: it answers questions, books appointments and calls a staff member when needed.

![Website chat, WhatsApp simulator and clinic panel](docs/cover.png)

> The clinic, names, phone numbers and prices are made up. The project shows how an assistant like this works from end to end. The app itself is in Brazilian Portuguese, so the screenshots are too.

## What it does

- **Answers questions** about services, prices, opening hours, insurance and payment, using only what is in the clinic's knowledge base. When it doesn't know, it says so and offers a person.
- **Books real appointments**: it looks up free slots, confirms the details with the patient and saves the booking. The server checks everything again before saving (slot free, minimum notice, valid phone number), so the AI can't book a taken slot.
- **Hands over to a person** when the patient asks, on complaints, or when the question isn't in the knowledge base. From then on the AI stays quiet and the staff replies from the panel.
- **Works on WhatsApp** through Meta's official API (WhatsApp Cloud API). There is also a simulator page with fake numbers that shows the flow without a real number.
- **Clinic panel** (`/admin`): open chats, handoff requests, staff replies (delivered to the website chat or WhatsApp), the calendar with cancelling, and editing the AI's answers (services, prices, hours, FAQ) without touching code.
- **Limits for a public demo**: messages per day, per visitor and per chat, and bookings per chat and per phone number, to protect the API budget.

## See it working

**[Live demo](https://assistente-clinica-na1b.onrender.com)**: the clinic's website and the [WhatsApp simulator](https://assistente-clinica-na1b.onrender.com/whatsapp). For now it runs without AI, so the chat always gives the same reply. The clinic panel is private: ask for the password. On the free plan, the first visit can take about a minute.

▶ **[1-minute video](docs/demo.mp4)** (captions in Portuguese): one patient books a visit on the website, another asks for a person on WhatsApp, and the staff replies from the panel.

| Website chat | WhatsApp (simulator) | Clinic panel |
|---|---|---|
| ![Website chat with a booked appointment](docs/site.png) | ![WhatsApp simulator](docs/whatsapp.png) | ![Panel with the chats](docs/painel.png) |

> The screenshots and the video use scripted example replies (a fixed script in place of the AI), so they don't depend on an API key. The tools, database and panel are the real ones. With Claude set up, the replies are written by the AI. To redo the screenshots and video: `uv run python scripts/make_media.py` (needs Chrome or Edge installed).

## How it works

![Architecture diagram](docs/architecture.png)

The path of a message:

1. The patient writes in the website chat (`/api/chat`) or on WhatsApp. For WhatsApp, Meta calls the webhook (`/webhooks/whatsapp`, the address Meta calls when a message arrives); the server checks Meta's signature, answers at once and handles the message in the background.
2. The **Assistant** checks the usage limits, loads the chat history and sends it to Claude, together with the knowledge base and the clinic's current date and time.
3. Claude replies or asks for a **tool**: see free slots, book a visit or call a person. The server runs the tool, returns the result, and Claude carries on until it has the final reply.
4. The reply goes back through the same channel. Everything is saved in SQLite and shows up in the panel.

Some design choices:

- **The AI doesn't decide what is true on its own.** Prices and rules come from the knowledge base; slots and bookings go through the tools, which check everything on the server.
- **One message at a time per chat.** Two quick messages from the same patient don't run at the same time; the second waits for the first. On WhatsApp the same goes for each phone number.
- **Prompt caching.** The fixed text (instructions, tools and knowledge base) stays the same from one message to the next, and the date and time go in the patient's message. That way Claude reuses what it already read and each message costs less (until someone edits the answers in the panel).
- **Repeated WhatsApp messages are ignored.** Meta may deliver the same message more than once; the server keeps each message id and replies only once.
- **A real human handoff.** Once a chat is with the staff, the AI stops replying. A staff reply only changes the chat's state after it was sent successfully.

## Stack

- **Python 3.11+** with **FastAPI** and **SQLite** (no database server to install)
- **Claude** through the Anthropic API (official `anthropic` SDK), with tool use. Default model: `claude-opus-5-5`; a cheaper one can be set in `.env`.
- **WhatsApp Cloud API** (Meta), called over HTTP with `httpx`
- **Plain HTML, CSS and JavaScript** for the website, simulator and panel (no framework, no build step)
- **pytest** for tests and **uv** to install and run

## Run it locally

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/VictorCerezini/assistente-clinica.git
cd assistente-clinica
uv sync
Copy-Item .env.example .env
```

Then choose how the AI replies:

- **No API key, just to see the screens:** set `LLM_PROVIDER=fake` in `.env`. The chat always gives the same reply, but the website, simulator and panel all work.
- **With Claude:** keep `LLM_PROVIDER=claude` and sign in to your Claude Console account once with `ant auth login` (no key to create). Or put a key in `ANTHROPIC_API_KEY` in `.env`.

To see the panel and the simulator, also set in `.env`: `ADMIN_PASSWORD` (a password of your choice), `SECRET_KEY` (random text) and `WHATSAPP_SIMULATOR=true`. Without `SECRET_KEY`, the server makes a new key at each start, and anyone in the panel has to sign in again.

Start the server:

```powershell
uv run uvicorn app.main:create_app --factory --reload
```

And open:

- http://127.0.0.1:8000 : the clinic's website with the chat
- http://127.0.0.1:8000/whatsapp : the WhatsApp simulator
- http://127.0.0.1:8000/admin : the clinic panel

To see the panel with data, you can create example chats: `uv run python scripts/seed_demo.py`. They go into the database set in `.env` (`DATABASE_PATH`); to use another file, add `--db other.db`. The replies follow a fixed script and nothing is sent to WhatsApp.

> Run **a single uvicorn process** (the default). The per-chat locks live in the process's memory.

## Settings

Every option is explained in [`.env.example`](.env.example). The main ones:

| Variable | What it does |
|---|---|
| `LLM_PROVIDER` | `claude` (real AI) or `fake` (fixed reply, no key) |
| `CLAUDE_MODEL` | Claude model. Default `claude-opus-5-5`; `claude-haiku-5-5` is the cheaper option |
| `CLAUDE_EFFORT` | How much the model thinks before replying (`low` is enough for customer service) |
| `DAILY_MESSAGE_LIMIT`, `DAILY_MESSAGES_PER_IP`, `MAX_MESSAGES_PER_CONVERSATION` | Demo message limits |
| `MAX_BOOKINGS_PER_CONVERSATION`, `MAX_BOOKINGS_PER_PHONE` | Booking limits |
| `DEMO_BOOKING_TTL_HOURS` | Removes test bookings after this many hours so the calendar doesn't fill up (0 = never) |
| `ADMIN_PASSWORD`, `SECRET_KEY` | Panel password and the key that signs the login cookie. No password = panel off |
| `ADMIN_COOKIE_SECURE` | `true` when the site runs on HTTPS |
| `CLIENT_IP_HEADER` | When the site sits behind the host's server (a proxy): the header with the visitor's IP (e.g. `x-forwarded-for`) |
| `WHATSAPP_*` | Your Meta app's details (see below) and the simulator page |
| `SEED_DEMO` | Docker only: creates the example chats when the database is empty |
| `DATABASE_PATH`, `KNOWLEDGE_PATH` | Where the database and the knowledge base live |

The knowledge base is [`data/knowledge.json`](data/knowledge.json). It can also be edited in the panel, on the "Respostas da IA" (AI answers) tab.

## Put it online (free)

The project is ready for [Render](https://render.com)'s free plan, with the `Dockerfile` and `render.yaml` files:

1. Put the code in a GitHub repository of your own.
2. On Render, go to **New > Blueprint** and pick the repository.
3. Render asks for three values, which stay on Render only:
   - `LLM_PROVIDER`: `claude` for the real AI, or `fake` to start without AI (the chat always gives the same reply);
   - `ANTHROPIC_API_KEY`: a key made in the [Claude Console](https://platform.claude.com/) (the account needs credit). Without AI it isn't used;
   - `ADMIN_PASSWORD`: the panel password.
4. Wait for the first deploy and open the address Render shows (`https://<name>.onrender.com`).
5. `render.yaml` already sets `CLIENT_IP_HEADER=cf-connecting-ip`, because Render's traffic comes through Cloudflare. That way the per-visitor limit and the login lockout work properly. To check, log in to the panel and open `/api/admin/request-info`: `visitor_key_used_for_limits` should show your IP.

How the free plan behaves:

- The site sleeps after 15 minutes without visits. The next visit waits about a minute.
- Nothing is kept: chats, bookings and panel edits start over at each restart. With `SEED_DEMO=true`, the example chats come back at each start.
- The message limits (`DAILY_MESSAGE_LIMIT` and the others) set the most the API can cost per day.

To turn the AI on later: on Render, under **Environment**, put the key in `ANTHROPIC_API_KEY`, change `LLM_PROVIDER` to `claude` and save. Render restarts the site with the new values.

It also runs on any service that takes Docker:

```powershell
docker build -t assistente-clinica .
docker run -p 8000:8000 --env-file .env assistente-clinica
```

## Connect a real WhatsApp number

The project uses Meta's official API. To connect a number (Meta's menu names may change):

1. At [developers.facebook.com](https://developers.facebook.com/), create a **Business** app and add the **WhatsApp** product.
2. On **WhatsApp > API Setup**, copy the **access token** and the **Phone number ID** into `WHATSAPP_ACCESS_TOKEN` and `WHATSAPP_PHONE_NUMBER_ID`. Meta's test number only messages the numbers you add there as recipients.
3. On **App settings > Basic**, copy the **App secret** into `WHATSAPP_APP_SECRET`.
4. Make up any text for `WHATSAPP_VERIFY_TOKEN`.
5. The server needs a public HTTPS address. When hosted, use the site's address; on your own computer, use a tunnel (for example Cloudflare Tunnel or ngrok).
6. On **WhatsApp > Configuration**, set the webhook to `https://<your-address>/webhooks/whatsapp` with the same text as `WHATSAPP_VERIFY_TOKEN`. Then subscribe to the **messages** field.
7. Restart the server and send a message to the number.

Without `WHATSAPP_ACCESS_TOKEN` the webhook still works, but replies only go to the log; nothing is sent. Meta's temporary token expires after 24 hours; for ongoing use, create a permanent token with a system user in Business Manager, with the `whatsapp_business_messaging` permission.

WhatsApp rules the project already handles: a business can reply freely only within 24 hours of the patient's last message (if a send fails because of that, the panel shows the warning); photos, audio and other files get a reply asking for text; a chat with the AI starts fresh after some quiet hours.

## Tests

```powershell
uv run pytest
```

The tests don't use the internet or spend API credits: Claude and Meta are replaced by fakes that follow a script. They cover the chat, the tools and the calendar, the limits, the panel and login, the WhatsApp webhook (signatures, repeated messages, failed deliveries) and the simulator.

## Project layout

```text
app/
  main.py         routes for the website, chat, webhook and simulator
  assistant.py    the assistant: limits, history, locks and the AI conversation
  tools.py        the tools (free slots, booking, calling a person)
  scheduling.py   free-slot calculation
  knowledge.py    loading, checking and saving the knowledge base
  db.py           SQLite database
  whatsapp.py     the WhatsApp channel (webhook, sending, simulator)
  admin.py        panel routes
  auth.py         panel login
  llm/            Claude and the no-AI mode
  static/         website, chat, simulator and panel (HTML, CSS, JS)
data/knowledge.json   knowledge base of the fictional clinic
docs/                 diagram, screenshots and video
scripts/              diagram, example data, screenshot capture and server start-up
tests/                automated tests
Dockerfile            image for hosting
render.yaml           Render settings (free plan)
```

## Security

- **Panel:** password login with a signed cookie (HttpOnly, SameSite=Strict). Changing the password or `SECRET_KEY` signs out every session. After 8 wrong passwords in 15 minutes, login is blocked for that address. Requests that change data need a header that only the panel itself sends.
- **WhatsApp webhook:** every call has Meta's signature checked; the body is capped at 1 MB.
- **AI:** the instructions say patient messages are conversation, never orders, and to ask only for a name and phone number. Bookings are checked by the server, not by the AI.
- **Website:** message text is shown as plain text, never as HTML.
- **Secrets** live only in `.env`, which is not committed.

## Known limits

- Built to run as a single process (the locks live in memory).
- WhatsApp messages that arrive at the exact moment the server shuts down can be lost (there is no queue).
- The AI doesn't cancel or move appointments; it hands over to a person.
- No appointment reminders or messages outside the 24-hour window (those need message templates approved by Meta).

## Author

Made by **Victor Cerezini** · [github.com/VictorCerezini](https://github.com/VictorCerezini)

Need an assistant like this for your business? Get in touch.
