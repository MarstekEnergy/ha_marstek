/*
 * Clock sheet: the row behind Device Time.
 *
 * Same 442px card as the power picker: one row per mode, then Sync now (write
 * HA local time immediately, the old inline button) and Confirm. The note
 * carries the time-zone caveat because Time.Set has no time zone field, so a
 * correction can move the device away from the wall clock its schedules are
 * meant for.
 *
 * It only reports what the user did; the panel owns the hass service calls.
 */
import { openDialog } from "./dialog.js";
import { esc } from "./util.js";

const MODES = [
  ["off", "Off"],
  ["setup", "On startup and reconnect"],
  ["daily", "Daily at 03:00"],
];

const choice = (value, label, current) =>
  `<label class="mk-clock-option mk-radio mk-radio--sm">` +
  `<input type="radio" name="mk-clock-mode" value="${esc(value)}"` +
  `${value === current ? " checked" : ""}>` +
  `<span class="mk-radio-dot" aria-hidden="true"></span>` +
  `<span class="mk-radio-label">${esc(label)}</span>` +
  `</label>`;

/**
 * @param {object} opts
 * @param {HTMLElement} opts.root mount point for the dialog
 * @param {string} [opts.current] mode stored in the config entry
 * @param {(mode: string) => void} opts.onConfirm
 * @param {() => void} [opts.onSync] write HA local time to the device now
 */
export function openClockSheet({ root, current = "off", onConfirm, onSync }) {
  const body =
    `<div class="mk-clock-options" role="radiogroup" aria-label="Clock Sync">` +
    MODES.map(([value, label]) => choice(value, label, current)).join("") +
    `</div>` +
    `<p class="mk-clock-note">The device stores no time zone. Only enable a ` +
    `correction when Home Assistant and the device run in the same time zone.</p>` +
    `<div class="mk-sheet-foot mk-clock-foot">` +
    (onSync ? `<button class="mk-ghost" type="button" data-clock-sync>Sync now</button>` : "") +
    `<button class="mk-primary" type="button" data-clock-confirm>Confirm</button>` +
    `</div>`;

  const dialog = openDialog({
    root,
    title: "Clock Sync",
    className: "mk-clock-dialog",
    body,
  });
  const card = dialog.el;

  // Sync now writes the clock without closing: the mode choice is still there
  // to confirm afterwards, and the panel's toast reports the result.
  const syncBtn = card.querySelector("[data-clock-sync]");
  if (syncBtn) syncBtn.addEventListener("click", () => onSync());

  card.querySelector("[data-clock-confirm]").addEventListener("click", () => {
    const picked = card.querySelector("input[name='mk-clock-mode']:checked");
    const mode = picked ? picked.value : current;
    dialog.close();
    if (mode && mode !== current) onConfirm(mode);
  });
}
