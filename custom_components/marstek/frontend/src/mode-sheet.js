/*
 * Work Mode sheet: the picker behind the read-only Work Mode row.
 *
 * Composes three pieces and keeps no state of its own:
 *   - dialog.js    modal chrome (overlay, title, close, focus handling)
 *   - modes.js     the mode catalogue
 *   - schedule.js  the Manual time-slot table
 *
 * It only reports what the user confirmed; the panel owns the hass call.
 */
import { openDialog } from "./dialog.js";
import { MODE_CHOICES } from "./modes.js";
import { firstProblem, renderSchedule, wireSchedule } from "./schedule.js";
import { esc, toast } from "./util.js";

/** The mode the device reports is also the one to highlight in the list. */
const highlightKey = (current) => current;

const choice = (mode, active) => {
  const disabled = mode.writable === false;
  return (
    `<label class="mk-radio${disabled ? " is-disabled" : ""}"` +
    `${disabled ? ' title="Configure this mode in the Marstek app"' : ""}>` +
    `<input type="radio" name="mk-work-mode" value="${esc(mode.value)}"` +
    `${mode.value === active ? " checked" : ""}${disabled ? " disabled" : ""}>` +
    `<span class="mk-radio-dot" aria-hidden="true"></span>` +
    `<span class="mk-radio-label">${esc(mode.label)}</span>` +
    `</label>`
  );
};

/**
 * @param {object} opts
 * @param {HTMLElement} opts.root mount point for the dialog
 * @param {string} opts.current mode the device reports right now
 * @param {Array<object>} [opts.rules] the device's Manual schedule, if known
 * @param {{ chargeMax?: number, dischargeMax?: number }} [opts.limits] power
 *   caps read from the Maximum Charge Power / Maximum Discharge Power settings
 * @param {(result: { mode: string, rules: Array<object> }) => void} opts.onConfirm
 */
export function openModeSheet({ root, current, rules = [], limits = {}, onConfirm }) {
  const active = highlightKey(current);

  const body =
    `<div class="mk-mode-choices" role="radiogroup" aria-label="Work mode">` +
    MODE_CHOICES.map((mode) => choice(mode, active)).join("") +
    `</div>` +
    `<div class="mk-schedule${active === "manual" ? "" : " is-hidden"}" data-schedule>` +
    renderSchedule(rules, limits) +
    `</div>` +
    `<div class="mk-sheet-foot">` +
    `<button class="mk-primary" type="button" data-confirm>Confirm</button>` +
    `</div>`;

  const dialog = openDialog({ root, title: "Mode", className: "mk-mode-dialog", body });
  const card = dialog.el;

  // The table belongs to Manual: it is shown only while that mode is picked.
  const schedule = card.querySelector("[data-schedule]");
  const table = wireSchedule(schedule.querySelector(".mk-mtable"), rules, limits);
  card.querySelectorAll("input[name='mk-work-mode']").forEach((input) => {
    input.addEventListener("change", () => {
      schedule.classList.toggle("is-hidden", input.value !== "manual");
    });
  });

  card.querySelector("[data-confirm]").addEventListener("click", () => {
    const picked = card.querySelector("input[name='mk-work-mode']:checked");
    const mode = picked ? picked.value : active;
    // Confirming may write any row of the table, so a row the user never put
    // back into read-only mode has to pass the same checks as one they did;
    // the sheet stays open so the offending row can be finished.
    if (mode === "manual") {
      // The row in edit mode has its own Confirm; the sheet's Confirm must not
      // write an edit that never went through it. Commit it first (same
      // validation as its own button) and only then check the whole table.
      if (!table.commitEditing()) return;
      const problem = firstProblem(rules, limits);
      if (problem) {
        toast(problem, "error");
        return;
      }
    }
    dialog.close();
    onConfirm({ mode, rules });
  });
}
