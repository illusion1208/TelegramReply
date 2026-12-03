// Read only the rendered conversation rows; direction comes from Threads metadata.
(rows) => rows.map(row => {
  const fiberKey = Object.keys(row).find(key => key.startsWith('__reactFiber$'));
  const root = fiberKey && row[fiberKey];
  let message, direction, contentType;
  const seen = new Set();
  function visit(fiber, depth) {
    if (!fiber || depth > 40 || seen.has(fiber)) return;
    seen.add(fiber);
    const props = fiber.memoizedProps || {};
    if (props.item?.as_micg_interface) message = props.item.as_micg_interface;
    if (typeof props.value?.isViewerMessage === 'boolean') {
      direction = {out: props.value.isViewerMessage, id: props.value.messageId};
    }
    if (props.message?.content_type) contentType = props.message.content_type;
    visit(fiber.child, depth + 1);
    if (fiber !== root) visit(fiber.sibling, depth + 1);
  }
  visit(root, 0);
  if (message?.content?.as_admin_text) return {admin: true};
  if (!message?.message_id || !direction || direction.id !== message.message_id) return {unknown: true};
  const text = [...row.querySelectorAll('span[dir="auto"]')].filter(span => {
    if (span.querySelector('span[dir="auto"]') || span.closest('[aria-hidden="true"]')) return false;
    let fiber = span[Object.keys(span).find(key => key.startsWith('__reactFiber$'))];
    for (let n = 0; fiber && fiber !== root && n < 20; n++, fiber = fiber.return) {
      if (fiber.memoizedProps?.timestampMs) return false;
    }
    return true;
  }).map(span => span.innerText.trim()).filter(Boolean).join('\n');
  return {key: message.message_id, out: direction.out, raw_text: contentType === 'TEXT' ? text : '',
          timestamp_ms: message.timestamp_ms};
})
