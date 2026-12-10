const byId = (id) => document.getElementById(id);
const retailer = byId("retailer");
const start = byId("start");
const end = byId("end");
const noAnswer = byId("no-answer");
const override = byId("override");
const mic = byId("mic");
const text = byId("text");
const send = byId("send");
const connection = byId("connection");
const transcript = byId("transcript");
const sound = byId("audio-status");
const notice = byId("notice");
const autoCallbackToggle = byId("auto-callback");
const autoCallbackStatus = byId("auto-callback-status");
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const dateTime = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short",
});
const callTime = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit",
});
const callDate = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", weekday: "long", month: "short", day: "numeric",
});

let retailers = new Map();
let briefRequest;
let call = null;
let callbackQueueSignature = null;
let callbackRequest;
let callbackRows = [];
let autoCallbackMode = null;
let autoCallbackMessage = "";
let dailyCallsRequest;
let dailyCallsSignature;
let dailyCallsFailed = false;
let callingListTimer;
const listRetries = { callbacks: { attempts: 0 }, daily: { attempts: 0 } };
let outcomeKind = "orders";
let outcomeRequest;
let outcomesRequested = false;
const outcomeLabels = {
  orders: "confirmed orders",
  callbacks: "callbacks",
  escalations: "human escalations",
};
const outcomePages = Object.fromEntries(Object.keys(outcomeLabels).map((kind) =>
  [kind, { items: [], cursor: null, loaded: false, error: false, retryAppend: false }]
));
const outcomeSection = byId("call-outcomes");
const outcomeTabs = [...byId("outcome-tabs").querySelectorAll('[role="tab"]')];
const pendingSpeech = new Map();
const callingListUpdates = "BroadcastChannel" in window ? new BroadcastChannel("marico:calling-lists") : null;
const emptyCart = () => ({ items: [], total_billing_value_inr: 0 });
const storagePrefix = "marico:dashboard:v1:";
const statusLabels = {
  ready: "Due now", scheduled: "Scheduled", outside_window: "Outside calling window",
  dnd: "Do not call", in_progress: "In progress", completed: "Completed",
  interrupted: "Interrupted", needs_time: "Needs a date and time", retailer_busy: "Retailer on another call",
  distributor_busy: "Distributor at call limit", retry_scheduled: "Retry scheduled", no_answer: "No answer",
};
let snapshotKey;
let saveTimer;

function readSnapshot() {
  try {
    const tabKey = storagePrefix + "tab";
    let tabId = sessionStorage.getItem(tabKey);
    if (!tabId) {
      tabId = crypto.randomUUID();
      sessionStorage.setItem(tabKey, tabId);
    }
    snapshotKey = storagePrefix + tabId;
    return JSON.parse(localStorage.getItem(snapshotKey)) || {};
  } catch {
    return {};
  }
}

const savedView = readSnapshot();
const snapshot = {
  retailerId: savedView.retailerId || "",
  draft: savedView.draft || "",
  speech: savedView.speech || [],
  cart: savedView.cart || emptyCart(),
  shortfalls: savedView.shortfalls || [],
  lastCallback: savedView.lastCallback ?? savedView.actions?.findLast(({ value }) => value.callback_id)?.value ?? null,
};

function saveSnapshot() {
  clearTimeout(saveTimer);
  saveTimer = null;
  if (!snapshotKey) return;
  try {
    localStorage.setItem(snapshotKey, JSON.stringify(snapshot));
  } catch {
    // A storage restriction must not interrupt a live call.
  }
}

function saveSoon() {
  saveTimer ??= setTimeout(saveSnapshot, 250);
}

function node(tag, content, className) {
  const item = document.createElement(tag);
  item.textContent = content;
  if (className) item.className = className;
  return item;
}

function empty(target, content) {
  target.replaceChildren(node("p", content, "empty"));
}

function showNotice(message = "") {
  notice.textContent = message;
  notice.hidden = !message;
}

function showCallbackReceipt(payload, alreadySaved = false) {
  const receipt = byId("callback-receipt");
  const message = alreadySaved ? "Callback already scheduled" : "Callback saved";
  receipt.textContent = `${message} for ${payload.retailer_id} · ${payload.requested_time}`;
  receipt.dataset.callbackId = payload.callback_id;
  receipt.hidden = false;
}

function setConnection(state, label) {
  connection.dataset.state = state;
  connection.textContent = label;
  const active = call !== null;
  const live = state === "live";
  const blocked = Boolean(retailers.get(retailer.value)?.blocked);
  retailer.disabled = active || retailers.size === 0;
  override.disabled = active;
  start.disabled = active || !retailer.value || (blocked && !override.checked);
  end.disabled = !active || state === "ending";
  noAnswer.hidden = !live || !call?.trackPickup || Boolean(call?.answered);
  mic.disabled = !live || !call?.audio;
  text.disabled = !live;
  send.disabled = !live;
  for (const button of byId("callbacks").querySelectorAll("button")) {
    if (!button.hasAttribute("data-delete")) button.disabled = active || retailers.size === 0;
  }
  updateDailyCallButtons();
  updateAutoCallbackStatus();
}

function setSound(active) {
  if (active !== call) return;
  let microphone = active.capture ? "Microphone on" : "Microphone off";
  if (active.micLoading) microphone = "Waiting for microphone";
  if (document.hidden && active.micEnabled && !active.farewell) microphone = "Microphone paused in background";
  const speaker = active.sources.size ? "agent speaking" : "speakers idle";
  sound.textContent = active.audio ? `${microphone} · ${speaker}` : "Audio unavailable · text fallback ready";
  mic.textContent = active.capture ? "Mute mic" : active.micLoading ? "Cancel mic" : "Enable mic";
  mic.setAttribute("aria-pressed", String(Boolean(active.capture)));
}

function renderBrief(brief) {
  const target = byId("brief");
  const meta = node("p", "", "brief-meta");
  meta.append(
    node("span", `Distributor ${brief.distributor_id}`),
    node("span", brief.preferred_language),
    node("span", `${brief.calling_window_ist} IST · ${brief.within_calling_window ? "within window" : "outside window"}`),
  );
  const list = node("ul", "", "brief-items");
  for (const item of brief.replenishments) {
    list.append(node("li", `${item.product} · ${item.pack_size} · ${item.quantity} × ${item.unit} (${item.sku_id})`));
  }
  const crossSell = brief.cross_sell;
  target.replaceChildren(
    meta,
    node("p", "Overdue replenishments", "brief-line"),
    list.childElementCount ? list : node("p", "No eligible replenishments.", "empty"),
    node("p", crossSell
      ? `Cross-sell after a core item is agreed: ${crossSell.product} · ${crossSell.pack_size}`
      : "No eligible cross-sell.", "brief-line"),
  );
}

async function changeRetailer({ fetchBrief = true } = {}) {
  briefRequest?.abort();
  override.checked = false;
  syncCallbackReceipt();
  const selected = retailers.get(retailer.value);
  byId("dnd").hidden = !selected?.blocked;
  byId("override-label").hidden = !selected?.blocked;
  setConnection("idle", "Ready to start");
  if (!selected) return;
  snapshot.retailerId = selected.retailer_id;
  saveSoon();
  empty(byId("brief"), "Loading retailer brief…");
  if (!fetchBrief) return;
  const controller = new AbortController();
  briefRequest = controller;
  try {
    const response = await fetch(`/api/retailers/${encodeURIComponent(selected.retailer_id)}/brief`, {
      signal: controller.signal,
    });
    if (!response.ok) throw new Error("Could not load retailer brief.");
    const brief = await response.json();
    if (briefRequest === controller && !call) renderBrief(brief);
  } catch (error) {
    if (briefRequest === controller && !call && error.name !== "AbortError") {
      empty(byId("brief"), "Could not load retailer brief.");
    }
  }
}

async function loadRetailers() {
  try {
    const response = await fetch("/api/retailers");
    if (!response.ok) throw new Error("Request failed");
    const records = await response.json();
    retailers = new Map(records.map((record) => [record.retailer_id, record]));
    const options = records.map((record) => {
      const display = [
        record.retailer_id, record.retailer_name, record.preferred_language, record.distributor_id,
      ].join(" · ");
      return new Option(display + (record.blocked ? " · [DND BLOCKED]" : ""), record.retailer_id);
    });
    retailer.replaceChildren(...options);
    const firstAllowed = records.find((record) => !record.blocked);
    if (retailers.has(snapshot.retailerId)) retailer.value = snapshot.retailerId;
    else if (firstAllowed) retailer.value = firstAllowed.retailer_id;
    if (!records.length) retailer.replaceChildren(new Option("No retailers available", ""));
    if (callbackRows.length) {
      callbackQueueSignature = null;
      renderCallbacks();
    }
    const brief = changeRetailer();
    if (autoCallbackMode?.ready) void refreshCallbacks();
    await brief;
  } catch {
    retailer.replaceChildren(new Option("Unable to load retailers", ""));
    setConnection("error", "Data unavailable");
    showNotice("Could not load retailers. Check the backend and reload this page.");
  }
}

function renderCart(cart) {
  const rows = cart.items.map((item) => {
    const row = document.createElement("tr");
    for (const value of [
      item.sku_id, item.pack_size, item.quantity, item.selling_unit,
      money.format(item.billing_price_inr), money.format(item.line_total_inr),
    ]) row.append(node("td", String(value)));
    return row;
  });
  if (!rows.length) {
    const row = document.createElement("tr");
    const cell = node("td", "Cart is empty.", "empty");
    cell.colSpan = 6;
    row.append(cell);
    rows.push(row);
  }
  byId("cart").replaceChildren(...rows);
  byId("total").textContent = money.format(cart.total_billing_value_inr);
}

function renderShortfalls(items) {
  const target = byId("stock-shortfalls");
  if (!items.length) {
    const row = document.createElement("tr");
    const cell = node("td", "No stock shortfalls recorded for this call.", "empty");
    cell.colSpan = 5;
    row.append(cell);
    target.replaceChildren(row);
    return;
  }
  target.replaceChildren(...items.map((item) => {
    const row = document.createElement("tr");
    const product = node("td", item.product, "shortfall-item");
    product.append(node("span", `${item.sku_id} · ${item.pack_size}`, "shortfall-meta"));
    row.append(product, node("td", item.selling_unit),
      node("td", String(item.requested_quantity)), node("td", String(item.available_stock_units)),
      node("td", String(item.shortfall_units), "shortfall-quantity"));
    return row;
  }));
}

function outcomeTime(value) {
  const utc = value.includes(" ") ? value.replace(" ", "T") + "Z" : value;
  const date = new Date(utc);
  const time = node("time", Number.isNaN(date.valueOf()) ? value : `${dateTime.format(date)} IST`);
  time.dateTime = utc;
  return time;
}

function orderItemTable(items) {
  const tableWrap = node("div", "", "table-wrap");
  tableWrap.tabIndex = 0;
  tableWrap.setAttribute("role", "region");
  tableWrap.setAttribute("aria-label", "Confirmed order items");
  const table = document.createElement("table");
  const header = table.createTHead().insertRow();
  for (const label of ["SKU", "Pack", "Quantity", "Unit", "Billing price", "Line total"]) {
    const cell = node("th", label);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const item of items) {
    const row = body.insertRow();
    for (const value of [item.sku_id, item.pack_size, item.quantity, item.selling_unit,
      money.format(item.billing_price_inr), money.format(item.line_total_inr)]) {
      row.append(node("td", String(value)));
    }
  }
  tableWrap.append(table);
  return tableWrap;
}

function outcomeRecord(kind, item) {
  const record = node("article", "", "outcome-record");
  const header = node("div", "", "outcome-header");
  const retailerName = item.retailer_name || retailers.get(item.retailer_id)?.retailer_name;
  header.append(node("h3", [retailerName, item.retailer_id].filter(Boolean).join(" · ")));
  const meta = node("p", "", "outcome-meta");
  const details = node("details", "", "outcome-payload");

  if (kind === "orders") {
    header.append(node("span", money.format(item.total_billing_value_inr), "outcome-status-label"));
    meta.append(node("span", `Order ${item.order_id}`), node("span", `Distributor ${item.distributor_id}`));
    details.append(node("summary", "Order details"));
  } else if (kind === "callbacks") {
    const status = item.next_attempt_at && item.status === "scheduled" ? "retry_scheduled" : item.status;
    header.append(node("span", statusLabels[status] || status, "outcome-status-label"));
    meta.append(node("span", `Callback ${item.callback_id}`));
    details.append(node("summary", "Callback details"));
  } else {
    header.append(node("span", item.category.replaceAll("_", " "), "outcome-status-label"));
    meta.append(node("span", `Ticket ${item.ticket_id}`));
    details.append(node("summary", "Ticket details"));
  }
  meta.append(outcomeTime(item.created_at));
  record.append(header, meta);

  if (kind === "callbacks") {
    const requested = item.due_at ? outcomeTime(item.due_at) : node("span", item.requested_time);
    const schedule = node("p", "Requested for ", "outcome-detail");
    schedule.append(requested);
    record.append(schedule, node("p", item.reason, "outcome-detail"));
    if (item.next_attempt_at) {
      const retry = node("p", "Retry time ", "outcome-detail");
      retry.append(outcomeTime(item.next_attempt_at));
      record.append(retry);
    }
  } else if (kind === "escalations") {
    record.append(node("p", item.summary, "outcome-detail"));
  }
  details.addEventListener("toggle", () => {
    if (!details.open || details.childElementCount > 1) return;
    if (kind === "orders" && item.items.length) details.append(orderItemTable(item.items));
    details.append(node("pre", JSON.stringify(item, null, 2)));
  });
  record.append(details);
  return record;
}

function renderOutcomes(kind, loading = false) {
  const page = outcomePages[kind];
  const panel = byId(`outcome-panel-${kind}`);
  const status = panel.querySelector(".outcome-status");
  const more = panel.querySelector(".outcome-more");
  const label = outcomeLabels[kind];
  const list = panel.querySelector(".outcome-list");
  panel.setAttribute("aria-busy", String(loading));
  if (!loading) list.replaceChildren(...page.items.map((item) => outcomeRecord(kind, item)));
  status.textContent = loading && !page.loaded ? `Loading ${label}…`
    : page.error ? `Could not load ${label}.`
    : page.loaded && !page.items.length ? `No ${label} saved.` : "";
  status.hidden = !status.textContent;
  more.hidden = !page.cursor && !page.error;
  more.disabled = loading;
  more.textContent = page.error ? "Retry" : "Load more";
}

async function refreshOutcomes({ append = false } = {}) {
  const kind = outcomeKind;
  const page = outcomePages[kind];
  if (append && !page.cursor) return;
  outcomesRequested = true;
  const query = append ? `?${new URLSearchParams({
    before_created_at: page.cursor.created_at, before_id: page.cursor.id,
  })}` : "";
  outcomeRequest?.abort();
  const request = new AbortController();
  outcomeRequest = request;
  page.error = false;
  renderOutcomes(kind, true);
  try {
    const response = await fetch(`/api/outcomes/${kind}${query}`, { cache: "no-store", signal: request.signal });
    if (!response.ok) throw new Error("Outcomes request failed");
    const result = await response.json();
    if (outcomeRequest !== request) return;
    page.items = append ? [...page.items, ...result.items] : result.items;
    page.cursor = result.next_cursor;
    page.loaded = true;
  } catch {
    if (outcomeRequest !== request || request.signal.aborted) return;
    page.error = true;
    page.retryAppend = append;
  } finally {
    if (outcomeRequest === request) {
      outcomeRequest = null;
      renderOutcomes(kind);
    }
  }
}

function selectOutcomeTab(kind, focus = false) {
  outcomeKind = kind;
  for (const tab of outcomeTabs) {
    const selected = tab.dataset.outcome === kind;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    const panel = byId(tab.getAttribute("aria-controls"));
    panel.hidden = !selected;
    if (!selected) panel.setAttribute("aria-busy", "false");
    if (selected && focus) tab.focus();
  }
  void refreshOutcomes();
}

function showSavedOutcome(kind) {
  if (outcomeKind === kind) void refreshOutcomes();
  else if (!outcomeSection.contains(document.activeElement)) selectOutcomeTab(kind);
}

for (const [index, tab] of outcomeTabs.entries()) {
  tab.addEventListener("click", () => selectOutcomeTab(tab.dataset.outcome));
  tab.addEventListener("keydown", (event) => {
    const last = outcomeTabs.length - 1;
    const nextIndex = {
      ArrowLeft: index === 0 ? last : index - 1,
      ArrowRight: index === last ? 0 : index + 1,
      Home: 0,
      End: last,
    }[event.key];
    if (nextIndex !== undefined) {
      event.preventDefault();
      selectOutcomeTab(outcomeTabs[nextIndex].dataset.outcome, true);
    }
  });
  const panel = byId(tab.getAttribute("aria-controls"));
  panel.querySelector(".outcome-more").addEventListener("click", () => {
    const page = outcomePages[tab.dataset.outcome];
    void refreshOutcomes({ append: page.error ? page.retryAppend : true });
  });
}

function addSpeechBlock(entry) {
  transcript.querySelector(".empty")?.remove();
  const block = node("p", "", `speech ${entry.speaker === "retailer" ? "retailer" : "agent"}`);
  const line = document.createTextNode(entry.text);
  block.append(node("span", entry.speaker === "retailer" ? "Retailer" : "Agent", "speaker"), line);
  transcript.append(block);
  return line;
}

function appendSpeech(event) {
  if (event.source === "text") pendingSpeech.delete(event.speaker);
  let current = pendingSpeech.get(event.speaker);
  const nearBottom = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 48;
  if (!current && event.text) {
    const entry = { speaker: event.speaker, text: "" };
    current = { entry, line: addSpeechBlock(entry) };
    snapshot.speech.push(entry);
    if (snapshot.speech.length > 200) {
      snapshot.speech.shift();
      transcript.firstElementChild.remove();
    }
    pendingSpeech.set(event.speaker, current);
  }
  if (current && event.text) {
    current.entry.text += event.text;
    current.line.appendData(event.text);
    saveSoon();
  }
  if (event.finished) pendingSpeech.delete(event.speaker);
  if (nearBottom) transcript.scrollTop = transcript.scrollHeight;
}

function syncCallbackReceipt() {
  // The receipt belongs to the retailer whose callback it describes; hide it for anyone else.
  const last = snapshot.lastCallback;
  if (last && last.retailer_id === (retailer.value || snapshot.retailerId)) showCallbackReceipt(last);
  else byId("callback-receipt").hidden = true;
}

function recordScheduledCallback(payload) {
  const index = callbackRows.findIndex(({ callback_id }) => callback_id === payload.callback_id);
  const alreadySaved = index !== -1 || snapshot.lastCallback?.callback_id === payload.callback_id;
  const { callback_id, retailer_id, requested_time } = payload;
  snapshot.lastCallback = { callback_id, retailer_id, requested_time };
  saveSnapshot();
  showCallbackReceipt(payload, alreadySaved);
  if (index === -1) {
    callbackRows.unshift({
      ...payload,
      retailer_name: retailers.get(payload.retailer_id)?.retailer_name || payload.retailer_id,
      availability: "scheduled",
    });
  }
  const search = byId("callback-search");
  if (search.value.trim()) search.value = payload.retailer_id;
  callbackQueueSignature = null;
  renderCallbacks();
  refreshCallingLists({ fresh: true, announce: true });
  showSavedOutcome("callbacks");
}

function restoreView() {
  text.value = snapshot.draft;
  for (const entry of snapshot.speech) addSpeechBlock(entry);
  transcript.scrollTop = transcript.scrollHeight;
  renderCart(snapshot.cart);
  renderShortfalls(snapshot.shortfalls);
  syncCallbackReceipt();
}

function sendEvent(active, event) {
  if (active.socket.readyState === WebSocket.OPEN) active.socket.send(JSON.stringify(event));
}

function endAfterPlayback(active) {
  if (active !== call || !active.closingAfterPlayback || active.sources.size) return;
  active.closingAfterPlayback = false;
  sendEvent(active, { type: "end" });
}

function stopPlayback(active) {
  for (const source of active.sources) source.stop();
  active.sources.clear();
  active.playAt = 0;
  setSound(active);
}

function playAudio(active, payload) {
  if (!active.audio || active.audio.state !== "running" || !payload.byteLength || payload.byteLength % 2) return;
  const audio = active.audio;
  const samples = new DataView(payload);
  const buffer = audio.createBuffer(1, samples.byteLength / 2, active.outputRate);
  const channel = buffer.getChannelData(0);
  for (let index = 0; index < channel.length; index += 1) {
    channel[index] = samples.getInt16(index * 2, true) / 32768;
  }
  const source = audio.createBufferSource();
  source.buffer = buffer;
  source.connect(audio.destination);
  source.onended = () => {
    active.sources.delete(source);
    source.disconnect();
    setSound(active);
    endAfterPlayback(active);
  };
  const now = audio.currentTime;
  const scheduled = active.playAt > now ? active.playAt : now + 0.025;
  active.playAt = scheduled + buffer.duration;
  active.sources.add(source);
  source.start(scheduled);
  setSound(active);
}

function disableMic(active, notifyServer) {
  active.micRequest += 1;
  active.micLoading = false;
  active.micController?.abort();
  if (active.capture) {
    const { input, worklet, stream } = active.capture;
    active.capture = null;
    worklet.port.onmessage = null;
    worklet.port.close();
    input.disconnect();
    worklet.disconnect();
    for (const track of stream.getTracks()) track.stop();
    if (notifyServer) sendEvent(active, { type: "audio_end" });
  }
  active.releaseMic?.();
  active.releaseMic = null;
  setSound(active);
}

function acquireMic(active, signal) {
  if (!navigator.locks) return Promise.resolve();
  return new Promise((resolve, reject) => {
    navigator.locks.request("marico-microphone", { signal }, () => {
      if (signal.aborted) {
        resolve();
        return;
      }
      return new Promise((release) => {
        active.releaseMic = release;
        resolve();
      });
    }).catch(reject);
  });
}

async function enableMic(active) {
  if (!active.audio || !active.micEnabled || active.farewell || document.hidden
      || active.capture || active.micLoading) return;
  const request = ++active.micRequest;
  const controller = new AbortController();
  active.micController = controller;
  active.micLoading = true;
  setSound(active);
  let stream;
  try {
    if (!navigator.mediaDevices?.getUserMedia || !active.audio.audioWorklet) {
      throw new Error("Microphone unavailable");
    }
    const audioResources = active.automation ?? active;
    audioResources.workletReady ??= active.audio.audioWorklet.addModule("/static/pcm-worklet.js").catch((error) => {
      audioResources.workletReady = null;
      throw error;
    });
    await audioResources.workletReady;
    if (active !== call || request !== active.micRequest) return;
    await acquireMic(active, controller.signal);
    if (active !== call || request !== active.micRequest) return;
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    if (active !== call || request !== active.micRequest) {
      for (const track of stream.getTracks()) track.stop();
      return;
    }
    const worklet = new AudioWorkletNode(active.audio, "marico-pcm-capture", {
      channelCount: 1,
      channelCountMode: "explicit",
      processorOptions: { targetRate: active.inputRate },
    });
    const input = active.audio.createMediaStreamSource(stream);
    worklet.port.onmessage = ({ data }) => {
      if (active === call && !document.hidden && active.capture?.worklet === worklet
          && active.socket.readyState === WebSocket.OPEN && active.socket.bufferedAmount < 32_000) {
        active.socket.send(data);
      }
    };
    worklet.connect(active.audio.destination);
    input.connect(worklet);
    active.capture = { input, worklet, stream };
    for (const track of stream.getAudioTracks()) {
      track.addEventListener("ended", () => {
        if (active.capture?.stream === stream) disableMic(active, true);
      });
    }
    showNotice();
  } catch {
    if (stream) for (const track of stream.getTracks()) track.stop();
    if (active === call && request === active.micRequest) {
      active.micEnabled = false;
      disableMic(active, false);
      showNotice("Microphone unavailable. You can continue using text.");
    }
  } finally {
    if (request === active.micRequest) {
      active.micLoading = false;
      setSound(active);
    }
  }
}

function finishCall(active, state, label, { leaving = false } = {}) {
  if (active !== call) return;
  clearTimeout(active.endTimer);
  call = null;
  disableMic(active, false);
  stopPlayback(active);
  if (active.audio && active.audio !== autoCallbackMode?.audio) void active.audio.close().catch(() => {});
  if (active.socket.readyState < WebSocket.CLOSING) active.socket.close();
  pendingSpeech.clear();
  mic.textContent = "Enable mic";
  mic.setAttribute("aria-pressed", "false");
  sound.textContent = "Microphone and speakers idle";
  setConnection(state, label);
  if (!leaving) {
    refreshCallingLists({ fresh: true, announce: active.trackPickup });
    if (active.callbackId && outcomeKind === "callbacks") void refreshOutcomes();
  }
}

function handleEvent(active, event) {
  switch (event.type) {
    case "connecting":
      if (connection.dataset.state === "connecting") setConnection("connecting", "Connecting to Gemini…");
      break;
    case "brief":
      renderBrief(event.brief);
      break;
    case "ready":
      if (connection.dataset.state !== "connecting") break;
      pendingSpeech.clear();
      snapshot.speech = [];
      snapshot.cart = emptyCart();
      snapshot.shortfalls = [];
      renderCart(snapshot.cart);
      renderShortfalls(snapshot.shortfalls);
      saveSnapshot();
      active.inputRate = event.input_sample_rate;
      active.outputRate = event.output_sample_rate;
      active.trackPickup = !event.callback_preview && !event.demo_override;
      const sessionInfo = byId("session-info");
      sessionInfo.textContent = `Session ${event.session_id.slice(0, 8)}`;
      sessionInfo.title = event.session_id;
      sessionInfo.hidden = false;
      const callLabel = event.callback_preview ? "Call live · callback preview"
        : event.demo_override ? "Call live · DND override" : "Call live";
      setConnection("live", callLabel);
      empty(transcript, "Waiting for the agent’s greeting…");
      setSound(active);
      void enableMic(active);
      if (active.trackPickup) refreshCallingLists({ fresh: true, announce: true });
      if (active.callbackId && outcomeKind === "callbacks") void refreshOutcomes();
      break;
    case "transcript":
      if (event.speaker === "retailer" && event.text?.trim()) {
        active.answered = true;
        noAnswer.hidden = true;
      }
      appendSpeech(event);
      break;
    case "interrupted":
      pendingSpeech.delete("agent");
      stopPlayback(active);
      break;
    case "turn_complete":
      pendingSpeech.clear();
      break;
    case "tool_call":
      if (event.name === "schedule_callback") {
        const callbackErrors = {
          INVALID_CALLBACK_TIME: "Callback time is unclear. Give the agent a specific date and time in IST.",
          CALLBACK_TIME_IN_PAST: "Choose a callback time in the future.",
          CALLBACK_OUTSIDE_WINDOW: `Choose a callback during ${event.result.calling_window_ist} IST.`,
        };
        if (callbackErrors[event.result.status]) showNotice(callbackErrors[event.result.status]);
      } else if (event.name === "confirm_and_submit_order" && event.result.status === "RETAILER_APPROVAL_REQUIRED") {
        showNotice("After the agent reads back the current cart, say Yes or type Confirm order.");
      }
      break;
    case "cart":
      snapshot.cart = event.cart;
      renderCart(snapshot.cart);
      saveSnapshot();
      break;
    case "stock_shortages":
      snapshot.shortfalls = event.items;
      renderShortfalls(snapshot.shortfalls);
      saveSnapshot();
      break;
    case "action":
      if (event.action === "schedule_callback") recordScheduledCallback(event.payload);
      else if (event.action === "log_escalation") showSavedOutcome("escalations");
      else if (event.action === "confirm_and_submit_order") {
        showNotice();
        showSavedOutcome("orders");
      }
      break;
    case "blocked":
      if (active.automation) {
        finishCall(active, "idle", "Callback skipped · Do Not Call");
        break;
      }
      showNotice("This retailer is marked Do Not Call. Enable Demo override to simulate the call.");
      finishCall(active, "error", "Call blocked");
      break;
    case "error":
      if (active.automation && event.code === "CALLBACK_UNAVAILABLE") {
        finishCall(active, "idle", "Callback skipped · Unavailable");
        break;
      }
      showNotice(event.message);
      pauseAutoCallbacksAfterError(active);
      finishCall(active, "error", "Call unavailable");
      break;
    case "farewell_pending":
      active.farewell = true;
      disableMic(active, false);
      break;
    case "closing":
      disableMic(active, false);
      active.closingAfterPlayback = true;
      setConnection("ending", "Ending call…");
      endAfterPlayback(active);
      break;
    case "ended":
      if (event.reason === "upstream_closed") pauseAutoCallbacksAfterError(active);
      finishCall(active, "idle", {
        inactive: "Call ended · 5 minutes inactive",
        no_answer: "Call ended · No answer",
        call_limit: "Call ended · Time limit reached",
      }[event.reason] || "Call ended");
      if (event.callback?.next_attempt_at) {
        showNotice(`Callback retry scheduled for ${dateTime.format(new Date(event.callback.next_attempt_at))} IST.`);
      }
      break;
  }
}

function updateAutoCallbackStatus() {
  let message = autoCallbackMessage || "Keep this dashboard tab visible so callbacks can start.";
  if (autoCallbackMode) {
    if (!autoCallbackMode.ready) message = "Preparing browser audio…";
    else if (document.hidden) message = "Paused while this tab is in the background.";
    else if (call?.automation) message = `Automatic callback for ${call.callbackRetailerName}.`;
    else if (call) message = "Waiting for the current call to end.";
    else if (autoCallbackMode.audio.state !== "running") message = "Browser audio is paused. Turn the setting off and on to resume.";
    else message = "Waiting for a due callback.";
  }
  if (autoCallbackStatus.textContent !== message) autoCallbackStatus.textContent = message;
}

function stopAutoCallbacks(message = "") {
  const mode = autoCallbackMode;
  autoCallbackMode = null;
  autoCallbackToggle.checked = false;
  autoCallbackMessage = message;
  if (mode && mode.audio !== call?.audio) void mode.audio.close().catch(() => {});
  updateAutoCallbackStatus();
}

function pauseAutoCallbacksAfterError(active) {
  if (active.automation && active.automation === autoCallbackMode) {
    stopAutoCallbacks("Automatic callbacks paused after a call error. Enable them again to retry.");
  }
}

async function armAutoCallbacks() {
  let mode;
  try {
    const audio = new AudioContext();
    mode = { audio, ready: false };
    autoCallbackMode = mode;
    autoCallbackMessage = "";
    updateAutoCallbackStatus();
    await audio.resume();
  } catch {
    if (!mode || autoCallbackMode === mode) stopAutoCallbacks("Browser audio is unavailable. Enable automatic callbacks again to retry.");
    return;
  }
  if (autoCallbackMode !== mode) return;
  mode.ready = true;
  updateAutoCallbackStatus();
  refreshCallingLists({ fresh: true });
}

function maybeStartAutoCallback() {
  const mode = autoCallbackMode;
  if (!mode?.ready || mode.audio.state !== "running" || call || document.hidden) return;
  const next = callbackRows.find((callback) =>
    callback.availability === "ready" && retailers.has(callback.retailer_id)
  );
  if (!next) return;
  retailer.value = next.retailer_id;
  void changeRetailer({ fetchBrief: false });
  startCall(next, false, false, mode);
}

function startCall(callback = null, preview = false, fromPlan = false, automation = null) {
  if (call || (!callback && !fromPlan && start.disabled)) return;
  briefRequest?.abort();
  showNotice();
  byId("callback-receipt").hidden = true;
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  let socket;
  try {
    socket = new WebSocket(`${scheme}://${location.host}/ws/call`);
  } catch {
    pauseAutoCallbacksAfterError({ automation });
    showNotice("Could not connect to the call server.");
    setConnection("error", "Connection failed");
    return;
  }
  socket.binaryType = "arraybuffer";
  const active = {
    socket, sources: new Set(), playAt: 0, micRequest: 0, micEnabled: true, audio: null,
    callbackId: callback?.callback_id, callbackRetailerName: callback?.retailer_name, callbackPreview: preview,
    automation,
  };
  call = active;
  setConnection("connecting", "Opening call…");
  try {
    active.audio = automation?.audio ?? new AudioContext();
    if (!automation) void active.audio.resume().catch(() => setSound(active));
  } catch {
    showNotice("Browser audio is unavailable. You can continue using text.");
  }
  const selection = { retailer_id: retailer.value, demo_override: override.checked };
  if (callback) {
    selection.callback_id = callback.callback_id;
    if (preview) selection.callback_preview = true;
  }
  if (fromPlan) selection.planned_call = true;
  socket.addEventListener("open", () => {
    if (call === active) sendEvent(active, { type: "start", ...selection });
  });
  socket.addEventListener("message", ({ data }) => {
    if (call !== active) return;
    if (typeof data === "string") handleEvent(active, JSON.parse(data));
    else if (!document.hidden && connection.dataset.state === "live") playAudio(active, data);
  });
  socket.addEventListener("error", () => {
    if (call !== active) return;
    showNotice("Could not connect to the call server.");
    pauseAutoCallbacksAfterError(active);
    finishCall(active, "error", "Connection failed");
  });
  socket.addEventListener("close", (event) => {
    if (call !== active) return;
    if (!event.wasClean) showNotice("The call connection closed unexpectedly.");
    pauseAutoCallbacksAfterError(active);
    finishCall(active, event.wasClean ? "idle" : "error", "Call ended");
  });
}

function updateDailyCallButtons() {
  for (const button of byId("daily-calls-list").querySelectorAll("button[data-retailer-id]")) {
    button.disabled = Boolean(call) || dailyCallsFailed || !retailers.has(button.dataset.retailerId);
  }
}

const istClock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function withinWindowNow(window) {
  const [start, end] = window.split("-");
  const now = istClock.format(new Date());
  return start <= now && now < end;
}

// A planned outbound call can also be placed before its planned slot while the retailer is inside
// their calling window and the distributor is not at its call limit; the server checks this again.
function canCallNow(item) {
  return item.kind === "outbound" && item.status !== "ready" && !item.distributor_paced
    && withinWindowNow(item.calling_window_ist);
}

function startDailyCall(item) {
  const startable = item.status === "ready" || canCallNow(item);
  if (call || dailyCallsFailed || !startable || !retailers.has(item.retailer_id)) return;
  if (item.kind === "callback" && !item.callback_id) return;
  retailer.value = item.retailer_id;
  void changeRetailer();
  const heading = byId("call-heading");
  heading.focus({ preventScroll: true });
  heading.scrollIntoView({ block: "start" });
  startCall(item.kind === "callback" ? item : null, false, item.kind === "outbound");
}

function dailyCallRow(item) {
  const row = node("li", "", "daily-call-row");
  const copy = document.createElement("div");
  const isCallback = item.kind === "callback";
  const kind = node("span", isCallback ? "Callback" : "Outbound", "daily-call-kind");
  kind.dataset.kind = item.kind;
  copy.append(node("strong", item.retailer_name), kind);
  const scheduled = node("time", `${callTime.format(new Date(item.planned_at))} IST`);
  scheduled.dateTime = item.planned_at;
  const detail = node("p", "", "daily-call-detail");
  detail.append(scheduled, ` · ${item.reason}`);
  if (item.attempt_count > 0) detail.append(` · ${item.answered_count} of ${item.attempt_count} answered in this slot`);
  copy.append(detail, node("p", [
    item.retailer_id, item.distributor_id, item.preferred_language, `${item.calling_window_ist} IST`,
  ].join(" · "), "daily-call-meta"));
  row.append(copy);
  const ready = item.status === "ready" && (!isCallback || item.callback_id);
  if (ready || canCallNow(item)) {
    const label = isCallback ? "Start callback" : ready ? "Start call" : "Call now";
    const button = node("button", label, "primary");
    button.type = "button";
    button.dataset.retailerId = item.retailer_id;
    button.setAttribute("aria-label", `${label} for ${item.retailer_name}`);
    if (!ready) button.classList.remove("primary");
    button.addEventListener("click", () => startDailyCall(item));
    row.append(button);
    // Clicking anywhere on the row places the call, not only the button.
    row.classList.add("daily-call-ready");
    row.addEventListener("click", (event) => {
      if (!event.target.closest("button")) startDailyCall(item);
    });
  }
  return row;
}

function renderDailyCalls(plan) {
  const status = byId("daily-calls-status");
  status.textContent = plan.items.length
    ? "" : "No calls are planned for today. Check Callbacks or choose a retailer manually.";
  status.hidden = Boolean(plan.items.length);
  const dateLabel = byId("daily-calls-date");
  dateLabel.dateTime = plan.date_ist;
  dateLabel.textContent = callDate.format(new Date(`${plan.date_ist}T00:00:00+05:30`));
  dateLabel.hidden = false;

  const signature = JSON.stringify([plan.date_ist, plan.items.map((item) => ({
    ...item, planned_at: item.planned_at.slice(0, 16),
  }))]);
  if (dailyCallsSignature === signature) return;
  dailyCallsSignature = signature;
  const groups = [];
  for (const [label, ready] of [["Ready now", true], ["Later today", false]]) {
    const items = plan.items.filter((item) => (item.status === "ready") === ready);
    if (!items.length) continue;
    const group = node("div", "", "daily-calls-group");
    group.dataset.ready = String(ready);
    const heading = node("h3", `${label} (${items.length})`);
    heading.id = ready ? "daily-calls-ready" : "daily-calls-later";
    const list = document.createElement("ol");
    list.tabIndex = 0;
    list.setAttribute("aria-labelledby", heading.id);
    list.append(...items.map(dailyCallRow));
    group.append(heading, list);
    groups.push(group);
  }
  byId("daily-calls-list").replaceChildren(...groups);
}

async function refreshDailyCalls({ fresh = false } = {}) {
  if (dailyCallsRequest && !fresh) return;
  dailyCallsRequest?.abort();
  const request = new AbortController();
  dailyCallsRequest = request;
  const refresh = byId("daily-calls-refresh");
  refresh.disabled = true;
  try {
    const response = await fetch("/api/calls/today", { cache: "no-store", signal: request.signal });
    if (!response.ok) throw new Error("Daily call list unavailable");
    const plan = await response.json();
    if (dailyCallsRequest !== request) return;
    resetListRetry("daily");
    dailyCallsFailed = false;
    renderDailyCalls(plan);
    updateDailyCallButtons();
    scheduleCallingListRefresh(plan.refresh_after_ms);
  } catch {
    if (dailyCallsRequest !== request || request.signal.aborted) return;
    dailyCallsFailed = true;
    const status = byId("daily-calls-status");
    status.textContent = retryList("daily", refreshDailyCalls)
      ? "Could not load today’s calls. Trying again…" : "Could not load today’s calls. Refresh to try again.";
    status.hidden = false;
    updateDailyCallButtons();
  } finally {
    if (dailyCallsRequest === request) {
      dailyCallsRequest = null;
      refresh.disabled = false;
    }
  }
}

async function refreshCallbacks({ fresh = false } = {}) {
  if (callbackRequest && !fresh) return;
  callbackRequest?.abort();
  const request = new AbortController();
  callbackRequest = request;
  try {
    const response = await fetch(fresh ? "/api/callbacks?fresh=true" : "/api/callbacks", {
      cache: "no-store", signal: request.signal,
    });
    if (!response.ok) throw new Error("Callback request failed");
    const callbacks = await response.json();
    if (callbackRequest !== request) return;
    resetListRetry("callbacks");
    callbackRows = callbacks;
    renderCallbacks();
    maybeStartAutoCallback();
  } catch {
    if (callbackRequest !== request || request.signal.aborted) return;
    callbackQueueSignature = null;
    const retrying = retryList("callbacks", refreshCallbacks);
    if (!callbackRows.length) empty(byId("callbacks"), retrying
      ? "Could not load callbacks. Trying again…" : "Could not load callbacks. Use Refresh in Today’s calls to retry.");
  } finally {
    if (callbackRequest === request) callbackRequest = null;
  }
}

function resetListRetry(name) {
  const state = listRetries[name];
  clearTimeout(state.timer);
  state.attempts = 0;
}

function retryList(name, refresh) {
  const state = listRetries[name];
  clearTimeout(state.timer);
  if (document.hidden || state.attempts >= 3) return false;
  const delay = 1000 * 2 ** state.attempts++;
  state.timer = setTimeout(() => void refresh({ fresh: true }), delay);
  return true;
}

function refreshCallingLists({ fresh = false, announce = false } = {}) {
  if (announce) callingListUpdates?.postMessage("changed");
  if (document.hidden) return;
  void refreshCallbacks({ fresh });
  void refreshDailyCalls({ fresh });
}

function scheduleCallingListRefresh(delayMs) {
  clearTimeout(callingListTimer);
  if (document.hidden || !Number.isFinite(delayMs) || delayMs <= 0) return;
  callingListTimer = setTimeout(() => refreshCallingLists({ fresh: true }), Math.max(250, delayMs));
}

callingListUpdates?.addEventListener("message", ({ data }) => {
  if (data === "changed") refreshCallingLists({ fresh: true });
});

function renderCallbacks() {
  const query = byId("callback-search").value.trim().toLowerCase();
  const latest = snapshot.lastCallback?.callback_id;
  const callbacks = callbackRows.filter((row) =>
    [row.retailer_name, row.retailer_id, row.requested_time].join(" ").toLowerCase().includes(query)
  );
  if (latest) callbacks.sort((a, b) => Number(b.callback_id === latest) - Number(a.callback_id === latest));
  const signature = JSON.stringify([query, callbacks]);
  if (signature === callbackQueueSignature) return;
  callbackQueueSignature = signature;
  const target = byId("callbacks");
  byId("callback-heading").textContent = query
    ? `Callbacks (${callbacks.length} of ${callbackRows.length})` : `Callbacks (${callbackRows.length})`;
  if (!callbacks.length) {
    empty(target, query ? "No callbacks match your search." : "No callbacks have been saved.");
    return;
  }
  target.replaceChildren(...callbacks.map((callback) => {
    const row = node("div", "", "callback-row");
    const details = document.createElement("div");
    const status = statusLabels[callback.availability] || callback.status;
    details.append(
      node("strong", callback.retailer_name),
      node("span", status, `callback-status ${callback.availability === "ready" ? "ready" : ""}`),
      node("p", `${callback.requested_time} · ${callback.reason}`),
    );
    if (callback.next_attempt_at) {
      details.append(node("p", `Retry time ${dateTime.format(new Date(callback.next_attempt_at))} IST`));
    }
    row.append(details);
    const actions = node("div", "", "callback-controls");
    const due = callback.availability === "ready";
    const preview = ["ready", "scheduled", "retry_scheduled", "outside_window", "retailer_busy", "distributor_busy", "needs_time"].includes(callback.availability)
      && callback.status === "scheduled";
    const addCallButton = (label, isPreview) => {
      const button = node("button", label, isPreview ? "" : "primary");
      button.disabled = Boolean(call) || !retailers.has(callback.retailer_id);
      button.setAttribute("aria-label", `${label} for ${callback.retailer_name}`);
      button.addEventListener("click", () => {
        if (call) return;
        retailer.value = callback.retailer_id;
        void changeRetailer();
        startCall(callback, isPreview);
      });
      actions.append(button);
    };
    if (due) addCallButton("Start callback", false);
    if (preview) addCallButton("Preview call", true);
    if (callback.availability !== "in_progress") {
      const remove = node("button", "Delete");
      remove.dataset.delete = "";
      remove.setAttribute("aria-label", `Delete callback for ${callback.retailer_name}`);
      remove.addEventListener("click", () => void deleteCallback(callback, remove));
      actions.append(remove);
    }
    row.append(actions);
    return row;
  }));
}

autoCallbackToggle.addEventListener("change", () => {
  if (autoCallbackToggle.checked) void armAutoCallbacks();
  else stopAutoCallbacks();
});
byId("callback-search").addEventListener("input", renderCallbacks);

async function deleteCallback(callback, button) {
  if (!window.confirm(`Delete the callback for ${callback.retailer_name} at ${callback.requested_time}?`)) return;
  button.disabled = true;
  try {
    const response = await fetch(`/api/callbacks/${encodeURIComponent(callback.callback_id)}`, {
      method: "DELETE",
    });
    if (!response.ok && response.status !== 404) {
      const error = await response.json();
      throw new Error(error.detail || "Could not delete the callback.");
    }
    const receipt = byId("callback-receipt");
    if (snapshot.lastCallback?.callback_id === callback.callback_id) {
      snapshot.lastCallback = null;
      receipt.hidden = true;
      saveSnapshot();
    }
    if (outcomeKind === "callbacks") void refreshOutcomes();
    refreshCallingLists({ fresh: true, announce: true });
  } catch (error) {
    showNotice(error.message || "Could not delete the callback.");
  } finally {
    button.disabled = false;
  }
}

start.addEventListener("click", () => startCall());
byId("daily-calls-refresh").addEventListener("click", () => {
  resetListRetry("daily");
  resetListRetry("callbacks");
  refreshCallingLists({ fresh: true });
});

function endActiveCall(disposition) {
  const active = call;
  if (!active) return;
  if (connection.dataset.state !== "live") {
    finishCall(active, "idle", "Call ended");
    return;
  }
  disableMic(active, false);
  stopPlayback(active);
  sendEvent(active, disposition ? { type: "end", disposition } : { type: "end" });
  setConnection("ending", "Ending call…");
  active.endTimer = setTimeout(() => finishCall(active, "idle", "Call ended"), 1500);
}

end.addEventListener("click", () => endActiveCall());
noAnswer.addEventListener("click", () => endActiveCall("no_answer"));

mic.addEventListener("click", () => {
  if (!call) return;
  call.micEnabled = !(call.capture || call.micLoading);
  if (call.micEnabled) void enableMic(call);
  else disableMic(call, true);
});

byId("text-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (call && !send.disabled && text.value.trim()) {
    call.answered = true;
    noAnswer.hidden = true;
    sendEvent(call, { type: "text", text: text.value.trim() });
    text.value = "";
    snapshot.draft = "";
    saveSnapshot();
    text.focus();
  }
});

text.addEventListener("input", () => {
  snapshot.draft = text.value;
  saveSoon();
});
retailer.addEventListener("change", changeRetailer);
override.addEventListener("change", () => setConnection("idle", "Ready to start"));
window.addEventListener("pagehide", () => {
  saveSnapshot();
  clearTimeout(callingListTimer);
  resetListRetry("daily");
  resetListRetry("callbacks");
  if (call) finishCall(call, "idle", "Call ended", { leaving: true });
  stopAutoCallbacks();
});
document.addEventListener("visibilitychange", () => {
  const active = call;
  updateAutoCallbackStatus();
  if (!document.hidden) {
    refreshCallingLists();
    if (outcomesRequested) void refreshOutcomes();
    if (active && connection.dataset.state === "live") void enableMic(active);
    return;
  }
  clearTimeout(callingListTimer);
  resetListRetry("daily");
  resetListRetry("callbacks");
  if (!active) return;
  disableMic(active, true);
  stopPlayback(active);
  endAfterPlayback(active);
});
restoreView();
void loadRetailers();
refreshCallingLists();
if ("IntersectionObserver" in window) {
  const observer = new IntersectionObserver((entries) => {
    if (!entries.some((entry) => entry.isIntersecting)) return;
    observer.disconnect();
    if (!outcomesRequested) void refreshOutcomes();
  }, { rootMargin: "180px" });
  observer.observe(outcomeSection);
} else {
  void refreshOutcomes();
}
