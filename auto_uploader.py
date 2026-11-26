#!/usr/bin/env python3
import time
import json
import os
import urllib.request
import urllib.error
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PEAKCUT_DATA") or (BASE_DIR / "data"))
PORT = os.environ.get("PEAKCUT_PORT") or os.environ.get("PORT") or "8765"
API_BASE = f"http://127.0.0.1:{PORT}"
DEFAULT_ACCOUNT_ID = os.environ.get("PEAKCUT_YT_ACCOUNT", "yt_UC0qNRCINvcwcdQVBWNA_txw")
JOBS_DIR = DATA_DIR / "users" / "u_local" / "jobs"
LOG_FILE = BASE_DIR / "auto_uploader.log"

def log(msg):
    ts = time.strftime("[%Y-%m-%d %H:%M:%S]")
    line = f"{ts} {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def get_json(url):
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None

def post_json(url, data):
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(data).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        try:
            return json.loads(err_body)
        except Exception:
            return {"error": str(e), "body": err_body}
    except Exception as e:
        return {"error": str(e)}

def delete_local_clip(job, cid):
    """Deletes rendered .mp4 file immediately once confirmed uploaded to YouTube."""
    clips = job.get("clips", [])
    c_info = next((c for c in clips if c["id"] == cid), None)
    if not c_info or not c_info.get("file"):
        return
    filename = c_info["file"]
    
    # 1. Delete from internal PeakCut data folder
    job_dir = Path(job.get("dir") or (JOBS_DIR / job["id"]))
    target = job_dir / "clips" / filename
    if target.exists():
        try:
            target.unlink()
            log(f"[CLEANUP] Deleted local rendered clip from phone: {job['id']}/{target.name}")
        except Exception as e:
            log(f"[CLEANUP ERROR] Failed to delete {target}: {e}")

    # 2. Delete from /sdcard/Download if present
    sd_clip = Path(f"/sdcard/Download/PeakCut/data/users/u_local/jobs/{job['id']}/clips/{filename}")
    if sd_clip.exists():
        try:
            sd_clip.unlink()
            log(f"[CLEANUP] Deleted rendered clip from Downloads: {sd_clip.name}")
        except Exception as e:
            pass

def resolve_account_id():
    """Return configured YouTube account ID or first connected YouTube account."""
    if os.environ.get("PEAKCUT_YT_ACCOUNT"):
        return os.environ["PEAKCUT_YT_ACCOUNT"]
    accounts = get_json(f"{API_BASE}/api/accounts") or []
    yt = next((a["id"] for a in accounts if isinstance(a, dict) and a.get("platform") == "youtube"), None)
    return yt or DEFAULT_ACCOUNT_ID

def main():
    log("=== PeakCut Auto-Uploader & Auto-Cleanup Watcher Started ===")
    log(f"Monitoring ALL Jobs -> API: {API_BASE}")
    log("Auto-Delete Mode: ACTIVE (Clips are purged locally immediately after upload)")
    
    queued_clips = set()
    posted_urls = {}
    cleaned_sources = set()

    while True:
        account_id = resolve_account_id()
        jobs = get_json(f"{API_BASE}/api/jobs") or []
        overview = get_json(f"{API_BASE}/api/overview")
        job_map = {j["id"]: j for j in jobs if isinstance(j, dict) and j.get("id")}

        if overview:
            for p in overview.get("posts", []):
                jid = p.get("job")
                cid = p.get("clip")
                if not jid or not cid:
                    continue
                key = (jid, cid)
                queued_clips.add(key)
                if p.get("status") == "posted" and key not in posted_urls:
                    url = p.get("url")
                    posted_urls[key] = url
                    log(f"[UPLOADED] {jid}/{cid} is LIVE on YouTube: {url}")
                    if jid in job_map:
                        delete_local_clip(job_map[jid], cid)

        for jid, job in job_map.items():
            clips = job.get("clips", [])
            done_clips = [c for c in clips if c.get("status") == "done"]

            for c in done_clips:
                cid = c["id"]
                key = (jid, cid)
                if key not in queued_clips and account_id:
                    log(f"[DETECTED] {jid}/{cid} rendered ({c.get('file')}) - '{c.get('title')}'. Queuing upload...")
                    res = post_json(f"{API_BASE}/api/posts", {
                        "job": jid,
                        "clip": cid,
                        "accounts": [account_id],
                        "now": True
                    })
                    log(f"[QUEUED] {jid}/{cid} upload triggered: {res}")
                    queued_clips.add(key)

            if jid not in cleaned_sources and job.get("status") == "done" and len(done_clips) > 0:
                if all((jid, c["id"]) in posted_urls for c in done_clips):
                    log(f"All {len(done_clips)} clips for {jid} rendered and published! Purging source video...")
                    src_path = (JOBS_DIR / jid) / "source.mp4"
                    if src_path.exists():
                        src_path.unlink()
                        log(f"[CLEANUP] Removed {src_path.name} for {jid} to free phone space.")
                    sd_src = Path(f"/sdcard/Download/PeakCut/data/users/u_local/jobs/{jid}/source.mp4")
                    if sd_src.exists():
                        sd_src.unlink()
                    cleaned_sources.add(jid)

        time.sleep(5)

if __name__ == "__main__":
    main()
