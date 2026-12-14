/*
 * Power select sheet: the watt picker behind the Maximum Discharge Power and
 * Maximum Charge Power rows.
 *
 * A 442x218 card, radius 16 — title left, close right, one 37px option row per
 * power version (8% grey fill, radius 8, 5px apart) and a single Confirm button
 * 24px from the right and bottom edges.
 *
 * The options are the select entity's own list: the integration narrows them
 * per model (see MarstekPowerVersionSelect), so the sheet never offers a watt
 * figure the device would reject. Like mode-sheet.js it only reports the picked
 * option; the panel owns the hass call.
 */
import { openDialog } from "./dialog.js";
import { esc } from "./util.js";

/** "2500" -> "2500 W", the same way the settings row prints the live value. */
const optionLabel = (option) => `${option} W`;

const choice = (option, current) =>
  `<label class="mk-pv-option mk-radio mk-radio--sm">` +
  `<input type="radio" name="mk-pv-option" value="${esc(option)}"` +
  `${option === current ? " checked" : ""}>` +
  `<span class="mk-radio-dot" aria-hidden="true"></span>` +
  `<span class="mk-radio-label">${esc(optionLabel(option))}</span>` +
  `</label>`;

/**
 * @param {object} opts
 * @param {HTMLElement} opts.root mount point for the dialog
 * @param {string[]} opts.options watt figures the device supports right now
 * @param {string} [opts.current] option the device reports
 * @param {string} [opts.title] dialog title, also the radio group label
 * @param {(option: string) => void} opts.onConfirm
 */
export function openPowerSheet({
  root,
  options,
  current = "",
  title = "Maximum Discharge Power",
  onConfirm,
}) {
  const body =
    `<div class="mk-pv-options" role="radiogroup" aria-label="${esc(title)}">` +
    options.map((option) => choice(option, current)).join("") +
    `</div>` +
    `<div class="mk-sheet-foot mk-pv-foot">` +
    `<button class="mk-primary" type="button" data-pv-confirm>Confirm</button>` +
    `</div>`;

  const dialog = openDialog({
    root,
    title,
    className: "mk-pv-dialog",
    body,
  });
  const card = dialog.el;

  // Confirm applies the pick in one step; the service call is the panel's.
  // Picking the value already in effect just closes the card.
  card.querySelector("[data-pv-confirm]").addEventListener("click", () => {
    const picked = card.querySelector("input[name='mk-pv-option']:checked");
    const option = picked ? picked.value : current;
    dialog.close();
    if (!option || option === current) return;
    onConfirm(option);
  });
}
