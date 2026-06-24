#!/usr/bin/env python3
"""
Quick end-to-end test for the video-reader tools — run this BEFORE wiring it
into Claude Desktop, to confirm everything works on your machine.

Usage:
    ./.venv/bin/python test_tools.py "<video url>"

If no URL is given it uses a public YouTube video. Frames are saved next to
this script as test_frame_*.jpg so you can open and eyeball them.
"""

import os
import sys
import json
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))


def load_server():
    spec = importlib.util.spec_from_file_location(
        "server", os.path.join(HERE, "server.py")
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
    srv = load_server()

    print(f"\n=== Testing video-reader on:\n{url}\n")

    print("1) get_media_info -------------------------------------------------")
    info = srv.get_media_info(url, max_comments=3)
    data = json.loads(info)
    if "error" in data:
        print("   ERROR:", data["error"])
    else:
        print("   platform :", data.get("platform"))
        print("   title    :", data.get("title"))
        print("   uploader :", data.get("uploader"))
        print("   duration :", data.get("duration_seconds"), "s")
        print("   views    :", data.get("view_count"))
        print("   comments fetched:", len(data.get("comments", [])))

    print("\n2) get_transcript -------------------------------------------------")
    print("   (if this video has no captions, it falls back to Whisper speech-")
    print("    to-text, which downloads audio + a model the first time — slow.)")
    tx = srv.get_transcript(url, languages=["en"])
    print("   " + "\n   ".join(tx.splitlines()[:5]))
    print(f"   ... ({len(tx.splitlines())} lines total)")

    print("\n3) get_frames -----------------------------------------------------")
    try:
        frames = srv.get_frames(url, count=4)
        for i, img in enumerate(frames):
            out = os.path.join(HERE, f"test_frame_{i:02d}.jpg")
            with open(out, "wb") as fh:
                fh.write(img.data)
            print("   saved", out)
    except Exception as e:  # noqa: BLE001
        print("   ERROR:", e)

    print("\n4) download_media (audio only) ------------------------------------")
    res = srv.download_media(url, audio_only=True)
    print("  ", res)

    print("\nDone. If steps 1-3 worked, you're ready to connect it to Claude.\n")


if __name__ == "__main__":
    main()
