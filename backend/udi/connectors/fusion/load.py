"""Fusion load orchestration: spool -> package -> submit -> poll -> capture results, restartable at every step.

A Fusion import is a slow, non-idempotent, external batch job, so correctness depends on never submitting it twice and
never losing spooled data:

  * Chunks are SPOOLED durably (one artifact per chunk, atomic write) in the shared artifact store, so any worker can
    resume a run another worker started. Re-writing a chunk is a no-op (idempotent), reconcile() reports it.
  * Submission happens exactly once, in finalize_write, after every chunk is checkpointed.
  * Progress is persisted in phases (state.json):
        (none) -> intent -> submitted -> completed            fbdi / ess
        (none) -> uploaded -> intent -> submitted -> completed  hdl
    `intent` is written BEFORE the submit call. If the process dies (or the call times out) in that window, nobody knows
    whether Fusion accepted the job. We then refuse to guess: UNCERTAIN_SUBMISSION asks an operator to check Scheduled
    Processes for the named file, unless on_uncertain=resubmit was chosen explicitly. A definitive rejection (4xx)
    reverts the intent: nothing was applied, retrying is safe.
  * `submitted` resumes by POLLING the existing job - a retry never creates a second one.
  * `completed` is final: a retry re-reports the recorded outcome (a failed import needs a new execution, because the
    rejected data is part of this run).
Results (job ids, status, error lines) are saved as artifacts. They can contain business data, so the API gates the
detail behind execution.view_payload; exceptions and notifications carry only counts and ids."""
from __future__ import annotations

import base64
import io
import json
import re
import time
import zipfile
from typing import Any, Callable

from udi.artifacts import ArtifactStore, clean_path, sha256
from udi.connectors.fusion.client import FusionClient, is_definitive_rejection
from udi.connectors.fusion.files import FileProblems, Formatted, build_package
from udi.connectors.http_common import dig
from udi.notifications.safety import redact
from udi.sdk import ConnectorError

DEFAULT_ERROR_PATTERNS = [r"\bERROR\b", r"\bREJECT", r"\bFAILED\b", r"ORA-\d{4,5}"]
MAX_LOG_BYTES = 5_000_000


def _seg(x: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", str(x))


class FusionLoad:
    def __init__(self, *, kind: str, template: dict | None, options: dict, client: FusionClient, store: ArtifactStore, run_id: str,
                 target_id: str, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self.kind, self.t, self.o, self.c, self.store = kind, template, options, client, store
        self.run, self.target, self.sleep, self.clock = run_id, target_id, sleep, clock
        self.base = f"runs/{_seg(run_id)}/{_seg(target_id)}"
        self.spool = f"{self.base}/spool"

    # ------------------------------------------------------------------ spool (called per chunk)
    def chunk_path(self, seq: int) -> str:
        return f"{self.spool}/{int(seq):08d}.json"

    def chunk_exists(self, seq: int) -> bool:
        return self.store.exists(self.chunk_path(seq))

    def write_chunk(self, seq: int, f: Formatted) -> bool:
        """Idempotent: returns False if this chunk was already spooled."""
        if self.chunk_exists(seq):
            return False
        self.store.put(self.chunk_path(seq), json.dumps({"rows": f.rows, "files": f.files, "ignored": sorted(f.ignored_fields)}).encode())
        return True

    def _parts(self) -> list[dict]:
        return [json.loads(self.store.get(a.path)) for a in self.store.list(self.spool)]

    # ------------------------------------------------------------------ persistence
    def _load(self, name: str) -> dict | None:
        p = f"{self.base}/fusion-{name}.json"
        return json.loads(self.store.get(p)) if self.store.exists(p) else None

    def _save(self, name: str, data: dict) -> None:
        self.store.put(f"{self.base}/fusion-{name}.json", json.dumps(data, sort_keys=True, indent=1, default=str).encode())

    # ------------------------------------------------------------------ main entry
    def execute(self) -> dict:
        st = self._load("state") or {}
        phase = st.get("phase")
        if phase == "completed":
            res = self._load("result") or {}
            self._raise_if_failed(res)
            return res
        if phase == "intent" and self.o.get("on_uncertain", "fail") != "resubmit":
            raise ConnectorError(
                f"UNCERTAIN SUBMISSION: a previous attempt was about to submit {st.get('file_name') or 'the job'} to Fusion when it was interrupted, "
                "and it is not known whether Fusion accepted it. Check Scheduled Processes in Fusion for that file/job. If it was NOT submitted, "
                "re-run with on_uncertain=resubmit; if it was, do not resubmit.", "UNCERTAIN_SUBMISSION", False)
        if phase in (None, "intent", "uploaded"):
            skipped = self._submit(st)
            if skipped is not None:
                return skipped
            st = self._load("state") or {}
        return self._complete(st)

    # ------------------------------------------------------------------ submit
    def _submit(self, st: dict) -> dict | None:
        now = self.clock()
        vars_: dict[str, Any] = {}
        if self.kind in ("fbdi", "hdl"):
            parts = self._parts()
            rows = sum(p["rows"] for p in parts)
            if rows == 0:
                if self.o.get("empty", "skip") == "fail":
                    raise ConnectorError("no records were produced for this Fusion load", "NO_DATA", False)
                res = {"kind": self.kind, "outcome": "skipped", "status": "SKIPPED", "reason": "no records to import", "rows": 0,
                       "catalog": self._cat()}
                self._save("result", res)
                self._save("state", {"phase": "completed"})
                return res
            try:
                zip_bytes, stats = build_package(self.t, parts, max_uncompressed=int(self.o.get("max_package_mb", 500)) * 1_000_000)
            except FileProblems as e:
                raise ConnectorError(f"the generated Fusion package failed validation: {e}", "VALIDATION_FAILED", False) from e
            zip_name = f"{_seg(self.o.get('zip_name') or self.t['code'])}_{_seg(self.run)[:8]}_{_seg(self.target)}.zip"
            self.store.put(f"{self.base}/{clean_path(zip_name)}", zip_bytes)  # the exact bytes that will be uploaded
            imp = {**(self.t.get("import") or {}), **{k: v for k, v in self.o.items() if k in ("account", "job_name", "parameter_list", "job_options", "notification_code")}}
            vars_ = {"content_b64": base64.b64encode(zip_bytes).decode(), "file_name": zip_name, "account": imp.get("account"),
                     "job_name": imp.get("job_name"), "parameter_list": imp.get("parameter_list"), "job_options": imp.get("job_options"),
                     "notification_code": imp.get("notification_code", "10"), "content_type": "zip"}
            st = {**st, "file_name": zip_name, "sha256": sha256(zip_bytes), "rows": rows, "files": stats["files"], "zip_bytes": stats["zip_bytes"]}
        else:  # ess
            vars_ = {"job_package": self.o.get("job_package"), "job_def": self.o.get("job_def"), "parameters": self.o.get("parameters", "")}
            if not vars_["job_package"] or not vars_["job_def"]:
                raise ConnectorError("an ess target needs options job_package and job_def", "INVALID_CONFIG", False)
            st = {**st, "file_name": f"{vars_['job_package']},{vars_['job_def']}"}
        if self.kind == "hdl" and not st.get("content_id"):
            # uploading is safe to repeat (unique file name per run), so no intent record is needed for this step
            up = self.c.ok("erp.upload_ucm", self.c.call("erp.upload_ucm", {**vars_, "content_type": "zip"}), "upload to UCM")
            st["content_id"] = dig(self.c.json_of(up, "upload to UCM"), self.c.catalog.action("erp.upload_ucm")["response"]["id_path"])
            if not st["content_id"]:
                raise ConnectorError("UCM upload response did not contain a document id", "BAD_RESPONSE", False)
            st["phase"] = "uploaded"
            self._save("state", st)
        st = {**st, "phase": "intent", "intent_at": now}
        self._save("state", st)  # BEFORE the call: see module docstring
        code = {"fbdi": "erp.import_bulk", "hdl": "hdl.submit", "ess": "ess.submit"}[self.kind]
        if self.kind == "hdl":
            vars_["content_id"] = st["content_id"]
        try:
            r = self.c.ok(code, self.c.call(code, vars_), f"submit {self.kind} job")
        except ConnectorError as e:
            if is_definitive_rejection(e):  # the server refused it: nothing was applied, so the intent can be withdrawn
                self._save("state", {**st, "phase": st.get("content_id") and "uploaded" or None})
                raise
            raise ConnectorError(f"UNCERTAIN SUBMISSION: submitting {st.get('file_name')} failed in a way that does not show whether Fusion accepted it "
                                 f"({e.code}). Check Scheduled Processes before retrying.", "UNCERTAIN_SUBMISSION", False) from e
        body = self.c.json_of(r, f"submit {self.kind} job")
        resp = self.c.catalog.action(code)["response"]
        job_id = dig(body, resp.get("request_id_path") or resp.get("id_path"))
        if job_id in (None, ""):
            raise ConnectorError(f"the submit response did not contain a job id; the job may exist (file {st.get('file_name')}). Check Scheduled Processes.",
                                 "UNCERTAIN_SUBMISSION", False)
        st = {**st, "phase": "submitted", "job_id": str(job_id), "submitted_at": self.clock(), "document_id": dig(body, resp.get("document_id_path", "")) if resp.get("document_id_path") else None}
        self._save("state", st)
        return None

    # ------------------------------------------------------------------ poll + results
    def _status_action(self) -> tuple[str, str]:
        return ("hdl.status", "data_set_id") if self.kind == "hdl" else ("ess.status", "request_id")

    def _classify(self, status: str | None, statuses: dict) -> str:
        s = (status or "").upper()
        for cls in ("ok", "warning", "error"):
            if s in [x.upper() for x in statuses.get(cls, [])]:
                return cls
        return "running"

    def _complete(self, st: dict) -> dict:
        code, var = self._status_action()
        action = self.c.catalog.action(code)
        interval = float(self.o.get("poll_interval_seconds", 10))
        max_interval = float(self.o.get("max_poll_interval_seconds", 60))
        deadline = self.clock() + float(self.o.get("timeout_seconds", 3600))
        polls, fails, status, cls = 0, 0, None, "running"
        while True:
            try:
                r = self.c.ok(code, self.c.call(code, {var: st["job_id"]}), "poll job status")
                status = dig(self.c.json_of(r, "poll job status"), action["response"]["status_path"])
                fails = 0
            except ConnectorError as e:
                if not e.retryable or (fails := fails + 1) > 4:
                    raise
                status = None
            polls += 1
            cls = self._classify(status, action["statuses"])
            if cls != "running":
                break
            if self.clock() >= deadline:
                raise ConnectorError(f"Fusion job {st['job_id']} is still {status or 'unreachable'} after {self.o.get('timeout_seconds', 3600)}s. The job "
                                     "continues in Fusion; retrying resumes polling (it will NOT be submitted again).", "JOB_TIMEOUT", True)
            self.sleep(interval)
            interval = min(interval * 1.5, max_interval)
        lines, artifacts, detail_err = self._details(st)
        warn_like = cls == "warning" or (cls == "ok" and bool(lines))
        policy = self.o.get("warning_policy", "fail")
        outcome = "failed" if (cls == "error" or (warn_like and policy == "fail")) else ("warning" if warn_like else "succeeded")
        res = {"kind": self.kind, "outcome": outcome, "status": status, "job_id": st["job_id"], "document_id": st.get("document_id"),
               "content_id": st.get("content_id"), "file_name": st.get("file_name"), "sha256": st.get("sha256"), "rows": st.get("rows"),
               "files": st.get("files"), "polls": polls, "submitted_at": st.get("submitted_at"), "completed_at": self.clock(),
               "error_count": len(lines), "errors": lines[: int(self.o.get("max_error_lines", 200))], "artifacts": artifacts,
               "details_error": detail_err, "catalog": self._cat(), "warning_policy": policy,
               "reason": None if outcome != "failed" else ("status" if cls == "error" else "warnings")}
        self._save("result", res)
        self._save("state", {**st, "phase": "completed"})
        self._raise_if_failed(res)
        return res

    def _details(self, st: dict) -> tuple[list[str], list[str], str | None]:
        """Fetch the job log/output (or HDL messages). Never lets a details problem mask the job's own outcome."""
        lines: list[str] = []
        artifacts: list[str] = []
        try:
            if self.kind == "hdl":
                a = self.c.catalog.action("hdl.messages")
                r = self.c.ok("hdl.messages", self.c.call("hdl.messages", {"data_set_id": st["job_id"]}), "fetch HDL messages")
                for m in (dig(self.c.json_of(r, "HDL messages"), a["response"].get("items_path", "items")) or []):
                    t = dig(m, a["response"].get("message_path", "MessageText")) if isinstance(m, dict) else str(m)
                    if t:
                        lines.append(redact(str(t), 300))
            else:
                a = self.c.catalog.action("ess.details")
                for ftype in self.o.get("detail_files", ["LOG"]):
                    r = self.c.ok("ess.details", self.c.call("ess.details", {"request_id": st["job_id"], "file_type": ftype}), "fetch job log")
                    b64 = dig(self.c.json_of(r, "job log"), a["response"]["content_path"])
                    if not b64:
                        continue
                    for name, text in self._texts(base64.b64decode(b64)):
                        path = f"{self.base}/ess-{_seg(st['job_id'])}-{_seg(ftype)}-{_seg(name)}.txt"
                        self.store.put(path, text.encode("utf-8", errors="replace")[:MAX_LOG_BYTES])
                        artifacts.append(path)
                        pats = [re.compile(p, re.I) for p in self.o.get("error_patterns", DEFAULT_ERROR_PATTERNS)]
                        lines += [redact(ln, 300) for ln in text.splitlines() if any(p.search(ln) for p in pats)]
            return lines[:1000], artifacts, None
        except ConnectorError as e:
            return lines[:1000], artifacts, redact(str(e), 200)

    @staticmethod
    def _texts(raw: bytes) -> list[tuple[str, str]]:
        if raw[:2] == b"PK":
            try:
                z = zipfile.ZipFile(io.BytesIO(raw))
                return [(i.filename, z.read(i)[:MAX_LOG_BYTES].decode("utf-8", errors="replace")) for i in z.infolist() if not i.is_dir()]
            except zipfile.BadZipFile:
                pass
        return [("log", raw[:MAX_LOG_BYTES].decode("utf-8", errors="replace"))]

    def _raise_if_failed(self, res: dict) -> None:
        if res.get("outcome") != "failed":
            return
        n = res.get("error_count") or 0
        raise ConnectorError(f"Fusion job {res.get('job_id')} ended with status {res.get('status')}"
                             f"{f' and {n} error line(s)' if n else ''}"
                             f"{' (warnings are treated as failures: warning_policy=fail)' if res.get('reason') == 'warnings' else ''}; "
                             "details are in this run's artifacts.", "IMPORT_FAILED", False)

    def _cat(self) -> dict:
        return {"version": self.c.catalog.version, "overrides": self.c.catalog.digest}
