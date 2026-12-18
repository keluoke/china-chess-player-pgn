import { part } from "./data.js?v=3cp2";
export async function roster(g, profiles, register, esc) {
  if (g.r) return;
  const [rounds, rows] = await part("g" + g.t);
  if (g.r) return;
  if (rounds.length !== g.rounds || rows.length !== g.p)
    throw Error("Invalid standings");
  g.p = rows.map(([p, name, alias]) => {
    if (!profiles[p[3]]) register({ [p[3]]: [name, alias] });
    g.map[p[0]] = p;
    return p;
  });
  g.r = rounds.map((r) =>
    r.map(([a, b, result, board]) => [a, b, esc(result), esc(board)]),
  );
}
