export type Change = {
  kind: "same" | "added" | "removed";
  before?: number;
  after?: number;
  text: string;
};

// Trim common ends first. Bound the LCS matrix for large inputs and represent
// a very large replacement as removals and additions without dropping any line.
export function diff(before: string, after: string) {
  const a = before.split("\n"), b = after.split("\n");
  const lines: Change[] = [];
  let i = 0, j = 0;
  function keep() {
    lines.push({ kind: "same", text: a[i]!, before: ++i, after: ++j });
  }
  function add() { lines.push({ kind: "added", text: b[j]!, after: ++j }); }
  function remove() { lines.push({ kind: "removed", text: a[i]!, before: ++i }); }

  while (i < a.length && j < b.length && a[i] === b[j]) keep();
  let m = a.length, n = b.length;
  while (m > i && n > j && a[m - 1] === b[n - 1]) { m--; n--; }

  const top = i, left = j, width = n - j + 1;
  const cells = (m - i + 1) * width;
  const compact = cells > 1000000;
  if (compact) {
    while (i < m) remove();
    while (j < n) add();
  } else {
    const lcs = new Uint32Array(cells);
    const pos = (x: number, y: number) => (x - top) * width + (y - left);
    for (let x = m - 1; x >= top; x--) {
      for (let y = n - 1; y >= left; y--) {
        lcs[pos(x, y)] = a[x] === b[y]
          ? 1 + lcs[pos(x + 1, y + 1)]!
          : Math.max(lcs[pos(x + 1, y)]!, lcs[pos(x, y + 1)]!);
      }
    }
    while (i < m || j < n) {
      if (i < m && j < n && a[i] === b[j]) keep();
      else if (j >= n || (i < m && lcs[pos(i + 1, j)]! >= lcs[pos(i, j + 1)]!)) remove();
      else add();
    }
  }
  while (i < a.length) keep();
  const added = lines.filter((line) => line.kind === "added").length;
  const removed = lines.filter((line) => line.kind === "removed").length;
  return { added, removed, compact, lines };
}
