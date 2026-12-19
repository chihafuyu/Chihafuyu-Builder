// Sets the theme before first paint so there is no flash of the wrong
// palette. Keep the storage key in sync with app.js (THEME_STORAGE_KEY).
(function () {
  var theme = "system";
  try {
    theme = localStorage.getItem("chihafuyu-builder-theme") || "system";
  } catch (error) {
    theme = "system";
  }
  document.documentElement.dataset.theme = theme;
})();
