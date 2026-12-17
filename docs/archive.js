import { part, homeFile } from "./archive/data.js";
import { hit, candidates } from "./archive/search.js";
import { profile, playerPath } from "./archive/player.js";
import { roster } from "./archive/master.js";
const shell =
  '\n<header><div class="wrap nav"><a class="brand" href="#home"><span class="logo">♞</span><span>Chess<b>DB</b></span></a><nav class="menu"></nav><div class="header-links"><a href="/leaderboards">排行榜</a><a href="/brilliancies">实战妙手</a></div><button class="tag" data-click="about">数据说明　ⓘ</button></div></header>\n<main></main><footer class="bar"><nav><a href="/events">赛事与棋谱</a><a href="/leaderboards">排行榜</a><a href="/brilliancies">实战妙手</a><a href="/coverage">收录范围</a><a href="/contribute">数据纠错</a><a href="/?classic=1">经典版</a></nav><span>ChessDB　·　中国国际象棋档案</span><button data-click="about">数据说明 ↗</button></footer><dialog></dialog>\n<template id="art"><svg class="art" viewBox="0 0 490 340" fill="none" aria-hidden="true">\n<defs><linearGradient id="gold" x1="0" y1="0" x2=".89" y2=".45"><stop stop-color="#fff6db"/><stop offset=".5" stop-color="#eddaa7"/><stop offset="1" stop-color="#bb9153"/></linearGradient><linearGradient id="side"><stop stop-color="#b99153"/><stop offset="1" stop-color="#69522f"/></linearGradient><pattern id="board" width="118" height="82" patternUnits="userSpaceOnUse" patternTransform="matrix(1 .25 -1.1 .36 0 0)"><path fill="#d8e6bf" opacity=".13" d="M0 0h59v41H0zM59 41h59v41H59z"/></pattern></defs>\n<g stroke="#e0d4a9" opacity=".24"><circle cx="277" cy="184" r="151"/><circle cx="277" cy="184" r="167"/><path d="M0 184H490M277 0V340M68 308L442 0M105 0L490 302"/></g><path fill="url(#board)" d="M0 275L490 160V340H0Z"/>\n<ellipse cx="297" cy="295" rx="143" ry="18" fill="#032e26" opacity=".5"/>\n<g transform="translate(20 4)"><path fill="url(#side)" d="M190 235Q269 163 227 137L163 173L133 147L191 77L214 37L255 56Q366 61 344 227L326 255Z"/>\n<path fill="url(#gold)" d="M181 233Q184 206 220 184Q261 159 239 119Q225 141 189 147L167 166Q141 166 132 143L163 99L177 75L204 64L210 33L234 55L254 42L251 62Q342 97 314 234Z"/>\n<path d="M251 62Q348 95 314 234L278 234Q324 133 251 62" fill="#987039"/><path d="M181 233Q194 204 234 187Q271 171 239 119Q255 159 218 181Q184 202 181 233" fill="#fffae1"/>\n<path d="M189 96L212 85L201 100Z M144 142L155 137L150 146Z" fill="#694923"/><path stroke="#ffedc6" stroke-width="3" d="M166 102L136 144M178 77L203 67M266 65Q343 94 327 207"/>\n<path d="M172 230H325L333 248H165Z" fill="url(#gold)"/><path d="M165 248H333L324 258H175Z" fill="url(#side)"/><path d="M175 258H324L349 281H149Z" fill="url(#gold)"/><path d="M149 281H349V292H149Z" fill="url(#side)"/><path stroke="#fff1cb" stroke-width="3" d="M154 279H345M176 232H323"/></g></svg></template>\n';
// All roster keys are stable FIDE IDs or isolated tournament/slot keys.
// Source display strings are encoded before insertion into HTML.
const style = document.createElement("link");
style.rel = "stylesheet";
style.href = "/archive.css?v=3cp1";
const styled = new Promise((resolve, reject) => {
  style.onload = resolve;
  style.onerror = reject;
});
document.head.append(style);
const $ = (s) => document.getElementById("archive")?.querySelector(s);
let main,
  years,
  G,
  lookupToken = 0,
  resultCount = 0,
  homeData,
  routeToken = 0;
const profiles = Object.create(null),
  stations = [],
  by = Object.create(null),
  otherById = new Map(),
  same = new Map();
const tone = (i) => String(i).charCodeAt(String(i).length - 1) % 4;
function register(rows) {
  for (const [i, [raw, alias, history, fed, title]] of Object.entries(rows)) {
    const h = {
      i,
      raw,
      name: esc(raw),
      key: raw + " " + alias + " " + i,
      id: history ? i : null,
      history,
      fed: esc(fed || ""),
      title: esc(title || ""),
      elo: history?.at(-1)?.[1],
      rows: [],
    };
    profiles[i] = h;
  }
}
function stationsFrom(rows) {
  G = rows;
  stations.length = 0;
  G.forEach((g) => {
    g.g = esc(g.g);
    g.s = esc(g.s);
    g.d = esc(g.d);
    by[g.t] = g;
    g.map = Object.create(null);
    g.key =
      g.y +
      " " +
      g.s +
      " 棋协大师赛 " +
      g.g +
      " " +
      g.y +
      g.s.replace(/站$/, "") +
      "大师赛";
    let s = stations.find((s) => s.s == g.s && s.y == g.y);
    if (!s) {
      s = { s: g.s, y: g.y, d: g.d, t: g.t, list: [] };
      stations.push(s);
    }
    s.list.push(g);
    g.parent = s;
  });
  stations.forEach((s) => {
    s.list.sort(
      (a, b) =>
        Number(/^(公开|棋协大师)/.test(b.g)) -
        Number(/^(公开|棋协大师)/.test(a.g)),
    );
    s.key = s.list.map((g) => g.key).join(" ");
    s.count = sum(s.list, (g) => (Array.isArray(g.p) ? g.p.length : g.p));
  });
  years = [...new Set(G.map((g) => g.y))];
}
const loadRounds = (g) => roster(g, profiles, register, esc);
function eventRow([id, title, date, label]) {
  return {
    id,
    title: esc(title),
    d: esc(date || ""),
    y: String(date || "").slice(0, 4),
    key: [title, label, date].join(" "),
  };
}
async function openProfile(id) {
  const record = await profile(id);
  if (!record) return;
  const [fields, count, rows, games, events] = record;
  register({ [id]: fields });
  const h = profiles[id];
  same.set(h.raw, count);
  h.rows = rows.map(([t, p]) => ({ g: by[t], p }));
  h.games = games;
  for (const e of events) otherById.set(String(e[0]), eventRow(e));
  return h;
}
function failure() {
  return '<div class="empty">数据暂时无法读取或已更新，请刷新重试。 <button class="btn" data-click="refresh">刷新</button> <a class="link" href="/?classic=1">经典版</a></div>';
}
function more(h) {
  return h.id ? "/?view=interactive&fideID=" + h.i : "/?player=" + h.i;
}
function playerRow(h, compact = false) {
  let i = h.i,
    g = h.rows[0]?.g;
  const sub = h.id
    ? "FIDE " +
      i +
      (g ? " · " + g.s + " 等 " + h.rows.length + " 场" : " · " + h.fed)
    : g
      ? label(g) + " · " + g.g
      : "国内参赛记录";
  const href = !h.id && !g ? more(h) : playerPath(i);
  return (
    '<a class="row" href="' +
    href +
    '">' +
    av(h) +
    '<div class="grow"><strong>' +
    h.name +
    " " +
    (!compact && (h.names || same.get(h.raw)) > 1
      ? '<span class="tag amber">同名</span>'
      : "") +
    "</strong><small>" +
    sub +
    "</small></div>" +
    (h.id
      ? '<div class="right"><b class="rating">' +
        (h.elo || "—") +
        "</b><small>慢棋</small></div>"
      : '<span class="tag amber">单场记录</span>') +
    arrow +
    "</a>"
  );
}
function hot() {
  return (
    '<div class="hot">试试' +
    join(
      ["王梓鉴", "2025 杭州", "长沙站"],
      (q) => '<a href="#find/all/' + encodeURIComponent(q) + '">' + q + "</a>",
    ) +
    "</div>"
  );
}
function externalEvent(e) {
  return (
    '<a class="row" href="/?event=' +
    encodeURIComponent(e.id) +
    '"><div class="grow"><strong>' +
    e.title +
    "</strong><small>" +
    e.d +
    "</small></div>" +
    arrow +
    "</a>"
  );
}
const num = (n) => Number(n).toLocaleString("en-US"),
  sum = (ar, f) => ar.reduce((v, x) => v + f(x), 0),
  esc = (s) =>
    String(s)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;"),
  join = (ar, f) => ar.map(f).join(""),
  arrow = '<span class="arr">›</span>',
  icon =
    '<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>';
const av = (h) =>
    '<span class="avatar c' + tone(h.i) + '">' + esc(h.raw[0]) + "</span>",
  stats = (ar) =>
    '<div class="stats">' +
    join(
      ar,
      (x) => "<div><b>" + x[0] + "</b><small>" + x[1] + "</small></div>",
    ) +
    "</div>",
  tabs = (ar, sel) =>
    '<div class="tabs">' +
    join(
      ar,
      (x) =>
        '<a class="' +
        (x[0] == sel ? "on" : "") +
        '" href="#' +
        x[2] +
        '">' +
        x[1] +
        "</a>",
    ) +
    "</div>",
  crumb = (...a) =>
    '<div class="crumb"><a href="#home">首页</a>' +
    join(
      a,
      (x) =>
        " / " +
        (Array.isArray(x) ? '<a href="#' + x[1] + '">' + x[0] + "</a>" : x),
    ) +
    "</div>",
  empty = (t = "没有符合条件的记录") => '<div class="empty">' + t + "</div>",
  note = (t) => '<div class="note">' + t + "</div>",
  sel = (ar, v, fn) =>
    '<select aria-label="筛选" data-change="' +
    fn +
    '">' +
    join(
      ar,
      (x) => "<option " + (x == v ? "selected" : "") + ">" + x + "</option>",
    ) +
    "</select>",
  sid = (s) => "station/" + s.t,
  gid = (g) => "group/" + g.t,
  label = (g) => g.y + " · " + g.s,
  rank = (p) => (p[1] ? "第 " + p[1] + " 名" : "无名次");
let Q = "",
  mode = "",
  yr = "",
  site = "",
  view = "",
  people = [],
  events = [],
  limit = 20,
  active,
  query = "",
  tab = "",
  round = 1,
  page = 0,
  rr = "",
  order = "默认排序",
  searchId = 0;
function recent() {
  try {
    const r = JSON.parse(localStorage.chessdbRecent || "[]");
    return Array.isArray(r)
      ? r.filter((x) => typeof x == "string").slice(0, 5)
      : [];
  } catch {
    return [];
  }
}
function remember(q) {
  try {
    localStorage.chessdbRecent = JSON.stringify(
      [q, ...recent().filter((x) => x != q)].slice(0, 5),
    );
  } catch {}
}
function search(value = "", hero = false) {
  return (
    '<form class="search" data-submit="search">' +
    icon +
    '<input type="search" aria-label="搜索棋手或赛事" name="q" maxlength="60" autocomplete="off" value="' +
    esc(value) +
    '" placeholder="' +
    (innerWidth < 650
      ? "姓名、拼音、编号、赛事"
      : "搜索棋手姓名、拼音、FIDE ID 或赛事名称") +
    '"><button class="btn solid">搜索</button></form>'
  );
}
function goSearch(e) {
  e.preventDefault();
  let q = e.target.q.value.trim();
  if (q) remember(q);
  location.hash = "find/all/" + encodeURIComponent(q);
}
function stationRow(s) {
  let d = s.d.split("-");
  return (
    '<a class="row" href="#' +
    sid(s) +
    '"><div class="date">' +
    (d[1] ? d[1] + " 月<b>" + d[2] + "</b>" : d[0]) +
    '</div><div class="grow"><strong>' +
    s.y +
    " 棋协大师赛 · " +
    s.s +
    "</strong><small>" +
    s.list.length +
    " 个组别　" +
    num(s.count) +
    ' 人次</small></div><span class="tag desktop">已完赛</span>' +
    arrow +
    "</a>"
  );
}
function home() {
  main.innerHTML =
    '<section class="hero">' +
    $("#art").innerHTML +
    '<div class="kicker">CHESSDB　 /　 CHINA</div><h1>中国国际象棋档案</h1><p>查棋手、找比赛，回看每一轮成绩。</p>' +
    search("", true) +
    hot() +
    '</section><div class="columns"><section class="panel"><div class="bar"><h2>近期大师赛</h2><a class="link" href="#find/events">全部赛事 ↗</a></div>' +
    join(stations.slice(0, 5), stationRow) +
    '</section><section class="panel"><div class="bar"><h2>棋手档案</h2><a class="link" href="#find/players">更多棋手 ↗</a></div>' +
    join(
      Object.keys(homeData.featured)
        .sort((a, b) => profiles[b].elo - profiles[a].elo)
        .map((i) => profiles[i]),
      (h) => playerRow(h, true),
    ) +
    '</section></div><section class="head" style="margin-top:22px"><div class="bar"><div><div class="sub">专题　/　' +
    years.at(-1) +
    " — " +
    years[0] +
    '</div><h2>棋协大师赛</h2></div><a class="solid btn" href="#master/' +
    years[0] +
    '" >进入专题 →</a></div>' +
    stats([
      [stations.length, "站次含总决赛"],
      [G.length, "组别"],
      [num(sum(stations, (s) => s.count)), "参赛人次"],
      [num(sum(G, (g) => g.games)), "实战"],
    ]) +
    "</section>";
}
function find(m, q) {
  mode = m;
  Q = q;
  site = "全部分站";
  yr = "全部年份";
  limit = 20;
  main.innerHTML =
    '<div class="stack">' +
    crumb("查询") +
    "<h1>查找棋手与赛事</h1>" +
    search(q) +
    '<div id="rec"></div><div id="modes"></div><div class="filters">' +
    sel(["全部年份", ...years], yr, "year") +
    sel(["全部分站", ...new Set(stations.map((s) => s.s))], site, "site") +
    '<button class="link" data-click="reset">清空</button></div><div id="results" class="stack"></div></div>';
  let input = $("main input");
  input.oninput = () => {
    Q = input.value;
    clearTimeout(searchId);
    searchId = setTimeout(() => {
      if ($("#results")) lookup();
    }, 160);
  };
  if (!q && recent().length)
    $("#rec").innerHTML =
      '<div class="filters"><small>最近</small>' +
      join(
        recent(),
        (x) =>
          '<a class="tag" href="#find/all/' +
          encodeURIComponent(x) +
          '">' +
          esc(x) +
          "</a>",
      ) +
      '<button class="mut" data-click="clear">清除</button></div>';
  lookup();
}
async function lookup(requested = 20) {
  const token = ++lookupToken,
    q = Q,
    screen = routeToken;
  limit = 20;
  const result = $("#results");
  result.setAttribute("aria-busy", "true");
  try {
    const [{ rows: matches, count }, catalog] = await Promise.all([
      candidates(
        q,
        requested === 20 && yr === "全部年份" && site === "全部分站",
      ),
      part("events"),
    ]);
    if (token !== lookupToken || screen !== routeToken || Q !== q) return;
    limit = requested;
    const profileList = matches.map(
      ([i, raw, elo, fed, names, ids, played]) => ({
        i,
        raw,
        name: esc(raw),
        elo,
        fed: esc(fed || ""),
        names,
        id: /^\d+$/.test(i),
        rows: ids.map((id) => ({ g: by[id] })),
        played,
      }),
    );
    let suitable = (g) =>
      (yr == "全部年份" || g.y == yr) && (site == "全部分站" || g.s == site);
    people = profileList.filter(
      (h) =>
        (yr == "全部年份" && site == "全部分站") ||
        h.rows.some((r) => suitable(r.g)) ||
        (site == "全部分站" && h.played.includes(String(yr))),
    );
    resultCount = count ?? people.length;
    if (Q.trim()) {
      const exact = (h) => h.i === Q.trim() || h.raw === Q.trim();
      people.sort((a, b) => Number(exact(b)) - Number(exact(a)));
    }
    events = stations.filter((s) => suitable(s) && hit(s.key, Q));
    if (site == "全部分站")
      events.push(
        ...catalog.map(eventRow).filter((e) => suitable(e) && hit(e.key, Q)),
      );
    $("#modes").innerHTML =
      '<div class="tabs">' +
      join(
        [
          ["all", "全部"],
          ["players", "棋手 " + num(resultCount)],
          ["events", "赛事 " + events.length],
        ],
        ([m, l]) =>
          '<button class="' +
          (m == mode ? "on" : "") +
          '" data-click="mode:' +
          m +
          '">' +
          l +
          "</button>",
      ) +
      "</div>";
    history.replaceState(
      null,
      "",
      "#find/" +
        mode +
        "/" +
        encodeURIComponent(Q) +
        "/" +
        encodeURIComponent(yr) +
        "/" +
        encodeURIComponent(site),
    );
    listResults();
  } catch (e) {
    if (token === lookupToken && screen === routeToken)
      result.innerHTML = failure();
    console.error(e);
  } finally {
    if (token === lookupToken) result.removeAttribute("aria-busy");
  }
}
function listResults() {
  let html = "";
  for (let k of ["players", "events"]) {
    if (mode != "all" && mode != k) continue;
    let pp = k == "players",
      arr = pp ? people : events,
      ln = mode == "all" && people.length && events.length ? 4 : limit;
    if (!arr.length) continue;
    html +=
      '<section class="panel"><div class="bar"><h2>' +
      (pp ? "棋手" : "赛事") +
      " · " +
      num(pp ? resultCount : arr.length) +
      "</h2><small>" +
      (pp ? "含独立参赛记录" : "含其他赛事档案") +
      "</small></div>" +
      join(arr.slice(0, ln), (v) =>
        pp ? playerRow(v) : v.list ? stationRow(v) : externalEvent(v),
      ) +
      ((pp ? resultCount : arr.length) > ln
        ? '<button class="row link" data-click="' +
          (ln === 4 ? "mode:" + k : "more") +
          '">查看更多 ↓</button>'
        : "") +
      "</section>";
  }
  $("#results").innerHTML =
    html ||
    empty(
      "没有找到匹配项" +
        (people.length || events.length
          ? "，请切换到「全部」查看其他结果"
          : "，请更换关键词或清空筛选"),
    );
}
function master(y) {
  let a = stations.filter((s) => s.y == y);
  main.innerHTML =
    '<div class="stack">' +
    crumb("赛事专题") +
    '<div class="hero" style="padding:28px"><div class="kicker">MASTER SERIES　 /　 ' +
    y +
    '</div><h1 style="font-size:31px">棋协大师赛</h1><p>' +
    a.length +
    " 站次　 ·　" +
    sum(a, (s) => s.list.length) +
    " 个组别　 ·　" +
    num(sum(a, (s) => s.count)) +
    " 人次</p></div>" +
    tabs(
      years.map((i) => [i, i, "master/" + i]),
      y,
    ) +
    '<div class="bar"><h2>分站与总决赛</h2>' +
    sel(["按日期", "按参赛人次", "按组别数量"], "按日期", "order:" + y + "") +
    '</div><div id="cards" class="grid"></div><a class="link" href="/master-series?classic=1">查看棋谱覆盖报告 ↗</a></div>';
  cards(y, 0);
}
function cards(y, o) {
  let a = stations.filter((s) => s.y == y);
  if (o)
    a.sort((x, z) =>
      o == 1 ? z.count - x.count : z.list.length - x.list.length,
    );
  $("#cards").innerHTML = join(
    a,
    (s) =>
      '<a class="panel" href="#' +
      sid(s) +
      '"><div class="bar"><span class="sub">' +
      s.d +
      '</span><span class="link">↗</span></div><h2>' +
      s.s +
      '</h2><div class="mut">' +
      s.list.length +
      " 组　·　" +
      num(s.count) +
      ' 人次</div><div style="height:4px;background:#edf1eb;border-radius:8px"><div style="height:100%;background:#489883;border-radius:8px;width:' +
      (s.count / Math.max(...a.map((x) => x.count))) * 100 +
      '%"></div></div></a>',
  );
}
function station(s) {
  main.innerHTML =
    '<div class="stack">' +
    crumb(["棋协大师赛", "master/" + s.y], s.s) +
    '<div class="head"><div class="bar"><h1>' +
    s.y +
    " 棋协大师赛 · " +
    s.s +
    '</h1><button class="btn" data-click="share">分享 ↗</button></div><p class="mut">' +
    s.d +
    "　·　已完赛</p>" +
    stats([
      [s.list.length, "组别"],
      [num(s.count), "人次"],
      [num(sum(s.list, (g) => g.games)), "实战"],
      [sum(s.list, (g) => g.replay), "有谱对局"],
    ]) +
    '</div><div class="panel"><div class="bar"><h2>各组成绩</h2><small>选择组别查看排名及配对</small></div>' +
    join(
      s.list,
      (g) =>
        '<a class="row" href="#' +
        gid(g) +
        '"><div class="grow"><strong>' +
        g.g +
        "</strong><small>" +
        (Array.isArray(g.p) ? g.p.length : g.p) +
        " 人 · " +
        g.rounds +
        " 轮　" +
        (g.replay ? g.replay + " 盘有谱" : "") +
        '</small></div><span class="link">查成绩</span>' +
        arrow +
        "</a>",
    ) +
    '</div><div class="panel pad stack"><h2>历届参赛人次</h2>' +
    join(
      stations.filter((x) => x.s == s.s),
      (x) =>
        '<a class="flex" href="#' +
        sid(x) +
        '">' +
        x.y +
        '<div class="grow"><div style="border-radius:4px;height:12px;background:' +
        (x == s ? "#14775e" : "#c7ded3") +
        ";width:" +
        (x.count /
          Math.max(...stations.filter((p) => p.s == s.s).map((p) => p.count))) *
          100 +
        '%"></div></div>' +
        x.count +
        arrow +
        "</a>",
    ) +
    "</div></div>";
}
function distribution(g) {
  let buckets = [0, 0, 0, 0, 0];
  g.p.forEach((p) => buckets[Math.min(4, Math.floor(p[2] / 2))]++);
  let older = G.filter(
    (a) =>
      a.s == g.s &&
      (a.g == g.g ||
        (/^(公开组|棋协大师组)$/.test(a.g) &&
          /^(公开组|棋协大师组)$/.test(g.g))),
  );
  return (
    '<div class="panel pad stack"><h2>本组积分分布</h2>' +
    join(
      buckets,
      (v, j) =>
        '<div class="flex"><span style="width:78px">' +
        ["0–1.5", "2–3.5", "4–5.5", "6–7.5", "8 及以上"][j] +
        '</span><div class="grow"><div style="height:12px;border-radius:4px;background:#469781;width:' +
        (100 * v) / Math.max(...buckets) +
        '%"></div></div><b>' +
        v +
        " 人</b></div>",
    ) +
    '</div><div class="panel"><div class="bar"><h2>同站历届前三名</h2></div>' +
    join(
      older,
      (a) =>
        '<a class="row" href="#' +
        gid(a) +
        '"><div class="grow"><strong>' +
        a.y +
        " · " +
        a.g +
        "</strong><small>" +
        a.top.map(([name, points]) => esc(name) + " " + points).join("　") +
        "</small></div>" +
        arrow +
        "</a>",
    ) +
    "</div>"
  );
}
function table(head, rows) {
  return (
    '<div class="scroll"><table class="table"><thead><tr>' +
    join(head.split("|"), (x) => "<th>" + x + "</th>") +
    "</tr></thead><tbody>" +
    rows +
    "</tbody></table></div>"
  );
}
function pl(g, n) {
  let p = g.map[n];
  return p
    ? '<a href="#player/' +
        p[3] +
        "/" +
        g.t +
        '">' +
        profiles[p[3]].name +
        "</a>"
    : "未配对";
}
function face(g, p) {
  return g.r.map((r, j) => {
    let v = r.find((x) => x[0] == p[0] || x[1] == p[0]);
    if (!v) return [j + 1, "—", "无配对", "—", ""];
    let b = v[1] == p[0],
      opp = v[b ? 0 : 1],
      z = v[2].split(" - "),
      score = z.length == 1 ? z[0] : z[+b],
      res = { 1: "胜", 0: "负", "½": "和", "+": "弃权胜", "-": "弃权负" }[
        score
      ];
    return [
      j + 1,
      opp ? (b ? "黑" : "白") : "—",
      opp ? pl(g, opp) : "未配对",
      opp ? res : score + " 分",
      opp ? (res == "胜" ? "win" : res == "负" ? "loss" : "") : "",
    ];
  });
}
function sheet(g, p) {
  return table(
    "轮次|执色|对手|结果",
    join(
      face(g, p),
      (v) =>
        '<tr><td><a href="#' +
        gid(g) +
        "/pairs/" +
        v[0] +
        "/" +
        p[0] +
        '">' +
        v[0] +
        " ↗</a></td><td>" +
        v[1] +
        "</td><td>" +
        v[2] +
        '</td><td class="' +
        v[4] +
        '">' +
        v[3] +
        "</td></tr>",
    ),
  );
}
function record(g, p) {
  let a = face(g, p).map((r) => r[3]);
  return ["胜", "和", "负"]
    .map((k) => a.filter((x) => x == k).length + k)
    .join(" ");
}
function group(g, t, r, n) {
  active = g;
  tab = t || "rank";
  round = Number(r) || 1;
  query = "";
  page = 0;
  let s = g.parent;
  main.innerHTML =
    '<div class="stack">' +
    crumb(["大师赛 " + s.y, "master/" + s.y], [s.s, sid(s)], g.g) +
    '<div class="bar"><h1>' +
    s.s +
    " · " +
    g.g +
    '</h1><button class="btn" data-click="share">分享 ↗</button></div>' +
    tabs(
      s.list.map((x) => [x.t, x.g, gid(x)]),
      g.t,
    ) +
    '<div class="panel"><div class="pad stack">' +
    tabs(
      [
        ["rank", "最终排名", gid(g)],
        ["pairs", "逐轮配对", gid(g) + "/pairs"],
        ["roster", "参赛名单", gid(g) + "/roster"],
      ],
      tab,
    ) +
    '<div class="filters">' +
    (tab == "pairs"
      ? sel(
          g.r.map((_, i) => "第 " + (i + 1) + " 轮"),
          "第 " + round + " 轮",
          "round",
        )
      : "") +
    '<label class="search">' +
    icon +
    '<input aria-label="组内搜索" type="search" placeholder="本组姓名、拼音或序号" data-input="query"></label></div></div><div id="table"></div></div><div class="mut"><a class="link" href="/?event=' +
    g.t +
    '">赛事详情与棋谱 ↗</a>　积分按原榜展示。胜和负只统计正常完赛的对局，轮空及弃权另列。</div>' +
    distribution(g) +
    "</div>";
  draw(+n);
  let on = $(".stack>.tabs .on");
  on.parentNode.scrollLeft = on.offsetLeft - on.parentNode.offsetLeft - 20;
}
function draw(n = 0) {
  let g = active,
    test = (x) =>
      x &&
      g.map[x] &&
      (hit(profiles[g.map[x][3]].key, query) || String(x) == query),
    pair = tab == "pairs",
    ro = tab == "roster",
    arr = pair
      ? g.r[round - 1].filter((x) => test(x[0]) || test(x[1]))
      : g.p.filter((x) => test(x[0]));
  if (ro) arr.sort((a, b) => a[0] - b[0]);
  if (n) {
    let i = arr.findIndex((x) => x[0] == n || (pair && x[1] == n));
    if (i >= 0) page = Math.floor(i / 20);
  }
  let rows = join(arr.slice(page * 20, page * 20 + 20), (x) =>
    pair
      ? '<tr class="' +
        (n && x.slice(0, 2).includes(n) ? "sel" : "") +
        '"><td>' +
        x[3] +
        "</td><td>" +
        pl(g, x[0]) +
        "</td><td>" +
        x[2] +
        "</td><td>" +
        pl(g, x[1]) +
        "</td></tr>"
      : '<tr><td class="' +
        (!ro && x[1] && x[1] <= 3 ? "rank" : "") +
        '">' +
        (ro ? x[0] : x[1] || "—") +
        "</td><td>" +
        pl(g, x[0]) +
        "</td><td>" +
        (ro ? profiles[x[3]].id || "—" : x[2]) +
        '</td><td><button class="link" data-click="expand:' +
        x[0] +
        '">逐轮 ＋</button></td></tr>',
  );
  $("#table").innerHTML = arr.length
    ? table(
        pair
          ? "台次|白方|结果|黑方"
          : ro
            ? "序号|姓名|FIDE ID|成绩"
            : "排名|姓名|积分|详情",
        rows,
      ) +
      '<div class="bar foot"><button class="btn" ' +
      (!page ? "disabled" : "") +
      ' data-click="prev">上一页</button><small>' +
      (page + 1) +
      " / " +
      Math.ceil(arr.length / 20) +
      " · " +
      arr.length +
      ' 条</small><button class="btn" ' +
      ((page + 1) * 20 >= arr.length ? "disabled" : "") +
      ' data-click="next">下一页</button></div>'
    : empty();
}
function backTable() {
  $("#table").parentNode.scrollIntoView();
}
function expand(el, n) {
  let tr = el.closest("tr"),
    open = el.textContent.includes("−");
  if (open) tr.nextElementSibling.remove();
  else
    tr.insertAdjacentHTML(
      "afterend",
      '<tr><td colspan="4"><div class="detail">' +
        sheet(active, active.map[n]) +
        "</div></td></tr>",
    );
  el.textContent = open ? "逐轮 ＋" : "逐轮 −";
}
function modal(html) {
  $("dialog").innerHTML =
    html + '<button class="solid btn" data-click="close">关闭</button>';
  $("dialog").showModal();
}
function player(h, from) {
  active = h;
  yr = "全部年份";
  site = "全部分站";
  let rows = h.rows,
    tt = sum(rows, (x) => x.g.rounds),
    pts = sum(rows, (x) => x.p[2]);
  const history = h.games || [];
  main.innerHTML =
    '<div class="stack">' +
    crumb(
      ...(from
        ? [[from.s + " · " + from.g, gid(from)]]
        : [["棋手库", "find/players"]]),
      h.name,
    ) +
    '<section class="head"><div class="bar"><div class="flex"><span class="avatar big c' +
    tone(h.i) +
    '">' +
    esc(h.raw[0]) +
    "</span><div><h1>" +
    h.name +
    "</h1><small>" +
    (h.id
      ? "FIDE ID　" + h.id + "　" + h.fed + " " + h.title
      : "仅此场参赛记录") +
    '</small></div></div><div class="filters">' +
    (h.id ? '<a class="btn" href="' + more(h) + '">棋谱与资料</a>' : "") +
    '<button class="btn" data-click="share">分享档案 ↗</button></div></div>' +
    (rows.length
      ? stats([
          [rows.length, "大师赛场次"],
          [tt, "轮次"],
          [pts, "总积分"],
          [((pts / tt) * 100).toFixed(1) + "%", "积分 / 轮次"],
        ])
      : "") +
    "</section>" +
    (h.id
      ? ""
      : note("本场未核实跨赛事身份，仅展示该场成绩，不合并同名记录。")) +
    ((h.names || same.get(h.raw)) > 1
      ? '<a class="bar note" href="#find/players/' +
        encodeURIComponent(h.raw) +
        '">存在同名记录，查看并区分 ' +
        arrow +
        "</a>"
      : "") +
    (rows.length
      ? '<div class="panel"><div class="bar"><h2>大师赛履历</h2><span class="tag">' +
        (h.id ? "来源编号匹配" : "单场记录") +
        '</span></div><div class="filters foot">' +
        sel(
          ["全部年份", ...new Set(rows.map((x) => x.g.y))],
          yr,
          "timelineYear",
        ) +
        sel(
          ["全部分站", ...new Set(rows.map((x) => x.g.s))],
          site,
          "timelineSite",
        ) +
        '</div><div id="timeline"></div></div>'
      : "") +
    (h.id
      ? '<section class="panel pad stack"><div class="bar"><h2>等级分变化</h2><span class="tag">FIDE · ' +
        homeData.month +
        '</span></div><div id="chart"></div></section>'
      : "") +
    (history.length
      ? '<div class="panel"><div class="bar"><h2>其他赛事履历</h2>' +
        sel(
          [
            "全部年份",
            ...new Set(
              history
                .map((r) => String(r[1] || "").slice(0, 4))
                .filter((y) => /^\d{4}$/.test(y))
                .sort()
                .reverse(),
            ),
          ],
          "全部年份",
          "history",
        ) +
        '</div><div id="other"></div></div>'
      : "") +
    (!history.length && !rows.length
      ? empty("尚未收录可关联的赛事履历，可通过「棋谱与资料」查看原始档案。")
      : "") +
    '<div class="mut">仅统计已收录并核实的参赛记录。总积分按原榜计算，胜和负仅计正常完赛对局。</div></div>';
  if (rows.length) timeline();
  if (h.id) chart(0);
  if (history.length) otherHistory();
}
function otherHistory(y = "全部年份") {
  const data = active.games.filter(
    (r) => y == "全部年份" || String(r[1]).startsWith(y),
  );
  $("#other").innerHTML = join(
    data,
    ([tid, date, rank]) =>
      '<a class="row" href="/?event=' +
      encodeURIComponent(tid) +
      '"><div class="grow"><strong>' +
      otherById.get(String(tid)).title +
      "</strong><small>" +
      esc(date || "日期待核") +
      "</small></div>" +
      (rank ? "第 " + esc(rank) + " 名" : "") +
      arrow +
      "</a>",
  );
}
function timeline() {
  const a = active.rows.filter(
    (x) =>
      (yr == "全部年份" || x.g.y == yr) &&
      (site == "全部分站" || x.g.s == site),
  );
  $("#timeline").innerHTML =
    join(
      a,
      ({ g, p }) =>
        '<details><summary class="row" style="cursor:pointer"><div class="grow"><strong>' +
        label(g) +
        "</strong><small>" +
        g.g +
        "　·　" +
        g.d +
        '</small></div><div class="right"><strong>' +
        p[2] +
        " / " +
        g.rounds +
        " 分</strong><small>" +
        rank(p) +
        " · " +
        (g.p.length || g.p) +
        ' 人</small></div><span class="link"><span class="shut">展开</span><span class="opened">收起</span></span></summary><div class="detail">正在加载逐轮成绩…</div></details>',
    ) || empty();
  document.querySelectorAll("#timeline details").forEach(
    (el, j) =>
      (el.ontoggle = async () => {
        if (!el.open) return;
        let { g, p } = a[j],
          body = el.querySelector(".detail");
        try {
          await loadRounds(g);
          body.innerHTML =
            '<div class="bar foot"><b>' +
            record(g, p) +
            '</b><a class="link" href="#' +
            gid(g) +
            '">查看全组 →</a></div>' +
            sheet(g, p);
        } catch {
          body.innerHTML = failure();
        }
      }),
  );
}
function chart(k) {
  const hist = active.history,
    latest = hist.at(-1);
  const v = hist.filter((r) => r[k + 1] > 0),
    vals = v.map((r) => r[k + 1]),
    max = Math.max(...vals),
    min = Math.min(...vals);
  const xy = v.map((r, j) => [
    40 + (j * 412) / Math.max(1, v.length - 1),
    102 - ((r[k + 1] - min) * 78) / Math.max(1, max - min),
  ]);
  $("#chart").innerHTML =
    '<div class="tabs">' +
    join(
      ["慢棋", "快棋", "超快棋"],
      (t, j) =>
        '<button class="' +
        (k == j ? "on" : "") +
        '" data-click="chart:' +
        j +
        '">' +
        t +
        " " +
        (latest[j + 1] || "—") +
        "</button>",
    ) +
    "</div>" +
    (v.length > 1
      ? '<svg class="chart" viewBox="0 0 492 146"><polygon fill="#e4f4eb" points="40,120 ' +
        xy.join(" ") +
        ' 452,120"/><polyline fill="none" stroke="#167357" stroke-width="3" points="' +
        xy.join(" ") +
        '"/>' +
        join(
          xy,
          ([x, y], j) =>
            '<circle cx="' +
            x +
            '" cy="' +
            y +
            '" r="4" fill="#137057"/>' +
            (j % Math.ceil(v.length / 6) == 0 || j == v.length - 1
              ? '<text x="' +
                x +
                '" y="' +
                (y - 10) +
                '" text-anchor="middle" fill="#235447">' +
                vals[j] +
                '</text><text x="' +
                x +
                '" y="140" text-anchor="middle" font-size="13" fill="#647971">' +
                v[j][0] +
                "</text>"
              : ""),
        ) +
        "</svg><small>仅连接有记录的月份，早期月份按采集时间归档。</small>"
      : empty(
          v.length
            ? v[0][0] + " 收录 " + vals[0] + " 分，暂无更多月份"
            : "暂无该时限等级分",
        ));
}
function shareURL() {
  return location.pathname.startsWith("/players/fide-")
    ? location.origin + location.pathname
    : location.href;
}
function share() {
  modal(
    '<h2>分享当前页面</h2><p>复制链接，直接打开这份记录。</p><input style="width:100%;padding:12px;background:#eef5ef" readonly value="' +
      esc(shareURL()) +
      '" data-click="select"><p><button class="btn" data-click="copy">复制链接</button></p>',
  );
}
async function copyURL(b) {
  try {
    await navigator.clipboard.writeText(shareURL());
    b.textContent = "已复制";
  } catch {
    $("dialog input").select();
    b.textContent = "请手动复制";
  }
}
function about() {
  modal(
    "<h2>数据说明</h2><p>收录 FIDE 中国棋手资料、国内参赛记录与赛事棋谱。大师赛专题按已公开赛果统计，分站按记录日期排列。点击棋手可查看已核实的参赛记录。</p><p>同名不自动合并。榜分以原始排名表为准，未配对不推断轮空或处罚。棋谱数量仅统计能匹配到配对的对局。</p><p>快照 " +
      esc(homeData.snapshot) +
      '</p><p><a class="link" href="/coverage">收录范围 ↗</a>　<a href="/contribute" class="link">提交纠错 ↗</a></p>',
  );
}
async function route() {
  const token = ++routeToken;
  clearTimeout(searchId);
  if ($("dialog").open) $("dialog").close();
  let [k, a, b, c, d] = location.hash
    .slice(1)
    .split("/")
    .map((v) => {
      try {
        return decodeURIComponent(v);
      } catch {
        return "";
      }
    });
  if (!k || k === "from" || k === "view") {
    const path = location.pathname;
    const playerID = path.match(/^\/players\/fide-(\d+)$/)?.[1];
    const eventID = path.match(/^\/events\/(\d+)$/)?.[1];
    if (playerID) [k, a, b] = ["player", playerID, a];
    else if (eventID) [k, a, b, c, d] = ["group", eventID, a, b, c];
    else if (path.includes("master-series")) k = "master";
  }
  let path = "/" + location.hash;
  if (k === "player" && /^\d+$/.test(a)) path = playerPath(a, by[b]?.t);
  if (k === "group" && by[a])
    path =
      "/events/" +
      a +
      (["pairs", "roster"].includes(b)
        ? "#view/" +
          b +
          [c, d]
            .filter((v) => /^\d+$/.test(v))
            .map((v) => "/" + v)
            .join("")
        : "");
  if (k === "master")
    path = "/master-series" + (a ? "#master/" + Number(a) : "");
  if (k === "home") path = "/";
  if (location.pathname + location.hash !== path)
    history.replaceState(null, "", path);

  if (k === "find" && !["events", "all", "players"].includes(a)) a = "all";
  $("nav").innerHTML = join(
    [
      ["home", "首页"],
      ["find/players", "棋手"],
      ["find/events", "赛事"],
      ["master/" + years[0], "棋协大师赛"],
    ],
    ([u, t]) =>
      '<a class="' +
      ((k == "player"
        ? "find/players"
        : k == "find"
          ? "find/" + a
          : ["master", "group", "station"].includes(k)
            ? "master/" + years[0]
            : "home") == u
        ? "on"
        : "") +
      '" href="#' +
      u +
      '">' +
      t +
      "</a>",
  );
  window.scrollTo(0, 0);
  try {
    if (k == "find") {
      find(a, b || "");
      if (c) {
        let filters = main.querySelectorAll("select");
        if (years.includes(Number(c))) yr = c;
        if (stations.some((s) => s.s == d)) site = d;
        filters[0].value = yr;
        filters[1].value = site;
        lookup();
      }
    } else if (k == "master")
      master(years.includes(Number(a)) ? Number(a) : years[0]);
    else if (k == "station" && by[a]) station(by[a].parent);
    else if (k == "group" && by[a]) {
      const g = by[a];
      if (!g.r) {
        main.innerHTML =
          '<div class="loader" role="status">正在加载组别成绩…</div>';
        await loadRounds(g);
        if (token !== routeToken) return;
      }
      group(
        g,
        ["roster", "pairs"].includes(b) ? b : "rank",
        Number.isInteger(+c) && +c > 0 && +c <= g.r.length ? +c : 1,
        d,
      );
    } else if (k == "player") {
      main.innerHTML = '<div class="loader">正在加载棋手档案…</div>';
      const h = await openProfile(a);
      if (token !== routeToken) return;
      if (h) player(h, by[b]);
      else main.innerHTML = empty("未找到该记录，请重新搜索。");
    } else if (["station", "player", "group"].includes(k))
      main.innerHTML = empty("未找到该记录，请重新搜索。");
    else home();
    document
      .querySelector('link[rel="canonical"]')
      ?.setAttribute("href", location.origin + location.pathname);
    document.title =
      ($("main h1")?.textContent || "中国国际象棋档案") + " · ChessDB";
    window.scrollTo(0, 0);
  } catch (error) {
    console.error(error);
    if (token === routeToken) main.innerHTML = failure();
  }
}
async function start() {
  [, homeData] = await Promise.all([styled, homeFile()]);
  const original =
    document.getElementById("source-content") ||
    document.getElementById("pageContent");
  const mount = document.createElement("div");
  mount.id = "archive";
  mount.innerHTML = shell;
  const actions = {
    about,
    refresh: () => location.reload(),
    reset: () => find(mode, ""),
    clear: (el) => {
      try {
        localStorage.removeItem("chessdbRecent");
      } catch {}
      el.parentNode.remove();
    },
    share,
    prev: () => {
      page--;
      draw();
      backTable();
    },
    next: () => {
      page++;
      draw();
      backTable();
    },
    close: (el) => el.closest("dialog").close(),
    select: (el) => el.select(),
    copy: copyURL,
    mode: (el, v) => {
      mode = v;
      lookup();
    },
    more: () => {
      if (resultCount > people.length && mode !== "events")
        return lookup(limit + 30);
      limit += 30;
      listResults();
    },
    expand: (el, n) => expand(el, +n),
    chart: (el, j) => chart(+j),
    query: (el) => {
      query = el.value;
      page = 0;
      draw();
    },
    year: (el) => {
      yr = el.value;
      lookup();
    },
    site: (el) => {
      site = el.value;
      lookup();
    },
    timelineYear: (el) => {
      yr = el.value;
      timeline();
    },
    timelineSite: (el) => {
      site = el.value;
      timeline();
    },
    history: (el) => otherHistory(el.value),
    order: (el, y) => cards(+y, el.selectedIndex),
    round: (el) =>
      (location.hash = gid(active) + "/pairs/" + (el.selectedIndex + 1)),
    search: (_, v, e) => goSearch(e),
  };
  for (const event of ["submit", "click", "input", "change"])
    mount.addEventListener(event, (e) => {
      if (
        event === "click" &&
        !e.metaKey &&
        !e.ctrlKey &&
        !e.altKey &&
        !e.shiftKey &&
        e.button === 0
      ) {
        const link = e.target.closest('a[href^="/players/fide-"]');
        if (link) {
          e.preventDefault();
          history.pushState(null, "", link.href);
          navigate();
          return;
        }
      }
      const el = e.target.closest("[data-" + event + "]");
      if (!el) return;
      const [name, arg] = el.dataset[event].split(":");
      if (Object.hasOwn(actions, name)) actions[name](el, arg, e);
    });
  for (const icon of document.querySelectorAll("link[rel=icon]"))
    icon.href = icon.href;
  document.body.prepend(mount);
  if (original) original.hidden = true;
  document.querySelectorAll("link[rel=stylesheet]").forEach((link) => {
    if (link !== style) link.disabled = true;
  });
  document.body.className = "archive-ready";
  main = mount.querySelector("main");
  register(homeData.featured);
  stationsFrom(homeData.groups);
  let previous = "";
  const navigate = () => {
    if (previous !== location.href) {
      route();
      previous = location.href;
    }
  };
  addEventListener("popstate", navigate);
  addEventListener("hashchange", navigate);

  navigate();
}
start().catch((e) => {
  console.error(e);
  if (main) main.innerHTML = failure();
  else style.remove();
});
