import { describe, expect, it } from "vitest";
import { build, checkModel, compile, emptyModel, friendlyProblem, importCanvas, newBlock, newPart, newRow, newRule, newVRow, parseSimple, ref, type MapRowS, type Op } from "./simpleModel";
import type { FlowDefinition } from "./flowModel";

function row(op: Op, target: string, a: string[] = [], extra: Partial<MapRowS> = {}): MapRowS {
  const r = newRow(op); r.target = target; a.forEach((v, i) => { r.a[i] = v; }); return Object.assign(r, extra);
}
const expr = (r: MapRowS) => { const b = build(r); return b.kind === "expr" ? b.expr : b; };

describe("operations build the right expression", () => {
  it("copy / fixed", () => {
    expect(build(row("copy", "t", ["id"]))).toEqual({ kind: "source", source: "id" });
    expect(build(row("copy", "t", ["First Name"]))).toEqual({ kind: "source", source: "First Name" });
    expect(build(row("fixed", "t", ["HR"]))).toEqual({ kind: "const", value: "HR" });
  });
  it("join (concatenate) mixes columns and text, skipping blanks", () => {
    const r = row("join", "full");
    const p1 = newPart("col"); p1.value = "first"; const p2 = newPart("text"); p2.value = " "; const p3 = newPart("col"); p3.value = "Last Name"; const p4 = newPart("text");
    r.parts = [p1, p2, p3, p4];
    expect(expr(r)).toBe('concat(first, " ", col("Last Name"))');
  });
  it("append / prepend", () => {
    expect(expr(row("append", "t", ["code", "-X"]))).toBe('concat(code, "-X")');
    expect(expr(row("prepend", "t", ["ID-", "code"]))).toBe('concat("ID-", code)');
  });
  it("substring is 1-based like a spreadsheet; length optional", () => {
    expect(expr(row("substr", "t", ["name", "1", "3"]))).toBe("substr(name, 0, 3)");
    expect(expr(row("substr", "t", ["name", "4", ""]))).toBe("substr(name, 3)");
    expect(expr(row("substr", "t", ["name", "", ""]))).toBe("substr(name, 0)");
  });
  it("left / right / case / trim / replace / pad", () => {
    expect(expr(row("left", "t", ["x", "2"]))).toBe("left(x, 2)");
    expect(expr(row("right", "t", ["x", "4"]))).toBe("right(x, 4)");
    for (const op of ["upper", "lower", "proper", "trim"] as Op[]) expect(expr(row(op, "t", ["x"]))).toBe(`${op}(x)`);
    expect(expr(row("replace", "t", ["x", "a", "b"]))).toBe('replace(x, "a", "b")');
    expect(expr(row("pad", "t", ["x", "5", "0"]))).toBe('lpad(x, 5, "0")');
    expect(expr(row("pad", "t", ["x", "5", ""]))).toBe('lpad(x, 5, " ")');
  });
  it("value map (static lookup) with each default mode, and quotes escaped", () => {
    const r = row("valuemap", "country_name", ["cc"]);
    const v1 = newVRow(); v1.from = "US"; v1.to = "United States"; const v2 = newVRow(); v2.from = 'D"E'; v2.to = "Germany"; const v3 = newVRow();
    r.vmap.rows = [v1, v2, v3];
    expect(expr(r)).toBe('map_value(cc, [["US", "United States"], ["D\\"E", "Germany"]], None)');
    r.vmap.mode = "keep"; expect(expr(r)).toContain("]], cc)");
    r.vmap.mode = "text"; r.vmap.text = "Other"; expect(expr(r)).toContain('"Other")');
  });
  it("names that are not plain identifiers go through col()", () => {
    expect(ref("a")).toBe("a"); expect(ref("First Name")).toBe('col("First Name")'); expect(ref("from")).toBe('col("from")'); expect(ref("1st")).toBe('col("1st")');
  });
  it("formula is passed through", () => expect(expr(row("formula", "t", [], { formula: " int(a) * 2 " }))).toBe("int(a) * 2"));
});

function sample() {
  const m = emptyModel(); const b = m.blocks[0];
  b.name = "Employees";
  b.source = { connection: "src", object: "employees.csv" };
  b.target = { connection: "out", object: "high.csv", key: "id, name" };
  b.filter = "int(salary) > 50000";
  const lk = row("lookup", "dept_name", ["dept"]); lk.lookup = { connection: "src", object: "depts.csv", matchColumn: "code", returnField: "name" };
  b.rows = [row("copy", "id", ["id"]), row("formula", "bonus", [], { formula: "int(salary) * 0.1" }), row("fixed", "system", ["HR"]), lk, newRow()];
  const v = newRule(); v.field = "bonus"; v.kind = "allowed"; v.param = "1, 2"; v.action = "warn"; b.rules = [v];
  return m;
}

describe("compile", () => {
  it("builds source -> filter -> lookup -> map -> checks -> target and ignores blank rows", () => {
    const d = compile(sample());
    expect(d.nodes.map((n) => n.id)).toEqual(["b1_src", "b1_filter", "b1_ref1", "b1_lookup1", "b1_map", "b1_validate", "b1_target"]);
    expect(d.edges).toEqual([
      { source: "b1_src", target: "b1_filter" }, { source: "b1_filter", target: "b1_lookup1", target_port: "main" },
      { source: "b1_ref1", target: "b1_lookup1", target_port: "ref" }, { source: "b1_lookup1", target: "b1_map" },
      { source: "b1_map", target: "b1_validate" }, { source: "b1_validate", target: "b1_target" }]);
    expect((d.nodes.find((n) => n.id === "b1_map")!.config as { mappings: unknown[] }).mappings).toEqual([
      { target: "id", source: "id" }, { target: "bonus", expr: "int(salary) * 0.1" }, { target: "system", const: "HR" }, { target: "dept_name", source: "dept_name__lk" }]);
    expect(d.nodes.find((n) => n.id === "b1_lookup1")!.config).toEqual({ keys: ["dept"], ref_keys: ["code"], fields: [{ ref: "name", as: "dept_name__lk" }], on_miss: "null" });
  });
  it("keeps several mappings independent and round-trips through ui.simple", () => {
    const m = sample(); const b2 = newBlock(2); b2.source = { connection: "s", object: "a.csv" }; b2.target = { connection: "o", object: "b.csv", key: "" };
    b2.rows = [row("copy", "x", ["x"])]; m.blocks.push(b2);
    const d = compile(m);
    expect(d.edges.filter((e) => e.source.startsWith("b1") && e.target.startsWith("b2"))).toEqual([]);
    expect(parseSimple(d)).toEqual(m);
  });
  it("upgrades a first-generation (version 1) sheet", () => {
    const v1 = { version: 1, blocks: [{ id: "b", name: "Old", source: { connection: "c", object: "a" }, target: { connection: "c", object: "b", key: "" }, filter: "", rules: [],
      rows: [{ id: "1", type: "asis", source: "x", target: "x", formula: "", defaultValue: "", lookup: { connection: "", object: "", matchColumn: "", returnField: "" } },
             { id: "2", type: "default", source: "", target: "y", formula: "", defaultValue: "Z", lookup: { connection: "", object: "", matchColumn: "", returnField: "" } }] }] };
    const m = parseSimple({ nodes: [], edges: [], ui: { positions: {}, simple: v1 } })!;
    expect(m.version).toBe(2);
    expect(build(m.blocks[0].rows[0])).toEqual({ kind: "source", source: "x" });
    expect(build(m.blocks[0].rows[1])).toEqual({ kind: "const", value: "Z" });
  });
});

describe("checkModel", () => {
  it("accepts a complete sheet", () => expect(checkModel(sample())).toEqual([]));
  it("explains problems in plain language", () => {
    const m = emptyModel(); m.blocks[0].rows = [row("substr", "a", ["n", "0", "x"]), row("valuemap", "b", ["c"]), row("left", "c", ["n", ""]), row("append", "d", ["n", ""])];
    const p = checkModel(m).join(" | ");
    expect(p).toContain("source connection"); expect(p).toContain("start must be a whole number"); expect(p).toContain("length must be a whole number");
    expect(p).toContain("add at least one value to translate"); expect(p).toContain("how many characters"); expect(p).toContain("text to append");
  });
  it("flags duplicate target fields", () => {
    const m = sample(); m.blocks[0].rows[1].target = "id";
    expect(checkModel(m).some((x) => x.includes("more than once"))).toBe(true);
  });
});

describe("friendlyProblem", () => {
  it("names the mapping and step", () => {
    expect(friendlyProblem(sample(), "b1_map: unknown field 'x'")).toBe("Employees › Mapping: unknown field 'x'");
    expect(friendlyProblem(sample(), "plain")).toBe("plain");
  });
});

const S = (id: string, object: string, connection = "demo_source") => ({ id, type: "source" as const, config: { connection, object } });
const T = (id: string, object: string, key: string[]) => ({ id, type: "target" as const, config: { connection: "demo_target", object, key } });
const cols = async () => ["order_id", "customer_id", "product_id", "region", "amount"];

describe("importCanvas", () => {
  const employees: FlowDefinition = {
    nodes: [S("src", "employees.csv"),
      { id: "val", type: "validate", config: { rules: [{ field: "salary", kind: "required", severity: "error", action: "reject" }] } },
      { id: "flt", type: "filter", config: { condition: "int(salary) > 50000" } },
      { id: "map", type: "map", config: { mappings: [{ target: "id", source: "id" }, { target: "pay", source: "salary" }, { target: "bonus", expr: "int(salary) * 0.1" },
        { target: "dept", expr: "upper(department)" }, { target: "sys", const: "HR" }] } },
      T("tgt", "high.csv", ["id"])],
    edges: [{ source: "src", target: "val" }, { source: "val", target: "flt" }, { source: "flt", target: "map" }, { source: "map", target: "tgt" }],
  };
  it("converts a chain, recognises simple expressions, and re-points a source-field check", async () => {
    const r = await importCanvas(employees);
    expect(r.skipped).toEqual([]);
    const b = r.model.blocks[0];
    expect(b.filter).toBe("int(salary) > 50000");
    expect(b.rows.map((x) => [x.op, x.a[0], x.target, x.formula])).toEqual([
      ["copy", "id", "id", ""], ["copy", "salary", "pay", ""], ["formula", "", "bonus", "int(salary) * 0.1"], ["upper", "department", "dept", "upper(department)"], ["fixed", "HR", "sys", ""]]);
    expect(b.rules.map((x) => [x.field, x.kind, x.action])).toEqual([["pay", "required", "reject"]]);
    expect(checkModel(r.model)).toEqual([]);
  });
  it("turns a lookup with no mapping step into pass-through rows plus lookup rows", async () => {
    const d: FlowDefinition = {
      nodes: [S("orders", "orders.csv"), S("prod", "products.csv"),
        { id: "lk", type: "lookup", config: { keys: ["product_id"], ref_keys: ["product_id"], fields: [{ ref: "product_name", as: "product_name" }, { ref: "category", as: "category" }], on_miss: "null" } },
        T("tgt", "enriched.csv", ["order_id"])],
      edges: [{ source: "orders", target: "lk", target_port: "main" }, { source: "prod", target: "lk", target_port: "ref" }, { source: "lk", target: "tgt" }],
    };
    const rows = (await importCanvas(d, cols)).model.blocks[0].rows;
    expect(rows.filter((x) => x.op === "copy").map((x) => x.target)).toEqual(["order_id", "customer_id", "product_id", "region", "amount"]);
    expect(rows.filter((x) => x.op === "lookup").map((x) => [x.a[0], x.target, x.lookup.object, x.lookup.matchColumn, x.lookup.returnField]))
      .toEqual([["product_id", "product_name", "products.csv", "product_id", "product_name"], ["product_id", "category", "products.csv", "product_id", "category"]]);
  });
  it("skips chains that need the canvas and keeps the rest", async () => {
    const d: FlowDefinition = {
      nodes: [S("a", "orders.csv"), { id: "agg", type: "aggregate", config: { group_by: ["region"], aggregations: [] } }, T("t1", "sales.csv", ["region"]), S("b", "employees.csv"), T("t2", "copy.csv", ["id"])],
      edges: [{ source: "a", target: "agg" }, { source: "agg", target: "t1" }, { source: "b", target: "t2" }],
    };
    const r = await importCanvas(d, async () => ["id", "name"]);
    expect(r.skipped).toEqual([{ target: "t1", reason: 'uses a "aggregate" step (agg)' }]);
    expect(r.model.blocks).toHaveLength(1);
  });
});
