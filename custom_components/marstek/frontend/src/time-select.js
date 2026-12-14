/*
 * Time dropdown for the manual schedule table.
 *
 * A native <select> cannot be styled: the popup list and its scrollbar are
 * drawn by the OS and look nothing like the rest of the panel. This renders a
 * listbox instead, mounted inside the dialog overlay that owns the trigger so
 * it paints above that sheet's card and disappears with it, and closed on
 * scroll/resize/outside click.
 *
 * The options mirror the app's `el-time-select` (00:00-23:45, 15 minute step).
 * `after` drops every slot at or before it, which is how the end-time picker
 * inherits its `min-time` from the start time.
 */

const STEP = 15;
const LAST_MINUTE = 23 * 60 + 45;
const LIST_MAX_HEIGHT = 232;

const format = (minutes) =>
  `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;

const toMinutes = (time) => {
  const [hours, minutes] = time.split(":").map(Number);
  return hours * 60 + minutes;
};

/** Every selectable slot, optionally only those after `after`. */
export function slotsAfter(after = "") {
  const from = after ? toMinutes(after) + STEP : 0;
  const slots = [];
  for (let minutes = Math.ceil(from / STEP) * STEP; minutes <= LAST_MINUTE; minutes += STEP) {
    slots.push(format(minutes));
  }
  return slots;
}

/** First slot after `time`, clamped to the last one. */
export function nextSlot(time) {
  return format(Math.min(toMinutes(time) + STEP, LAST_MINUTE));
}

let openList = null;

const closeOpen = () => {
  if (openList) {
    openList.close();
    openList = null;
  }
};

/**
 * Toggle the time list under `anchor`.
 *
 * @param {object} opts
 * @param {HTMLElement} opts.anchor trigger button
 * @param {string} opts.value current value
 * @param {string} [opts.after] hide slots at or before this time
 * @param {(value: string) => void} opts.onPick called with the picked slot
 */
export function toggleTimeList({ anchor, value, after = "", onPick }) {
  if (openList && openList.anchor === anchor) {
    closeOpen();
    return;
  }
  closeOpen();

  // Mount into the card's overlay, not the panel root: overlays stack, and a
  // list appended to the root keeps z-index 100000 while the sheet it belongs
  // to may already sit at 100002, so it would render behind the card. As a
  // child of the overlay it is drawn after the card and removed with it.
  const mount =
    anchor.closest(".mk-dialog-overlay") ||
    anchor.closest(".mk-app") ||
    document.body;
  const slots = slotsAfter(after);

  const list = document.createElement("div");
  list.className = "mk-timelist";
  list.setAttribute("role", "listbox");
  list.tabIndex = -1;
  list.innerHTML = slots
    .map(
      (slot) =>
        `<button type="button" role="option" class="mk-timeopt${slot === value ? " is-selected" : ""}" ` +
        `aria-selected="${slot === value}" data-slot="${slot}">${slot}</button>`
    )
    .join("");

  const rect = anchor.getBoundingClientRect();
  const height = Math.min(slots.length * 30 + 12, LIST_MAX_HEIGHT);
  const openUp = window.innerHeight - rect.bottom < height + 8;
  list.style.width = `${Math.max(rect.width, 108)}px`;
  list.style.left = `${Math.max(8, rect.left)}px`;
  list.style.top = `${openUp ? Math.max(8, rect.top - height - 6) : rect.bottom + 6}px`;
  list.style.maxHeight = `${LIST_MAX_HEIGHT}px`;

  mount.appendChild(list);

  const options = [...list.querySelectorAll(".mk-timeopt")];
  const selected = list.querySelector(".is-selected") || options[0];
  if (selected) {
    selected.classList.add("is-focused");
    selected.scrollIntoView({ block: "center" });
    selected.focus();
  }

  // The card scrolls, not the page, so that is what the list has to follow.
  const scroller = anchor.closest(".mk-dialog") || window;

  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener("mousedown", onOutside, true);
    document.removeEventListener("keydown", onKey, true);
    scroller.removeEventListener("scroll", onScroll);
    window.removeEventListener("resize", close);
    list.remove();
    anchor.focus();
    // Only this instance owns `openList`; reopening the same anchor installs a
    // new one, and a late callback from this one must not clear that.
    if (openList && openList.close === close) openList = null;
  };

  /** Scrolling the card should dismiss the list. The list's own scrolling does
   * not reach this listener: `scroll` does not bubble. */
  function onScroll() {
    close();
  }

  const pick = (slot) => {
    onPick(slot);
    close();
  };

  const move = (delta) => {
    const index = options.indexOf(list.querySelector(".is-focused"));
    const next = options[Math.min(Math.max(index + delta, 0), options.length - 1)];
    if (!next || next === options[index]) return;
    options[index]?.classList.remove("is-focused");
    next.classList.add("is-focused");
    next.scrollIntoView({ block: "nearest" });
    next.focus();
  };

  const onKey = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      move(1);
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      move(-1);
      return;
    }
    if (event.key === "Tab") close();
  };

  /** The panel lives inside ha-panel-custom's shadow tree, so listeners on
   * `document` see `event.target` retargeted to the host. `composedPath()`
   * still holds the real nodes, which is what has to be tested here --
   * otherwise every click inside the list counted as an outside click. */
  function onOutside(event) {
    const path = event.composedPath();
    if (path.includes(list) || path.includes(anchor)) return;
    close();
  }

  list.addEventListener("click", (event) => {
    const option = event.target.closest("[data-slot]");
    if (option) pick(option.dataset.slot);
  });
  list.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      const focused = list.querySelector(".is-focused");
      if (focused) pick(focused.dataset.slot);
    }
  });

  document.addEventListener("mousedown", onOutside, true);
  document.addEventListener("keydown", onKey, true);
  window.addEventListener("resize", close);
  // focus() above can scroll the card, and that scroll event is dispatched on
  // the next frame; attaching the listener now would dismiss the list at once.
  requestAnimationFrame(() => {
    if (!closed && openList && openList.close === close) {
      scroller.addEventListener("scroll", onScroll);
    }
  });

  openList = { anchor, close };
}
