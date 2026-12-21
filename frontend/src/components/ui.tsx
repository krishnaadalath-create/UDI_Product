import { useEffect, useRef, useState, type ReactNode } from "react";

export function StatusBadge({ status }: { status: string }) {
  const cls = { SUCCEEDED: "ok", PUBLISHED: "ok", HEALTHY: "ok", RUNNING: "run", PENDING: "run", QUEUED: "run", PAUSED: "warn", CANCELLED: "neutral", TRIGGERED: "ok", CLAIMED: "run", SENT: "ok", ONLINE: "ok", OFFLINE: "bad", REVOKED: "bad", DONE: "ok", ACTIVE: "ok", EXPIRED: "warn", APPROVED: "ok", REJECTED: "bad", CONSUMED: "neutral", DELIVERED: "run", ABANDONED: "bad", SUPPRESSED: "neutral", SENDING: "run", MISSED: "bad", ERROR: "bad",
    SKIPPED_OVERLAP: "warn", SKIPPED_BLACKOUT: "warn", SKIPPED_NOT_DEPLOYED: "warn", DRAFT: "neutral", UNTESTED: "neutral",
    PARTIAL_SUCCESS: "warn", SKIPPED: "warn", FAILED: "bad", RETIRED: "neutral", READY: "ok", NEEDS_REVIEW: "warn", QUARANTINED: "bad", DELETED: "neutral" }[status] ?? "neutral";
  return <span className={`badge ${cls}`}>{status.replaceAll("_", " ")}</span>;
}

export function ErrorBanner({ error }: { error: string | null }) {
  return error ? <div className="banner bad" role="alert">{error}</div> : null;
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="empty"><strong>{title}</strong><div>{children}</div></div>;
}

/** Load data with explicit loading / error states. `reload()` refreshes in place (no blanking);
 *  changing `deps` discards the old data and shows the loading state again. */
export function useLoad<T>(fn: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const depKey = JSON.stringify(deps);
  const lastKey = useRef(depKey);
  useEffect(() => {
    let live = true;
    if (lastKey.current !== depKey) { lastKey.current = depKey; setData(null); setLoading(true); }
    fn().then((d) => { if (live) { setData(d); setError(null); } })
      .catch((e: Error) => live && setError(e.message)).finally(() => live && setLoading(false));
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [depKey, tick]);
  return { data, error, loading, reload: () => setTick((t) => t + 1) };
}

/** Re-run `reload` every `ms` while `active`. Stops (no timers left behind) once inactive or unmounted. */
export function usePoll(active: boolean, reload: () => void, ms = 1500) {
  const fn = useRef(reload);
  fn.current = reload;
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => fn.current(), ms);
    return () => clearInterval(t);
  }, [active, ms]);
}

export const ACTIVE_STATES = ["QUEUED", "RUNNING"];

export function fmtTime(s: string | null) {
  return s ? new Date(s + (s.endsWith("Z") ? "" : "Z")).toLocaleString() : "—";
}
