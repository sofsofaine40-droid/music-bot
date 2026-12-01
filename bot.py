# Music bot (@musi66bot) — the owner's own music search bot.
# Send a song name -> YouTube search (yt-dlp) -> pick from the top results ->
# the track arrives as an audio file. Repeats are served from a file_id cache.
# Token comes from the environment on hosted runs (TELEGRAM_BOT_TOKEN & co.);
# it is never stored in this file.
import glob
import json
import os
import socket
import subprocess
import sys
import threading
import time

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
USERS_PATH = os.path.join(BASE_DIR, "users.json")
CACHE_PATH = os.path.join(BASE_DIR, "audio_cache.json")
OFFSET_PATH = os.path.join(BASE_DIR, "offset_store.json")
DL_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DL_DIR, exist_ok=True)

BOT_NAME = "BOT MUSIC"
DEV = "@filaaman"
OWNER_NAME = "@claroak"
CHANNEL = "@adem_blrx2"
OWNER_IDS = (8973322722, 6098864857)  # @filaaman + @claroak (owner's two accounts)

WELCOME = (
    "🎧 أهلاً بك في بوت الميوزك\n"
    "• ابعث اسم أي أغنية ونبحثلك عليها ونبعثهالك صوت 🎵\n"
    f"• مطور البوت ↤︎ {DEV} \n"
    f"• مالك البوت ↤︎ {OWNER_NAME} \n"
    f"• قناة تحديثات ومميزات البوت {CHANNEL}"
)

MAX_BYTES = 45 * 1024 * 1024


def _token():
    for k in ("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "BOT_API_TOKEN", "TOKEN"):
        v = os.environ.get(k)
        if v:
            return v.strip()
    return ""


def api(method, payload=None, timeout=60):
    url = f"https://api.telegram.org/bot{_token()}/{method}"
    r = requests.post(url, json=payload or {}, timeout=timeout)
    return r.json()


def safe_api(method, payload=None, timeout=60):
    try:
        return api(method, payload, timeout=timeout)
    except Exception as e:
        print("api error:", method, e, flush=True)
        return {"ok": False}


def send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text}
    if kb:
        p["reply_markup"] = kb
    return safe_api("sendMessage", p)


def answer(qid, text=None):
    p = {"callback_query_id": qid}
    if text:
        p["text"] = text
    return safe_api("answerCallbackQuery", p)


def btn(text, data=None, url=None, style=None):
    b = {"text": text}
    if url:
        b["url"] = url
    else:
        b["callback_data"] = data
    if style:
        b["style"] = style
    return b


def ikb(rows):
    return {"inline_keyboard": rows}


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
    except Exception:
        pass


def track_user(uid):
    users = load_json(USERS_PATH, [])
    if uid not in users:
        users.append(uid)
        save_json(USERS_PATH, users)


def is_owner(uid):
    return uid in OWNER_IDS


# ------------------------------------------------------------------ tor (YouTube route on hosted runs)
TOR_PROXY = "socks5h://127.0.0.1:9050"


def _tor_alive():
    try:
        with socket.create_connection(("127.0.0.1", 9050), timeout=2):
            return True
    except Exception:
        return False


def _ensure_tor():
    if _tor_alive():
        return
    torbin = None
    for cand in ("/usr/bin/tor", "/usr/sbin/tor", "tor"):
        try:
            r = subprocess.run(["which", cand] if cand == "tor" else ["true"], capture_output=True)
            if cand == "tor" and r.returncode == 0:
                torbin = "tor"
            elif cand != "tor" and os.path.exists(cand):
                torbin = cand
        except Exception:
            pass
        if torbin:
            break
    if not torbin:
        print("tor: no binary found, YouTube route is direct", flush=True)
        return
    try:
        torrc = os.path.join(BASE_DIR, "torrc.runtime")
        with open(torrc, "w") as fh:
            fh.write("SocksPort 9050\nDataDirectory %s\n" % os.path.join(BASE_DIR, "tor-data"))
        subprocess.Popen([torbin, "-f", torrc], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(20):
            if _tor_alive():
                print("tor: up", flush=True)
                return
            time.sleep(1)
        print("tor: did not come up in time", flush=True)
    except Exception as e:
        print("tor start error:", e, flush=True)


# ------------------------------------------------------------------ yt-dlp
def _ytdlp_base():
    if os.path.exists("/usr/local/bin/yt-dlp"):
        return ["/usr/local/bin/yt-dlp"]
    return [sys.executable, "-m", "yt_dlp"]


def _ytdlp_args():
    args = ["--no-warnings", "--no-playlist"]
    if _tor_alive():
        args += ["--proxy", TOR_PROXY]
    return args


SEARCHES = {}  # uid -> list of {id, title, duration}


def search_tracks(query):
    cmd = _ytdlp_base() + _ytdlp_args() + ["-J", "--flat-playlist", f"ytsearch5:{query}"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    data = json.loads(r.stdout)
    out = []
    for e in data.get("entries", []):
        if e.get("id"):
            out.append({"id": e["id"], "title": (e.get("title") or "بدون عنوان")[:60],
                        "duration": e.get("duration") or 0})
    return out


def _fmt_dur(sec):
    if not sec:
        return ""
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


def download_audio(vid):
    cache = load_json(CACHE_PATH, {})
    if vid in cache:
        return ("cache", cache[vid])
    out_tmpl = os.path.join(DL_DIR, f"{vid}.%(ext)s")
    cmd = (_ytdlp_base() + _ytdlp_args() +
           ["-f", "bestaudio[ext=m4a]/bestaudio/best", "--max-filesize", "45M",
            "-o", out_tmpl, f"https://www.youtube.com/watch?v={vid}"])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    files = [f for f in glob.glob(os.path.join(DL_DIR, vid + ".*")) if os.path.getsize(f) > 0]
    if not files:
        print("dl fail:", vid, (r.stderr or "")[-300:], flush=True)
        return (None, None)
    path = files[0]
    if os.path.getsize(path) > MAX_BYTES:
        os.remove(path)
        return ("big", None)
    return ("file", path)


def send_track(chat_id, entry):
    kind, val = download_audio(entry["id"])
    if kind == "cache":
        safe_api("sendAudio", {"chat_id": chat_id, "audio": val})
        return True
    if kind == "big":
        send(chat_id, "• الأغنية كبيرة بزاف على تيليغرام (أكثر من 45MB) — جرب نسخة أخرى")
        return False
    if kind != "file":
        send(chat_id, "• ما قدرتش نحمّل هذي الأغنية — جرب أخرى")
        return False
    title = entry["title"]
    performer = ""
    if " - " in title:
        performer, title = [x.strip() for x in title.split(" - ", 1)]
    try:
        with open(val, "rb") as fh:
            r = requests.post(f"https://api.telegram.org/bot{_token()}/sendAudio",
                              data={"chat_id": chat_id, "title": title[:60],
                                    "performer": performer[:60], "duration": entry.get("duration") or 0},
                              files={"audio": fh}, timeout=300)
        res = r.json()
        if res.get("ok"):
            fid = res["result"]["audio"]["file_id"]
            cache = load_json(CACHE_PATH, {})
            cache[entry["id"]] = fid
            if len(cache) > 500:
                cache = dict(list(cache.items())[-500:])
            save_json(CACHE_PATH, cache)
            return True
        print("sendAudio fail:", str(res)[:200], flush=True)
        return False
    finally:
        try:
            os.remove(val)
        except Exception:
            pass


# ------------------------------------------------------------------ handlers
_LAST_START = {}


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id")
    if msg["chat"]["type"] != "private":
        return  # v1: private chats only
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if text.startswith("/start"):
        now = time.time()
        if now - _LAST_START.get(chat_id, 0) < 5:
            return
        _LAST_START[chat_id] = now
        track_user(uid)
        send(chat_id, WELCOME)
        return
    if text.startswith("/admin"):
        if is_owner(uid):
            users = load_json(USERS_PATH, [])
            cache = load_json(CACHE_PATH, {})
            send(chat_id, f"🛠 لوحة تحكم بوت الميوزك\n👥 المستخدمين: {len(users)}\n🎵 أغاني محفوظة: {len(cache)}\n• Tor: {'حي' if _tor_alive() else 'طافي'}")
        else:
            send(chat_id, "⛔ لوحة التحكم خاصة بصاحب البوت.")
        return
    if text.startswith("/"):
        return
    track_user(uid)
    send(chat_id, "🔎 راني نبحث…")
    try:
        results = search_tracks(text)
    except Exception as e:
        print("search fail:", e, flush=True)
        results = []
    if not results:
        send(chat_id, "• ما لقيت والو — جرب اسم أغنية آخر")
        return
    SEARCHES[uid] = results
    rows = []
    for i, e in enumerate(results):
        d = _fmt_dur(e["duration"])
        rows.append([btn(f"🎵 {e['title']}" + (f" • {d}" if d else ""), f"dl:{i}")])
    send(chat_id, "• اختر الأغنية:", ikb(rows))


def handle_callback(q):
    msg = q.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    uid = q.get("from", {}).get("id")
    data = q.get("data") or ""
    if data.startswith("dl:") and chat_id:
        try:
            idx = int(data.split(":", 1)[1])
            entry = SEARCHES.get(uid, [])[idx]
        except Exception:
            answer(q["id"], "• انتهت نتائج البحث — ابحث من جديد")
            return
        answer(q["id"], "⏳ راني نحمّل…")
        threading.Thread(target=send_track, args=(chat_id, entry), daemon=True).start()
        return
    answer(q["id"])


# ------------------------------------------------------------------ main
def _health_server():
    port = os.environ.get("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    threading.Thread(target=HTTPServer(("0.0.0.0", int(port)), H).serve_forever, daemon=True).start()


def main():
    me = None
    for _try in range(12):
        try:
            r = api("getMe")
            if r.get("ok"):
                me = r
                break
        except Exception:
            pass
        time.sleep(5)
    print(f"@{me['result']['username']} — {BOT_NAME} polling…", flush=True)
    safe_api("setMyCommands", {"commands": [{"command": "start", "description": "Start the bot"}]})
    _health_server()
    threading.Thread(target=_ensure_tor, daemon=True).start()
    offset = 0
    try:
        offset = int(load_json(OFFSET_PATH, {}).get("offset", 0))
    except Exception:
        offset = 0
    seen = set()
    while True:
        try:
            res = api("getUpdates", {"offset": offset, "timeout": 30,
                                     "allowed_updates": ["message", "callback_query"]}, timeout=40)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                if upd["update_id"] in seen:
                    continue
                seen.add(upd["update_id"])
                if len(seen) > 1000:
                    seen = {u for u in seen if u >= offset - 500}
                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception as e:
                    print("handler error:", e, flush=True)
            save_json(OFFSET_PATH, {"offset": offset})
        except Exception as e:
            print("poll error:", e, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
