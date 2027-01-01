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
    ? "/master-series.js?v=1903084603"
    : "/app.js?v=565c6a5f58";
  document.body.append(entry);
} else if (!legacy) {
  import("./archive.js?v=532b540510").catch(console.error);
}
