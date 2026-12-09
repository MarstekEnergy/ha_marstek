/*
 * Minimal DOM used by the loader tests.
 *
 * charts/base.js injects <script> and <style> nodes and waits for their
 * load/error events. The real panel runs in a browser, but the loader logic is
 * plain DOM plumbing, so a handful of objects is enough to exercise it without
 * pulling a browser environment into CI.
 */

const makeElement = (tagName, head) => ({
  tagName,
  attrs: {},
  textContent: "",
  src: "",
  onload: null,
  onerror: null,
  removed: false,
  setAttribute(name) {
    this.attrs[name] = "";
  },
  appendChild() {},
  remove() {
    this.removed = true;
    head.children = head.children.filter((child) => child !== this);
  },
});

/** Install fresh globals and return handles for the injected nodes. */
export function installDom() {
  const head = {
    children: [],
    appendChild(el) {
      this.children.push(el);
      return el;
    },
    querySelector(selector) {
      if (selector === "[data-mk-litepicker-css]") {
        return (
          this.children.find(
            (el) => el.tagName === "STYLE" && "data-mk-litepicker-css" in el.attrs
          ) || null
        );
      }
      return null;
    },
  };

  globalThis.window = {};
  globalThis.document = {
    head,
    body: head,
    createElement: (tagName) => makeElement(tagName.toUpperCase(), head),
  };
  globalThis.fetch = async () => ({ ok: false, text: async () => "" });

  return {
    head,
    scripts: () => head.children.filter((el) => el.tagName === "SCRIPT"),
    styles: () => head.children.filter((el) => el.tagName === "STYLE"),
  };
}

/** Let queued promise continuations (the CSS fetch) finish. */
export const settle = () => new Promise((resolve) => setImmediate(resolve));
