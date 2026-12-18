import { Fragment, useState } from "react";
import type { PreviewResult } from "../api";

function Cell({ v }: { v: unknown }) {
  if (v === null || v === undefined) return <span className="null">null</span>;
  if (v === "") return <span className="null">(empty)</span>;
  const s = typeof v === "object" ? JSON.stringify(v) : String(v);
  return <span title={s.length > 40 ? s : undefined}>{s.length > 60 ? s.slice(0, 60) + "…" : s}</span>;
}

/** Presentational: renders one preview result. All data comes from the server's preview endpoint. */
export function PreviewResultView({ r, stale, onSelectNode }: { r: PreviewResult; stale: boolean; onSelectNode: (id: string) => void }) {
  const [open, setOpen] = useState<number | null>(null);
  const srcEntries = Object.entries(r.sources);
  return (
    <div className="pv">
      <div className="row pv-sum" aria-live="polite">
        <strong>{r.node}</strong>
        <span>{r.rows_in_sample.toLocaleString()} row{r.rows_in_sample === 1 ? "" : "s"} in sample</span>
        <span className={r.rejected ? "err" : "muted"}>{r.rejected} rejected</span>
        <span className="muted">{r.elapsed_ms} ms</span>
        {r.projected_to_target_columns && <span className="badge neutral">as written to target columns</span>}
        {stale && <span className="badge warn" title="The canvas was edited after this preview ran">outdated — canvas changed</span>}
      </div>
      {r.warnings.map((w, i) => <div key={i} className="banner warn-banner" role="status">{w}</div>)}
      {srcEntries.length > 0 && (
        <p className="muted small">Sources read: {srcEntries.map(([id, s]) =>
          <span key={id} className="chip">{id} · {s.rows_read.toLocaleString()} rows{s.truncated ? " (sampled)" : ""}{s.role === "reference" ? " · reference" : ""}</span>)}</p>)}
      {r.rows.length === 0 ? <p className="muted">This node produced no rows from the sample.</p> : (
        <div className="pv-table"><table className="small">
          <thead><tr><th>#</th>{r.columns.map((c) => <th key={c}>{c}</th>)}</tr></thead>
          <tbody>{r.rows.map((row, i) => <tr key={i}><td className="muted">{i + 1}</td>
            {r.columns.map((c) => <td key={c}><Cell v={row[c]} /></td>)}</tr>)}</tbody></table></div>)}
      {r.more_rows && <p className="muted small">Showing the first {r.rows_returned} of {r.rows_in_sample.toLocaleString()} sample rows.</p>}
      {r.errors_total > 0 && (<>
        <h4>Rows rejected or flagged ({r.errors_total}{r.errors_total > r.errors.length ? `, first ${r.errors.length} shown` : ""})</h4>
        <table className="small"><thead><tr><th>Node</th><th>Record</th><th>Field</th><th>Severity</th><th>Message</th><th /></tr></thead>
          <tbody>{r.errors.map((e, i) => (<Fragment key={i}>
            <tr><td><button className="link-btn" onClick={() => onSelectNode(e.node_id)}>{e.node_id}</button></td><td>{e.record_key}</td>
              <td>{e.field ?? "—"}</td><td><span className={`badge ${e.severity === "error" ? "bad" : "warn"}`}>{e.severity}</span></td>
              <td>{e.message}</td><td><button onClick={() => setOpen(open === i ? null : i)} aria-expanded={open === i}>{open === i ? "Hide" : "Record"}</button></td></tr>
            {open === i && <tr><td colSpan={6}><pre className="mono small">{JSON.stringify(e.payload, null, 2)}</pre></td></tr>}</Fragment>))}</tbody></table></>)}
    </div>
  );
}
