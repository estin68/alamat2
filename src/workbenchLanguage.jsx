import { getLanguage, languages, selectLanguage, ui } from './appLanguage.js';
export { getLanguage, ui };
document.title = ui('Alamat · 逐户调查', 'Alamat · Household survey');

export function LanguageSwitch({ hasPendingEdits = false }) {
  function choose(next) {
    if (getLanguage() === next) return;
    const dirty = typeof hasPendingEdits === 'function' ? hasPendingEdits() : hasPendingEdits;
    if (dirty && !window.confirm(ui('切换语言会放弃未保存的修改。继续吗？',
      'Switch languages and discard your unsaved edits?'))) return;
    selectLanguage(next, { reload: true });
  }

  return <div className="source-switch workbench-language" role="group" aria-label={ui('选择语言', 'Choose language')}>
    {Object.entries(languages).map(([code, label]) => <button key={code} type="button" lang={code}
      aria-pressed={getLanguage() === code} onClick={() => choose(code)}>{label}</button>)}
  </div>;
}
