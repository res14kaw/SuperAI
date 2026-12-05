const navigation = performance.getEntriesByType('navigation')[0];
if (navigation?.redirectCount && navigation.type !== 'reload') {
  fetch('/api/status', { cache: 'no-store', credentials: 'same-origin' }).then((response) => {
    if (response.ok) location.reload();
  }).catch(() => {});
}
