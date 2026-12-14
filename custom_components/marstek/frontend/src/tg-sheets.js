/*
 * Telegram settings dialogs.
 *
 * openNotificationsSheet is the entry point opened from Device Settings; it
 * lists the master switch plus one row per detail, and the rows open the small
 * token, chat, threshold and repeat sheets below. Like the DoD/mode sheets they
 * only report what the user confirmed; the panel owns the websocket call.
 */
import { ICON_ARROW_RIGHT } from "./config.js";
import { openDialog } from "./dialog.js";
import { EMPTY, esc } from "./util.js";

/** Bot status shown on the Telegram row. */
export function tgBotText(bot) {
  if (!bot || !bot.has_token) return "Not configured";
  const name = bot.username ? `@${bot.username}` : "Token saved";
  if (bot.connected) return `${name} · Connected`;
  if (bot.error) return `${name} · Offline`;
  return `${name} · Connecting`;
}

/**
 * The low-battery level as one number ("80%"), matching the slider that edits
 * it. Older settings files can still hold several rows; the sheet opens on the
 * lowest enabled one (the level the repeat reminder keys off), so that is the
 * one the row reports instead of a joined list.
 */
export function tgThresholdText(device) {
  if (!device || !device.alerts_enabled) return "Off";
  const values = (device.thresholds || [])
    .filter((item) => item.enabled)
    .map((item) => Number(item.value))
    .filter((value) => Number.isInteger(value) && value >= 1 && value <= 100);
  return values.length ? `${values[values.length - 1]}%` : "Off";
}

/**
 * One-line state for the Notifications row in Device Settings; the panel
 * rewrites the text in place whenever a settings snapshot lands.
 */
export function notificationsSummary(snapshot) {
  if (!snapshot) return EMPTY;
  const bot = snapshot.bot || {};
  const device = snapshot.device || {};
  if (!bot.has_token) return "Not configured";
  if (device.alerts_enabled === false) return "Off";
  // A saved level is not a working alert: with every chat bound to another unit
  // the message would be dropped, so the row says what is actually missing.
  if (device.has_recipients === false) return "No chats";
  return tgThresholdText(device);
}

const footer = (saveLabel = "Save", extra = "") =>
  `<div class="mk-sheet-foot mk-tg-foot">${extra}` +
  `<button class="mk-ghost" type="button" data-tg-cancel>Cancel</button>` +
  `<button class="mk-primary" type="button" data-tg-save>${esc(saveLabel)}</button>` +
  `</div>` +
  `<div class="mk-tg-error" data-tg-error hidden></div>`;

const setError = (root, message) => {
  const el = root.querySelector("[data-tg-error]");
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
};

const setBusy = (root, busy) => {
  const save = root.querySelector("[data-tg-save]");
  const cancel = root.querySelector("[data-tg-cancel]");
  if (save) save.disabled = busy;
  if (cancel) cancel.disabled = busy;
};

const closeOnResult = (handle, root, result) => {
  if (result && result.ok) {
    handle.close();
    return true;
  }
  setError(root, (result && result.error) || "Could not save");
  return false;
};

/**
 * Bot token and the optional proxy. The stored token is never sent back to the
 * browser, so the token field always starts empty and the current state is
 * shown as text above it; the proxy is not secret and is pre-filled.
 */
export function openTgBotSheet({ root, snapshot, onSave }) {
  const bot = (snapshot && snapshot.bot) || {};
  const status = bot.has_token
    ? `${bot.username ? "@" + bot.username : "Token saved"}${
        bot.connected ? " · Connected" : bot.error ? " · " + bot.error : ""
      }`
    : "Not configured";

  const handle = openDialog({
    root,
    title: "Telegram bot",
    className: "mk-tg-dialog",
    body:
      `<div class="mk-tg-note">${esc(status)}</div>` +
      `<label class="mk-tg-field"><span>Bot token</span>` +
      `<input class="mk-tg-input" type="password" data-tg-token autocomplete="off" spellcheck="false" ` +
      `placeholder="${bot.has_token ? "Paste a new token to replace" : "Token from @BotFather"}"></label>` +
      `<div class="mk-tg-safety" role="note">` +
      `<span class="mk-tg-safety-title">Bot token safety</span>` +
      `A token works like a password. Anyone can use this token to control your ` +
      `bot, and your account will be held responsible if the bot violates the ` +
      `Telegram Terms of Service. If it leaks, revoke it in @BotFather.</div>` +
      `<label class="mk-tg-field"><span>Proxy (optional)</span>` +
      `<input class="mk-tg-input" type="text" data-tg-proxy-input autocomplete="off" spellcheck="false" ` +
      `value="${esc(bot.proxy || "")}" placeholder="http://192.168.1.5:7890"></label>` +
      `<div class="mk-tg-note">Leave the proxy empty to connect directly. Use it when Home Assistant cannot reach api.telegram.org.</div>` +
      footer(
        "Save",
        bot.has_token
          ? `<button class="mk-ghost" type="button" data-tg-remove>Remove token</button>`
          : ""
      ),
  });
  const el = handle.el;

  const proxyValue = () => {
    const input = el.querySelector("[data-tg-proxy-input]");
    return String((input && input.value) || "").trim();
  };

  el.querySelector("[data-tg-cancel]").addEventListener("click", handle.close);
  el.querySelector("[data-tg-remove]")?.addEventListener("click", async () => {
    setBusy(el, true);
    const result = await onSave({ token: "", proxy: proxyValue() });
    setBusy(el, false);
    closeOnResult(handle, el, result);
  });
  el.querySelector("[data-tg-save]").addEventListener("click", async () => {
    const input = el.querySelector("[data-tg-token]");
    const token = String(input.value || "").trim();
    if (!token && !bot.has_token) {
      setError(el, "Paste the token from @BotFather.");
      input.focus();
      return;
    }
    setBusy(el, true);
    // Without a token the request only changes the proxy; the stored token
    // stays as it is because the field is absent from the payload.
    const proxy = proxyValue();
    const result = await onSave(token ? { token, proxy } : { proxy });
    setBusy(el, false);
    closeOnResult(handle, el, result);
  });
  el.querySelector(bot.has_token ? "[data-tg-proxy-input]" : "[data-tg-token]")?.focus();
}

/**
 * Ask before a chat that already belongs to another device is adopted here.
 *
 * A chat is bound to exactly one unit, so adding it under a second device
 * silently moves it and takes that unit's alerts and /energy chart with it.
 * That is a destructive change, so it is confirmed instead of happening on
 * Save.
 */
const confirmChatMove = ({ root, chatId, ownerName, deviceName, onConfirm }) => {
  const handle = openDialog({
    root,
    title: "Move chat",
    className: "mk-tg-dialog",
    body:
      `<div class="mk-tg-note">Chat ${chatId} is already bound to ${esc(ownerName)}. ` +
      `Adding it here moves it off that device: its alerts and /energy chart ` +
      `switch to ${esc(deviceName || "this device")}.</div>` +
      `<div class="mk-sheet-foot mk-tg-foot">` +
      `<button class="mk-ghost" type="button" data-tg-cancel>Cancel</button>` +
      `<button class="mk-primary" type="button" data-tg-confirm>Move here</button>` +
      `</div>`,
  });
  handle.el.querySelector("[data-tg-cancel]").addEventListener("click", handle.close);
  handle.el.querySelector("[data-tg-confirm]").addEventListener("click", () => {
    handle.close();
    onConfirm();
  });
};

/**
 * Chat allow-list for one device, with the chats the bot has already seen but
 * not approved. A chat is bound to the device it is approved under: its alerts
 * and /energy chart follow that unit, so two devices never mix.
 */
export function openTgChatsSheet({
  root,
  snapshot,
  deviceName,
  deviceNameOf = (id) => String(id).slice(0, 8),
  onSave,
}) {
  const bot = (snapshot && snapshot.bot) || {};
  const device = (snapshot && snapshot.device) || {};
  const deviceId = String(device.device_id || "");
  // Rows without a device are legacy/unassigned: keep them visible here so
  // saving adopts them into this device instead of hiding them.
  let chats = (bot.chats || [])
    .filter((chat) => !chat.device_id || chat.device_id === deviceId)
    .map((chat) => ({ id: chat.id, name: chat.name || "" }));
  let pending = (bot.pending_chats || []).map((chat) => ({
    id: chat.id,
    name: chat.name || "",
  }));

  const body =
    `<div class="mk-tg-note">${
      deviceName
        ? `These chats get the low-battery alerts for ${esc(deviceName)} and /energy charts the same unit.`
        : "These chats get this device's low-battery alerts and /energy chart."
    }</div>` +
    `<div class="mk-tg-list" data-tg-list></div>` +
    `<div class="mk-tg-add">` +
    `<input class="mk-tg-input" type="text" inputmode="numeric" data-tg-chat-input placeholder="Add a chat id">` +
    `<button class="mk-ghost" type="button" data-tg-chat-add>Add</button>` +
    `</div>` +
    `<div class="mk-tg-note mk-tg-pending-title">Detected chats</div>` +
    `<div class="mk-tg-list" data-tg-pending></div>` +
    footer();

  const handle = openDialog({
    root,
    title: "Chat IDs",
    className: "mk-tg-dialog",
    body,
  });
  const el = handle.el;

  const draw = () => {
    const list = el.querySelector("[data-tg-list]");
    list.innerHTML = chats.length
      ? chats
          .map(
            (chat) =>
              `<div class="mk-tg-item"><span><span class="mk-tg-item-id">${chat.id}</span>` +
              (chat.name ? `<span class="mk-tg-item-name">${esc(chat.name)}</span>` : "") +
              `</span><button class="mk-tg-remove" type="button" data-tg-chat-remove="${chat.id}">Remove</button></div>`
          )
          .join("")
      : `<div class="mk-tg-empty">No chats yet. Send /start to the bot, then approve it below.</div>`;

    const pendingEl = el.querySelector("[data-tg-pending]");
    const known = new Set(chats.map((chat) => chat.id));
    const rows = pending.filter((chat) => !known.has(chat.id));
    pendingEl.innerHTML = rows.length
      ? rows
          .map(
            (chat) =>
              `<div class="mk-tg-item"><span><span class="mk-tg-item-id">${chat.id}</span>` +
              (chat.name ? `<span class="mk-tg-item-name">${esc(chat.name)}</span>` : "") +
              `</span><button class="mk-primary" type="button" data-tg-chat-approve="${chat.id}">Allow</button></div>`
          )
          .join("")
      : `<div class="mk-tg-empty">No new chats.</div>`;
  };

  const addChat = (id, name = "") => {
    if (!Number.isFinite(id) || id === 0 || chats.some((chat) => chat.id === id)) return;
    chats = [...chats, { id, name }];
    draw();
  };

  el.querySelector("[data-tg-list]").addEventListener("click", (event) => {
    const button = event.target.closest("[data-tg-chat-remove]");
    if (!button) return;
    const id = Number(button.dataset.tgChatRemove);
    chats = chats.filter((chat) => chat.id !== id);
    draw();
  });

  el.querySelector("[data-tg-pending]").addEventListener("click", (event) => {
    const button = event.target.closest("[data-tg-chat-approve]");
    if (!button) return;
    const id = Number(button.dataset.tgChatApprove);
    const found = pending.find((chat) => chat.id === id);
    addChat(id, found ? found.name : "");
  });

  el.querySelector("[data-tg-chat-add]").addEventListener("click", () => {
    const input = el.querySelector("[data-tg-chat-input]");
    const id = Number(String(input.value || "").trim());
    if (!Number.isInteger(id) || id === 0) {
      setError(el, "Enter a numeric chat id.");
      return;
    }
    if (chats.some((chat) => chat.id === id)) {
      setError(el, "That chat is already in the list.");
      return;
    }
    const owner = (bot.chats || []).find(
      (chat) => chat.id === id && chat.device_id && chat.device_id !== deviceId
    );
    const commit = () => {
      setError(el, "");
      addChat(id, owner ? owner.name || "" : "");
      input.value = "";
    };
    if (owner) {
      confirmChatMove({
        root,
        chatId: id,
        ownerName: deviceNameOf(owner.device_id),
        deviceName,
        onConfirm: commit,
      });
      return;
    }
    commit();
  });

  el.querySelector("[data-tg-cancel]").addEventListener("click", handle.close);
  el.querySelector("[data-tg-save]").addEventListener("click", async () => {
    setBusy(el, true);
    const result = await onSave({ chats: chats.map((chat) => chat.id) });
    setBusy(el, false);
    closeOnResult(handle, el, result);
  });
  draw();
}

/**
 * Low battery level, set with one slider instead of a checkbox grid. The store
 * still keeps a list of ``{value, enabled}`` rows, so saving collapses it to the
 * single row the knob is on. Existing multi-level settings open on their lowest
 * enabled level -- the one the repeat reminder already keys off.
 *
 * The rail is the DoD sheet's (``mk-dod-*``), recoloured for a single filled
 * level: drag, click anywhere on the rail, or use the arrow keys.
 */
const LEVEL_MIN = 1;
const LEVEL_MAX = 100;

const clamp = (value, lo, hi) => Math.min(hi, Math.max(lo, value));

export function openTgAlertsSheet({ root, snapshot, onSave }) {
  const device = (snapshot && snapshot.device) || {};
  const enabled = (device.thresholds || [])
    .filter((row) => row.enabled)
    .map((row) => Number(row.value))
    .filter(
      (value) =>
        Number.isInteger(value) && value >= LEVEL_MIN && value <= LEVEL_MAX
    );
  const start = enabled.length ? enabled[enabled.length - 1] : 20;

  const handle = openDialog({
    root,
    title: "Low battery alerts",
    className: "mk-tg-dialog",
    body:
      `<div class="mk-tg-level">` +
      `<div class="mk-tg-level-value"><span data-tg-level>${start}</span><span class="mk-tg-level-unit">%</span></div>` +
      `<div class="mk-tg-level-caption">Alert when the battery drops past this level</div>` +
      `<div class="mk-dod-slider">` +
      `<div class="mk-dod-track" role="slider" tabindex="0" aria-label="Low battery level"` +
      ` style="--dod-ratio:${start / LEVEL_MAX}"` +
      ` aria-valuemin="${LEVEL_MIN}" aria-valuemax="${LEVEL_MAX}"` +
      ` aria-valuenow="${start}" aria-valuetext="${start}%">` +
      `<span class="mk-dod-rail" aria-hidden="true">` +
      `<span class="mk-dod-rail-dod"></span>` +
      `</span>` +
      `<span class="mk-dod-knob" aria-hidden="true">` +
      `<span class="mk-dod-bubble" data-tg-bubble>${start}%</span>` +
      `</span>` +
      `</div>` +
      `<div class="mk-dod-scale"><span>${LEVEL_MIN}%</span><span>${LEVEL_MAX}%</span></div>` +
      `</div>` +
      `<p class="mk-tg-level-note">Fires once on the way down, then repeats while the battery stays below it.</p>` +
      `</div>` +
      footer(),
  });
  const el = handle.el;
  const track = el.querySelector(".mk-dod-track");
  const valueText = el.querySelector("[data-tg-level]");
  const bubble = el.querySelector("[data-tg-bubble]");

  let current = start;

  /** One value drives every read-out, so the number, the fill and the knob can
   * never disagree. `visual` overrides the paint ratio only, which lets the
   * thumb track the pointer between two integer levels while the label shows
   * the level it will snap to. */
  const paint = (next, visual = null) => {
    current = clamp(Math.round(next), LEVEL_MIN, LEVEL_MAX);
    const ratio = current / LEVEL_MAX;
    const shown = visual === null ? ratio : visual;
    track.style.setProperty("--dod-fill", String(shown));
    track.style.setProperty("--dod-ratio", String(shown));
    valueText.textContent = String(current);
    bubble.textContent = `${current}%`;
    track.setAttribute("aria-valuenow", String(current));
    track.setAttribute("aria-valuetext", `${current}%`);
  };

  const pointerRatio = (clientX) => {
    const rect = track.getBoundingClientRect();
    if (!rect.width) return null;
    return clamp((clientX - rect.left) / rect.width, 0, 1);
  };

  const follow = (clientX) => {
    const ratio = pointerRatio(clientX);
    if (ratio === null) return;
    paint(ratio * LEVEL_MAX, ratio);
  };

  let dragging = false;
  track.addEventListener("pointerdown", (event) => {
    dragging = true;
    track.classList.add("is-active");
    track.setPointerCapture?.(event.pointerId);
    track.focus();
    follow(event.clientX);
    event.preventDefault();
  });
  track.addEventListener("pointermove", (event) => {
    if (dragging) follow(event.clientX);
  });
  const stopDrag = (event) => {
    if (dragging) {
      dragging = false;
      track.releasePointerCapture?.(event.pointerId);
    }
    // Drop `is-active` first: that re-enables the knob transition, so letting
    // go between two levels slides the thumb onto the chosen one.
    track.classList.remove("is-active");
    paint(current);
  };
  track.addEventListener("pointerup", stopDrag);
  track.addEventListener("pointercancel", stopDrag);

  const KEYS = {
    ArrowLeft: -1,
    ArrowDown: -1,
    ArrowRight: 1,
    ArrowUp: 1,
    PageDown: -10,
    PageUp: 10,
  };
  track.addEventListener("keydown", (event) => {
    if (event.key in KEYS) {
      event.preventDefault();
      paint(current + KEYS[event.key]);
    } else if (event.key === "Home") {
      event.preventDefault();
      paint(LEVEL_MIN);
    } else if (event.key === "End") {
      event.preventDefault();
      paint(LEVEL_MAX);
    }
  });

  el.querySelector("[data-tg-cancel]").addEventListener("click", handle.close);
  el.querySelector("[data-tg-save]").addEventListener("click", async () => {
    setBusy(el, true);
    const result = await onSave({
      thresholds: [{ value: current, enabled: true }],
    });
    setBusy(el, false);
    closeOnResult(handle, el, result);
  });
  paint(start);
}

/** Repeat interval in minutes; 0 turns the reminder off. */
export function openTgRepeatSheet({ root, value, onSave }) {
  const handle = openDialog({
    root,
    title: "Repeat reminder",
    className: "mk-tg-dialog",
    body:
      `<div class="mk-tg-note">How often the alert repeats while the battery stays below the level.</div>` +
      `<div class="mk-tg-row2"><input class="mk-tg-input mk-tg-soc" type="number" min="0" max="1440" step="1" ` +
      `data-tg-repeat value="${Number(value) || 0}"><span class="mk-tg-unit">min</span></div>` +
      footer(),
  });
  const el = handle.el;
  el.querySelector("[data-tg-cancel]").addEventListener("click", handle.close);
  el.querySelector("[data-tg-save]").addEventListener("click", async () => {
    const minutes = Number(el.querySelector("[data-tg-repeat]").value);
    if (!Number.isInteger(minutes) || minutes < 0 || minutes > 1440) {
      setError(el, "Enter a whole number between 0 and 1440.");
      return;
    }
    setBusy(el, true);
    const result = await onSave(minutes);
    setBusy(el, false);
    closeOnResult(handle, el, result);
  });
}

/* --- notification settings dialog ---------------------------------------- */

const switchRow = (label, attr, on) =>
  `<div class="mk-row"><span class="mk-row-k">${esc(label)}</span>` +
  `<div class="mk-switch${on ? " on" : ""}" role="switch" aria-checked="${on}" tabindex="0" ` +
  `data-tg-${attr}></div></div>`;

const linkRow = (label, value, attr) =>
  `<div class="mk-row mk-tg-row" data-tg-${attr} role="button" tabindex="0" aria-haspopup="dialog">` +
  `<span class="mk-row-k">${esc(label)}</span>` +
  `<span class="mk-row-v">${esc(value)}<span class="mk-row-chev" aria-hidden="true">${ICON_ARROW_RIGHT}</span></span>` +
  `</div>`;

const fireOnRow = (el, fn) => {
  if (!el) return;
  el.addEventListener("click", fn);
  el.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    fn();
  });
};

/**
 * The whole notification setup in one popup: master switch, bot token/proxy,
 * chat allow-list, thresholds, the discharge-only filter, the repeat interval
 * and the test button. Saves happen immediately and redraw the list from the
 * snapshot the server returns, so the popup never shows a stale number.
 *
 * @param {object} opts
 * @param {HTMLElement} opts.root mount point for this and the nested sheets
 * @param {object|null} opts.snapshot `marstek/telegram/get` payload
 * @param {string} [opts.deviceName] label used by the chat sheet
 * @param {(deviceId: string) => string} [opts.deviceNameOf] name of another
 *   device, used when a chat is about to be moved off it
 * @param {(patch: object) => Promise<{ok: boolean, error?: string, snapshot?: object}>} opts.onSave
 * @param {() => Promise<void>} opts.onTest sends one test message
 * @returns {{el: HTMLElement, close: () => void}}
 */
export function openNotificationsSheet({
  root,
  snapshot,
  deviceName = "",
  deviceNameOf,
  onSave,
  onTest,
}) {
  let current = snapshot || {};

  const handle = openDialog({
    root,
    title: "Notifications",
    className: "mk-tg-dialog",
    body:
      // A one-line reminder on the way in; the full BotFather warning lives
      // where the token is actually pasted (openTgBotSheet).
      `<div class="mk-tg-note">Anyone who has your bot token can control the ` +
      `bot. Tokens are stored in Home Assistant and never shown again.</div>` +
      `<div data-tg-settings></div>` +
      `<div class="mk-sheet-foot mk-tg-foot">` +
      `<button class="mk-ghost" type="button" data-tg-done>Done</button></div>` +
      `<div class="mk-tg-error" data-tg-error hidden></div>`,
  });
  const el = handle.el;
  const slot = el.querySelector("[data-tg-settings]");

  const save = async (patch) => {
    setError(el, "");
    const result = await onSave(patch);
    if (result && result.ok) {
      if (result.snapshot) current = result.snapshot;
      draw();
    } else {
      setError(el, (result && result.error) || "Could not save");
    }
    return result;
  };

  const draw = () => {
    const bot = current.bot || {};
    const device = current.device || {};
    const deviceId = String(device.device_id || "");
    // Only this device's chats count: the others belong to another unit.
    const chats = (bot.chats || []).filter(
      (chat) => !chat.device_id || chat.device_id === deviceId
    ).length;
    const pending = (bot.pending_chats || []).length;
    const on = device.alerts_enabled !== false;
    const only = device.only_discharging !== false;
    const repeat = Number.isFinite(device.repeat_minutes) ? device.repeat_minutes : 15;
    const canTest = Boolean(bot.has_token && chats);

    slot.innerHTML =
      `<div class="mk-tg-settings">` +
      switchRow("Low battery alerts", "enabled", on) +
      linkRow("Telegram bot", tgBotText(bot), "bot") +
      linkRow("Telegram proxy", bot.proxy || "Direct", "proxy") +
      linkRow(
        "Chat IDs",
        `${chats} authorized${pending ? ` · ${pending} pending` : ""}`,
        "chats"
      ) +
      linkRow("Low battery", tgThresholdText(device), "alerts") +
      switchRow("Only when discharging", "toggle", only) +
      linkRow("Repeat every", repeat > 0 ? `${repeat} min` : "Off", "repeat") +
      `<div class="mk-row mk-row--tall"><span class="mk-row-k">Test message</span>` +
      `<button class="mk-primary" type="button" data-tg-test${canTest ? "" : " disabled"}>Send</button></div>` +
      `</div>`;

    const openBot = () =>
      openTgBotSheet({ root, snapshot: current, onSave: (patch) => save({ bot: patch }) });
    fireOnRow(slot.querySelector("[data-tg-bot]"), openBot);
    fireOnRow(slot.querySelector("[data-tg-proxy]"), openBot);

    fireOnRow(slot.querySelector("[data-tg-chats]"), () =>
      openTgChatsSheet({
        root,
        snapshot: current,
        deviceName,
        deviceNameOf,
        onSave: ({ chats: ids }) => save({ bot: { chats: ids } }),
      })
    );
    fireOnRow(slot.querySelector("[data-tg-alerts]"), () =>
      openTgAlertsSheet({
        root,
        snapshot: current,
        onSave: ({ thresholds }) => save({ alerts: { thresholds } }),
      })
    );
    fireOnRow(slot.querySelector("[data-tg-repeat]"), () =>
      openTgRepeatSheet({
        root,
        value: repeat,
        onSave: (minutes) => save({ alerts: { repeat_minutes: minutes } }),
      })
    );

    const enabled = slot.querySelector("[data-tg-enabled]");
    fireOnRow(enabled, async () => {
      const next = !enabled.classList.contains("on");
      enabled.classList.toggle("on", next);
      enabled.setAttribute("aria-checked", String(next));
      const result = await save({ alerts: { alerts_enabled: next } });
      if (!result || !result.ok) {
        enabled.classList.toggle("on", !next);
        enabled.setAttribute("aria-checked", String(!next));
      }
    });

    const onlyEl = slot.querySelector("[data-tg-toggle]");
    fireOnRow(onlyEl, async () => {
      const next = !onlyEl.classList.contains("on");
      onlyEl.classList.toggle("on", next);
      onlyEl.setAttribute("aria-checked", String(next));
      const result = await save({ alerts: { only_discharging: next } });
      if (!result || !result.ok) {
        onlyEl.classList.toggle("on", !next);
        onlyEl.setAttribute("aria-checked", String(!next));
      }
    });

    const test = slot.querySelector("[data-tg-test]");
    if (test) {
      test.addEventListener("click", async () => {
        test.disabled = true;
        try {
          await onTest();
        } finally {
          test.disabled = false;
        }
      });
    }
  };

  el.querySelector("[data-tg-done]").addEventListener("click", handle.close);
  draw();
  return handle;
}

