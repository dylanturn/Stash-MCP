/* Only Stash creates these frames. Author scripts can request height or suggest
   a document, which the reader confirms with a link in the surrounding UI. */
window.addEventListener('message', function(event) {
  const data = event.data;
  if (event.origin !== 'null' || !data || typeof data.stashPreview !== 'string') return;
  const frame = Array.from(document.querySelectorAll('iframe[data-stash-preview]')).find(
    item => item.contentWindow === event.source && item.dataset.stashPreview === data.stashPreview
  );
  if (!frame) return;
  if (data.type === 'height' && Number.isFinite(data.value)) {
    frame.style.height = Math.max(80, Math.min(1200, Math.ceil(data.value))) + 'px';
  } else if (data.type === 'link' && Number.isSafeInteger(data.value) && data.value >= 0) {
    const target = JSON.parse(frame.dataset.previewLinks)[data.value];
    if (!target) return;
    // Paths come from the server-owned list outside the frame. Navigating the
    // host still requires a real click on a separate host-controlled anchor.
    const link = frame.nextElementSibling;
    link.href = target;
    link.textContent = 'Open ' + decodeURIComponent(new URL(target, location.origin).pathname.slice('/ui/browse/'.length));
    link.hidden = false;
    link.focus({preventScroll: true});
  }
});

// Existing bookmarks may use the original heading slug. The sanitizer namespaces
// document IDs so headings cannot collide with application elements.
function scrollToDocumentAnchor() {
  let slug;
  try { slug = decodeURIComponent(location.hash.slice(1)); } catch { return; }
  if (slug && !document.getElementById(slug)) {
    document.getElementById('stash-doc-' + slug)?.scrollIntoView();
  }
}
window.addEventListener('DOMContentLoaded', scrollToDocumentAnchor);
window.addEventListener('hashchange', scrollToDocumentAnchor);
