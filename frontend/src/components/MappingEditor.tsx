import type { MapRow } from "../api";

const kindOf = (r: MapRow) => ("expr" in r ? "expr" : "source" in r ? "source" : "const");
const valueOf = (r: MapRow) => String(r.expr ?? r.source ?? r.const ?? "");
const build = (target: string, kind: string, value: string): MapRow => (kind === "expr" ? { target, expr: value } : kind === "const" ? { target, const: value } : { target, source: value });

/** Editable list of field mappings (target + source | expr | const). Shared by the template page; same shape as a map node. */
export function MappingEditor({ rows, onChange, disabled }: { rows: MapRow[]; onChange: (r: MapRow[]) => void; disabled?: boolean }) {
  return (
    <div className="mapping-editor">
      {rows.map((r, i) => (
        <div className="row" key={i}>
          <label>Target field<input value={r.target} disabled={disabled} onChange={(e) => onChange(rows.map((x, j) => (j === i ? build(e.target.value, kindOf(x), valueOf(x)) : x)))} /></label>
          <label>Type<select value={kindOf(r)} disabled={disabled} onChange={(e) => onChange(rows.map((x, j) => (j === i ? build(x.target, e.target.value, valueOf(x)) : x)))}>
            <option>source</option><option>expr</option><option>const</option></select></label>
          <label className="grow">Value<input value={valueOf(r)} disabled={disabled} onChange={(e) => onChange(rows.map((x, j) => (j === i ? build(x.target, kindOf(x), e.target.value) : x)))} /></label>
          <button type="button" disabled={disabled} aria-label={`Remove mapping ${r.target || i + 1}`} onClick={() => onChange(rows.filter((_, j) => j !== i))}>Remove</button>
        </div>))}
      <button type="button" disabled={disabled} onClick={() => onChange([...rows, { target: "", source: "" }])}>+ Add mapping</button>
    </div>
  );
}
