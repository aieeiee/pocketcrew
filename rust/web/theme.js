// Apply only a previously selected theme. The OS preference never overrides first launch.
try {
  if (localStorage.getItem('pocketcrew.theme') === 'dark') {
    document.documentElement.dataset.theme = 'dark';
  }
} catch { /* Storage blocked. The in-page switch still works. */ }
