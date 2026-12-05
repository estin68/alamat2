import { getLanguage, languages, selectLanguage, ui } from './app-language.js';

function localizeMarkup(root) {
  for (const node of root.querySelectorAll('[data-zh]')) node.textContent = node.dataset.zh;
  for (const name of ['title', 'placeholder', 'aria-label', 'alt']) {
    for (const node of root.querySelectorAll(`[data-zh-${name}]`)) {
      node.setAttribute(name, node.getAttribute(`data-zh-${name}`));
    }
  }
  for (const template of root.querySelectorAll('template')) localizeMarkup(template.content);
}

if (getLanguage() === 'zh-Hans') localizeMarkup(document);
const previousValues = new WeakMap();
const valueOf = field => ['radio', 'checkbox'].includes(field.type) ? field.checked : field.value;
document.addEventListener('focusin', ({ target }) => {
  if (target.matches('input, textarea, select') && !previousValues.has(target)) {
    previousValues.set(target, valueOf(target));
  }
});
for (const group of document.querySelectorAll('[data-language-switch]')) {
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', ui('选择语言', 'Choose language'));
  for (const [code, label] of Object.entries(languages)) {
    const button = document.createElement('button');
    button.type = 'button';
    button.lang = code;
    button.textContent = label;
    button.setAttribute('aria-pressed', String(code === getLanguage()));
    button.addEventListener('click', () => {
      if (code === getLanguage()) return;
      const dirty = [...document.querySelectorAll('textarea, input, select')]
        .some(field => previousValues.has(field) && valueOf(field) !== previousValues.get(field));
      if (dirty && !window.confirm(ui('切换语言会放弃未保存的修改。继续吗？',
        'Switch languages and discard your unsaved edits?'))) return;
      selectLanguage(code, { reload: true });
    });
    group.append(button);
  }
}
