"""
One-time migration: convert the GIFs in the `gifs` table into real Telegram
video stickers, upload them into one sticker set owned by you, and save each
sticker's file_id back onto its row.

After this has run once, bot/tg_bot.py's send_reaction() will automatically
use the stickers (get_sticker()) instead of the GIF URLs (get_gif()) — no
further code change needed. Rows that fail to convert just keep using the
GIF fallback.

WHY THIS CAN'T RUN ON CLAUDE'S SIDE:
Creating a sticker set is a real Telegram Bot API call (createNewStickerSet /
addStickerToSet) that needs your live TELEGRAM_TOKEN plus a real Telegram
user_id to own the set, and the GIF -> video-sticker conversion needs ffmpeg.
Run this yourself, once, from anywhere that has your .env and ffmpeg
installed (your machine, or a one-off `railway run python scripts/gifs_to_stickers.py`
from the bot repo).

USAGE:
    1. Add your own Telegram numeric user_id below (STICKER_SET_OWNER_ID),
       or export it as STICKER_SET_OWNER_ID in your environment.
       -> Get it by messaging @userinfobot on Telegram.
    2. Run the SQL in migration.sql (same folder) once in the Supabase SQL
       editor, to add the sticker_file_id column.
    3. From the telegram_bot/ folder:  python scripts/gifs_to_stickers.py
    4. Check the printed summary. Re-running is safe — rows that already
       have a sticker_file_id are skipped.
"""

import io
import json
import os
import subprocess
import tempfile

import requests
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
STICKER_SET_OWNER_ID = int(os.getenv("STICKER_SET_OWNER_ID", "0") or 0)

API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# One emoji per reaction type, shown under the sticker in Telegram's picker.
EMOJI_BY_TYPE = {
    "judging": "\U0001F914",   # 🤔
    "yes": "✅",           # ✅
    "no": "❌",            # ❌
}
DEFAULT_EMOJI = "✨"       # ✨

MAX_STICKER_BYTES = 256 * 1024
TARGET_SIDE = 512
MAX_DURATION_SECONDS = 3


def convert_to_video_sticker(src_bytes: bytes) -> bytes:
    """GIF/MP4 bytes -> Telegram-compliant WEBM (VP9, <=3s, <=512px, <=256KB)."""
    with tempfile.TemporaryDirectory() as tmp:
        src_path = os.path.join(tmp, "src")
        out_path = os.path.join(tmp, "out.webm")
        with open(src_path, "wb") as f:
            f.write(src_bytes)

        vf = (
            f"scale={TARGET_SIDE}:{TARGET_SIDE}:force_original_aspect_ratio=decrease,"
            f"pad={TARGET_SIDE}:{TARGET_SIDE}:(ow-iw)/2:(oh-ih)/2:color=black@0.0,"
            "fps=30"
        )

        # Try progressively more aggressive compression until it fits.
        for crf in (32, 38, 44, 50, 56, 63):
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", src_path,
                    "-t", str(MAX_DURATION_SECONDS),
                    "-vf", vf,
                    "-an",
                    "-c:v", "libvpx-vp9",
                    "-pix_fmt", "yuva420p",
                    "-crf", str(crf), "-b:v", "0",
                    out_path,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            size = os.path.getsize(out_path)
            if size <= MAX_STICKER_BYTES:
                with open(out_path, "rb") as f:
                    return f.read()

        raise RuntimeError(
            f"Could not compress under {MAX_STICKER_BYTES} bytes even at crf=63 "
            f"(ended at {size} bytes) — source GIF may be too busy/long."
        )


def get_bot_username() -> str:
    res = requests.get(f"{API}/getMe", timeout=30).json()
    if not res.get("ok"):
        raise RuntimeError(f"getMe failed: {res}")
    return res["result"]["username"]


def create_sticker_set(set_name: str, title: str, owner_id: int, webm_bytes: bytes, emoji: str):
    files = {"sticker": ("sticker.webm", webm_bytes, "video/webm")}
    data = {
        "user_id": owner_id,
        "name": set_name,
        "title": title,
        "stickers": json.dumps([{
            "sticker": "attach://sticker",
            "format": "video",
            "emoji_list": [emoji],
        }]),
    }
    res = requests.post(f"{API}/createNewStickerSet", data=data, files=files, timeout=60).json()
    return res


def add_sticker_to_set(set_name: str, owner_id: int, webm_bytes: bytes, emoji: str):
    files = {"sticker": ("sticker.webm", webm_bytes, "video/webm")}
    data = {
        "user_id": owner_id,
        "name": set_name,
        "sticker": json.dumps({
            "sticker": "attach://sticker",
            "format": "video",
            "emoji_list": [emoji],
        }),
    }
    res = requests.post(f"{API}/addStickerToSet", data=data, files=files, timeout=60).json()
    return res


def get_sticker_set(set_name: str):
    res = requests.get(f"{API}/getStickerSet", params={"name": set_name}, timeout=30).json()
    if not res.get("ok"):
        raise RuntimeError(f"getStickerSet failed: {res}")
    return res["result"]["stickers"]


def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN is not set (check your .env)")
    if not STICKER_SET_OWNER_ID:
        raise SystemExit(
            "Set STICKER_SET_OWNER_ID to your own numeric Telegram user_id "
            "(message @userinfobot to get it), either in this file or as an "
            "env var."
        )

    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    rows = (
        supabase.table("gifs")
        .select("id,type,url,sticker_file_id")
        .execute()
        .data
    )

    pending = [r for r in rows if not r.get("sticker_file_id")]
    if not pending:
        print("Nothing to do — every row already has a sticker_file_id.")
        return

    bot_username = get_bot_username()
    set_name = f"qazatracker_by_{bot_username}"
    print(f"Target sticker set: {set_name} (owner user_id={STICKER_SET_OWNER_ID})")

    set_exists = False
    done, failed = 0, []

    for row in pending:
        row_id, gif_type, url = row["id"], row["type"], row["url"]
        emoji = EMOJI_BY_TYPE.get(gif_type, DEFAULT_EMOJI)
        print(f"[{row_id}] {gif_type} <- {url}")

        try:
            raw = requests.get(url, timeout=60).content
            webm = convert_to_video_sticker(raw)

            if not set_exists:
                res = create_sticker_set(set_name, "Qaza Tracker reactions", STICKER_SET_OWNER_ID, webm, emoji)
                if res.get("ok"):
                    set_exists = True
                elif "already occupied" in json.dumps(res).lower() or "already" in res.get("description", "").lower():
                    # A previous run already created it — just add to it.
                    set_exists = True
                    res = add_sticker_to_set(set_name, STICKER_SET_OWNER_ID, webm, emoji)
                    if not res.get("ok"):
                        raise RuntimeError(res)
                else:
                    raise RuntimeError(res)
            else:
                res = add_sticker_to_set(set_name, STICKER_SET_OWNER_ID, webm, emoji)
                if not res.get("ok"):
                    raise RuntimeError(res)

            done += 1

        except Exception as e:
            print(f"  FAILED: {e}")
            failed.append((row_id, gif_type, str(e)))

    if done == 0:
        print("No stickers were added — nothing to look up. Check the errors above.")
        return

    # Now fetch the finished set and match each sticker's file_id back to
    # the row it came from, in upload order.
    stickers = get_sticker_set(set_name)
    uploaded_rows = [r for r in pending if r["id"] not in {f[0] for f in failed}]

    if len(stickers) < len(uploaded_rows):
        print(
            f"Warning: sticker set has {len(stickers)} stickers but "
            f"{len(uploaded_rows)} rows were uploaded this run — if this set "
            "already had stickers from a previous attempt, matching by "
            "position may be off. Re-check manually with getStickerSet if "
            "unsure."
        )

    offset = len(stickers) - len(uploaded_rows)
    for i, row in enumerate(uploaded_rows):
        sticker = stickers[offset + i]
        supabase.table("gifs").update({"sticker_file_id": sticker["file_id"]}).eq("id", row["id"]).execute()
        print(f"  saved sticker_file_id for row {row['id']} ({row['type']})")

    print(f"\nDone: {done} converted, {len(failed)} failed.")
    if failed:
        print("Failed rows (still falling back to GIF, safe to re-run):")
        for row_id, gif_type, err in failed:
            print(f"  [{row_id}] {gif_type}: {err}")


if __name__ == "__main__":
    main()
