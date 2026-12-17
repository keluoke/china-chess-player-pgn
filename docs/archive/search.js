import { slot, part, smallest } from "./data.js";
export const clean = (s) => s.toLowerCase().replace(/[\s·年]/g, "");
export const hit = (s, q) =>
  q
    .trim()
    .split(/\s+/)
    .every((w) => clean(s).includes(clean(w)));
export async function candidates(q, firstPage) {
  const term = clean(q);
  if (
    firstPage &&
    /^[a-z0-9]{0,3}$/.test(term) &&
    !q.trim().match(/\s/) &&
    !q.includes("年") &&
    (await part("index"))["top" + term]
  ) {
    const [count, rows] = await part("top" + term);
    return { count, rows };
  }
  const anchors = new Set();
  for (const term of q.trim().split(/\s+/)) {
    const chars = Array.from(clean(term));
    for (let i = 0; i < chars.length; i++) {
      for (let n = 1; n <= 3 && n + i <= chars.length; n++) {
        const word = chars.slice(i, i + n).join("");
        if (
          /[^\x00-\x7f]/.test(word)
            ? n === 1
            : n === 3 || (n === 2 && !/^\d+$/.test(word))
        )
          anchors.add("s" + slot(word, 2048));
      }
    }
  }
  const key = anchors.size
    ? await smallest([...anchors])
    : clean(q)
      ? "sshort"
      : "sbrowse";
  const rows = (await part(key)).filter(([id, raw, , , , , , alias]) =>
    hit(raw + " " + (alias || "") + " " + id, q),
  );
  return { rows };
}
