// What product:ui-audit measures on the page it is on, as the browser drew it.
// Run through WebDriver, so this is a function body and arguments[0] its
// options. Every finding is {key, detail}: pages that share a key share the
// problem, and the detail is what this page adds to it.
const options = arguments[0] || {};
const VIEWPORT = document.documentElement.clientWidth;
const MEDIA = new Set(['IMG', 'SVG', 'CANVAS', 'VIDEO', 'IFRAME', 'PICTURE']);
const FIELDS = new Set(['INPUT', 'TEXTAREA', 'SELECT']);
const OFFSTAGE = [
  '.visually-hidden', '.visually-hidden-focusable', '.sr-only', '.d-none',
  '.dropdown-menu:not(.show)', '.offcanvas:not(.show)', '.modal:not(.show)',
  '.collapse:not(.show)', '.tooltip', '[hidden]', 'details:not([open]) > :not(summary)',
  'svg *', 'canvas *', 'template', 'script', 'style', 'noscript',
  ...(options.ignore || []),
].join(', ');

const css = (el) => getComputedStyle(el);
// The usual way of hiding from the eye and not from a screen reader.
const clippedOut = [...document.querySelectorAll('body *')].filter((el) => {
  const style = css(el);
  const box = el.getBoundingClientRect();
  return (style.clip !== 'auto' && style.position === 'absolute')
    || (style.clipPath === 'inset(50%)')
    || (box.width <= 1 && box.height <= 1 && style.overflow === 'hidden');
});
const offstage = (el) => el.closest(OFFSTAGE) !== null || clippedOut.some((root) => root.contains(el));
const visible = (el) => {
  const box = el.getBoundingClientRect();
  return box.width > 0 && box.height > 0
    && el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
};
const shown = (el) => !offstage(el) && visible(el);
const selector = (el) => {
  const classes = (el.getAttribute('class') || '').trim().split(/\s+/).filter(Boolean).slice(0, 3);
  return el.tagName.toLowerCase() + (el.id ? `#${el.id}` : '') + classes.map((c) => `.${c}`).join('');
};
const words = (el) => (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 40);
const scroller = (el) => {
  for (let up = el.parentElement; up && up !== document.body; up = up.parentElement) {
    if (['auto', 'scroll'].includes(css(up).overflowX)) return up;
  }
  return null;
};
const clippedAway = (el, x, y) => {
  for (let up = el.parentElement; up && up !== document.body; up = up.parentElement) {
    const style = css(up);
    if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
    const box = up.getBoundingClientRect();
    if (x < box.left || x > box.right || y < box.top || y > box.bottom) return true;
  }
  return false;
};

// Colours, as WCAG 2 counts them.
const parseColor = (text) => {
  let match = text.match(/^rgba?\(([^)]+)\)$/);
  if (match) {
    const [r, g, b, a = 1] = match[1].split(/[\s,/]+/).map(parseFloat);
    return { r, g, b, a };
  }
  match = text.match(/^color\(srgb\s+([^)]+)\)$/);
  if (match) {
    const [r, g, b, a = 1] = match[1].split(/[\s/]+/).map(parseFloat);
    return { r: r * 255, g: g * 255, b: b * 255, a };
  }
  return null;
};
const over = (top, under) => ({
  r: top.r * top.a + under.r * (1 - top.a),
  g: top.g * top.a + under.g * (1 - top.a),
  b: top.b * top.a + under.b * (1 - top.a),
  a: 1,
});
const luminance = ({ r, g, b }) => {
  const linear = (c) => (c / 255 <= 0.03928 ? c / 255 / 12.92 : ((c / 255 + 0.055) / 1.055) ** 2.4);
  return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
};
const contrast = (a, b) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};
const hex = ({ r, g, b }) => `#${[r, g, b].map((c) => Math.round(c).toString(16).padStart(2, '0')).join('')}`;
// What is painted behind EL, or null when a picture or a gradient is part of
// it and no single colour can be named.
const backdrop = (el) => {
  const layers = [];
  for (let up = el; up; up = up.parentElement) {
    const style = css(up);
    if (style.backgroundImage !== 'none') return null;
    const color = parseColor(style.backgroundColor);
    if (!color) return null;
    if (color.a > 0) layers.push(color);
    if (color.a >= 1) break;
  }
  return layers.reduceRight((under, top) => over(top, under), { r: 255, g: 255, b: 255, a: 1 });
};
const opacityOf = (el) => {
  let opacity = 1;
  for (let up = el; up; up = up.parentElement) opacity *= parseFloat(css(up).opacity);
  return opacity;
};
const LOW_ON_PURPOSE = ':disabled, .disabled, [aria-disabled="true"], [aria-hidden="true"], option';

const found = {
  beyond: [], clipped: [], crushed: [], spill: [], covered: [], contrast: [], unthemed: [], image: [],
};
const add = (kind, key, detail) => {
  if (!found[kind].some((item) => item.key === key)) found[kind].push({ key, detail });
};
const everything = [...document.querySelectorAll('body *')].filter(shown);

for (const el of everything) {
  const box = el.getBoundingClientRect();
  const style = css(el);
  // Leaves the viewport with nothing to scroll it into view.
  if ((box.right > VIEWPORT + 1 || box.left < -1) && box.left < VIEWPORT && box.right > 0
      && !scroller(el) && style.position !== 'fixed'
      && ![...el.children].some((c) => visible(c) && c.getBoundingClientRect().right > VIEWPORT + 1)) {
    add('beyond', selector(el), `${Math.round(box.right - VIEWPORT)}px past the edge, "${words(el)}"`);
  }
  // Its container cuts it off, without saying so with an ellipsis.
  if (['hidden', 'clip'].includes(style.overflowX) && el.scrollWidth > el.clientWidth + 1
      && style.textOverflow !== 'ellipsis' && !MEDIA.has(el.tagName) && !FIELDS.has(el.tagName)) {
    add('clipped', selector(el), `${el.scrollWidth - el.clientWidth}px cut, "${words(el)}"`);
  }
  const own = [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent.trim()).join('');
  // Text squeezed into a column so narrow it reads one word per line.
  if (own.length > 12) {
    const line = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.4;
    if (box.width < 90 && box.height > line * 4.5) {
      add('crushed', selector(el), `${Math.round(box.width)}px wide, "${words(el)}"`);
    }
  }
  if (own.length > 1 && !el.closest(LOW_ON_PURPOSE)) {
    const painted = parseColor(style.webkitTextFillColor || style.color);
    const behind = backdrop(el);
    if (painted && painted.a > 0 && behind) {
      const text = over({ ...painted, a: painted.a * opacityOf(el) }, behind);
      const ratio = contrast(text, behind);
      const size = parseFloat(style.fontSize);
      const large = size >= 24 || (size >= 18.66 && parseInt(style.fontWeight, 10) >= 700);
      if (ratio < (large ? 3 : options.minContrast)) {
        add('contrast', `${selector(el)} ${hex(text)} on ${hex(behind)} ${ratio.toFixed(2)}:1`, `"${words(el)}"`);
      }
    }
  }
  // A light box left behind on a dark page.
  if (options.dark && !MEDIA.has(el.tagName) && box.width * box.height > 8000
      && style.backgroundImage === 'none') {
    const color = parseColor(style.backgroundColor);
    if (color && color.a >= 0.9 && luminance(color) > 0.6) {
      add('unthemed', `${selector(el)} ${hex(color)}`, `${Math.round(box.width)}x${Math.round(box.height)}`);
    }
  }
}

// What a card, a button or a cell holds and does not contain.
for (const holder of document.querySelectorAll('.card, .alert, .list-group-item, .btn, .badge, td, th, .dropdown-menu.show, .modal-content')) {
  if (!shown(holder)) continue;
  const box = holder.getBoundingClientRect();
  for (const inner of holder.querySelectorAll('*')) {
    if (!shown(inner) || (scroller(inner) && scroller(inner) !== scroller(holder))) continue;
    const position = css(inner).position;
    const by = inner.getBoundingClientRect().right - box.right;
    if (by > 1.5 && position !== 'absolute' && position !== 'fixed') {
      add('spill', `${selector(holder)} <- ${selector(inner)}`, `${Math.round(by)}px, "${words(inner)}"`);
      break;
    }
  }
}

// A control something else is drawn on top of, where a tap would miss it.
for (const el of document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea')) {
  if (!shown(el) || ['checkbox', 'radio', 'file'].includes(el.type)) continue;
  const box = el.getBoundingClientRect();
  const [x, y] = [box.left + box.width / 2, box.top + box.height / 2];
  if (x < 0 || y < 0 || x >= VIEWPORT || y >= innerHeight || clippedAway(el, x, y)) continue;
  const top = document.elementFromPoint(x, y);
  if (top && top !== el && !el.contains(top) && !top.contains(el) && !top.closest('label')) {
    add('covered', `${selector(el)} under ${selector(top)}`, `"${words(el)}"`);
  }
}

// A picture that did not load, or a logo that disappears into its background.
// Only pictures with transparency count: a photo brings its own background.
const canvas = document.createElement('canvas');
canvas.width = canvas.height = 24;
const context = canvas.getContext('2d', { willReadFrequently: true });
for (const img of document.images) {
  if (!shown(img)) continue;
  if (img.complete && !img.naturalWidth) {
    add('image', `${selector(img)} did not load`, img.getAttribute('src') || '');
    continue;
  }
  if (!img.complete) continue;
  try {
    context.clearRect(0, 0, 24, 24);
    context.drawImage(img, 0, 0, 24, 24);
    const { data } = context.getImageData(0, 0, 24, 24);
    const sum = { r: 0, g: 0, b: 0, n: 0 };
    for (let i = 0; i < data.length; i += 4) {
      if (data[i + 3] < 128) continue;
      sum.r += data[i]; sum.g += data[i + 1]; sum.b += data[i + 2]; sum.n += 1;
    }
    const behind = backdrop(img);
    if (!behind || !sum.n || sum.n > 576 * 0.85) continue;
    const ratio = contrast({ r: sum.r / sum.n, g: sum.g / sum.n, b: sum.b / sum.n }, behind);
    if (ratio < options.minImageContrast) {
      add('image', `${selector(img)} fades into ${hex(behind)} ${ratio.toFixed(2)}:1`, img.getAttribute('src') || '');
    }
  } catch (error) {
    // Another origin's picture: the browser will not show its pixels.
  }
}

const navigation = performance.getEntriesByType('navigation')[0];
return {
  title: document.title.slice(0, 60),
  type: document.contentType,
  path: location.pathname + location.search,
  status: navigation ? navigation.responseStatus : 0,
  overflow: document.documentElement.scrollWidth - VIEWPORT,
  links: [...new Set([...document.querySelectorAll('a[href]')].map((a) => a.href))]
    .filter((href) => href.startsWith(location.origin)),
  found,
};
