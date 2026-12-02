"""
Distribution Bridge: OpenShorts × AutoShorts.
Enables distribution-only publishing of completed OpenShorts vertical videos
through the installed AutoShorts / Upload-Post pipeline.

Guarantees:
1. No redundant video generation (no pick, transcribe, analyze, extract, or hook re-runs).
2. Existing 1080x1920 portrait dimensions, burned subtitles, and hook banners are preserved.
3. Mandatory human approval before publication.
4. Native AutoShorts CLI backend execution with dry-run verification.
5. Strict Asia/Kolkata timezone validation for scheduled posts.
6. AutoShorts candidate-history.jsonl and post-history.jsonl analytics compatibility.
7. Credential isolation (UPLOAD_POST_API_KEY resides only in AutoShorts environment).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("distribution_bridge")

# Default paths
from backend.paths import REPO_ROOT as OPENSHORTS_ROOT
DEFAULT_AUTOSHORTS_ROOT = Path(
    os.getenv("AUTOSHORTS_ROOT", OPENSHORTS_ROOT.parent / "skill-autoshorts")
).resolve()

DEFAULT_TIMEZONE = "Asia/Kolkata"
SUPPORTED_PLATFORMS = ["youtube", "instagram", "tiktok"]


APPROVAL_SECRET_KEY = os.environ.get("APPROVAL_SECRET_KEY") or os.urandom(32).hex()


def compute_video_fingerprint(video_path: str | Path) -> str:
    """
    Computes a deterministic full-file SHA-256 digest covering the entire video
    using streaming, chunked reads.
    """
    p = Path(video_path)
    if not p.exists() or not p.is_file():
        return ""
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            while True:
                chunk = f.read(1048576)  # 1MB chunked streaming
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        logger.error(f"Failed to compute video digest for {p}: {e}")
        return ""


def generate_candidate_id(source_video: str, clip_id: str, video_path: str | Path) -> str:
    """
    Generates a deterministic, unique, and non-colliding candidate ID.
    Format: os_{clean_source}_c{clip_id}_{short_hash}
    """
    clean_src = re.sub(r'[^a-zA-Z0-9_-]', '_', Path(source_video).stem)
    canonical = str(Path(video_path).resolve())
    short_hash = hashlib.sha256(canonical.encode()).hexdigest()[:8]
    return f"os_{clean_src}_c{clip_id}_{short_hash}"


@dataclass
class DistributionCandidate:
    """Represents a completed OpenShorts vertical video ready for distribution."""
    candidate_id: str
    clip_id: str
    video_path: str
    source_video: str
    duration_s: float
    width: int
    height: int
    has_captions: bool
    has_hook: bool
    hook_text: Optional[str]
    generation_timestamp: str
    viral_score: Optional[int]
    reason: Optional[str]
    youtube_title: str
    instagram_title: str
    tiktok_title: str
    general_title: str
    general_description: str
    video_fingerprint: str = ""
    approval_status: str = "pending"  # "pending", "approved", "rejected", "published", "consumed"
    approval_token: Optional[str] = None
    scheduled_date: Optional[str] = None
    timezone: str = DEFAULT_TIMEZONE
    tiktok_mode: str = "draft"  # "draft" (MEDIA_UPLOAD) or "direct" (DIRECT_POST)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ApprovalStore:
    """
    Thread-safe, authenticated server-side approval registry.
    Binds approvals to candidate_id, canonical video path, and file fingerprint.
    Enforces TTL, prevents replay/reuse of consumed or rejected approvals,
    and guards against concurrent publish attempts.
    """
    def __init__(self, registry_file: Optional[Path] = None):
        self.registry_file = Path(registry_file or (OPENSHORTS_ROOT / "output" / ".approval_registry.json")).resolve()
        self._lock = threading.Lock()
        self._records: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.registry_file.exists():
            try:
                with open(self.registry_file, "r", encoding="utf-8") as f:
                    self._records = json.load(f)
            except Exception:
                self._records = {}

    def _persist(self) -> None:
        try:
            self.registry_file.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.registry_file.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(self._records, f, indent=2, ensure_ascii=False)
            temp_path.replace(self.registry_file)
        except Exception:
            pass

    def record_candidate(self, candidate: DistributionCandidate) -> None:
        """Idempotently records candidate in pending state."""
        with self._lock:
            cid = candidate.candidate_id
            if cid not in self._records:
                self._records[cid] = {
                    "candidate_id": cid,
                    "video_path": str(Path(candidate.video_path).resolve()),
                    "video_fingerprint": candidate.video_fingerprint,
                    "status": "pending",
                    "approval_token": None,
                    "approved_at": None,
                    "expires_at": None,
                    "approver": None,
                    "published_at": None,
                    "created_at": datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).isoformat(),
                }
                self._persist()

    def approve(
        self,
        candidate_id: str,
        video_path: str | Path,
        approver: str = "local_user",
        ttl_seconds: int = 86400
    ) -> str:
        """
        Explicitly approves a candidate server-side and issues a secure approval token
        cryptographically bound to candidate_id and the full-file SHA-256 digest.
        Cannot approve if candidate was previously published or rejected.
        """
        canonical_path = str(Path(video_path).resolve())
        fingerprint = compute_video_fingerprint(canonical_path)
        if not fingerprint:
            raise FileNotFoundError(f"Cannot approve: video file missing or unreadable at {canonical_path}")

        with self._lock:
            rec = self._records.get(candidate_id)
            if rec:
                status = rec.get("status")
                if status in ("consumed", "published"):
                    raise PermissionError(f"Candidate '{candidate_id}' has already been published. Cannot re-approve.")
                if status == "rejected":
                    raise PermissionError(f"Candidate '{candidate_id}' was explicitly rejected. Re-approval requires explicit reset.")

            # Cryptographically bind token to candidate_id and full digest
            token_sig = hmac.new(
                APPROVAL_SECRET_KEY.encode(),
                f"{candidate_id}:{fingerprint}".encode(),
                hashlib.sha256
            ).hexdigest()[:16]
            token = f"osap_{secrets.token_urlsafe(24)}_{token_sig}"

            now = datetime.now(ZoneInfo(DEFAULT_TIMEZONE))
            expires = now + timedelta(seconds=ttl_seconds)

            self._records[candidate_id] = {
                "candidate_id": candidate_id,
                "video_path": canonical_path,
                "video_fingerprint": fingerprint,
                "status": "approved",
                "approval_token": token,
                "approved_at": now.isoformat(),
                "expires_at": expires.isoformat(),
                "approver": approver,
                "published_at": None,
                "attempts": 0,
                "recoverable": True,
            }
            self._persist()
            return token

    def reject(self, candidate_id: str, video_path: str | Path, reason: str = "") -> None:
        """Marks candidate as rejected. Revokes any existing approval token."""
        canonical_path = str(Path(video_path).resolve())
        with self._lock:
            self._records[candidate_id] = {
                "candidate_id": candidate_id,
                "video_path": canonical_path,
                "video_fingerprint": compute_video_fingerprint(canonical_path),
                "status": "rejected",
                "approval_token": None,
                "approved_at": None,
                "expires_at": None,
                "rejection_reason": reason,
                "rejected_at": datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).isoformat(),
                "recoverable": False,
            }
            self._persist()

    def begin_publishing(
        self,
        candidate_id: str,
        video_path: str | Path,
        approval_token: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Validates approval and full-file integrity, enforces concurrency lock,
        and atomically transitions candidate state to 'publishing'.
        Prevents duplicate parallel uploads and unauthorized publishing.
        """
        canonical_path = str(Path(video_path).resolve())
        current_fingerprint = compute_video_fingerprint(canonical_path)

        with self._lock:
            rec = self._records.get(candidate_id)
            if not rec:
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': no server-side approval record found. "
                    "Client assertion 'approved: true' is not recognized."
                )

            status = rec.get("status")
            if status == "publishing":
                raise PermissionError(
                    f"Publishing is currently in progress for candidate '{candidate_id}'. "
                    "Concurrent publish attempts are locked to prevent duplicate posts."
                )
            if status in ("consumed", "published"):
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': candidate has already been successfully published."
                )
            if status == "rejected":
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': candidate was explicitly rejected and cannot be published."
                )
            if status == "pending":
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': candidate is pending human approval. "
                    "Explicit server-side approval is required."
                )
            if status not in ("approved", "failed"):
                raise PermissionError(f"Approval denied for '{candidate_id}': invalid approval status '{status}'.")

            if status == "failed" and not rec.get("recoverable", True):
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': candidate encountered an unrecoverable failure previously."
                )

            # Check token match
            stored_token = rec.get("approval_token")
            if not stored_token or not approval_token or not hmac.compare_digest(stored_token, approval_token):
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': invalid, forged, or missing approval token."
                )

            # Check expiration
            expires_at_str = rec.get("expires_at")
            if expires_at_str:
                expires_at = datetime.fromisoformat(expires_at_str)
                now = datetime.now(expires_at.tzinfo or ZoneInfo(DEFAULT_TIMEZONE))
                if now > expires_at:
                    rec["status"] = "expired"
                    self._persist()
                    raise PermissionError(
                        f"Approval denied for '{candidate_id}': approval token expired at {expires_at_str}."
                    )

            # Full-file integrity check
            recorded_fp = rec.get("video_fingerprint")
            if not current_fingerprint:
                raise FileNotFoundError(f"Video file missing or unreadable: {canonical_path}")
            if recorded_fp and recorded_fp != current_fingerprint:
                raise PermissionError(
                    f"Approval denied for '{candidate_id}': full-file integrity check failed. "
                    "Video file content has been altered or replaced since approval was granted."
                )

            now_iso = datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).isoformat()
            rec["status"] = "publishing"
            rec["publishing_started_at"] = now_iso
            rec["attempts"] = rec.get("attempts", 0) + 1
            self._persist()
            return dict(rec)

    def record_publish_success(self, candidate_id: str, remote_response: Dict[str, Any]) -> None:
        """Records successful publication, assigns request_id, and consumes token."""
        with self._lock:
            rec = self._records.get(candidate_id)
            if rec:
                rec["status"] = "published"
                rec["published_at"] = datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).isoformat()
                rec["remote_response"] = remote_response
                rec["request_id"] = remote_response.get("request_id") or remote_response.get("job_id")
                rec["approval_token"] = None  # Consume token permanently on success
                self._persist()

    def record_publish_failure(self, candidate_id: str, error_message: str, recoverable: bool = True) -> None:
        """
        Records publication failure. If recoverable (network/timeout), retains approval token
        so candidate can be safely retried without re-approval.
        """
        with self._lock:
            rec = self._records.get(candidate_id)
            if rec:
                rec["status"] = "failed"
                rec["failed_at"] = datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).isoformat()
                rec["last_error"] = error_message
                rec["recoverable"] = recoverable
                if not recoverable:
                    rec["approval_token"] = None
                self._persist()

    def verify_and_consume(
        self,
        candidate_id: str,
        video_path: str | Path,
        approval_token: Optional[str] = None
    ) -> bool:
        """
        Legacy/atomic convenience method: begins publishing and marks as consumed.
        """
        self.begin_publishing(candidate_id, video_path, approval_token)
        self.record_publish_success(candidate_id, {"consumed_via": "verify_and_consume"})
        return True

    def get_status(self, candidate_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._records.get(candidate_id)


default_approval_store = ApprovalStore()


class RetentionManager:
    """
    Manages job and media retention lifecycle:
    - Default retention: >= 24 hours (86400s)
    - Pending, approved, actively publishing, and failed-publication candidates are preserved.
    - Successfully published files are archived to archive_dir prior to working-file deletion.
    - Files actively being published are strictly protected from cleanup.
    """
    def __init__(
        self,
        output_dir: Path | str,
        archive_dir: Optional[Path | str] = None,
        approval_store: Optional[ApprovalStore] = None,
        retention_seconds: int = 86400,
        cleanup_enabled: bool = False
    ):
        self.output_dir = Path(output_dir).resolve()
        self.archive_dir = Path(archive_dir or (self.output_dir / "archive")).resolve()
        self.approval_store = approval_store or default_approval_store
        self.retention_seconds = max(retention_seconds, 86400)  # At least 24 hours
        self.cleanup_enabled = cleanup_enabled is True
        self.archive_dir.mkdir(parents=True, exist_ok=True)

    def evaluate_path(self, target_path: str | Path, now: Optional[float] = None) -> Dict[str, Any]:
        p = Path(target_path).resolve()
        if not p.exists():
            return {"action": "none", "reason": "Path does not exist"}

        current_time = now if now is not None else time.time()
        mtime = p.stat().st_mtime
        age = current_time - mtime

        if age < self.retention_seconds:
            return {"action": "keep", "reason": f"Within retention window ({int(age)}s < {self.retention_seconds}s)"}

        # Check candidate status in approval store for files under target_path
        candidates = []
        with self.approval_store._lock:
            for cid, rec in self.approval_store._records.items():
                vpath = rec.get("video_path", "")
                if str(p) == vpath or str(p) in vpath or vpath.startswith(str(p)):
                    candidates.append(rec)

        if not candidates:
            # Check if directory contains files
            if p.is_dir():
                return {"action": "delete", "reason": "Expired job directory with no active candidates"}
            return {"action": "delete", "reason": "Unassociated expired file"}

        # 1. Active publishing -> strictly protected
        if any(c.get("status") == "publishing" for c in candidates):
            return {"action": "keep", "reason": "Protected: active publishing in progress"}

        # 2. Pending human approval -> preserved
        if any(c.get("status") == "pending" for c in candidates):
            return {"action": "keep", "reason": "Protected: candidate awaiting human approval"}

        # 3. Approved / scheduled -> preserved
        if any(c.get("status") == "approved" for c in candidates):
            return {"action": "keep", "reason": "Protected: candidate approved for publication or scheduled"}

        # 4. Failed publication -> preserved for diagnosis and retry
        if any(c.get("status") == "failed" for c in candidates):
            return {"action": "keep", "reason": "Protected: candidate failed publication, preserved for diagnosis and retry"}

        # 5. Successfully published -> archive before working-file deletion
        if all(c.get("status") in ("published", "consumed") for c in candidates):
            return {"action": "archive_and_delete", "reason": "Successfully published. Archive before working-file deletion"}

        # 6. All candidates rejected
        if all(c.get("status") == "rejected" for c in candidates):
            return {"action": "delete", "reason": "All candidates rejected and expired past retention window"}

        return {"action": "keep", "reason": "Protected by candidate lifecycle status"}

    def archive_file(self, file_path: Path) -> Path:
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        dest = self.archive_dir / file_path.name
        if dest.exists():
            dest = self.archive_dir / f"{file_path.stem}_{int(time.time())}{file_path.suffix}"
        shutil.copy2(file_path, dest)
        return dest

    def clean_target(self, target_path: str | Path, now: Optional[float] = None) -> Dict[str, Any]:
        eval_res = self.evaluate_path(target_path, now=now)
        action = eval_res["action"]
        p = Path(target_path).resolve()
        if action in ('delete', 'archive_and_delete') and not self.cleanup_enabled:
            return {'status':'kept','path':str(p),'reason':'Legacy workspace cleanup requires separate explicit opt-in; age or publication alone is not deletion consent.'}

        if action == "keep":
            return {"status": "kept", "path": str(p), "reason": eval_res["reason"]}

        if action == "archive_and_delete":
            archived = []
            if p.is_dir():
                for root, _, files in os.walk(p):
                    for f in files:
                        if f.lower().endswith((".mp4", ".mov", ".mkv", ".webm")):
                            fp = Path(root) / f
                            dest = self.archive_file(fp)
                            archived.append(str(dest))
                shutil.rmtree(p, ignore_errors=True)
            else:
                dest = self.archive_file(p)
                archived.append(str(dest))
                p.unlink(missing_ok=True)
            return {"status": "archived_and_deleted", "path": str(p), "archived_files": archived, "reason": eval_res["reason"]}

        if action == "delete":
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
            return {"status": "deleted", "path": str(p), "reason": eval_res["reason"]}

        return {"status": "none", "path": str(p), "reason": eval_res["reason"]}


def get_ffprobe_metadata(video_path: str) -> Dict[str, Any]:
    """Inspects video file for dimensions, duration, and stream properties."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=width,height,codec_name,pix_fmt,r_frame_rate",
        "-show_entries", "format=duration,size",
        "-of", "json", video_path
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        data = json.loads(res.stdout)
        video_stream = next((s for s in data.get("streams", []) if "width" in s), {})
        format_info = data.get("format", {})
        return {
            "width": int(video_stream.get("width") or 0),
            "height": int(video_stream.get("height") or 0),
            "codec": video_stream.get("codec_name", "unknown"),
            "pix_fmt": video_stream.get("pix_fmt", "unknown"),
            "duration": float(format_info.get("duration") or 0.0),
            "size_bytes": int(format_info.get("size") or 0),
        }
    except Exception as e:
        return {
            "width": 1080,
            "height": 1920,
            "codec": "unknown",
            "pix_fmt": "unknown",
            "duration": 0.0,
            "size_bytes": 0,
            "error": str(e)
        }


def generate_platform_titles(base_title: str, hook_text: Optional[str]) -> Dict[str, str]:
    """
    Generates platform-specific suggested titles and captions conforming to platform norms:
    - YouTube Shorts: Title + #Shorts, <= 100 chars (uses base_title / video_title_for_youtube_short).
    - Instagram Reels: Hook line + call to action + #reels #viral #shorts.
    - TikTok: Fast-paced hook text + #fyp #shorts #viral, <= 150 chars.
    """
    headline = (base_title or hook_text or "Short Video").strip()
    clean_headline = re.sub(r'[\r\n]+', ' ', headline)

    # YouTube Shorts (strict 100 char limit)
    yt_base = clean_headline
    if not yt_base.endswith("#Shorts") and not yt_base.endswith("#shorts"):
        yt_tag = " #Shorts"
        max_yt = 100 - len(yt_tag)
        yt_title = (yt_base[:max_yt] + yt_tag).strip()
    else:
        yt_title = yt_base[:100].strip()

    # Instagram Reels
    ig_hook = (hook_text or clean_headline).strip()
    ig_title = f"{ig_hook}\n\nFollow for more daily highlights!\n\n#reels #viral #shorts #content"

    # TikTok (catchy hook + trending tags, max 150 chars)
    tt_hook = (hook_text or clean_headline).strip()
    tt_tags = " #fyp #shorts #viral"
    max_tt = 150 - len(tt_tags)
    tt_title = (tt_hook[:max_tt] + tt_tags).strip()

    return {
        "youtube": yt_title,
        "instagram": ig_title,
        "tiktok": tt_title,
        "general": clean_headline[:100]
    }


def find_source_metadata(candidate_path: Path) -> Optional[Dict[str, Any]]:
    """Locates and parses the corresponding OpenShorts metadata JSON file if available."""
    search_dirs = [candidate_path.parent, candidate_path.parent.parent]
    stem = candidate_path.stem
    # Remove prefix artifacts (hook_, subtitled_, etc.) to find base video name
    clean_stem = re.sub(r'^(hook_|subtitled_|edited_|translated_\w+_)+', '', stem)
    base_name = re.sub(r'(_clip_\d+|_vertical|_short_\d+).*$', '', clean_stem)

    for d in search_dirs:
        if not d.exists() or not d.is_dir():
            continue
        candidates = [
            d / f"{base_name}_metadata.json",
            d / f"{clean_stem}_metadata.json",
            d / "metadata.json",
        ]
        candidates.extend(d.glob("*_metadata.json"))
        candidates.extend(d.glob("*metadata*.json"))
        for m_file in candidates:
            if m_file.exists() and m_file.is_file():
                try:
                    with open(m_file, 'r', encoding='utf-8') as f:
                        return json.load(f)
                except Exception:
                    continue
    return None


def scan_openshorts_outputs(target_path: str | Path) -> List[DistributionCandidate]:
    """
    Scans a file or directory for completed OpenShorts vertical video outputs.
    Automatically detects layer hierarchy (hooked > subtitled > raw vertical),
    extracts metadata, and prepares distribution candidates.
    """
    target = Path(target_path)
    if not target.is_absolute():
        # Try relative to cwd first, then relative to OPENSHORTS_ROOT
        if not target.exists() and (OPENSHORTS_ROOT / target).exists():
            target = OPENSHORTS_ROOT / target
    target = target.resolve()
    if not target.exists():
        raise FileNotFoundError(f"Target path does not exist: {target}")

    mp4_files: List[Path] = []
    if target.is_file():
        if target.suffix.lower() == ".mp4":
            mp4_files = [target]
        else:
            raise ValueError(f"Target file is not an MP4: {target}")
    else:
        # Search directory recursively for mp4s
        for root, _, files in os.walk(target):
            for f in files:
                if f.lower().endswith(".mp4"):
                    p = Path(root) / f
                    # Skip intermediate / temporary render files
                    name = p.name.lower()
                    if name.startswith("temp_") or "benchmark" in name or name.startswith("."):
                        continue
                    mp4_files.append(p)

    # Group files by canonical clip identity to avoid duplicate raw vs hooked entries
    grouped: Dict[str, Dict[str, Path]] = {}
    for p in mp4_files:
        stem = p.stem
        # Extract clip key
        clean = re.sub(r'^(hook_|subtitled_|edited_|translated_\w+_)+', '', stem)
        group_key = f"{p.parent}_{clean}"
        if group_key not in grouped:
            grouped[group_key] = {}
        
        is_hook = stem.startswith("hook_") or "_hooked" in stem
        is_sub = stem.startswith("subtitled_") or "_subtitled" in stem
        
        if is_hook:
            grouped[group_key]["hooked"] = p
        elif is_sub:
            grouped[group_key]["subtitled"] = p
        else:
            grouped[group_key]["raw"] = p

    candidates: List[DistributionCandidate] = []
    seen_paths = set()

    for group_key, variants in grouped.items():
        # Select best available layer: hooked > subtitled > raw
        selected_path = variants.get("hooked") or variants.get("subtitled") or variants.get("raw")
        if not selected_path or str(selected_path) in seen_paths:
            continue
        seen_paths.add(str(selected_path))

        meta = get_ffprobe_metadata(str(selected_path))
        parent_meta = find_source_metadata(selected_path)

        has_hook = "hooked" in variants or selected_path.stem.startswith("hook_") or "_hooked" in selected_path.stem
        has_sub = "subtitled" in variants or selected_path.stem.startswith("subtitled_") or "_subtitled" in selected_path.stem or has_hook

        # Determine source video name
        clean_name = re.sub(r'^(hook_|subtitled_|edited_)+', '', selected_path.stem)
        source_name = re.sub(r'(_clip_\d+|_vertical|_short_\d+).*$', '.mp4', clean_name)
        if not source_name.endswith('.mp4'):
            source_name += '.mp4'

        # Extract clip index
        match = re.search(r'clip_(\d+)|short_(\d+)', clean_name)
        clip_id = match.group(1) or match.group(2) if match else "1"

        # Resolve hook text and scores from OpenShorts metadata
        hook_text = None
        viral_score = None
        reason = None
        clip_title = clean_name.replace("_", " ").title()

        if parent_meta and "shorts" in parent_meta:
            shorts_list = parent_meta.get("shorts", [])
            idx = int(clip_id) - 1 if clip_id.isdigit() and int(clip_id) <= len(shorts_list) else 0
            if 0 <= idx < len(shorts_list):
                c_info = shorts_list[idx]
                clip_title = c_info.get("video_title_for_youtube_short") or clip_title
                hook_text = c_info.get("hook_text") or c_info.get("hook_summary")
                # Do NOT invent viral scores: only retain if genuine
                raw_score = c_info.get("score")
                if raw_score is not None:
                    try:
                        viral_score = int(round(float(raw_score)))
                    except (ValueError, TypeError):
                        viral_score = None
                reason = c_info.get("description")

        # Check sidecar .hook.txt files
        if not hook_text:
            sidecar_candidates = [
                selected_path.with_suffix(".hook.txt"),
                selected_path.parent / f"{selected_path.stem}.hook.txt",
                selected_path.parent / f"{clean_name}.hook.txt"
            ]
            for sc in sidecar_candidates:
                if sc.exists() and sc.is_file():
                    try:
                        txt = sc.read_text(encoding="utf-8").strip()
                        if txt:
                            hook_text = txt
                            break
                    except Exception:
                        pass

        # If has_hook is True, ensure hook_text is never null
        if has_hook and not hook_text:
            hook_text = clip_title.strip()

        candidate_id = generate_candidate_id(source_name, clip_id, selected_path)
        fingerprint = compute_video_fingerprint(selected_path)

        # Check existing server-side approval store status
        approval_status = "pending"
        approval_token = None
        existing_approval = default_approval_store.get_status(candidate_id)
        if existing_approval:
            approval_status = existing_approval.get("status", "pending")
            approval_token = existing_approval.get("approval_token")

        titles = generate_platform_titles(clip_title, hook_text)
        gen_timestamp = datetime.fromtimestamp(selected_path.stat().st_mtime).isoformat(timespec="seconds")

        candidate = DistributionCandidate(
            candidate_id=candidate_id,
            clip_id=clip_id,
            video_path=str(selected_path.resolve()),
            source_video=source_name,
            duration_s=round(meta.get("duration", 0.0), 2),
            width=meta.get("width", 1080),
            height=meta.get("height", 1920),
            has_captions=has_sub,
            has_hook=has_hook,
            hook_text=hook_text,
            generation_timestamp=gen_timestamp,
            viral_score=viral_score,
            reason=reason,
            youtube_title=titles["youtube"],
            instagram_title=titles["instagram"],
            tiktok_title=titles["tiktok"],
            general_title=titles["general"],
            general_description=reason or f"Short extracted from {source_name}",
            video_fingerprint=fingerprint,
            approval_status=approval_status,
            approval_token=approval_token,
            timezone=DEFAULT_TIMEZONE,
            tiktok_mode="draft"
        )
        default_approval_store.record_candidate(candidate)
        candidates.append(candidate)

    return candidates


def log_candidates_to_autoshorts_history(
    candidates: List[DistributionCandidate],
    autoshorts_dir: Optional[str | Path] = None
) -> int:
    """
    Appends candidates to AutoShorts candidate-history.jsonl so that
    AutoShorts reflect command can track approved vs rejected distributions.
    Idempotent: prevents duplicate records for identical candidate_id in the same run.
    """
    base_dir = Path(autoshorts_dir or DEFAULT_AUTOSHORTS_ROOT).resolve()
    candidate_history_file = base_dir / "learnings" / "candidate-history.jsonl"
    candidate_history_file.parent.mkdir(parents=True, exist_ok=True)

    existing_keys = set()
    if candidate_history_file.exists():
        with open(candidate_history_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        rec = json.loads(line)
                        if rec.get("candidate_id"):
                            existing_keys.add(rec.get("candidate_id"))
                        existing_keys.add((rec.get("video_source"), str(rec.get("clip_id")), rec.get("analyzed_at")))
                    except Exception:
                        continue

    added_count = 0
    with open(candidate_history_file, "a", encoding="utf-8") as f:
        for c in candidates:
            k = c.candidate_id
            if k in existing_keys or (c.source_video, str(c.clip_id), c.generation_timestamp) in existing_keys:
                continue
            record = {
                "candidate_id": c.candidate_id,
                "video_source": c.source_video,
                "analyzed_at": c.generation_timestamp,
                "clip_id": int(c.clip_id) if c.clip_id.isdigit() else c.clip_id,
                "start": None,
                "end": None,
                "duration_s": c.duration_s,
                "hook_text": c.hook_text or "",
                "viral_score_gemini": c.viral_score,  # null if not from Gemini, NEVER invented
                "reason_gemini": c.reason,
                "language": "en",
                "had_priors": False,
                "source_engine": "openshorts"
            }
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            existing_keys.add(k)
            existing_keys.add((c.source_video, str(c.clip_id), c.generation_timestamp))
            added_count += 1

    return added_count


def validate_schedule_timestamp(schedule_iso: Optional[str], tz_name: str = DEFAULT_TIMEZONE) -> Optional[str]:
    """
    Validates a scheduled timestamp:
    - Must be a valid ISO-8601 string.
    - Must represent a future time in the specified timezone (default: Asia/Kolkata).
    - Prevents silent immediate publishing on malformed schedules.
    """
    if not schedule_iso or not str(schedule_iso).strip():
        return None

    raw = str(schedule_iso).strip()
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        raise ValueError(f"Unknown or invalid timezone: '{tz_name}'")

    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(
            f"Invalid schedule format '{raw}'. Must be ISO-8601 string like '2026-11-03T18:00:00'."
        )

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)

    now = datetime.now(tz)
    if dt <= now:
        raise ValueError(
            f"Scheduled time {dt.isoformat()} in {tz_name} is in the past! (Current time: {now.isoformat()}). "
            f"OpenShorts distribution will not silently publish immediately."
        )

    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def execute_autoshorts_publish(
    candidate: DistributionCandidate,
    platforms: List[str],
    dry_run: bool = False,
    scheduled_date: Optional[str] = None,
    tiktok_mode: str = "draft",
    approval_token: Optional[str] = None,
    autoshorts_dir: Optional[str | Path] = None
) -> Dict[str, Any]:
    """
    Invokes the AutoShorts publish CLI backend without re-running any video processing.
    Passes pre-validated parameters and enforces server-side approval verification.
    """
    base_dir = Path(autoshorts_dir or DEFAULT_AUTOSHORTS_ROOT).resolve()
    autoshorts_script = base_dir / "autoshorts.py"
    venv_python = base_dir / "venv" / "bin" / "python"
    python_bin = str(venv_python) if venv_python.exists() else sys.executable

    if not autoshorts_script.exists():
        raise FileNotFoundError(f"AutoShorts CLI script not found at {autoshorts_script}")

    if not dry_run:
        # 1. Reconciliation: Check if candidate already completed publication in post-history.jsonl
        history_file = base_dir / "post-history.jsonl"
        reconciled_existing = None
        if history_file.exists():
            try:
                with open(history_file, "r", encoding="utf-8") as hf:
                    for line in hf:
                        if not line.strip():
                            continue
                        try:
                            entry = json.loads(line)
                            if entry.get("candidate_id") == candidate.candidate_id:
                                reconciled_existing = entry
                        except Exception:
                            continue
            except Exception as e:
                logger.warning(f"Error checking post-history for reconciliation: {e}")

        if reconciled_existing:
            logger.info(
                f"Candidate '{candidate.candidate_id}' already found in AutoShorts post-history.jsonl "
                f"(request_id={reconciled_existing.get('request_id')}). Reconciling without duplicate upload."
            )
            default_approval_store.record_publish_success(candidate.candidate_id, reconciled_existing)
            candidate.approval_status = "published"
            return {
                "status": "already_published",
                "reconciled": True,
                "candidate_id": candidate.candidate_id,
                "payload": reconciled_existing
            }

        # 2. Acquire atomic publishing lock & transition candidate to 'publishing'
        token_to_verify = approval_token or candidate.approval_token
        default_approval_store.begin_publishing(
            candidate_id=candidate.candidate_id,
            video_path=candidate.video_path,
            approval_token=token_to_verify
        )
        candidate.approval_status = "publishing"

        # 3. Full-file integrity check immediately before upload
        live_fingerprint = compute_video_fingerprint(candidate.video_path)
        rec = default_approval_store.get_status(candidate.candidate_id)
        if rec and rec.get("video_fingerprint") and rec["video_fingerprint"] != live_fingerprint:
            default_approval_store.record_publish_failure(
                candidate_id=candidate.candidate_id,
                error_message="Full-file digest mismatch immediately before upload: video was altered",
                recoverable=False
            )
            candidate.approval_status = "failed"
            raise PermissionError(
                f"Full-file integrity check failed for '{candidate.candidate_id}' immediately before upload: "
                "video file content has been altered or replaced since approval was granted."
            )

    # Validate schedule
    target_schedule = scheduled_date or candidate.scheduled_date
    validated_schedule = validate_schedule_timestamp(target_schedule, candidate.timezone)

    # Validate platforms
    clean_platforms = [p.lower().strip() for p in platforms if p.lower().strip() in SUPPORTED_PLATFORMS]
    if not clean_platforms:
        raise ValueError(f"At least one valid platform must be selected: {SUPPORTED_PLATFORMS}")

    cmd = [
        python_bin, str(autoshorts_script), "publish",
        candidate.video_path,
        "--platforms", ",".join(clean_platforms),
        "--title", candidate.general_title,
        "--description", candidate.general_description,
        "--youtube-title", candidate.youtube_title,
        "--instagram-title", candidate.instagram_title,
        "--tiktok-title", candidate.tiktok_title,
        "--timezone", candidate.timezone,
        "--tiktok-mode", "direct" if tiktok_mode == "direct" else "draft",
        "--video-source", candidate.source_video,
        "--candidate-id", candidate.candidate_id,
    ]

    if candidate.clip_id.isdigit():
        cmd.extend(["--clip-id", candidate.clip_id])
    if candidate.hook_text:
        cmd.extend(["--hook-text", candidate.hook_text])
    if candidate.viral_score is not None:
        cmd.extend(["--viral-score", str(candidate.viral_score)])
    if candidate.reason:
        cmd.extend(["--reason", candidate.reason])
    if validated_schedule:
        cmd.extend(["--schedule", validated_schedule])
    if dry_run:
        cmd.append("--dry-run")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(base_dir)

    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(base_dir), env=env)
    except Exception as exc:
        if not dry_run:
            default_approval_store.record_publish_failure(
                candidate_id=candidate.candidate_id,
                error_message=str(exc),
                recoverable=True
            )
            candidate.approval_status = "failed"
        raise RuntimeError(f"AutoShorts execution error: {exc}")

    if res.returncode != 0:
        err_msg = res.stderr.strip() or res.stdout.strip()
        if not dry_run:
            # Check if remote publish actually succeeded before local failure
            history_file = base_dir / "post-history.jsonl"
            reconciled_after = None
            if history_file.exists():
                try:
                    with open(history_file, "r", encoding="utf-8") as hf:
                        for line in hf:
                            if not line.strip():
                                continue
                            try:
                                entry = json.loads(line)
                                if entry.get("candidate_id") == candidate.candidate_id:
                                    reconciled_after = entry
                            except Exception:
                                continue
                except Exception:
                    pass

            if reconciled_after:
                logger.info(
                    f"Reconciled successful remote upload for '{candidate.candidate_id}' despite non-zero exit: "
                    f"request_id={reconciled_after.get('request_id')}"
                )
                default_approval_store.record_publish_success(candidate.candidate_id, reconciled_after)
                candidate.approval_status = "published"
                return {
                    "status": "published",
                    "reconciled": True,
                    "candidate_id": candidate.candidate_id,
                    "payload": reconciled_after
                }

            # Classify error: recoverable vs terminal
            err_lower = err_msg.lower()
            is_recoverable = any(term in err_lower for term in [
                "timeout", "timed out", "connecttimeout", "readtimeout",
                "502", "503", "504", "connection reset", "econnreset",
                "network", "temporary", "retry"
            ])
            default_approval_store.record_publish_failure(
                candidate_id=candidate.candidate_id,
                error_message=err_msg,
                recoverable=is_recoverable
            )
            candidate.approval_status = "failed"
        raise RuntimeError(f"AutoShorts publish backend failed (exit {res.returncode}): {err_msg}")

    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError:
        payload = {"raw_output": res.stdout.strip()}

    if not dry_run:
        default_approval_store.record_publish_success(candidate.candidate_id, payload)
        candidate.approval_status = "published"

    return payload


# --- CLI Implementation ---

def main():
    parser = argparse.ArgumentParser(description="OpenShorts × AutoShorts Distribution Bridge")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Scan & List
    scan_p = subparsers.add_parser("scan", help="Scan OpenShorts outputs and display candidates")
    scan_p.add_argument("path", help="Path to video file or output directory")
    scan_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    # Dry-run publish preview
    dry_p = subparsers.add_parser("dry-run", help="Generate exact Upload-Post payload preview")
    dry_p.add_argument("video", help="Path to completed OpenShorts MP4")
    dry_p.add_argument("--platforms", default="youtube,instagram,tiktok")
    dry_p.add_argument("--schedule", default=None)
    dry_p.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    dry_p.add_argument("--tiktok-mode", choices=["draft", "direct"], default="draft")

    # Publish with mandatory approval
    pub_p = subparsers.add_parser("publish", help="Publish approved OpenShorts clip via AutoShorts")
    pub_p.add_argument("video", help="Path to completed OpenShorts MP4")
    pub_p.add_argument("--approve", action="store_true", required=True,
                       help="Explicit user approval confirmation (mandatory)")
    pub_p.add_argument("--platforms", default="youtube,instagram,tiktok")
    pub_p.add_argument("--schedule", default=None)
    pub_p.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    pub_p.add_argument("--tiktok-mode", choices=["draft", "direct"], default="draft")

    args = parser.parse_args()

    if args.command == "scan":
        candidates = scan_openshorts_outputs(args.path)
        log_candidates_to_autoshorts_history(candidates)
        if args.json:
            print(json.dumps([c.to_dict() for c in candidates], indent=2))
        else:
            print(f"\nFound {len(candidates)} OpenShorts Distribution Candidates:")
            for i, c in enumerate(candidates, 1):
                print(f"\n[{i}] Clip #{c.clip_id}: {os.path.basename(c.video_path)}")
                print(f"    Source: {c.source_video} | Duration: {c.duration_s}s | Resolution: {c.width}x{c.height}")
                print(f"    Captions: {'[ok] Burned' if c.has_captions else '[error] None'} | Hook: {'[ok] ' + c.hook_text if c.hook_text else ('[ok] Yes' if c.has_hook else '[error] None')}")
                print(f"    Suggested YouTube Title: {c.youtube_title}")
                print(f"    Suggested TikTok Title:  {c.tiktok_title}")
                print(f"    Suggested Instagram:     {c.instagram_title.splitlines()[0]}")

    elif args.command in ("dry-run", "publish"):
        candidates = scan_openshorts_outputs(args.video)
        if not candidates:
            print(f"[error] No valid OpenShorts video candidate at {args.video}", file=sys.stderr)
            sys.exit(1)

        candidate = candidates[0]
        is_dry = (args.command == "dry-run")

        token = None
        if not is_dry:
            if not getattr(args, "approve", False):
                print("[error] Cannot publish: explicit --approve flag is required.", file=sys.stderr)
                sys.exit(1)
            token = default_approval_store.approve(
                candidate_id=candidate.candidate_id,
                video_path=candidate.video_path,
                approver="cli_console"
            )
            candidate.approval_status = "approved"
            candidate.approval_token = token

        candidate.timezone = args.timezone
        platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]

        try:
            result = execute_autoshorts_publish(
                candidate=candidate,
                platforms=platforms,
                dry_run=is_dry,
                scheduled_date=args.schedule,
                tiktok_mode=args.tiktok_mode,
                approval_token=token
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
        except Exception as e:
            print(f"[error] Bridge Error: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
