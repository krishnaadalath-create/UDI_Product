import { useState } from "react";
import { api, type SchemaField, type SuggestResult } from "../api";

export type SuggestInputs = { source: SchemaField[]; target: SchemaField[]; note?: string };
type Cfg = Record<string, unknown>;
type Row = { target: string; source?: string; expr?: string; const?: string };

/** "Suggest mappings from schemas" for a Map step. Suggestions are only proposals: nothing changes until the user applies the ticked rows,
 *  existing mappings are never overwritten, and every row says why it was suggested. */
export function SuggestPanel({ config, onChange, load }: { config: Cfg; onChange: (c: Cfg) => void; load: () => Promise<SuggestInputs> }) {
  const [state, setState] = useState<"idle" | "loading" | "done">("idle");
  const [err, setErr] = useState<string | null>(null);
  const [res, setRes] = useState<SuggestResult | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [pick, setPick] = useState<Record<string, boolean>>({});
  const [applied, setApplied] = useState<string | null>(null);

  async function run() {
    setState("loading"); setErr(null); setRes(null); setApplied(null);
    try {
      const inp = await load();
      const existing = (config.mappings as Row[] | undefined) ?? [];
      const r = await api<SuggestResult>("/flows/mapping-suggestions", { method: "POST", body: { source_fields: inp.source, target_fields: inp.target, existing } });
      setRes(r); setNote(inp.note ?? null);
      setPick(Object.fromEntries(r.suggestions.map((s) => [s.target, s.confidence !== "low"])));  // low-confidence rows start unticked
      setState("done");
    } catch (e) { setErr((e as Error).message); setState("idle"); }
  }
  function apply() {
    if (!res) return;
    const chosen = res.suggestions.filter((s) => pick[s.target]);
    const have = new Set(((config.mappings as Row[] | undefined) ?? []).map((m) => m.target));
    const add: Row[] = chosen.filter((s) => !have.has(s.target)).map((s) => (s.expr ? { target: s.target, expr: s.expr } : { target: s.target, source: s.source }));
    onChange({ ...config, mappings: [...((config.mappings as Row[] | undefined) ?? []), ...add] });
    setApplied(`Added ${add.length} mapping${add.length === 1 ? "" : "s"}. Use Preview to check the result.`);
    setRes(null); setState("idle");
  }
  const n = res ? res.suggestions.filter((s) => pick[s.target]).length : 0;

  return (
    <fieldset className="plain suggest" aria-label="Mapping suggestions">
      <legend>Suggestions</legend>
      <button type="button" onClick={run} disabled={state === "loading"}>{state === "loading" ? "Reading schemas…" : "Suggest mappings from schemas"}</button>
      <small className="muted">Reads the field lists of the source and the target in this environment (no data) and matches names and types.</small>
      {err && <div className="banner bad" role="alert" data-testid="suggest-error">{err}</div>}
      {applied && <div className="banner ok" role="status" data-testid="suggest-applied">{applied}</div>}
      {res && (<div data-testid="suggest-result">
        {note && <small className="muted">{note}</small>}
        {res.already_mapped.length > 0 && <small className="muted"> Already mapped, left alone: {res.already_mapped.join(", ")}.</small>}
        {!res.suggestions.length ? <p className="muted">No confident matches found.</p> : (
          <table className="small"><thead><tr><th /><th>Target</th><th>From</th><th>Confidence</th></tr></thead>
            <tbody>{res.suggestions.map((s) => (
              <tr key={s.target} data-testid={`sug-${s.target}`}>
                <td><input type="checkbox" aria-label={`Use suggestion for ${s.target}`} checked={!!pick[s.target]} onChange={(e) => setPick({ ...pick, [s.target]: e.target.checked })} /></td>
                <td className="mono">{s.target}</td>
                <td><span className="mono">{s.expr ?? s.source}</span><div className="muted">{s.reason}</div>
                  {s.warnings.map((w) => <div key={w} className="warn-text">⚠ {w}</div>)}</td>
                <td><span className={`badge ${s.confidence === "high" ? "ok" : s.confidence === "medium" ? "run" : "warn"}`}>{s.confidence}</span></td></tr>))}</tbody></table>)}
        {res.unmatched_targets.length > 0 && <p className="small" data-testid="sug-unmatched">No match for: {res.unmatched_targets.map((u) => u.required ? `${u.target} (required)` : u.target).join(", ")}</p>}
        {res.unused_sources.length > 0 && <p className="small muted">Source fields not used: {res.unused_sources.join(", ")}</p>}
        <div className="row"><button type="button" className="primary" disabled={!n} onClick={apply}>Add {n} selected</button>
          <button type="button" onClick={() => { setRes(null); setState("idle"); }}>Dismiss</button></div>
      </div>)}
    </fieldset>
  );
}
