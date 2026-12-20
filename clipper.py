import glob
import json
import os
import re
import shutil
import subprocess
import time
import requests

VIDEO_URL = os.environ.get("VIDEO_URL", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
EPISODE_ENV = os.environ.get("EPISODE", "").strip()
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL_ENV = os.environ.get("GEMINI_MODEL", "").strip()
YT_COOKIES_TXT = os.environ.get("YT_COOKIES_TXT", "").strip()
GH_REPO = os.environ.get("GITHUB_REPOSITORY", "")
GH_RUN_ID = os.environ.get("GITHUB_RUN_ID", "")

WORK_DIR = "work"
CLIPS_DIR = os.path.join(WORK_DIR, "clips")
SEGMENT_SECONDS = 300  # 5 menit
MAX_TG_BYTES = 48 * 1024 * 1024  # margin aman di bawah batas ~50 MB Telegram

RUN_URL = (
    f"https://github.com/{GH_REPO}/actions/runs/{GH_RUN_ID}"
    if GH_REPO and GH_RUN_ID
    else ""
)


def tg_message(text):
    if not (BOT_TOKEN and CHAT_ID):
        print(text)
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text[:4000], "disable_web_page_preview": "true"},
            timeout=60,
        )
        if not r.ok:
            print("Telegram sendMessage gagal:", r.status_code, r.text[:300])
    except Exception as e:
        print("Error sendMessage:", e)


def tg_video(file_path, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo"
    try:
        with open(file_path, "rb") as vf:
            r = requests.post(
                url,
                data={
                    "chat_id": CHAT_ID,
                    "caption": caption[:1000],
                    "supports_streaming": "true",
                },
                files={"video": (os.path.basename(file_path), vf, "video/mp4")},
                timeout=300,
            )
        if not r.ok:
            print("Telegram sendVideo gagal:", r.status_code, r.text[:300])
            return False
        return True
    except Exception as e:
        print("Error sendVideo:", e)
        return False


def resolve_episode(source_title, explicit_ep=""):
    raw = (explicit_ep or "").strip()
    if raw:
        m_exp = re.search(r"\d+", raw)
        if m_exp:
            return max(1, int(m_exp.group(0))), "manual"

    m_title = re.search(r"\b(?:episode|eps|ep)\.?\s*(\d{1,4})\b", source_title or "", flags=re.I)
    if m_title:
        return max(1, int(m_title.group(1))), "auto-judul"

    return 1, "default"


def build_full_title(ep_num, part_num, total_parts, raw_hook, max_len=100):
    ep_str = f"{ep_num:02d}"
    prefix = f"Eps {ep_str} Part {part_num}/{total_parts} | "
    hook = (raw_hook or "").strip()

    hook = re.sub(
        r"^(?:(?:eps|ep|episode|part|pt)\.?\s*\d+(?:\s*/\s*\d+)?\s*(?:[-|:,]\s*)?)+",
        "",
        hook,
        flags=re.I,
    )
    hook = re.sub(
        r"\s*[\(\[|\-–—]?\s*(?:part|pt)\.?\s*\d+(?:\s*/\s*\d+)?\s*[\)\]]?\s*$",
        "",
        hook,
        flags=re.I,
    )
    hook = re.sub(r"\s+", " ", hook).strip(" |-–—:,")
    if not hook:
        hook = "Cuplikan Menarik"

    avail = max(10, max_len - len(prefix))
    if len(hook) > avail:
        trimmed = hook[: avail - 1].rsplit(" ", 1)[0].rstrip(" |-–—:,")
        hook = (trimmed if trimmed else hook[: avail - 1]) + "…"

    return f"{prefix}{hook}"


def dedup_list(items, limit):
    seen = set()
    result = []
    for item in items:
        clean = str(item).strip()
        key = clean.lower()
        if clean and key not in seen:
            seen.add(key)
            result.append(clean)
        if len(result) >= limit:
            break
    return result


def to_seconds(ts):
    parts = [float(p) for p in ts.replace(",", ".").split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return parts[0] * 60 + parts[1]


def parse_vtt_by_segment(vtt_path, seg_sec=300):
    buckets = {}
    if not vtt_path or not os.path.exists(vtt_path):
        return buckets
    with open(vtt_path, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.read().splitlines()

    current_seg = None
    last_line = ""
    time_pat = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})\s+-->")
    for raw in lines:
        m = time_pat.search(raw)
        if m:
            current_seg = int(to_seconds(m.group(1)) // seg_sec) + 1
            continue
        if current_seg is None or not raw.strip() or raw.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue
        clean = re.sub(r"<[^>]+>", "", raw).strip()
        if clean and clean != last_line:
            buckets.setdefault(current_seg, []).append(clean)
            last_line = clean
    return {k: " ".join(v)[:6000] for k, v in buckets.items()}


def get_gemini_candidates():
    if not GEMINI_API_KEY:
        return None, []
    from google import genai

    client = genai.Client(api_key=GEMINI_API_KEY)
    if GEMINI_MODEL_ENV:
        return client, [GEMINI_MODEL_ENV]

    skip_words = ("image", "audio", "tts", "embedding", "live", "veo", "imagen", "aqa")
    candidates = []
    try:
        for m in client.models.list():
            name = (m.name or "").lower()
            if "flash" in name and not any(w in name for w in skip_words):
                candidates.append(m.name)
    except Exception as e:
        print("Gagal memuat daftar model Gemini:", e)
    return client, candidates[:3]


def generate_metadata(client, models, ep_num, part_num, total_parts, source_title, transcript):
    ep_str = f"{ep_num:02d}"
    series_hashtags = [f"#eps{ep_str}", f"#part{part_num}", f"#eps{ep_str}part{part_num}"]
    series_tags = [
        f"eps {ep_str}",
        f"episode {ep_num}",
        f"part {part_num}",
        f"eps {ep_str} part {part_num}",
    ]

    fallback_title = build_full_title(ep_num, part_num, total_parts, source_title)
    fallback = {
        "title": fallback_title,
        "description": (
            f"Episode {ep_num} Part {part_num}/{total_parts} — {source_title}. "
            f"Tonton berurutan dari Part 1 sampai selesai."
        ),
        "hashtags": dedup_list(series_hashtags + ["#clipvideo", "#videopendek", "#edukasi"], 8),
        "tags": dedup_list(series_tags + ["clip video", source_title[:40]], 10),
    }
    if not (client and models):
        return fallback

    prompt = f"""
Buat metadata media sosial berbahasa Indonesia untuk klip video Episode {ep_num}, Part {part_num} dari {total_parts}.
Judul asli: {source_title}
Transkrip segmen ini:
{transcript if transcript else "(Subtitle tidak tersedia, sesuaikan dengan judul asli dan urutan bagian.)"}

Aturan penting:
- Pada field "hook_title", tulis HANYA topik/hook menarik singkat (maks 65 karakter) TANPA kata "Eps", "Episode", atau "Part" karena akan ditambahkan otomatis di depan.

Balas HANYA JSON valid tanpa teks tambahan:
{{
  "hook_title": "Topik menarik segmen ini tanpa label episode/part",
  "description": "Deskripsi singkat 2-3 kalimat sesuai isi klip ini",
  "hashtags": ["#topik1", "#topik2", "#topik3", "#topik4", "#topik5"],
  "tags": ["kata kunci 1", "kata kunci 2", "kata kunci 3", "kata kunci 4", "kata kunci 5"]
}}
"""
    for model_name in models:
        try:
            resp = client.models.generate_content(model=model_name, contents=prompt)
            raw = (resp.text or "").strip()
            match = re.search(r"\{.*\}", raw, re.S)
            if not match:
                continue
            data = json.loads(match.group(0))
            raw_hook = data.get("hook_title") or data.get("title") or source_title
            title = build_full_title(ep_num, part_num, total_parts, str(raw_hook))
            raw_desc = str(data.get("description") or "").strip()
            desc = (
                f"Episode {ep_num} Part {part_num}/{total_parts} — {raw_desc}"
                if raw_desc
                else fallback["description"]
            )
            ai_hashtags = [h if str(h).startswith("#") else f"#{h}" for h in (data.get("hashtags") or [])]
            hashtags = dedup_list(series_hashtags + ai_hashtags, 8)
            tags = dedup_list(series_tags + (data.get("tags") or []), 10)
            return {"title": title, "description": desc, "hashtags": hashtags, "tags": tags}
        except Exception as e:
            print(f"Model {model_name} gagal untuk Part {part_num}:", e)
    return fallback


def main():
    if not VIDEO_URL:
        raise ValueError("VIDEO_URL kosong.")

    if os.path.exists(WORK_DIR):
        shutil.rmtree(WORK_DIR)
    os.makedirs(CLIPS_DIR, exist_ok=True)

    tg_message("Sedang mengunduh video & subtitle di server cloud...")

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b",
        "--merge-output-format", "mp4",
        "--write-info-json",
        "--write-auto-sub", "--write-sub",
        "--sub-lang", "id,en",
        "--sub-format", "vtt",
        "-o", os.path.join(WORK_DIR, "source.%(ext)s"),
    ]

    if YT_COOKIES_TXT:
        cookies_path = os.path.join(WORK_DIR, "cookies.txt")
        with open(cookies_path, "w", encoding="utf-8") as cf:
            cf.write(YT_COOKIES_TXT)
        cmd.extend(["--cookies", cookies_path])

    cmd.append(VIDEO_URL)
    subprocess.run(cmd, check=True)

    source_video = os.path.join(WORK_DIR, "source.mp4")
    if not os.path.exists(source_video):
        matches = glob.glob(os.path.join(WORK_DIR, "source.*"))
        video_matches = [p for p in matches if p.lower().endswith((".mp4", ".mkv", ".webm", ".mov"))]
        if not video_matches:
            raise FileNotFoundError("File video hasil download tidak ditemukan.")
        source_video = video_matches[0]

    info_path = os.path.join(WORK_DIR, "source.info.json")
    source_info = {}
    if os.path.exists(info_path):
        with open(info_path, "r", encoding="utf-8") as f:
            source_info = json.load(f)
    source_title = source_info.get("title", "Video Clip")

    ep_num, ep_source = resolve_episode(source_title, EPISODE_ENV)
    ep_str = f"{ep_num:02d}"

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", source_video,
            "-c", "copy",
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-f", "segment",
            "-segment_time", str(SEGMENT_SECONDS),
            "-segment_start_number", "1",
            "-reset_timestamps", "1",
            "-segment_format_options", "movflags=+faststart",
            os.path.join(CLIPS_DIR, f"eps{ep_str}_part%03d.mp4"),
        ],
        check=True,
    )

    clips = sorted(glob.glob(os.path.join(CLIPS_DIR, f"eps{ep_str}_part*.mp4")))
    if not clips:
        raise RuntimeError("Tidak ada klip yang dihasilkan FFmpeg.")

    tg_message(
        f"Berhasil potong: {len(clips)} klip\n"
        f"Episode: Eps {ep_str} ({ep_source})\n"
        f"Sumber: \"{source_title[:80]}\"\n"
        f"Menyiapkan judul & tagar..."
    )

    vtt_files = sorted(glob.glob(os.path.join(WORK_DIR, "source.*.vtt")))
    seg_texts = parse_vtt_by_segment(vtt_files[0] if vtt_files else None, SEGMENT_SECONDS)
    client, models = get_gemini_candidates()

    all_meta = []
    captions_path = os.path.join(CLIPS_DIR, "captions.txt")
    with open(captions_path, "w", encoding="utf-8") as cf:
        for idx, path in enumerate(clips, start=1):
            meta = generate_metadata(
                client, models, ep_num, idx, len(clips), source_title, seg_texts.get(idx, "")
            )
            meta["episode"] = ep_num
            meta["part"] = idx
            meta["total_parts"] = len(clips)
            meta["file"] = os.path.basename(path)
            size_mb = os.path.getsize(path) / (1024 * 1024)
            meta["size_mb"] = round(size_mb, 1)
            all_meta.append(meta)

            block = (
                f"=== EPS {ep_str} PART {idx}/{len(clips)} ({meta['file']} | {size_mb:.1f} MB) ===\n"
                f"Judul: {meta['title']}\n"
                f"Deskripsi: {meta['description']}\n"
                f"Hashtag: {' '.join(meta['hashtags'])}\n"
                f"Tagar/Tag: {', '.join(meta['tags'])}\n\n"
            )
            cf.write(block)

            caption = (
                f"{meta['title']}\n\n"
                f"{meta['description']}\n\n"
                f"{' '.join(meta['hashtags'])}\n"
                f"Tag: {', '.join(meta['tags'])}"
            )

            if os.path.getsize(path) <= MAX_TG_BYTES:
                sent = tg_video(path, caption)
                if not sent:
                    tg_message(f"[Fallback teks - gagal kirim video Eps {ep_str} Part {idx}]\n\n{caption}")
            else:
                tg_message(
                    f"Eps {ep_str} Part {idx}/{len(clips)} terlalu besar untuk Telegram ({size_mb:.1f} MB). "
                    f"Unduh di Artifacts setelah proses selesai.\n\n{caption}"
                )
            if idx < len(clips):
                time.sleep(2)

    with open(os.path.join(CLIPS_DIR, "metadata.json"), "w", encoding="utf-8") as jf:
        json.dump(all_meta, jf, ensure_ascii=False, indent=2)

    summary = f"Selesai! Eps {ep_str} ({len(clips)} klip) sudah diproses berurutan."
    if RUN_URL:
        summary += f"\n\nFile klip lengkap + captions.txt (Artifacts):\n{RUN_URL}"
    tg_message(summary)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        tg_message(f"Proses gagal: {str(e)[:500]}\nCek log: {RUN_URL}")
        raise
