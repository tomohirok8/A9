// Run in the page to clip (browser tool's JavaScript runner, or the DevTools console).
// Evaluates to a JSON string {url, title, html, selectionHtml} for `clip.py --input`.
// Read-only: it changes nothing on the page and reads no cookies, storage or form values.
// The string is also kept in globalThis.__webClip, so a long one can be read in slices.
(() => {
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG', 'CANVAS', 'OBJECT',
    'EMBED', 'LINK', 'META', 'INPUT', 'TEXTAREA', 'SELECT', 'BUTTON', 'NAV', 'FOOTER', 'DIALOG']);
  const VOID = new Set(['BR', 'HR', 'IMG', 'SOURCE', 'WBR', 'COL', 'INPUT']);
  const KEEP = ['href', 'src', 'srcset', 'data-src', 'data-original', 'data-srcset', 'alt', 'title',
    'class', 'id', 'role', 'lang', 'data-lang', 'data-language', 'datetime', 'itemprop', 'rel', 'colspan',
    'rowspan', 'start', 'width', 'height', 'encoding', 'display', 'alttext', 'data-mw'];
  const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const attr = (n, v) => ` ${n}="${esc(v).replace(/"/g, '&quot;')}"`;
  const isMath = (el) => el.matches('math, .katex, .katex-display, .mwe-math-element, mjx-container');

  const serialize = (node, inMath = false) => {
    if (node.nodeType === Node.TEXT_NODE) return esc(node.data);
    if (node.nodeType === Node.DOCUMENT_FRAGMENT_NODE) {
      return [...node.childNodes].map((c) => serialize(c, inMath)).join('');
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const name = node.tagName.toUpperCase();
    const checkbox = name === 'INPUT' && node.type === 'checkbox' && node.closest('li');
    if (SKIP.has(name) && !checkbox) return '';
    const math = inMath || isMath(node);
    // Formula sources are visually hidden on purpose, so hidden parts are kept inside math.
    if (!math && node.isConnected) {
      const style = getComputedStyle(node);
      if (style.display === 'none' || style.visibility === 'hidden') {
        const lazy = name === 'DETAILS' || node.closest('details');
        if (!lazy) return '';
      }
    }
    const tag = name.toLowerCase();
    let open = `<${tag}`;
    for (const key of KEEP) {
      let value = node.getAttribute(key);
      if (!value) continue;
      if (value.startsWith('data:') || (key === 'data-mw' && name !== 'MATH')) continue;
      if (key === 'src' && name === 'IMG' && node.currentSrc && !node.currentSrc.startsWith('data:')) {
        value = node.currentSrc;
      }
      open += attr(key, value);
    }
    if (checkbox) open += ' type="checkbox"' + (node.checked ? ' checked' : '');
    open += '>';
    if (VOID.has(name)) return open;
    let children = [...node.childNodes];
    if (node.shadowRoot) children = [...node.shadowRoot.childNodes];
    else if (name === 'SLOT' && node.assignedNodes().length) children = node.assignedNodes();
    return open + children.map((c) => serialize(c, math)).join('') + `</${tag}>`;
  };

  const head = [...document.querySelectorAll('meta[content], script[type*="ld+json"]')].map((el) => {
    if (el.tagName === 'SCRIPT') {
      return `<script type="application/ld+json">${el.textContent.replace(/<\//g, '<\\/')}</script>`;
    }
    const key = ['property', 'name', 'itemprop'].find((k) => el.getAttribute(k));
    if (!key || /token|csrf|nonce|verification/i.test(el.getAttribute(key))) return '';
    return `<meta${attr(key, el.getAttribute(key))}${attr('content', el.content)}>`;
  }).join('');

  const selection = getSelection();
  let selectionHtml = '';
  if (selection && !selection.isCollapsed) {
    for (let i = 0; i < selection.rangeCount; i += 1) {
      selectionHtml += serialize(selection.getRangeAt(i).cloneContents());
    }
  }
  const html = `<html${attr('lang', document.documentElement.lang || '')}><head>`
    + `<title>${esc(document.title)}</title><base${attr('href', document.baseURI)}>${head}</head>`
    + `${serialize(document.body)}</html>`;
  globalThis.__webClip = JSON.stringify({
    url: location.href, title: document.title, html, selectionHtml,
  });
  return globalThis.__webClip;
})();
