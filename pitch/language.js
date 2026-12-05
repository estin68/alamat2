import { chineseCopy } from './chinese-copy.js';
import { getLanguage, selectLanguage, ui } from '../server/app-language.js';
export { getLanguage };

const textBindings = new WeakMap();
const attributeBindings = new WeakMap();

// Bind the text node itself so replacing a status or removing a claimed card
// also discards its translation. Switching language never replays a demo action.
export function setText(node, chinese, english = chinese) {
  const value = ui(chinese, english);
  if (node.nodeType === Node.TEXT_NODE) {
    node.data = value;
  } else {
    node.textContent = value;
    node = node.firstChild;
  }
  if (node && chinese !== english) textBindings.set(node, [chinese, english]);
  else if (node) textBindings.delete(node);
}

export function setAttributeText(element, name, chinese, english = chinese) {
  let bindings = attributeBindings.get(element);
  if (!bindings) {
    bindings = new Map();
    attributeBindings.set(element, bindings);
  }
  bindings.set(name, [chinese, english]);
  element.setAttribute(name, ui(chinese, english));
}

function visitContent(visit) {
  const walker = document.createTreeWalker(document, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  while (walker.nextNode()) visit(walker.currentNode);
}

function bindStaticCopy(node) {
  if (node.nodeType === Node.TEXT_NODE) {
    const source = node.data;
    const key = source.trim();
    if (Object.hasOwn(chineseCopy, key)) {
      setText(node, source.replace(key, () => chineseCopy[key]), source);
    }
    return;
  }
  for (const name of ['aria-label', 'alt', 'placeholder', 'title']) {
    const source = node.getAttribute(name);
    if (source && Object.hasOwn(chineseCopy, source)) {
      setAttributeText(node, name, chineseCopy[source], source);
    }
  }
}

function updateControls() {
  for (const button of document.querySelectorAll('[data-language]')) {
    button.setAttribute('aria-pressed', String(button.dataset.language === getLanguage()));
  }
}

function refreshLanguage() {
  updateControls();
  visitContent((node) => {
    const text = textBindings.get(node);
    if (text) node.data = ui(...text);
    for (const [name, pair] of attributeBindings.get(node) ?? []) {
      node.setAttribute(name, ui(...pair));
    }
  });
}

export function initializeLanguage() {
  visitContent(bindStaticCopy);
  updateControls();
  const group = document.querySelector('.language-switch');
  group.hidden = false;
  group.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-language]');
    if (button) selectLanguage(button.dataset.language);
  });
  window.addEventListener('alamat:languagechange', refreshLanguage);
}
