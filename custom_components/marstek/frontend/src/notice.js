/*
 * Warning notices: the "are you sure" step before a write that changes how the
 * unit behaves or takes it offline.
 *
 * The cards in this file share one shape from the design file — a 442px white
 * card, radius 16, a 32px red warning disc with a white exclamation mark, the
 * heading beside it at 18/600, body copy at 14/20 in #575757, then Cancel +
 * Confirm bottom-right and no close button of its own:
 *
 *   Restart Device? 442x213  (restart)
 *
 * They are separate overlays and separate DOM, from the same builder because
 * only the copy and the callback differ. Like every overlay in the panel they
 * stack on top of whatever is already open (the sheet that raised them stays
 * mounted underneath), and they only borrow the shared keyboard/focus plumbing.
 */
import {
  FOCUSABLE,
  deepActiveElement,
  fitOverlayToMount,
  isTopOverlay,
  openDialog,
  registerOverlay,
  trapTab,
  unregisterOverlay,
} from "./dialog.js";
import { esc } from "./util.js";

const EXIT_MS = 160;

const ICON_WARN =
  `<svg class="mk-warn-icon" viewBox="0 0 32 32" width="32" height="32" aria-hidden="true">` +
  `<circle cx="16" cy="16" r="16" fill="#ff4f4f"/>` +
  `<rect x="14.5" y="8" width="3" height="12.2" rx="1.5" fill="#ffffff"/>` +
  `<circle cx="16" cy="24" r="1.5" fill="#ffffff"/>` +
  `</svg>`;

/** Restart copy, verbatim. */
const RESTART_TEXT =
  "The restart may take about 1 minute. During this time, the device will be " +
  "temporarily offline and ongoing tasks may be interrupted. Do you want to continue?";

const reducedMotion = () =>
  window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)").matches : false;

/**
 * Open a warning card and return a handle for it.
 *
 * @param {object} opts
 * @param {HTMLElement} [opts.root] mount point for the overlay
 * @param {string} opts.title heading text
 * @param {string} opts.text body copy
 * @param {() => void} opts.onConfirm runs only when the user confirms
 * @param {string} [opts.confirmLabel]
 * @param {string} [opts.cancelLabel]
 * @returns {{ el: HTMLElement, close: () => void }}
 */
function openWarningCard({
  root = null,
  title,
  text,
  onConfirm,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
}) {
  const mount = root || document.body;
  const opener = deepActiveElement();

  const overlay = document.createElement("div");
  overlay.className = "mk-dialog-overlay mk-warn-overlay";
  overlay.innerHTML =
    `<div class="mk-dialog mk-warn-dialog" role="alertdialog" aria-modal="true"` +
    ` aria-label="${esc(title)}" tabindex="-1">` +
    `<div class="mk-warn-head">${ICON_WARN}<span class="mk-warn-title">${esc(title)}</span></div>` +
    `<p class="mk-warn-text">${esc(text)}</p>` +
    `<div class="mk-warn-foot">` +
    `<button class="mk-warn-cancel" type="button" data-warn-cancel>${esc(cancelLabel)}</button>` +
    `<button class="mk-primary" type="button" data-warn-confirm>${esc(confirmLabel)}</button>` +
    `</div>` +
    `</div>`;

  const card = overlay.firstElementChild;
  const fitOverlay = () => fitOverlayToMount(overlay, mount);

  let closing = false;
  const close = () => {
    if (closing) return;
    closing = true;
    unregisterOverlay(overlay);
    overlay.classList.remove("is-open");
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", fitOverlay);
    const done = () => {
      overlay.remove();
      // Back to Cancel on the card underneath — or the row that opened it.
      if (opener && typeof opener.focus === "function") opener.focus();
    };
    if (reducedMotion()) done();
    else setTimeout(done, EXIT_MS);
  };

  const onKey = (event) => {
    if (!isTopOverlay(overlay)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    if (event.key === "Tab") trapTab(event, card);
  };

  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) close();
  });
  card.querySelector("[data-warn-cancel]").addEventListener("click", close);
  card.querySelector("[data-warn-confirm]").addEventListener("click", () => {
    close();
    onConfirm();
  });
  document.addEventListener("keydown", onKey, true);

  mount.appendChild(overlay);
  registerOverlay(overlay);
  fitOverlay();
  window.addEventListener("resize", fitOverlay);
  requestAnimationFrame(() => overlay.classList.add("is-open"));
  (card.querySelector(FOCUSABLE) || card).focus();

  return { el: card, close };
}

/**
 * Before restarting the device: it goes offline for about a minute.
 *
 * @param {object} opts
 * @param {HTMLElement} [opts.root]
 * @param {() => void} opts.onConfirm
 */
export function openRestartNotice(opts) {
  return openWarningCard({ ...opts, title: "Restart Device?", text: RESTART_TEXT });
}

const METER_TEXT =
  "Self-Consumption decides how much to store or release from what your home is " +
  "using, and it reads that from a meter (CT). Without a meter the mode has no " +
  "measurement to work from and will not behave as expected. Please install a " +
  "meter first. Do you want to continue?";

/**
 * Before switching to Self-Consumption on a unit whose meter is not reporting.
 *
 * Kept separate from the restart card so the copy can name the missing
 * prerequisite; the box itself is the same one.
 *
 * @param {object} opts
 * @param {HTMLElement} [opts.root]
 * @param {() => void} opts.onConfirm
 */
export function openMeterNotice(opts) {
  return openWarningCard({
    ...opts,
    title: "Install a Meter",
    text: METER_TEXT,
    confirmLabel: "Continue",
  });
}

const UNSUPPORTED_TEXT =
  "This firmware version does not support this setting, so it cannot be " +
  "changed from the panel. Update the device firmware in the Marstek app, " +
  "then click the Restart button in the Device Restart row so Home Assistant " +
  "re-checks what the new firmware supports.";

/**
 * Explain that a settings sheet is unavailable on this firmware.
 *
 * The row stays tappable so the user gets an answer instead of a dead tap.
 * The sheet behind it would start from data the firmware never reports (the
 * Manual schedule and the DOD / power-version readings all come from
 * Sys.GetInfo), so opening it would offer a write with no readback.
 *
 * Point at the firmware update because that is the only way out: the Restart
 * button in the Device Restart row re-probes the device's capabilities and
 * reloads the entry, so the row comes back once the new firmware answers the
 * method.
 *
 * @param {object} [opts]
 * @param {HTMLElement} [opts.root]
 */
export function openUnsupportedNotice({ root = null } = {}) {
  return openDialog({
    root,
    title: "Not supported",
    className: "mk-unsupported-dialog",
    body: `<p class="mk-warn-text">${esc(UNSUPPORTED_TEXT)}</p>`,
  });
}
