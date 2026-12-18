import { useEffect, useState } from "react";
import { api, downloadArtifact, type ArtifactItem, type FusionJob } from "../api";
import { ErrorBanner, StatusBadge, useLoad, usePoll } from "./ui";

const OUTCOME: Record<string, string> = { succeeded: "SUCCEEDED", warning: "PARTIAL_SUCCESS", failed: "FAILED", skipped: "CANCELLED" };
const PHASE: Record<string, string> = { intent: "Submitting to Fusion…", uploaded: "Uploaded; submitting the load…", submitted: "Waiting for the Fusion job to finish…" };

/** Oracle Fusion job details for an execution. Renders nothing for runs without a Fusion target. */
export function FusionPanel({ runId, canDownload, live }: { runId: string; canDownload: boolean; live: boolean }) {
  const jobs = useLoad(() => api<{ targets: Record<string, FusionJob> }>(`/executions/${runId}/fusion`), [runId]);
  const arts = useLoad(() => api<{ items: ArtifactItem[] }>(`/executions/${runId}/artifacts`), [runId]);
  usePoll(live, () => { jobs.reload(); arts.reload(); });
  // when the run stops being live, take one final snapshot: the last poll may predate the final result
  useEffect(() => { if (!live) { jobs.reload(); arts.reload(); } }, [live]); // eslint-disable-line react-hooks/exhaustive-deps
  const [err, setErr] = useState<string | null>(null);
  const entries = Object.entries(jobs.data?.targets ?? {});
  if (!entries.length) return null;
  return (
    <section>
      <h2>Oracle Fusion jobs</h2>
      <ErrorBanner error={err ?? jobs.error} />
      {entries.map(([t, j]) => (
        <div className="card" key={t}>
          <div className="row"><strong className="mono">{t}</strong><span className="badge neutral">{(j.kind ?? "job").toUpperCase()}</span>
            {j.outcome ? <StatusBadge status={OUTCOME[j.outcome] ?? j.outcome.toUpperCase()} /> : <span className="muted small" aria-live="polite">{PHASE[j.phase ?? ""] ?? "Preparing…"}</span>}
            {j.status && <span className="muted small">Fusion status: <strong>{j.status}</strong></span>}</div>
          <table className="small"><tbody>
            <tr><td className="muted">Fusion job (request) id</td><td className="mono">{j.job_id ?? "—"}</td></tr>
            {j.content_id && <tr><td className="muted">UCM document id</td><td className="mono">{j.content_id}</td></tr>}
            {j.file_name && <tr><td className="muted">Uploaded file</td><td className="mono">{j.file_name}</td></tr>}
            {j.rows !== undefined && <tr><td className="muted">Rows sent</td><td>{j.rows.toLocaleString()}{j.files ? ` (${Object.entries(j.files).map(([f, n]) => `${f}: ${n}`).join(", ")})` : ""}</td></tr>}
            {j.polls !== undefined && <tr><td className="muted">Status checks</td><td>{j.polls}</td></tr>}
            {j.catalog && <tr><td className="muted">Action catalogue</td><td>v{j.catalog.version}{j.catalog.overrides !== "none" ? ` + overrides ${j.catalog.overrides}` : ""}</td></tr>}
            {j.reason === "warnings" && <tr><td className="muted">Why failed</td><td>Warnings are treated as failures (warning_policy = {j.warning_policy}).</td></tr>}
          </tbody></table>
          {(j.error_count ?? 0) > 0 && (<>
            <h4>Import messages ({j.error_count})</h4>
            {j.errors_hidden ? <p className="muted small">The message text can contain business data and is hidden for your role. The count above is shown for everyone.</p>
              : <ul className="mono small">{j.errors.map((e, i) => <li key={i}>{e}</li>)}</ul>}</>)}
        </div>))}
      {(arts.data?.items.length ?? 0) > 0 && (<>
        <h4>Run artifacts</h4>
        <table className="small"><thead><tr><th>File</th><th>Size</th><th /></tr></thead>
          <tbody>{arts.data!.items.map((a) => (
            <tr key={a.name}><td className="mono">{a.name}</td><td>{a.size.toLocaleString()} B</td>
              <td>{canDownload ? <button onClick={async () => { setErr(null); try { await downloadArtifact(runId, a.name); } catch (e) { setErr((e as Error).message); } }}>Download</button>
                : <span className="muted small">needs payload access</span>}</td></tr>))}</tbody></table></>)}
    </section>
  );
}
