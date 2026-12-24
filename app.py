import os, re, time, threading
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from admin import admin_bp

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "change-this-secret-in-render")
app.register_blueprint(admin_bp)
def _clean_key(value):
    v = (value or "").strip().strip('"').strip("'")
    return v[7:].strip() if v.lower().startswith("bearer ") else v

API_KEY = _clean_key(os.getenv("RAPIDAPI_KEY", ""))
# OpenCricket API (https://opencricketapi.com) -- if this key is set it is used instead of RapidAPI.
# Also auto-detected when an OpenCricket key ("oc_...") was pasted into RAPIDAPI_KEY by mistake.
OC_KEY = _clean_key(os.getenv("OPENCRICKET_API_KEY", "")) or (API_KEY if API_KEY.startswith("oc_") else "")
KEY_SOURCE = "OPENCRICKET_API_KEY" if os.getenv("OPENCRICKET_API_KEY", "").strip() else ("RAPIDAPI_KEY (auto-detected oc_ key)" if OC_KEY else ("RAPIDAPI_KEY" if API_KEY else "none"))
OC_BASE = os.getenv("OPENCRICKET_BASE_URL", "https://opencricketapi.com").strip().rstrip("/")
PROVIDER = "opencricket" if OC_KEY else "rapidapi"
LIVE_CACHE_SECONDS = int(os.getenv("LIVE_CACHE_SECONDS", "20"))
# CricketLiveApi (https://cricketliveapi.com) -- highest priority when CRICKETLIVEAPI_KEY is set.
def _first_env(*names):
    for n in names:
        v = _clean_key(os.getenv(n, ""))
        if v:
            return v, n
    return "", None

CLA_KEY, CLA_KEY_NAME = _first_env("CRICKETLIVEAPI_KEY", "CRICKETLIVEAPI_TOKEN", "CRICKET_LIVE_API_KEY", "CRICKETLIVE_API_KEY", "CLA_API_KEY", "CLA_KEY")
CLA_BASE = os.getenv("CRICKETLIVEAPI_BASE_URL", "https://cricketliveapi.com/api/v1").strip().rstrip("/")
if CLA_KEY:
    PROVIDER = "cricketliveapi"
    KEY_SOURCE = CLA_KEY_NAME
print("CricFun provider=%s key_source=%s key_found=%s" % (PROVIDER, KEY_SOURCE, bool(CLA_KEY or OC_KEY or API_KEY)), flush=True)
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

def demo_matches(errors):
    """Demo cards, with the real reason written in the card header so it is visible on the page."""
    reason = str((errors[0].get("message") if errors else "") or "")[:150]
    out = []
    for m in DEMO_MATCHES:
        c = dict(m)
        if reason:
            c["series"] = "DEMO • API problem: " + reason
        out.append(c)
    return out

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

# ======================= CricketLiveApi provider =======================
PLAN_NOTE = {"text": None}
CLA_META = {}          # match_id -> {title, series, team names} learned from the match lists
CLA_TTL = {"live": int(os.getenv("CLA_LIVE_LIST_SECONDS", "15")),
           "upcoming": int(os.getenv("CLA_UPCOMING_SECONDS", "600")),
           "recent": int(os.getenv("CLA_RECENT_SECONDS", "300"))}
CLA_DETAIL_SECONDS = int(os.getenv("CLA_DETAIL_SECONDS", "10"))
CLA_RECENT_HOURS = int(os.getenv("CLA_RECENT_HOURS", "36"))       # "1 day past" window
CLA_UPCOMING_DAYS = int(os.getenv("CLA_UPCOMING_DAYS", "7"))
CLA_UPCOMING_MAX = int(os.getenv("CLA_UPCOMING_MAX", "12"))
CLA_RECENT_FALLBACK = int(os.getenv("CLA_RECENT_FALLBACK", "6"))  # used when the API gives no dates

def cla_get(path, ttl=10):
    """GET <base><path> with the Bearer token. Cached; serves the last good copy on 429/5xx."""
    cache_key = ("cla", path)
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
        r = requests.get(CLA_BASE + path, headers={"Authorization": "Bearer " + CLA_KEY, "Accept": "application/json", "User-Agent": "Mozilla/5.0 (compatible; CricFun/1.0; +https://cricfun.onrender.com)"}, timeout=15)
    except requests.RequestException:
        return stale_or(UpstreamAPIError("Could not connect to CricketLiveApi."))
    try:
        body = r.json()
    except ValueError:
        body = None
    msg = None
    if isinstance(body, dict):
        msg = body.get("message") or body.get("error")
        if isinstance(msg, (dict, list)):
            msg = str(msg)[:120]
    snippet = re.sub(r"\s+", " ", (r.text or ""))[:90]
    if r.status_code == 401:
        raise UpstreamAPIError("CricketLiveApi rejected the token (401). Check CRICKETLIVEAPI_KEY on Render.", 401)
    if r.status_code == 403:
        if body is None:
            raise UpstreamAPIError("CricketLiveApi blocked this request (403, not an API reply: " + snippet + ").", 403)
        raise UpstreamAPIError("CricketLiveApi: token is valid but the account has no active plan (" + str(msg or 403) + "). Activate the free plan in the dashboard.", 403)
    if r.status_code == 404:
        raise UpstreamAPIError("CricketLiveApi has no data for this match yet.", 404)
    if r.status_code == 429:
        return stale_or(UpstreamAPIError("CricketLiveApi quota/rate limit reached. " + str(msg or ""), 429))
    if not r.ok or body is None:
        return stale_or(UpstreamAPIError("CricketLiveApi error (" + str(r.status_code) + "). " + str(msg or snippet), r.status_code))
    if isinstance(body, dict) and (body.get("success") is False or str(body.get("status", "")).lower() == "error"):
        return stale_or(UpstreamAPIError("CricketLiveApi: " + str(msg or "request failed"), r.status_code))
    with _CACHE_LOCK:
        _CACHE[cache_key] = {"time": now, "data": body}
    return body

def _norm(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())

def _pick(d, *names):
    """First non-empty value of d under any of the given key names (case/underscore insensitive)."""
    if not isinstance(d, dict):
        return None
    idx = {_norm(k): k for k in d}
    for n in names:
        k = idx.get(_norm(n))
        if k is not None and d[k] not in (None, ""):
            return d[k]
    return None

def _to_ms(v):
    from datetime import datetime, timezone
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
        n = int(float(v))
        if n <= 0:
            return None
        return n * 1000 if n < 100000000000 else n
    s = str(v).strip()
    for fmt in (None, "%a, %b %d %Y", "%d %b %Y", "%b %d, %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00")) if fmt is None else datetime.strptime(s, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return int(d.timestamp() * 1000)
        except Exception:
            continue
    return None

def _cla_list(body):
    d = body.get("data") if isinstance(body, dict) else None
    if isinstance(d, list):
        return d
    if isinstance(d, dict):
        for k in ("matches", "data", "results", "items"):
            if isinstance(d.get(k), list):
                return d[k]
    return []

def _cla_teams(m):
    out = []
    for keys in (("first_team", "team1", "team_a", "home_team"), ("second_team", "team2", "team_b", "away_team")):
        t = _pick(m, *keys)
        if isinstance(t, dict):
            out.append({"name": _pick(t, "name", "team_name", "teamName") or "Team",
                        "short": _pick(t, "short_name", "team_short", "teamSName", "abbreviation") or "",
                        "score": _pick(t, "score") or ""})
        elif isinstance(t, str):
            out.append({"name": t, "short": "", "score": ""})
    if len(out) < 2:
        s = _pick(m, "teams", "title", "name")
        if isinstance(s, str) and re.search(r"\s+vs\.?\s+", s, re.I):
            out = [{"name": p.strip(), "short": "", "score": ""} for p in re.split(r"\s+vs\.?\s+", s, flags=re.I)[:2]]
        elif isinstance(s, list):
            out = [{"name": (_pick(x, "name") if isinstance(x, dict) else str(x)) or "Team", "short": "", "score": ""} for x in s[:2]]
    return out

def _cla_item(m, kind):
    teams = _cla_teams(m)
    names = [t["name"] for t in teams[:2]]
    title = " vs ".join(names) if names else (_pick(m, "title", "name") or "Match")
    series = _pick(m, "series_name", "series", "tournament") or "Cricket"
    if isinstance(series, dict):
        series = _pick(series, "name") or "Cricket"
    desc = _pick(m, "match_desc", "description", "match_description")
    if desc:
        series = str(series) + " • " + str(desc)
    status = _pick(m, "status", "result") or ""
    bits = [(t["short"] or t["name"]) + " " + str(t["score"]) for t in teams if t["score"]]
    if kind == "live" and bits:
        status = " | ".join(bits) + ((" — " + str(status)) if status else "")
    if not status:
        status = {"live": "Live", "upcoming": "Upcoming", "recent": "Completed"}[kind]
    venue = _pick(m, "venue", "ground", "stadium")
    if isinstance(venue, dict):
        venue = _pick(venue, "ground", "name", "city")
    start = None
    for k in ("start_time", "start_date", "startDate", "start", "date", "match_date", "datetime", "timestamp"):
        start = _to_ms(_pick(m, k))
        if start:
            break
    end = _to_ms(_pick(m, "end_date", "endDate", "end_time", "end"))
    mid = str(_pick(m, "match_id", "id", "matchId") or "")
    CLA_META[mid] = {"title": title, "series": series, "status": status,
                     "team1": names[0] if names else "Team 1", "team2": names[1] if len(names) > 1 else "Team 2",
                     "short1": teams[0]["short"] if teams else "", "short2": teams[1]["short"] if len(teams) > 1 else ""}
    item = {"id": mid, "series": series, "title": title, "status": status,
            "state": {"live": "live", "upcoming": "upcoming", "recent": "complete"}[kind],
            "status_type": {"live": "live", "upcoming": "upcoming", "recent": "completed"}[kind],
            "start_time_ms": start, "venue": venue or "", "demo": False}
    return item, max([x for x in (start, end) if x] or [0]) or None

def cla_matches():
    """Live + upcoming + finished in the last CLA_RECENT_HOURS. Returns (matches, errors)."""
    now_ms = int(time.time() * 1000)
    errors, groups = [], {}
    for kind, path in (("live", "/cricket/matches/live"), ("upcoming", "/cricket/matches/upcoming"), ("recent", "/cricket/matches/recent")):
        try:
            raw = _cla_list(cla_get(path, ttl=CLA_TTL[kind]))
            items, bad, last = [], 0, None
            for x in raw:
                if not isinstance(x, dict):
                    continue
                try:
                    items.append(_cla_item(x, kind))
                except Exception as exc:
                    bad, last = bad + 1, exc
            groups[kind] = items
            if bad and not items:
                errors.append({"feed": kind, "message": "Could not read %d %s matches (%s: %s)" % (bad, kind, type(last).__name__, last), "status_code": None})
        except UpstreamAPIError as exc:
            errors.append({"feed": kind, "message": str(exc), "status_code": exc.status_code})
            groups[kind] = []
    live = [i for i, _ in groups["live"]]
    # Upcoming: trust the API's own "upcoming" list. Prefer matches inside the next CLA_UPCOMING_DAYS days,
    # but if the dates are missing/odd (or nothing falls in that window) still show the first CLA_UPCOMING_MAX.
    up_all = [i for i, _ in groups["upcoming"]]
    horizon = now_ms + CLA_UPCOMING_DAYS * 86400000
    soon = sorted([i for i in up_all if i["start_time_ms"] and now_ms - 3 * 3600000 <= i["start_time_ms"] <= horizon],
                  key=lambda i: i["start_time_ms"])
    upcoming = soon[:CLA_UPCOMING_MAX] if soon else up_all[:CLA_UPCOMING_MAX]
    rec = groups["recent"]
    if any(r for _, r in rec):
        cutoff = now_ms - CLA_RECENT_HOURS * 3600000
        recent = [i for i, r in sorted(rec, key=lambda x: -(x[1] or 0)) if r and r >= cutoff]
    else:
        recent = [i for i, _ in rec][:CLA_RECENT_FALLBACK]
    seen, result = set(), []
    for i in live + upcoming + recent:
        if i["id"] and i["id"] not in seen:
            seen.add(i["id"])
            result.append(i)
    if os.getenv("CLA_SHOW_COUNTS", "1") != "0":
        PLAN_NOTE["text"] = "CricketLiveApi feeds: live %d | upcoming %d (showing %d) | recent %d (showing %d from the last %dh)" % (
            len(live), len(up_all), len(upcoming), len(rec), len(recent), CLA_RECENT_HOURS)
    return result, errors

_SCORE_RE = re.compile(r"(\d+)\s*(?:/\s*(\d+))?\s*(?:\(\s*([\d.]+)\s*(?:ov|overs?)?[^)]*\))?", re.I)

def _parse_score(s):
    m = _SCORE_RE.search(str(s or ""))
    if not m:
        return None
    return {"runs": int(m.group(1)), "wickets": int(m.group(2)) if m.group(2) is not None else None, "overs": m.group(3)}

def _not_out(b):
    desc = str(_pick(b, "out_desc", "outDesc", "dismissal", "how_out") or "").strip().lower()
    balls = _pick(b, "balls", "balls_faced") or 0
    runs = _pick(b, "runs") or 0
    if "not out" in desc or "batting" in desc:
        return True
    return desc == "" and (balls or runs)

def _name_of(b):
    n = _pick(b, "name", "bat_name", "batName", "player_name", "player")
    return _pick(n, "name") if isinstance(n, dict) else n

def _bat_entry(b):
    runs, balls = _pick(b, "runs") or 0, _pick(b, "balls", "balls_faced") or 0
    sr = _pick(b, "strike_rate", "strikeRate", "sr")
    return {"batName": _name_of(b), "runs": runs, "balls": balls,
            "fours": _pick(b, "fours", "four", "4s") or 0, "sixes": _pick(b, "sixes", "six", "6s") or 0,
            "strikeRate": sr if sr is not None else _sr(int(runs or 0), int(balls or 0))}

def _bowl_entry(b):
    return {"bowlName": _pick(b, "name", "bowl_name", "bowlName", "player_name"), "overs": _pick(b, "overs") or 0,
            "runs": _pick(b, "runs") or 0, "wickets": _pick(b, "wickets") or 0, "economy": _pick(b, "economy", "eco") or 0}

def _ball_code(e):
    text = str(_pick(e, "text", "comm", "commentary") or "").lower()
    if _pick(e, "wicket", "is_wicket", "isWicket") in (True, 1, "1", "true"):
        return "W"
    if "wide" in text:
        return "WD"
    if "no ball" in text or "no-ball" in text:
        return "NB"
    runs = _pick(e, "runs", "run", "total_runs")
    return str(runs) if runs is not None else None

def _cla_recent(mini, comm):
    """Returns (this_over_string_or_None, previous_overs_list_or_None)."""
    rs = _pick(mini, "recent_ovs_stats", "recentOvsStats", "recent_overs", "recentOvers")
    if isinstance(rs, str) and rs.strip():
        groups = [g.strip() for g in rs.split("|") if g.strip()]
        if groups:
            return groups[-1], (groups[-2:-1] or None)
    rows = []
    for e in comm or []:
        if not isinstance(e, dict):
            continue
        ov = _pick(e, "over", "over_number", "overs")
        try:
            ov = float(ov)
        except (TypeError, ValueError):
            continue
        code = _ball_code(e)
        if code is not None:
            rows.append((ov, code))
    if not rows:
        return None, None
    if rows[0][0] >= rows[-1][0]:      # newest first -> make chronological
        rows.reverse()
    cur_key = int(rows[-1][0])
    this = [c for o, c in rows if int(o) == cur_key]
    prev_keys = [int(o) for o, _ in rows if int(o) != cur_key]
    prev = None
    if prev_keys:
        pk = prev_keys[-1]
        prev = [" ".join(c for o, c in rows if int(o) == pk)]
    return " ".join(this), prev

def cla_to_overlay(match_id, meta, sc, com, facts):
    sd = (sc or {}).get("data") if isinstance(sc, dict) else None
    innings = []
    if isinstance(sd, dict) and isinstance(sd.get("innings"), list):
        innings = [i for i in sd["innings"] if isinstance(i, dict)]
    elif isinstance(sd, list):
        innings = [i for i in sd if isinstance(i, dict)]
    cd = (com or {}).get("data") if isinstance(com, dict) else None
    cd = cd if isinstance(cd, dict) else {}
    mini_in = cd.get("miniscore") if isinstance(cd.get("miniscore"), dict) else {}
    fd = (facts or {}).get("data") if isinstance(facts, dict) else None
    fd = fd if isinstance(fd, dict) else {}
    cur = innings[-1] if innings else {}
    bat_name = _pick(cur, "bat_team", "batTeam") or meta.get("team1") or "Team 1"
    bat_short = _pick(cur, "bat_team_short", "batTeamShort") or meta.get("short1") or str(bat_name)[:3].upper()
    bowl_name = _pick(cur, "bowl_team", "bowlTeam") or meta.get("team2") or "Team 2"
    if bowl_name == bat_name and meta:
        bowl_name = meta.get("team2") if meta.get("team1") == bat_name else meta.get("team1")
    bowl_short = meta.get("short2") if bowl_name == meta.get("team2") else (meta.get("short1") if bowl_name == meta.get("team1") else "")
    # ---- score ----
    ps = _parse_score(_pick(cur, "score")) or {}
    runs = _pick(mini_in, "bat_team_score", "batTeamScore", "runs")
    wk = _pick(mini_in, "bat_team_wickets", "batTeamWickets", "wickets")
    ovs = _pick(mini_in, "overs")
    bts = {"runs": runs if runs is not None else ps.get("runs"), "wickets": wk if wk is not None else ps.get("wickets"),
           "overs": ovs if ovs is not None else ps.get("overs")}
    other = next((i for i in reversed(innings[:-1]) if _pick(i, "bat_team", "batTeam") != bat_name), None) if len(innings) > 1 else None
    cards = []
    if innings:
        cards.append(dict(bts))
    if other:
        po = _parse_score(_pick(other, "score")) or {}
        cards.append({"runs": po.get("runs"), "wickets": po.get("wickets"), "overs": po.get("overs")})
    target = _pick(mini_in, "target")
    try:
        target = int(target) if target and int(target) > 0 else None
    except (TypeError, ValueError):
        target = None
    if target is None and other and len(innings) == 2:
        po = _parse_score(_pick(other, "score")) or {}
        target = (po.get("runs") + 1) if po.get("runs") is not None else None
    crr = _pick(mini_in, "crr", "current_run_rate", "run_rate") or _pick(cur, "run_rate", "runRate")
    # ---- batters / bowler ----
    strip = []
    st, ns = _pick(mini_in, "batsman_striker", "batsmanStriker", "striker"), _pick(mini_in, "batsman_non_striker", "batsmanNonStriker", "non_striker")
    for b in (st, ns):
        if isinstance(b, dict):
            strip.append(_bat_entry(b))
    if len(strip) < 2:
        strip = []
        live_bats = [b for b in (_pick(cur, "batsmen", "batters") or []) if isinstance(b, dict) and _not_out(b)]
        strip = [_bat_entry(b) for b in live_bats[-2:]]
    bowl = _pick(mini_in, "bowler_striker", "bowlerStriker", "bowler", "current_bowler")
    bstrip = []
    if isinstance(bowl, dict):
        bstrip = [_bowl_entry(bowl)]
    else:
        bl = [b for b in (_pick(cur, "bowlers") or []) if isinstance(b, dict)]
        if bl:
            bstrip = [_bowl_entry(bl[-1])]
    this_over, prev = _cla_recent(mini_in, cd.get("commentary"))
    fow = [f for f in (_pick(cur, "fall_of_wickets", "fow") or []) if isinstance(f, dict)]
    mini = {"batTeamScore": bts, "crr": crr, "target": target, "batsmanStrip": strip, "bowlerStrip": bstrip}
    pship = _pick(mini_in, "partnership", "partner_ship", "partnership_runs")
    if pship is not None:
        mini["partnerShip"] = {"runs": pship if not isinstance(pship, dict) else "%s (%s)" % (_pick(pship, "runs") or 0, _pick(pship, "balls") or 0)}
    if this_over:
        mini["recentOvsStats"] = this_over
    if prev:
        mini["recentOvers"] = prev
    if fow:
        mini["lastWicketInfo"] = "%s %s/%s" % (_pick(fow[-1], "player", "name"), _pick(fow[-1], "runs", "score"), _pick(fow[-1], "wkt_num", "wicket"))
    vd = _pick(fd, "venue_details")
    venue = _pick(fd, "venue") or (vd.get("ground") if isinstance(vd, dict) else None)
    info = {"status": _pick(mini_in, "status") or meta.get("status"), "state": "live",
            "team1": {"teamName": bat_name, "teamSName": bat_short}, "team2": {"teamName": bowl_name, "teamSName": bowl_short or str(bowl_name)[:3].upper()},
            "seriesName": meta.get("series"), "venueInfo": {"ground": venue}, "toss": _pick(fd, "toss")}
    return {"matchInfo": info, "scorecard": {"miniscore": mini, "scoreCard": cards}}

def cla_overlay(match_id):
    if not re.fullmatch(r"\d+", str(match_id)):
        raise UpstreamAPIError("Invalid match ID", 400)
    if match_id not in CLA_META:
        try:
            cla_matches()
        except Exception:
            pass
    sc = com = facts = err = None
    try:
        sc = cla_get("/cricket/scorecard/" + match_id, ttl=CLA_DETAIL_SECONDS)
    except UpstreamAPIError as exc:
        err = None if exc.status_code == 404 else exc
    try:
        com = cla_get("/cricket/commentary/" + match_id, ttl=CLA_DETAIL_SECONDS)
    except UpstreamAPIError as exc:
        err = err or (None if exc.status_code == 404 else exc)
    try:
        facts = cla_get("/cricket/match-facts/" + match_id, ttl=3600)
    except UpstreamAPIError:
        facts = None
    if sc is None and com is None and err:
        raise err
    return cla_to_overlay(match_id, CLA_META.get(match_id, {}), sc, com, facts)

def _shape(v, depth=0):
    if isinstance(v, dict):
        return {k: _shape(x, depth + 1) for k, x in list(v.items())[:40]} if depth < 4 else "{...}"
    if isinstance(v, list):
        return ["list(%d)" % len(v)] + ([_shape(v[0], depth + 1)] if v and depth < 4 else [])
    return type(v).__name__
# ===================== end CricketLiveApi provider =====================

# ======================= OpenCricket API provider =======================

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

def _team_name(t):
    if isinstance(t, dict):
        return t.get("name") or t.get("abbreviation") or "Team"
    return str(t or "Team")

def _oc_fixture_item(m):
    comp = m.get("competition")
    comp_name = comp.get("name") if isinstance(comp, dict) else comp
    venue = m.get("venue")
    venue = venue.get("name") if isinstance(venue, dict) else venue
    names = [_team_name(t) for t in (m.get("teams") or [])[:2]]
    return {"id": m.get("id") or "", "series": comp_name or "Cricket",
            "title": " vs ".join(names) if names else (m.get("title") or "Match"),
            "status": m.get("status") or m.get("summary") or "Scheduled", "state": "pre", "status_type": "upcoming",
            "start_time_ms": _iso_ms(m.get("start")), "venue": venue or "", "demo": False}

def oc_matches():
    """Live + upcoming (next 7 days) + finished since yesterday. Live/upcoming need the OpenCricket Developer plan."""
    from datetime import datetime, timedelta, timezone
    PLAN_NOTE["text"] = None
    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    since_ms = int(datetime(yesterday.year, yesterday.month, yesterday.day, tzinfo=timezone.utc).timestamp() * 1000)
    items = {}
    developer = True
    try:
        for x in (oc_get("/v1/live", {"state": "all"}, ttl=30).get("data") or []):
            if x.get("id"):
                items[x["id"]] = _oc_live_item(x)
    except UpstreamAPIError as exc:
        if exc.status_code != 403:
            raise
        developer = False
    if developer:
        try:
            fx = oc_get("/v1/fixtures", {"from": today.isoformat(), "to": (today + timedelta(days=6)).isoformat()}, ttl=600)
            for x in (fx.get("data") or []):
                if x.get("id"):
                    items.setdefault(x["id"], _oc_fixture_item(x))
        except UpstreamAPIError:
            pass
    try:
        past = oc_get("/v1/matches", {"from": yesterday.isoformat(), "limit": "30"}, ttl=900)
        for x in (past.get("data") or []):
            if x.get("id"):
                items.setdefault(x["id"], _oc_past_item(x))
    except UpstreamAPIError:
        if not items:
            raise
    result = [m for m in items.values()
              if not (m["status_type"] == "completed" and m.get("start_time_ms") and m["start_time_ms"] < since_ms)]
    if not developer:
        PLAN_NOTE["text"] = "OpenCricket free plan has no live or upcoming matches (Developer plan needed). Showing finished matches only."
        if not result:
            data = oc_get("/v1/matches", {"limit": "8"}, ttl=900)
            result = [_oc_past_item(x) for x in (data.get("data") or [])]
            PLAN_NOTE["text"] += " No match finished in the last day, so older ones are shown."
    def sort_key(m):
        order = {"live": 0, "upcoming": 1, "completed": 2}.get(m["status_type"], 3)
        t = m.get("start_time_ms") or 0
        return (order, t if order < 2 else -t)
    return sorted(result, key=sort_key)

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
    if not (CLA_KEY or OC_KEY or API_KEY):
        errors = [{"feed": "live", "message": "No API key found on Render. Add CRICKETLIVEAPI_KEY (your Cricket Live API token) in Environment and redeploy.", "status_code": 401}]
        return demo_matches(errors), errors
    if PROVIDER == "cricketliveapi":
        try:
            matches, errors = cla_matches()
        except Exception as exc:
            print("CricFun cla_matches failed: %s: %s" % (type(exc).__name__, exc), flush=True)
            errors.append({"feed": "live", "message": "Unable to load matches (%s: %s)." % (type(exc).__name__, exc), "status_code": None})
        for e in errors:
            print("CricFun feed error [%s]: %s" % (e.get("feed"), e.get("message")), flush=True)
        if not matches and errors:
            return demo_matches(errors), errors
        return matches, errors
    if PROVIDER == "opencricket":
        try:
            matches = oc_matches()
        except UpstreamAPIError as exc:
            errors.append({"feed": "live", "message": str(exc), "status_code": exc.status_code})
        except Exception as exc:
            errors.append({"feed": "live", "message": "Unable to load matches (%s: %s)." % (type(exc).__name__, exc), "status_code": None})
        if not matches and errors:
            return demo_matches(errors), errors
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
        return demo_matches(errors), errors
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
    return render_template("index.html", matches=matches, errors=errors, demo_mode=demo_mode, note=PLAN_NOTE["text"])

@app.route("/match/<match_id>")
def match_page(match_id):
    demo = next((m for m in DEMO_MATCHES if m["id"] == match_id), None)
    if demo:
        match = {"id":match_id,"title":demo["title"],"status":demo["status"],"series":demo["series"]}
    elif PROVIDER == "cricketliveapi":
        meta = CLA_META.get(match_id)
        if not meta:
            try:
                cla_matches()
            except Exception:
                pass
            meta = CLA_META.get(match_id) or {}
        match = {"id": match_id, "title": meta.get("title") or "Match " + str(match_id), "status": meta.get("status") or "Match", "series": meta.get("series") or "Cricket"}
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
    if PROVIDER == "cricketliveapi":
        try:
            return jsonify(cla_overlay(match_id))
        except UpstreamAPIError as exc:
            return jsonify({"error": str(exc)}), exc.status_code or 502
        except Exception:
            return jsonify({"error": "Unable to load this match right now."}), 502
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
    configured = {"cricketliveapi": bool(CLA_KEY), "opencricket": bool(OC_KEY)}.get(PROVIDER, bool(API_KEY))
    out = {"status": "ok", "provider": PROVIDER, "key_source": KEY_SOURCE, "api_key_configured": configured, "cache_seconds": CACHE_SECONDS}
    # /health?test=1 checks the key (uses a few API requests, never shows the key).
    # /health?probe=<match_id> shows the JSON *structure* (not values) of that match's API responses.
    if request.args.get("test") or request.args.get("probe"):
        if PROVIDER == "cricketliveapi":
            for kind, path in (("live", "/cricket/matches/live"), ("upcoming", "/cricket/matches/upcoming"), ("recent", "/cricket/matches/recent")):
                try:
                    body = cla_get(path, ttl=0)
                    items = _cla_list(body)
                    out["test_" + kind] = {"ok": True, "count": len(items), "first_item_keys": sorted(items[0].keys()) if items and isinstance(items[0], dict) else []}
                except UpstreamAPIError as exc:
                    out["test_" + kind] = {"ok": False, "error": str(exc), "status_code": exc.status_code}
            mid = request.args.get("probe")
            if mid and re.fullmatch(r"\d+", mid):
                for name in ("scorecard", "live-scorecard", "commentary", "match-facts"):
                    try:
                        out["probe_" + name] = _shape(cla_get("/cricket/%s/%s" % (name, mid), ttl=0))
                    except UpstreamAPIError as exc:
                        out["probe_" + name] = "ERROR: " + str(exc)
        elif PROVIDER == "opencricket":
            try:
                oc_get("/v1/matches", {"limit": "1"}, ttl=0)
                out["key_test"] = "OK: OpenCricket accepted the key (matches endpoint works)"
                try:
                    oc_get("/v1/live", {"state": "in"}, ttl=0)
                    out["live_scores"] = "available (Developer plan or higher)"
                except UpstreamAPIError as exc:
                    out["live_scores"] = "NOT available on this plan" if exc.status_code == 403 else "error: " + str(exc)
            except UpstreamAPIError as exc:
                out["key_test"] = "FAILED: " + str(exc)
                out["status_code"] = exc.status_code
        else:
            out["key_test"] = "Provider is RapidAPI. Set CRICKETLIVEAPI_KEY to use CricketLiveApi."
    return jsonify(out)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)