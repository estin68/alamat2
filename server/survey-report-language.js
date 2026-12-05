// Report links work as ordinary file links, including when opened offline.
(() => {
  const current = document.documentElement.lang;
  const menu = document.querySelector('[data-report-language]');
  const url = new URL(location.href);
  const key = 'alamat-language';
  let preferred = url.searchParams.get('lang');
  try {
    if (preferred === 'en' || preferred === 'zh-Hans') localStorage.setItem(key, preferred);
    else preferred = localStorage.getItem(key);
  } catch { /* The explicit language links also work without storage. */ }
  for (const link of menu.querySelectorAll('a[hreflang]')) {
    const target = new URL(url.href);
    target.pathname = new URL(link.href).pathname;
    target.searchParams.set('lang', link.hreflang);
    target.hash = url.hash;
    link.href = target.href;
  }
  if ((preferred === 'en' || preferred === 'zh-Hans') && preferred !== current) {
    location.replace(menu.querySelector(`a[hreflang="${preferred}"]`).href);
    return;
  }
  for (const link of document.querySelectorAll('a[href]')) {
    if (menu.contains(link) || link.getAttribute('href').startsWith('#')) continue;
    const target = new URL(link.href);
    if (target.origin !== url.origin || !target.pathname.endsWith('.html')) continue;
    target.searchParams.set('lang', current);
    link.href = target.href;
  }
})();
