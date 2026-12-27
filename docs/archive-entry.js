// Keep the server-rendered document usable until the archive can take over.
const report = location.pathname.startsWith("/master-series");
const root =
  report || location.pathname === "/" || location.pathname === "/index.html";
const legacy =
  [...new URLSearchParams(location.search).keys()].some(
    (k) => !/^utm_|^(gclid|fbclid)$/.test(k),
  ) ||
  (location.hash &&
    !/^#(?:home|master|find|station|group|player|view|from)(?:[/]|$)/.test(
      location.hash,
    ));
if (root && legacy) {
  const entry = document.createElement("script");
  entry.type = "module";
  entry.src = report
    ? "/master-series.js?v=20260916-quality"
    : "/app.js?v=20261227-rendered-data";
  document.body.append(entry);
} else if (!legacy) {
  import("./archive.js?v=3cp2").catch(console.error);
}
