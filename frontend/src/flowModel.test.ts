import { describe, expect, it } from "vitest";
import { ROW_ADAPTERS, downstreamOf, fromDefinition, outputPorts, splitList, toDefinition, upstreamOf, wouldCycle } from "./flowModel";

describe("definition conversion", () => {
  it("round-trips nodes, positions and ports", () => {
    const nodes = [
      { id: "s", type: "source" as const, position: { x: 1, y: 2 }, config: { connection: "c", object: "a.csv" } },
      { id: "r", type: "route" as const, position: { x: 3, y: 4 }, config: { routes: [{ name: "us", condition: "x" }] } },
      { id: "j", type: "join" as const, position: { x: 5, y: 6 }, config: {} },
    ];
    const edges = [
      { id: "1", source: "s", target: "r" },
      { id: "2", source: "r", target: "j", sourceHandle: "us", targetHandle: "left" },
    ];
    const def = toDefinition(nodes, edges);
    expect(def.edges).toEqual([{ source: "s", target: "r" }, { source: "r", target: "j", source_port: "us", target_port: "left" }]);
    const back = fromDefinition(def);
    expect(back.nodes.map((n) => n.position)).toEqual(nodes.map((n) => n.position));
    expect(back.edges[1].sourceHandle).toBe("us");
    expect(back.edges[1].targetHandle).toBe("left");
  });
  it("does not leak a handle id as source_port for non-route nodes", () => {
    const nodes = [{ id: "a", type: "filter" as const, position: { x: 0, y: 0 }, config: {} },
      { id: "b", type: "target" as const, position: { x: 0, y: 0 }, config: {} }];
    expect(toDefinition(nodes, [{ id: "e", source: "a", target: "b", sourceHandle: "x" }]).edges[0].source_port).toBeUndefined();
  });
  it("lays out nodes lacking saved positions", () => {
    const { nodes } = fromDefinition({ nodes: [{ id: "a", type: "source", config: {} }], edges: [] });
    expect(nodes[0].position).toEqual({ x: 80, y: 60 });
  });
});

describe("graph helpers", () => {
  it("detects cycles and self loops", () => {
    const e = [{ source: "a", target: "b" }, { source: "b", target: "c" }];
    expect(wouldCycle(e, "c", "a")).toBe(true);
    expect(wouldCycle(e, "a", "c")).toBe(false);
    expect(wouldCycle(e, "a", "a")).toBe(true);
  });
  it("route ports include default", () => {
    expect(outputPorts("route", { routes: [{ name: "us" }, { name: "" }] })).toEqual(["us", "default"]);
    expect(outputPorts("filter", {})).toBeUndefined();
  });
});

describe("row adapters", () => {
  it("map: round-trips source/expr/const", () => {
    const a = ROW_ADAPTERS.map!;
    for (const row of [{ target: "a", source: "x" }, { target: "b", expr: "upper(x)" }, { target: "c", const: "K" }]) {
      expect(a.out(a.in(row))).toEqual(row);
    }
  });
  it("validate: parameter maps to the right backend key", () => {
    const a = ROW_ADAPTERS.validate!;
    expect(a.out({ field: "f", kind: "allowed", param: "a, b" })).toMatchObject({ values: ["a", "b"] });
    expect(a.out({ field: "f", kind: "maxlen", param: "5" })).toMatchObject({ max: 5 });
    expect(a.out({ field: "f", kind: "regex", param: "a.*" })).toMatchObject({ pattern: "a.*" });
    expect(a.out({ field: "f", kind: "required", param: "" })).not.toHaveProperty("pattern");
    expect(a.in({ field: "f", kind: "allowed", values: ["a", "b"] }).param).toBe("a,b");
  });
  it("splitList trims and drops blanks", () => expect(splitList(" a, ,b ,")).toEqual(["a", "b"]));
});

describe("schema context for mapping suggestions", () => {
  const n = (id: string, type: any, config: Record<string, unknown> = {}) => ({ id, type, config });
  const e = (source: string, target: string) => ({ source, target });
  it("finds the source and target through pass-through steps", () => {
    const g = { nodes: [n("s", "source"), n("f", "filter"), n("m", "map"), n("d", "dedupe"), n("t", "target")], edges: [e("s", "f"), e("f", "m"), e("m", "d"), e("d", "t")] };
    expect(upstreamOf(g, "m")).toEqual({ kind: "source", node: "s" });
    expect(downstreamOf(g, "m")).toEqual({ kind: "target", node: "t" });
  });
  it("uses an earlier map step's output names, but not when it keeps unmapped fields", () => {
    const m1 = n("m1", "map", { mappings: [{ target: "a", source: "x" }, { target: "b", const: "1" }] });
    const g = { nodes: [n("s", "source"), m1, n("m2", "map"), n("t", "target")], edges: [e("s", "m1"), e("m1", "m2"), e("m2", "t")] };
    expect(upstreamOf(g, "m2")).toEqual({ kind: "names", names: ["a", "b"] });
    m1.config.keep_unmapped = true;
    expect(upstreamOf(g, "m2").kind).toBe("none");
  });
  it("refuses to guess across joins, unions, branches and missing connections", () => {
    const g = { nodes: [n("a", "source"), n("b", "source"), n("j", "join"), n("m", "map"), n("r", "route"), n("t", "target")], edges: [e("a", "j"), e("b", "j"), e("j", "m"), e("m", "r"), e("r", "t")] };
    expect(upstreamOf(g, "m")).toMatchObject({ kind: "none", reason: expect.stringContaining("join") });
    expect(downstreamOf(g, "m")).toMatchObject({ kind: "none", reason: expect.stringContaining("route") });
    expect(upstreamOf({ nodes: [n("m", "map")], edges: [] }, "m").kind).toBe("none");
    expect(downstreamOf({ nodes: [n("m", "map"), n("t", "target"), n("t2", "target")], edges: [e("m", "t"), e("m", "t2")] }, "m")).toMatchObject({ kind: "none" });
  });
});
