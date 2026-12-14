/*
 * Mode choices shown by the Work Mode sheet.
 *
 * Labels follow the Marstek app: AI Optimization, Self-Consumption, Manual,
 * UPS. Only `auto`, `manual` and `ups` are writable from Home Assistant (see
 * SELECTABLE_MODE_OPTIONS in const.py); AI is configured in the app, so it is
 * listed but disabled to explain why it is not offered.
 */

/** @typedef {{ value: string, label: string, writable: boolean }} ModeChoice */

/** @type {ModeChoice[]} */
export const MODE_CHOICES = [
  { value: "ai", label: "AI Optimization", writable: false },
  { value: "auto", label: "Self-Consumption", writable: true },
  { value: "manual", label: "Manual", writable: true },
  { value: "ups", label: "UPS", writable: true },
];

/**
 * Human label for a mode the device reports, or "" when there is none.
 *
 * The protocol calls Self-Consumption "auto", so the raw value must never be
 * capitalised onto a row: the settings row, the Work Mode sheet and the live
 * refresh all read from this one catalogue. A mode we do not know (Passive, a
 * newer firmware) falls back to the raw string rather than disappearing.
 */
export function modeLabel(value) {
  if (!value) return "";
  if (value === "ups") return "UPS";
  const choice = MODE_CHOICES.find((mode) => mode.value === value);
  return choice ? choice.label : value.charAt(0).toUpperCase() + value.slice(1);
}
