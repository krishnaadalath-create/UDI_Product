import { useCallback, useEffect, useMemo, useRef, useState, type DragEvent, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  Background, Controls, MiniMap, ReactFlow, ReactFlowProvider, addEdge, useEdgesState, useNodesState,
  useReactFlow, type Connection as RFConnection, type Edge,
} from "@xyflow/react";
import { ApiError, api, type Connection, type Env, type FlowVersionInfo, type PreviewResult, type SchemaField } from "../api";
import { useAuth } from "../auth";
import { ErrorBanner, StatusBadge } from "../components/ui";
import { NodeCard, type UNode } from "../components/NodeCard";
import { Properties } from "../components/Properties";
import { toFlowGraph, useFieldContext } from "../useFieldContext";
import type { SuggestInputs } from "../components/SuggestPanel";
import { PreviewResultView } from "../components/PreviewPanel";
import {
  DEFAULT_CONFIG, LABEL, PALETTE_GROUPS, downstreamOf, fromDefinition, hasInput, hasOutput, newNodeId, outputPorts, toDefinition, upstreamOf,
  wouldCycle, type DesignerNode, type NodeType,
} from "../flowModel";

const nodeTypes = { udi: NodeCard };

function toRF(nodes: DesignerNode[]): UNode[] {
  return nodes.map((n) => ({ id: n.id, type: "udi", position: n.position, data: { nodeType: n.type, config: n.config } }));
}
function toDesigner(nodes: UNode[]): DesignerNode[] {
  return nodes.map((n) => ({ id: n.id, type: n.data.nodeType, position: n.position, config: n.data.config }));
}

function Canvas() {
  const { code } = useParams();
  const nav = useNavigate();
  const { can } = useAuth();
  const rf = useReactFlow();
  const wrap = useRef<HTMLDivElement>(null);

  const [nodes, setNodes, onNodesChange] = useNodesState<UNode>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [fit, setFit] = useState(false); // only auto-fit when opening a flow that already has nodes
  const [meta, setMeta] = useState<{ version: number; status: string } | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [problems, setProblems] = useState<string[] | null>(null);
  const [conns, setConns] = useState<Connection[]>([]);
  const [envs, setEnvs] = useState<Env[]>([]);
  const [env, setEnv] = useState("");
  const [approval, setApproval] = useState<{ env: string; open: boolean; action: "deploy" | "publish" } | null>(null);
  const [reason, setReason] = useState("");
  const [schema, setSchema] = useState<{ node: string; fields: SchemaField[] } | { error: string } | null>(null);

  const canEdit = can("flow.design");
  const canPreview = can("data.preview", env);

  // ---- preview (server-side, on the CURRENT canvas incl. unsaved edits; never writes)
  const [tab, setTab] = useState<"validation" | "preview">("validation");
  const [pvNode, setPvNode] = useState<string>("");
  const [pvOpts, setPvOpts] = useState({ limit: 50, sourceRows: 1000 });
  const [pvBusy, setPvBusy] = useState(false);
  const [pvErr, setPvErr] = useState<{ message: string; problems: string[] } | null>(null);
  const [pvResults, setPvResults] = useState<Record<string, { r: PreviewResult; defKey: string; env: string }>>({});
  const pvSeq = useRef(0);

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
        const g = fromDefinition(latest.definition);
        setNodes(toRF(g.nodes)); setEdges(g.edges); setFit(g.nodes.length > 0);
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

  const errorIds = useMemo(() => new Set((problems ?? []).map((p) => p.split(":")[0]).filter((id) => nodes.some((n) => n.id === id))), [problems, nodes]);
  const shown = useMemo(() => nodes.map((n) => ({ ...n, data: { ...n.data, hasError: errorIds.has(n.id) } })), [nodes, errorIds]);

  const isValidConnection = useCallback((c: RFConnection | Edge) => {
    const s = nodes.find((n) => n.id === c.source), t = nodes.find((n) => n.id === c.target);
    if (!s || !t || !hasOutput(s.data.nodeType) || !hasInput(t.data.nodeType)) return false;
    if (wouldCycle(edges, c.source!, c.target!)) return false;
    // a port accepts one input, except union which accepts many
    if (t.data.nodeType !== "union" && edges.some((e) => e.target === c.target && (e.targetHandle ?? null) === (c.targetHandle ?? null))) return false;
    return !edges.some((e) => e.source === c.source && e.target === c.target && e.targetHandle === c.targetHandle);
  }, [nodes, edges]);

  const onConnect = useCallback((c: RFConnection) => { setEdges((es) => addEdge(c, es)); setDirty(true); }, []);

  function addNode(type: NodeType, position?: { x: number; y: number }) {
    if (!canEdit) return;
    const id = newNodeId(type, nodes.map((n) => n.id));
    const pos = position ?? { x: 100 + nodes.length * 30, y: 80 + nodes.length * 30 };
    setNodes((ns) => [...ns.map((n) => ({ ...n, selected: false })),
      { id, type: "udi" as const, position: pos, selected: true, data: { nodeType: type, config: structuredClone(DEFAULT_CONFIG[type]) } }]);
    setSelected(id); setDirty(true);
  }
  function onDrop(e: DragEvent) {
    e.preventDefault();
    const t = e.dataTransfer.getData("application/udi-node") as NodeType;
    if (t && LABEL[t]) addNode(t, rf.screenToFlowPosition({ x: e.clientX, y: e.clientY }));
  }

  function updateConfig(id: string, config: Record<string, unknown>) {
    setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, data: { ...n.data, config } } : n)));
    const n = nodes.find((x) => x.id === id);
    if (n?.data.nodeType === "route") { // drop edges attached to route ports that no longer exist
      const ports = new Set(outputPorts("route", config));
      setEdges((es) => es.filter((e) => e.source !== id || (e.sourceHandle && ports.has(e.sourceHandle))));
    }
    setDirty(true);
  }
  function rename(id: string, to: string): string | null {
    if (!/^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(to)) return "Use letters, digits, underscore; start with a letter.";
    if (nodes.some((n) => n.id === to)) return "Another node already uses that id.";
    setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, id: to } : n)));
    setEdges((es) => es.map((e) => ({ ...e, source: e.source === id ? to : e.source, target: e.target === id ? to : e.target })));
    setSelected(to); setDirty(true);
    return null;
  }
  function remove(id: string) {
    setNodes((ns) => ns.filter((n) => n.id !== id));
    setEdges((es) => es.filter((e) => e.source !== id && e.target !== id));
    setSelected(null); setDirty(true);
  }

  async function act<T>(name: string, fn: () => Promise<T>, okText?: (r: T) => string): Promise<T | undefined> {
    setBusy(name); setNotice(null);
    try { const r = await fn(); if (okText) setNotice({ ok: true, text: okText(r) }); return r; }
    catch (e) { setNotice({ ok: false, text: (e as Error).message }); }
    finally { setBusy(null); }
  }
  async function save() {
    const r = await act("save", () => api<{ version: number; status: string }>(`/flows/${code}/draft`, {
      method: "PUT", body: { definition: toDefinition(toDesigner(nodes), edges as never) } }),
      (x) => `Draft v${x.version} saved.`);
    if (r) { setMeta({ version: r.version, status: r.status }); setDirty(false); }
    return !!r;
  }
  async function validate() {
    if (dirty && !(await save())) return;
    await act("validate", async () => {
      const r = await api<{ valid: boolean; problems: string[] }>(`/flows/${code}/validate`, { method: "POST" });
      setProblems(r.problems);
      return r;
    }, (r) => (r.valid ? "Flow is valid." : `${r.problems.length} problem(s) found.`));
  }
  async function publish() {
    if (dirty && !(await save())) return;
    setApproval(null);
    const r = await act("publish", async () => {
      try { return await api<{ version: number }>(`/flows/${code}/publish`, { method: "POST" }); }
      catch (e) {
        if (e instanceof ApiError && (e.code === "APPROVAL_REQUIRED" || e.code === "VERSION_CHANGED")) {
          const open = /request is (PENDING|APPROVED)/.test(e.message);
          setApproval({ env, open, action: "publish" });
          throw new Error(e.code === "VERSION_CHANGED" ? "The draft changed after it was approved. Request approval again." : `Publishing needs approval. ${open ? "A request is already open - see Approvals." : "Request it below."}`);
        }
        throw e;
      }
    }, (x) => `Published v${x.version}. It is now immutable.`);
    if (r) { setMeta({ version: r.version, status: "PUBLISHED" }); setProblems(null); }
  }
  async function deploy() {
    setApproval(null);
    const r = await act("deploy", async () => {
      try { return await api(`/flows/${code}/versions/${meta!.version}/deployments`, { method: "POST", body: { environment: env } }); }
      catch (e) {
        if (e instanceof ApiError && e.code === "APPROVAL_REQUIRED") { setApproval({ env, open: /request is /.test(e.message), action: "deploy" }); throw new Error(`${env} requires approval before deployment. ${/request is /.test(e.message) ? "A request is already open - see Approvals." : "Request it below."}`); }
        throw e;
      }
    }, () => `v${meta!.version} deployed to ${env}.`);
    return r;
  }
  async function requestApproval(e: FormEvent) {
    e.preventDefault();
    const pub = approval?.action === "publish";
    const r = await act("approval", () => api("/approvals", { method: "POST", body: pub ? { flow: code, action: "publish", version: meta!.version, reason } : { flow: code, version: meta!.version, environment: env, reason } }),
      () => pub ? `Approval requested to publish v${meta!.version}. Publish once it is approved.` : `Approval requested for v${meta!.version} -> ${env}. Deploy once it is approved.`);
    if (r) { setApproval({ env, open: true, action: pub ? "publish" : "deploy" }); setReason(""); }
  }
  async function run() {
    const r = await act("run", () => api<{ id: string }>("/executions", { method: "POST", body: { flow: code, version: meta!.version, environment: env } }));
    if (r) nav(`/executions/${r.id}`);
  }
  /** Field lists for "Suggest mappings": discovered (not read) from the source and the target in the selected environment. */
  async function suggestionInputs(mapId: string): Promise<SuggestInputs> {
    const g = { nodes: nodes.map((n) => ({ id: n.id, type: n.data.nodeType, config: n.data.config })), edges: edges.map((e) => ({ source: e.source, target: e.target })) };
    const up = upstreamOf(g, mapId), down = downstreamOf(g, mapId);
    if (up.kind === "none") throw new Error(`Cannot suggest: ${up.reason}.`);
    if (down.kind === "none") throw new Error(`Cannot suggest: ${down.reason}.`);
    const fieldsOf = async (nodeId: string, what: string) => {
      const c = nodes.find((n) => n.id === nodeId)!.data.config;
      if (!c.connection || !c.object) throw new Error(`Set the connection and object of the ${what} first.`);
      try {
        return (await api<{ fields: SchemaField[] }>(`/connections/${c.connection}/discover`, { method: "POST",
          body: { environment: env, object: c.object, options: (c.options as Record<string, unknown> | undefined) ?? {} } })).fields;
      } catch (e) { throw new Error(`Could not read the ${what}'s fields in ${env}: ${(e as Error).message}${what === "target" ? " (a target that does not exist yet has no field list to match)" : ""}`); }
    };
    const source = up.kind === "source" ? await fieldsOf(up.node, "source") : up.names.map((name) => ({ name, type: "unknown", nullable: true }));
    const target = await fieldsOf(down.node, "target");
    return { source, target, note: `${source.length} source field(s) from ${up.kind === "source" ? `'${up.node}'` : "the earlier mapping step"}, ${target.length} target field(s) from '${down.node}' in ${env}.` };
  }
  async function discover(nodeId: string, cfg: Record<string, unknown>) {
    setSchema(null);
    try {
      const r = await api<{ fields: SchemaField[] }>(`/connections/${cfg.connection}/discover`, { method: "POST",
        body: { environment: env, object: cfg.object, options: (cfg.options as Record<string, unknown> | undefined) ?? {} } });
      setSchema({ node: nodeId, fields: r.fields });
    } catch (e) { setSchema({ error: (e as Error).message }); }
  }

  const defKey = JSON.stringify({ ...toDefinition(toDesigner(nodes), edges as never), ui: undefined });
  const fieldCtx = useFieldContext(useMemo(() => toFlowGraph(nodes, edges), [nodes, edges]), env, selected);  // field / file / table drop-downs for the selected step

  async function runPreview(ids: string[]) {
    if (!ids.length) return;
    const seq = ++pvSeq.current;
    setPvBusy(true); setPvErr(null); setTab("preview");
    const key = defKey;
    try {
      for (const node of ids) {
        const r = await api<PreviewResult>("/flows/preview", { method: "POST", body: {
          definition: toDefinition(toDesigner(nodes), edges as never), environment: env, node, flow: code,
          limit: pvOpts.limit, source_rows: pvOpts.sourceRows } });
        if (seq !== pvSeq.current) return; // a newer preview superseded this one
        setPvResults((m) => ({ ...m, [node]: { r, defKey: key, env } }));
        setPvNode(node);
      }
    } catch (e) {
      if (seq !== pvSeq.current) return;
      const ae = e as ApiError;
      setPvErr({ message: ae.message, problems: ae.problems ?? [] });
      if (ae.problems?.length) setProblems(ae.problems); // highlight offending nodes on the canvas
    } finally { if (seq === pvSeq.current) setPvBusy(false); }
  }

  if (loadErr) return <div className="page"><ErrorBanner error={loadErr} /><Link to="/integrations">← Integrations</Link></div>;
  if (!meta) return <div className="page">Loading…</div>;

  const sel = nodes.find((n) => n.id === selected);
  const published = meta.status === "PUBLISHED";
  const deployable = can("flow.deploy", env) && published && !dirty;
  const runnable = can("flow.execute", env) && published && !dirty;

  return (
    <div className="designer">
      <header className="toolbar">
        <Link to="/integrations">←</Link><strong>{code}</strong><span className="muted">v{meta.version}</span><StatusBadge status={meta.status} />
        {dirty && <span className="badge warn">unsaved changes</span>}
        {published && canEdit && <span className="muted small">Next save creates draft v{meta.version + 1}</span>}
        <div className="grow" />
        <Link to={`/integrations/${code}/simple`} className="muted small" title="Form-based mapper (replaces this canvas when saved)">Mapping sheet</Link>
        {canEdit && <button onClick={save} disabled={!!busy || !dirty}>Save draft</button>}
        <button onClick={validate} disabled={!!busy}>Validate</button>
        {can("flow.publish") && <button onClick={publish} disabled={!!busy || (published && !dirty)}>Publish</button>}
        <span className="sep" />
        <label className="inline">Environment<select value={env} onChange={(e) => setEnv(e.target.value)}>{envs.map((x) => <option key={x.code}>{x.code}</option>)}</select></label>
        <button onClick={deploy} disabled={!!busy || !deployable} title={published ? "" : "Publish first"}>Deploy</button>
        <button className="primary" onClick={run} disabled={!!busy || !runnable} title={published ? "Version must be deployed to this environment" : "Publish and deploy first"}>Run</button>
      </header>
      {notice && <div className={`banner ${notice.ok ? "ok" : "bad"}`} role="status">{notice.text}</div>}
      {approval && (approval.action === "publish" || approval.env === env) && (approval.open
        ? <div className="banner" role="status">An approval request for {approval.action === "publish" ? "publishing" : "deploying"} this version is open. <Link to="/approvals">Open Approvals</Link></div>
        : <form className="banner row" onSubmit={requestApproval} aria-label="Request approval">
            <label className="inline grow">{approval.action === "publish" ? `Why should v${meta?.version} be published?` : `Why should v${meta?.version} go to ${env}?`}<input required minLength={3} value={reason} onChange={(e) => setReason(e.target.value)} /></label>
            <button className="primary" disabled={!!busy}>Request approval</button></form>)}
      <div className="workspace">
        <aside className="palette" aria-label="Node palette">
          {PALETTE_GROUPS.map((g) => (
            <div key={g.title}><h4>{g.title}</h4>
              {g.types.map((t) => (
                <button key={t} className={`pal cat-${t}`} draggable={canEdit} disabled={!canEdit}
                  onDragStart={(e) => { e.dataTransfer.setData("application/udi-node", t); e.dataTransfer.effectAllowed = "move"; }}
                  onClick={() => addNode(t)} title="Drag onto the canvas, or click to add">{LABEL[t]}</button>))}</div>))}
          <p className="muted small">Drag onto the canvas or click to add. Connect output (right) to input (left).</p>
        </aside>
        <div className="canvas" ref={wrap} onDrop={onDrop} onDragOver={(e) => { e.preventDefault(); e.dataTransfer.dropEffect = "move"; }}>
          {nodes.length === 0 && <div className="canvas-empty">Start by adding a Source and a Target from the palette.<br />Add several of each for many-to-one, one-to-many or many-to-many flows.</div>}
          <ReactFlow nodes={shown} edges={edges} nodeTypes={nodeTypes} onNodesChange={onNodesChange} onEdgesChange={onEdgesChange}
            onConnect={onConnect} onNodeClick={(_, n) => setSelected(n.id)} onNodeDragStop={() => setDirty(true)}
            onNodesDelete={(del) => { setDirty(true); setSelected((s) => (del.some((d) => d.id === s) ? null : s)); }}
            onEdgesDelete={() => setDirty(true)} isValidConnection={isValidConnection} nodesDraggable={canEdit} nodesConnectable={canEdit}
            elementsSelectable fitView={fit} fitViewOptions={{ maxZoom: 1, padding: 0.2 }} minZoom={0.3} maxZoom={1.5}
            deleteKeyCode={canEdit ? ["Backspace", "Delete"] : null}
            onPaneClick={() => setSelected(null)}>
            <Background /><Controls /><MiniMap pannable zoomable style={{ width: 110, height: 70 }} />
          </ReactFlow>
        </div>
        <aside className="side-panel" aria-label="Properties">
          <h3>Properties</h3>
          {sel ? (<>
            <p className="muted small">{LABEL[sel.data.nodeType]}</p>
            <Properties key={sel.id} id={sel.id} type={sel.data.nodeType} config={sel.data.config} connections={conns} disabled={!canEdit} environment={env} fieldCtx={fieldCtx}
              onChange={(c) => updateConfig(sel.id, c)} onDelete={() => remove(sel.id)} onRename={(to) => rename(sel.id, to)}
              loadSuggestions={sel.data.nodeType === "map" ? () => suggestionInputs(sel.id) : undefined} />
            {canPreview && <button className="preview-btn" disabled={pvBusy} onClick={() => { setPvNode(sel.id); runPreview([sel.id]); }}>
              Preview {sel.data.nodeType === "target" ? "output" : "this node"}</button>}
            {sel.data.nodeType === "source" && !!sel.data.config.connection && !!sel.data.config.object && (<>
              <h3>Schema</h3>
              <button onClick={() => discover(sel.id, sel.data.config)}>Discover schema in {env}</button>
              {schema && "error" in schema && <div className="banner bad">{schema.error}</div>}
              {schema && "fields" in schema && schema.node === sel.id && (
                <table className="small"><thead><tr><th>Field</th><th>Type</th></tr></thead>
                  <tbody>{schema.fields.map((f) => <tr key={f.name}><td className="mono">{f.name}</td><td>{f.type}</td></tr>)}</tbody></table>)}
            </>)}
          </>) : <p className="muted">Select a node to configure it.</p>}
        </aside>
      </div>
      <section className={`bottom ${tab === "preview" ? "tall" : ""}`} aria-label="Validation and preview">
        <div className="row tabs" role="tablist">
          <button role="tab" aria-selected={tab === "validation"} className={tab === "validation" ? "tab on" : "tab"} onClick={() => setTab("validation")}>
            Validation{problems && problems.length ? ` (${problems.length})` : ""}</button>
          {canPreview && <button role="tab" aria-selected={tab === "preview"} className={tab === "preview" ? "tab on" : "tab"} onClick={() => setTab("preview")}>Preview</button>}
        </div>
        {tab === "validation" && (problems === null ? <span className="muted"> Run “Validate” to check the saved draft against the server.</span>
          : problems.length === 0 ? <span className="ok-text"> ✓ No problems.</span>
          : <ul>{problems.map((p, i) => <li key={i}>{p}</li>)}</ul>)}
        {tab === "preview" && canPreview && (<div role="tabpanel">
          <div className="row pv-controls">
            <label className="inline">Node<select value={pvNode} onChange={(e) => setPvNode(e.target.value)}>
              <option value="">— select —</option>{nodes.map((n) => <option key={n.id} value={n.id}>{n.id} ({LABEL[n.data.nodeType]})</option>)}</select></label>
            <label className="inline">Rows<select value={pvOpts.limit} onChange={(e) => setPvOpts({ ...pvOpts, limit: +e.target.value })}>
              {[20, 50, 100, 200].map((x) => <option key={x}>{x}</option>)}</select></label>
            <label className="inline" title="How many source records to read. Reference sides of joins/lookups are read much further.">Sample
              <select value={pvOpts.sourceRows} onChange={(e) => setPvOpts({ ...pvOpts, sourceRows: +e.target.value })}>
                {[100, 1000, 5000, 10000].map((x) => <option key={x} value={x}>{x.toLocaleString()} source rows</option>)}</select></label>
            <button className="primary" disabled={pvBusy || !pvNode} onClick={() => runPreview([pvNode])}>{pvBusy ? "Previewing…" : "Preview"}</button>
            <button disabled={pvBusy || !nodes.some((n) => n.data.nodeType === "target")}
              onClick={() => runPreview(nodes.filter((n) => n.data.nodeType === "target").map((n) => n.id))}>Preview every target</button>
            <span className="muted small">Reads real data from {env}; nothing is written.</span>
          </div>
          {pvErr && <div className="banner bad" role="alert">{pvErr.problems.length > 0
              ? <>The part of the flow feeding this node is not valid:<ul>{pvErr.problems.map((p, i) => <li key={i}>{p}</li>)}</ul></>
              : pvErr.message}</div>}
          {Object.keys(pvResults).length > 1 && (
            <div className="row tabs" role="tablist" aria-label="Previewed nodes">{Object.keys(pvResults).map((id) => (
              <button key={id} role="tab" aria-selected={pvNode === id} className={pvNode === id ? "tab on" : "tab"} onClick={() => setPvNode(id)}>{id}</button>))}</div>)}
          {pvResults[pvNode] ? <PreviewResultView r={pvResults[pvNode].r} stale={pvResults[pvNode].defKey !== defKey || pvResults[pvNode].env !== env}
            onSelectNode={(id) => { setSelected(id); setNodes((ns) => ns.map((n) => ({ ...n, selected: n.id === id }))); }} />
            : !pvBusy && !pvErr && <p className="muted">Pick a node and press Preview to see the rows it would produce from a sample of your real data.</p>}
        </div>)}
      </section>
    </div>
  );
}

export function DesignerPage() {
  return <ReactFlowProvider><Canvas /></ReactFlowProvider>;
}
