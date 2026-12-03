() => {
  const posts = [], seen = new Set();
  for (const link of document.querySelectorAll('a[href*="/post/"]')) {
    const url = new URL(link.getAttribute('href'), location.origin);
    if (!/^\/@[\w.-]+\/post\/[\w-]+\/?$/.test(url.pathname) || seen.has(url.href)) continue;
    if (link.closest('nav,aside,header,[role="navigation"]')) continue;
    let fiber = link[Object.keys(link).find(k => k.startsWith('__reactFiber$'))];
    let text;
    for (let n = 0; fiber && n < 45; n++, fiber = fiber.return) {
      const props = fiber.memoizedProps || {}, media = props.media || props['media$key'];
      if (media && Object.hasOwn(media, 'caption')) {
        text = typeof media.caption?.text === 'string' ? media.caption.text : '';
        break;
      }
    }
    if (text === undefined) continue;
    seen.add(url.href);
    posts.push({url: url.href, text});
  }
  return posts;
}
