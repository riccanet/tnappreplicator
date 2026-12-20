// Applies the saved look before the stylesheet paints, so there is no flash of the default theme.
try {
  const t = localStorage.getItem('appsync-theme');
  if (['signal', 'ledger', 'blueprint', 'swiss', 'riso', 'brutalist', 'transit'].includes(t)) document.documentElement.dataset.theme = t;
} catch { /* storage unavailable */ }
