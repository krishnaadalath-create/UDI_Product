// Centralised API client. All server calls go through `api()`; the token lives in sessionStorage only.
const TOKEN_KEY = "udi.token";
let onUnauthorized: () => void = () => {};

export const setUnauthorizedHandler = (fn: () => void) => { onUnauthorized = fn; };
export const getToken = () => sessionStorage.getItem(TOKEN_KEY);
export const setToken = (t: string | null) => (t ? sessionStorage.setItem(TOKEN_KEY, t) : sessionStorage.removeItem(TOKEN_KEY));

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string, public problems: string[] = []) { super(message); }
}

export async function api<T = unknown>(path: string, opts: { method?: string; body?: unknown } = {}): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  let res: Response;
  try {
    res = await fetch(`/api/v1${path}`, { method: opts.method ?? "GET", headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined });
  } catch {
    throw new ApiError(0, "NETWORK", "Cannot reach the UDI server.");
  }
  if (res.status === 401 && !path.startsWith("/auth/")) { setToken(null); onUnauthorized(); }
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const e = data?.error;
    // FastAPI request-validation errors use {detail:[...]}; flatten them to a readable message.
    const msg = e?.message ?? (Array.isArray(data?.detail) ? data.detail.map((d: { loc: string[]; msg: string }) =>
      `${d.loc.slice(1).join(".")}: ${d.msg}`).join("; ") : `Request failed (${res.status})`);
    throw new ApiError(res.status, e?.code ?? "ERROR", msg, Array.isArray(e?.problems) ? e.problems : []);
  }
  return data as T;
}

// ---- response types
export interface Me { id: string; email: string; roles: { role: string; environment: string | null }[];
  permissions: { permission: string; environment: string | null }[] }
export interface Env { code: string; name: string }
export interface Connection { code: string; name: string; connector_type: string;
  environments: { environment: string; settings: Record<string, unknown>; has_secret: boolean; agent_id?: string | null; agent_name?: string | null; secret_refs?: Record<string, string>; status: string; last_tested_at: string | null }[] }
export interface FlowSummary { code: string; name: string; latest_version: number; latest_status: string }
export interface FlowVersionInfo { version: number; status: string; checksum: string | null; definition: import("./flowModel").FlowDefinition }
export interface TargetRun { status: string; records_written: number; records_failed: number; attempts: number; error: string | null }
export interface ExecutionSummary { agent?: string | null; id: string; flow: string; version: number; status: string; environment: string;
  started_at: string | null; finished_at: string | null }
export interface ExecutionDetail { agent?: { id: string; name: string } | null; id: string; flow: string; version: number; status: string; environment: string;
  error: string | null; started_at: string | null; finished_at: string | null; pause_requested: boolean;
  cancel_requested: boolean; targets: Record<string, TargetRun> }
export interface WorkersInfo { queue: { ready: number; in_flight: number };
  workers: { id: string; host: string; pid: number; current_run: string | null; jobs_done: number; last_seen_seconds_ago: number; alive: boolean }[] }
export interface RecordError { target_id: string; node_id: string; record_key: string; field: string | null; code: string;
  severity: string; message: string; chunk_seq: number; payload: Record<string, unknown> | null }
export interface AuditItem { at: string; actor_id: string | null; action: string; entity: string; entity_id: string; environment: string | null; detail: Record<string, unknown> }
export interface SchemaField { name: string; type: string; nullable: boolean }

export interface PreviewError { node_id: string; record_key: string; field: string | null; code: string; severity: string;
  message: string; payload: Record<string, unknown> | null }
export interface PreviewResult {
  node: string; columns: string[]; rows: Record<string, unknown>[]; rows_returned: number; more_rows: boolean;
  rows_in_sample: number; rejected: number; errors: PreviewError[]; errors_total: number;
  sources: Record<string, { rows_read: number; truncated: boolean; role: string; cap: number }>;
  warnings: string[]; timed_out: boolean; elapsed_ms: number; projected_to_target_columns: boolean }

export interface Blackout { days?: string[]; start?: string; end?: string; from?: string; to?: string }
export interface UpcomingTime { at: string; local: string; blocked_by_blackout: boolean }
export interface ScheduleCore { name: string; kind: string; spec: Record<string, unknown>; timezone: string; version: number | null;
  blackouts: Blackout[]; retry: { max_retries: number; delay_seconds: number }; misfire_grace_seconds: number }
export interface Schedule extends ScheduleCore { id: string; flow: string; environment: string; enabled: boolean;
  next_run_at: string | null; last_run_at: string | null; last_outcome: string | null; last_status: string | null; upcoming?: UpcomingTime[] }
export interface ScheduleHistoryItem { scheduled_for: string; fired_at: string; origin: string; outcome: string; detail: string;
  run_id: string | null; retries_used: number; final_status: string | null }
export interface Trigger { id: string; name: string; flow: string; environment: string; enabled: boolean; version: number | null;
  last_fired_at: string | null; url_path: string; token?: string }

export interface NotificationEvent { event: string; label: string; help: string; failure: boolean }
export interface Channel { id: string; name: string; kind: "email" | "teams" | "webhook"; settings: Record<string, unknown>; destination: string;
  has_secret: boolean; events: string[]; environments: string[]; flows: string[]; throttle_seconds: number; enabled: boolean }
export interface NotificationRecord { id: string; channel: string; channel_id: string; event: string; status: string; attempts: number;
  last_error: string; created_at: string; sent_at: string | null; next_attempt_at: string | null; title: string }

export interface FusionTemplateSummary { kind: "fbdi" | "hdl"; code: string; versions: number[] }
export interface FusionJob { phase: string | null; job_id: string | null; kind?: string; outcome?: string; status?: string; content_id?: string | null; file_name?: string | null;
  rows?: number; files?: Record<string, number>; polls?: number; error_count?: number; errors: string[]; errors_hidden?: boolean;
  catalog?: { version: string; overrides: string }; reason?: string | null; warning_policy?: string }
export interface ArtifactItem { name: string; size: number; modified: number }

/** Authenticated file download (a plain link cannot carry the bearer token). */
export async function downloadArtifact(runId: string, name: string): Promise<void> {
  const res = await fetch(`/api/v1/executions/${runId}/artifacts/${name}`, { headers: { Authorization: `Bearer ${getToken() ?? ""}` } });
  if (!res.ok) throw new ApiError(res.status, "DOWNLOAD", res.status === 403 ? "You do not have permission to download this file." : `Download failed (${res.status})`);
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url; a.download = name.split("/").pop() ?? "artifact"; document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(url);
}

export interface ApprovalReq { id: string; action: "deploy" | "publish"; flow: string; flow_name: string; version: number; environment: string | null; status: string; reason: string;
  requested_by: string; mine: boolean; required_approvals: number; approvals: number; expires_at: string; created_at: string; checksum: string;
  can_decide: boolean; can_cancel: boolean; decisions: { by: string; decision: string; comment: string; at: string }[];
  deployed_version?: number | null; diff?: { added: string[]; removed: string[]; changed: string[]; baseline: boolean } }
export interface PublishPolicy { enabled: boolean; required_approvals: number | null; ttl_hours: number | null; can_manage: boolean }
export interface ApprovalPolicyRow { environment: string; required_approvals: number | null; ttl_hours: number | null; enabled: boolean; can_manage: boolean }
export interface Agent { id: string; name: string; status: "ACTIVE" | "REVOKED"; version: string; hostname: string; platform: string; last_heartbeat: string | null;
  online: boolean; outdated: boolean; fingerprint: string; created_at: string; revoked_at: string | null; key_rotated_at: string | null;
  info: { allowed_types?: string[]; allowed_hosts_count?: number; allowed_dirs_count?: number; active_rpcs?: number; policy_digest?: string; allow_execution?: boolean; active_runs?: number; run_capacity?: number; reports_error_messages?: boolean } }
export interface AgentEnrollment { id: string; name: string; expires_at: string }
export interface AgentActivity { op: string; connector_type: string; destination: string; status: string; error_code: string | null; created_at: string;
  ms: number | null; bytes_out: number; bytes_in: number }
export interface AvailableAgent { id: string; name: string; online: boolean }
export interface SessionRow { id: string; created_at: string; last_seen_at: string; expires_at: string; ip: string; user_agent: string; method: string; current: boolean }
export interface SsoProviderRow { id: string; name: string; kind: "oidc" | "saml"; enabled: boolean; issuer: string; client_id: string; has_client_secret: boolean; scopes: string;
  idp_entity_id: string; idp_sso_url: string; idp_certificates: number; sp_entity_id: string; allowed_domains: string[]; jit_provisioning: boolean; default_role: string;
  group_claim: string; group_role_map: Record<string, string>; email_claim: string; require_verified_email: boolean; enforce: boolean;
  redirect_uri: string; acs_url: string; metadata_url: string; start_url: string }
export interface UserRow { id: string; email: string; display_name: string; is_active: boolean; created_at: string; me: boolean; can_sign_in_with_password: boolean;
  locked: boolean; active_sessions: number;
  roles: { assignment_id: string; role: string; environment: string | null }[] }
export interface RoleCatalogue { items: { name: string; permissions: string[] }[]; permissions: { code: string; description: string }[]; editable: boolean }
export type MapRow = { target: string; source?: string; expr?: string; const?: unknown };
export interface TemplateVersion { version: number; mappings: MapRow[]; keep_unmapped: boolean; checksum: string; notes: string; created_at: string; created_by: string;
  diff: { added: string[]; removed: string[]; changed: string[] } | null }
export interface TemplateSummary { code: string; name: string; description: string; archived: boolean; latest_version: number; mapping_count: number; updated_at: string;
  requires_fields: string[]; used_by: number; usage?: { flow: string; flow_version: number; flow_status: string; node: string; template_version: number }[]; versions?: TemplateVersion[] }

export interface DashboardData {
  window_hours: number; since: string; until: string; environments: string[];
  runs: { total: number; by_status: Record<string, number>; success_rate: number | null; truncated: boolean;
    duration_seconds: { avg: number | null; p95: number | null; samples: number }; bucket: "hour" | "day";
    series: { start: string; succeeded: number; failed: number; other: number }[];
    worst_flows: { flow: string; environment: string; failures: number; runs: number; last_failure_at: string; last_run_id: string }[];
    recent_failures: { id: string; flow: string; version: number; environment: string; status: string; at: string; error: string }[];
    records: { written: number; failed: number };
    active: { count: number; queued: number; running: number; paused: number; oldest_seconds: number } };
  schedules: { enabled: number; disabled: number; missed: number; failed: number; overdue: number;
    next: { id: string; name: string; flow: string; environment: string; next_run_at: string }[] };
  approvals: { pending: number; mine_pending: number; awaiting_me: number } | null;
  agents: { active: number; online: number; offline: number; offline_names: string[] } | null;
  workers: { queue_ready: number; in_flight: number; alive: number; registered: number } | null;
  notifications: { sent: number; failed: number; pending: number } | null;
}

export interface LicenceInfo {
  enforcement: boolean; state: "UNLICENSED" | "INVALID" | "NOT_YET_VALID" | "ACTIVE" | "GRACE" | "EXPIRED"; problem: string | null;
  licence: { licence_id: string; licensee: string; org_code: string; domains: string[]; max_environments: number; worker_capacity: number;
    connectors: string[]; not_before: string; not_after: string; grace_days: number; issued_at: string; key_id: string } | null;
  installed_at: string | null; days_remaining: number | null; can_manage: boolean; trusted_keys: number;
  usage: { environments: number; worker_slots: number; workers_alive: number | null; connector_types_in_use: string[];
    connectors_outside_licence: string[]; users_outside_domain: string[] | number };
}
export interface LicenceHistoryItem { licence_id: string; installed_at: string; installed_by: string; state: string; problem: string | null;
  licensee: string | null; not_after: string | null; current?: boolean }

export interface Suggestion { target: string; source: string; expr?: string; score: number; confidence: "high" | "medium" | "low"; reason: string;
  source_type: string; target_type: string; warnings: string[] }
export interface SuggestResult { suggestions: Suggestion[]; unmatched_targets: { target: string; type: string; required: boolean }[]; unused_sources: string[];
  already_mapped: string[]; summary: { high: number; medium: number; low: number } }

export interface PromotionPath { stages: string[]; require_successful_run: boolean; configured: boolean; can_manage: boolean; environments: string[] }
export interface PromotionCell { version: number; deployed_at: string; by: string; via: string; rollback: boolean }
export interface PromotionOverview { stages: string[]; path: string[]; require_successful_run: boolean;
  items: { flow: string; name: string; latest_published: number | null; cells: Record<string, PromotionCell | null>;
    pending: { from: string; to: string; version: number; replaces: number | null }[] }[] }
export interface PreflightCheck { key: string; status: "pass" | "fail" | "warn" | "info"; title: string; message: string; items?: { connection: string; status: string; message: string }[] }
export interface DiffDetail { baseline: boolean; added: string[]; removed: string[]; identical: boolean;
  changed: { node: string; type: string; type_changed: boolean; config: { key: string; from: string; to: string }[] }[];
  edges_added: { source: string; target: string }[]; edges_removed: { source: string; target: string }[]; settings: { key: string; from: string; to: string }[] }
export interface Preflight { flow: string; version: number; environment: string; previous_stage: string | null; rollback: boolean; active_version: number | null;
  checks: PreflightCheck[]; changes: DiffDetail; can_promote: boolean; blockers: string[] }
export interface DeploymentRow { id: string; version: number; environment: string; deployed_by: string; deployed_at: string; via: string;
  from_environment: string | null; rollback: boolean; note: string; approval_request: string | null; active: boolean }

export interface StorageInfo { backend: "local" | "s3"; directory?: string; bucket?: string; prefix?: string; endpoint?: string; region?: string;
  encryption: string; tls?: boolean; shared_volume_required_for_multiple_nodes?: boolean }
export interface StorageCheck extends StorageInfo { ok: boolean; steps: string[]; error?: string; latency_ms: number }

export interface AgentExecution { environment: string; enabled: boolean; can_manage: boolean; agent: { id: string; name: string; online: boolean; allows_execution: boolean } | null }

export interface FileColumn { name: string; type: string; nullable: boolean; null_count: number }
export interface FileDetected { file_type: string; encoding: string | null; bom: boolean; delimiter: string | null; has_header: boolean | null; header_confidence: string | null;
  sheet: string | null; sheets: { name: string; rows: number | null; columns: number | null; state: string }[]; record_path: string | null; columns: FileColumn[];
  row_count: number | null; row_count_exact: boolean; null_tokens: string[]; warnings: string[]; problems: string[] }
export interface ManagedFile { id: string; name: string; description: string; environment: string; file_type: string; size_bytes: number; sha256: string; uploaded_by: string;
  uploaded_at: string; status: string; scan_status: string; scan_detail: string; retention_days: number; expires_at: string | null; version: number; row_count: number | null;
  row_count_exact: boolean | null; columns: number; problems: string[]; warnings: string[]; detected?: FileDetected; options?: Record<string, unknown> }
export interface FileSettingsInfo { max_mb: number; allowed_extensions: string[]; retention_default_days: number; retention_max_days: number; scanner: string; scan_required: boolean }

/** Multipart upload with progress (fetch cannot report upload progress). Throws ApiError with the server's code and message. */
export function uploadFile(form: FormData, onProgress: (pct: number) => void): Promise<ManagedFile> {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", "/api/v1/files");
    x.setRequestHeader("Authorization", `Bearer ${getToken() ?? ""}`);
    x.upload.onprogress = (e) => e.lengthComputable && onProgress(Math.round((e.loaded / e.total) * 100));
    x.onerror = () => reject(new ApiError(0, "NETWORK", "Cannot reach the UDI server."));
    x.onload = () => {
      let data: { error?: { code?: string; message?: string } } | null = null;
      try { data = x.responseText ? JSON.parse(x.responseText) : null; } catch { /* non-JSON error page */ }
      if (x.status >= 200 && x.status < 300) resolve(data as unknown as ManagedFile);
      else reject(new ApiError(x.status, data?.error?.code ?? "ERROR", data?.error?.message ?? `Upload failed (${x.status})`));
    };
    x.send(form);
  });
}

export async function downloadFile(id: string, name: string): Promise<void> {
  const res = await fetch(`/api/v1/files/${id}/download`, { headers: { Authorization: `Bearer ${getToken() ?? ""}` } });
  if (!res.ok) {
    let msg = `Download failed (${res.status})`;
    try { msg = (await res.json())?.error?.message ?? msg; } catch { /* keep the generic message */ }
    throw new ApiError(res.status, "DOWNLOAD", res.status === 403 ? "You do not have permission to download this file." : msg);
  }
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(url);
}
