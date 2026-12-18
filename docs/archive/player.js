import { part, slot } from "./data.js?v=3cp2";
export async function profile(id) {
  if (!/^(?:\d+|r\d+-\d+|domestic-[a-f0-9]+)$/.test(id)) return;
  return (await part("p" + slot(id, 128)))[id];
}
export function playerPath(id, from) {
  return /^\d+$/.test(id)
    ? "/players/fide-" + id + (from ? "#from/" + from : "")
    : "/#player/" + id + (from ? "/" + from : "");
}
