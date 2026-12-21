import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, downloadFile, uploadFile, type Env, type FileSettingsInfo, type ManagedFile } from "../api";
import { useAuth } from "../auth";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";

const size = (n: number) => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : n < 1073741824 ? `${(n / 1048576).toFixed(1)} MB` : `${(n / 1073741824).toFixed(2)} GB`);
const DELIMS: [string, string][] = [[",", "Comma ( , )"], [";", "Semicolon ( ; )"], ["\t", "Tab"], ["|", "Pipe ( | )"]];
const SCAN: Record<string, string> = { clean: "scanned: clean", not_scanned: "not scanned", not_verified: "could not be verified", scan_failed: "scan failed", infected: "infected" };

export function FilesPage() {
  const { can } = useAuth();
  const [env, setEnv] = useState("");
  const [status, setStatus] = useState("");
  const [type, setType] = useState("");
  const [q, setQ] = useState("");
  const [sort, setSort] = useState("uploaded_at");
  const [order, setOrder] = useState("desc");
  const [offset, setOffset] = useState(0);
  const limit = 15;
  const settings = useLoad(() => api<FileSettingsInfo>("/files/settings"), []);
  const envs = useLoad(() => api<{ items: Env[] }>("/environments"), []);
  const qs = `environment=${env}&status=${status}&type=${type}&q=${encodeURIComponent(q)}&sort=${sort}&order=${order}&limit=${limit}&offset=${offset}`;
  const list = useLoad(() => api<{ items: ManagedFile[]; total: number }>(`/files?${qs}`), [qs]);
  const [open, setOpen] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const reset = () => setOffset(0);

  return (
    <div className="page">
      <h1>Files</h1>
      <p className="muted">Upload CSV, Excel, JSON or XML files. UDI checks them, detects their layout and keeps them with a checksum. Integrations read an uploaded file through a connection of type <code>managed_files</code>.</p>
      <ErrorBanner error={err ?? list.error} />
      {can("file.upload") && settings.data && <UploadForm settings={settings.data} envs={envs.data?.items ?? []} onDone={(f) => { list.reload(); setOpen(f.id); }} setErr={setErr} />}
      <div className="row" role="search" aria-label="Filter files">
        <label>Environment<select value={env} onChange={(e) => { setEnv(e.target.value); reset(); }}><option value="">All</option>{(envs.data?.items ?? []).map((e) => <option key={e.code}>{e.code}</option>)}</select></label>
        <label>Status<select value={status} onChange={(e) => { setStatus(e.target.value); reset(); }}><option value="">Any</option><option>READY</option><option>NEEDS_REVIEW</option><option>QUARANTINED</option></select></label>
        <label>Type<select value={type} onChange={(e) => { setType(e.target.value); reset(); }}><option value="">Any</option><option>csv</option><option>xlsx</option><option>json</option><option>jsonl</option><option>xml</option></select></label>
        <label>Search<input value={q} placeholder="file name" onChange={(e) => { setQ(e.target.value); reset(); }} /></label>
        <label>Sort by<select value={sort} onChange={(e) => setSort(e.target.value)}><option value="uploaded_at">Uploaded</option><option value="name">Name</option><option value="size">Size</option><option value="status">Status</option></select></label>
        <label>Order<select value={order} onChange={(e) => setOrder(e.target.value)}><option value="desc">Newest / largest first</option><option value="asc">Oldest / smallest first</option></select></label>
      </div>
      {list.loading && !list.data ? <p>Loading…</p> : !list.data?.items.length ? <Empty title="No files">Upload a file above, or change the filters.</Empty> : (<>
        <table data-testid="files"><thead><tr><th>Name</th><th>Environment</th><th>Type</th><th>Size</th><th>Rows</th><th>Status</th><th>Uploaded</th><th>Expires</th></tr></thead>
          <tbody>{list.data.items.map((f) => (
            <tr key={f.id} className={`clickable ${open === f.id ? "sel" : ""}`} tabIndex={0} data-testid={`file-${f.name}`} onClick={() => setOpen(f.id)} onKeyDown={(e) => { if (e.key === "Enter") setOpen(f.id); }}>
              <td><strong>{f.name}</strong>{f.version > 1 && <span className="muted small"> v{f.version}</span>}</td><td>{f.environment}</td><td>{f.file_type}</td><td>{size(f.size_bytes)}</td>
              <td>{f.row_count === null ? "—" : `${f.row_count.toLocaleString()}${f.row_count_exact ? "" : "~"}`}</td><td><StatusBadge status={f.status} /></td>
              <td>{fmtTime(f.uploaded_at)}<br /><span className="muted small">{f.uploaded_by}</span></td><td>{fmtTime(f.expires_at)}</td></tr>))}</tbody></table>
        <div className="row"><span className="muted small">{list.data.total} file(s)</span><div className="grow" />
          <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}>Previous</button>
          <button disabled={offset + limit >= list.data.total} onClick={() => setOffset(offset + limit)}>Next</button></div></>)}
      {open && <FileDetail key={open} id={open} onChanged={list.reload} onClose={() => setOpen(null)} setErr={setErr} />}
    </div>
  );
}

function UploadForm({ settings, envs, onDone, setErr }: { settings: FileSettingsInfo; envs: Env[]; onDone: (f: ManagedFile) => void; setErr: (s: string | null) => void }) {
  const [env, setEnv] = useState("");
  const [desc, setDesc] = useState("");
  const [days, setDays] = useState(settings.retention_default_days);
  const [file, setFile] = useState<File | null>(null);
  const [pct, setPct] = useState<number | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { if (!env && envs.length) setEnv(envs[0].code); }, [envs.length]); // eslint-disable-line react-hooks/exhaustive-deps
  const tooBig = !!file && file.size > settings.max_mb * 1048576;

  async function submit(e: FormEvent) {
    e.preventDefault(); if (!file) return;
    setErr(null); setMsg(null); setPct(0);
    const form = new FormData();
    form.append("environment", env); form.append("description", desc); form.append("retention_days", String(days)); form.append("file", file);
    try { const f = await uploadFile(form, setPct); setMsg(`Uploaded ${f.name}: ${f.status === "READY" ? "ready to use" : f.status.replaceAll("_", " ").toLowerCase()}.`); setFile(null); setDesc(""); if (input.current) input.current.value = ""; onDone(f); }
    catch (x) { setErr((x as Error).message); } finally { setPct(null); }
  }
  return (
    <form className="card form" onSubmit={submit} aria-label="Upload a file">
      <h2>Upload</h2>
      <div className="row">
        <label>Environment<select value={env} onChange={(e) => setEnv(e.target.value)}>{envs.map((x) => <option key={x.code}>{x.code}</option>)}</select></label>
        <label className="grow">File<input ref={input} type="file" aria-label="File to upload" accept={settings.allowed_extensions.map((x) => "." + x).join(",")} onChange={(e) => setFile(e.target.files?.[0] ?? null)} /></label>
        <label>Keep for (days)<input type="number" min={1} max={settings.retention_max_days} value={days} onChange={(e) => setDays(+e.target.value)} style={{ width: 90 }} /></label>
      </div>
      <label>Description (optional)<input value={desc} maxLength={1000} onChange={(e) => setDesc(e.target.value)} /></label>
      <small className="muted">Allowed: {settings.allowed_extensions.map((x) => "." + x).join(" ")} · up to {settings.max_mb} MB · malware scanning: {settings.scanner === "none" ? "not configured" : settings.scanner}{settings.scan_required ? " (required: unverified files are quarantined)" : ""}</small>
      {tooBig && <div className="banner bad" role="alert">This file is {size(file!.size)}; the limit is {settings.max_mb} MB.</div>}
      <div className="row"><button className="primary" disabled={!file || tooBig || pct !== null}>{pct === null ? "Upload" : `Uploading… ${pct}%`}</button></div>
      {pct !== null && <progress value={pct} max={100} aria-label="Upload progress" />}
      {msg && <div className="banner ok" role="status" data-testid="upload-ok">{msg}</div>}
    </form>
  );
}

function FileDetail({ id, onChanged, onClose, setErr }: { id: string; onChanged: () => void; onClose: () => void; setErr: (s: string | null) => void }) {
  const { can } = useAuth();
  const f = useLoad(() => api<ManagedFile>(`/files/${id}`), [id]);
  const [rows, setRows] = useState<{ columns: string[]; rows: Record<string, unknown>[]; truncated: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  const [delim, setDelim] = useState("");
  const [enc, setEnc] = useState("");
  const [header, setHeader] = useState("auto");
  const [sheet, setSheet] = useState("");
  const [rpath, setRpath] = useState("");
  const [nulls, setNulls] = useState("");
  const [days, setDays] = useState(0);
  const d = f.data?.detected;
  const env = f.data?.environment ?? "";
  useEffect(() => {
    if (!d) return;
    setDelim(d.delimiter ?? ""); setEnc(d.encoding ?? ""); setHeader(d.has_header === null ? "auto" : d.has_header ? "yes" : "no"); setSheet(d.sheet ?? ""); setRpath(d.record_path ?? "");
    setNulls(d.null_tokens.join(", ")); setDays(f.data?.retention_days ?? 0);
  }, [f.data?.sha256, JSON.stringify(f.data?.options), f.data?.retention_days]); // eslint-disable-line react-hooks/exhaustive-deps
  const act = async (fn: () => Promise<unknown>, after?: () => void) => { setBusy(true); setErr(null); try { await fn(); f.reload(); onChanged(); after?.(); } catch (x) { setErr((x as Error).message); } finally { setBusy(false); } };

  async function preview() { setErr(null); try { setRows(await api(`/files/${id}/preview?rows=25`)); } catch (x) { setErr((x as Error).message); } }
  function apply(e: FormEvent) {
    e.preventDefault();
    const options: Record<string, unknown> = {};
    if (d?.file_type === "csv") { options.delimiter = delim; options.encoding = enc; }
    if (d?.file_type === "csv" || d?.file_type === "xlsx") { if (header !== "auto") options.has_header = header === "yes"; }
    if (d?.file_type === "xlsx" && sheet) options.sheet = sheet;
    if (["json", "xml"].includes(d?.file_type ?? "")) options.record_path = rpath;
    options.null_tokens = nulls.split(",").map((x) => x.trim());  // an empty entry means "an empty value is empty"
    act(() => api(`/files/${id}`, { method: "PATCH", body: { options } }), () => setRows(null));
  }
  if (f.loading && !f.data) return <p>Loading…</p>;
  const x = f.data;
  if (!x || !d) return <ErrorBanner error={f.error} />;
  const canManage = can("file.upload", env);
  return (
    <section className="card" aria-label={`File ${x.name}`} data-testid="file-detail">
      <div className="row"><h2>{x.name}</h2><StatusBadge status={x.status} /><span className="badge neutral">{x.environment}</span><div className="grow" /><button onClick={onClose}>Close</button></div>
      {x.problems.map((p) => <div key={p} className="banner bad" role="alert">⚠ {p}. Choose how to read it below.</div>)}
      {x.status === "QUARANTINED" && <div className="banner bad" role="alert">This file is quarantined ({SCAN[x.scan_status] ?? x.scan_status}{x.scan_detail ? `: ${x.scan_detail}` : ""}) and cannot be used or downloaded.</div>}
      {x.warnings.map((w) => <div key={w} className="banner warn-banner">{w}</div>)}
      <table className="small" data-testid="file-meta"><tbody>
        <tr><th>Original name</th><td>{x.name}{x.version > 1 && ` (upload ${x.version} of this name)`}</td></tr>
        <tr><th>Type · size</th><td>{x.file_type} · {size(x.size_bytes)} · {x.row_count === null ? "rows not counted" : `${x.row_count.toLocaleString()}${x.row_count_exact ? "" : "~"} rows`}</td></tr>
        <tr><th>Checksum (SHA-256)</th><td className="mono" style={{ wordBreak: "break-all" }}>{x.sha256}</td></tr>
        <tr><th>Uploaded</th><td>{fmtTime(x.uploaded_at)} by {x.uploaded_by}</td></tr>
        <tr><th>Malware scan</th><td>{SCAN[x.scan_status] ?? x.scan_status}{x.scan_detail ? ` (${x.scan_detail})` : ""}</td></tr>
        <tr><th>Retention</th><td>{x.retention_days} days — deleted automatically {fmtTime(x.expires_at)}</td></tr>
        {x.description && <tr><th>Description</th><td>{x.description}</td></tr>}
        <tr><th>Use in an integration</th><td>connection type <code>managed_files</code>, object <code>{x.name}</code> (latest upload of that name) or <code>#{x.id}</code> (exactly this file)</td></tr>
      </tbody></table>

      <h3>How it is read</h3>
      <form className="form" onSubmit={apply} aria-label="Reading options">
        <div className="row">
          {d.file_type === "csv" && <><label>Delimiter<select value={delim} onChange={(e) => setDelim(e.target.value)}>{DELIMS.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</select></label>
            <label>Encoding<input value={enc} list="encodings" onChange={(e) => setEnc(e.target.value)} /><datalist id="encodings"><option>utf-8</option><option>utf-8-sig</option><option>utf-16</option><option>cp1252</option><option>latin-1</option></datalist></label></>}
          {(d.file_type === "csv" || d.file_type === "xlsx") && <label>First row is a header<select value={header} onChange={(e) => setHeader(e.target.value)}>
            <option value="auto">Detect{d.header_confidence && d.header_confidence !== "set by you" ? ` (${d.has_header ? "yes" : "no"}, ${d.header_confidence} confidence)` : ""}</option><option value="yes">Yes</option><option value="no">No</option></select></label>}
          {d.file_type === "xlsx" && <label>Sheet<select value={sheet} onChange={(e) => setSheet(e.target.value)}>{d.sheets.map((s) => <option key={s.name} value={s.name}>{s.name}{s.rows ? ` (${s.rows} rows)` : ""}</option>)}</select></label>}
          {["json", "xml"].includes(d.file_type) && <label>Record {d.file_type === "xml" ? "element" : "path"}<input value={rpath} onChange={(e) => setRpath(e.target.value)} placeholder={d.file_type === "xml" ? "person" : "result.items"} /></label>}
          {d.file_type === "jsonl" && <span className="muted small">JSON Lines: one record per line.</span>}
          <label className="grow">Values treated as empty<input value={nulls} onChange={(e) => setNulls(e.target.value)} /></label>
        </div>
        {canManage && <div className="row"><button className="primary" disabled={busy}>Apply and re-detect</button><span className="muted small">Your choices are kept with the file; integrations read it this way.</span></div>}
      </form>

      <h3>Columns</h3>
      <table className="small" data-testid="file-schema"><thead><tr><th>#</th><th>Name</th><th>Type</th><th>Empty values</th></tr></thead>
        <tbody>{d.columns.map((c, i) => <tr key={c.name + i}><td>{i + 1}</td><td className="mono">{c.name}</td><td>{c.type}</td><td>{c.null_count > 0 ? `${c.null_count} in the sample` : c.nullable ? "allowed" : "none"}</td></tr>)}</tbody></table>
      <p className="muted small">Types are detected from the first rows; values that are empty (per the list above) become empty in integrations.</p>

      <div className="row">
        {can("data.preview", env) && <button onClick={preview} disabled={busy || x.status === "QUARANTINED"}>Preview rows</button>}
        {can("file.download", env) && <button onClick={() => act(() => downloadFile(x.id, x.name))} disabled={busy || x.status === "QUARANTINED"}>Download</button>}
        {canManage && <button onClick={() => act(() => api(`/files/${id}/rescan`, { method: "POST" }))} disabled={busy}>Scan again</button>}
        {canManage && <label className="inline">Keep for (days)<input type="number" min={1} value={days} onChange={(e) => setDays(+e.target.value)} style={{ width: 80 }} /></label>}
        {canManage && days !== x.retention_days && days > 0 && <button onClick={() => act(() => api(`/files/${id}`, { method: "PATCH", body: { retention_days: days } }))}>Save retention</button>}
        <div className="grow" />
        {can("file.delete", env) && <button className="danger-outline" disabled={busy} onClick={() => { if (window.confirm(`Delete "${x.name}"? The file is removed permanently; integrations that read it will fail.`)) act(() => api(`/files/${id}`, { method: "DELETE" }), onClose); }}>Delete</button>}
      </div>
      {rows && (<div className="pv-table" data-testid="file-preview"><table className="small"><thead><tr>{rows.columns.map((c) => <th key={c}>{c}</th>)}</tr></thead>
        <tbody>{rows.rows.map((r, i) => <tr key={i}>{rows.columns.map((c) => <td key={c}>{r[c] === null || r[c] === undefined ? <span className="null">null</span> : String(r[c])}</td>)}</tr>)}</tbody></table>
        {rows.truncated && <p className="muted small">First {rows.rows.length} rows shown.</p>}</div>)}
    </section>
  );
}
