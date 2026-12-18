import { useState, type FormEvent } from "react";
import { api, type ApprovalPolicyRow, type ApprovalReq, type PublishPolicy } from "../api";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad, usePoll } from "../components/ui";

type Tab = "decide" | "mine" | "all";

export function ApprovalsPage() {
  const [tab, setTab] = useState<Tab>("decide");
  const list = useLoad(() => api<{ items: ApprovalReq[] }>("/approvals?limit=200"), []);
  const pols = useLoad(() => api<{ items: ApprovalPolicyRow[]; publish: PublishPolicy }>("/approval-policies"), []);
  usePoll(true, list.reload, 6000);
  const [open, setOpen] = useState<string | null>(null);
  const [detail, setDetail] = useState<ApprovalReq | null>(null);
  const [comment, setComment] = useState("");
  const [err, setErr] = useState<string | null>(null);

  const items = (list.data?.items ?? []).filter((r) => tab === "all" || (tab === "mine" ? r.mine : r.status === "PENDING" && r.can_decide));
  const decideCount = (list.data?.items ?? []).filter((r) => r.status === "PENDING" && r.can_decide).length;

  async function show(id: string) {
    setErr(null); setComment("");
    if (open === id) { setOpen(null); setDetail(null); return; }
    try { setDetail(await api<ApprovalReq>(`/approvals/${id}`)); setOpen(id); } catch (x) { setErr((x as Error).message); }
  }
  async function act(kind: "approve" | "reject" | "cancel") {
    setErr(null);
    try { setDetail(await api<ApprovalReq>(`/approvals/${open}/${kind}`, { method: "POST", body: kind === "cancel" ? undefined : { comment } })); setComment(""); list.reload(); }
    catch (x) { setErr((x as Error).message); }
  }

  return (
    <div className="page">
      <h1>Approvals</h1>
      <p className="muted">Environments with an approval policy only accept a deployment after other people have approved <em>that exact published version</em>; if publishing has a policy, a draft is published only after others approved <em>that exact draft</em>. You can never approve your own request, an approval is used once, and it expires.</p>
      <ErrorBanner error={err ?? list.error} />
      <div className="row" role="tablist">
        <button role="tab" aria-selected={tab === "decide"} className={tab === "decide" ? "primary" : ""} onClick={() => setTab("decide")}>Needs my decision{decideCount ? ` (${decideCount})` : ""}</button>
        <button role="tab" aria-selected={tab === "mine"} className={tab === "mine" ? "primary" : ""} onClick={() => setTab("mine")}>My requests</button>
        <button role="tab" aria-selected={tab === "all"} className={tab === "all" ? "primary" : ""} onClick={() => setTab("all")}>All</button>
      </div>
      {list.loading && !list.data ? <p>Loading…</p> : !items.length ? <Empty title={tab === "decide" ? "Nothing is waiting for you" : "No requests"}>Requests appear here when someone asks to deploy to an environment with an approval policy.</Empty> : (
        <table><thead><tr><th>Integration</th><th>Action</th><th>Requested by</th><th>Status</th><th>Approvals</th><th>Expires</th></tr></thead>
          <tbody>{items.map((r) => (
            <tr key={r.id} className="clickable" tabIndex={0} onClick={() => show(r.id)} onKeyDown={(e) => { if (e.key === "Enter") show(r.id); }}>
              <td>{r.flow} v{r.version}</td><td>{r.action === "publish" ? "Publish" : `Deploy to ${r.environment}`}</td><td>{r.requested_by}</td><td><StatusBadge status={r.status} /></td>
              <td>{r.approvals}/{r.required_approvals}</td><td>{fmtTime(r.expires_at)}</td></tr>))}</tbody></table>)}
      {detail && open === detail.id && (
        <section className="card" aria-label="Request detail">
          <h2>{detail.action === "publish" ? `Publish ${detail.flow} v${detail.version}` : `${detail.flow} v${detail.version} → ${detail.environment}`} <StatusBadge status={detail.status} /></h2>
          <p><strong>Why:</strong> {detail.reason}</p>
          <p className="small muted">Requested by {detail.requested_by} · {fmtTime(detail.created_at)} · version fingerprint <span className="mono">{detail.checksum.slice(0, 12)}</span></p>
          {detail.diff && (<p className="small"><strong>Change versus {detail.action === "publish" ? (detail.deployed_version ? `v${detail.deployed_version}, the last published version` : "nothing published yet") : detail.deployed_version ? `v${detail.deployed_version} currently in ${detail.environment}` : `${detail.environment} (nothing deployed yet)`}:</strong>{" "}
            {detail.diff.baseline ? [`${detail.diff.added.length} step(s) added${detail.diff.added.length ? ` (${detail.diff.added.join(", ")})` : ""}`, `${detail.diff.removed.length} removed${detail.diff.removed.length ? ` (${detail.diff.removed.join(", ")})` : ""}`, `${detail.diff.changed.length} changed${detail.diff.changed.length ? ` (${detail.diff.changed.join(", ")})` : ""}`].join(", ")
              : `${detail.action === "publish" ? "first version" : "new in this environment"}: ${detail.diff.added.join(", ")}`}.</p>)}
          {detail.decisions.length > 0 && (<ul className="small">{detail.decisions.map((d, i) => <li key={i}><strong>{d.by}</strong> {d.decision === "APPROVE" ? "approved" : "rejected"} · {fmtTime(d.at)}{d.comment && <> — “{d.comment}”</>}</li>)}</ul>)}
          {(detail.can_decide || detail.can_cancel) && (
            <div className="row">
              {detail.can_decide && <><label className="inline grow">Comment<input value={comment} onChange={(e) => setComment(e.target.value)} placeholder="Required when rejecting" /></label>
                <button className="primary" onClick={() => act("approve")}>Approve</button>
                <button className="danger-outline" onClick={() => act("reject")}>Reject</button></>}
              {detail.can_cancel && <button onClick={() => act("cancel")}>Cancel request</button>}
            </div>)}
          {detail.status === "APPROVED" && <p className="small">Approved. {detail.action === "publish" ? "Publish" : "Deploy"} it from the integration's page before it expires{detail.action === "publish" ? "; editing the draft first would cancel this approval" : ""}.</p>}
        </section>)}
      <Policies rows={pols.data?.items ?? []} publish={pols.data?.publish ?? null} reload={pols.reload} setErr={setErr} />
    </div>
  );
}

function Policies({ rows, publish, reload, setErr }: { rows: ApprovalPolicyRow[]; publish: PublishPolicy | null; reload: () => void; setErr: (s: string | null) => void }) {
  const [edit, setEdit] = useState<{ env: string; n: number; ttl: number } | null>(null); // env "publish" = the org-level publish policy
  async function save(e: FormEvent) {
    e.preventDefault(); setErr(null);
    try { await api(`/approval-policies/${edit!.env === "publish" ? "publish" : edit!.env}`, { method: "PUT", body: { required_approvals: edit!.n, ttl_hours: edit!.ttl } }); setEdit(null); reload(); }
    catch (x) { setErr((x as Error).message); }
  }
  async function remove(env: string) {
    if (!window.confirm(env === "publish" ? "Remove the approval policy from publishing? Drafts will then be published without approval." : `Remove the approval policy from ${env}? Deployments there will no longer need approval.`)) return;
    setErr(null);
    try { await api(`/approval-policies/${env}`, { method: "DELETE" }); reload(); } catch (x) { setErr((x as Error).message); }
  }
  return (
    <section>
      <h2>Policies</h2>
      <table><thead><tr><th>Applies to</th><th>Approval needed</th><th /></tr></thead>
        <tbody>
          {publish && (<tr data-testid="publish-policy"><td>Publishing a draft <span className="muted small">(any integration)</span></td>
            <td>{publish.enabled ? `${publish.required_approvals} approver(s), valid ${publish.ttl_hours} h` : <span className="muted">no — publish directly</span>}</td>
            <td>{publish.can_manage && <div className="row"><button onClick={() => setEdit({ env: "publish", n: publish.required_approvals ?? 1, ttl: publish.ttl_hours ?? 72 })}>{publish.enabled ? "Change" : "Require approval"}</button>
              {publish.enabled && <button className="danger-outline" onClick={() => remove("publish")}>Remove</button>}</div>}</td></tr>)}
          {rows.map((r) => (
          <tr key={r.environment}><td>Deploying to {r.environment}</td>
            <td>{r.enabled ? `${r.required_approvals} approver(s), valid ${r.ttl_hours} h` : <span className="muted">no — deploy directly</span>}</td>
            <td>{r.can_manage && <div className="row"><button onClick={() => setEdit({ env: r.environment, n: r.required_approvals ?? 1, ttl: r.ttl_hours ?? 72 })}>{r.enabled ? "Change" : "Require approval"}</button>
              {r.enabled && <button className="danger-outline" onClick={() => remove(r.environment)}>Remove</button>}</div>}</td></tr>))}</tbody></table>
      {edit && (
        <form className="card form" onSubmit={save} aria-label="Edit policy">
          <h3>Approval policy for {edit.env === "publish" ? "publishing" : edit.env}</h3>
          <label>Approvers required<input type="number" min={1} max={5} value={edit.n} onChange={(e) => setEdit({ ...edit, n: +e.target.value })} /></label>
          <label>Request and approval valid for (hours)<input type="number" min={1} max={720} value={edit.ttl} onChange={(e) => setEdit({ ...edit, ttl: +e.target.value })} /></label>
          <p className="small muted">{edit.env === "publish" ? "Publishing is not tied to an environment, so approvers must hold “approval.decide” in every environment (a global Approver). " : `Approvers must hold the “approval.decide” permission for ${edit.env}. `}They cannot be the person who made the request.</p>
          <div className="row"><button className="primary">Save policy</button><button type="button" onClick={() => setEdit(null)}>Cancel</button></div>
        </form>)}
    </section>
  );
}
