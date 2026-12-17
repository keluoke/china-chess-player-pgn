const pending = new Map();
export const slot = (s, n) =>
  Array.from(s).reduce((v, c) => (v * 31 + c.codePointAt(0)) % n, 0);
async function json(path, cache = "default") {
  const r = await fetch(path, { cache });
  if (!r.ok) throw Error("Archive HTTP " + r.status);
  return r.json();
}
const manifest = json("/archive-data/manifest.json", "no-cache");
export async function part(key) {
  const ref = (
    key === "home" || key === "index" ? await manifest : await part("index")
  )[key];
  if (!ref) {
    if (key.startsWith("s")) return [];
    throw Error("Archive unavailable");
  }
  const [digest] = ref;
  if (!/^[0-9a-f]{32}$/.test(digest)) throw Error("Archive version");
  if (!pending.has(key)) {
    pending.set(
      key,
      json("/archive-data/v/" + digest + ".json").catch((e) => {
        pending.delete(key);
        throw e;
      }),
    );
    if (pending.size > 20) pending.delete(pending.keys().next().value);
  }
  return pending.get(key);
}
export async function homeFile() {
  const home = await part("home");
  if (home.snapshot !== (await manifest).snapshot)
    throw Error("Snapshot mismatch");
  return home;
}
export async function smallest(keys) {
  const files = await part("index");
  return keys.reduce((a, b) =>
    (files[a]?.[1] || 0) <= (files[b]?.[1] || 0) ? a : b,
  );
}
