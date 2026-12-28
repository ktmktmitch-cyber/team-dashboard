"""Pull the team's training data from intervals.icu and build the dashboard page.

Runs on GitHub Actions. Needs one secret: INTERVALS_API_KEY (the coach's API key
from intervals.icu -> Settings -> Developer Settings). Uses only the Python
standard library, so there is nothing to install.

Who is on the dashboard:
  - everyone the API key's account coaches or follows on intervals.icu, plus the coach
  - riders.json can rename riders, add riders by ID, or hide them
"""

import base64
import datetime as dt
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

API = "https://intervals.icu/api/v1"
TZ = ZoneInfo(os.environ.get("TEAM_TIMEZONE", "America/Indiana/Indianapolis"))
# Activity types that count toward hours and miles: every kind of ride (road, gravel,
# MTB, indoor/virtual, trainer, track, cyclocross, e-bike), every kind of run and every
# kind of swim (pool and open water). Lifting and other workouts don't count toward
# hours; their training load still shows in fitness/fatigue/form from intervals.icu.
# Matched case-insensitively anywhere in the type, so Ride, VirtualRide (Zwift, Peloton,
# MyWhoosh, Garmin "Indoor Cycling"), MountainBikeRide, GravelRide, EBikeRide,
# EMountainBikeRide, TrackRide, Cyclocross, Velomobile, Handcycle, Run, TrailRun,
# VirtualRun, Swim and OpenWaterSwim all count.
COUNTED_TYPES = ("ride", "cycl", "velomobile", "handcycle", "peloton", "spin", "run", "swim")


def counts(activity_type):
    t = (activity_type or "").lower()
    return any(k in t for k in COUNTED_TYPES)


POWER_DURATIONS = [(5, "5 s", "p5s"), (60, "1 min", "p1m"), (180, "3 min", "p3m"),
                   (720, "12 min", "p12m"), (1200, "20 min", "p20m")]
HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- API access

def _auth_header():
    key = os.environ.get("INTERVALS_API_KEY", "").strip().strip('"').strip("'")
    if key.upper().startswith("API_KEY:"):
        key = key[8:]
    if not key:
        sys.exit("INTERVALS_API_KEY is not set. Add it under Settings -> Secrets and variables -> Actions.")
    token = base64.b64encode(f"API_KEY:{key}".encode()).decode()
    return {"Authorization": f"Basic {token}", "Accept": "application/json",
            "User-Agent": "team-training-dashboard/1.0 (GitHub Actions; python urllib)"}


def get(path, **params):
    """GET an intervals.icu API path. Returns parsed JSON, or None on 403/404."""
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(4):
        req = urllib.request.Request(url, headers=_auth_header())
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401,):
                sys.exit("intervals.icu rejected the API key (401). Check the INTERVALS_API_KEY secret.")
            if e.code in (403, 404):
                body = e.read().decode("utf-8", "replace")[:200].replace("\n", " ")
                print(f"  ! {e.code} on {path} (no access): {body}")
                return None
            if e.code == 429 or e.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            time.sleep(5 * (attempt + 1))
    print(f"  ! gave up on {path}")
    return None


def send(method, path, body):
    """POST/PUT JSON to intervals.icu. Returns True on success; never stops the run."""
    data = json.dumps(body).encode("utf-8")
    for attempt in range(3):
        headers = dict(_auth_header(), **{"Content-Type": "application/json"})
        req = urllib.request.Request(f"{API}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp.read()
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            print(f"  ! {e.code} on {method} {path}: {e.read().decode('utf-8', 'replace')[:200]}")
            return False
        except urllib.error.URLError:
            time.sleep(5 * (attempt + 1))
    return False


# ---------------------------------------------------------------- roster

def load_settings():
    path = os.path.join(HERE, "riders.json")
    if not os.path.exists(path):
        return {"names": {}, "add": [], "hide": []}
    with open(path, encoding="utf-8") as f:
        s = json.load(f)
    return {"names": s.get("names", {}), "add": s.get("add", []), "hide": s.get("hide", [])}


def _athlete_list(answer):
    """Pull (id, name) pairs out of whatever shape the athletes endpoint returns."""
    out = []
    if isinstance(answer, dict):
        answer = answer.get("athletes") or answer.get("list") or []
    for a in answer or []:
        if not isinstance(a, dict):
            continue
        aid = a.get("id") or a.get("athlete_id")
        name = a.get("name") or a.get("athlete_name") or " ".join(
            x for x in (a.get("firstname"), a.get("lastname")) if x)
        if aid:
            aid = str(aid)
            out.append((aid if aid.startswith("i") else "i" + aid, name or aid))
    return out


COACH = {"id": None, "name": None}


def find_riders(settings):
    riders = {}
    me = get("/athlete/0")
    if not me:
        sys.exit("intervals.icu did not accept the API key (403 on your own account). "
                 "Copy the current key from intervals.icu -> Settings -> Developer Settings and "
                 "update the INTERVALS_API_KEY secret on GitHub. Paste only the key itself.")
    if me.get("id"):
        riders[str(me["id"])] = me.get("name") or str(me["id"])
        COACH["id"] = str(me["id"])
        COACH["name"] = me.get("name") or str(me["id"])
    found = _athlete_list(get("/athletes"))
    if not found:  # older route: the coach's athlete summary lists coached athletes
        found = _athlete_list(get("/athlete/0/athlete-summary.json"))
    for aid, name in found:
        riders.setdefault(aid, name)
    for aid in settings["add"]:
        riders.setdefault(aid, aid)
    for aid in settings["hide"]:
        riders.pop(aid, None)
    # Show first names only, so names stay short and line up; add a last initial if two match.
    first = {aid: (n.split() or [n])[0] for aid, n in riders.items()}
    for aid, n in riders.items():
        parts = n.split()
        clash = sum(1 for f in first.values() if f == first[aid]) > 1
        riders[aid] = f"{parts[0]} {parts[-1][0]}." if clash and len(parts) > 1 else first[aid]
    for aid, name in settings["names"].items():
        if aid in riders:
            riders[aid] = name
    return riders


# ---------------------------------------------------------------- per rider

def best_power(curves_answer):
    """{'56d': {secs: (watts, wkg, activity_id)}, '1y': {...}}, activity names by id."""
    out, names = {}, {}
    if not curves_answer:
        return out, names
    lists = curves_answer.get("list", []) if isinstance(curves_answer, dict) else curves_answer
    for c in lists or []:
        secs = c.get("secs") or []
        vals = c.get("values") or c.get("watts") or []
        wkg = c.get("watts_per_kg") or []
        acts = c.get("activity_id") or []
        table = {}
        for s, _, _ in POWER_DURATIONS:
            if s in secs:
                i = secs.index(s)
                if i < len(vals) and vals[i]:
                    table[s] = (round(vals[i]),
                                round(wkg[i], 1) if i < len(wkg) and wkg[i] else None,
                                acts[i] if i < len(acts) else None)
        out[c.get("id")] = table
    if isinstance(curves_answer, dict):
        for aid, a in (curves_answer.get("activities") or {}).items():
            names[aid] = (a.get("name"), (a.get("start_date_local") or "")[:10])
    return out, names


# Planned workouts and races published to the team (next 2 weeks). Only these categories:
# notes, sick/injured/holiday days and anything else on the calendar stay private.
PUBLISHED_CATEGORIES = ("WORKOUT", "RACE_A", "RACE_B", "RACE_C")


def planned_workouts(aid, today):
    events = get(f"/athlete/{aid}/events", oldest=today.isoformat(),
                 newest=(today + dt.timedelta(days=14)).isoformat()) or []
    out = []
    for e in events:
        if e.get("category") not in PUBLISHED_CATEGORIES:
            continue
        out.append({
            "date": (e.get("start_date_local") or "")[:10],
            "category": e["category"],
            "name": (e.get("name") or "")[:80],
            "type": e.get("type") or "",
            "minutes": round((e.get("moving_time") or 0) / 60) or None,
            "load": e.get("icu_training_load"),
        })
    return sorted(out, key=lambda x: x["date"])[:30]


REST_LOOKBACK_DAYS = 120  # the same history the app loads, so "last rest week" matches the rider's own app


def is_hard(a):
    """A hard session — the same test as the app (trends.ts isHardSession)."""
    t = a.get("type") or ""
    if not t or t == "WeightTraining":
        return False
    secs = a.get("moving_time") or 0
    intensity = (a.get("icu_intensity") or 0) / 100
    hrz = a.get("icu_hr_zone_times") or []
    hr_high = sum(hrz[3:]) if hrz and all(isinstance(x, (int, float)) for x in hrz) else 0
    if not re.search(r"ride|cycl|velomobile|handcycle|peloton|spin", t, re.I):
        return (intensity >= 0.88 and secs >= 1200) or hr_high >= 900
    z = [x.get("secs", 0) for x in (a.get("icu_zone_times") or []) if isinstance(x, dict) and str(x.get("id", "")).startswith("Z")]
    if z and (sum(z[4:]) >= 360 or (z[3] if len(z) > 3 else 0) >= 1200):
        return True
    if intensity >= 0.85 and secs >= 2400:
        return True
    return not z and hr_high >= 900


def week_loads(acts, today):
    """Completed Monday weeks over the last REST_LOOKBACK_DAYS: summed activity training load (TSS) and
    hard sessions — exactly how the app's planner totals a week to spot rest weeks (detectRestWeeks)."""
    def monday_of(d):
        return d - dt.timedelta(days=d.weekday())
    dated = [(dt.date.fromisoformat(a["start_date_local"][:10]), a) for a in acts if a.get("start_date_local")]
    out = []
    monday = monday_of(today + dt.timedelta(days=6 - REST_LOOKBACK_DAYS))
    while monday < monday_of(today):
        week = [a for d, a in dated if monday <= d < monday + dt.timedelta(days=7)]
        out.append({"week": monday.isoformat(), "load": round(sum(a.get("icu_training_load") or 0 for a in week)),
                    "hard": sum(1 for a in week if is_hard(a))})
        monday += dt.timedelta(days=7)
    return out


def day_loads(acts, today):
    """Daily training load (TSS) and hard sessions for the REST_LOOKBACK_DAYS before today, oldest first —
    so the app can spot a rest week on any 7 days in a row, not just a Monday–Sunday week."""
    start = today - dt.timedelta(days=REST_LOOKBACK_DAYS)
    n = REST_LOOKBACK_DAYS
    load, hard = [0.0] * n, [0] * n
    for a in acts:
        if not a.get("start_date_local"):
            continue
        i = (dt.date.fromisoformat(a["start_date_local"][:10]) - start).days
        if 0 <= i < n:
            load[i] += a.get("icu_training_load") or 0
            hard[i] += 1 if is_hard(a) else 0
    return {"from": start.isoformat(), "load": [round(x) for x in load], "hard": hard}


def rider_summary(aid, name, today):
    print(f"- {name} ({aid})")
    monday = today - dt.timedelta(days=today.weekday())
    last_monday = monday - dt.timedelta(days=7)
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)
    eight_weeks_start = monday - dt.timedelta(weeks=7)
    oldest = min(year_start, eight_weeks_start, today - dt.timedelta(days=REST_LOOKBACK_DAYS))

    acts = get(f"/athlete/{aid}/activities", oldest=oldest.isoformat(), newest=today.isoformat())
    if acts is None:
        return {"id": aid, "rider": name, "state": "blocked"}, []

    hidden = 0
    rides, feed, recent_rides = [], [], []
    for a in acts:
        if not a.get("type"):  # Strava-only activities come back as empty stubs
            hidden += 1
            continue
        day = dt.date.fromisoformat((a.get("start_date_local") or "")[:10])
        rec = {
            "day": day,
            "is_ride": counts(a["type"]),
            "secs": a.get("moving_time") or 0,
            "meters": a.get("distance") or 0,
        }
        rides.append(rec)
        if rec["is_ride"]:
            recent_rides.append({
                "start": a.get("start_date_local") or "", "date": day.isoformat(),
                "name": a.get("name") or "", "type": a["type"],
                "hours": round(rec["secs"] / 3600, 1),
                "miles": round(rec["meters"] / 1609.344, 1) if rec["meters"] else None,
                "avg_watts": round(a["icu_average_watts"]) if a.get("icu_average_watts") else None,
                "np": round(a["icu_weighted_avg_watts"]) if a.get("icu_weighted_avg_watts") else None,
                "load": a.get("icu_training_load"),
            })
        if day >= today - dt.timedelta(days=13):
            feed.append({
                "rider": name, "start": a.get("start_date_local") or "", "date": day.isoformat(),
                "name": a.get("name") or "", "type": a["type"],
                "hours": round(rec["secs"] / 3600, 1),
                "miles": round(rec["meters"] / 1609.344, 1) if rec["meters"] else None,
                "load": a.get("icu_training_load"),
            })

    def hours(start, end=None):
        secs = sum(r["secs"] for r in rides if r["is_ride"] and r["day"] >= start and (end is None or r["day"] < end))
        return round(secs / 3600, 1)

    year_rides = [r for r in rides if r["is_ride"] and r["day"] >= year_start]

    # Weekly ride hours and miles for the last 8 calendar weeks (oldest first).
    weeks = []
    for i in range(7, -1, -1):
        start = monday - dt.timedelta(weeks=i)
        end = start + dt.timedelta(days=7)
        wk = [r for r in rides if r["is_ride"] and start <= r["day"] < end]
        weeks.append({"week": start.isoformat(),
                      "hours": round(sum(r["secs"] for r in wk) / 3600, 1),
                      "miles": round(sum(r["meters"] for r in wk) / 1609.344),
                      "rides": len(wk)})

    # Fitness, fatigue and form for the last 8 weeks; today's values for the leaderboard.
    fitness = form = None
    trend = []
    well = get(f"/athlete/{aid}/wellness", oldest=(today - dt.timedelta(days=55)).isoformat(), newest=today.isoformat())
    if well:
        days = sorted([w for w in well if w.get("ctl") is not None], key=lambda w: w.get("id", ""))
        for w in days:
            atl = w.get("atl") or 0
            trend.append({"date": w.get("id"), "fitness": round(w["ctl"], 1),
                          "fatigue": round(atl, 1), "form": round(w["ctl"] - atl, 1)})
        if days:
            fitness = round(days[-1]["ctl"])
            form = round(days[-1]["ctl"] - (days[-1].get("atl") or 0))
    newest_ride = next((a for a in sorted(acts, key=lambda a: a.get("start_date_local") or "", reverse=True)
                        if a.get("type") and "Ride" in a["type"] and a.get("icu_rolling_ftp")), None)
    if fitness is None and newest_ride and newest_ride.get("icu_ctl") is not None:
        fitness = round(newest_ride["icu_ctl"])
        form = round(newest_ride["icu_ctl"] - (newest_ride.get("icu_atl") or 0))

    eftp = eftp_wkg = None
    if newest_ride:
        eftp = round(newest_ride["icu_rolling_ftp"])
        if newest_ride.get("icu_weight"):
            eftp_wkg = round(newest_ride["icu_rolling_ftp"] / newest_ride["icu_weight"], 2)

    curves, act_names = best_power(get(f"/athlete/{aid}/power-curves.json", curves="56d,1y", type="Ride"))
    recent, year = curves.get("56d", {}), curves.get("1y", {})

    row = {
        "id": aid, "rider": name, "state": "ok", "hidden_strava": hidden,
        "hours_this_week": hours(monday),
        "hours_last_week": hours(last_monday, monday),
        "hours_month": hours(month_start),
        "hours_ytd": round(sum(r["secs"] for r in year_rides) / 3600, 1),
        "miles_ytd": round(sum(r["meters"] for r in year_rides) / 1609.344),
        "fitness": fitness, "form": form, "eftp_watts": eftp, "eftp_wkg": eftp_wkg,
        "prs": [],
        "weeks": weeks,
        "trend": trend,
        "weekly_load": week_loads(acts, today),
        "daily_load": day_loads(acts, today),
        "recent_rides": sorted(recent_rides, key=lambda r: r["start"], reverse=True)[:10],
        "planned": planned_workouts(aid, today),
    }
    for secs, label, key in POWER_DURATIONS:
        best = recent.get(secs)
        row[key] = best[0] if best else None
        is_pr = bool(best and year.get(secs) and best[0] >= year[secs][0])
        row[key + "_pr"] = is_pr
        if is_pr:
            ride_name, ride_date = act_names.get(best[2], (None, None))
            row["prs"].append({"rider": name, "duration": label, "watts": best[0], "wkg": best[1],
                               "date": ride_date, "ride": ride_name})
    return row, feed


# ---------------------------------------------------------------- build

PLACEHOLDER_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Team dashboard</title></head>
<body style="font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 20px;line-height:1.5">
<h1>The team dashboard has moved</h1>
<p>Team standings are now shown privately in the Training App (Team tab) to the coach and the coach's riders.</p>
</body></html>
"""

# ---------- calendar feeds (subscribe in Google / Apple / Outlook) ----------
# site/cal/<athlete id>.ics: each rider's team rides and meetings (with start times), races and
# planned workouts for the next 8 weeks. Team events a rider said "Not going" to in Training App
# are left out. Anyone with the link can read it, like the dashboard itself.
TEAM_EVENT = re.compile(r"^tacoach-(\d{4}-\d{2}-\d{2})-(teamride|meeting)-([a-z0-9]+)$")
FEED_CATEGORIES = {"WORKOUT", "RACE_A", "RACE_B", "RACE_C"}


def _ics_text(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line):
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode("utf-8")) > 73:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


def rider_declined(aid):
    """Team events this rider said they're not going to (from their synced Training App settings)."""
    try:
        evs = get(f"/athlete/{aid}/events", oldest="2099-12-31", newest="2099-12-31") or []
    except SystemExit:
        raise
    except Exception:
        return set()
    for e in evs:
        if e.get("external_id") == "trainingapp-settings":
            try:
                rsvp = json.loads(e.get("description") or "{}").get("data", {}).get("settings", {}).get("teamRsvp") or {}
            except ValueError:
                return set()
            return {k for k, v in rsvp.items() if v == "not"}
    return set()


# ---------------------------------------------------------------- team note for the Training App
# The Training App shows each rider their team from a hidden note in their own intervals.icu
# calendar, so only the coach and the coach's riders can read the standings. The note holds this
# run's team data (gzip + base64 to keep it small). Same id as the app's own coach publishing, so
# the app and this script update the same note.

TEAM_NOTE_DATE = "2099-12-30"


def team_note_id():
    return f"trainingapp-team-{COACH['id']}"


def feed_base():
    """Where this repository's GitHub Pages site serves riders' calendar feeds (site/cal/)."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/cal/"


def team_note(data):
    doc = {
        "app": "trainingapp-team",
        "v": 1,
        "coach": {"id": COACH["id"], "name": COACH["name"]},
        "source": "action",
        "savedAt": int(time.time() * 1000),
        "feed": feed_base(),
        "gz": base64.b64encode(gzip.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"))).decode("ascii"),
    }
    return {
        "category": "NOTE",
        "start_date_local": f"{TEAM_NOTE_DATE}T00:00:00",
        "type": "Note",
        "name": "Training App team (used by the app — please keep)",
        "description": json.dumps(doc, separators=(",", ":")),
        "external_id": team_note_id(),
    }


def share_team(data, settings):
    if not COACH["id"]:
        return
    note = team_note(data)
    ok, failed = 0, []
    for r in data["riders"]:
        if r.get("state") != "ok":
            continue
        if send("POST", f"/athlete/{r['id']}/events/bulk?upsert=true", [note]):
            ok += 1
        else:
            failed.append(r["rider"])
    # Riders hidden in riders.json no longer see the team
    for aid in settings["hide"]:
        send("PUT", f"/athlete/{aid}/events/bulk-delete", [{"external_id": team_note_id()}])
    total = ok + len(failed)
    print(f"Team note ({len(note['description'])} chars) shared with {ok} of {total} riders"
          + (f"; couldn't write to: {', '.join(failed)}" if failed else "") + ".")


def calendar_feed(aid, name, today):
    events = get(f"/athlete/{aid}/events", oldest=(today - dt.timedelta(days=7)).isoformat(),
                 newest=(today + dt.timedelta(days=56)).isoformat()) or []
    declined = rider_declined(aid)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Training App//Team calendar//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", f"X-WR-CALNAME:{_ics_text(name)} - training",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for e in events:
        ext = e.get("external_id") or ""
        team = TEAM_EVENT.match(ext)
        if team and team.group(3) in declined:
            continue
        if not team and e.get("category") not in FEED_CATEGORIES:
            continue
        start = e.get("start_date_local") or ""
        if len(start) < 10:
            continue
        day = dt.date.fromisoformat(start[:10])
        secs = e.get("moving_time") or 0
        uid = f"{ext or e.get('id')}@{aid}.training-app"
        lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}"]
        # a team event, or a workout you gave a start time in the app: a timed event of its length
        timed = len(start) >= 16 and start[11:16] != "00:00"
        local = dt.datetime.fromisoformat(start[:19]).replace(tzinfo=TZ) if timed else None
        # intervals.icu keeps notes at midnight, so a team ride/meeting's time is read from its description
        at = team and not timed and re.search(r"starts (\d{1,2}):(\d{2}) (AM|PM)", e.get("description") or "")
        if at:
            hour = int(at.group(1)) % 12 + (12 if at.group(3) == "PM" else 0)
            local = dt.datetime.combine(day, dt.time(hour, int(at.group(2))), tzinfo=TZ)
            timed = True
        if timed:
            mins = max(15, round(secs / 60)) if (secs and not team) else 60
            m = team and re.search(r"^(?:Ride|Length): (?:(\d+)h(\d{2})?|(\d+) min)", e.get("description") or "", re.M)
            if m:
                mins = int(m.group(3)) if m.group(3) else int(m.group(1)) * 60 + int(m.group(2) or 0)
            utc = lambda t: t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            lines += [f"DTSTART:{utc(local)}", f"DTEND:{utc(local + dt.timedelta(minutes=mins))}"]
        else:
            lines += [f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}",
                      f"DTEND;VALUE=DATE:{(day + dt.timedelta(days=1)).strftime('%Y%m%d')}"]
        title = e.get("name") or e.get("category") or "Training"
        if e.get("category", "").startswith("RACE_"):
            title = f"Race ({e['category'][-1]}): {title}"
        elif e.get("category") == "WORKOUT" and secs:
            title = f"{title} ({secs // 3600}h{(secs % 3600) // 60:02d})" if secs >= 3600 else f"{title} ({secs // 60} min)"
        lines.append(f"SUMMARY:{_ics_text(title)}")
        desc = (e.get("description") or "").replace("\nReply Going / Not going in Training App.", "")
        loc = re.search(r"^Where: (.+)$", desc, re.M)
        if loc:
            lines.append(f"LOCATION:{_ics_text(loc.group(1).strip())}")
        if desc:
            lines.append(f"DESCRIPTION:{_ics_text(desc[:3000])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def main():
    key = os.environ.get("INTERVALS_API_KEY", "").strip()
    print(f"API key loaded: {len(key)} characters (intervals.icu keys are usually about 24)")
    today = dt.datetime.now(TZ).date()
    settings = load_settings()
    riders = find_riders(settings)
    print(f"Riders found: {len(riders)}")

    rows, feed = [], []
    for aid, name in riders.items():
        row, rider_feed = rider_summary(aid, name, today)
        rows.append(row)
        feed.extend(rider_feed)

    feed.sort(key=lambda a: a["start"], reverse=True)
    data = {
        "updated": dt.datetime.now(TZ).strftime("%a %b %-d, %-I:%M %p"),
        "today": today.isoformat(),
        "riders": rows,
        "feed": feed[:30],
    }

    # The team standings are no longer published on the public web page or committed to the
    # repository: riders see them privately in the Training App (from the team note below).
    os.makedirs(os.path.join(HERE, "site"), exist_ok=True)
    with open(os.path.join(HERE, "site", "index.html"), "w", encoding="utf-8") as f:
        f.write(PLACEHOLDER_PAGE)
    # The same numbers, privately, in each rider's intervals.icu calendar for the Training App
    try:
        share_team(data, settings)
    except SystemExit:
        raise
    except Exception as e:  # sharing failing shouldn't stop the dashboard
        print(f"Team note: {e}")
    # Calendar feeds riders subscribe to (Settings -> Your calendar app in Training App)
    os.makedirs(os.path.join(HERE, "site", "cal"), exist_ok=True)
    feeds = 0
    for aid, name in riders.items():
        try:
            ics = calendar_feed(aid, name, today)
        except SystemExit:
            raise
        except Exception as e:  # one rider's calendar failing shouldn't stop the dashboard
            print(f"Calendar feed for {name}: {e}")
            continue
        with open(os.path.join(HERE, "site", "cal", f"{aid}.ics"), "w", encoding="utf-8", newline="") as f:
            f.write(ics)
        feeds += 1
    print(f"Built {feeds} calendar feeds in site/cal/.")
    ok = sum(1 for r in rows if r["state"] == "ok")
    print(f"Shared the team with {ok} of {len(rows)} riders (team note).")


if __name__ == "__main__":
    main()
