// Search behind the searchable drop-downs (tables / views and columns). Pure functions, so they are unit-tested without a browser.

export interface PickerObject { name: string; schema: string | null; kind: "table" | "view" | "file" }

/** The value stored in a flow for an object: SCHEMA.NAME when the database reports a schema, else NAME. */
export const objectValue = (o: PickerObject) => (o.schema ? `${o.schema}.${o.name}` : o.name);

/**
 * Items matching `query`, best matches first. Case-insensitive; every word of the query must appear in full(item)
 * ("sales cust" finds SALES.CUSTOMERS). Ranking: exact name, then name starts with the query, then a word of the name
 * (after _ . $ / - or a space) starts with it, then anywhere; ties sorted by full(item). An empty query returns every item, sorted.
 */
export function rankBy<T>(pool: T[], query: string, name: (x: T) => string, full: (x: T) => string = name): T[] {
  const q = query.trim().toLowerCase();
  const byFull = (a: T, b: T) => full(a).localeCompare(full(b), undefined, { sensitivity: "base" });
  if (!q) return [...pool].sort(byFull);
  const words = q.split(/\s+/);
  const scored: [number, T][] = [];
  for (const o of pool) {
    const n = name(o).toLowerCase();
    const f = full(o).toLowerCase();
    if (!words.every((w) => f.includes(w))) continue;
    const score = f === q || n === q ? 0
      : n.startsWith(q) || f.startsWith(q) ? 1
      : n.split(/[_.$ /-]/).some((part) => part.startsWith(words[0])) ? 2
      : 3;
    scored.push([score, o]);
  }
  return scored.sort((a, b) => a[0] - b[0] || byFull(a[1], b[1])).map(([, o]) => o);
}

/** Tables / views for the object picker, optionally only one kind. */
export function filterObjects(items: PickerObject[], query: string, kind?: "table" | "view" | "file" | null): PickerObject[] {
  return rankBy(kind ? items.filter((o) => o.kind === kind) : items, query, (o) => o.name, objectValue);
}

export interface PickerColumn { name: string; type?: string; nullable?: boolean }

/** Columns for a column picker. Columns already chosen (`exclude`, any case) are left out. Original column order when nothing is typed. */
export function filterColumns(items: PickerColumn[], query: string, exclude: string[] = []): PickerColumn[] {
  const taken = new Set(exclude.map((x) => x.toLowerCase()));
  const pool = items.filter((c) => !taken.has(c.name.toLowerCase()));
  return query.trim() ? rankBy(pool, query, (c) => c.name) : pool;
}

/** Text typed into a multi-column field -> names. Commas, semicolons and new lines separate; blanks and repeats (any case) are dropped. */
export function splitNames(text: string, already: string[] = []): string[] {
  const seen = new Set(already.map((x) => x.toLowerCase()));
  const out: string[] = [];
  for (const raw of text.split(/[,;\n]/)) {
    const n = raw.trim();
    if (n && !seen.has(n.toLowerCase())) { seen.add(n.toLowerCase()); out.push(n); }
  }
  return out;
}
