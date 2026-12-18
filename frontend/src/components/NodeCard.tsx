import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { CATEGORY, LABEL, inputPorts, hasInput, hasOutput, outputPorts, type NodeType } from "../flowModel";

export type UData = { nodeType: NodeType; config: Record<string, unknown>; hasError?: boolean };
export type UNode = Node<UData, "udi">;

function summary(t: NodeType, c: Record<string, unknown>): string {
  switch (t) {
    case "source": case "target": return c.object ? `${c.connection || "?"} · ${c.object}` : "not configured";
    case "map": return `${(c.mappings as unknown[] | undefined)?.length ?? 0} mappings`;
    case "filter": return String(c.condition || "no condition");
    case "join": return `${c.type ?? "inner"} on ${(c.left_keys as string[] | undefined)?.join(", ") || "?"}`;
    case "lookup": return `on ${(c.keys as string[] | undefined)?.join(", ") || "?"}`;
    case "validate": return `${(c.rules as unknown[] | undefined)?.length ?? 0} rules`;
    case "route": return `${(c.routes as unknown[] | undefined)?.length ?? 0} routes`;
    case "aggregate": return `by ${(c.group_by as string[] | undefined)?.join(", ") || "all"}`;
    case "dedupe": return `on ${(c.keys as string[] | undefined)?.join(", ") || "?"}`;
    default: return "";
  }
}

export function NodeCard({ id, data, selected }: NodeProps<UNode>) {
  const t = data.nodeType;
  const ins = inputPorts(t);
  const outs = outputPorts(t, data.config);
  const pct = (i: number, n: number) => `${((i + 1) * 100) / (n + 1)}%`;
  return (
    <div className={`node cat-${CATEGORY[t]} ${selected ? "selected" : ""} ${data.hasError ? "has-error" : ""} ${(ins && ins.length > 1) || (outs && outs.length > 2) ? "multiport" : ""}`}>
      {hasInput(t) && (ins
        ? ins.map((p, i) => <Handle key={p} id={p} type="target" position={Position.Left} style={{ top: pct(i, ins.length) }}>
          <span className="port in">{p}</span></Handle>)
        : <Handle type="target" position={Position.Left} />)}
      <div className="node-type">{LABEL[t]}</div>
      <div className="node-id">{id}</div>
      <div className="node-sum">{summary(t, data.config)}</div>
      {hasOutput(t) && (outs
        ? outs.map((p, i) => <Handle key={p} id={p} type="source" position={Position.Right} style={{ top: pct(i, outs.length) }}>
          <span className="port out">{p}</span></Handle>)
        : <Handle type="source" position={Position.Right} />)}
    </div>
  );
}
