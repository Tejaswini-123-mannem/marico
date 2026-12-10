# Submission: AI General Trade Telecalling Agent

Working prototype: see [README.md](README.md) to run it. All data is synthetic. Figures marked *assumption* are planning estimates, not measurements.

## B. Architecture

| Layer | Choice |
| --- | --- |
| Voice interface | Browser microphone, 16 kHz PCM over a FastAPI WebSocket (`/ws/call`) |
| STT, LLM and TTS | Gemini Live: one streaming model for speech in, reasoning and speech out, with barge-in and language mirroring |
| Conversation logic | System prompt plus Python tools; the model decides, tools validate |
| Recommendation engine | `pre_call.py`: rule-based ranking from purchase history and stock |
| Call planning | `call_planner.py`: who to call today and in which slot |
| Data and integration | SQLite (prototype); structured order, callback and escalation records |

The model never owns facts or state. Price, stock, MOQ, unit and cart live in tools, and an order is saved only after read-back and explicit confirmation, in one transaction that also deducts stock.

### Roadmap to 5 lakh outlets a day
- 500,000 calls at about 3 minutes (*assumption*) is about 25,000 call-hours a day.
- If calls fall in a 4-hour window, peak concurrency is about 6,000 streams. Each Python worker holds roughly 100 to 200 streams (*assumption, to be load tested*), so about 30 to 60 workers.

| Phase | Change |
| --- | --- |
| 1 | PostgreSQL with failover, row-level stock reservations, idempotent order keys that survive reconnects |
| 2 | Telephony (SIP/PSTN, 8 kHz) in place of the browser; sticky routing and graceful drain of voice workers on Kubernetes |
| 3 | Campaign scheduler plus Kafka for call jobs and downstream order events to the distributor OMS |
| 4 | Cost tiering: a cheaper STT, small LLM and TTS path for simple calls, the full live model for hard ones. Gemini quota and per-minute cost decide the business case, so measure before committing. |

## C. Business logic

- **When to call:** only non-DND retailers, inside their calling window, with at least one stocked SKU at or past 0.8 of their purchase cycle. Callbacks come first. Within the window the planner picks the 30-minute slot with the best observed pickup rate (smoothed, used after 3 attempts). A retailer is not called twice in a day.
- **What to recommend:** SKUs from their own history, sorted by urgency (days since last order divided by purchase frequency), top 3, only if the distributor has at least MOQ in stock.
- **How much:** `min(stock, max(last order quantity, round(average monthly quantity)))`, and only if it meets MOQ.
- **When to cross-sell or upsell:** only after a core item is agreed, once, and only for a SKU that is in stock and not bought within the retailer's cycle. A pack-size upsell follows the same rule.
- **When to escalate:** complaints, a request for a human, a price dispute, or a question the tools cannot answer after one clarification. The agent logs a ticket, shares the ID and stops selling if the retailer declines a fresh order.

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

50-day replay over 20 seeded worlds, mean ± standard deviation. Synthetic world: assumed pickup curves, retailer intent and stock flow (see `strategy_sim.py`); read the ranking, not the absolute values.

| Policy | Connected pickup rate (%) | GMV per 100 attempted calls (₹) | Stockout-aborted rate (% of connected calls) | Callback SLA within ±10 min (%) | Attempts |
| --- | --- | --- | --- | --- | --- |
| Policy1_Baseline_FIFO | 16.9 ± 2.4 | 44,060 ± 6,441 | 1.6 ± 0.6 | 32.1 ± 10.7 | 1250 |
| Policy2_ValueWeighted_ExpBackoff | 18.5 ± 2.7 | 56,316 ± 10,380 | 2.2 ± 1.4 | 40.8 ± 9.9 | 1195 |
| Policy3_ThompsonBandit_SmartReslot | 18.0 ± 2.6 | 54,429 ± 9,901 | 2.0 ± 0.9 | 94.9 ± 3.5 | 1220 |
| Policy4_StockAware_ExpectedRev | 23.1 ± 3.4 | 73,266 ± 12,347 | 0.1 ± 0.2 | 94.8 ± 3.2 | 1125 |
<!-- strategy-benchmark:end -->

How to read it:
- Policy 4 wins all four measures in every setting I tried (default, more capacity, tighter capacity, and a baseline sorted by urgency instead of retailer ID). The gap is many standard errors wide.
- Policy 3 beats the baseline clearly on GMV per call and callback SLA. Its pickup gain is small (about 1 to 2 points), and it does **not** reduce stockout aborts. It never looks at distributor stock, which only Policy 4 does.
- The callback SLA gap comes from one modelling choice: Policies 3 and 4 dial a callback at the requested minute, while Policies 1 and 2 dial on 30-minute ticks.
- Assumed, not measured: segment pickup peaks, retailer order intent (25% to 60% by urgency), background reorders (8% a day once 1.3x overdue), 3 calls per slot and 8 new calls a day. Absolute figures are not calibrated; use the ranking.
- Policy 2's pickup table is frozen after 15 days, my reading of "static historical". The baseline queue is Retailer_ID order.
