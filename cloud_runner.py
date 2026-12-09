#!/usr/bin/env python3
"""Headless batch runner for GitHub Actions (7 GB RAM, 0% phone RAM).

Hunts a trending gaming VOD segment (Twitch), runs PeakCut + Gemini AI to pick
and render viral vertical Shorts, and uploads them directly to the connected
YouTube account.
"""
from datetime import datetime, timedelta
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yt_dlp

from studio import accounts, ai, auth, brain, config, ctx, db, discover, fetch_model, jobs, media, render, transcribe


IST = ZoneInfo("Asia/Kolkata")
SEEN_FILE = config.DATA_DIR / "cloud_seen.json"
QUEUE_DIR = config.DATA_DIR / "cloud_queue"
SLICE_SEC = int(os.environ.get("CLOUD_SLICE_SEC", "420"))    # 7-minute highlight slice
MAX_CLIPS = int(os.environ.get("CLOUD_MAX_CLIPS", "2"))
MIN_LEN = int(os.environ.get("CLOUD_MIN_LEN", "12"))
MAX_LEN = int(os.environ.get("CLOUD_MAX_LEN", "18"))
MAX_DAILY_UPLOADS = int(os.environ.get("CLOUD_MAX_DAILY_UPLOADS", "1"))
BATCH_UPLOADS = int(os.environ.get("CLOUD_BATCH_UPLOADS", "1"))
MIN_UPLOAD_GAP_SEC = int(os.environ.get("CLOUD_MIN_UPLOAD_GAP_SEC", "28800"))
TARGET_BUFFER = int(os.environ.get("CLOUD_TARGET_BUFFER", "6"))
RUN_MODE = os.environ.get("CLOUD_MODE", "auto").strip().lower() or "auto"
TARGET_DAY = os.environ.get("CLOUD_TARGET_DAY", "").strip()
HERO_CREATORS = (
    "ironmouse", "cdawgva", "vedal987", "emiru", "extraemily",
    "shylily", "filian", "pokimane", "valkyrae", "mizkif",
    "caseoh_", "kaicenat", "jynxzi", "ishowspeed", "xqc", "fanum", "ohnepixel",
)
VTUBER_REACTION_CREATORS = {
    "ironmouse", "cdawgva", "vedal987", "emiru", "extraemily",
    "shylily", "filian", "pokimane", "valkyrae", "mizkif",
}
KICK_HERO_CREATORS = ("xqc", "adinross", "n3on", "nickmercs", "westcol")
YT_HERO_HANDLES = ("@IShowSpeed", "@KaiCenatLive", "@ironmouse", "@caseoh_", "@Jynxzi", "@MrBeastGaming")
BAD_CLIP_WORDS = {"nude", "nsfw", "onlyfans", "porn", "sex", "bikini", "boob", "ass"}
SEED_ACCOUNT_ID = "yt_UCPaNhoJRDry35NzkPjbPw-g"
SEED_DAY = "2026-11-28"
SEED_COUNT = 2
TOURNAMENT_LOGINS = {"pgl", "esl_csgo", "eslcs", "valorant", "riotgames", "blastpremier"}
HIGH_CTR_GAMES = {
    "grand theft auto vi", "grand theft auto v", "escape from tarkov", "arc raiders",
    "valorant", "counter-strike", "apex legends", "halo infinite", "call of duty",
    "fortnite", "marvel rivals", "minecraft", "rainbow six siege", "roblox",
    "elden ring", "lethal company", "among us", "content warning",
}
HERO_EXTRA_CATEGORIES = HIGH_CTR_GAMES | {"just chatting", "irl", "special events", "music", "art"}
NON_GAMING_CATEGORIES = {
    "", "just chatting", "irl", "music", "art", "talk shows & podcasts",
    "asmr", "special events", "sports", "dj",
}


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


ENGAGEMENT_CTA = "👍 Like this video, 💬 drop a COMMENT below, and 🔔 SUBSCRIBE to NoMercyClips for daily viral gaming moments!"
_VAGUE_TITLE = {
    "amazing", "incredible", "insane", "crazy", "huge", "massive", "ultimate",
    "epic", "chaotic", "unbelievable", "mindblowing", "revolutionary", "perfect",
}
_PKG_STOP = {
    "the", "a", "an", "of", "for", "to", "in", "on", "and", "or",
    "is", "are", "with", "your", "you", "my", "i", "this", "that", "it",
}
_DANGLING_TAIL = _PKG_STOP | {"from", "into", "about", "over", "under", "by", "at", "as", "with", "when", "while", "after", "before"}
_THUMB_FALLBACKS = ("HE PANICS", "NO WAY", "WATCH THIS", "GONE WRONG")


def lint_package(title: str, thumb_text: str = "", max_chars: int = 44) -> tuple[str, str]:
    """Enforce yt-package rules: mobile-safe length, <=2 caps words, and <=3 non-duplicate thumb words."""
    import re
    clean_words = []
    caps_kept = 0
    for w in str(title or "").split():
        bare = re.sub(r"[^a-z0-9]", "", w.lower())
        if bare in _VAGUE_TITLE and len(str(title).split()) > 3:
            continue
        if len(w) > 2 and w.isupper() and w not in ("GTA", "FPS", "RPG", "IRL", "2026"):
            caps_kept += 1
            if caps_kept > 2:
                w = w.capitalize()
        clean_words.append(w)
    out_t = " ".join(clean_words).strip() or str(title or "Gaming Highlight").strip()
    if len(out_t) > max_chars:
        cut = out_t[:max_chars].rsplit(" ", 1)[0].rstrip(",:- ")
        if len(cut) >= 18:
            out_t = cut
    words_out = out_t.split()
    while len(words_out) > 2 and re.sub(r"[^a-z0-9]", "", words_out[-1].lower()) in _DANGLING_TAIL:
        words_out.pop()
    out_t = " ".join(words_out).rstrip(",:- ") or out_t

    t_words = set(re.findall(r"[a-z0-9']+", out_t.lower())) - _PKG_STOP
    thumb_words = [w for w in str(thumb_text or "").upper().split()[:3]]
    if not thumb_words or any(re.sub(r"[^a-z0-9']", "", w.lower()) in t_words for w in thumb_words):
        picked = next(
            (fb for fb in _THUMB_FALLBACKS if not (set(fb.lower().split()) & t_words)),
            "WATCH THIS",
        )
        thumb_words = picked.split()
    return out_t, " ".join(thumb_words[:3])


def enrich_upload_meta(title: str, desc: str, tags: list, streamer: str = "", game: str = "", is_short: bool = True) -> tuple[str, list]:
    """Ensure every upload starts with search keywords (yt-seo), has CTA, and clean hashtags/tags."""
    out_desc = (desc or "").strip()
    lead = " ".join(x for x in (streamer, game) if x).strip()
    first_line = out_desc.splitlines()[0].lower() if out_desc else ""
    if lead and (streamer.lower() not in first_line or (game and game.lower() not in first_line)):
        out_desc = f"{lead} — {title}\n\n{out_desc}".strip()
    if "subscribe" not in out_desc.lower():
        out_desc = (out_desc + "\n\n" + ENGAGEMENT_CTA).strip()
    text = f"{title} {game}".lower()
    hashtags = []
    if "gta" in text:
        hashtags.extend(["#GTA6", "#GTA6Gameplay"])
    elif "valorant" in text:
        hashtags.extend(["#VALORANT", "#ValorantClips"])
    elif game:
        clean_g = "".join(ch for ch in game if ch.isalnum())
        if clean_g:
            hashtags.append(f"#{clean_g}")
    hashtags.extend(["#Gaming", "#GamingHighlights", "#ViralGaming", "#NoMercyClips"])
    if is_short:
        hashtags.append("#Shorts")
    added = [h for h in hashtags if h.lower() not in out_desc.lower()]
    if added:
        out_desc = (out_desc + "\n\n" + " ".join(added)).strip()

    base_tags = [str(t) for t in (tags or []) if t]
    extra_tags = [t for t in (streamer, game, "NoMercyClips", "gaming", "gaming highlights", "viral gaming") if t]
    if "gta" in text:
        extra_tags.extend(["gta 6", "gta 6 gameplay"])
    merged_tags = list(dict.fromkeys(base_tags + extra_tags))[:15]
    return out_desc[:4900], merged_tags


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


def stage_clip(clip_path: Path, title: str, desc: str, tags: list, streamer: str, extra: dict | None = None) -> Path:
    """Move a rendered Short and its upload metadata into the persistent cloud queue."""
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{int(time.time() * 1000)}_{clip_path.stem}"
    dst_mp4 = QUEUE_DIR / f"{stamp}.mp4"
    dst_meta = QUEUE_DIR / f"{stamp}.json"
    shutil.move(str(clip_path), str(dst_mp4))
    payload = {
        "title": title,
        "description": desc,
        "tags": tags,
        "streamer": streamer,
        "staged_ist": datetime.now(IST).isoformat(timespec="seconds"),
    }
    if extra:
        payload.update(extra)
    dst_meta.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return dst_mp4


def pick_viral_twitch_slice(seen: dict, slice_sec: int = SLICE_SEC, min_span: float = 300.0, key_prefix: str = "") -> dict | None:
    """Find a top live English gaming streamer and pick an unused VOD slice."""
    seen_set = set(seen.get("slices", []))
    streams = []
    for fn in (lambda: discover.top_live("en", "gaming"), discover.game_live):
        try:
            streams.extend(fn() or [])
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] discover failed: {e}", flush=True)

    # Rotate games & streamers so we post ALL viral gaming hits alongside GTA 6 (not only GTA 6!)
    last_game = str(seen.get("last_game") or "").strip().lower()
    last_streamer = str(seen.get("last_streamer") or "").strip().lower()
    streams = [
        s for s in streams
        if isinstance(s, dict)
        and (s.get("channels") or {}).get("twitch")
        and (s.get("game") or "").strip().lower() not in NON_GAMING_CATEGORIES
    ]
    streams.sort(
        key=lambda s: (
            s.get("lang") == "en",
            s["channels"]["twitch"].rstrip("/").split("/")[-1].lower() not in TOURNAMENT_LOGINS,
            (s.get("game") or "").strip().lower() in HIGH_CTR_GAMES,
            bool(last_game and (s.get("game") or "").strip().lower() != last_game),
            bool(last_streamer and (s.get("name") or "").strip().lower() != last_streamer),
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
            if not vurl or dur < min_span:
                continue
            start = 600.0 if dur > slice_sec + 900 else 0.0
            has_unseen = False
            s_chk = start
            while s_chk + min_span <= dur:
                if f"{key_prefix}{vid}:{int(s_chk)}" not in seen_set:
                    has_unseen = True
                    break
                s_chk += slice_sec
            if not has_unseen:
                continue
            try:
                with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "format": "best[height<=720]/best", "skip_download": True}) as chk_ydl:
                    vinfo = chk_ydl.extract_info(vurl, download=False)
                    if not (vinfo or {}).get("url"):
                        continue
            except Exception as e:  # noqa: BLE001
                print(f"[SKIP-VOD] {login} {vurl} unavailable: {e}", flush=True)
                continue
            while start + min_span <= dur:
                end = min(dur, start + slice_sec)
                key = f"{key_prefix}{vid}:{int(start)}"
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
                start += slice_sec
    return None


def download_fast_slice(vod_url: str, out_dir: Path, stem: str, start: float, end: float, timeout_sec: int = 180) -> Path:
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
                timeout=timeout_sec,
            )
            if out.is_file() and out.stat().st_size > 100_000:
                return out
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] Fast slice copy failed ({e}); falling back to media.download_section", flush=True)
    out.unlink(missing_ok=True)
    return media.download_section(vod_url, out_dir, stem, start, end, height=720)


def upload_cooldown_left(seen: dict) -> int:
    """Seconds left before next YouTube upload is allowed (prevents back-to-back burst throttling)."""
    last = float(seen.get("last_upload_ts") or 0.0)
    if last <= 0 or MIN_UPLOAD_GAP_SEC <= 0:
        return 0
    return max(0, int(last + MIN_UPLOAD_GAP_SEC - time.time()))


def publish_from_queue(acc: dict, seen: dict, day: str, limit: int) -> int:
    """Upload up to `limit` staged clips from cloud_queue to YouTube, honoring cooldown and updating state."""
    if limit <= 0:
        return 0
    wait_sec = upload_cooldown_left(seen)
    if wait_sec > 0:
        print(f"[COOLDOWN] Skipping Short upload ({wait_sec // 60}m remaining in 3.5h spacing window).", flush=True)
        return 0
    queued = list_queued_clips()
    # Skip clips scheduled for a future IST date, and prioritize Hero + ohnePixel/GTA first
    eligible = []
    for pair in queued:
        meta = json.loads(pair[1].read_text(encoding="utf-8"))
        after_day = str(meta.get("publish_after_ist") or "").strip()
        if after_day and after_day > day:
            continue
        eligible.append((pair, meta))

    last_pub_game = str(seen.get("last_published_game") or "grand theft auto vi").strip().lower()
    last_pub_streamer = str(seen.get("last_published_streamer") or "ohnepixel").strip().lower()

    def _rank_item(item):
        pair, meta = item
        game_l = str(meta.get("game") or ("gta 6" if "gta" in str(meta.get("title", "")).lower() else "")).strip().lower()
        strm_l = str(meta.get("streamer") or "").strip().lower()
        diff_game = bool(game_l and game_l != last_pub_game)
        diff_strm = bool(strm_l and strm_l != last_pub_streamer)
        return (int(meta.get("priority", 0)), diff_game, diff_strm, pair[0].name)
    eligible.sort(key=_rank_item, reverse=True)

    uploaded = 0
    for (mp4, meta_file), meta in eligible:
        if uploaded >= limit or upload_cooldown_left(seen) > 0:
            break
        title = (meta.get("title") or "Gaming Highlight").strip()
        streamer = (meta.get("streamer") or "").strip()
        game = (meta.get("game") or "").strip()
        if not game and "gta" in title.lower():
            game = "Grand Theft Auto VI"
        elif not game and "valorant" in title.lower():
            game = "VALORANT"
        elif not game and "fortnite" in title.lower():
            game = "Fortnite"
        if streamer and streamer.lower() not in title.lower() and len(f"{streamer}: {title}") <= 44:
            title = f"{streamer}: {title}"
        title, _ = lint_package(title, max_chars=44)
        desc, tags = enrich_upload_meta(
            title,
            meta.get("description") or "",
            meta.get("tags") or [],
            streamer=streamer,
            game=game,
            is_short=True,
        )
        print(f"[UPLOAD] Uploading {mp4.name}: '{title}'...", flush=True)
        rid, url = accounts.youtube_upload(acc, mp4, title, desc, tags, "public")
        print(f"[LIVE] {mp4.name} -> {url} (id={rid})", flush=True)
        mp4.unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
        by_day = seen.setdefault("uploads_by_day", {})
        by_day[day] = int(by_day.get(day, 0)) + 1
        seen["last_upload_ts"] = time.time()
        if game:
            seen["last_published_game"] = game
        if streamer:
            seen["last_published_streamer"] = streamer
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
        "style": "hype",
        "layout": "gameplay",
        "quality": 1080,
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
        dst = stage_clip(clip_path, title, desc, tags, pick["streamer"], extra={"game": pick["game"], "priority": 60})
        print(f"[STAGED] {dst.name}: '{title}'", flush=True)
        staged += 1

    seen["slices"].append(pick["key"])
    seen["last_game"] = pick["game"]
    seen["last_streamer"] = pick["streamer"]
    save_seen(seen)

    slice_path.unlink(missing_ok=True)
    shutil.rmtree(done_job["dir"], ignore_errors=True)
    return staged


def _transcript_bins(words: list, step: float = 15.0) -> str:
    """Group word timestamps into compact timecoded lines for long-form AI packaging."""
    lines, cur_t, cur_w = [], -1.0, []
    for w in words:
        t = float(w.get("s", 0))
        if cur_t < 0 or t - cur_t >= step:
            if cur_w:
                lines.append(f"[{int(cur_t)}s] {' '.join(cur_w)}")
            cur_t, cur_w = t, [str(w.get("w", "")).strip()]
        else:
            cur_w.append(str(w.get("w", "")).strip())
    if cur_w:
        lines.append(f"[{int(cur_t)}s] {' '.join(cur_w)}")
    return "\n".join(lines[:120])


def enhance_thumbnail(thumb_jpg: Path, text: str) -> None:
    """Boost visual pop and burn a bold 2-3 word YouTube CTR hook onto the 1280x720 thumbnail."""
    hook = " ".join(str(text or "").strip().upper().split()[:4])
    if not hook or not thumb_jpg.is_file():
        return
    try:
        from PIL import Image, ImageDraw, ImageEnhance, ImageFont
        im = Image.open(thumb_jpg).convert("RGBA")
        rgb = ImageEnhance.Color(im.convert("RGB")).enhance(1.18)
        rgb = ImageEnhance.Contrast(rgb).enhance(1.12)
        im = rgb.convert("RGBA")
        # Subtle bottom gradient scrim so bold yellow text pops over bright gameplay
        overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        for y in range(440, 720):
            alpha = int(175 * ((y - 440) / 280))
            odraw.line([(0, y), (1280, y)], fill=(0, 0, 0, alpha))
        im = Image.alpha_composite(im, overlay)
        font_path = Path(__file__).resolve().parent / "studio" / "fonts" / "Anton-Regular.ttf"
        font = ImageFont.truetype(str(font_path), 124) if font_path.is_file() else ImageFont.load_default()
        draw = ImageDraw.Draw(im)
        bbox = draw.textbbox((0, 0), hook, font=font, stroke_width=10)
        tw = bbox[2] - bbox[0]
        x = max(48, (1280 - tw) // 2)
        y = 530
        draw.text((x, y), hook, font=font, fill=(255, 232, 0, 255), stroke_width=10, stroke_fill=(0, 0, 0, 255))
        im.convert("RGB").save(thumb_jpg, format="JPEG", quality=92)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] Thumbnail text overlay skipped: {e}", flush=True)


def _fmt_ts(sec: float) -> str:
    m, s = divmod(int(max(0.0, sec)), 60)
    return f"{m}:{s:02d}"


def publish_long_video(acc: dict, seen: dict) -> int:
    """Download an 19m viral gaming segment, compile top 4-6 action moments into an 8-14m high-retention 16:9 video."""
    pick = pick_viral_twitch_slice(seen, slice_sec=1140, min_span=720, key_prefix="long:")
    if not pick:
        print("[NONE] No 12-19m Twitch VOD slice found.", flush=True)
        return 1

    print(f"[PICK-LONG] {pick['streamer']} ({pick['viewers']:,} viewers, {pick['game']}) | "
          f"{pick['vod_url']} [{pick['start']:.0f}s - {pick['end']:.0f}s]", flush=True)

    work_dir = config.TMP_DIR / "cloud_long"
    work_dir.mkdir(parents=True, exist_ok=True)
    slice_path = download_fast_slice(
        pick["vod_url"], work_dir, f"long_{int(time.time())}", pick["start"], pick["end"], timeout_sec=480
    )
    dur = float(media.probe(slice_path)["duration"] or 0)
    print(f"[DOWNLOADED-LONG] {slice_path.name} ({slice_path.stat().st_size / (1024*1024):.1f} MB, {dur:.0f}s)", flush=True)

    wav = work_dir / "long.wav"
    media.extract_audio(slice_path, wav)
    audio = media.load_audio(wav)
    wav.unlink(missing_ok=True)
    words = transcribe.transcribe(audio)
    transcript = _transcript_bins(words)

    schema = {
        "type": "object",
        "properties": {
            "moments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "start_sec": {"type": "number"},
                        "end_sec": {"type": "number"},
                        "label": {"type": "string"},
                    },
                    "required": ["start_sec", "end_sec", "label"],
                },
            },
            "thumb_sec": {"type": "number"},
            "thumb_text": {"type": "string"},
            "title": {"type": "string"},
            "description": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["moments", "thumb_sec", "thumb_text", "title", "description", "tags"],
    }
    prompt = (
        f"You are editing a high-retention 8.5 to 14 minute YouTube gaming compilation from {pick['streamer']} playing {pick['game']}.\n"
        f"Stream title: {pick['title']}\nTotal raw duration: {dur:.0f}s.\n"
        "Select 4 to 6 non-overlapping peak action/funny segments (each 75s to 210s, ordered to hook viewers in the first 10s, "
        "total combined runtime strictly 510s to 840s) with short chapter labels.\n"
        "Also pick thumb_sec (best visual moment inside one of those segments), thumb_text (MAX 3 punchy CAPS words like 'HE PANICS' "
        "or 'NO WAY' using DIFFERENT words from title), a clickable mobile-safe YouTube title (STRICTLY <= 40 chars naming streamer & game, "
        "avoid vague words like crazy/insane/chaotic), search-friendly description, and 12 tags.\n\n"
        "Transcript:\n" + transcript
    )
    try:
        ans, _, _ = ai.call(ai.models()[0], prompt, schema, timeout=60)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] Gemini long packaging failed ({e}); using fallback metadata.", flush=True)
        ans = {}

    segments = []
    for m in ans.get("moments") or []:
        ms = max(0.0, float(m.get("start_sec") or 0.0))
        me = min(dur, float(m.get("end_sec") or 0.0))
        if me - ms >= 45.0:
            segments.append((ms, me, str(m.get("label") or "Highlight").strip()[:60]))
    total_seg = sum(me - ms for ms, me, _ in segments)
    if len(segments) < 2 or total_seg < 480.0 or total_seg > 960.0:
        span = min(dur, 660.0) if dur >= 500.0 else dur
        segments = [(0.0, span, "Best Moments")]
        total_seg = span

    t_sec = min(max(segments[0][0] + 5.0, float(ans.get("thumb_sec") or (segments[0][0] + 20.0))), max(1.0, dur - 2.0))
    raw_title = (ans.get("title") or f"{pick['streamer']} {pick['game']} Highlights")
    title, thumb_hook = lint_package(raw_title, ans.get("thumb_text") or "WATCH THIS", max_chars=42)
    tags = [str(t) for t in (ans.get("tags") or [pick["streamer"], pick["game"], "gaming highlights"])][:15]

    out_mp4 = work_dir / f"publish_{int(time.time())}.mp4"
    thumb_jpg = work_dir / "thumb.jpg"
    part_files = []
    chapters = []
    cursor = 0.0
    if len(segments) == 1:
        s0, e0, lbl0 = segments[0]
        chapters.append(f"0:00 {lbl0}")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{s0:.2f}", "-t", f"{max(60.0, e0 - s0):.2f}",
             "-i", str(slice_path), "-c", "copy", "-movflags", "+faststart", str(out_mp4)],
            check=True,
            timeout=180,
        )
    else:
        for idx, (ms, me, lbl) in enumerate(segments):
            part = work_dir / f"part_{idx}.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", f"{ms:.2f}", "-t", f"{me - ms:.2f}",
                 "-i", str(slice_path), "-c", "copy", str(part)],
                check=True,
                timeout=120,
            )
            part_files.append(part)
            chapters.append(f"{_fmt_ts(cursor)} {lbl}")
            cursor += me - ms
        concat_txt = work_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p}'" for p in part_files), encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
             "-c", "copy", "-movflags", "+faststart", str(out_mp4)],
            check=True,
            timeout=180,
        )
        concat_txt.unlink(missing_ok=True)
        for p in part_files:
            p.unlink(missing_ok=True)

    base_desc = (ans.get("description") or f"{pick['streamer']} playing {pick['game']}.").strip()
    desc = f"{base_desc}\n\nChapters:\n" + "\n".join(chapters)
    desc, tags = enrich_upload_meta(title, desc, tags, streamer=pick["streamer"], game=pick["game"], is_short=False)

    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{t_sec:.2f}", "-i", str(slice_path),
         "-frames:v", "1", "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720",
         "-q:v", "2", str(thumb_jpg)],
        check=True,
        timeout=60,
    )
    enhance_thumbnail(thumb_jpg, thumb_hook)

    print(f"[UPLOAD-LONG] Uploading ({total_seg/60:.1f} min, {len(segments)} parts): '{title}'...", flush=True)
    rid, _ = accounts.youtube_upload(acc, out_mp4, title, desc[:4900], tags, "public")
    watch_url = f"https://www.youtube.com/watch?v={rid}"
    print(f"[LIVE-LONG] -> {watch_url} (id={rid})", flush=True)

    try:
        tok = accounts._yt_token(acc)
        r = httpx.post(
            "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
            params={"videoId": rid},
            content=thumb_jpg.read_bytes(),
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "image/jpeg"},
            timeout=60,
        )
        print(f"[THUMB] status={r.status_code}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] Custom thumbnail skipped: {e}", flush=True)

    seen["slices"].append(pick["key"])
    seen["last_game"] = pick["game"]
    seen["last_streamer"] = pick["streamer"]
    seen["last_published_game"] = pick["game"]
    seen["last_published_streamer"] = pick["streamer"]
    seen["last_upload_ts"] = time.time()
    save_seen(seen)
    for p in (slice_path, out_mp4, thumb_jpg):
        p.unlink(missing_ok=True)
    return 0


def _clip_ok(cid: str, title: str, dur: float, views: int, min_views: int, seen_set: set[str], key: str) -> bool:
    """Common filter for hero viral clips across YouTube, Twitch, and Kick."""
    if not cid or key in seen_set or not (14.0 <= dur <= 55.0) or views < min_views:
        return False
    t_low = title.lower()
    return not any(bw in t_low for bw in BAD_CLIP_WORDS)


def _fetch_twitch_hero_clips(seen_set: set[str], last_streamer: str) -> list[dict]:
    """Fetch 50K-2.7M+ view viral Twitch clips across ALL_TIME and LAST_MONTH."""
    q = """query($login: String!, $period: ClipsPeriod!) {
      user(login: $login) {
        displayName
        clips(first: 20, criteria: { period: $period }) {
          edges { node { id title viewCount durationSeconds url game { name } } }
        }
      }
    }"""
    out = []
    for period, min_views in (("ALL_TIME", 200_000), ("LAST_MONTH", 50_000)):
        for login in HERO_CREATORS:
            try:
                r = httpx.post(
                    "https://gql.twitch.tv/gql",
                    headers={"Client-Id": "kimne78kx3ncx6brgo4mv6wki5h1ko"},
                    json={"query": q, "variables": {"login": login, "period": period}},
                    timeout=15,
                ).json()
                u = (r.get("data") or {}).get("user") or {}
                sname = u.get("displayName") or login
                for e in ((u.get("clips") or {}).get("edges") or []):
                    n = e.get("node") or {}
                    cid = n.get("id") or ""
                    dur = float(n.get("durationSeconds") or 0)
                    game = ((n.get("game") or {}).get("name") or "").strip()
                    title = (n.get("title") or "").strip()
                    views = int(n.get("viewCount") or 0)
                    key = f"clip:{cid}"
                    if not _clip_ok(cid, title, dur, views, min_views, seen_set, key):
                        continue
                    score = views * (1.25 if login == "ironmouse" else 1.0)
                    out.append({
                        "key": key,
                        "platform": "twitch",
                        "login": login,
                        "streamer": sname,
                        "game": game or "Just Chatting",
                        "title": title,
                        "url": n.get("url") or "",
                        "views": views,
                        "score": score,
                        "dur": dur,
                        "diff_streamer": bool(not last_streamer or sname.lower() != last_streamer),
                    })
            except Exception as e:  # noqa: BLE001
                print(f"[WARN] Twitch clip lookup failed for {login} ({period}): {e}", flush=True)
        if any(c["views"] >= 500_000 for c in out):
            break
    return out


def _fetch_kick_hero_clips(seen_set: set[str], last_streamer: str) -> list[dict]:
    """Fetch top-viewed Kick clips via public Kick v2 API (no login needed)."""
    out = []
    for login in KICK_HERO_CREATORS:
        try:
            r = httpx.get(
                f"https://kick.com/api/v2/channels/{login}/clips?sort=view&time=all",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=12,
            )
            if r.status_code >= 400:
                continue
            for n in (r.json().get("clips") or [])[:15]:
                cid = str(n.get("id") or "")
                dur = float(n.get("duration") or 0)
                views = int(n.get("views") or 0)
                title = (n.get("title") or "").strip()
                url = n.get("clip_url") or n.get("video_url") or ""
                cat = ((n.get("category") or {}).get("name") or "IRL").strip()
                key = f"kick:{cid}"
                if not url or not _clip_ok(cid, title, dur, views, 100_000, seen_set, key):
                    continue
                out.append({
                    "key": key,
                    "platform": "kick",
                    "login": login,
                    "streamer": login,
                    "game": cat,
                    "title": title,
                    "url": url,
                    "views": views,
                    "score": float(views),
                    "dur": dur,
                    "diff_streamer": bool(not last_streamer or login.lower() != last_streamer),
                })
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] Kick clip lookup failed for {login}: {e}", flush=True)
    return out


def _fetch_yt_hero_clips(seen_set: set[str], last_streamer: str) -> list[dict]:
    """Fetch high-view YouTube Shorts (500K-50M+); safely skipped if datacenter IP is gated."""
    out = []
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "playlistend": 8, "skip_download": True}
    for handle in YT_HERO_HANDLES:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/{handle}/shorts", download=False)
            sname = handle.lstrip("@")
            for n in (info or {}).get("entries") or []:
                vid = str(n.get("id") or "")
                views = int(n.get("view_count") or 0)
                dur = float(n.get("duration") or 25.0)
                title = (n.get("title") or "").strip()
                key = f"yt:{vid}"
                if not _clip_ok(vid, title, dur, views, 500_000, seen_set, key):
                    continue
                out.append({
                    "key": key,
                    "platform": "youtube",
                    "login": sname.lower(),
                    "streamer": sname,
                    "game": "Gaming",
                    "title": title,
                    "url": f"https://www.youtube.com/shorts/{vid}",
                    "views": views,
                    "score": float(views),
                    "dur": dur,
                    "diff_streamer": bool(not last_streamer or sname.lower() != last_streamer),
                })
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] YouTube clip lookup skipped for {handle}: {e}", flush=True)
    return out


def pick_hero_viral_clips(seen: dict) -> list[dict]:
    """Return proven mega-viral (100K-50M+ views) Shorts/clips ranked across YouTube, Twitch, and Kick."""
    seen_set = set(seen.get("slices", []))
    last_streamer = str(seen.get("last_published_streamer") or "").strip().lower()
    candidates = []
    candidates.extend(_fetch_yt_hero_clips(seen_set, last_streamer))
    candidates.extend(_fetch_twitch_hero_clips(seen_set, last_streamer))
    candidates.extend(_fetch_kick_hero_clips(seen_set, last_streamer))
    # Rotate platforms/creators while always keeping 500K+ million-view hits on top
    candidates.sort(key=lambda c: (c["views"] >= 500_000, c["diff_streamer"], c["score"]), reverse=True)
    return candidates


def pick_hero_twitch_clip(seen: dict) -> dict | None:
    """Backwards-compatible helper returning #1 ranked clip across YouTube, Twitch, and Kick."""
    cands = pick_hero_viral_clips(seen)
    return cands[0] if cands else None


def prepare_hero_clip(seen: dict, target_day: str) -> int:
    """Download the #1 proven viral clip (YouTube/Twitch/Kick), render 9:16 bounce Short, and stage it."""
    cands = pick_hero_viral_clips(seen)
    if not cands:
        print("[NONE] No eligible viral clip found across YouTube/Twitch/Kick.", flush=True)
        return 1

    work_dir = config.TMP_DIR / "cloud_hero"
    pick = None
    src = work_dir / "raw.mp4"
    yt_blocked = False
    tries = 0
    for cand in cands:
        if yt_blocked and cand["platform"] == "youtube":
            continue
        if tries >= 8:
            break
        tries += 1
        print(f"[PICK-HERO] ({cand['platform']}) {cand['streamer']} | {cand['views']:,} views | {cand['dur']:.0f}s | {cand['game']} | {cand['url']}", flush=True)
        shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "format": "best[height<=1080]/best", "merge_output_format": "mp4", "outtmpl": str(src)}) as ydl:
                ydl.download([cand["url"]])
            if src.is_file() and src.stat().st_size > 100_000:
                pick = cand
                break
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if cand["platform"] == "youtube" and ("not a bot" in msg.lower() or "sign in" in msg.lower()):
                yt_blocked = True
                print("[SKIP-HERO] YouTube bot-gated on cloud IP; skipping remaining YouTube candidates -> Twitch/Kick.", flush=True)
                continue
            print(f"[SKIP-HERO] {cand['platform']} {cand['streamer']} download failed ({e}); falling back to next candidate...", flush=True)
            seen.setdefault("slices", []).append(cand["key"])
    if not pick:
        print("[NONE] Top viral candidates could not be downloaded.", flush=True)
        return 1

    info = media.probe(src)
    dur = float(info["duration"] or pick["dur"])
    wav = work_dir / "hero.wav"
    media.extract_audio(src, wav)
    audio = media.load_audio(wav)
    wav.unlink(missing_ok=True)
    words = transcribe.transcribe(audio)
    try:
        words = brain.fix_heard(words, "", f"{pick['streamer']} {pick['game']} {pick['title']}")
    except Exception:  # noqa: BLE001
        pass

    spoken = " ".join(w.get("w", "") for w in words).strip()
    schema = {
        "type": "object",
        "properties": {
            "hook": {"type": "string"},
            "title": {"type": "string"},
            "description": {"type": "string"},
            "highlight_words": {"type": "array", "items": {"type": "string"}},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["hook", "title", "description", "highlight_words", "tags"],
    }
    prompt = (
        f"Package a viral YouTube Short from {pick['streamer']} playing {pick['game']}.\n"
        f"Twitch clip title: {pick['title']} ({pick['views']:,} views on Twitch).\nTranscript: {spoken}\n"
        "Return: hook (MAX 3 bold CAPS words shown on video top banner using DIFFERENT words from title, e.g. 'NO WAY' or 'HE PANICS'), "
        "title (STRICTLY <= 40 chars, MUST include streamer & game name, zero vague words like insane/crazy), "
        "description (1-2 search-friendly lines), highlight_words (3-5 power words from transcript), tags (6-10 tags)."
    )
    try:
        ans, _, _ = ai.call(ai.models()[0], prompt, schema, timeout=45)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] Hero Gemini packaging fallback: {e}", flush=True)
        ans = {}

    raw_hook = str(ans.get("hook") or "WATCH THIS")
    raw_title = str(ans.get("title") or f"{pick['streamer']} in {pick['game']}")
    title, hook = lint_package(raw_title, raw_hook, max_chars=40)
    desc = str(ans.get("description") or f"{pick['streamer']} in {pick['game']}!\n\n#Shorts").strip()
    if "#shorts" not in desc.lower():
        desc += "\n\n#Shorts"
    tags = [str(t) for t in (ans.get("tags") or [pick["streamer"], pick["game"], "gaming", "shorts"])][:15]
    hl = [str(w) for w in (ans.get("highlight_words") or [])][:6]

    clip_cfg = {
        "start": 0.0, "end": dur, "style": "hype", "layout": "gameplay",
        "captions": True, "hook": hook, "highlight_words": hl,
    }
    try:
        from studio import facecam
        fc = facecam.detect(str(src), ask=brain.look_for_facecam)
        if fc and fc.get("conf") == "high":
            clip_cfg["facecam"] = [fc["x"], fc["y"], fc["w"], fc["h"]]
    except Exception:  # noqa: BLE001
        pass
    out = render.render_clip(src, work_dir / "out", "hero", clip_cfg, words, info["width"], info["height"])
    rendered_mp4 = work_dir / "out" / out["file"]
    extra = {"game": pick["game"], "priority": 120, "twitch_views": pick["views"]}
    if target_day:
        extra["publish_after_ist"] = target_day
    dst = stage_clip(rendered_mp4, title, desc, tags, pick["streamer"], extra=extra)
    seen["slices"].append(pick["key"])
    save_seen(seen)
    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"[STAGED-HERO] {dst.name} | publish_after_ist={target_day or 'now'} | '{title}'", flush=True)
    return 0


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
        if RUN_MODE == "prepare_hero":
            after_day = TARGET_DAY or (datetime.now(IST) + timedelta(days=1)).strftime("%Y-%m-%d")
            print(f"[INIT] AI={ai.label()} ({ai.models()[0]}) | YouTube={acc['name']} ({acc['id']}) | mode=prepare_hero | publish_after={after_day}", flush=True)
            return prepare_hero_clip(seen, after_day)

        if RUN_MODE == "long_video":
            print(f"[INIT] AI={ai.label()} ({ai.models()[0]}) | YouTube={acc['name']} ({acc['id']}) | mode=long_video", flush=True)
            wait_sec = upload_cooldown_left(seen)
            if wait_sec > 0:
                print(f"[COOLDOWN] Skipping long upload ({wait_sec // 60}m remaining in 3.5h spacing window).", flush=True)
                return 0
            return publish_long_video(acc, seen)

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
        # Ensure at least 1 proven Ironmouse/VTuber/viral hero clip is staged ahead of random VOD slices
        hero_queued = sum(
            1 for _, mf in list_queued_clips()
            if int(json.loads(mf.read_text(encoding="utf-8")).get("priority", 0)) >= 100
        )
        if hero_queued == 0 and RUN_MODE in ("auto", "prepare_only"):
            try:
                prepare_hero_clip(seen, target_day="")
            except Exception as e:  # noqa: BLE001
                print(f"[WARN] Auto hero clip prep skipped: {e}", flush=True)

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
