async () => {
  // Only the supplier's product body. Exclude vendor banners and recommendation cards.
  const section = () => document.querySelector('#description, .module-od-product-description, #mod-detail-description');
  const body = () => {
    const host = section()?.querySelector('.html-description, #desc-lazyload-container') ||
      document.querySelector('#desc-lazyload-container');
    return host?.shadowRoot || host;
  };
  const read = () => Array.from(body()?.querySelectorAll('img') || [], img =>
    ['data-lazy-src', 'data-ks-lazyload', 'data-src', 'data-original', 'src']
      .map(key => img.getAttribute(key)?.trim())
      .find(value => /^(https?:)?\/\//i.test(value))
  ).filter(Boolean).map(src => src.replace(/^(http:)?\/\//i, 'https://'));
  const target = section() || document.querySelector('#desc-lazyload-container');
  if (!target) return [];
  target.scrollIntoView({ block: 'center', behavior: 'instant' });
  let last = [];
  for (let attempt = 0; attempt < 15; attempt++) {
    const urls = read();
    if (urls.length && JSON.stringify(urls) === JSON.stringify(last)) return urls;
    last = urls;
    await new Promise(resolve => setTimeout(resolve, 200));
  }
  return read();
}
