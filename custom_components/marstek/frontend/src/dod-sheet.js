/*
 * Depth of Discharge sheet: the slider behind the Depth of Discharge row.
 *
 * An 800x281 card — title left, close right, the
 * two read-outs (discharge capacity / backup reserve) split by a hairline, a
 * two-tone rail whose knob sits on the DoD boundary, then Reset + Confirm.
 * Backup reserve is not an entity of its own: it is 100 - DoD, so both numbers
 * move together as the knob is dragged.
 *
 * The rail follows the app's slider (DischargeDepthControl.vue): it always spans
 * 0-100%, the value is clamped to the entity bounds, and the thumb can still be
 * dragged into the dead 0-30 / 88-100 stretch -- the two-tone split travels with
 * it and the read-outs stay on the bound while it is held, then everything
 * springs back on release. A bubble with the current value rides the thumb.
 *
 * Like mode-sheet.js this module only reports what the user confirmed; the
 * panel owns the hass call and reads the range off the number entity.
 */
import { openDialog } from "./dialog.js";
import { esc } from "./util.js";

/** Shown under the rail. The firmware caps the depth when an external battery
 * pack is attached; there is no entity that
 * reports the cap, so the sentence stays as static copy. */
const NOTE_88 =
  "The maximum discharge capacity is 88% when you have an external battery pack.";
const NOTE_90 =
  "The maximum discharge capacity is 90% when you have an external battery pack.";

/** The rail always reads 0-100%, the way the app's slider does: the value is
 * clamped to the entity's bounds, so the knob stops short of the ends instead
 * of compressing the whole scale into min-max. */
const RANGE_MAX = 100;

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

/**
 * @param {object} opts
 * @param {HTMLElement} opts.root mount point for the dialog
 * @param {number} opts.value depth the device reports right now
 * @param {number} [opts.min] entity lower bound
 * @param {number} [opts.max] entity upper bound
 * @param {number} [opts.step] entity step
 * @param {(value: number) => void} opts.onConfirm
 */
export function openDodSheet({ root, value, min = 0, max = 100, step = 1, onConfirm }) {
  const lo = Math.round(min);
  const hi = Math.round(max);
  const start = clamp(Math.round(value), lo, hi);

  const body =
    `<div class="mk-dod-stats">` +
    `<div class="mk-dod-stat">` +
    `<div class="mk-dod-value mk-dod-value--dod"><span data-dod-value>${start}</span><span class="mk-dod-unit">%</span></div>` +
    `<div class="mk-dod-label">Discharge capacity</div>` +
    `</div>` +
    `<span class="mk-dod-split" aria-hidden="true"></span>` +
    `<div class="mk-dod-stat">` +
    `<div class="mk-dod-value mk-dod-value--reserve"><span data-reserve-value>${100 - start}</span><span class="mk-dod-unit">%</span></div>` +
    `<div class="mk-dod-label">Backup Reserve</div>` +
    `</div>` +
    `</div>` +
    `<div class="mk-dod-slider">` +
    `<div class="mk-dod-track" role="slider" tabindex="0" aria-label="Depth of Discharge"` +
    ` style="--dod-ratio:${start / RANGE_MAX}"` +
    ` aria-valuemin="${lo}" aria-valuemax="${hi}" aria-valuenow="${start}" aria-valuetext="${start}%">` +
    `<span class="mk-dod-rail" aria-hidden="true">` +
    `<span class="mk-dod-rail-dod" data-dod-rail></span>` +
    `</span>` +
    `<span class="mk-dod-knob" aria-hidden="true">` +
    `<span class="mk-dod-bubble" data-dod-bubble>${start}%</span>` +
    `</span>` +
    `</div>` +
    `<div class="mk-dod-scale"><span>0%</span><span>${RANGE_MAX}%</span></div>` +
    `</div>` +
    `<p class="mk-dod-note">${esc(hi === 88 ? NOTE_88 : NOTE_90)}</p>` +
    `<div class="mk-sheet-foot mk-dod-foot">` +
    `<button class="mk-ghost" type="button" data-dod-reset>Reset</button>` +
    `<button class="mk-primary" type="button" data-dod-confirm>Confirm</button>` +
    `</div>`;

  const dialog = openDialog({
    root,
    title: "Depth of Discharge",
    className: "mk-dod-dialog",
    body,
  });
  const card = dialog.el;
  const track = card.querySelector(".mk-dod-track");
  const dodText = card.querySelector("[data-dod-value]");
  const reserveText = card.querySelector("[data-reserve-value]");
  const bubble = card.querySelector("[data-dod-bubble]");

  let current = start;

  /** Paint the whole sheet from one value: both read-outs, the rail split and
   * the knob all derive from it, so they can never disagree while dragging.
   * The ratio is handed to CSS as a unitless custom property; the stylesheet
   * turns it into the knob centre and the fill width. `visual` overrides the
   * rail only, which is what lets the thumb and the two-tone split run past the
   * bounds while the pointer is held and settle back together on release. */
  const paint = (next, visual = null) => {
    current = clamp(next, lo, hi);
    const ratio = current / RANGE_MAX;
    const shown = visual === null ? ratio : visual;
    track.style.setProperty("--dod-fill", String(shown));
    track.style.setProperty("--dod-ratio", String(shown));
    dodText.textContent = String(current);
    reserveText.textContent = String(100 - current);
    bubble.textContent = `${current}%`;
    track.setAttribute("aria-valuenow", String(current));
    track.setAttribute("aria-valuetext", `${current}%`);
  };

  /** Pointer to value: the rail spans the full 0-100 scale and the result is
   * clamped to the entity bounds, the same rule the app applies. */
  const pointerRatio = (clientX) => {
    const rect = track.getBoundingClientRect();
    if (!rect.width) return null;
    return clamp((clientX - rect.left) / rect.width, 0, 1);
  };

  /** Follow the pointer: the value is clamped, the knob is not, so dragging
   * into the 0-30 or 88-100 stretch shows the thumb at the pointer with the
   * read-outs already stopped at the bound. */
  const follow = (clientX) => {
    const ratio = pointerRatio(clientX);
    if (ratio === null) return;
    const value = clamp(Math.round((ratio * RANGE_MAX) / step) * step, lo, hi);
    paint(value, ratio);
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
    // Drop `is-active` first: that is what re-enables the knob's transition, so
    // the repaint below slides the thumb home instead of teleporting it.
    track.classList.remove("is-active");
    paint(current);
  };
  track.addEventListener("pointerup", stopDrag);
  track.addEventListener("pointercancel", stopDrag);

  const KEYS = {
    ArrowLeft: -step,
    ArrowDown: -step,
    ArrowRight: step,
    ArrowUp: step,
    PageDown: -10,
    PageUp: 10,
  };
  track.addEventListener("keydown", (event) => {
    if (event.key in KEYS) {
      event.preventDefault();
      paint(current + KEYS[event.key]);
    } else if (event.key === "Home") {
      event.preventDefault();
      paint(lo);
    } else if (event.key === "End") {
      event.preventDefault();
      paint(hi);
    }
  });

  // Reset restores the depth the device reported when the sheet opened — not
  // the shipped default, which the panel has no way to know.
  card.querySelector("[data-dod-reset]").addEventListener("click", () => paint(start));

  card.querySelector("[data-dod-confirm]").addEventListener("click", () => {
    dialog.close();
    if (current !== start) onConfirm(current);
  });

  paint(start);
}
