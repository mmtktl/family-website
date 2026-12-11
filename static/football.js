/* Resolve on-device: no geolocation permission and no third-party requests. */
(() => {
  const root = document.querySelector('[data-football-zone]');
  if (!root) return;
  const syncZone = () => {
    try {
      const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (!zone) return;
      document.cookie = `family-timezone=${encodeURIComponent(zone)}; Path=/; SameSite=Lax${location.protocol === 'https:' ? '; Secure' : ''}`;
      const url = new URL(location.href);
      if (root.dataset.footballZone !== zone && url.searchParams.get('tz') !== zone) {
        url.searchParams.set('tz', zone);
        location.replace(url);
      }
    } catch (_) {
      // Keep explicitly labelled server times if this browser cannot detect a zone.
    }
  };
  syncZone();
  // Recheck when returning to the tab, including after travelling or OS changes.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncZone();
  });
  window.addEventListener('pageshow', syncZone);
})();
