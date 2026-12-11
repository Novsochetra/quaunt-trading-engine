// Motion helpers for the dashboard: short, eased, interruptible transitions in the spirit of
// native desktop UIs (no bounce, no flash). Everything degrades to an instant change when the user
// prefers reduced motion or the Web Animations API is missing. Inline style is only touched through
// the CSSOM (allowed by the CSP), never through a style attribute string.

export const EASE_OUT = "cubic-bezier(0.22, 1, 0.36, 1)";
export const EASE_SPRING = "cubic-bezier(0.32, 0.72, 0, 1)";

const reduceQuery = typeof matchMedia === "function" ? matchMedia("(prefers-reduced-motion: reduce)") : null;

export function reducedMotion() {
  return Boolean(reduceQuery?.matches);
}

function canAnimate(el) {
  return !reducedMotion() && typeof el?.animate === "function";
}

/** Set a CSS custom property (e.g. a stagger index) on an element. */
export function setVar(el, name, value) {
  el.style.setProperty(name, String(value));
  return el;
}

/** Give list-like children a stagger index (--r) so CSS can cascade their entrance. */
export function staggerRows(root) {
  for (const body of root.querySelectorAll("tbody")) {
    let i = 0;
    for (const tr of body.children) setVar(tr, "--r", i++);
  }
  for (const list of root.querySelectorAll("ul.events")) {
    let i = 0;
    for (const li of list.children) setVar(li, "--r", i++);
  }
}

/** Animate an element out (fade + slight lift). Resolves when done (immediately without motion). */
export function leave(el, duration = 150) {
  if (!canAnimate(el) || !el.firstChild) return Promise.resolve();
  const a = el.animate(
    [
      { opacity: 1, transform: "none" },
      { opacity: 0, transform: "translateY(-4px)" },
    ],
    { duration, easing: "cubic-bezier(0.4, 0, 1, 1)", fill: "forwards" },
  );
  return a.finished.catch(() => undefined);
}

/** Cancel any lingering fill-forwards animation left by leave(). */
export function settle(el) {
  for (const a of el.getAnimations?.() ?? []) a.cancel();
}

/**
 * Replace the children of `container` with `nodes`, smoothly animating the container's height from
 * its old size to the new one (FLIP) and fading the new content in.
 */
export function swapContent(container, nodes, { quiet = false } = {}) {
  const from = container.getBoundingClientRect().height;
  for (const a of container.getAnimations?.() ?? []) a.cancel();
  while (container.firstChild) container.removeChild(container.firstChild);
  const wrap = document.createElement("div");
  wrap.className = quiet ? "content-in quiet" : "content-in";
  for (const n of nodes) if (n) wrap.appendChild(n);
  container.appendChild(wrap);
  staggerRows(wrap);
  if (!canAnimate(container)) return;
  const to = container.getBoundingClientRect().height;
  if (Math.abs(to - from) < 1) return;
  container.classList.add("is-resizing");
  const anim = container.animate([{ height: `${from}px` }, { height: `${to}px` }], {
    duration: Math.min(620, 320 + Math.abs(to - from) * 0.25),
    easing: EASE_SPRING,
  });
  const done = () => container.classList.remove("is-resizing");
  anim.finished.then(done, done);
}

/** Cross-fade a small piece of content in place (e.g. the status badge after a refresh). */
export function fadeIn(el, duration = 260) {
  if (!canAnimate(el)) return;
  el.animate(
    [
      { opacity: 0, transform: "translateY(2px)" },
      { opacity: 1, transform: "none" },
    ],
    { duration, easing: EASE_OUT },
  );
}
