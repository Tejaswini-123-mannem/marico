# Marico General Trade Telecalling Simulator

A browser-based voice sales agent for the Marico placement take-home challenge. It uses synthetic retailer data to suggest replenishments, check distributor inventory, confirm orders, and schedule callbacks. The dashboard shows the transcript, pre-call brief, cart, stock shortfalls, human escalation tickets, and final OMS action records.

## Submission materials

| Deliverable | Files |
| --- | --- |
| GitHub repository | [https://github.com/Tejaswini-123-mannem/marico](https://github.com/Tejaswini-123-mannem/marico) |
| Solution presentation | [PDF](docs/Marico_Solution_Presentation.pdf) · [PowerPoint](docs/Marico_Solution_Presentation.pptx) |
| Scalability approach | [PDF](docs/Marico_Scalability_Approach.pdf) · [PowerPoint](docs/Marico_Scalability_Approach.pptx) |

## Run locally

Use Python 3.12 and Chrome. Run these commands from the repository root.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Start each interview demo with a fresh SQLite database from the supplied workbook. This gives you empty order, callback, and escalation tables. The loader refuses to overwrite an existing file.

```bash
marico_demo_dir="$(mktemp -d)"
export MARICO_DATABASE_PATH="$marico_demo_dir/marico.db"
python load_data.py --database "$MARICO_DATABASE_PATH"
```

Create an API key in Google AI Studio. Enter it in your local Bash terminal to keep it out of the repository and shell history. [Google AI Studio API Keys](https://aistudio.google.com/apikey)

```bash
read -rsp "Gemini API key: " GEMINI_API_KEY
echo
export GEMINI_API_KEY
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Open [the dashboard](http://127.0.0.1:8000/) and allow microphone access when prompted. Variables can also go in a git-ignored `.env` file: put the key in `GEMINI_API_KEY`. The Live model defaults to `gemini-4-live`; set `GEMINI_LIVE_MODEL` to another model name, or to `auto` to look up a Live-capable model for your key. Run `python smoke_live.py` to check that Gemini accepts the setup and answers a text greeting before you open the dashboard.

For a key-free run, start the server with both key variables empty. The empty values take precedence over the corresponding `.env` entries. You can browse retailer briefs and run backend tests.

```bash
GEMINI_API_KEY= GOOGLE_API_KEY= python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Starting a call or callback preview requires a key. **Text fallback** sends typed retailer messages through the active Gemini session.

### Optional Redis

With a local Redis instance running, set `REDIS_URL` before starting Uvicorn. SQLite handles the callback queue when Redis is unavailable.

```bash
export REDIS_URL=redis://127.0.0.1:6379/0
```

Workers sharing a database should share the same cache namespace. It defaults to the resolved database path and can be set explicitly with `MARICO_CACHE_NAMESPACE`.

## Interview demo

1. Open **Today's calls** and choose a retailer marked **Ready**. The manual retailer picker remains available for cases such as **R002** or **Kumar Stores (R014)**. Review the preferred language, calling window, and recommended products before starting.
2. Ask for a product and quantity, then change the quantity or request it in boxes. Watch the agent check stock and clarify the billing unit. **Stock shortfalls** shows the requested quantity, distributor stock at the check, and how many units were unavailable. After the agent reads back the current cart, say **Yes** or type **Confirm order** as a separate reply. Inspect the result under **Call outcomes → Confirmed orders**.
3. On another call, ask for a future callback date and time in IST within the retailer’s preferred calling window. Look for **Callback saved** and the new row under **Callbacks**. If the requested time is invalid, agree on another time before the agent confirms it and ends the call.
4. Find the callback by retailer name, ID, or time. **Start callback** opens a new call once the callback is due and the retailer is in their calling window. **Preview call** opens a practice session immediately. Its cart is kept in memory, and you can agree on a separate follow-up during the preview.
5. Callbacks come only from the agent during a call. **Delete** removes an entry from the visible queue after confirmation. An active callback must end before it can be deleted.
6. Open a second tab in the same Chrome window and start another call. Both tabs should show **Call live** with different session IDs. Switch tabs to hand off the microphone while the background call stays connected.

One FastAPI worker can hold multiple WebSocket calls. For a process-level concurrency demo on the same machine, use `--workers 2` with both workers sharing the same SQLite file. Each call ends after five minutes without recognized retailer speech or a typed message.

**Call outcomes** has separate tabs for **Confirmed orders**, **Callbacks**, and **Human escalations**. It reads saved records across calls from SQLite. Use **Load more** to see earlier outcomes.

## Today's calls

The daily plan reserves capacity for scheduled callbacks and selects outbound candidates with overdue replenishment for products their distributor has in stock. It ranks ready entries by replenishment urgency, retailer value, callback priority, and stock availability. Calling windows use IST, and the plan excludes retailers marked DND. The default shortlist contains up to 20 entries.

Within each preferred calling window, the planner uses Thompson sampling over 30-minute slots. It updates pickup estimates with the previous 30 days of outbound attempts for the retailer's segment. In the browser simulator, the first recognized retailer speech or typed reply counts as an answer. Use **No answer** to record an unanswered call. Preview calls stay out of pickup history.

The dashboard refreshes these lists when a scheduled time or calling slot changes, after a saved change in another tab of the same browser, or when you return to the dashboard. **Refresh** also checks for updates made on another device.

Turn on **Automatically start due callbacks** in the **Callbacks** panel after opening the dashboard. Keep that tab visible. When it is idle, the oldest eligible callback starts automatically and the next can start after the current call ends. The browser may ask for microphone permission on the first call. A provider error pauses the mode so it can be enabled again after the issue is fixed.

Unanswered or interrupted callbacks get up to two retries. The first waits at least one minute and the second at least five minutes. SQLite saves each retry time and moves it to the next preferred calling window when needed. Temporary contention can defer a callback while other eligible callbacks continue.

## How it works

Browser audio or text goes through the FastAPI WebSocket to Gemini Live. The model requests actions through Python tools, and the backend validates and saves them to SQLite before sending action records to the dashboard. Redis optionally caches callback reads. Confirmed orders also write a pending distributor management system (DMS) outbox entry in the same database transaction. Telephony, live distributor stock feeds, and DMS delivery are production integrations. Browser storage restores the latest transcript, cart view, stock shortfalls, and unsent draft after refresh. Refreshing closes the live call.

| Area | Implementation |
| --- | --- |
| Retailer brief | Uses the retailer’s language, distributor, calling window, and imported history combined with confirmed purchases. Ranks stock-eligible replenishments and suggests an eligible cross-sell after a core item is agreed. |
| DND | Blocks ordinary outbound calls to DND retailers. The dashboard has an explicit outbound demo override. Callback starts and previews check DND independently. |
| Orders | Keeps each cart in its call session. Validates billing units, minimum order quantity, and distributor stock. After the current cart is read back, reply with a clear **Yes**, or type **Confirm order** if the transcript misses the reply. Cart changes require a new read-back and confirmation. Stock deduction and order persistence share one SQLite transaction. |
| Stock shortfalls | Keeps the highest rejected quantity per SKU and the stock at the most recent failed check. A lower accepted quantity leaves the shortfall visible. |
| Human escalations | Lists saved tickets with the retailer, category, issue summary, and ticket ID. |
| One live call per retailer | Planned calls, manual calls, and due callbacks take a shared database lock before they connect. The lease lasts 15 minutes. Stock holds prevent competing live calls from promising the same units. Set `MARICO_MAX_CALLS_PER_DISTRIBUTOR` to a positive number to enable a distributor-level call cap. |
| Callbacks | Stores callback times in UTC and presents the agreed time in IST. An atomic claim prevents two sessions from starting the same callback. A claim lease allows recovery if a worker stops. |
| Callback idempotency | Reuses the existing callback for the same retailer and time. Repeating the original request key returns the same callback ID and its current status, including after deletion. |
| Browser preview | Loads the selected callback context into a fresh session. The practice cart checks live availability in memory and leaves real stock and reservations untouched. A follow-up can be saved under a new date and time. |

The workbook seeds **100 retailers, 20 products, 1,000 purchase records, 200 inventory rows, and 100 preference records**. Its `Call_Scenarios` sheet has 20 scenarios for rehearsal. The app uses a browser and synthetic contacts for the demo.

## Verify

With your key set, check the live connection first. It opens a Gemini Live session with this app's setup, sends a text greeting and prints the audio and transcript it gets back:

```bash
python smoke_live.py
```

Then run the automated tests, which need no key:

```bash
python -m unittest discover
```

The backend tests use temporary SQLite databases and run without a Gemini key. They cover DND and language context, stock alternatives and shortfalls, complaint escalation, quantity changes, billing-unit clarification, callbacks, callback deletion and retries, concurrent claims, and competing orders against the same stock.

The live bridge tests cover inactivity, turn completion, and the explicit approval required after the current cart read-back. The stock and replenishment tests cover preview isolation and the effect of a newly confirmed order on future recommendations.

Browser checks with mocked Gemini verified that voice and text callback requests produced persisted records, new callback rows appeared immediately, refresh restored the dashboard, two live sessions could hand off one microphone, and only one session could claim a callback. Use your Gemini key to rehearse the six live challenge scenarios, especially Hindi-to-English switching, spoken unit clarification, and barge-in.

## Project files

| File | Purpose |
| --- | --- |
| [main.py](main.py) | FastAPI, callback endpoints, the Gemini Live bridge, and call lifecycle |
| [pre_call.py](pre_call.py) | Retailer brief, replenishment ranking, and cross-sell selection |
| [tools.py](tools.py) | Catalogue, cart, order, callback, and escalation tools |
| [callback_queue.py](callback_queue.py) | Callback availability, atomic claims, deletion, and optional Redis caching |
| [load_data.py](load_data.py) | Validated Excel import and SQLite schema |
| [static/](static/) | Dashboard, browser audio capture and playback, and local view storage |
| [call_planner.py](call_planner.py) | Today's call plan: who to call and when, using pickup history |
| [test_tools.py](test_tools.py) | Automated backend checks |
| [strategy_sim.py](strategy_sim.py) | 50-day Monte Carlo benchmark of four calling and callback policies |
| [SUBMISSION.md](SUBMISSION.md) | Business logic, architecture, scale, impact and roadmap |

FastAPI serves the HTTP API reference at [`/docs`](http://127.0.0.1:8000/docs). The browser connects to `/ws/call`.

## Production roadmap

The prototype coordinates workers on a single machine through SQLite. The next steps are a shared PostgreSQL database with failover, durable order-submission idempotency across reconnects, and a repeatable load test across app instances. The [scalability approach](docs/Marico_Scalability_Approach.pdf) distinguishes the target of 5 lakh enrolled retailers from a full-contact capacity scenario of one attempt per retailer per day.
