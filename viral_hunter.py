#!/usr/bin/env python3
"""Viral Hunter for PeakCut.

Discovers trending/high-view YouTube videos across configured niches, filters out
livestreams/Shorts/overlong VODs, and feeds PeakCut's queue one at a time when
room opens up. If running on a cloud server where YouTube blocks datacenter IPs
(and no PEAKCUT_YT_PROXIES are set), backs off YouTube and falls back to
PeakCut's live Twitch/Kick discovery so viral gaming clips keep flowing 24/7.
"""
import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PEAKCUT_DATA") or (BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "viral_hunter.json"
STATE_FILE = DATA_DIR / "viral_hunter_state.json"
LOG_FILE = BASE_DIR / "viral_hunter.log"
PORT = os.environ.get("PEAKCUT_PORT") or os.environ.get("PORT") or "8765"
API_BASE = f"http://127.0.0.1:{PORT}"

YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/live/)([A-Za-z0-9_-]{11})")
BOT_CHECK_RE = re.compile(r"Sign in to confirm you.?re not a bot|confirm you are not a bot", re.I)

DEFAULT_CONFIG = {
    "queries": ["GTA 6 gameplay", "viral gaming moments", "anime recap"],
    "search_sp": "CAMSBAgDEAE%3D",
    "selection_mode": "rotate_niche",
    "min_views": 100000,
    "min_duration_sec": 120,
    "max_duration_sec": 2400,
    "max_active_queue": 1,
    "poll_interval_sec": 300,
    "results_per_query": 12,
    "enable_live_fallback": True,
    "min_live_viewers": 2000,
    "job_options": {
        "max_clips": 6,
        "min_len": 20,
        "max_len": 58,
        "style": "bounce",
        "layout": "blur",
        "quality": 720,
        "captions": True,
    },
}


def log(msg: str) -> None:
    """Write a timestamped line to stdout and viral_hunter.log."""
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config() -> dict:
    """Load configuration merged with defaults."""
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.is_file():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception as e:  # noqa: BLE001
            log(f"[WARN] Failed reading {CONFIG_FILE.name}: {e}; using defaults")
    return cfg


def load_state() -> dict:
    """Load persisted hunter state."""
    if STATE_FILE.is_file():
        try:
            s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(s, dict):
                s.setdefault("seen_ids", [])
                s.setdefault("next_query_idx", 0)
                s.setdefault("yt_blocked_until", 0.0)
                return s
        except Exception:  # noqa: BLE001
            pass
    return {"seen_ids": [], "next_query_idx": 0, "yt_blocked_until": 0.0}


def save_state(state: dict) -> None:
    """Atomically persist hunter state to disk."""
    state["seen_ids"] = list(dict.fromkeys(state.get("seen_ids", [])))[-500:]
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def extract_yt_id(url: str) -> str:
    """Extract an 11-char YouTube video ID from a URL."""
    m = YT_ID_RE.search(str(url or ""))
    return m.group(1) if m else ""


def api_get(path: str):
    """GET JSON from PeakCut local API."""
    try:
        with urllib.request.urlopen(f"{API_BASE}{path}", timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def api_post(path: str, payload: dict) -> tuple[int, dict]:
    """POST JSON to PeakCut local API, returning (status_code, body_dict)."""
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, {"detail": raw}
    except Exception as e:  # noqa: BLE001
        return 0, {"detail": str(e)}


def existing_job_ids_and_active() -> tuple[set[str], int]:
    """Return (known YouTube IDs in PeakCut jobs, count of active queued/running/live jobs)."""
    jobs = api_get("/api/jobs")
    if not isinstance(jobs, list):
        return set(), -1
    known = set()
    active = 0
    for j in jobs:
        if not isinstance(j, dict):
            continue
        if j.get("status") in ("queued", "running", "live"):
            active += 1
        yid = extract_yt_id((j.get("source") or {}).get("url", ""))
        if yid:
            known.add(yid)
    return known, active


def _yt_proxy() -> str:
    proxies = [p.strip() for p in os.environ.get("PEAKCUT_YT_PROXIES", "").split(",") if p.strip()]
    return proxies[0] if proxies else ""


def search_viral_for_query(query: str, cfg: dict, skip_ids: set[str]) -> list[dict]:
    """Search YouTube sorted by recent high views and return filtered candidates."""
    sp = cfg.get("search_sp") or "CAMSBAgDEAE%3D"
    encoded = urllib.parse.quote_plus(query)
    search_url = f"https://www.youtube.com/results?search_query={encoded}&sp={sp}"
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "playlistend": int(cfg.get("results_per_query", 12)),
        "socket_timeout": 15,
    }
    proxy = _yt_proxy()
    if proxy:
        opts["proxy"] = proxy
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(search_url, download=False)
    except Exception as e:  # noqa: BLE001
        log(f"[WARN] Search failed for '{query}': {e}")
        return []

    min_views = int(cfg.get("min_views", 100000))
    min_dur = int(cfg.get("min_duration_sec", 120))
    max_dur = int(cfg.get("max_duration_sec", 2400))

    candidates = []
    for entry in (info or {}).get("entries") or []:
        if not isinstance(entry, dict):
            continue
        vid = entry.get("id") or extract_yt_id(entry.get("url", ""))
        if not vid or len(vid) != 11 or vid in skip_ids:
            continue
        if entry.get("live_status") == "is_live":
            continue
        dur = entry.get("duration")
        views = entry.get("view_count")
        if dur is None or views is None:
            continue
        if not (min_dur <= int(dur) <= max_dur) or int(views) < min_views:
            continue
        candidates.append({
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": entry.get("title") or vid,
            "views": int(views),
            "duration": int(dur),
            "channel": entry.get("channel") or entry.get("uploader") or "",
            "query": query,
        })
    candidates.sort(key=lambda c: c["views"], reverse=True)
    return candidates


def verify_candidate(candidate: dict) -> tuple[dict | None, bool]:
    """Fetch single-video metadata to ensure it is public, non-live, and clippable.

    Returns (verified_candidate_or_None, bot_blocked_flag).
    """
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 15}
    proxy = _yt_proxy()
    if proxy:
        opts["proxy"] = proxy
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(candidate["url"], download=False)
    except Exception as e:  # noqa: BLE001
        err = str(e)
        if BOT_CHECK_RE.search(err):
            log("[WARN] YouTube bot-check detected on server IP; backing off YouTube for 30m.")
            return None, True
        log(f"[SKIP] Metadata check failed for {candidate['id']}: {err[:200]}")
        return None, False
    if not isinstance(info, dict):
        return None, False
    if info.get("is_live") or info.get("live_status") == "is_live":
        return None, False
    avail = info.get("availability")
    if avail and avail not in ("public", "unlisted"):
        return None, False
    subs = set((info.get("subtitles") or {}).keys()) | set((info.get("automatic_captions") or {}).keys())
    candidate["has_subs"] = bool(subs)
    candidate["views"] = int(info.get("view_count") or candidate["views"])
    candidate["duration"] = int(info.get("duration") or candidate["duration"])
    candidate["channel"] = info.get("uploader") or info.get("channel") or candidate["channel"]
    return candidate, False


def pick_best_candidate(cfg: dict, state: dict, skip_ids: set[str]) -> tuple[dict | None, bool]:
    """Select one top viral YouTube candidate across configured queries."""
    queries = [q for q in (cfg.get("queries") or []) if str(q).strip()]
    if not queries:
        return None, False

    mode = cfg.get("selection_mode", "rotate_niche")
    start_idx = int(state.get("next_query_idx", 0)) % len(queries)
    ordered = queries[start_idx:] + queries[:start_idx]

    if mode == "top_views":
        pool = []
        for q in ordered:
            pool.extend(search_viral_for_query(q, cfg, skip_ids))
        pool.sort(key=lambda c: c["views"], reverse=True)
        for cand in pool[:5]:
            verified, blocked = verify_candidate(cand)
            if blocked:
                return None, True
            if verified:
                return verified, False
        return None, False

    for offset, q in enumerate(ordered):
        cands = search_viral_for_query(q, cfg, skip_ids)
        for cand in cands[:3]:
            verified, blocked = verify_candidate(cand)
            if blocked:
                return None, True
            if verified:
                state["next_query_idx"] = (start_idx + offset + 1) % len(queries)
                return verified, False
    return None, False


def try_live_fallback(cfg: dict, dry_run: bool = False) -> bool:
    """When YouTube downloads are blocked on datacenter IP, auto-record top live Twitch/Kick streamer."""
    if not cfg.get("enable_live_fallback", True):
        return False
    min_viewers = int(cfg.get("min_live_viewers", 2000))
    streams = []
    for path in ("/api/discover/gta", "/api/discover/live?lang=en&kind=gaming"):
        data = api_get(path)
        if isinstance(data, dict):
            streams.extend(data.get("streams") or [])
    if not streams:
        return False
    streams = [
        s for s in streams
        if isinstance(s, dict)
        and isinstance(s.get("channels"), dict)
        and any(s["channels"].values())
        and int(s.get("viewers") or 0) >= min_viewers
    ]
    streams.sort(key=lambda s: int(s.get("viewers") or 0), reverse=True)
    if not streams:
        return False

    pick = streams[0]
    name = pick.get("name") or pick.get("key") or "Streamer"
    chs = {k: v for k, v in pick["channels"].items() if v}
    if not chs:
        return False
    url = next(iter(chs.values()))
    log(f"[LIVE PICK] '{name}' ({pick.get('game') or 'Gaming'}) | {int(pick.get('viewers') or 0):,} viewers | {url}")
    if dry_run:
        return True

    code, res = api_post("/api/discover/follow", {
        "name": name,
        "channels": chs,
        "live_on": pick.get("platform") or next(iter(chs.keys())),
        "record": True,
    })
    if code in (200, 201):
        log(f"[LIVE STARTED] Recording {name} via PeakCut live discovery -> auto_uploader will publish clips!")
        return True
    log(f"[WARN] Live fallback failed (HTTP {code}): {res}")
    return False


def run_cycle(dry_run: bool = False) -> None:
    """Run one discovery + queue cycle."""
    cfg = load_config()
    state = load_state()
    job_ids, active = existing_job_ids_and_active()
    if active < 0 and not dry_run:
        log("[WAIT] PeakCut backend is unreachable; skipping cycle.")
        return

    max_q = int(cfg.get("max_active_queue", 1))
    if not dry_run and active >= max_q:
        log(f"[IDLE] Queue already has {active} active job(s) (limit={max_q}). Waiting for room...")
        return

    if time.time() < float(state.get("yt_blocked_until", 0.0)):
        if try_live_fallback(cfg, dry_run=dry_run):
            return
        log("[IDLE] Waiting out YouTube datacenter block; no live stream picked.")
        return

    skip_ids = set(state.get("seen_ids", [])) | job_ids
    pick, bot_blocked = pick_best_candidate(cfg, state, skip_ids)
    if bot_blocked:
        state["yt_blocked_until"] = time.time() + 1800
        save_state(state)
        try_live_fallback(cfg, dry_run=dry_run)
        return

    if not pick:
        if try_live_fallback(cfg, dry_run=dry_run):
            return
        log("[NONE] No new viral video matched filters this cycle.")
        return

    log(f"[FOUND] '{pick['title']}' | {pick['views']:,} views | {pick['duration']//60}m{pick['duration']%60:02d}s "
        f"| niche='{pick['query']}' | subs={pick['has_subs']} | {pick['url']}")

    if dry_run:
        return

    code, res = api_post("/api/jobs", {
        "url": pick["url"],
        "options": cfg.get("job_options", DEFAULT_CONFIG["job_options"]),
    })
    if code in (200, 201) and isinstance(res, dict) and res.get("id"):
        state["seen_ids"].append(pick["id"])
        save_state(state)
        log(f"[QUEUED] Created PeakCut job {res['id']} for '{pick['title']}' -> auto_uploader will publish clips!")
    else:
        log(f"[ERROR] Failed to queue {pick['id']} (HTTP {code}): {res}")
        if code in (400, 422):
            state["seen_ids"].append(pick["id"])
            save_state(state)
        elif code == 503 and BOT_CHECK_RE.search(str(res)):
            state["yt_blocked_until"] = time.time() + 1800
            save_state(state)
            try_live_fallback(cfg, dry_run=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Viral YouTube & Live Stream hunter for PeakCut")
    parser.add_argument("--dry-run", action="store_true", help="Scan and display top viral pick without queueing")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    args = parser.parse_args()

    if args.dry_run or args.once:
        run_cycle(dry_run=args.dry_run)
        return

    log("=== Viral Hunter Started ===")
    while True:
        try:
            run_cycle(dry_run=False)
        except Exception as e:  # noqa: BLE001
            log(f"[ERROR] Cycle exception: {e}")
        interval = int(load_config().get("poll_interval_sec", 300))
        time.sleep(max(30, interval))


if __name__ == "__main__":
    main()
