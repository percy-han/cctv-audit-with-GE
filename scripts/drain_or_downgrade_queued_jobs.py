#!/usr/bin/env python3
"""Emergency v1 rollback helper: downgrade `JobState.QUEUED` job records and clear the lease pool.

The v2 image adds `JobState.QUEUED = "queued"` (scheduled stores waiting for a concurrency slot) and the
global lease pool `schedules/active_slots.json`. A v1 image cannot parse `"queued"`, so before rolling the
Cloud Run Service / Job back to a v1 image digest (design §6.2.3, R13-M-09):

  1. Pause the active Tab2 rules (Enabled = PAUSED) so no tick creates new batches.
  2. Run this script against the stack's staging bucket:

       python3 scripts/drain_or_downgrade_queued_jobs.py --staging-bucket <project>-<prefix>-staging
       python3 scripts/drain_or_downgrade_queued_jobs.py --staging-bucket <bucket> --apply

     Without `--apply` it only reports what it would change (dry run).
  3. Roll back the image digest.

Every `jobs/<tenant>/<job_id>.json` whose `"state"` is `"queued"` is rewritten to `"ready"` (pending /
active dispatch tokens cleared) with an `ifGenerationMatch` precondition, so a record a live container
changed meanwhile is skipped and reported instead of being clobbered. `schedules/active_slots.json` is
then reset to an empty pool (also generation-guarded).

Runtime dependencies: `google-auth` + stdlib `urllib` only (no `google.cloud.storage`).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

ACTIVE_SLOTS_KEY = "schedules/active_slots.json"
JOBS_PREFIX = "jobs/"
STORAGE_API = "https://storage.googleapis.com/storage/v1"
UPLOAD_API = "https://storage.googleapis.com/upload/storage/v1"


def default_token_provider() -> str:
    import google.auth
    import google.auth.transport.requests

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
    creds.refresh(google.auth.transport.requests.Request())
    return str(creds.token)


class GcsJsonClient:
    """Minimal GCS JSON API client over `urllib` (list / read with generation / conditional write)."""

    def __init__(self, bucket: str, token_provider: Callable[[], str] = default_token_provider) -> None:
        self.bucket = bucket.replace("gs://", "").strip("/")
        self._token_provider = token_provider
        self._token: Optional[str] = None

    def _auth(self) -> str:
        if self._token is None:
            self._token = self._token_provider()
        return self._token

    def _request(
        self, method: str, url: str, *, body: Optional[bytes] = None, content_type: str = ""
    ) -> Tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("Authorization", f"Bearer {self._auth()}")
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return int(getattr(resp, "status", 200) or 200), resp.read()
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read() or b""

    def list_names(self, prefix: str, *, max_pages: int = 100) -> List[str]:
        names: List[str] = []
        page_token = ""
        bkt = urllib.parse.quote(self.bucket, safe="")
        for _ in range(max_pages):
            url = f"{STORAGE_API}/b/{bkt}/o?prefix={urllib.parse.quote(prefix, safe='')}&maxResults=1000"
            if page_token:
                url += f"&pageToken={urllib.parse.quote(page_token, safe='')}"
            status, raw = self._request("GET", url)
            if status >= 400:
                raise RuntimeError(f"objects.list gs://{self.bucket}/{prefix} failed (HTTP {status})")
            doc = json.loads(raw.decode("utf-8") or "{}")
            names.extend(str(it.get("name") or "") for it in doc.get("items") or [])
            page_token = str(doc.get("nextPageToken") or "")
            if not page_token:
                break
        return names

    def read(self, name: str) -> Tuple[Optional[str], str]:
        """`(text, generation)`; `(None, "0")` when the object does not exist."""
        bkt = urllib.parse.quote(self.bucket, safe="")
        obj = urllib.parse.quote(name, safe="")
        status, raw = self._request("GET", f"{STORAGE_API}/b/{bkt}/o/{obj}")
        if status == 404:
            return None, "0"
        if status >= 400:
            raise RuntimeError(f"GET gs://{self.bucket}/{name} failed (HTTP {status})")
        gen = str(json.loads(raw.decode("utf-8") or "{}").get("generation") or "")
        status, data = self._request("GET", f"{STORAGE_API}/b/{bkt}/o/{obj}?alt=media&generation={gen}")
        if status >= 400:
            raise RuntimeError(f"GET gs://{self.bucket}/{name}#{gen} failed (HTTP {status})")
        return data.decode("utf-8"), gen

    def write_if_generation(
        self, name: str, text: str, generation: str, *, metadata: Optional[Dict[str, str]] = None
    ) -> bool:
        """Multipart upload guarded by `ifGenerationMatch`; False on a 412 precondition failure."""
        bkt = urllib.parse.quote(self.bucket, safe="")
        url = (
            f"{UPLOAD_API}/b/{bkt}/o?uploadType=multipart"
            f"&ifGenerationMatch={urllib.parse.quote(str(generation), safe='')}"
        )
        boundary = f"downgrade_{uuid.uuid4().hex}"
        resource: Dict[str, Any] = {"name": name, "contentType": "application/json"}
        if metadata:
            resource["metadata"] = metadata
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(resource)}\r\n"
            f"--{boundary}\r\nContent-Type: application/json\r\n\r\n"
        ).encode("utf-8") + text.encode("utf-8") + f"\r\n--{boundary}--\r\n".encode("utf-8")
        status, raw = self._request("POST", url, body=body, content_type=f"multipart/related; boundary={boundary}")
        if status == 412:
            return False
        if status >= 400:
            raise RuntimeError(f"Upload gs://{self.bucket}/{name} failed (HTTP {status}): {raw[:200]!r}")
        return True


def downgrade_job_doc(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The v1-compatible copy of a job record, or None when it needs no change."""
    if str(doc.get("state") or "").strip().lower() != "queued":
        return None
    out = dict(doc)
    out["state"] = "ready"
    out["pending_dispatch_token"] = ""
    out["active_dispatch_token"] = ""
    note = "Downgraded from QUEUED to READY for v1 image rollback (scripts/drain_or_downgrade_queued_jobs.py)"
    out["error_message"] = (str(doc.get("error_message") or "") + " | " + note).strip(" |")
    return out


def run(client: GcsJsonClient, *, apply: bool, log: Callable[[str], None] = print) -> Dict[str, Any]:
    report: Dict[str, Any] = {"scanned": 0, "queued": [], "downgraded": [], "conflicts": [], "slots_cleared": False}
    for name in client.list_names(JOBS_PREFIX):
        if not name.endswith(".json"):
            continue
        report["scanned"] += 1
        text, gen = client.read(name)
        if text is None:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            log(f"skip unreadable {name}")
            continue
        new_doc = downgrade_job_doc(doc) if isinstance(doc, dict) else None
        if new_doc is None:
            continue
        report["queued"].append(name)
        if not apply:
            log(f"[dry-run] would downgrade {name} (queued -> ready)")
            continue
        # metadata=None: no v2 summary metadata on the downgraded object, so a later v2 re-upgrade reads the
        # full JSON instead of trusting a partial summary.
        if client.write_if_generation(name, json.dumps(new_doc, indent=2, ensure_ascii=False), gen, metadata=None):
            report["downgraded"].append(name)
            log(f"downgraded {name}")
        else:
            report["conflicts"].append(name)
            log(f"CONFLICT (changed concurrently, re-run the script): {name}")

    text, gen = client.read(ACTIVE_SLOTS_KEY)
    if text is not None:
        try:
            pool = json.loads(text)
        except ValueError:
            pool = {}
        slots = pool.get("slots") if isinstance(pool, dict) else None
        if slots:
            if apply:
                cleared = json.dumps({"slots": {}, "updated_at": 0.0})
                report["slots_cleared"] = client.write_if_generation(ACTIVE_SLOTS_KEY, cleared, gen)
                if not report["slots_cleared"]:
                    report["conflicts"].append(ACTIVE_SLOTS_KEY)
                log(f"{ACTIVE_SLOTS_KEY}: {'cleared' if report['slots_cleared'] else 'CONFLICT, re-run'} ({len(slots)} lease(s))")
            else:
                log(f"[dry-run] would clear {len(slots)} lease(s) in {ACTIVE_SLOTS_KEY}")
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--staging-bucket", required=True, help="Stack staging bucket (gs://<bucket> or <bucket>)")
    parser.add_argument("--apply", action="store_true", help="Write the changes (default: dry run)")
    args = parser.parse_args(argv)
    report = run(GcsJsonClient(args.staging_bucket), apply=args.apply)
    print(
        f"scanned={report['scanned']} queued={len(report['queued'])} downgraded={len(report['downgraded'])} "
        f"conflicts={len(report['conflicts'])} slots_cleared={report['slots_cleared']}"
    )
    return 1 if report["conflicts"] else 0


if __name__ == "__main__":
    sys.exit(main())
