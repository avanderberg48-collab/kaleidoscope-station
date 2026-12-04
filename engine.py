#!/usr/bin/env python3
"""Kaleidoscope Online - live radio station for blind people, South Africa and overseas.
Endless MP3 stream + accessible landing page + DJ features:
live microphone injection, skip, shuffle, play-next queue. Port 8000."""
import os, random, json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RADIO = os.environ.get("RADIO_DIR", "/home/user/radio")
MUSIC = RADIO + "/music"
LIVE = RADIO + "/live"
INCOMING = RADIO + "/incoming"
NP = RADIO + "/nowplaying.txt"
MODE = RADIO + "/mode.json"      # {"shuffle": 1}
SKIPF = RADIO + "/skip.flag"
NEXTQ = RADIO + "/next.txt"
PLAYNOWF = RADIO + "/playnow.txt"   # DJ pressed "play now": jump to this song immediately
DROPS = RADIO + "/drops"           # voice notes recorded in the DJ app, played once
DROPQ = RADIO + "/drops.txt"       # queue: one filename per line
SCHED = RADIO + "/sched.json"
BREAKF = RADIO + "/break.json"
STORYF = RADIO + "/story.json"
PROGF = RADIO + "/programs.json"
BREAKD = RADIO + "/.break_done"      # one filename per line, played next
STATION = {"name": "Kaleidoscope Online", "tagline": "Radio for blind people, in South Africa and overseas"}
PHONE_ONLY = os.environ.get("PHONE_ONLY", "1") == "1"   # the DJ's phone is the only source
# 24 Nov 2026: HYBRID mode - the station plays its own music and programmes, and the
# DJ's phone takes over the moment it comes online. When the phone stops: 60 seconds of
# silence, then the station music comes back by itself.
HYBRID = os.environ.get("HYBRID", "1") == "1"
if HYBRID:
    PHONE_ONLY = False
PHONE_END_TS = [0.0]     # when the phone last stopped sending audio
PHONE_WAS_LIVE = [False]  # was the DJ live just before this moment
for d in (MUSIC, LIVE, INCOMING, BREAKD, DROPS):
    os.makedirs(d, exist_ok=True)

lock = threading.Lock()
now_playing = {"song": "Kaleidoscope Online - starting", "listeners": 0}

# ---------------- shared broadcast (one encoder, many listeners) ----------------
import queue as _PQUEUE

class _Client:
    __slots__ = ("q", "dead")
    def __init__(self):
        self.q = _PQUEUE.Queue(maxsize=4)
        self.dead = False

CLIENTS = set()
CLIENTS_LOCK = threading.Lock()

def client_count():
    with CLIENTS_LOCK:
        return sum(1 for c in CLIENTS if not c.dead)

def broadcast(data):
    """Push one chunk to every listener. Dead/slow clients are dropped, never block others."""
    dead = []
    with CLIENTS_LOCK:
        for c in CLIENTS:
            if c.dead:
                dead.append(c); continue
            try:
                c.q.put_nowait(data)
            except _PQUEUE.Full:
                c.dead = True; dead.append(c)
        for c in dead:
            CLIENTS.discard(c)

def dj_on_air():
    """True while the DJ's phone is actually broadcasting (live audio or a recent pause)."""
    try:
        mode, at = phone_state()
        return bool(at) and (time.time() - at) < 150
    except Exception:
        return False

def drop_all_clients():
    """Disconnect every listener. Used when the DJ is off air so no data is sent at all."""
    with CLIENTS_LOCK:
        for c in list(CLIENTS):
            c.dead = True
            try:
                while True:
                    c.q.get_nowait()
            except Exception:
                pass
        CLIENTS.clear()
    with lock:
        now_playing["listeners"] = 0

def paced_broadcast(data, br, burst):
    broadcast(data)
    if burst[0] > 0:
        burst[0] -= len(data)
    else:
        time.sleep(len(data) * 8.0 / br * 0.94)


def pretty(s):
    return (s[:-4].replace("xmas_", "").replace("gsp_EN_", "").replace("gsp_AF_", "")
            .replace("prog_", "").replace("stryd_", "").replace("id_", "")
            .replace("gsp_", "").replace("_", " ").strip())

def save_np():
    try:
        with open(NP, "w") as f:
            f.write(now_playing["song"])
    except Exception:
        pass

_br_cache = {}
def bitrate_of(path):
    try:
        if path in _br_cache and _br_cache.get(path + "_size") == os.path.getsize(path):
            return _br_cache[path]
        with open(path, "rb") as f:
            data = f.read(65536)
        start = 0
        if data[:3] == b"ID3":
            try:
                size = ((data[6] & 0x7f) << 21) | ((data[7] & 0x7f) << 14) | ((data[8] & 0x7f) << 7) | (data[9] & 0x7f)
                start = 10 + size
            except Exception:
                start = 0
        # raw WAV from a phone microphone: work out the bitrate from the fmt chunk
        if data[:4] == b"RIFF":
            try:
                ch = int.from_bytes(data[22:24], "little") or 1
                rate = int.from_bytes(data[24:28], "little") or 16000
                bits = int.from_bytes(data[34:36], "little") or 16
                return ch * rate * bits
            except Exception:
                return 256000
        i = data.find(b"\xff\xfb", start)
        if i < 0:
            i = data.find(b"\xff\xfa", start)
        if i < 0 or i + 4 > len(data):
            return 128000
        table = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
        br = table[(data[i + 2] >> 4) & 0x0F] * 1000
        if br == 0:
            return 128000
        _br_cache[path] = br
        _br_cache[path + "_size"] = os.path.getsize(path)
        return br
    except Exception:
        return 128000

MANIFEST_URL = os.environ.get("MANIFEST_URL",
    "https://github.com/avanderberg48-collab/mandy-radio-library/releases/download/library/station_music.json")
MANI = {"map": {}, "loaded": 0}
import urllib.request as _U


def manifest(force=False):
    """name -> public mp3 url, refreshed every 15 minutes (no token needed)."""
    if not force and MANI["map"] and time.time() - MANI["loaded"] < 900:
        return MANI["map"]
    try:
        d = json.load(_U.urlopen(MANIFEST_URL, timeout=60))
        mp = {}
        for s in d.get("songs", []):
            n = s.get("name")
            u = s.get("url")
            if n and u:
                mp[n] = u
        if mp:
            MANI["map"] = mp
            MANI["loaded"] = time.time()
    except Exception as e:
        blog("manifest error %s" % str(e)[:80])
    return MANI["map"]


class RemoteFile:
    """A song opened straight from the public GitHub link, with seek for mic holds."""

    def __init__(self, url):
        self.url = url
        self.pos = 0
        self.r = _U.urlopen(url, timeout=90)

    def read(self, n):
        d = self.r.read(n)
        self.pos += len(d or b"")
        return d

    def tell(self):
        return self.pos

    def seek(self, p):
        try:
            self.r.close()
        except Exception:
            pass
        self.r = _U.urlopen(self.url, timeout=90)
        left = p
        while left > 0:
            chunk = self.r.read(min(262144, left))
            if not chunk:
                break
            left -= len(chunk)
        self.pos = p - left

    def close(self):
        try:
            self.r.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def open_media(name):
    p = os.path.join(MUSIC, name)
    if os.path.exists(p) and os.path.getsize(p) > 1000:
        return open(p, "rb")
    u = manifest().get(name)
    if not u:
        raise IOError("not found: " + name)
    return RemoteFile(u)


def library():
    try:
        local = [f for f in os.listdir(MUSIC) if f.lower().endswith(".mp3") and not f.endswith(".mp3.part")]
        names = set(local) | set(manifest().keys())
        return sorted(x for x in names if not x.startswith("silence"))
    except Exception:
        return []

def live_files():
    try:
        return [os.path.join(LIVE, f) for f in sorted(os.listdir(LIVE))
                if f.endswith(".mp3") or f.endswith(".wav")]
    except Exception:
        return []

START_TS = time.time()
PAUSEDF = RADIO + "/.paused"
LASTLIVE = RADIO + "/.lastlive"
SILENCE = MUSIC + "/silence.mp3"

def mic_programme(window=300):
    """True while the DJ's programme is running, allowing for gaps in the microphone."""
    return mic_recent(window)


def mic_recent(window=8):
    """True while the DJ's microphone has been sending audio in the last few seconds."""
    try:
        return (time.time() - os.path.getmtime(LASTLIVE)) < window
    except Exception:
        return False



# ---------- durable DJ hold: the music must never come back during a live programme ----------
_STATE_URL = "https://superagent-269bfe30.base44.app/functions/stationPlaylists"
_dj_last = {"on": None, "at": 0.0}


def _dj_state(timeout=5):
    try:
        req = _U.Request(_STATE_URL, data=json.dumps({"action": "djstate"}).encode(),
                         headers={"Content-Type": "application/json"})
        js = json.loads(_U.urlopen(req, timeout=timeout).read())
        return bool(js.get("hold")), str(js.get("ts") or "")
    except Exception:
        return None, ""


def _dj_push(on):
    """Remember the hold in the cloud database, so a restart cannot leak music."""
    on = bool(on)
    now = time.time()
    if _dj_last["on"] == on and (now - _dj_last["at"]) < 30:
        return
    _dj_last["on"] = on
    _dj_last["at"] = now

    def run():
        try:
            req = _U.Request(_STATE_URL, data=json.dumps({"action": "djhold", "on": on}).encode(),
                             headers={"Content-Type": "application/json"})
            _U.urlopen(req, timeout=8).read()
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def _dj_restore():
    """Called once at start-up: if a hold was set recently, honour it again."""
    hold, ts = _dj_state()
    if not hold or not ts:
        return False
    try:
        age = time.time() - time.mktime(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except Exception:
        age = 0
    if age < 0 or age > 1800:
        return False
    try:
        open(PAUSEDF, "w").close()
    except Exception:
        return False
    return True

def music_paused():
    try:
        return os.path.exists(PAUSEDF)
    except Exception:
        return False

def make_silence():
    if not os.path.exists(SILENCE) or os.path.getsize(SILENCE) < 2000:
        try:
            import subprocess
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                           "-i", "anullsrc=r=44100:cl=stereo", "-t", "10",
                           "-b:a", "128k", SILENCE], capture_output=True)
        except Exception:
            pass

def take_skip():
    try:
        if os.path.exists(SKIPF):
            os.remove(SKIPF)
            return True
    except Exception:
        pass
    return False

def radio_mode():
    try:
        with open(MODE) as f:
            return json.load(f)
    except Exception:
        return {"shuffle": 1}

def sched_active():
    """Scheduled album blocks from sched.json.
    Legacy single block: {"prefix","start","until"} (one-time, epoch based).
    Weekly blocks: {"blocks":[{"prefix","days":[0-6 Mon-Sun],"start_h","end_h"}]} in SA local time.
    Returns the active prefix or None."""
    try:
        s = json.load(open(SCHED))
        if s.get("prefix") and float(s.get("start", 0)) <= time.time() < float(s.get("until", 0)):
            return str(s["prefix"])
        t = time.localtime(time.time() + 7200)  # SA local time (UTC+2)
        today = "%02d-%02d" % (t.tm_mon, t.tm_mday)
        for r in s.get("ranges", []):
            p = str(r.get("prefix", "")).strip()
            if not p:
                continue
            start = str(r.get("from", "01-01"))
            end = str(r.get("to", "12-31"))
            inside = (start <= today <= end) if start <= end else (today >= start or today <= end)
            if inside and int(r.get("start_h", 0)) <= t.tm_hour < int(r.get("end_h", 24)):
                return p
        for b in s.get("blocks", []):
            days = b.get("days")
            if days is not None and t.tm_wday not in days:
                continue
            if int(b.get("start_h", 0)) <= t.tm_hour < int(b.get("end_h", 24)):
                p = str(b.get("prefix", "")).strip()
                if p:
                    return p
    except Exception:
        pass
    return None

BREAKLOG = RADIO + "/break.log"


def blog(msg):
    """Append a line to the break log (kept small: last 400 lines)."""
    try:
        with open(BREAKLOG, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        try:
            lines = open(BREAKLOG).read().splitlines()
            if len(lines) > 400:
                with open(BREAKLOG, "w") as f:
                    f.write("\n".join(lines[-300:]) + "\n")
        except Exception:
            pass
    except Exception:
        pass


def take_break():
    """Scheduled one-time breaks (story/programs): {"breaks":[{"at","files"},...]}.
    Each break plays once per machine within a 30-min window after its time."""
    try:
        b = json.load(open(BREAKF))
        breaks = b.get("breaks") if isinstance(b, dict) else None
        if not breaks and b.get("at"):
            breaks = [b]  # old single-break format
        now = time.time()
        lib = set(library())
        for i, br in enumerate(breaks or []):
            at = float(br.get("at", 0))
            files = br.get("files") or []
            mk = "%s_%d_%d" % (BREAKD, i, int(at))
            if files and at <= now < at + 1800 and not os.path.exists(mk):
                open(mk, "w").write(str(now))
                return [f for f in files if f in lib]

    except Exception:
        pass
    # daily weekday story
    try:
        st = story_due()
        if st:
            mk, fname = st
            lib = set(library())
            if fname in lib:
                open(mk, 'w').write(str(time.time()))
                blog("STORY_PLAY " + fname)
                return [fname]
            else:
                blog("STORY_WAIT file not in library yet: " + fname + " (library=" + str(len(lib)) + ")")
    except Exception as e:
        blog("STORY_ERROR " + str(e)[:120])
    # recurring daily programs
    try:
        pr = programs_due() or []
        if pr:
            blog("PROGRAM_PLAY " + ",".join(pr))
        return pr
    except Exception as e:
        blog("PROGRAM_ERROR " + str(e)[:120])
    return []

def story_due():
    """Daily weekday story: episode derived from the calendar (survives machine swaps).
    story.json: {"start","base","hour","prefix"} - plays between :00 and :25 of the hour."""
    try:
        import datetime
        s = json.load(open(STORYF))
        t = time.localtime(time.time() + 7200)  # station hours are South Africa (UTC+2)
        hour = int(s.get("hour", 11))
        if t.tm_wday > 4 or t.tm_hour != hour or t.tm_min >= 45:
            return None
        start = datetime.date.fromisoformat(str(s.get("start", "2026-10-27")))
        today = datetime.date(t.tm_year, t.tm_mon, t.tm_mday)
        if today < start:
            return None
        ep = int(s.get("base", 2))
        one = datetime.timedelta(days=1)
        d = start
        while d < today:
            d += one
            if d.weekday() < 5:
                ep += 1
        fname = "%s%d.mp3" % (str(s.get("prefix", "stryd_Die_Bankroof_Afl_")), ep)
        mk = "%s_story_%s_%d" % (BREAKD, str(today), ep)
        if os.path.exists(mk):
            return None
        return mk, fname
    except Exception:
        return None


def programs_due():
    """Recurring daily programs (programs.json: {"programs":[{"hour","file"}]}).
    Play between :00 and :25 of the hour, once per day per program."""
    try:
        p = json.load(open(PROGF))
        t = time.localtime(time.time() + 7200)  # station hours are South Africa (UTC+2)
        today = "%d-%02d-%02d" % (t.tm_year, t.tm_mon, t.tm_mday)
        lib = set(library())
        out = []
        for pr in p.get("programs", []):
            if t.tm_hour != int(pr.get("hour", 0)) or t.tm_min >= 25:
                continue
            f = str(pr.get("file", ""))
            mk = "%s_prog_%s_%s" % (BREAKD, f[:24], today)
            if not f or f not in lib or os.path.exists(mk):
                continue
            open(mk, "w").write(str(time.time()))
            out.append(f)
        return out
    except Exception:
        return []


# ---------- hourly news bulletins (weekdays, Afrikaans then English) ----------
NEWS_HOURS = [6, 7, 8, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]

def _sast():
    return time.localtime(time.time() + 7200)

def news_file(hour):
    return "prog_news_%02d.mp3" % int(hour)

def news_due():
    """Play this hour's bulletin once a day, weekdays, in the first 25 minutes."""
    try:
        t = _sast()
        if t.tm_wday >= 5 or t.tm_hour not in NEWS_HOURS or t.tm_min >= 25:
            return []
        f = news_file(t.tm_hour)
        if f not in set(library()):
            return []
        mk = "%s_news_%s_%d-%02d-%02d" % (BREAKD, f, t.tm_year, t.tm_mon, t.tm_mday)
        if os.path.exists(mk):
            return []
        open(mk, "w").write(str(time.time()))
        blog("NEWS_PLAY " + f)
        return [f]
    except Exception as e:
        blog("NEWS_DUE_ERROR " + str(e)[:120])
        return []

def _ssl_ctx(strict=True):
    """'n TLS-konteks wat certifi gebruik as dit daar is, of verslap as 'n webwerf se ketting onvolledig is."""
    import ssl
    if strict:
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _fetch(u, timeout=25, data=None):
    """Lees 'n publieke web-adres. As die sertifikaatketting van die webwerf onvolledig is,
    probeer ons eers met certifi en dan verslap, sodat die nuus nie heeltemal uitbly nie."""
    import urllib.error as _UE
    req = _U.Request(u, data=data, headers={"User-Agent": "Mozilla/5.0"})
    last = None
    for strict in (True, False):
        try:
            with _U.urlopen(req, timeout=timeout, context=_ssl_ctx(strict)) as r:
                return r.read()
        except Exception as e:
            last = e
            msg = str(e).lower()
            if "certificate" not in msg and "ssl" not in msg:
                break
    blog("FETCH_ERROR %s %s" % (u[:70], str(last)[:90]))
    raise last if last is not None else RuntimeError("fetch failed")


def _rss(u, limit):
    import re as _r, html as _h
    try:
        raw = _fetch(u, timeout=25).decode("utf-8", "replace")
    except Exception:
        return []
    out = []
    for it in _r.findall(r"<item>(.*?)</item>", raw, _r.S)[:12]:
        tt = _r.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", it, _r.S)
        dd = _r.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", it, _r.S)
        if not tt:
            continue
        title = _h.unescape(_r.sub("<[^>]+>", "", tt.group(1))).strip()
        desc = _h.unescape(_r.sub("<[^>]+>", "", dd.group(1))) if dd else ""
        desc = _r.sub(r"\s+", " ", desc).strip()
        out.append((title, desc))
        if len(out) >= limit:
            break
    return out

def _weather():
    city = os.environ.get("WEATHER_CITY", "Johannesburg")
    lat = os.environ.get("WEATHER_LAT", "-26.2041")
    lon = os.environ.get("WEATHER_LON", "28.0473")
    u = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
         "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
         "&timezone=Africa%%2FJohannesburg&forecast_days=2" % (lat, lon))
    w = json.loads(_fetch(u, timeout=25).decode())
    d = w["daily"]
    return (city, round(d["temperature_2m_max"][0]), round(d["temperature_2m_min"][0]),
            int(d["precipitation_probability_max"][0] or 0),
            round(d["temperature_2m_max"][1]), round(d["temperature_2m_min"][1]))

def _news_en_text():
    stories = []
    for feed, lim in (("https://www.sabcnews.com/sabcnews/feed/", 4),
                      ("https://www.iol.co.za/rss?l=news", 3)):
        try:
            stories += _rss(feed, lim)
        except Exception as e:
            blog("NEWS_FEED_ERROR %s %s" % (feed[:40], str(e)[:80]))
    if not stories:
        raise RuntimeError("no news stories available")
    t = _sast()
    en_days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    en_months = ["January", "February", "March", "April", "May", "June", "July",
                 "August", "September", "October", "November", "December"]
    parts = ["Kaleidoscope News. Good day, this is your news bulletin for %s, the %d %s."
             % (en_days[t.tm_wday], t.tm_mday, en_months[t.tm_mon - 1])]
    for title, desc in stories:
        first = desc.split(". ")[0].strip().rstrip(".")
        parts.append(title + ". " + first + "." if first and first.lower() != title.lower() else title + ".")
    try:
        c, mx, mn, rain, mx2, mn2 = _weather()
        parts.append("Weather. In %s today, a high of %d and a low of %d, with a %d percent chance of rain. "
                     "Tomorrow, a high of %d and a low of %d." % (c, mx, mn, rain, mx2, mn2))
    except Exception as e:
        blog("NEWS_WEATHER_ERROR " + str(e)[:100])
    parts.append("That was the Kaleidoscope news. Stay with us.")
    return " ".join(parts)

def _split_text(text, size=1400):
    import re as _r
    out, cur = [], ""
    for s in _r.split(r"(?<=[.!?])\s+", text):
        if len(cur) + len(s) < size:
            cur += (" " if cur else "") + s
        else:
            if cur:
                out.append(cur)
            cur = s
    if cur:
        out.append(cur)
    return out

def _to_afrikaans(text):
    import urllib.parse as _up
    parts = []
    for c in _split_text(text):
        for _try in range(4):
            try:
                data = _up.urlencode({"client": "gtx", "sl": "en", "tl": "af", "dt": "t", "q": c}).encode()
                r = _fetch("https://translate.googleapis.com/translate_a/single", timeout=40, data=data)
                j = json.loads(r.decode())
                parts.append("".join(p[0] for p in j[0] if p[0]))
                break
            except Exception:
                time.sleep(4)
    return " ".join(parts)

def _tts(text, voice, path, rate="0%"):
    import subprocess
    txt = RADIO + "/.tts_src.txt"
    with open(txt, "w") as f:
        f.write(text)
    subprocess.run(["python3", "-m", "edge_tts", "--voice", voice, "--rate=" + rate,
                    "--file", txt, "--write-media", path], timeout=600, check=True)


POOL_URL = os.environ.get("VOICE_POOL_URL", "https://superagent-269bfe30.base44.app/functions/voicePool")

def pool_tts(text, voice, lang, path):
    """Speak with one of Adrian's own Fish Audio voices (the voicePool function)."""
    import urllib.parse as _up
    q = _up.urlencode({"text": text, "voice": voice, "lang": lang})
    r = _U.urlopen(POOL_URL + "?" + q, timeout=240)
    data = r.read()
    if len(data) < 2000:
        raise RuntimeError("pool audio too small")
    with open(path, "wb") as f:
        f.write(data)

def say_text(text, kind, path, fallback_voice, fallback_rate="0%"):
    """POOL_TTS: kind is af-news, en-news, book or space. Falls back to edge-tts."""
    pick = {"af-news": ("af-annalene", "af"), "en-news": ("en-radio", "en"),
            "book": ("af-annalene", "af"), "space": ("af-jeugdig", "af"),
            "story": ("af-manlik-3", "af")}.get(kind, ("af-annalene", "af"))
    try:
        pool_tts(text, pick[0], pick[1], path)
        blog("POOL_TTS_OK %s %s" % (kind, pick[0]))
        return
    except Exception as e:
        blog("POOL_TTS_FALLBACK %s %s" % (kind, str(e)[:80]))
    _tts(text, fallback_voice, path, fallback_rate)

def make_bulletin(hour):
    """Build the Afrikaans and English bulletin and store it as this hour's file."""
    name = news_file(hour)
    dest = os.path.join(MUSIC, name)
    tmp = RADIO + "/incoming/_news"
    os.makedirs(tmp, exist_ok=True)
    en = _news_en_text()
    af = _to_afrikaans(en)
    af = af.replace("Kaleidoskoop Nuus", "Kaleidoscope Nuus").replace("Kaleidoscope-nuus", "Kaleidoscope Nuus")
    enp = tmp + "/en.mp3"
    afp = tmp + "/af.mp3"
    say_text(af, "af-news", afp, "af-ZA-AdriNeural", "-2%")
    say_text(en, "en-news", enp, "en-ZA-LeahNeural", "+2%")
    import subprocess
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", afp, "-i", enp,
                    "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[o]", "-map", "[o]",
                    "-c:a", "libmp3lame", "-b:a", "64k", dest + ".tmp.mp3"], timeout=600, check=True)
    os.replace(dest + ".tmp.mp3", dest)
    try:
        publish_song(name)
    except Exception as e:
        blog("NEWS_PUBLISH_ERROR " + str(e)[:100])
    blog("NEWS_BUILT " + name)

def news_worker():
    """Fifty minutes past each weekday hour, prepare the next hour's bulletin."""
    while True:
        try:
            t = _sast()
            nxt = (t.tm_hour + 1) % 24
            if t.tm_wday < 5 and t.tm_min >= 50 and nxt in NEWS_HOURS:
                mk = "%s_newsgen_%d_%d-%02d-%02d_%02d" % (BREAKD, 0, t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour)
                if not os.path.exists(mk):
                    open(mk, "w").write(str(time.time()))
                    make_bulletin(nxt)
        except Exception as e:
            blog("NEWS_GEN_ERROR " + str(e)[:150])
        time.sleep(60)

def filter_program(songs):
    """During a scheduled program (e.g. gospel), play only matching songs."""
    m = radio_mode()
    only = str(m.get("only", "") or "")
    until = float(m.get("until", 0) or 0)
    if only and time.time() < until:
        return [s for s in songs if s.startswith(only)], only, until
    return songs, "", 0

def take_playnow():
    """A song the DJ told the station to play right now (it interrupts the current song)."""
    try:
        with open(PLAYNOWF) as f:
            nm = f.read().strip()
    except Exception:
        return None
    try:
        os.remove(PLAYNOWF)
    except Exception:
        pass
    if nm and nm in set(library()):
        return nm
    return None


def take_next_queue():
    try:
        with open(NEXTQ) as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception:
        return []
    try:
        open(NEXTQ, "w").close()
    except Exception:
        pass
    lib = set(library())
    return [l for l in lines if l in lib]

def phone_state():
    """What the DJ app last reported: playing, paused, mic or off."""
    try:
        with open(RADIO + "/phone_state.json") as f:
            j = json.load(f)
        return str(j.get("mode", "")), float(j.get("at", 0) or 0)
    except Exception:
        return "", 0.0


def take_drop():
    """A voice note the DJ recorded and sent: it plays once, right after the current song."""
    try:
        with open(DROPQ) as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception:
        return None
    if not lines:
        return None
    first, rest = lines[0], lines[1:]
    try:
        with open(DROPQ, "w") as f:
            f.write("\n".join(rest))
    except Exception:
        pass
    p = os.path.join(DROPS, first)
    return p if os.path.exists(p) else None


def queue_drop(name):
    try:
        with open(DROPQ, "a") as f:
            f.write(name + "\n")
        return True
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def page(self):
        return """<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kaleidoscope Online</title>
<style>
body{font-family:Verdana,sans-serif;background:#101828;color:#fff;text-align:center;padding:40px 16px}
h1{font-size:44px;color:#7ee0ff} .tag{font-size:22px;color:#ffd166;margin-bottom:30px}
button{font-size:30px;padding:26px 60px;border-radius:16px;border:none;background:#7ee0ff;color:#0a1120;font-weight:bold;cursor:pointer}
.np{font-size:20px;margin-top:24px;color:#cfe9ff}
</style></head><body>
<h1>Kaleidoscope Online</h1>
<p class="tag">Radio for blind people, in South Africa and overseas</p>
<button onclick="play()" aria-label="Play the radio">Play</button>
<p class="np" id="np">Loading...</p>
<audio id="au" autoplay></audio>
<script>
function play(){var a=document.getElementById('au');a.src='/stream';a.play().catch(()=>{});}
setInterval(function(){fetch('/np').then(r=>r.json()).then(d=>{document.getElementById('np').textContent='Now playing: '+d.song;}).catch(()=>{});},10000);
play();
</script></body></html>"""

    def _json(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    # ---------- remote control for cloud hosts (no shell access) ----------
    def do_POST(self):
        import base64 as _b64
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if u.path == "/phonestate":
            q = parse_qs(u.query)
            mode = (q.get("mode", [""])[0] or "")[:20]
            try:
                with open(RADIO + "/phone_state.json", "w") as f:
                    json.dump({"mode": mode, "at": time.time()}, f)
            except Exception:
                pass
            return self._json({"ok": 1, "mode": mode})
        if u.path == "/phonechunk":
            # live audio straight from the DJ's phone: one small MP3 slice at a time
            if body:
                nm = "pchunk_%013d.mp3" % int(time.time() * 1000)
                try:
                    with open(os.path.join(LIVE, nm), "wb") as f:
                        f.write(body)
                except Exception:
                    pass
            return self._json({"ok": 1, "pending": len(live_files())})
        if u.path == "/droplisteners":
            drop_all_clients()
            return self._json({"ok": 1, "listeners": 0})
        if u.path == "/phoneoff":
            for f in live_files():
                try: os.remove(f)
                except Exception: pass
            return self._json({"ok": 1})
        if u.path == "/voicedrop":
            q = parse_qs(u.query)
            name = (q.get("name", [""])[0] or "").strip()
            name = "".join(c for c in name if c.isalnum() or c in "._- ")[:80]
            if not name:
                name = "drop_%d.mp3" % int(time.time())
            if not name.lower().endswith((".mp3", ".m4a", ".aac", ".wav")):
                name += ".mp3"
            dest = os.path.join(DROPS, name)
            with open(dest, "wb") as f:
                f.write(body)
            ok = queue_drop(name)
            blog("VOICEDROP " + name + " " + str(len(body)))
            return self._json({"ok": 1 if ok else 0, "queued": name, "size": len(body),
                               "plays": "once, after the current song"})
        if u.path == "/upload":
            q = parse_qs(u.query)
            name = (q.get("name", ["upload.mp3"])[0] or "upload.mp3")
            name = "".join(c for c in name if c.isalnum() or c in "._- ")[:90]
            dest = os.path.join(INCOMING, name)
            with open(dest, "wb") as f:
                f.write(body)
            return self._json({"ok": 1, "saved": name, "size": len(body)})
        if u.path != "/ctl":
            self.send_response(404); self.end_headers(); return
        try:
            j = json.loads(body.decode("utf-8", "replace") or "{}")
        except Exception:
            j = {}
        cmd = str(j.get("cmd", ""))
        try:
            if cmd == "pause":
                open(PAUSEDF, "w").close()
                _dj_push(True)
            elif cmd == "resume":
                _dj_push(False)
                for f in (PAUSEDF, RADIO + "/.lastlive"):
                    try: os.remove(f)
                    except Exception: pass
            elif cmd == "skip":
                open(SKIPF, "w").close()
            elif cmd == "shuffle":
                with open(MODE, "w") as f:
                    json.dump({"shuffle": 1 if j.get("on") else 0}, f)
            elif cmd == "program":
                hours = max(0.25, min(12.0, float(j.get("hours") or 4)))
                until = int(time.time() + hours * 3600)
                with open(MODE, "w") as f:
                    json.dump({"shuffle": 1, "only": "gsp_", "until": until}, f)
            elif cmd == "program_off":
                with open(MODE, "w") as f:
                    json.dump({"shuffle": 1}, f)
            elif cmd == "playnow":
                nm = "".join(c for c in str(j.get("name", "")) if c.isalnum() or c in " _.-").replace(" ", "_")
                if nm and nm in set(library()):
                    with open(PLAYNOWF, "w") as f:
                        f.write(nm)
                    open(SKIPF, "w").close()   # cut the current song at once
                    return self._json({"result": "PLAYNOW"})
                return self._json({"result": "MISSING"})
            elif cmd == "clearqueue":
                for f in (NEXTQ, PLAYNOWF, SKIPF):
                    try: os.remove(f)
                    except Exception: pass
                return self._json({"ok": 1, "result": "QUEUE_CLEARED"})
            elif cmd == "finishprogram":
                # the DJ is done: drop the hold, forget the queued program songs and carry on
                # with the normal station music
                for f in (PAUSEDF, NEXTQ, PLAYNOWF, SKIPF, RADIO + "/.lastlive"):
                    try: os.remove(f)
                    except Exception: pass
                try:
                    with open(MODE, "w") as f:
                        json.dump({"shuffle": 1}, f)
                except Exception:
                    pass
                return self._json({"ok": 1, "result": "PROGRAM_FINISHED"})
            elif cmd == "playnext":
                nm = "".join(c for c in str(j.get("name", "")) if c.isalnum() or c in " _.-").replace(" ", "_")
                if nm and nm in set(library()):
                    with open(NEXTQ, "a") as f:
                        f.write(nm + "\n")
                    return self._json({"result": "QUEUED"})
                return self._json({"result": "MISSING"})
            elif cmd == "sched":
                # read or replace the programme schedule (used by the DJ app and by Mandy)
                try:
                    if j.get("content") is not None:
                        with open(SCHED, "w") as f:
                            f.write(str(j.get("content")))
                    body = open(SCHED).read()
                except Exception:
                    body = ""
                return self._json({"ok": 1, "radio": RADIO, "sched": body,
                                   "active": sched_active()})
            elif cmd == "write":
                path = str(j.get("path", ""))
                if path.startswith(RADIO) and ".." not in path:
                    with open(path, "w") as f:
                        f.write(str(j.get("content", "")))
            elif cmd == "delete":
                name = str(j.get("name", "")).replace("/", "").replace("\\", "").strip()
                if not name:
                    return self._json({"ok": 0, "result": "NO_NAME"})
                gone = False
                p = os.path.join(MUSIC, name)
                try:
                    if os.path.exists(p):
                        os.remove(p)
                        gone = True
                except Exception as e:
                    blog("DELETE_LOCAL %s" % str(e)[:80])
                try:
                    unpublish_song(name)
                    gone = True
                except Exception as e:
                    blog("DELETE_PUB %s" % str(e)[:80])
                return self._json({"ok": 1, "result": "DELETE_OK" if gone else "DELETE_NOT_FOUND", "name": name})
            elif cmd == "news":
                hour = int(j.get("hour") or 0)
                if not hour:
                    hour = (_sast().tm_hour + 1) % 24
                try:
                    make_bulletin(hour)
                    return self._json({"ok": 1, "cmd": "news", "hour": hour})
                except Exception as e:
                    return self._json({"ok": 0, "cmd": "news", "error": str(e)[:200]})
            elif cmd == "upchunk":
                cid = "".join(c for c in str(j.get("id", "")) if c.isalnum() or c in "_-")[:40]
                seq = "".join(c for c in str(j.get("seq", "0")) if c.isdigit())[:6].zfill(6)
                data = _b64.b64decode(str(j.get("b64", "")))
                with open(os.path.join(INCOMING, "p_%s_%s.part" % (cid, seq)), "wb") as f:
                    f.write(data)
                return self._json({"ok": 1, "part": seq, "size": len(data)})
            elif cmd == "upend":
                return self._json(do_upend(j))
            else:
                return self._json({"ok": 0, "error": "unknown cmd"})
        except Exception as e:
            return self._json({"ok": 0, "error": str(e)[:200]})
        return self._json({"ok": 1, "cmd": cmd})

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        if self.path == "/" or self.path.startswith("/index"):
            b = self.page().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path == "/np":
            with lock:
                obj = {"song": now_playing["song"], "listeners": now_playing["listeners"],
                       "paused": music_paused(), "live": bool(live_files()),
                       "engine": "2026-12-04-news", "sched": sched_active() or ""}
            self._json(obj)
        elif self.path.startswith("/publish"):
            q = parse_qs(urlparse(self.path).query)
            nm = (q.get("name", [""])[0] or "").strip()
            nm = "".join(c for c in nm if c.isalnum() or c in "._- ")[:90]
            if not nm:
                return self._json({"ok": 0, "error": "no name"})
            publish_bg(nm)
            return self._json({"ok": 1, "queued": nm})
        elif self.path.startswith("/log"):
            try:
                lines = open(BREAKLOG, encoding="utf-8", errors="replace").read().splitlines()[-60:]
            except Exception:
                lines = []
            self._json({"now_sast": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 7200)),
                        "lines": lines})
        elif self.path == "/library":
            self._json({"station": STATION, "songs": library()})
        elif self.path == "/dj":
            m = radio_mode()
            only, until = str(m.get("only", "") or ""), float(m.get("until", 0) or 0)
            active = 1 if (only and time.time() < until) else 0
            self._json({"shuffle": 1 if m.get("shuffle", 1) else 0,
                        "program": only, "program_active": active,
                        "program_until": int(until),
                        "songs": library(),
                        "live_waiting": len(live_files()),
                        "listeners": now_playing["listeners"]})
        elif self.path.startswith("/stream"):
            # Off air: refuse the stream instead of sending endless silence, so a player
            # that keeps retrying costs almost nothing and the host can go to sleep.
            if PHONE_ONLY and not live_files() and not dj_on_air():
                body = b"Station offline - the DJ is not broadcasting"
                self.send_response(503)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            c = _Client()
            with CLIENTS_LOCK:
                CLIENTS.add(c)
            with lock:
                now_playing["listeners"] = client_count()
            try:
                self.wfile.flush()
                while not c.dead:
                    try:
                        d = c.q.get(timeout=30)
                    except Exception:
                        continue
                    self.wfile.write(d)
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                c.dead = True
                with CLIENTS_LOCK:
                    CLIENTS.discard(c)
                with lock:
                    now_playing["listeners"] = client_count()
        else:
            self.send_response(404)
            self.end_headers()

def _send_live(burst):
    """Play any waiting live mic chunks with absolute priority (station wide)."""
    while True:
        lf = live_files()
        if not lf:
            # 24 Nov 2026 HYBRID: remember that the DJ was live so the station can send
            # its one minute of silence before the music comes back.
            if HYBRID:
                PHONE_WAS_LIVE[0] = True
            return
        try:
            open(LASTLIVE, "w").close()
        except Exception:
            pass
        with lock:
            now_playing["song"] = "Live broadcast - microphone"
            save_np()
        for lv in lf:
            br = bitrate_of(lv)
            amount = max(2048, int(br / 4))
            with open(lv, "rb") as f:
                while True:
                    d = f.read(amount)
                    if not d:
                        break
                    paced_broadcast(d, br, burst)
            try:
                os.remove(lv)
            except Exception:
                pass


GHTAG = os.environ.get("GH_LIB_TAG", "library")
GHREPO = os.environ.get("GH_LIB_REPO", "avanderberg48-collab/mandy-radio-library")


def gh_api(url, data=None, ctype="application/json", method=None):
    """Tiny GitHub API helper (urllib only, works inside the free container)."""
    tok = os.environ.get("GITHUB_TOKEN", "")
    if not tok:
        raise RuntimeError("no token")
    h = {"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json",
         "User-Agent": "kaleidoscope-station"}
    if ctype:
        h["Content-Type"] = ctype
    r = _U.Request(url, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
    try:
        raw = _U.urlopen(r, timeout=180).read()
    except Exception:
        raise
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw[:200].decode("utf-8", "replace")}


def _assets_of(rel_id):
    """Every asset of a release (GitHub only returns 100 at a time)."""
    out = []
    page = 1
    while True:
        batch = gh_api("https://api.github.com/repos/%s/releases/%d/assets?per_page=100&page=%d"
                       % (GHREPO, rel_id, page))
        if not isinstance(batch, list) or not batch:
            break
        out += batch
        if len(batch) < 100:
            break
        page += 1
    return out


def _library_releases():
    rels = gh_api("https://api.github.com/repos/%s/releases?per_page=100" % GHREPO)
    libs = [r for r in rels if str(r.get("tag_name", "")).startswith(GHTAG)]
    libs.sort(key=lambda r: r.get("created_at", ""))
    return libs


def manifest_release():
    """The release that holds the public song list (station_music.json)."""
    for r in _library_releases():
        if r.get("tag_name") == GHTAG:
            return r["id"]
    libs = _library_releases()
    return libs[0]["id"] if libs else create_library_release()


def create_library_release():
    n = len(_library_releases()) + 1
    body = json.dumps({"tag_name": "%s%d" % (GHTAG, n),
                       "name": "Kaleidoscope library part %d" % n,
                       "body": "Extra room for the station library."}).encode()
    d = gh_api("https://api.github.com/repos/%s/releases" % GHREPO, data=body, method="POST")
    blog("NEW_LIBRARY_RELEASE %s" % d.get("tag_name"))
    return d["id"]


def release_id():
    """A library release that still has room for another song (GitHub caps one release at 1000)."""
    for r in reversed(_library_releases()):
        assets = _assets_of(r["id"])
        if len(assets) < 985:
            return r["id"], assets
    rel = create_library_release()
    return rel, []


PUB_LOCK = threading.Lock()


def publish_song(name):
    """Put a freshly uploaded song into the permanent public library and update the song list."""
    with PUB_LOCK:
        return _publish_song(name)


def unpublish_song(name):
    """Take one song out of the permanent public library and out of the song list."""
    with PUB_LOCK:
        rel, assets = release_id()
        for a in assets:
            if a.get("name") == name:
                gh_api("https://api.github.com/repos/%s/releases/assets/%d" % (GHREPO, a["id"]),
                       method="DELETE", ctype=None)
        try:
            cur = json.load(_U.urlopen(MANIFEST_URL + "?t=%d" % int(time.time()), timeout=90))
        except Exception:
            cur = {"songs": []}
        songs = [x for x in cur.get("songs", []) if x.get("name") != name]
        body = json.dumps({"songs": songs}).encode()
        for a in assets:
            if a.get("name") == "station_music.json":
                gh_api("https://api.github.com/repos/%s/releases/assets/%d" % (GHREPO, a["id"]),
                       method="DELETE", ctype=None)
        gh_api("https://uploads.github.com/repos/%s/releases/%d/assets?name=station_music.json"
               % (GHREPO, rel), data=body, ctype="application/json")
        MANI["loaded"] = 0
    return "ok"


def _publish_song(name):
    p = os.path.join(MUSIC, name)
    if not os.path.exists(p):
        return "missing"
    size = os.path.getsize(p)
    if size < 20000:
        return "too small"
    rel, assets = release_id()
    old = [a for a in assets if a.get("name") == name]
    for a in old:
        gh_api("https://api.github.com/repos/%s/releases/assets/%d" % (GHREPO, a["id"]), method="DELETE", ctype=None)
    url = ("https://uploads.github.com/repos/%s/releases/%d/assets?name=" % (GHREPO, rel)) + _U.quote(name)
    with open(p, "rb") as f:
        data = f.read()
    up = None
    for attempt in range(4):
        try:
            up = gh_api(url, data=data, ctype="audio/mpeg")
            break
        except Exception as e:
            blog("ASSET_RETRY %d %s %s" % (attempt + 1, name, str(e)[:60]))
            time.sleep(2 + attempt * 2)
            try:                                  # clear a half-created asset and try again
                rel2, assets2 = release_id()
                for a in assets2:
                    if a.get("name") == name:
                        gh_api("https://api.github.com/repos/%s/releases/assets/%d" % (GHREPO, a["id"]),
                               method="DELETE", ctype=None)
            except Exception:
                pass
    if up is None:
        raise RuntimeError("asset upload failed for " + name)
    song_url = up.get("browser_download_url") or ""
    # refresh the public song list so every listener can stream it
    try:
        cur = json.load(_U.urlopen(MANIFEST_URL + "?t=%d" % int(time.time()), timeout=90))
    except Exception:
        cur = {"songs": []}
    songs = [s for s in cur.get("songs", []) if s.get("name") != name]
    songs.append({"name": name, "url": song_url})
    songs.sort(key=lambda s: s.get("name", ""))
    body = json.dumps({"songs": songs}).encode()
    try:
        with open(os.path.join(RADIO, "music_index_backup.json"), "wb") as f:
            f.write(body)
    except Exception:
        pass
    mrel = manifest_release()
    for a in _assets_of(mrel):
        if a.get("name") == "station_music.json":
            gh_api("https://api.github.com/repos/%s/releases/assets/%d" % (GHREPO, a["id"]), method="DELETE", ctype=None)
    for attempt in range(3):
        try:
            gh_api("https://uploads.github.com/repos/%s/releases/%d/assets?name=station_music.json" % (GHREPO, mrel),
                   data=body, ctype="application/json")
            break
        except Exception as e:
            blog("MANIFEST_RETRY %d %s" % (attempt + 1, str(e)[:80]))
            time.sleep(3)
    MANI["loaded"] = 0
    try:
        check = json.load(_U.urlopen(MANIFEST_URL + "?t=%d" % int(time.time() + 1), timeout=90))
        if not any(x.get("name") == name for x in check.get("songs", [])):
            blog("PUBLISH_VERIFY_MISS " + name)
    except Exception:
        pass
    blog("PUBLISHED " + name)
    return "published"


def publish_bg(name):
    def go():
        try:
            publish_song(name)
        except Exception as e:
            blog("PUBLISH_ERROR %s %s" % (name, str(e)[:100]))
    threading.Thread(target=go, daemon=True).start()


def do_upend(j):
    """Finish an upload: join the parts, convert to mp3, drop it where it belongs."""
    import glob, shutil, subprocess
    asong = str(j.get("kind") == "mic")
    cid = "".join(c for c in str(j.get("id", "")) if c.isalnum() or c in "_-")[:40]
    if not cid:
        return {"error": "no id"}
    raw = "".join(c for c in str(j.get("name", "upload.mp3")) if c.isalnum() or c in "._- ")
    ext = (raw.lower().rsplit(".", 1)[-1] if "." in raw else "mp3")
    nm = raw.rsplit(".", 1)[0][:60].replace(" ", "_") or "upload"
    if j.get("kind") != "mic" and "jingle" in nm.lower() and not nm.startswith("id"):
        nm = "id_" + nm
    parts = sorted(glob.glob(os.path.join(INCOMING, "p_%s_*.part" % cid)))
    if not parts:
        return {"error": "no parts"}
    stamp = int(time.time() * 1000)
    tmp = os.path.join(INCOMING, "t_%s.dat" % cid)
    with open(tmp, "wb") as out:
        for pp in parts:
            with open(pp, "rb") as f:
                shutil.copyfileobj(f, out)
    if j.get("kind") == "mic":
        target = os.path.join(LIVE, "live_%d.mp3" % stamp)
    else:
        target = os.path.join(MUSIC, nm + ".mp3")
    ok = False
    if ext == "mp3":
        os.replace(tmp, target); ok = True
    else:
        try:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp, "-vn", "-map_metadata", "-1",
                            "-ar", "44100", "-ac", "2", "-b:a", "128k", target], check=True, timeout=120)
            os.remove(tmp); ok = True
        except Exception:
            try: os.replace(tmp, target); ok = True
            except Exception: pass
    for pp in parts:
        try: os.remove(pp)
        except Exception: pass
    if ok and j.get("kind") != "mic":
        publish_bg(os.path.basename(target))
    if j.get("kind") == "mic":
        lives = sorted(glob.glob(os.path.join(LIVE, "*.mp3")), key=os.path.getmtime)
        for old in lives[:-20]:
            try: os.remove(old)
            except Exception: pass
    return {"ok": 1 if ok else 0, "saved": os.path.basename(target), "result": "UPLOAD_OK" if ok else "UPLOAD_FAIL"}


def stream_silence(burst, seconds=0.6):
    """Send a short slice of silence so the stream stays alive without a gap."""
    try:
        make_silence()
        br = bitrate_of(SILENCE)
        slicebytes = max(2048, int(br / 16))
        left = max(1, int(seconds * 4))
        with open(SILENCE, "rb") as f:
            data = f.read(slicebytes * left)
        for i in range(0, len(data), slicebytes):
            paced_broadcast(data[i:i + slicebytes], br, burst)
    except Exception:
        time.sleep(0.2)


def producer_loop():
    """THE station: one thread reads the music and broadcasts to every listener."""
    burst = [32000]  # ~2s cushion: listeners (and the DJ app monitor) hear changes sooner
    last_ad = [""]
    jingle_i = [0]
    while True:
        # ---- HYBRID: the DJ's phone takes over the moment it comes online.
        # While the phone sends audio the listeners hear the phone and the title says so.
        # When the phone stops, the station sends 60 seconds of silence and then the
        # normal music and programmes come back on their own.
        if HYBRID:
            if live_files():
                PHONE_WAS_LIVE[0] = True
                PHONE_END_TS[0] = 0.0
                with lock:
                    if now_playing["song"] != "Live from the DJ's phone - the DJ is online":
                        now_playing["song"] = "Live from the DJ's phone - the DJ is online"
                        save_np()
                _send_live(burst)
                continue
            if PHONE_WAS_LIVE[0]:
                if not PHONE_END_TS[0]:
                    PHONE_END_TS[0] = time.time()
                    blog("PHONE_OFFLINE 60s silence")
                if time.time() - PHONE_END_TS[0] < 60:
                    label = "The DJ went offline - music is back in a moment"
                    with lock:
                        if now_playing["song"] != label:
                            now_playing["song"] = label
                            save_np()
                    stream_silence(burst, 0.6)
                    continue
                PHONE_WAS_LIVE[0] = False
                PHONE_END_TS[0] = 0.0
                blog("PHONE_OFFLINE music resumes")
        # ---- PHONE ONLY: the station is just the DJ's phone. No cloud music, no programmes.
        # On air only while the phone keeps sending audio; otherwise it says so and sends silence.
        if PHONE_ONLY:
            if live_files():
                with lock:
                    now_playing["song"] = "Live from the DJ's phone"
                    save_np()
                _send_live(burst)
            else:
                mode, at = phone_state()
                onair = bool(at) and (time.time() - at) < 150
                if onair:
                    label = "DJ is on air - music paused" if mode == "paused" else "DJ is on air - quiet"
                else:
                    label = "Station offline - the DJ is not broadcasting"
                with lock:
                    if now_playing["song"] != label:
                        now_playing["song"] = label
                        save_np()
                if not onair:
                    # Fully off air: send nothing. No silence stream means no bandwidth
                    # and no wake traffic, so the free host can sleep and stay inside its hours.
                    if client_count():
                        drop_all_clients()
                    time.sleep(2.0)
                    continue
                make_silence()
                try:
                    br = bitrate_of(SILENCE)
                    slicebytes = max(2048, int(br / 16))
                    with open(SILENCE, "rb") as f:
                        while True:
                            if live_files():
                                break
                            d = f.read(slicebytes)
                            if not d:
                                break
                            paced_broadcast(d, br, burst)
                except Exception:
                    time.sleep(0.5)
            continue
        # DJ hold mode: music paused, mic (if live) plays, silence otherwise.
        # mic_programme keeps a long talking programme safe through quiet gaps.
        if music_paused() or mic_programme() or (time.time() - START_TS) < 12:
            if live_files():
                _send_live(burst)
            else:
                make_silence()
                with lock:
                    now_playing["song"] = "Station paused - DJ hold"
                    save_np()
                # stream the hold-silence in small slices so a live microphone is picked up
                # within a fraction of a second instead of waiting for a whole file
                try:
                    br = bitrate_of(SILENCE)
                    slicebytes = max(2048, int(br / 16))  # about a quarter of a second
                    total = os.path.getsize(SILENCE)
                    pos = 0
                    while music_paused() or mic_programme() or (time.time() - START_TS) < 12:
                        if live_files():
                            _send_live(burst)
                            pos = 0
                            continue
                        if pos >= total:
                            pos = 0
                        with open(SILENCE, "rb") as f:
                            f.seek(pos)
                            d = f.read(slicebytes)
                        if not d:
                            pos = 0
                            continue
                        pos += len(d)
                        paced_broadcast(d, br, burst)
                except Exception:
                    pass
            continue
        songs = library()
        songs, prog_only, prog_until = filter_program(songs)
        schedp = sched_active()
        if schedp:
            block = [s for s in songs if s.startswith(schedp)]
            if block:
                songs = block
                prog_only = schedp
            else:
                # nothing filed under this program prefix: never leave the station silent
                blog("SCHED_EMPTY " + schedp)
                schedp = None
        if not songs:
            if live_files():
                _send_live(burst)
            time.sleep(0.5)
            continue
        ads = [s for s in songs if s.startswith("ad_") and "_station" not in s]
        # the talking station jingles, Afrikaans then English, played after every second song
        ids = sorted([s for s in songs if "_station" in s and s.startswith("ad_")])
        ids = ids or [s for s in songs if s.startswith("id")]
        queue = [s for s in songs if not s.startswith("id")
                 and not s.startswith("ad_")
                 and "jingo" not in s.lower() and "jingle" not in s.lower()
                 and (schedp is not None or not s.startswith("prog"))
                 and (schedp is not None or not s.startswith("xmas_"))
                 and not s.startswith("stryd")]
        now_one = take_playnow()  # "play this now" beats everything
        nxt = take_next_queue()   # what the DJ queues always gets played, block or not
        if now_one:
            nxt = [now_one] + [x for x in nxt if x != now_one]
        if queue:
            if schedp:
                queue.sort()  # album block: original track order
            elif radio_mode().get("shuffle", 1):
                random.shuffle(queue)
            else:
                queue.sort()
        if not queue:
            time.sleep(5)
            continue
        def play_one(name):
            """Play one file start-to-finish for everyone (used by scheduled breaks)."""
            p = os.path.join(MUSIC, name)
            try:
                with lock:
                    now_playing["song"] = pretty(name)
                    save_np()
                br = bitrate_of(p)
                amount = max(2048, int(br / 4))
                with open_media(name) as f:
                    while True:
                        d = f.read(amount)
                        if not d:
                            break
                        paced_broadcast(d, br, burst)
            except Exception:
                pass

        cur_sched = schedp
        ordered = take_break() + news_due() + list(nxt)
        for i, s in enumerate(queue):
            ordered.append(s)
            n = i + 1
            if n % 8 == 0 and ads:
                # every 8th gap: a radio advert (rotating, never the same twice in a row)
                pick = random.choice(ads)
                if len(ads) > 1 and pick == last_ad[0]:
                    others = [a for a in ads if a != last_ad[0]]
                    pick = random.choice(others if others else ads)
                last_ad[0] = pick
                ordered.append(pick)
            elif n % 2 == 0 and ids:
                # after every second song: the talking jingle, cycling English and Afrikaans
                ordered.append(ids[jingle_i[0] % len(ids)])
                jingle_i[0] += 1
        for s in ordered:
            # a voice note from the DJ app plays once, right after the song that just finished
            dr = take_drop()
            if dr:
                try:
                    with lock:
                        now_playing["song"] = "Voice message from the DJ"
                        save_np()
                    br = bitrate_of(dr)
                    amount = max(2048, int(br / 4))
                    with open(dr, "rb") as f:
                        while True:
                            d = f.read(amount)
                            if not d:
                                break
                            paced_broadcast(d, br, burst)
                    os.remove(dr)
                except Exception:
                    pass
            # a song or playlist queued from the DJ app must play straight after this one
            try:
                if os.path.exists(PLAYNOWF) or (os.path.exists(NEXTQ) and os.path.getsize(NEXTQ) > 0):
                    break
            except Exception:
                pass
            # a program block starts and ends on time, even in the middle of a long batch
            try:
                if sched_active() != cur_sched:
                    break
            except Exception:
                pass
            # due story / program breaks pre-empt the music right away (not just between batches)
            try:
                for b in (take_break() or []):
                    blog("BREAK_ONAIR " + b)
                    _send_live(burst)
                    play_one(b)
            except Exception:
                pass
            try:
                for b in (news_due() or []):
                    blog("NEWS_ONAIR " + b)
                    _send_live(burst)
                    play_one(b)
            except Exception:
                pass
            _send_live(burst)
            if take_skip():
                continue
            path = os.path.join(MUSIC, s)
            try:
                with lock:
                    now_playing["song"] = pretty(s)
                    save_np()
                br = bitrate_of(path)
                amount = max(2048, int(br / 4))
                pos = 0
                f = open_media(s)
                try:
                    while True:
                        d = f.read(amount)
                        if not d:
                            break
                        pos = f.tell()
                        paced_broadcast(d, br, burst)
                        if pos % max(1, br // 8) < len(d):
                            if take_skip():
                                break
                            # a scheduled programme starts on the stroke of the hour, even mid-song
                            try:
                                if sched_active() != cur_sched:
                                    blog("SCHED_TAKEOVER %s" % str(sched_active()))
                                    break
                            except Exception:
                                pass
                            # a song or playlist queued from the DJ app takes over at once
                            try:
                                if os.path.exists(PLAYNOWF) or (os.path.exists(NEXTQ) and os.path.getsize(NEXTQ) > 0):
                                    break
                            except Exception:
                                pass
                            if live_files() or mic_recent():
                                f.close()
                                # hold the song while the microphone is in use, even in the
                                # gaps between voice chunks, so nothing leaks over the DJ
                                while mic_recent():
                                    _send_live(burst)
                                    if take_skip():
                                        break
                                    time.sleep(0.2)
                                _send_live(burst)
                                # the song carries on where it was: put its name back on screen
                                with lock:
                                    now_playing["song"] = pretty(s)
                                save_np()
                                f = open_media(s)
                                f.seek(pos)
                finally:
                    try:
                        f.close()
                    except Exception:
                        pass
            except Exception:
                continue


if __name__ == "__main__":
    save_np()
    try:
        if _dj_restore():
            print("DJ hold restored from the database: music stays out")
    except Exception:
        pass
    threading.Thread(target=producer_loop, daemon=True).start()
    threading.Thread(target=news_worker, daemon=True).start()
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8000))), Handler)
    srv.daemon_threads = True
    srv.serve_forever()
