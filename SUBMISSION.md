# Submission for the AI General Trade Telecalling Agent

The prototype runs in a browser with synthetic retailer data. The README covers a fresh SQLite seed, Gemini setup, and the interview demo. [Run the prototype](README.md)

- GitHub repository <https://github.com/Tejaswini-123-mannem/marico>
- Solution presentation [PDF](docs/Marico_Solution_Presentation.pdf) · [PowerPoint](docs/Marico_Solution_Presentation.pptx)
- Scalability approach [PDF](docs/Marico_Scalability_Approach.pdf) · [PowerPoint](docs/Marico_Scalability_Approach.pptx)

## B. Architecture

| Layer | Choice |
| --- | --- |
| Voice interface | Browser microphone, 16 kHz PCM over a FastAPI WebSocket (`/ws/call`) |
| STT, LLM and TTS | Gemini Live streams speech input and output, with interruption and language mirroring |
| Conversation logic | The model requests supervised actions through Python tools |
| Recommendation engine | `pre_call.py` ranks replenishment using purchase history, confirmed purchases, and available stock |
| Call planning | `call_planner.py` ranks the daily shortlist and samples outbound calling slots |
| Data and integration | SQLite stores orders, callbacks, and escalation tickets. Optional Redis caches callback reads |

Python tools enforce price, stock, minimum quantity, billing unit, cart state, and explicit confirmation after read-back. One SQLite transaction saves the order, deducts stock, and inserts a pending DMS outbox entry. The outbox is a local handoff record. A delivery adapter and distributor acknowledgements are production integration work.

### Capacity planning for 5 lakh retailers

Use the rollout target of 5 lakh enrolled retailers to size the directory and campaign data. For a full-contact scenario, assume 500,000 attempts on one day, three minutes of occupied voice time per attempt, and a four-hour calling window. That is 25,000 stream-hours and **6,250 average concurrent streams during the window**. Adding 25% headroom gives a planning capacity of about **7,800 concurrent streams**. Load tests and real traffic determine peak demand, worker count, and carrier and model quotas.

| Phase | Scope and delivery |
| --- | --- |
| Distributor pilot | Connect a telephony sandbox and one distributor system. Validate latency, order accuracy, stock reconciliation, and the retailer experience with native-speaker review |
| State rollout | Move reservations and order idempotency to PostgreSQL with failover. Dispatch calls through a durable queue partitioned by distributor and scale voice workers with active stream and queue-depth signals |
| Multi-region rollout | Route by geography and preferred language, validate each language before ramping, enforce local calling windows and DND, and measure model quota, carrier capacity, and cost per confirmed order |

## C. Business logic

- **When to call.** Planned outbound calls and due callbacks respect DND and preferred IST calling windows. The plan reserves room for callbacks and ranks ready entries by urgency, retailer value, callback priority, and stock availability. It skips outbound prospects with a pending callback, an active call, or an answered or unanswered attempt that day. For outbound calls, Thompson sampling chooses a 30-minute slot using the last 30 days of pickup history by retailer segment.
- **What to recommend.** Rank SKUs from the retailer’s purchase history by days since last order divided by purchase frequency. Consider up to three SKUs at or above 0.8 of their purchase cycle when the distributor has enough available stock to reach the minimum quantity. Confirmed prototype orders update the effective purchase history.
- **How much to recommend.** Take the greater of last order quantity and rounded average monthly quantity, capped at available stock. Offer the quantity when it meets the minimum.
- **When to cross-sell or upsell.** After agreement on a core item, offer one eligible in-stock item the retailer has not purchased recently. Apply the same rule to a pack-size upsell.
- **When to escalate.** Log a ticket for complaints, requests for a human, price disputes, or issues the tools cannot answer after clarification. Share the ticket ID after persistence and stop selling if the retailer declines a fresh order.

## D. Business impact (hypotheses to validate in a pilot)

| Metric | Mechanism |
| --- | --- |
| Retailer engagement | Language match, history-based personalisation, callbacks at a time the retailer chose |
| Calling productivity | One human handles a handful of calls an hour; one worker handles many in parallel, with no idle redial |
| Order conversion | Calls prioritised by replenishment due and best pickup slot, with live stock so offers are not rejected later |
| Average order value | Replenishment sized from history plus one cross-sell or upsell |
| Assortment penetration | Cross-sell targets SKUs the retailer does not buy yet |
| Cost per order | Compare model plus telephony minutes against a telecaller's loaded cost. Measure in a pilot; do not trust a claimed figure. |

## E. Path from prototype to production

1. Replace SQLite with PostgreSQL; add authentication, audit logs and secrets management.
2. Integrate the real distributor OMS and a live stock feed; reconcile reservations.
3. Real telephony with consent and DND registry checks; call recording and retention policy.
4. Evaluation: automate the 20 `Call_Scenarios`, track order accuracy, escalation rate and unit-clarification errors across languages; add more regional languages.
5. Human handoff: a live warm transfer or a work queue with SLAs, not only a ticket.
6. Observability and load testing: latency per turn, cost per call, quota alerts.

<!-- strategy-benchmark:start -->
### Strategy benchmark

50-day replay over 20 seeded worlds, mean ± standard deviation. The simulation assumes pickup curves, retailer intent, and stock flow. Use the results to compare policies under those assumptions. [Simulation source](strategy_sim.py)

| Policy | Connected pickup rate (%) | GMV per 100 attempted calls (₹) | Stockout-aborted rate (% of connected calls) | Callback SLA within ±10 min (%) | Attempts |
| --- | --- | --- | --- | --- | --- |
| Policy1_Baseline_FIFO | 16.9 ± 2.4 | 44,060 ± 6,441 | 1.6 ± 0.6 | 32.1 ± 10.7 | 1250 |
| Policy2_ValueWeighted_ExpBackoff | 18.5 ± 2.7 | 56,316 ± 10,380 | 2.2 ± 1.4 | 40.8 ± 9.9 | 1195 |
| Policy3_ThompsonBandit_SmartReslot | 18.0 ± 2.6 | 54,429 ± 9,901 | 2.0 ± 0.9 | 94.9 ± 3.5 | 1220 |
| Policy4_StockAware_ExpectedRev | 23.1 ± 3.4 | 73,266 ± 12,347 | 0.1 ± 0.2 | 94.8 ± 3.2 | 1125 |
<!-- strategy-benchmark:end -->

The stock-aware policy (Policy 4) led in pickup rate, GMV per 100 attempts, and fewest stockout aborts. Policy 3 led callback SLA by 0.1 percentage points. Both policies model callback dispatch in the requested minute. Policies 1 and 2 dispatch on 30-minute ticks, which contributes to the difference in callback SLA.

The simulation assumes segment-specific pickup peaks, retailer order intent of 25% to 60% based on urgency, an 8% daily background reorder probability above 1.3 times the purchase cycle, three calls per slot, and eight new calls per day. Validate these assumptions with pilot data before forecasting outcomes.
