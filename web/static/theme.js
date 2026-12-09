(() => {
  const scheme = document.querySelector('meta[name="color-scheme"]');
  let selected = "light dark";
  try {
    const stored = localStorage.getItem("orion-theme");
    if (stored === "light" || stored === "dark") selected = stored;
  } catch {
    selected = "light dark";
  }
  scheme.content = selected;
  const dark = selected === "dark" || (selected === "light dark" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.querySelector('meta[name="theme-color"]').content = dark ? "#0f1114" : "#f1f3f4";
})();
