// Apply the saved palette before the stylesheet paints, under script-src 'self'.
try {
  if (localStorage.getItem("benchslip-theme") === "yoke") document.documentElement.dataset.theme = "yoke";
} catch { /* The standard palette also works without storage. */ }
