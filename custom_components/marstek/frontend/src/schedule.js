/*
 * Manual-mode schedule table for the Work Mode sheet.
 *
 * The interaction mirrors the app (ems-agent, VenusDefaultSettingUI):
 *   - rows are read-only until the user hits Edit; only the row being edited
 *     shows inputs, the toggle included
 *   - Confirm validates that row (days picked, power within range, 24-hour
 *     times, no overlap with another enabled rule on a shared day) and only
 *     then falls back to read-only
 *   - only enabled rows take part in the overlap test, so a switched-off row
 *     can be saved even when it spans everything; switching it back on runs
 *     the same checks first and refuses with a toast when it conflicts
 *   - a row can be deleted at any time, and the table holds at most 9 rules;
 *     the device's spare ``tim_9`` slot is never displayed or counted
 *   - the power cap follows the type: charge is bounded by Maximum Charge
 *     Power (2500 W until the device reports its cap), discharge by Maximum
 *     Grid Power (800 W by default)
 *
 * Rendering and validation only: nothing here writes the schedule back. A rule
 * is `{ id, type, start, end, days, power, enabled }` with `days` holding 0-6,
 * 0 = Sunday, matching the app's SUN..SAT ordering.
 */
import { nextSlot, toggleTimeList } from "./time-select.js";
import { esc, toast } from "./util.js";

export const DAY_LABELS = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"];

/** 24-hour HH:MM, the format the device takes. */
const TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;
/** The device numbers its Manual slots 0-9; the app shows nine, never tim_9. */
const MAX_RULES = 9;
/** Device slot 9 is the spare ``tim_9`` row: never displayed, but a written
 * row may carry it, so it stays a valid ``time_num`` when numbering rows. */
const SPARE_SLOT = 9;
const POWER_MIN = 100;
/** Fallbacks until the device reports the matching setting. */
export const DEFAULT_CHARGE_POWER_MAX = 2500;
export const DEFAULT_DISCHARGE_POWER_MAX = 800;

let nextId = 1;

const makeRule = (rule) => ({
  id: nextId++,
  type: "charge",
  start: "00:00",
  end: "23:45",
  days: [],
  power: POWER_MIN,
  enabled: true,
  ...rule,
});



/**
 * Build the table rows from the device's Manual slots.
 *
 * The slots come from the mode sensor's ``manual_slots`` attribute (ES.GetMode
 * while the unit runs Manual, otherwise the persisted copy). ``week_set`` has
 * bit 0 = Monday and bit 6 = Sunday, while a rule's ``days`` use the app order
 * SUN..SAT (0 = Sunday), so the bits are mapped rather than shifted through.
 * Device power is signed (negative charges), a row keeps the magnitude and the
 * Charge/Discharge type instead. ``time_num`` is carried over unchanged: it is
 * the device's slot identity, and renumbering rows writes a second copy of a
 * slot instead of updating the existing one.
 *
 * A deleted row is left on the device as an empty, disabled slot; those never
 * reach this function, the coordinator drops them from the readback first.
 */
export function rulesFromSlots(slots) {
  const weekdayByBit = [1, 2, 3, 4, 5, 6, 0];
  return (Array.isArray(slots) ? slots : []).map((slot) => {
    const power = Number(slot.power) || 0;
    const mask = Number(slot.week_set) || 0;
    return makeRule({
      time_num: Number(slot.time_num),
      start: slot.start_time,
      end: slot.end_time,
      days: weekdayByBit.filter((_, bit) => mask & (1 << bit)),
      power: Math.abs(power),
      type: power < 0 ? "charge" : "discharge",
      enabled: Boolean(slot.enable),
    });
  });
}

/**
 * Build the ``slots`` payload of ``marstek.set_manual_schedule`` from the rows.
 *
 * The service takes the device's own shape: ``week_set`` with bit 0 = Monday
 * — the reverse of the SUN..SAT bit map above — and signed power, negative to
 * charge. A row keeps the ``time_num`` it was read with, so a write updates
 * the device slot in place; a row added in the panel has none and takes the
 * lowest free number. Only the field names and types are decided here; the
 * cross-slot checks (a weekday picked, power in range, no overlap) are the
 * table's.
 *
 * @param {Array<object>} rules
 */
export function slotsFromRules(rules) {
  const bitByWeekday = [6, 0, 1, 2, 3, 4, 5];
  const claimed = new Set();
  let nextFree = 0;
  /** Keep a row's own slot number, or hand out the lowest free one. */
  const slotNumber = (rule) => {
    const own = Number(rule.time_num);
    let timeNum =
      Number.isInteger(own) && own >= 0 && own <= SPARE_SLOT && !claimed.has(own)
        ? own
        : undefined;
    if (timeNum === undefined) {
      while (claimed.has(nextFree)) nextFree += 1;
      timeNum = nextFree;
    }
    claimed.add(timeNum);
    return timeNum;
  };
  return rules.map((rule) => ({
    time_num: slotNumber(rule),
    start_time: rule.start,
    end_time: rule.end,
    week_set: rule.days.reduce((mask, day) => mask | (1 << bitByWeekday[day]), 0),
    power: rule.type === "charge" ? -Math.abs(rule.power) : Math.abs(rule.power),
    enable: Boolean(rule.enabled),
  }));
}

const toMinutes = (time) => {
  const [hours, minutes] = time.split(":").map(Number);
  return hours * 60 + minutes;
};

/**
 * Power cap for a rule, from the matching device setting.
 *
 * @param {object} rule
 * @param {{ chargeMax?: number, dischargeMax?: number }} [limits]
 */
const powerLimit = (rule, limits = {}) => {
  const charge = rule.type === "charge";
  const supplied = charge ? limits.chargeMax : limits.dischargeMax;
  if (Number.isFinite(supplied) && supplied > 0) return supplied;
  return charge ? DEFAULT_CHARGE_POWER_MAX : DEFAULT_DISCHARGE_POWER_MAX;
};

/** True when `rule` shares a day and an overlapping window with an enabled
 * rule other than itself. */
const overlapsOther = (rule, rules) =>
  rules.some((other) => {
    if (other === rule || !other.enabled) return false;
    if (!other.days.some((day) => rule.days.includes(day))) return false;
    return Math.max(toMinutes(rule.start), toMinutes(other.start)) <
      Math.min(toMinutes(rule.end), toMinutes(other.end));
  });

/** @returns {string|null} the first problem, or null when the rule is valid. */
const validate = (rule, rules, limits = {}) => {
  if (!rule.days.length) return "Please select at least one day.";
  if (!TIME_RE.test(rule.start) || !TIME_RE.test(rule.end)) {
    return "Use 24-hour times, for example 13:45.";
  }
  if (toMinutes(rule.end) <= toMinutes(rule.start)) {
    return "End time must be later than the start time.";
  }
  const powerMax = powerLimit(rule, limits);
  if (rule.power < POWER_MIN) return `Power must be at least ${POWER_MIN} W.`;
  if (rule.power > powerMax) return `Power cannot exceed ${powerMax} W.`;
  // A switched-off row is not part of the schedule, so it may overlap anything
  // -- disabling a rule must not make the table impossible to save. The row
  // still has to be a complete slot: confirming the table may write it.
  if (rule.enabled && overlapsOther(rule, rules)) {
    return "This rule overlaps another enabled rule on the same day.";
  }
  return null;
};

/**
 * First problem anywhere in the table, or null when every row is valid.
 *
 * Confirming the sheet may write any row, so the rows that were never put back
 * into read-only mode have to pass the same checks as the ones that were.
 */
export function firstProblem(rules, limits = {}) {
  // Confirm has to reject an over-full table instead of letting the service
  // call fail with a generic error.
  if (rules.length > MAX_RULES) {
    return `A manual schedule holds at most ${MAX_RULES} rules.`;
  }
  // The firmware disables every row when the device enters UPS and the
  // integration writes the enabled rows back on the next Manual switch, so a
  // table with no active rule could never be restored.
  if (!rules.some((rule) => rule.enabled)) {
    return "A manual schedule needs at least one active rule.";
  }
  for (const rule of rules) {
    const problem = validate(rule, rules, limits);
    if (problem) return problem;
  }
  return null;
}

/**
 * Compare a written schedule with the device readback.
 *
 * Slot order and ``time_num`` are the device's bookkeeping rather than part of
 * the schedule, so both are ignored: only what the slots actually say counts.
 */
const scheduleKey = (slots) =>
  (Array.isArray(slots) ? slots : [])
    .map((slot) =>
      JSON.stringify([
        slot.start_time,
        slot.end_time,
        Number(slot.week_set) || 0,
        Math.round(Number(slot.power) || 0),
        slot.enable === undefined ? true : Boolean(Number(slot.enable)),
      ])
    )
    .sort()
    .join("|");

export const sameSchedule = (a, b) => scheduleKey(a) === scheduleKey(b);

const header = () =>
  `<div class="mk-mhead" role="row">` +
  `<span class="mk-mh mk-mh--status">Power Status</span>` +
  `<span class="mk-mh mk-mh--times"><span>Start Time</span><span>End Time</span></span>` +
  `<span class="mk-mh mk-mh--days">Days</span>` +
  `<span class="mk-mh mk-mh--power">Power (W)</span>` +
  `<span></span><span></span>` +
  `</div>`;

const daysReadOnly = (rule) =>
  rule.days.length ? rule.days.map((day) => DAY_LABELS[day]).join(" / ") : "—";

const kindCell = (rule, editing) => {
  if (!editing) return `<span class="mk-mtext">${rule.type === "charge" ? "Charge" : "Discharge"}</span>`;
  return (
    `<div class="mk-mkind" role="radiogroup" aria-label="Power status">` +
    ["charge", "discharge"]
      .map(
        (value) =>
          `<label class="mk-radio mk-radio--sm">` +
          `<input type="radio" name="mk-kind-${rule.id}" value="${value}" data-kind` +
          `${rule.type === value ? " checked" : ""}>` +
          `<span class="mk-radio-dot" aria-hidden="true"></span>` +
          `<span class="mk-radio-label">${value === "charge" ? "Charge" : "Discharge"}</span>` +
          `</label>`
      )
      .join("") +
    `</div>`
  );
};

const timeCell = (rule, editing) => {
  if (!editing) {
    return (
      `<div class="mk-mtimes"><span class="mk-mtext">${esc(rule.start)}</span>` +
      `<span class="mk-mto">To</span>` +
      `<span class="mk-mtext">${esc(rule.end)}</span></div>`
    );
  }
  return (
    `<div class="mk-mtimes">` +
    `<button class="mk-mtime" type="button" data-field="start" aria-haspopup="listbox" ` +
    `aria-label="Start time">${esc(rule.start)}</button>` +
    `<span class="mk-mto">To</span>` +
    `<button class="mk-mtime" type="button" data-field="end" aria-haspopup="listbox" ` +
    `aria-label="End time">${esc(rule.end)}</button>` +
    `</div>`
  );
};

const daysCell = (rule, editing) => {
  if (!editing) return `<span class="mk-mtext mk-mtext--center">${daysReadOnly(rule)}</span>`;
  return (
    `<div class="mk-mdays">` +
    DAY_LABELS.map(
      (label, index) =>
        `<button class="mk-mday${rule.days.includes(index) ? " is-on" : ""}" type="button" ` +
        `data-day="${index}" aria-pressed="${rule.days.includes(index)}">${label}</button>`
    ).join("") +
    `</div>`
  );
};

const powerCell = (rule, editing, limits) => {
  if (!editing) return `<span class="mk-mtext mk-mtext--center">${rule.power}</span>`;
  const max = powerLimit(rule, limits);
  return (
    `<input class="mk-mpower" type="number" data-field="power" value="${rule.power}" ` +
    `min="${POWER_MIN}" max="${max}" step="10" aria-label="Power in watts">`
  );
};

const row = (rule, editing, limits) =>
  `<div class="mk-mrow${editing ? " is-editing" : ""}" data-row="${rule.id}">` +
  kindCell(rule, editing) +
  timeCell(rule, editing) +
  daysCell(rule, editing) +
  powerCell(rule, editing, limits) +
  `<button class="mk-mtoggle${rule.enabled ? " is-on" : ""}" type="button" role="switch" ` +
  `aria-checked="${rule.enabled}" data-field="enabled"${editing ? "" : " disabled"} ` +
  `aria-label="Rule enabled"><span></span></button>` +
  `<div class="mk-mactions">` +
  `<button class="mk-maction" type="button" data-${editing ? "confirm" : "edit"}>${
    editing ? "Confirm" : "Edit"
  }</button>` +
  `<button class="mk-mremove" type="button" data-remove aria-label="Delete rule">&#215;</button>` +
  `</div>` +
  `</div>`;

const rows = (rules, editingId, limits) =>
  rules.map((rule) => row(rule, rule.id === editingId, limits)).join("");

/**
 * Markup for the whole table, including its add-rule button.
 * @param {Array<object>} rules
 * @param {{ chargeMax?: number, dischargeMax?: number }} [limits]
 */
export function renderSchedule(rules, limits = {}) {
  const empty = rules.length === 0 ? " is-empty" : "";
  return (
    `<div class="mk-mtable${empty}">` +
    header() +
    `<div class="mk-mrows" data-rows>${rows(rules, null, limits)}</div>` +
    `<button class="mk-madd" type="button" data-add-rule>+ Add Charge / Discharge Rules</button>` +
    `</div>`
  );
}

/**
 * Wire the table's controls to the rule array.
 *
 * Listeners are delegated from the table container: rows are re-rendered as
 * the user edits them, and per-row listeners would be re-attached each time.
 *
 * @param {HTMLElement} table element returned under `.mk-mtable`
 * @param {Array<object>} rules mutated in place
 * @param {{ chargeMax?: number, dischargeMax?: number }} [limits]
 * @returns {{ commitEditing: () => boolean }} finishes the row in edit mode
 */
export function wireSchedule(table, rules, limits = {}) {
  const rowsEl = table.querySelector("[data-rows]");
  /** Row currently in edit mode, `null` when every row is read-only. */
  let editingId = null;

  /** A full table holds the nine rows the app shows. */
  const isFull = () => rules.length >= MAX_RULES;

  const rerender = () => {
    rowsEl.innerHTML = rows(rules, editingId, limits);
    // The empty state centres the add button, so it has to follow the row
    // count as rows are added and removed.
    table.classList.toggle("is-empty", rules.length === 0);
  };
  const ruleFor = (node) => {
    const rowEl = node.closest("[data-row]");
    return rowEl ? rules.find((r) => String(r.id) === rowEl.dataset.row) : null;
  };
  const refreshAddButton = () => {
    const add = table.querySelector("[data-add-rule]");
    if (add) add.disabled = isFull();
  };
  /**
   * Leave edit mode only when the row being edited actually validates.
   *
   * Adding another rule must not silently treat the pending row as filled:
   * its days, times and power have to pass the same checks as the row's own
   * Confirm button, otherwise the table keeps it in edit mode and reports the
   * problem instead of appending a second blank rule.
   */
  const commitEditing = () => {
    if (editingId === null) return true;
    const pending = rules.find((rule) => rule.id === editingId);
    if (!pending) {
      editingId = null;
      return true;
    }
    const problem = validate(pending, rules, limits);
    if (problem) {
      toast(problem, "error");
      return false;
    }
    editingId = null;
    // Leave edit mode in the DOM as well: a caller may keep the table open
    // after committing (the sheet's own Confirm), and the row must not keep
    // showing its Confirm button.
    rerender();
    return true;
  };

  table.addEventListener("change", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;
    const rule = ruleFor(target);
    if (!rule) return;

    if (target.matches("[data-kind]")) {
      rule.type = /** @type {HTMLInputElement} */ (target).value;
      rerender();
      return;
    }
    if (target.matches("[data-field='power']")) {
      const value = Number(/** @type {HTMLInputElement} */ (target).value);
      rule.power = Number.isFinite(value) ? Math.round(value) : 0;
    }
  });

  // A chip opens on Enter/Space by itself (it is a button); ArrowDown/Up has
  // to be forwarded, the way a native select behaves.
  table.addEventListener("keydown", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const button = target.closest("[data-field='start'], [data-field='end']");
    if (!button) return;
    event.preventDefault();
    button.click();
  });

  table.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;

    if (target.closest("[data-add-rule]")) {
      if (!commitEditing()) return;
      if (isFull()) {
        toast(`A manual schedule holds at most ${MAX_RULES} rules.`, "error");
        return;
      }
      const added = makeRule({});
      rules.push(added);
      editingId = added.id;
      rerender();
      refreshAddButton();
      return;
    }

    const add = target.closest("[data-remove]");
    if (add) {
      const rule = ruleFor(add);
      const index = rule ? rules.indexOf(rule) : -1;
      if (index >= 0) {
        rules.splice(index, 1);
        if (rule.id === editingId) editingId = null;
        rerender();
        refreshAddButton();
      }
      return;
    }

    const edit = target.closest("[data-edit]");
    if (edit) {
      const rule = ruleFor(edit);
      if (!rule) return;
      // A stored rule (or a fresh add) may end before it starts; the picker
      // only offers later slots, so normalise before showing it.
      if (toMinutes(rule.end) <= toMinutes(rule.start)) rule.end = nextSlot(rule.start);
      editingId = rule.id;
      rerender();
      return;
    }

    const timeButton = target.closest("[data-field='start'], [data-field='end']");
    if (timeButton) {
      const rule = ruleFor(timeButton);
      if (!rule) return;
      const field = timeButton.dataset.field;
      toggleTimeList({
        anchor: timeButton,
        value: rule[field],
        // The end picker inherits the app's min-time: nothing at or before start.
        after: field === "end" ? rule.start : "",
        onPick: (slot) => {
          rule[field] = slot;
          timeButton.textContent = slot;
          if (field === "start" && toMinutes(rule.end) <= toMinutes(slot)) {
            rule.end = nextSlot(slot);
            const endButton = timeButton.closest("[data-row]").querySelector("[data-field='end']");
            if (endButton) endButton.textContent = rule.end;
          }
        },
      });
      return;
    }

    const confirm = target.closest("[data-confirm]");
    if (confirm) {
      const rule = ruleFor(confirm);
      if (!rule) return;
      const problem = validate(rule, rules, limits);
      if (problem) {
        toast(problem, "error");
        return;
      }
      editingId = null;
      rerender();
      return;
    }

    const day = target.closest("[data-day]");
    if (day) {
      const rule = ruleFor(day);
      if (!rule) return;
      const index = Number(day.dataset.day);
      rule.days = rule.days.includes(index)
        ? rule.days.filter((d) => d !== index)
        : [...rule.days, index].sort((a, b) => a - b);
      rerender();
      return;
    }

    const toggle = target.closest("[data-field='enabled']");
    if (toggle) {
      const rule = ruleFor(toggle);
      if (!rule) return;
      if (!rule.enabled) {
        // Switching on puts the rule back into the schedule, so it has to pass
        // the checks a disabled row skips -- above all the overlap test. Check
        // it as if enabled and leave the switch off when it conflicts.
        const problem = validate({ ...rule, enabled: true }, rules, limits);
        if (problem) {
          toast(problem, "error");
          return;
        }
      }
      rule.enabled = !rule.enabled;
      rerender();
    }
  });

  // A stored schedule can already be at the limit, so the add button must
  // start out disabled instead of only being refreshed after an edit.
  refreshAddButton();

  // The sheet's own Confirm writes every row, so it needs the same way to
  // finish the row that is still being edited.
  return { commitEditing };
}
