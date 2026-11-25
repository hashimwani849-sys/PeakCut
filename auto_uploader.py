#!/usr/bin/env python3
import time
import json
import os
import urllib.request
import urllib.error
from pathlib import Path

API_BASE = "http://127.0.0.1:8765"
ACCOUNT_ID = "yt_UC0qNRCINvcwcdQVBWNA_txw"
JOB_ID = "20261123-081832-2ee54e6df2"
LOG_FILE = Path("/data/user/0/ai.antigem/files/home/projects/PeakCut/auto_uploader.log")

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
    job_dir = Path(job.get("dir", ""))
    target = job_dir / "clips" / filename
    if target.exists():
        try:
            target.unlink()
            log(f"[CLEANUP] Deleted local rendered clip from phone: {target.name}")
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

def main():
    log("=== PeakCut Auto-Uploader & Auto-Cleanup Watcher Started ===")
    log(f"Monitoring Job: {JOB_ID} -> Account: {ACCOUNT_ID} (ThunderMEOW)")
    log("Auto-Delete Mode: ACTIVE (Clips are purged locally immediately after upload)")
    
    queued_clips = set()
    posted_urls = {}

    while True:
        job = get_json(f"{API_BASE}/api/jobs/{JOB_ID}")
        
        # Check overview for post status and URLs
        overview = get_json(f"{API_BASE}/api/overview")
        if overview and job:
            for p in overview.get("posts", []):
                if p.get("job") == JOB_ID:
                    cid = p.get("clip")
                    queued_clips.add(cid)
                    if p.get("status") == "posted" and cid not in posted_urls:
                        url = p.get("url")
                        posted_urls[cid] = url
                        log(f"[UPLOADED] Clip {cid} is LIVE on YouTube: {url}")
                        # Immediately purge the local video file from phone!
                        delete_local_clip(job, cid)

        # Check job status & newly rendered clips
        if job:
            clips = job.get("clips", [])
            done_clips = [c for c in clips if c.get("status") == "done"]
            
            for c in done_clips:
                cid = c["id"]
                if cid not in queued_clips:
                    log(f"[DETECTED] Clip {cid} rendered ({c.get('file')}). Queuing upload...")
                    res = post_json(f"{API_BASE}/api/posts", {
                        "job": JOB_ID,
                        "clip": cid,
                        "accounts": [ACCOUNT_ID],
                        "now": True
                    })
                    log(f"[QUEUED] Clip {cid} upload triggered: {res}")
                    queued_clips.add(cid)
            
            # Check if all clips are done & posted
            if len(clips) > 0 and len(posted_urls) == len(clips):
                log(f"All {len(clips)} clips rendered and published! Purging remaining source files...")
                # Delete source video when all clips finished
                src_path = Path(job.get("dir", "")) / "source.mp4"
                if src_path.exists():
                    src_path.unlink()
                    log(f"[CLEANUP] Removed {src_path.name} to free phone space.")
                sd_src = Path(f"/sdcard/Download/PeakCut/data/users/u_local/jobs/{JOB_ID}/source.mp4")
                if sd_src.exists():
                    sd_src.unlink()
                break
        
        time.sleep(4)

if __name__ == "__main__":
    main()
