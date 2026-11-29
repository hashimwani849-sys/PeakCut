#!/usr/bin/env python3
"""Headless batch runner for GitHub Actions (7 GB RAM, 0% phone RAM).

Hunts a trending gaming VOD segment (Twitch), runs PeakCut + Gemini AI to pick
and render viral vertical Shorts, and uploads them directly to the connected
YouTube account.
"""
from datetime import datetime
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import yt_dlp

from studio import accounts, ai, auth, brain, config, ctx, db, discover, fetch_model, jobs, media, render


IST = ZoneInfo("Asia/Kolkata")
SEEN_FILE = config.DATA_DIR / "cloud_seen.json"
QUEUE_DIR = config.DATA_DIR / "cloud_queue"
SLICE_SEC = int(os.environ.get("CLOUD_SLICE_SEC", "420"))    # 7-minute highlight slice
MAX_CLIPS = int(os.environ.get("CLOUD_MAX_CLIPS", "2"))
MIN_LEN = int(os.environ.get("CLOUD_MIN_LEN", "15"))
MAX_LEN = int(os.environ.get("CLOUD_MAX_LEN", "35"))
MAX_DAILY_UPLOADS = int(os.environ.get("CLOUD_MAX_DAILY_UPLOADS", "4"))
BATCH_UPLOADS = int(os.environ.get("CLOUD_BATCH_UPLOADS", "1"))
TARGET_BUFFER = int(os.environ.get("CLOUD_TARGET_BUFFER", "6"))
RUN_MODE = os.environ.get("CLOUD_MODE", "auto").strip().lower() or "auto"
SEED_ACCOUNT_ID = "yt_UCPaNhoJRDry35NzkPjbPw-g"
SEED_DAY = "2026-11-28"
SEED_COUNT = 2
TOURNAMENT_LOGINS = {"pgl", "esl_csgo", "eslcs", "valorant", "riotgames", "blastpremier"}


def today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def load_seen() -> dict:
    if SEEN_FILE.is_file():
        try:
            d = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("slices", [])
                d.setdefault("uploads_by_day", {})
                return d
        except Exception:  # noqa: BLE001
            pass
    return {"slices": [], "uploads_by_day": {}}


def save_seen(data: dict) -> None:
    data["slices"] = list(dict.fromkeys(data.get("slices", [])))[-300:]
    by_day = data.get("uploads_by_day") or {}
    # Retain only the last 14 days so state stays tiny
    data["uploads_by_day"] = dict(sorted(by_day.items())[-14:])
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def list_queued_clips() -> list[tuple[Path, Path]]:
    """Return sorted (mp4_path, meta_json_path) pairs ready in cloud_queue."""
    if not QUEUE_DIR.is_dir():
        return []
    items = []
    for meta in sorted(QUEUE_DIR.glob("*.json")):
        mp4 = meta.with_suffix(".mp4")
        if mp4.is_file() and mp4.stat().st_size > 10_000:
            items.append((mp4, meta))
        else:
            meta.unlink(missing_ok=True)
    return items


def stage_clip(clip_path: Path, title: str, desc: str, tags: list, streamer: str) -> Path:
    """Move a rendered Short and its upload metadata into the persistent cloud queue."""
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{int(time.time() * 1000)}_{clip_path.stem}"
    dst_mp4 = QUEUE_DIR / f"{stamp}.mp4"
    dst_meta = QUEUE_DIR / f"{stamp}.json"
    shutil.move(str(clip_path), str(dst_mp4))
    dst_meta.write_text(json.dumps({
        "title": title,
        "description": desc,
        "tags": tags,
        "streamer": streamer,
        "staged_ist": datetime.now(IST).isoformat(timespec="seconds"),
    }, indent=2), encoding="utf-8")
    return dst_mp4


def pick_viral_twitch_slice(seen: dict) -> dict | None:
    """Find a top live English gaming streamer and pick an unused 20m VOD slice."""
    seen_set = set(seen.get("slices", []))
    streams = []
    for fn in (lambda: discover.top_live("en", "gaming"), discover.game_live):
        try:
            streams.extend(fn() or [])
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] discover failed: {e}", flush=True)

    # Prefer English solo streamers first, then highest live viewer count
    streams = [s for s in streams if isinstance(s, dict) and (s.get("channels") or {}).get("twitch")]
    streams.sort(
        key=lambda s: (
            s.get("lang") == "en",
            s["channels"]["twitch"].rstrip("/").split("/")[-1].lower() not in TOURNAMENT_LOGINS,
            int(s.get("viewers") or 0),
        ),
        reverse=True,
    )

    tried_logins = set()
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "playlistend": 5, "skip_download": True}

    for s in streams:
        tw_url = s["channels"]["twitch"]
        login = tw_url.rstrip("/").split("/")[-1].lower()
        if not login or login in tried_logins:
            continue
        tried_logins.add(login)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.twitch.tv/{login}/videos?filter=archives", download=False)
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] VOD lookup failed for {login}: {e}", flush=True)
            continue

        for vod in (info or {}).get("entries") or []:
            vid = vod.get("id") or ""
            dur = float(vod.get("duration") or 0)
            vurl = vod.get("url") or (f"https://www.twitch.tv/videos/{vid.lstrip('v')}" if vid else "")
            if not vurl or dur < 300:
                continue
            start = 600.0 if dur > SLICE_SEC + 900 else 0.0
            while start + 300 <= dur:
                end = min(dur, start + SLICE_SEC)
                key = f"{vid}:{int(start)}"
                if key not in seen_set:
                    return {
                        "key": key,
                        "streamer": s.get("name") or login,
                        "viewers": int(s.get("viewers") or 0),
                        "game": s.get("game") or "",
                        "title": vod.get("title") or f"{login} highlights",
                        "vod_url": vurl,
                        "start": start,
                        "end": end,
                    }
                start += SLICE_SEC
    return None


def download_fast_slice(vod_url: str, out_dir: Path, stem: str, start: float, end: float) -> Path:
    """Download a VOD slice quickly via direct HLS m3u8 stream-copy (avoids slow yt-dlp download_ranges)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{stem}.mp4"
    dur = max(60.0, end - start)
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "format": "best[height<=720]/best"}) as ydl:
            info = ydl.extract_info(vod_url, download=False)
            stream_url = info.get("url")
        if stream_url:
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-rw_timeout", "15000000",
                 "-ss", f"{start:.1f}", "-t", f"{dur:.1f}",
                 "-i", stream_url, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(out)],
                check=True,
                timeout=180,
            )
            if out.is_file() and out.stat().st_size > 100_000:
                return out
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] Fast slice copy failed ({e}); falling back to media.download_section", flush=True)
    out.unlink(missing_ok=True)
    return media.download_section(vod_url, out_dir, stem, start, end, height=720)


def publish_from_queue(acc: dict, seen: dict, day: str, limit: int) -> int:
    """Upload up to `limit` staged clips from cloud_queue to YouTube, updating daily counts immediately."""
    if limit <= 0:
        return 0
    uploaded = 0
    for mp4, meta_file in list_queued_clips():
        if uploaded >= limit:
            break
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        title = meta.get("title") or "Gaming Highlight"
        desc = meta.get("description") or "#Shorts"
        tags = meta.get("tags") or []
        print(f"[UPLOAD] Uploading {mp4.name}: '{title}'...", flush=True)
        rid, url = accounts.youtube_upload(acc, mp4, title, desc, tags, "public")
        print(f"[LIVE] {mp4.name} -> {url} (id={rid})", flush=True)
        mp4.unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
        seen["uploads_by_day"][day] = int(seen["uploads_by_day"].get(day, 0)) + 1
        save_seen(seen)
        uploaded += 1
    return uploaded


def render_slice_into_queue(seen: dict) -> int:
    """Pick 1 viral Twitch slice, render vertical Shorts, stage them in cloud_queue, and clean temps."""
    pick = pick_viral_twitch_slice(seen)
    if not pick:
        print("[NONE] No eligible Twitch VOD slice found.", flush=True)
        return 0

    print(f"[PICK] {pick['streamer']} ({pick['viewers']:,} viewers, {pick['game']}) | "
          f"{pick['vod_url']} [{pick['start']:.0f}s - {pick['end']:.0f}s]", flush=True)

    work_dir = config.TMP_DIR / "cloud_slice"
    slice_path = download_fast_slice(
        pick["vod_url"], work_dir, f"slice_{int(time.time())}", pick["start"], pick["end"]
    )
    print(f"[DOWNLOADED] {slice_path.name} ({slice_path.stat().st_size / (1024*1024):.1f} MB)", flush=True)

    opts = {
        "max_clips": MAX_CLIPS,
        "min_len": MIN_LEN,
        "max_len": MAX_LEN,
        "style": "bounce",
        "layout": "blur",
        "quality": 720,
        "captions": True,
    }
    job = jobs.create({"type": "file", "path": str(slice_path), "name": f"{pick['title']} - {pick['streamer']}"}, opts, enqueue=False)
    job["uploader"] = pick["streamer"]
    jobs.save(job)

    print(f"[PROCESS] Running PeakCut pipeline on job {job['id']}...", flush=True)
    jobs._run_job(job)

    done_job = jobs.get(job["id"]) or job
    done_clips = [c for c in done_job.get("clips", []) if c.get("status") == "done" and c.get("file")]
    print(f"[DONE] Job {job['id']} finished: {len(done_clips)} clip(s) ready.", flush=True)

    staged = 0
    for c in done_clips:
        clip_path = Path(done_job["dir"]) / "clips" / c["file"]
        if not clip_path.is_file():
            continue
        title = c.get("title") or c.get("hook") or f"{pick['streamer']} highlight"
        desc = (c.get("description") or "").strip()
        if "#shorts" not in desc.lower():
            desc = (desc + "\n\n#Shorts").strip()
        tags = c.get("hashtags") or []
        dst = stage_clip(clip_path, title, desc, tags, pick["streamer"])
        print(f"[STAGED] {dst.name}: '{title}'", flush=True)
        staged += 1

    seen["slices"].append(pick["key"])
    save_seen(seen)

    slice_path.unlink(missing_ok=True)
    shutil.rmtree(done_job["dir"], ignore_errors=True)
    return staged


def main() -> int:
    db.init()
    render.install_fonts()
    if not transcribe_ready_check():
        print("[ERROR] Speech model unavailable.", flush=True)
        return 1

    user = auth.local_user()
    with ctx.as_user(user.id):
        brain.require_ai()
        yt_accs = [a for a in accounts._all() if a.get("platform") == "youtube"]
        if not yt_accs:
            print("[ERROR] No YouTube account found in accounts.json.", flush=True)
            return 1
        acc = yt_accs[0]
        seen = load_seen()
        day = today_ist()
        if acc.get("id") == SEED_ACCOUNT_ID and SEED_DAY not in seen["uploads_by_day"]:
            seen["uploads_by_day"][SEED_DAY] = SEED_COUNT
            save_seen(seen)

        uploaded_today = int(seen["uploads_by_day"].get(day, 0))
        remaining_today = max(0, MAX_DAILY_UPLOADS - uploaded_today)
        queued_now = len(list_queued_clips())
        print(
            f"[INIT] AI={ai.label()} ({ai.models()[0]}) | YouTube={acc['name']} ({acc['id']}) | "
            f"mode={RUN_MODE} | IST={day} | uploaded_today={uploaded_today}/{MAX_DAILY_UPLOADS} | queued={queued_now}",
            flush=True,
        )

        uploaded = 0
        if RUN_MODE != "prepare_only" and remaining_today > 0:
            uploaded += publish_from_queue(acc, seen, day, min(BATCH_UPLOADS, remaining_today))
            uploaded_today = int(seen["uploads_by_day"].get(day, 0))
            remaining_today = max(0, MAX_DAILY_UPLOADS - uploaded_today)

        # Keep tomorrow's (and any remaining today's) clips rendered ahead of time in cloud_queue
        run_start = time.monotonic()
        if RUN_MODE != "publish_only":
            max_slices = 2 if RUN_MODE == "prepare_only" else 1
            for idx in range(max_slices):
                if len(list_queued_clips()) >= TARGET_BUFFER:
                    break
                if idx > 0 and time.monotonic() - run_start > 22 * 60:
                    print("[BUFFER] Stopping slice loop early to save GitHub cache safely.", flush=True)
                    break
                if render_slice_into_queue(seen) == 0:
                    break

        if RUN_MODE == "auto" and uploaded < BATCH_UPLOADS and remaining_today > 0:
            uploaded += publish_from_queue(acc, seen, day, min(BATCH_UPLOADS - uploaded, remaining_today))

        final_queued = len(list_queued_clips())
        final_today = int(seen["uploads_by_day"].get(day, 0))
        print(
            f"[SUMMARY] Uploaded {uploaded} Short(s) now | {day} total={final_today}/{MAX_DAILY_UPLOADS} | "
            f"staged_ready_for_later={final_queued}",
            flush=True,
        )
        return 0


def transcribe_ready_check() -> bool:
    try:
        fetch_model.ensure()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] fetch_model failed: {e}", flush=True)
        return False


if __name__ == "__main__":
    sys.exit(main())
