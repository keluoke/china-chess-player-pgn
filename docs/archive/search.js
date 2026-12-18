import { slot, part } from "./data.js?v=3cp2";
export const clean = (s) => s.toLowerCase().replace(/[\s·年]/g, "");
export const hit = (s, q) =>
  q
    .trim()
    .split(/\s+/)
    .every((w) => clean(s).includes(clean(w)));

async function postings(meta, kind, word) {
  const key = kind + slot(word, meta.buckets);
  if (!Object.hasOwn(await part("index"), key)) return [];
  const bucket = await part(key);
  if (!Object.hasOwn(bucket, word)) return [];
  const ids = [];
  let total = 0,
    scale = 1;
  for (const char of atob(bucket[word])) {
    const digit = char.charCodeAt(0);
    total += (digit & 127) * scale;
    if (digit < 128) {
      ids.push(total);
      scale = 1;
    } else scale *= 128;
  }
  if (scale !== 1) throw Error("Invalid posting list");
  return ids;
}

async function match(meta, word) {
  const chars = Array.from(word);
  if (chars.length === 1) return postings(meta, "term", word);
  // Consecutive pairs must start at adjacent positions in the same record.
  const pairs = await Promise.all(
    chars.slice(1).map((c, i) => postings(meta, "term", chars[i] + c)),
  );
  let starts = pairs[0];
  for (let j = 1; j < pairs.length && starts.length; j++) {
    const offsets = new Set(pairs[j]);
    starts = starts.filter((x) => offsets.has(x + j));
  }
  return Array.from(new Set(starts.map((x) => Math.floor(x / meta.stride))));
}

async function select(q, filter) {
  const meta = await part("search");
  const words = new Set(q.trim().split(/\s+/).map(clean).filter(Boolean));
  const lists = Array.from(words, (w) => match(meta, w));
  if (filter) lists.push(postings(meta, "filter", filter));
  const [hits, strict] = await Promise.all([
    Promise.all(lists),
    q.trim() ? postings(meta, "exact", q.trim()) : [],
  ]);
  hits.sort((a, b) => a.length - b.length);
  let ids = hits.shift() || Array.from({ length: meta.total }, (_, i) => i);
  for (const list of hits) {
    const members = new Set(list);
    ids = ids.filter((id) => members.has(id));
  }
  const exact = new Set(strict);
  const persons = ids.filter((i) => i < meta.players);
  const players = persons
    .filter((i) => exact.has(i))
    .concat(persons.filter((i) => !exact.has(i)));
  const events = ids
    .filter((i) => i >= meta.players)
    .map((i) => i - meta.players);
  return { meta, players, events };
}

async function pageRows(kind, ids, page) {
  const pages = new Map();
  for (const id of ids) {
    const n = Math.floor(id / page);
    if (!pages.has(n)) pages.set(n, part(kind + n));
  }
  await Promise.all(pages.values());
  return Promise.all(
    ids.map(async (id) => (await pages.get(Math.floor(id / page)))[id % page]),
  );
}
let current;
export async function candidates(q, filter, mode, requested, stations) {
  const key = JSON.stringify([q, filter]);
  if (current?.key !== key) {
    const state = { key, task: select(q, filter), rows: [], catalog: [] };
    current = state;
    state.task.catch(() => {
      if (current === state) current = null;
    });
  }
  const state = current;
  const { meta, players, events } = await state.task;
  const limit =
    mode === "all" && players.length && events.length + stations
      ? 4
      : requested;
  const count = players.length;
  const eventCount = events.length + stations;
  const [more, other] = await Promise.all([
    pageRows(
      "rows",
      players.slice(state.rows.length, mode === "events" ? 0 : limit),
      meta.page,
    ),
    pageRows(
      "catalog",
      events.slice(
        state.catalog.length,
        mode === "players" ? 0 : Math.max(0, limit - stations),
      ),
      meta.page,
    ),
  ]);
  const rows = state.rows.concat(more),
    catalog = state.catalog.concat(other);
  if (rows.length <= limit && catalog.length <= limit) {
    state.rows = rows;
    state.catalog = catalog;
  }
  return {
    rows: rows.slice(0, limit),
    catalog: catalog.slice(0, limit),
    count,
    eventCount,
  };
}
