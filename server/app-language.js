// The address service, Vite workbench and standalone pitch all serve this module.
const storageKey = 'alamat-language';
export const languages = { en: 'English', 'zh-Hans': '中文' };

function supported(value) {
  return Object.hasOwn(languages, value);
}

function readLanguage() {
  if (typeof window === 'undefined') return 'en';
  const explicit = new URL(window.location.href).searchParams.get('lang');
  if (supported(explicit)) return explicit;
  try {
    const saved = window.localStorage.getItem(storageKey);
    if (supported(saved)) return saved;
  } catch {
    // The URL still carries the choice when storage is unavailable.
  }
  return 'en';
}

let active = readLanguage();
export const getLanguage = () => active;
export const ui = (chinese, english) => active === 'en' ? english : chinese;

function applyLanguage(next) {
  if (active === next) return;
  active = next;
  document.documentElement.lang = next;
  window.dispatchEvent(new Event('alamat:languagechange'));
}

export function selectLanguage(next, { reload = false } = {}) {
  if (!supported(next) || active === next) return;
  const url = new URL(window.location.href);
  url.searchParams.set('lang', next);
  try {
    window.localStorage.setItem(storageKey, next);
  } catch {
    // An explicit language URL also works on its own.
  }
  if (reload) {
    window.location.assign(url.href);
  } else {
    window.history.replaceState(window.history.state, '', url);
    applyLanguage(next);
  }
}

if (typeof window !== 'undefined') {
  document.documentElement.lang = active;
  window.addEventListener('popstate', () => applyLanguage(readLanguage()));
}
