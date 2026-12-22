import { describe, expect, it } from "vitest";
import { fieldsOut, inputFields, upstreamSourceIds, type FlowGraph, type SourceFields } from "./fieldFlow";

const f = (...n: string[]) => ({ ok: true as const, fields: n.map((name) => ({ name })) });
const names = (r: { ok: boolean; fields?: { name: string }[] }) => (r.ok ? r.fields!.map((x) => x.name) : "NOT OK");
const reason = (r: { ok: boolean; reason?: string }) => (r.ok ? "" : r.reason);
const node = (id: string, type: string, config: Record<string, unknown> = {}) => ({ id, type: type as never, config });
const edge = (source: string, target: string, targetPort?: string, sourcePort?: string) => ({ source, target, targetPort, sourcePort });

const sources: SourceFields = {
  emp: f("employee_id", "employee_number", "first_name", "last_name", "department_id", "annual_salary", "hire_date"),
  dept: f("department_id", "department_code", "department_name", "location_id"),
};

describe("fields flowing through a flow", () => {
  it("a source gives its discovered fields, or says why it cannot", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("t", "target")], edges: [edge("emp", "t")] };
    expect(names(inputFields(g, "t", undefined, sources))).toEqual(sources.emp && (sources.emp as { fields: { name: string }[] }).fields.map((x) => x.name));
    expect(reason(inputFields(g, "t", undefined, {}))).toContain("not known yet");
    expect(reason(inputFields({ nodes: [node("t", "target")], edges: [] }, "t", undefined, sources))).toContain("nothing is connected");
  });

  it("filter, dedupe, validate and route pass the fields through unchanged", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("flt", "filter"), node("dd", "dedupe"), node("val", "validate"), node("rt", "route"), node("t", "target")],
      edges: [edge("emp", "flt"), edge("flt", "dd"), edge("dd", "val"), edge("val", "rt"), edge("rt", "t", undefined, "default")] };
    expect(names(inputFields(g, "t", undefined, sources))).toHaveLength(7);
  });

  it("a map gives its target names; with 'keep unmapped' the input fields come first and a mapped name replaces rather than repeats", () => {
    const maps = [{ target: "full_name", expr: "first_name + ' ' + last_name" }, { target: "annual_salary", source: "annual_salary" }, { target: "", source: "x" }];
    const g = (keep: boolean): FlowGraph => ({ nodes: [node("emp", "source"), node("m", "map", { mappings: maps, keep_unmapped: keep }), node("t", "target")], edges: [edge("emp", "m"), edge("m", "t")] });
    expect(names(inputFields(g(false), "t", undefined, sources))).toEqual(["full_name", "annual_salary"]);
    expect(names(inputFields(g(true), "t", undefined, sources))).toEqual(["employee_id", "employee_number", "first_name", "last_name", "department_id", "annual_salary", "hire_date", "full_name"]);
    expect(reason(inputFields({ nodes: [node("emp", "source"), node("m", "map", { mappings: [] }), node("t", "target")], edges: [edge("emp", "m"), edge("m", "t")] }, "t", undefined, sources))).toContain("no mappings");
  });

  it("a lookup adds the fields it brings in, under their output name", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("lk", "lookup", { fields: [{ ref: "department_name", as: "dept_name" }, { ref: "location_id" }, { ref: "" }] }), node("t", "target")],
      edges: [edge("emp", "lk", "main"), edge("lk", "t")] };
    const out = names(inputFields(g, "t", undefined, sources)) as string[];
    expect(out.slice(-2)).toEqual(["dept_name", "location_id"]);
    expect(out).toHaveLength(9);
  });

  it("a join reads each side by its port, and renames a clashing right field with the prefix", () => {
    const g = (extra: Record<string, unknown> = {}): FlowGraph => ({ nodes: [node("emp", "source"), node("dept", "source"), node("j", "join", extra), node("t", "target")],
      edges: [edge("emp", "j", "left"), edge("dept", "j", "right"), edge("j", "t")] });
    expect(names(inputFields(g(), "j", "left", sources))).toContain("employee_number");
    expect(names(inputFields(g(), "j", "right", sources))).toEqual(["department_id", "department_code", "department_name", "location_id"]);
    const out = names(inputFields(g(), "t", undefined, sources)) as string[];
    expect(out).toContain("right_department_id");  // both sides have department_id: default prefix right_
    expect(out).toContain("department_name");
    expect(names(inputFields(g({ right_prefix: "dept_" }), "t", undefined, sources))).toContain("dept_department_id");
    expect(reason(inputFields({ ...g(), edges: [edge("emp", "j", "left"), edge("j", "t")] }, "t", undefined, sources))).toContain("right input");
  });

  it("a union adds the columns it lists, then every input's fields without repeats", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("dept", "source"), node("u", "union", { columns: ["department_id"] }), node("t", "target")],
      edges: [edge("emp", "u"), edge("dept", "u"), edge("u", "t")] };
    const out = names(inputFields(g, "t", undefined, sources)) as string[];
    expect(out[0]).toBe("department_id");
    expect(new Set(out).size).toBe(out.length);
    expect(out).toContain("department_code");
    expect(out).toContain("hire_date");
  });

  it("an aggregate gives its group by columns and its outputs", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("a", "aggregate", { group_by: ["department_id"], aggregations: [{ target: "headcount", func: "count" }, { target: "total_salary", func: "sum", field: "annual_salary" }] }), node("t", "target")],
      edges: [edge("emp", "a"), edge("a", "t")] };
    expect(names(inputFields(g, "t", undefined, sources))).toEqual(["department_id", "headcount", "total_salary"]);
  });

  it("a source that is not known yet blocks everything after it, with the reason", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("flt", "filter"), node("m", "map", { mappings: [{ target: "a", source: "b" }], keep_unmapped: true })], edges: [edge("emp", "flt"), edge("flt", "m")] };
    expect(reason(fieldsOut(g, "m", {}))).toContain("source 'emp'");
  });

  it("a loop does not hang", () => {
    const g: FlowGraph = { nodes: [node("a", "filter"), node("b", "filter")], edges: [edge("a", "b"), edge("b", "a")] };
    expect(reason(fieldsOut(g, "a", sources))).toContain("too deeply nested");
  });

  it("finds every source behind a step, through other steps", () => {
    const g: FlowGraph = { nodes: [node("emp", "source"), node("dept", "source"), node("other", "source"), node("flt", "filter"), node("j", "join"), node("t", "target")],
      edges: [edge("emp", "flt"), edge("flt", "j", "left"), edge("dept", "j", "right"), edge("j", "t"), edge("other", "other_t")] };
    expect(upstreamSourceIds(g, "t").sort()).toEqual(["dept", "emp"]);
    expect(upstreamSourceIds(g, "emp")).toEqual([]);
  });
});
