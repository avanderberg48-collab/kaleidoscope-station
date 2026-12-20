#!/usr/bin/env python3
"""Waghonde-bot vir die Kaleidoscope-stasie.

Elke vyf minute: kyk of die stasie regtig klank uitstuur. As daar stilte is,
probeer eers die DJ-hold skoonmaak, en herbegin dan die bediener. Hy stop nooit
met 'n fout nie, want 'n rooi lopie elke vyf minute help niemand.
"""
import json
import os
import time
import urllib.request

FUNCTION = "https://superagent-269bfe30.base44.app/functions/kaleidoscopeRadio?go=stream"
FALLBACK_HOST = "https://kaleidoscope-online-buoh.onrender.com"
MIN_BYTES = 20000
AGENT = "kaleidoscope-watchdog"


def get(url, data=None, timeout=40, follow=False):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": AGENT})
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return r.getcode(), r.read() if follow else b"", r.geturl()
    except Exception as e:
        return 0, b"", str(e)[:120]


def active_host():
    """Die stasie se aktiewe adres, soos die app hom kry."""
    try:
        req = urllib.request.Request(FUNCTION, headers={"User-Agent": AGENT})
        opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler)
        #ons wil nie die stroom volg nie, net die adres sien
        class NoFollow(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        try:
            urllib.request.build_opener(NoFollow).open(req, timeout=30)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("location") or ""
            if loc:
                return loc.rsplit("/stream", 1)[0]
    except Exception:
        pass
    return FALLBACK_HOST


def audio_bytes(host, seconds=8):
    total = 0
    try:
        req = urllib.request.Request(host + "/stream", headers={"User-Agent": AGENT})
        end = time.time() + seconds
        with urllib.request.urlopen(req, timeout=seconds + 10) as r:
            while time.time() < end:
                d = r.read(8192)
                if not d:
                    break
                total += len(d)
    except Exception:
        pass
    return total


def diag(host):
    try:
        code, body, _ = get(host + "/diag", timeout=30, follow=True)
        if code == 200 and body:
            return json.loads(body)
    except Exception:
        pass
    return {}


def ctl(host, cmd):
    try:
        req = urllib.request.Request(host + "/ctl", data=json.dumps({"cmd": cmd}).encode(),
                                     headers={"User-Agent": AGENT, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
        print("sent " + cmd)
    except Exception as e:
        print("could not send " + cmd + ": " + str(e)[:80])


def restart():
    key = os.environ.get("RENDER_API_KEY", "")
    sid = os.environ.get("RENDER_SERVICE_ID", "")
    if not key or not sid:
        print("no Render key or service id in secrets, cannot restart")
        return False
    try:
        req = urllib.request.Request(
            "https://api.render.com/v1/services/" + sid + "/restart",
            data=b"{}", method="POST",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=60).read()
        print("restart asked for")
        return True
    except Exception as e:
        print("restart failed: " + str(e)[:120])
        return False


def main():
    host = os.environ.get("STATION_HOST") or active_host()
    dry = os.environ.get("WATCHDOG_DRY") == "1"
    print("host: " + host)
    d = diag(host)
    got = audio_bytes(host)
    print("diag: songs=%s paused=%s mic=%s sample_ok=%s last_error=%s"
          % (d.get("songs"), d.get("paused"), d.get("mic_programme"),
             d.get("sample_ok"), str(d.get("last_error"))[:80]))
    print("audio in 8 s: %d bytes" % got)

    if got >= MIN_BYTES and d.get("sample_ok") is not False:
        print("healthy, nothing to do")
        return

    print("STATION IS QUIET - fixing")
    if dry:
        print("dry run: would send resume and then restart if it stayed quiet")
        return
    if d.get("paused") or d.get("mic_programme"):
        ctl(host, "resume")
        time.sleep(20)
        got = audio_bytes(host)
        print("after resume: %d bytes" % got)
        if got >= MIN_BYTES:
            print("music is back")
            return

    if restart():
        time.sleep(75)
        got = audio_bytes(host)
        print("after restart: %d bytes" % got)
        if got >= MIN_BYTES:
            print("music is back")
        else:
            print("still quiet after a restart - a person should look")
    else:
        print("could not restart, a person should look")


if __name__ == "__main__":
    main()
