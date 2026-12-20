import os, re, time, threading
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template
from admin import admin_bp

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "change-this-secret-in-render")
app.register_blueprint(admin_bp)
API_KEY = os.getenv("RAPIDAPI_KEY", "").strip()
# OpenCricket API (https://opencricketapi.com) -- if this key is set it is used instead of RapidAPI.
OC_KEY = os.getenv("OPENCRICKET_API_KEY", "").strip()
OC_BASE = os.getenv("OPENCRICKET_BASE_URL", "https://opencricketapi.com").strip().rstrip("/")
PROVIDER = "opencricket" if OC_KEY else "rapidapi"
LIVE_CACHE_SECONDS = int(os.getenv("LIVE_CACHE_SECONDS", "20"))
CRICBUZZ_HOST = os.getenv("CRICBUZZ_HOST", "cricbuzz-cricket.p.rapidapi.com").strip()
MATCH_INFO_HOST = os.getenv("MATCH_INFO_HOST", "free-cricbuzz-cricket-api.p.rapidapi.com").strip()

_CACHE = {}
_CACHE_LOCK = threading.Lock()
CACHE_SECONDS = int(os.getenv("MATCH_CACHE_SECONDS", "60"))

DEMO_MATCHES = [
    {"id":"demo-ind-nz-2026","series":"DEMO • India Tour of New Zealand 2026","title":"India vs New Zealand","status":"DEMO LIVE • Sample score only","state":"live","status_type":"live","start_time_ms":None,"venue":"Wankhede Stadium, Mumbai","demo":True},
    {"id":"demo-aus-eng-2026","series":"DEMO • International Friendly Series","title":"Australia vs England","status":"DEMO UPCOMING • Sample match","state":"upcoming","status_type":"upcoming","start_time_ms":None,"venue":"Melbourne Cricket Ground","demo":True},
    {"id":"demo-pak-sa-2026","series":"DEMO • T20 Showcase 2026","title":"Pakistan vs South Africa","status":"DEMO UPCOMING • Sample match","state":"upcoming","status_type":"upcoming","start_time_ms":None,"venue":"Gaddafi Stadium, Lahore","demo":True}
]

DEMO_OVERLAY_CONFIG = {
    "team1_name":"INDIA","team2_name":"NEW ZEALAND",
    "score1":"134","wickets1":"2","overs1":"26.4",
    "score2":"--","wickets2":"--","overs2":"--",
    "target":"287","crr":"5.03","rrr":"6.12","partnership":"56 (72)",
    "striker":"R. Sharma","striker_runs":"68","striker_balls":"78",
    "non_striker":"V. Kohli","non_striker_runs":"32","non_striker_balls":"45",
    "bowler":"M. Santner","bowler_figures":"0/24 (5.4)",
    "last_wicket":"N. Dhir • 18 (24)","this_over":"0,1,0,4,0,1",
    "animation_enabled":"true","manual_mode":"true"
}

class UpstreamAPIError(Exception):
    def __init__(self, message, status_code=None, code=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code

def api_get(host, path, params=None):
    cache_key = (host, path, tuple(sorted((params or {}).items())))
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached and now - cached["time"] < CACHE_SECONDS:
            return cached["data"]
    if not API_KEY:
        raise UpstreamAPIError("RapidAPI key is not configured.", 401)
    try:
        response = requests.get(
            "https://" + host + "/" + path.lstrip("/"),
            headers={"X-RapidAPI-Key": API_KEY, "X-RapidAPI-Host": host},
            params=params or {}, timeout=15
        )
    except requests.RequestException:
        raise UpstreamAPIError("Could not connect to the cricket data provider.")
    if response.status_code == 429:
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
        if cached:
            return cached["data"]
        raise UpstreamAPIError("The cricket data provider rate limit was reached. Please wait and retry.", 429)
    if response.status_code in (401, 403):
        raise UpstreamAPIError("RapidAPI rejected the request. Check the subscription and API key.", response.status_code)
    if not response.ok:
        raise UpstreamAPIError("The cricket data provider returned an error.", response.status_code)
    try:
        data = response.json()
    except ValueError:
        raise UpstreamAPIError("The cricket data provider returned an invalid response.")
    with _CACHE_LOCK:
        _CACHE[cache_key] = {"time": now, "data": data}
    return data

# ======================= OpenCricket API provider =======================
PLAN_NOTE = {"text": None}

def oc_get(path, params=None, ttl=20):
    """GET https://opencricketapi.com<path> with Bearer key. Cached; serves stale data on errors."""
    cache_key = ("oc", path, tuple(sorted((params or {}).items())))
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached and now - cached["time"] < ttl:
            return cached["data"]
    def stale_or(exc):
        with _CACHE_LOCK:
            c = _CACHE.get(cache_key)
        if c:
            return c["data"]
        raise exc
    try:
        r = requests.get(OC_BASE + path, headers={"Authorization": "Bearer " + OC_KEY, "Accept": "application/json"},
                         params=params or {}, timeout=15)
    except requests.RequestException:
        return stale_or(UpstreamAPIError("Could not connect to the OpenCricket API."))
    code = None
    try:
        code = ((r.json() or {}).get("error") or {}).get("code")
    except Exception:
        pass
    if r.status_code == 429:
        return stale_or(UpstreamAPIError("OpenCricket rate/quota limit reached (" + str(code or "429") + ").", 429, code))
    if r.status_code == 401:
        raise UpstreamAPIError("OpenCricket rejected the API key. Check OPENCRICKET_API_KEY on Render.", 401, code)
    if r.status_code == 403:
        raise UpstreamAPIError("This OpenCricket plan does not include this data (live scores need the Developer plan).", 403, code or "plan_restriction")
    if not r.ok:
        return stale_or(UpstreamAPIError("OpenCricket returned an error (" + str(r.status_code) + ").", r.status_code, code))
    try:
        data = r.json()
    except ValueError:
        return stale_or(UpstreamAPIError("OpenCricket returned an invalid response."))
    with _CACHE_LOCK:
        _CACHE[cache_key] = {"time": now, "data": data}
    return data

def _iso_ms(value):
    from datetime import datetime, timezone
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1000)
    except Exception:
        return None

def _oc_live_item(m):
    teams = m.get("teams") or []
    names = [t.get("name") or "Team" for t in teams[:2]]
    state = m.get("state") or ""
    return {"id": m.get("id") or "", "series": (m.get("competition") or {}).get("name") or "Cricket",
            "title": " vs ".join(names) if names else (m.get("title") or "Match"),
            "status": m.get("status") or m.get("summary") or "", "state": state,
            "status_type": {"in": "live", "pre": "upcoming", "post": "completed"}.get(state, "upcoming"),
            "start_time_ms": _iso_ms(m.get("start")), "venue": m.get("venue") or "", "demo": False}

def _oc_past_item(m):
    names = [t.get("name") or "Team" for t in (m.get("teams") or [])[:2]]
    return {"id": m.get("id") or "", "series": (m.get("competition") or {}).get("name") or "Cricket",
            "title": " vs ".join(names) if names else "Match", "status": m.get("result") or "Completed",
            "state": "complete", "status_type": "completed", "start_time_ms": _iso_ms(m.get("date")),
            "venue": (m.get("venue") or {}).get("name") or "", "demo": False}

def oc_matches():
    PLAN_NOTE["text"] = None
    try:
        data = oc_get("/v1/live", {"state": "all"}, ttl=30)
        items = [_oc_live_item(x) for x in (data.get("data") or [])]
        order = {"live": 0, "upcoming": 1, "completed": 2}
        return sorted(items, key=lambda x: order.get(x["status_type"], 3))
    except UpstreamAPIError as exc:
        if exc.status_code != 403:
            raise
        # Free "Starter" plan: no live endpoint -> show recently finished matches instead.
        PLAN_NOTE["text"] = "OpenCricket free plan has no live scores. Showing recent finished matches. Upgrade to the Developer plan for live data."
        data = oc_get("/v1/matches", {"limit": "12"}, ttl=900)
        return [_oc_past_item(x) for x in (data.get("data") or [])]

def _balls_code(b):
    text = str(b.get("text") or "").lower()
    if b.get("wicket"):
        return "W"
    if "wide" in text:
        return "WD"
    if "no ball" in text or "no-ball" in text:
        return "NB"
    if "leg bye" in text or "legbye" in text:
        return "LB"
    return str(b.get("runs") if b.get("runs") is not None else 0)

def _over_key(b):
    try:
        return int(float(str(b.get("over"))))
    except Exception:
        return None

def _recent_from_balls(recent):
    """recent: newest first. Returns (this_over_codes, previous_over_codes_or_None)."""
    if not recent:
        return None, None
    keys = [_over_key(b) for b in recent]
    if keys[0] is None:
        return [_balls_code(b) for b in reversed(recent[:6])], None
    cur = keys[0]
    this = [_balls_code(b) for b, k in zip(reversed(recent), reversed(keys)) if k == cur]
    prev_keys = [k for k in keys if k is not None and k != cur]
    prev = None
    if prev_keys:
        pk = prev_keys[0]
        prev = [" ".join(_balls_code(b) for b, k in zip(reversed(recent), reversed(keys)) if k == pk)]
    return this, prev

def _sr(runs, balls):
    return round(runs * 100.0 / balls, 2) if balls else 0

def oc_live_to_overlay(d):
    teams = d.get("teams") or []
    innings = d.get("innings") or []
    cur = d.get("current") or {}
    batting = [i for i in innings if i.get("batting")]
    bi = batting[-1] if batting else (innings[-1] if innings else {})
    def tobj(t):
        n = t.get("name") or "Team"
        return {"teamName": n, "teamSName": t.get("abbreviation") or n[:3].upper()}
    bat_t = next((t for t in teams if t.get("name") == bi.get("team")), teams[0] if teams else {})
    oth_t = next((t for t in teams if t is not bat_t), {})
    other_inn = next((i for i in innings if i.get("team") != bi.get("team")), None)
    cards = []
    if bi:
        cards.append({"runs": bi.get("runs"), "wickets": bi.get("wickets"), "overs": bi.get("overs")})
    if other_inn:
        cards.append({"runs": other_inn.get("runs"), "wickets": other_inn.get("wickets"), "overs": other_inn.get("overs")})
    cinn = cur.get("innings") or {}
    batters = sorted(cur.get("batters") or [], key=lambda x: not x.get("faced_last_ball"))
    strip = [{"batName": (b.get("player") or {}).get("name"), "runs": b.get("runs"), "balls": b.get("balls"),
              "fours": b.get("fours"), "sixes": b.get("sixes"), "strikeRate": _sr(b.get("runs") or 0, b.get("balls") or 0)} for b in batters[:2]]
    bowlers = sorted(cur.get("bowlers") or [], key=lambda x: not x.get("current"))
    bstrip = []
    for w in bowlers[:1]:
        try:
            whole, _, part = str(w.get("overs") or "0").partition(".")
            ov = int(whole or 0) + (int(part or 0) / 6.0)
        except Exception:
            ov = 0
        bstrip.append({"bowlName": (w.get("player") or {}).get("name"), "overs": w.get("overs"), "runs": w.get("runs"),
                       "wickets": w.get("wickets"), "economy": round((w.get("runs") or 0) / ov, 2) if ov else 0})
    recent = d.get("recent_balls") or []
    this_over, prev = _recent_from_balls(recent)
    last_w = next((b.get("text") for b in recent if b.get("wicket")), None)
    mini = {"batTeamScore": {"runs": bi.get("runs"), "wickets": bi.get("wickets"), "overs": bi.get("overs")},
            "crr": cinn.get("run_rate"), "target": bi.get("target") or cinn.get("target"),
            "batsmanStrip": strip, "bowlerStrip": bstrip}
    if this_over:
        mini["recentOvsStats"] = " ".join(this_over)
    if prev:
        mini["recentOvers"] = prev
    if last_w:
        mini["lastWicketInfo"] = last_w[:60]
    info = {"status": d.get("summary") or d.get("status"), "state": d.get("state"), "team1": tobj(bat_t), "team2": tobj(oth_t),
            "seriesName": (d.get("competition") or {}).get("name"), "venueInfo": {"ground": d.get("venue")}, "toss": d.get("toss")}
    return {"matchInfo": info, "scorecard": {"miniscore": mini, "scoreCard": cards}}

def oc_past_to_overlay(m, sc):
    sc = [x for x in (sc or []) if not x.get("super_over")] or (sc or [])
    last = sc[-1] if sc else {}
    first = sc[0] if len(sc) > 1 else None
    tot = last.get("total") or {}
    def fmt(t):
        return {"runs": t.get("runs"), "wickets": t.get("wickets"), "overs": t.get("overs")}
    bats = sorted(last.get("batting") or [], key=lambda x: (not x.get("not_out"), -(x.get("runs") or 0)))[:2]
    strip = [{"batName": b.get("name"), "runs": b.get("runs"), "balls": b.get("balls"), "fours": b.get("fours"),
              "sixes": b.get("sixes"), "strikeRate": b.get("strike_rate") if b.get("strike_rate") is not None else 0} for b in bats]
    bw = sorted(first["bowling"] if first and first.get("bowling") else (last.get("bowling") or []),
                key=lambda x: (-(x.get("wickets") or 0), x.get("economy") or 99))[:1]
    bstrip = [{"bowlName": w.get("name"), "overs": w.get("overs"), "runs": w.get("runs"), "wickets": w.get("wickets"),
               "economy": w.get("economy") if w.get("economy") is not None else 0} for w in bw]
    balls = tot.get("balls") or 0
    fow = (last.get("fall_of_wickets") or [])
    mini = {"batTeamScore": fmt(tot), "crr": round((tot.get("runs") or 0) * 6.0 / balls, 2) if balls else None,
            "target": (first["total"]["runs"] + 1) if first else None, "batsmanStrip": strip, "bowlerStrip": bstrip}
    if fow:
        mini["lastWicketInfo"] = "%s %s/%s" % (fow[-1].get("name"), fow[-1].get("score"), fow[-1].get("wicket"))
    teams = m.get("teams") or []
    bat_t = next((t for t in teams if t.get("name") == last.get("team")), teams[0] if teams else {})
    oth_t = next((t for t in teams if t is not bat_t), {})
    def tobj(t):
        n = t.get("name") or "Team"
        return {"teamName": n, "teamSName": n[:3].upper()}
    toss = m.get("toss") or {}
    info = {"status": m.get("result"), "state": "Complete", "team1": tobj(bat_t), "team2": tobj(oth_t),
            "seriesName": (m.get("competition") or {}).get("name"), "venueInfo": {"ground": (m.get("venue") or {}).get("name")},
            "toss": ("%s chose to %s" % (toss.get("team"), toss.get("decision"))) if toss.get("team") else None}
    cards = [fmt(tot)] + ([fmt(first["total"])] if first else [])
    return {"matchInfo": info, "scorecard": {"miniscore": mini, "scoreCard": cards}}

def oc_overlay(match_id):
    if match_id.startswith("match_espn_"):
        try:
            d = (oc_get("/v1/live/" + match_id, ttl=LIVE_CACHE_SECONDS) or {}).get("data") or {}
            if d:
                return oc_live_to_overlay(d)
        except UpstreamAPIError as exc:
            if exc.status_code not in (403, 404):
                raise
    m = (oc_get("/v1/matches/" + match_id, ttl=3600) or {}).get("data") or {}
    sc = (oc_get("/v1/matches/" + match_id + "/scorecard", ttl=3600) or {}).get("data") or []
    return oc_past_to_overlay(m, sc)

def oc_match_title(match_id):
    try:
        if match_id.startswith("match_espn_"):
            d = (oc_get("/v1/live/" + match_id, ttl=LIVE_CACHE_SECONDS) or {}).get("data") or {}
            if d:
                return _oc_live_item(d)
    except UpstreamAPIError:
        pass
    m = (oc_get("/v1/matches/" + match_id, ttl=3600) or {}).get("data") or {}
    return _oc_past_item(m)
# ===================== end OpenCricket provider =====================

def extract_matches(payload):
    found = []
    for group in payload.get("typeMatches", []) if isinstance(payload, dict) else []:
        for series in group.get("seriesMatches", []):
            wrapper = series.get("seriesAdWrapper") or {}
            for item in wrapper.get("matches", []):
                info = item.get("matchInfo") or {}
                if info:
                    found.append(info)
    return found


def to_epoch_ms(value):
    """Normalize provider start-time values to JavaScript epoch milliseconds."""
    try:
        number = int(value)
        if number <= 0:
            return None
        # Cricbuzz normally supplies milliseconds; tolerate seconds too.
        return number * 1000 if number < 100000000000 else number
    except (TypeError, ValueError):
        return None

def classify_match_state(info):
    state = str(info.get("state") or "").strip().lower()
    status = str(info.get("status") or "").strip().lower()
    if any(word in state for word in ("live", "progress", "in progress")) or any(word in status for word in ("live", "in progress")):
        return "live"
    if any(word in state for word in ("complete", "result", "finished")) or any(word in status for word in ("won by", "drawn", "no result", "abandoned", "complete")):
        return "completed"
    return "upcoming"

def normalize(info):
    a, b = info.get("team1") or {}, info.get("team2") or {}
    return {
        "id": str(info.get("matchId") or ""),
        "series": info.get("seriesName") or info.get("matchDesc") or "Cricket",
        "title": (a.get("teamName") or a.get("teamSName") or "Team 1") + " vs " + (b.get("teamName") or b.get("teamSName") or "Team 2"),
        "status": info.get("status") or info.get("state") or "Scheduled",
        "state": str(info.get("state") or "").lower(),
        "status_type": classify_match_state(info),
        "start_time_ms": to_epoch_ms(info.get("startDate") or info.get("startTime") or info.get("matchStartTimestamp")),
        "venue": (info.get("venueInfo") or {}).get("ground") or "",
        "demo": False
    }

def get_matches(kind):
    endpoint = "matches/v1/live" if kind == "live" else "matches/v1/upcoming"
    return [normalize(x) for x in extract_matches(api_get(CRICBUZZ_HOST, endpoint))]

def load_match_lists():
    matches, errors = [], []
    if PROVIDER == "opencricket":
        try:
            matches = oc_matches()
        except UpstreamAPIError as exc:
            errors.append({"feed": "live", "message": str(exc), "status_code": exc.status_code})
        except Exception:
            errors.append({"feed": "live", "message": "Unable to load matches.", "status_code": None})
        if not matches and errors:
            return DEMO_MATCHES.copy(), errors
        return matches, errors
    for kind in ("live", "upcoming"):
        try:
            matches.extend(get_matches(kind))
        except UpstreamAPIError as exc:
            errors.append({"feed": kind, "message": str(exc), "status_code": exc.status_code})
        except Exception:
            errors.append({"feed": kind, "message": "Unable to load this match feed.", "status_code": None})
    unique = {m["id"]: m for m in matches if m.get("id")}
    matches = list(unique.values())
    # Demo data is used only when both real feeds failed or returned no matches.
    if not matches and errors:
        return DEMO_MATCHES.copy(), errors
    return matches, errors

def get_match_info(match_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(match_id)):
        raise ValueError("Invalid match ID")
    payload = api_get(MATCH_INFO_HOST, "cricket-match-info", {"matchid": match_id})
    data = payload.get("matchInfo") or payload.get("data") or payload
    return data if isinstance(data, dict) else {}

@app.route("/")
def index():
    matches, errors = load_match_lists()
    demo_mode = bool(matches) and all(m.get("demo") for m in matches)
    return render_template("index.html", matches=matches, errors=errors, demo_mode=demo_mode)

@app.route("/match/<match_id>")
def match_page(match_id):
    demo = next((m for m in DEMO_MATCHES if m["id"] == match_id), None)
    if demo:
        match = {"id":match_id,"title":demo["title"],"status":demo["status"],"series":demo["series"]}
    elif PROVIDER == "opencricket":
        try:
            item = oc_match_title(match_id)
            match = {"id": match_id, "title": item["title"], "status": item["status"], "series": item["series"]}
        except Exception:
            match = {"id": match_id, "title": "Match details unavailable", "status": "Please try again shortly", "series": "Cricket"}
    else:
        try:
            info = get_match_info(match_id)
            a, b = info.get("team1") or {}, info.get("team2") or {}
            match = {
                "id": match_id,
                "title": (a.get("teamName") or "Team 1") + " vs " + (b.get("teamName") or "Team 2"),
                "status": info.get("status") or info.get("state") or "Match",
                "series": info.get("seriesName") or "Cricket"
            }
        except Exception:
            match = {"id": match_id, "title": "Match details unavailable", "status": "Please try again shortly", "series": "Cricket"}
    return render_template("generate.html", match=match)

@app.route("/overlay/<match_id>")
def overlay(match_id):
    return render_template("overlay.html", match_id=match_id)

@app.route("/api/matches")
def matches_api():
    matches, errors = load_match_lists()
    demo_mode = bool(matches) and all(m.get("demo") for m in matches)
    response = jsonify({
        "matches": matches,
        "demo_mode": demo_mode,
        "feeds": {
            "live": "available" if not any(e["feed"] == "live" for e in errors) else "temporarily_unavailable",
            "upcoming": "available" if not any(e["feed"] == "upcoming" for e in errors) else "temporarily_unavailable"
        },
        "provider": PROVIDER,
        "message": "DEMO DATA: provider feeds unavailable; these are fictional sample matches, not live fixtures." if demo_mode else (PLAN_NOTE["text"] or ("Some feeds are temporarily unavailable due to provider rate limits." if errors else None))
    })
    response.headers["Cache-Control"] = "public, max-age=30"
    return response

@app.route("/api/overlay-data/<match_id>")
def overlay_data(match_id):
    if match_id.startswith("demo-"):
        return jsonify({
            "demo_mode": True,
            "matchInfo": {
                "status":"DEMO LIVE • Sample data only",
                "state":"In Progress",
                "team1":{"teamName":"India","teamSName":"IND"},
                "team2":{"teamName":"New Zealand","teamSName":"NZ"}
            },
            "scorecard": {}
        })
    if PROVIDER == "opencricket":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(match_id)):
            return jsonify({"error": "Invalid match ID"}), 400
        try:
            return jsonify(oc_overlay(match_id))
        except UpstreamAPIError as exc:
            return jsonify({"error": str(exc)}), exc.status_code or 502
        except Exception:
            return jsonify({"error": "Unable to load this match right now."}), 502
    try:
        info = get_match_info(match_id)
        try:
            score = api_get(MATCH_INFO_HOST, "cricket-match-scorecard", {"matchid": match_id})
        except UpstreamAPIError as exc:
            score = {"temporarilyUnavailable": True, "message": str(exc)}
        return jsonify({"matchInfo": info, "scorecard": score})
    except UpstreamAPIError as exc:
        return jsonify({"error": str(exc)}), exc.status_code or 502
    except Exception:
        return jsonify({"error": "Unable to load this match right now."}), 502

@app.route("/health")
def health():
    return jsonify({"status": "ok", "provider": PROVIDER, "api_key_configured": bool(OC_KEY if PROVIDER == "opencricket" else API_KEY), "cache_seconds": CACHE_SECONDS})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)