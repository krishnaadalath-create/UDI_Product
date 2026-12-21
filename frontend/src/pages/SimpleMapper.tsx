import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ApiError, api, type Connection, type Env, type FlowVersionInfo, type PreviewResult, type SchemaField } from "../api";
import { useAuth } from "../auth";
import { ErrorBanner, StatusBadge } from "../components/ui";
import { PreviewResultView } from "../components/PreviewPanel";
import {
  FORMULA_FUNCTIONS, OPS, OP_GROUPS, checkModel, compile, describe, emptyModel, friendlyProblem, ids, importCanvas, isPlainName, newBlock,
  newPart, newRow, newRule, newVRow, parseSimple, type BlockS, type ImportResult, type MapRowS, type Op, type RuleKind, type RuleS, type SimpleModel,
} from "../simpleModel";

const RULE_LABEL: Record<RuleKind, string> = {
  required: "is not empty", regex: "matches pattern", allowed: "is one of", maxlen: "is at most … long", type: "is a valid …", expr: "custom (formula)",
};
const RULE_HINT: Record<RuleKind, string> = {
  required: "", regex: "e.g. ^[^@\\s]+@[^@\\s]+$", allowed: "e.g. US, GB, DE", maxlen: "e.g. 50", type: "integer, number or date", expr: "e.g. int(salary) > 0",
};

async function discover(conn: string, object: string, env: string): Promise<SchemaField[]> {
  return (await api<{ fields: SchemaField[] }>(`/connections/${conn}/discover`, { method: "POST", body: { environment: env, object, options: {} } })).fields;
}

function ConnSelect({ value, onChange, conns, disabled }: { value: string; onChange: (v: string) => void; conns: Connection[]; disabled: boolean }) {
  return (
    <select value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} aria-label="Connection">
      <option value="">connection…</option>
      {conns.map((c) => <option key={c.code} value={c.code}>{c.name}</option>)}
    </select>
  );
}

function Page() {
  const { code } = useParams();
  const nav = useNavigate();
  const { can } = useAuth();
  const [model, setModel] = useState<SimpleModel>(emptyModel);
  const [meta, setMeta] = useState<{ version: number; status: string } | null>(null);
  const [foreign, setForeign] = useState(false);
  const [imported, setImported] = useState<ImportResult | null>(null);
  const [ack, setAck] = useState(false);
  const [conns, setConns] = useState<Connection[]>([]);
  const [envs, setEnvs] = useState<Env[]>([]);
  const [env, setEnv] = useState("");
  const [dirty, setDirty] = useState(false);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [problems, setProblems] = useState<string[] | null>(null);
  const [previews, setPreviews] = useState<{ block: string; r?: PreviewResult; err?: string }[]>([]);
  const [cols, setCols] = useState<Record<string, string[]>>({});

  const canEdit = can("flow.design");
  const canPreview = can("data.preview", env);

  useEffect(() => {
    let live = true;
    (async () => {
      try {
        const [vs, cs, es] = await Promise.all([
          api<{ items: FlowVersionInfo[] }>(`/flows/${code}/versions`),
          api<{ items: Connection[] }>("/connections").catch(() => ({ items: [] as Connection[] })),
          api<{ items: Env[] }>("/environments"),
        ]);
        if (!live) return;
        const latest = vs.items[vs.items.length - 1];
        const saved = parseSimple(latest.definition);
        if (saved) setModel(saved);
        else if (latest.definition.nodes?.length) {
          setForeign(true);
          const e0 = es.items[0]?.code ?? "";
          const imp = await importCanvas(latest.definition, async (c, o) => (await discover(c, o, e0)).map((f) => f.name));
          if (!live) return;
          setImported(imp); setModel(imp.model);
          if (imp.model.blocks.some((b) => b.source.connection)) setDirty(true);
        }
        setMeta({ version: latest.version, status: latest.status });
        setConns(cs.items); setEnvs(es.items); setEnv(es.items[0]?.code ?? "");
      } catch (e) { if (live) setLoadErr((e as Error).message); }
    })();
    return () => { live = false; };
  }, [code]);

  useEffect(() => {
    const h = (e: BeforeUnloadEvent) => { if (dirty) e.preventDefault(); };
    window.addEventListener("beforeunload", h);
    return () => window.removeEventListener("beforeunload", h);
  }, [dirty]);

  // Column suggestions load by themselves whenever a source/target is chosen (quietly: a target that does not exist yet has none).
  const colKey = JSON.stringify([env, model.blocks.map((b) => [b.id, b.source, b.target.connection, b.target.object])]);
  useEffect(() => {
    if (!env) return;
    let live = true;
    const t = setTimeout(() => {
      for (const b of model.blocks) {
        for (const [k, s] of [[`s:${b.id}`, b.source], [`t:${b.id}`, b.target]] as const) {
          if (!s.connection || !s.object.trim()) continue;
          discover(s.connection, s.object.trim(), env).then((f) => live && setCols((c) => ({ ...c, [k]: f.map((x) => x.name) }))).catch(() => undefined);
        }
      }
    }, 400);
    return () => { live = false; clearTimeout(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [colKey]);

  const edit = (fn: (m: SimpleModel) => SimpleModel) => { setModel((m) => fn(structuredClone(m))); setDirty(true); setProblems(null); setPreviews([]); };
  const editBlock = (bid: string, fn: (b: BlockS) => void) => edit((m) => { const b = m.blocks.find((x) => x.id === bid); if (b) fn(b); return m; });

  async function act<T>(name: string, fn: () => Promise<T>, okText?: (r: T) => string): Promise<T | undefined> {
    setBusy(name); setNotice(null);
    try { const r = await fn(); if (okText) setNotice({ ok: true, text: okText(r) }); return r; }
    catch (e) { setNotice({ ok: false, text: (e as Error).message }); }
    finally { setBusy(null); }
  }
  async function save(): Promise<boolean> {
    if (foreign && imported?.skipped.length && !ack) {
      setNotice({ ok: false, text: "Some canvas steps could not be imported. Tick the confirmation in the notice above, or keep using the canvas for this integration." });
      return false;
    }
    const r = await act("save", () => api<{ version: number; status: string }>(`/flows/${code}/draft`, { method: "PUT", body: { definition: compile(model) } }),
      (x) => `Saved as draft v${x.version}.`);
    if (r) { setMeta({ version: r.version, status: r.status }); setDirty(false); setForeign(false); }
    return !!r;
  }

  /** "Check": plain-language checks, then the server's validation, then a 10-row sample of what each mapping would write (nothing is written). */
  async function check() {
    setPreviews([]); setNotice(null);
    const local = checkModel(model);
    if (local.length) { setProblems(local); setNotice({ ok: false, text: `${local.length} thing(s) to fix first.` }); return; }
    if (!(await save())) return;
    setBusy("check");
    try {
      const r = await api<{ valid: boolean; problems: string[] }>(`/flows/${code}/validate`, { method: "POST" });
      const probs = r.problems.map((p) => friendlyProblem(model, p));
      setProblems(probs);
      if (!r.valid) { setNotice({ ok: false, text: `${probs.length} problem(s) found.` }); return; }
      if (!canPreview) { setNotice({ ok: true, text: "Looks good." }); return; }
      const out: { block: string; r?: PreviewResult; err?: string }[] = [];
      for (let i = 0; i < model.blocks.length; i++) {
        try {
          out.push({ block: model.blocks[i].name, r: await api<PreviewResult>("/flows/preview", { method: "POST", body: {
            definition: compile(model), environment: env, node: ids(i).tgt, flow: code, limit: 10, source_rows: 1000 } }) });
        } catch (e) {
          const ae = e as ApiError;
          out.push({ block: model.blocks[i].name, err: ae.problems?.length ? ae.problems.map((p) => friendlyProblem(model, p)).join("; ") : ae.message });
        }
      }
      setPreviews(out);
      const failed = out.filter((o) => o.err).length;
      setNotice({ ok: failed === 0, text: failed ? `Valid, but ${failed} sample(s) failed in ${env}.` : `Looks good. Sample output from ${env} below; nothing was written.` });
    } catch (e) { setNotice({ ok: false, text: (e as Error).message }); }
    finally { setBusy(null); }
  }

  async function publish() {
    if (dirty && !(await save())) return;
    const r = await act("publish", () => api<{ version: number }>(`/flows/${code}/publish`, { method: "POST" }), (x) => `Published v${x.version}. It is now locked.`);
    if (r) setMeta({ version: r.version, status: "PUBLISHED" });
  }
  async function deploy() {
    await act("deploy", async () => {
      try { return await api(`/flows/${code}/versions/${meta!.version}/deployments`, { method: "POST", body: { environment: env } }); }
      catch (e) {
        if (e instanceof ApiError && e.code === "APPROVAL_REQUIRED") throw new Error(`${env} needs approval before deployment. Request it on the Approvals page or in the canvas designer.`);
        throw e;
      }
    }, () => `v${meta!.version} deployed to ${env}.`);
  }
  async function run() {
    const r = await act("run", () => api<{ id: string }>("/executions", { method: "POST", body: { flow: code, version: meta!.version, environment: env } }));
    if (r) nav(`/executions/${r.id}`);
  }

  const todo = useMemo(() => checkModel(model).length, [model]);
  if (loadErr) return <div className="page"><ErrorBanner error={loadErr} /><Link to="/integrations">← Integrations</Link></div>;
  if (!meta) return <div className="page">Loading…</div>;
  const published = meta.status === "PUBLISHED";

  return (
    <div className="page sm-page">
      <header className="sm-bar">
        <Link to="/integrations" aria-label="Back to integrations">←</Link>
        <strong>{code}</strong><span className="muted">v{meta.version}</span><StatusBadge status={meta.status} />
        {dirty && <span className="muted small">● unsaved</span>}
        <div className="grow" />
        {canEdit && <button onClick={save} disabled={!!busy || !dirty}>Save</button>}
        <button className="primary" onClick={check} disabled={!!busy}>{busy === "check" ? "Checking…" : "Check"}</button>
        <span className="sep" />
        {can("flow.publish") && <button onClick={publish} disabled={!!busy || (published && !dirty)}>Publish</button>}
        <select value={env} onChange={(e) => setEnv(e.target.value)} aria-label="Environment">{envs.map((x) => <option key={x.code}>{x.code}</option>)}</select>
        <button onClick={deploy} disabled={!!busy || !published || dirty || !can("flow.deploy", env)} title={published ? "" : "Publish first"}>Deploy</button>
        <button onClick={run} disabled={!!busy || !published || dirty || !can("flow.execute", env)} title={published ? "" : "Publish and deploy first"}>Run</button>
        <Link to={`/integrations/${code}`} className="muted small" title="Advanced: node-and-wire canvas (saving there replaces this sheet)">Canvas</Link>
      </header>
      {notice && <div className={`banner ${notice.ok ? "ok" : "bad"}`} role="status">{notice.text}</div>}

      {foreign && imported && (
        <div className={`banner ${imported.skipped.length ? "bad" : "ok"}`} role="status">
          <strong>Imported from the canvas.</strong> Review, then Save (this replaces the canvas layout; the old version stays in history).
          {imported.skipped.length > 0 && (<>
            <p>Not imported — these need the canvas, and saving here would drop them:</p>
            <ul>{imported.skipped.map((s) => <li key={s.target}><code>{s.target}</code> {s.reason}</li>)}</ul>
            <label className="inline"><input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} /> Save without them</label> · <Link to={`/integrations/${code}`}>or keep using the canvas</Link></>)}
          {imported.notes.length > 0 && <ul>{imported.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>}
        </div>)}

      {model.blocks.map((b) => (
        <Block key={b.id} b={b} many={model.blocks.length > 1} conns={conns} canEdit={canEdit} env={env}
          srcCols={cols[`s:${b.id}`] ?? []} tgtCols={cols[`t:${b.id}`] ?? []} edit={(fn) => editBlock(b.id, fn)}
          remove={() => edit((m) => { m.blocks = m.blocks.filter((x) => x.id !== b.id); return m; })} />))}
      {canEdit && <p><button className="link-btn" onClick={() => edit((m) => { m.blocks.push(newBlock(m.blocks.length + 1)); return m; })}>+ Add another mapping (another source → target)</button></p>}

      {(problems !== null || previews.length > 0 || todo > 0) && (
        <section className="sm-results" aria-label="Check results">
          {problems === null && previews.length === 0 && <p className="muted small">{todo} thing(s) still to fill in. Press Check when ready.</p>}
          {problems && problems.length === 0 && <p className="ok-text">✓ No problems.</p>}
          {problems && problems.length > 0 && <ul className="sm-problems">{problems.map((p, i) => <li key={i}>{p}</li>)}</ul>}
          {previews.map((p, i) => (
            <div key={i}><h3>{p.block}: sample output</h3>
              {p.err ? <div className="banner bad">{p.err}</div> : p.r && <PreviewResultView r={p.r} stale={false} onSelectNode={() => undefined} />}</div>))}
        </section>)}
    </div>
  );
}

function Block({ b, many, conns, canEdit, env, srcCols, tgtCols, edit, remove }: {
  b: BlockS; many: boolean; conns: Connection[]; canEdit: boolean; env: string; srcCols: string[]; tgtCols: string[];
  edit: (fn: (b: BlockS) => void) => void; remove: () => void;
}) {
  const editRow = (rid: string, fn: (r: MapRowS) => void) => edit((x) => { const r = x.rows.find((y) => y.id === rid); if (r) fn(r); });
  const odd = srcCols.filter((c) => !isPlainName(c));
  return (
    <section className="sm-block" aria-label={b.name}>
      <div className="sm-flow">
        {many && <input className="sm-name" value={b.name} disabled={!canEdit} aria-label="Mapping name" onChange={(e) => edit((x) => { x.name = e.target.value; })} />}
        <span className="sm-end">From</span>
        <ConnSelect value={b.source.connection} conns={conns} disabled={!canEdit} onChange={(v) => edit((x) => { x.source.connection = v; })} />
        <input placeholder="file or table" value={b.source.object} disabled={!canEdit} aria-label="Source file or table" onChange={(e) => edit((x) => { x.source.object = e.target.value; })} />
        <span className="sm-arrow">→</span>
        <span className="sm-end">To</span>
        <ConnSelect value={b.target.connection} conns={conns} disabled={!canEdit} onChange={(v) => edit((x) => { x.target.connection = v; })} />
        <input placeholder="file or table" value={b.target.object} disabled={!canEdit} aria-label="Target file or table" onChange={(e) => edit((x) => { x.target.object = e.target.value; })} />
        <input className="sm-key" placeholder="key field(s)" value={b.target.key} disabled={!canEdit} aria-label="Key fields" title="Identifies records in error reports"
          onChange={(e) => edit((x) => { x.target.key = e.target.value; })} />
        {canEdit && many && <button className="link-btn" onClick={remove} title="Remove this mapping">✕</button>}
      </div>
      <datalist id={`s-${b.id}`}>{srcCols.map((c) => <option key={c} value={c} />)}</datalist>
      <datalist id={`t-${b.id}`}>{tgtCols.map((c) => <option key={c} value={c} />)}</datalist>
      {srcCols.length > 0 && <p className="muted small sm-cols">Source columns: {srcCols.join(", ")}</p>}
      {odd.length > 0 && <p className="muted small">Columns with spaces or symbols ({odd.join(", ")}) work in every operation; in a formula write them as <code>col("{odd[0]}")</code>.</p>}

      <div className="sm-head"><span>Target field</span><span>Operation</span><span>Settings</span><span /></div>
      {b.rows.map((r) => <Row key={r.id} r={r} bid={b.id} conns={conns} canEdit={canEdit} env={env}
        edit={(fn) => editRow(r.id, fn)} remove={() => edit((x) => { x.rows = x.rows.filter((y) => y.id !== r.id); })} />)}
      {canEdit && <button className="link-btn" onClick={() => edit((x) => { x.rows.push(newRow()); })}>+ Add field</button>}

      <details className="sm-more" open={!!b.filter || b.rules.length > 0}>
        <summary>Filter &amp; checks{(b.filter || b.rules.length) ? <span className="muted small"> · {[b.filter && "filter", b.rules.length && `${b.rules.length} check(s)`].filter(Boolean).join(", ")}</span> : null}</summary>
        <label className="sm-filter">Only use rows where
          <input placeholder="optional, e.g. int(salary) > 50000" value={b.filter} disabled={!canEdit} onChange={(e) => edit((x) => { x.filter = e.target.value; })} /></label>
        {b.rules.map((r) => <RuleRow key={r.id} r={r} list={`t-${b.id}`} canEdit={canEdit}
          edit={(fn) => edit((x) => { const t = x.rules.find((y) => y.id === r.id); if (t) fn(t); })}
          remove={() => edit((x) => { x.rules = x.rules.filter((y) => y.id !== r.id); })} />)}
        {canEdit && <button className="link-btn" onClick={() => edit((x) => { x.rules.push(newRule()); })}>+ Add check on a target field</button>}
      </details>
    </section>
  );
}

function Row({ r, bid, conns, canEdit, env, edit, remove }: {
  r: MapRowS; bid: string; conns: Connection[]; canEdit: boolean; env: string; edit: (fn: (r: MapRowS) => void) => void; remove: () => void;
}) {
  const def = OPS[r.op];
  const [refCols, setRefCols] = useState<string[]>([]);
  const l = r.lookup;
  useEffect(() => {
    if (r.op !== "lookup" || !l.connection || !l.object.trim() || !env) return;
    let live = true;
    const t = setTimeout(() => discover(l.connection, l.object.trim(), env).then((f) => live && setRefCols(f.map((x) => x.name))).catch(() => undefined), 400);
    return () => { live = false; clearTimeout(t); };
  }, [r.op, l.connection, l.object, env]);

  return (
    <div className="sm-rowwrap">
      <div className="sm-row">
        <input list={`t-${bid}`} placeholder="target field" value={r.target} disabled={!canEdit} aria-label="Target field" onChange={(e) => edit((x) => { x.target = e.target.value; })} />
        <select value={r.op} disabled={!canEdit} aria-label="Operation" onChange={(e) => edit((x) => { x.op = e.target.value as Op; })}>
          {OP_GROUPS.map((g) => <optgroup key={g} label={g}>{(Object.keys(OPS) as Op[]).filter((o) => OPS[o].group === g).map((o) => <option key={o} value={o}>{OPS[o].label}</option>)}</optgroup>)}
        </select>
        <div className="sm-slots">
          {def.slots.map((s, i) => (
            <input key={i} className={`sm-${s.k}`} list={s.k === "col" ? `s-${bid}` : undefined} placeholder={s.label} value={r.a[i] ?? ""} disabled={!canEdit}
              aria-label={s.label} inputMode={s.k === "num" ? "numeric" : undefined} onChange={(e) => edit((x) => { x.a[i] = e.target.value; })} />))}
          {r.op === "formula" && <input className="sm-formula" placeholder="e.g. concat(first, ' ', last)" value={r.formula} disabled={!canEdit} aria-label="Formula" onChange={(e) => edit((x) => { x.formula = e.target.value; })} />}
        </div>
        {canEdit ? <button className="link-btn" onClick={remove} aria-label="Remove field" title="Remove">✕</button> : <span />}
      </div>

      {r.op === "join" && (
        <div className="sm-sub">
          {r.parts.map((p, i) => (
            <span key={p.id} className="sm-part">
              <select value={p.kind} disabled={!canEdit} aria-label="Part type" onChange={(e) => edit((x) => { x.parts[i].kind = e.target.value as "col" | "text"; })}>
                <option value="col">column</option><option value="text">text</option></select>
              <input list={p.kind === "col" ? `s-${bid}` : undefined} placeholder={p.kind === "col" ? "column" : "text, e.g. a space"} value={p.value} disabled={!canEdit}
                onChange={(e) => edit((x) => { x.parts[i].value = e.target.value; })} />
              {canEdit && r.parts.length > 1 && <button className="link-btn" aria-label="Remove part" onClick={() => edit((x) => { x.parts.splice(i, 1); })}>✕</button>}
              {i < r.parts.length - 1 && <span className="muted">+</span>}
            </span>))}
          {canEdit && <><button className="link-btn" onClick={() => edit((x) => { x.parts.push(newPart("col")); })}>+ column</button>
            <button className="link-btn" onClick={() => edit((x) => { x.parts.push(newPart("text")); })}>+ text</button></>}
        </div>)}

      {r.op === "valuemap" && (
        <div className="sm-sub">
          <table className="sm-vmap"><thead><tr><th>When the value is</th><th>use</th><th /></tr></thead><tbody>
            {r.vmap.rows.map((v, i) => (
              <tr key={v.id}>
                <td><input value={v.from} disabled={!canEdit} placeholder="e.g. US" aria-label="From value" onChange={(e) => edit((x) => { x.vmap.rows[i].from = e.target.value; })} /></td>
                <td><input value={v.to} disabled={!canEdit} placeholder="e.g. United States" aria-label="To value" onChange={(e) => edit((x) => { x.vmap.rows[i].to = e.target.value; })} /></td>
                <td>{canEdit && r.vmap.rows.length > 1 && <button className="link-btn" aria-label="Remove value" onClick={() => edit((x) => { x.vmap.rows.splice(i, 1); })}>✕</button>}</td>
              </tr>))}</tbody></table>
          <div className="row">
            {canEdit && <button className="link-btn" onClick={() => edit((x) => { x.vmap.rows.push(newVRow()); })}>+ value</button>}
            <span className="muted small">Anything else:</span>
            <select value={r.vmap.mode} disabled={!canEdit} aria-label="When no value matches" onChange={(e) => edit((x) => { x.vmap.mode = e.target.value as "blank" | "keep" | "text"; })}>
              <option value="blank">leave empty</option><option value="keep">keep the original</option><option value="text">use this text</option></select>
            {r.vmap.mode === "text" && <input value={r.vmap.text} disabled={!canEdit} placeholder="default text" aria-label="Default text" onChange={(e) => edit((x) => { x.vmap.text = e.target.value; })} />}
          </div>
        </div>)}

      {r.op === "lookup" && (
        <div className="sm-sub row">
          <span className="muted small">Find it in</span>
          <ConnSelect value={l.connection} conns={conns} disabled={!canEdit} onChange={(v) => edit((x) => { x.lookup.connection = v; })} />
          <input placeholder="other file or table" value={l.object} disabled={!canEdit} aria-label="Reference file" onChange={(e) => edit((x) => { x.lookup.object = e.target.value; })} />
          <span className="muted small">where its</span>
          <input list={`ref-${r.id}`} placeholder="match column" value={l.matchColumn} disabled={!canEdit} aria-label="Match column" onChange={(e) => edit((x) => { x.lookup.matchColumn = e.target.value; })} />
          <span className="muted small">equals the column, and return</span>
          <input list={`ref-${r.id}`} placeholder="return column" value={l.returnField} disabled={!canEdit} aria-label="Return column" onChange={(e) => edit((x) => { x.lookup.returnField = e.target.value; })} />
          <datalist id={`ref-${r.id}`}>{refCols.map((c) => <option key={c} value={c} />)}</datalist>
        </div>)}

      {r.op === "formula" && canEdit && (
        <div className="sm-sub row">
          <select value="" aria-label="Insert a function" onChange={(e) => { const f = FORMULA_FUNCTIONS.find((x) => x.name === e.target.value); if (f) edit((x) => { x.formula += (x.formula && !x.formula.endsWith(" ") ? " " : "") + f.insert; }); }}>
            <option value="">insert function…</option>
            {FORMULA_FUNCTIONS.map((f) => <option key={f.name} value={f.name}>{f.name} — {f.help}</option>)}</select>
          <span className="muted small">Columns are used by name. Text goes in quotes. For IF use <code>'a' if x == 1 else 'b'</code>.</span>
        </div>)}

      {def.hint && r.op !== "join" && r.op !== "valuemap" && <p className="muted small sm-sub">{def.hint}</p>}
      {r.target.trim() && r.op !== "copy" && r.op !== "lookup" && r.op !== "formula" && <p className="sm-expr" title="What the engine will run">= {describe(r)}</p>}
    </div>
  );
}

function RuleRow({ r, list, canEdit, edit, remove }: { r: RuleS; list: string; canEdit: boolean; edit: (fn: (r: RuleS) => void) => void; remove: () => void }) {
  return (
    <div className="sm-rule">
      <span className="muted small">Check</span>
      {r.kind !== "expr" && <input list={list} placeholder="target field" value={r.field} disabled={!canEdit} aria-label="Field" onChange={(e) => edit((x) => { x.field = e.target.value; })} />}
      <select value={r.kind} disabled={!canEdit} aria-label="Check" onChange={(e) => edit((x) => { x.kind = e.target.value as RuleKind; })}>
        {(Object.keys(RULE_LABEL) as RuleKind[]).map((k) => <option key={k} value={k}>{RULE_LABEL[k]}</option>)}</select>
      {r.kind !== "required" && <input placeholder={RULE_HINT[r.kind]} value={r.param} disabled={!canEdit} aria-label="Value" onChange={(e) => edit((x) => { x.param = e.target.value; })} />}
      <span className="muted small">otherwise</span>
      <select value={r.action} disabled={!canEdit} aria-label="When it fails" onChange={(e) => edit((x) => { x.action = e.target.value as RuleS["action"]; })}>
        <option value="reject">reject the row</option><option value="warn">just warn</option><option value="stop">stop the run</option></select>
      {canEdit && <button className="link-btn" onClick={remove} aria-label="Remove check">✕</button>}
    </div>
  );
}

export function SimpleMapperPage() { return <Page />; }
