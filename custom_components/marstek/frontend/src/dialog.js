/*
 * Generic modal dialog for the panel.
 *
 * Markup is mounted inside the panel's `.mk-app` root, not on document.body:
 * the panel's stylesheet is inlined in the same tree, so only nodes under it
 * pick up the design tokens, and a card appended to body would need every
 * style inlined. Warning notices (notice.js) share the plumbing below.
 *
 * Dialogs stack: the overlays are pushed onto a module-level stack, so a card
 * that opens another card (the power-version picker raising the Disclaimer
 * notice) keeps the first one mounted underneath, and only the topmost reacts
 * to Escape, Tab and focus.
 */
import { esc } from "./util.js";

export const FOCUSABLE =
  'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), [tabindex]:not([tabindex="-1"])';

/** Overlays in mount order; the last one is the one the keyboard talks to. */
const stack = [];

const reducedMotion = () =>
  window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)").matches : false;

/** Entry/exit timings, mirrored by .mk-dialog-overlay / .mk-dialog in CSS. */
const EXIT_MS = 160;

/** Put an overlay on the stack and give it a z-index above the one below. */
export function registerOverlay(overlay) {
  stack.push(overlay);
  overlay.style.zIndex = String(99998 + stack.length * 2);
}

export function unregisterOverlay(overlay) {
  const index = stack.indexOf(overlay);
  if (index >= 0) stack.splice(index, 1);
}

/** True while `overlay` is the card the user is looking at. */
export function isTopOverlay(overlay) {
  return stack[stack.length - 1] === overlay;
}

/** The focused element, looking through shadow roots.
 *
 * The panel is mounted inside ha-panel-custom's shadow tree, so the document's
 * activeElement is the host — not the button the user actually focused. */
export function deepActiveElement() {
  let node = document.activeElement;
  while (node && node.shadowRoot && node.shadowRoot.activeElement) {
    node = node.shadowRoot.activeElement;
  }
  return node;
}

/** Home Assistant renders the panel to the right of its sidebar, so a
 * viewport-sized overlay would centre the card on the window rather than on
 * the panel, and the card would look pushed to the left. Pin the overlay to
 * the part of the mount that is actually on screen instead. */
export function fitOverlayToMount(overlay, mount) {
  const rect = mount.getBoundingClientRect();
  const left = Math.max(0, rect.left);
  const right = Math.min(window.innerWidth, rect.right);
  const top = Math.max(0, rect.top);
  const bottom = Math.min(window.innerHeight, rect.bottom);
  overlay.style.right = "auto";
  overlay.style.bottom = "auto";
  overlay.style.left = `${right > left ? left : 0}px`;
  overlay.style.top = `${bottom > top ? top : 0}px`;
  overlay.style.width = `${right > left ? right - left : window.innerWidth}px`;
  overlay.style.height = `${bottom > top ? bottom - top : window.innerHeight}px`;
}

/** Keep Tab inside the card while it is the topmost overlay. */
export function trapTab(event, card) {
  const items = [...card.querySelectorAll(FOCUSABLE)];
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  const active = deepActiveElement();
  if (event.shiftKey && (active === first || !card.contains(active))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && active === last) {
    event.preventDefault();
    first.focus();
  }
}

/**
 * Open a modal and return a handle for it.
 *
 * Closes on the close button, on a click outside the card, and on Escape;
 * keyboard focus is moved into the dialog, kept inside it while tabbing, and
 * restored to the trigger afterwards. The card fades and lifts in, and only
 * leaves the DOM once the exit transition has run.
 *
 * @param {object} opts
 * @param {string} opts.title heading text (also the dialog's aria-label)
 * @param {string} opts.body markup inserted under the heading
 * @param {HTMLElement} [opts.root] mount point (defaults to document.body)
 * @param {string} [opts.className] extra class on the card
 * @returns {{ el: HTMLElement, close: () => void }}
 */
export function openDialog({ title, body, root = null, className = "" }) {
  const mount = root || document.body;
  const opener = deepActiveElement();

  const overlay = document.createElement("div");
  overlay.className = "mk-dialog-overlay";
  overlay.innerHTML =
    `<div class="mk-dialog ${className}" role="dialog" aria-modal="true" aria-label="${esc(title)}" tabindex="-1">` +
    `<div class="mk-dialog-head">` +
    `<span class="mk-dialog-title">${esc(title)}</span>` +
    `<button class="mk-dialog-close" type="button" data-dialog-close aria-label="Close">&#215;</button>` +
    `</div>` +
    `<div class="mk-dialog-body">${body}</div>` +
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
  card.querySelector("[data-dialog-close]").addEventListener("click", close);
  document.addEventListener("keydown", onKey, true);

  mount.appendChild(overlay);
  registerOverlay(overlay);
  fitOverlay();
  window.addEventListener("resize", fitOverlay);
  // One frame with the closed state on screen, then the transition to open.
  requestAnimationFrame(() => overlay.classList.add("is-open"));
  (card.querySelector(FOCUSABLE) || card).focus();

  return { el: card, close };
}
