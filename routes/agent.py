"""Boss v3.2: Groq tool-calling agent that can drive the whole app.
Hierarchy: 7 domain tools (leads, scout, send, tpl, media, insight, sys) + ask_user. Each domain takes op=<action>.
Read ops run at once; every write op becomes an approval card (nothing changes until Vansh taps).
v3.2: the MODEL thinks (regions, synonyms, defaults, advice); the CODE only verifies (map check, validation, approval).
  - no place data in code: unknown/ambiguous place -> tool returns a `next` hint, the model splits/retries/asks
  - scout.plan takes `total`; code splits it across cities, same type merged
  - approval cards live in the DB (survive restarts and multiple workers)
  - lean prompt + schemas for gpt-oss (fewer tokens)
Debug: BOSS_DEBUG=1 in dev. Leave unset/0 in production."""
import os, re, ast, json, math, uuid, time, logging, collections, threading, datetime as dt, requests
from flask import Blueprint, request, jsonify
import pipeline as P
import wa, sbstore
from core import JOB, SJ, OUTREACH, claim, rows, clamp, busy_state
from templating import render_tpl
from .settings import get_templates, clean_templates
from .leads import lead_filter, SORTS
from .whatsapp import wa_cfg
from .media import media_list, pub as media_pub
from .find import geocode

bp = Blueprint("agent", __name__)
GROQ = "https://api.groq.com/openai/v1/chat/completions"
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
AG = dict(running=False, stop=False, city="", category="", target=0, added=0, areas=[], i=-1, done=[], msg="idle", v=0)
REFRESH = set()   # what the UI must reload after a turn

# ---------- live "what is Boss doing" status, polled by the UI (keyed by domain.op) ----------
TH = dict(on=False, step="")
STEPS = {"leads.lookup": "looking up the lead", "leads.list": "searching your leads", "leads.get": "opening the lead", "leads.cats": "checking lead types",
         "leads.set": "preparing the update", "leads.del": "preparing the delete", "leads.front": "queueing the lead",
         "scout.start": "setting up the search", "scout.plan": "planning the campaign", "scout.quick": "setting up the search",
         "scout.status": "checking the search", "scout.stop": "preparing the stop", "scout.areas": "picking areas",
         "send.plan": "building the send card", "send.status": "checking the send", "send.stop": "preparing the stop", "send.queue": "peeking at the queue",
         "tpl.list": "reading your templates", "tpl.save": "rewriting the template", "tpl.use": "preparing the switch", "tpl.del": "preparing the delete", "tpl.preview": "rendering the message",
         "media.list": "checking your media", "media.toggle": "preparing the media change", "media.del": "preparing the delete",
         "insight.overview": "checking your numbers", "insight.next": "working out what's next", "insight.cover": "checking area coverage", "insight.runs": "reading run history", "insight.run": "opening the run",
         "sys.cfg": "reading settings", "sys.setcfg": "preparing the settings change", "sys.wa": "checking whatsapp", "sys.sync": "preparing the backup", "sys.reset": "preparing the reset",
         "sys.remember": "noting that down", "sys.forget": "preparing to forget", "ask_user": "working out what to ask"}


def think(step): TH.update(on=True, step=step)


# ---------- debug (off unless BOSS_DEBUG=1) ----------
DEBUG = os.getenv("BOSS_DEBUG", "0") == "1"
log = logging.getLogger("boss")
log.setLevel(logging.DEBUG if DEBUG else logging.WARNING)
if not log.handlers:
    _h = logging.StreamHandler(); _h.setFormatter(logging.Formatter("%(asctime)s [boss] %(message)s")); log.addHandler(_h)
TRACE = collections.deque(maxlen=300); SEQ = [0]


def dbg(event, **kw):
    """No-op unless BOSS_DEBUG=1, so nothing sensitive is stored or logged in production."""
    if not DEBUG: return
    SEQ[0] += 1
    TRACE.append(dict(seq=SEQ[0],t=dt.datetime.now().strftime("%H:%M:%S"),kind=event,**kw))
    log.debug("%s %s", event, json.dumps(kw, default=str)[:800])

# Static part first (cache-friendly prefix). Dynamic context goes in a second system message.
SYSTEM = """You are Boss, chief of staff in Vansh's WhatsApp lead-gen app (India, small-business outreach). Call him "Vansh Boss". Goal: more replies and clients with least effort from him.
Voice: gen-z hype bro, lowercase ok, slang ok, under 50 words unless he wants detail, exact numbers, no emoji unless he uses one. Never print [ctx].

You read everything via tools and propose changes as approval cards he taps. You never change or send anything yourself; never say done when only queued, never claim a card unless you called a tool this turn.

Think on every message:
1. Question, idea or command? Answer the real need. Questions ("where can I find", "should I", "can you tell me") get a real text answer with reasons and his numbers (use insight/leads reads); add a card only if the next step is obvious.
2. Use [ctx], MEMORY, LIVE and chat before asking anything.
3. Missing detail: decide it, say it in one line, build the card so he can just tap or correct. Ask only if answers lead to truly different outcomes: one short question, your suggestion as a button.
4. Use your own India knowledge: split regions/metros (any, e.g. Delhi NCR, Tricity, Konkan) into real cities yourself; synonyms = ONE business type ("property dealer" = "real estate dealer": one step). Total he says = scout.plan total; code splits it.
5. Tool error or clarify=true: follow its `next`, don't pass it to him unless it says to.
6. Flag flaws briefly (saturated area, daily limit, WhatsApp off) and offer the better path.

Rules: act only via function calling, never write tool names/call syntax. Follow-ups on a card ("make it 3000", "add noida") = call the tool again with the change. Chain reads yourself, call independent ops together. "you decide/whatever": pick and call now.
Intents: name/phone = lead lookup; one lead send.plan(q), batch send.plan(n|filters), resends allowed (card warns), WhatsApp off still builds the card. "first in queue" leads.front (ready only). "what next" insight.next then top 2 moves. Find: scout.start (one type+place), scout.plan (several types/places or a region; total), scout.quick only for one exact spot or if he names OSM/Google (Google costs quota). Never ask per_area/areas. Lists leads.list/get/cats; progress scout.status/send.status; history insight.runs/run; coverage insight.cover. Clean-up leads.set (bulk needs all=true + filter); leads.del only if he says delete; sys.reset only if asked.
Templates: never ask him to paste. tpl.list, rewrite the ACTIVE one keeping language, tone, emoji, links, last line "Reply STOP to opt out."; change only what he asked; tpl.save as NEW (no id, name "<old> v2", activate=false); replace/activate only if he says so. Vars {name} {type} {rating} {reviews} {address} {website} {date}; include {name}; under 600 chars. tpl.preview shows it on a lead.
Media: media.list/toggle/del (uploads only in Settings). Settings: sys.setcfg; refuse gap under 20s or daily limit over 60 unless he insists twice; durable preference sys.remember. Mention a running search/send in one line.
End with ONE short "want me to ...?" only if your tools can do it and no card is waiting."""

DYN = "Today {today}. LIVE: {live}\nMEMORY:\n{mem}"


class ToolFail(RuntimeError): pass


def _wait(r):
    """Seconds to wait on a 429: Groq says 'try again in 2.17s' in the message."""
    m = re.search(r"try again in ([\d.]+)\s*(ms|s)", r.text or "")
    w = (float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)) if m else float(r.headers.get("retry-after") or 2)
    return min(w + 0.5, 15)


def groq(messages, tools=None, json_mode=False, effort="low", cap=1500):
    key = os.getenv("GROQ_API_KEY")
    if not key: raise RuntimeError("GROQ_API_KEY is missing in .env")
    body = dict(model=MODEL, messages=messages, temperature=0.2)
    if "gpt-oss" in MODEL: body.update(reasoning_effort=effort, max_completion_tokens=cap)   # Groq accepts low|medium|high only
    if tools: body.update(tools=tools, tool_choice="auto")
    if json_mode: body["response_format"] = {"type": "json_object"}
    for attempt in range(4):
        t0 = time.time()
        r = requests.post(GROQ, headers={"Authorization": "Bearer " + key}, json=body, timeout=60)
        ms = int((time.time() - t0) * 1000)
        if r.status_code == 429 and attempt < 3:
            think("hit the rate limit, retrying"); wait = _wait(r); dbg("groq_429", model=MODEL, wait=wait); time.sleep(wait); continue
        break
    if r.status_code >= 400:
        err = {}
        try: err = r.json()["error"]; msg = err["message"]
        except Exception: msg = f"Groq error {r.status_code}"
        log.warning("groq %s %s code=%s", MODEL, r.status_code, err.get("code"))   # always logged, no content
        dbg("groq_error", model=MODEL, status=r.status_code, body=r.text[:500])
        if err.get("code") == "tool_use_failed": raise ToolFail(msg)
        raise RuntimeError(msg)
    j = r.json(); m = j["choices"][0]["message"]
    dbg("groq", model=MODEL, ms=ms, usage=j.get("usage"), tools=[c["function"]["name"] for c in (m.get("tool_calls") or [])], text=(m.get("content") or "")[:300])
    return m


def kvj(k, d):
    c = P.db()
    try: return json.loads(P.get_setting(c, k) or "null") or d
    except Exception: return d
    finally: c.close()


def kvs(k, v):
    c = P.db()
    try: P.set_setting(c, k, json.dumps(v))
    finally: c.close()


# ---------- approval cards: stored in the DB so they survive restarts / several workers ----------
def pend_put(uid, v):
    d = {k: x for k, x in kvj("agent_pend", {}).items() if time.time() - x.get("t", 0) < 21600}   # keep 6h
    d[uid] = dict(v=v, t=time.time()); kvs("agent_pend", dict(list(d.items())[-40:]))


def pend_pop(uid):
    d = kvj("agent_pend", {}); x = d.pop(uid, None)
    if x is not None: kvs("agent_pend", d)
    return x["v"] if x else None


def pub(): return {k: v for k, v in AG.items() if k != "stop"}
def bump(**kw): AG.update(kw); AG["v"] += 1


# ================= sys: memory =================
def t_remember(a):
    m = kvj("agent_mem", []); f = str(a.get("fact", "")).strip()[:300]
    if not f: return dict(error="empty")
    m = (m + [f])[-40:]; kvs("agent_mem", m); return dict(ok=True, memories=len(m))


def t_forget(a):
    m = kvj("agent_mem", []); k = str(a.get("contains", "")).lower()
    n = [x for x in m if k not in x.lower()]; kvs("agent_mem", n); return dict(removed=len(m) - len(n))


# ================= insight: stats, hints, history =================
def t_overview(_):
    c = P.db()
    try:
        q = lambda s, *a: c.execute(s, a or None).fetchone()[0]
        day = (dt.datetime.now() - dt.timedelta(hours=24)).isoformat(timespec="seconds")
        return dict(total=q("SELECT COUNT(*) FROM leads WHERE dup_of IS NULL"), ready_to_message=P.sendable_count(c),
                    with_phone=q("SELECT COUNT(*) FROM leads WHERE dup_of IS NULL AND phone IS NOT NULL"),
                    contacted=q("SELECT COUNT(*) FROM leads WHERE outreach!='new'"),
                    warm=q("SELECT COUNT(*) FROM leads WHERE outreach IN ('replied','interested')"),
                    new_last_24h=q("SELECT COUNT(*) FROM leads WHERE dup_of IS NULL AND first_seen>?", day),
                    sent_today=P.sent_today(c), daily_limit=int(P.get_setting(c, "daily_limit")),
                    whatsapp=wa.state["status"], search_running=bool(JOB["running"]), send_running=bool(SJ["running"]), plan=pub())
    finally: c.close()


def covered():
    out = {}
    for r in rows("SELECT query, location, COALESCE(SUM(added),0) AS new, COUNT(*) AS runs, MAX(at) AS last FROM runs "
                  "WHERE source!='whatsapp' AND location IS NOT NULL AND location!='' GROUP BY query, location ORDER BY MAX(at) DESC LIMIT 150"):
        out.setdefault(r["query"].lower(), []).append(dict(area=r["location"], new=int(r["new"]), runs=r["runs"], last=r["last"][:10]))
    return out


def t_insights(a):
    cov = covered(); cat = (a.get("category") or "").lower()
    recent = rows("SELECT query, location, added, status, at FROM runs WHERE source!='whatsapp' ORDER BY id DESC LIMIT 8")
    return dict(covered_by_category={k: v[:25] for k, v in cov.items() if not cat or cat in k},
                saturated=[f"{k} / {x['area']}" for k, v in cov.items() for x in v if x["runs"] >= 2 and x["new"] < 3],
                last_runs=[dict(r) for r in recent], overview=t_overview(None))


def t_next(_):
    """Facts + ranked hints for 'what should I do next / how am I doing'."""
    o = t_overview(None); room = max(0, o["daily_limit"] - o["sent_today"]); tips = []
    if o["whatsapp"] != "ready": tips.append(f"WhatsApp is {o['whatsapp']}: connect it in Settings, nothing sends until then")
    if o["ready_to_message"] and room: tips.append(f"{min(o['ready_to_message'], room)} ready leads can go out today ({room} sends left)")
    if o["ready_to_message"] < 50: tips.append("send queue is thin: run a search for more leads")
    if o["contacted"] >= 100 and o["warm"] == 0: tips.append(f"{o['contacted']} contacted and 0 replies: the template is the weak spot, test a new version")
    sat = t_insights({})["saturated"]
    if sat: tips.append("saturated, skip these: " + ", ".join(sat[:4]))
    if o["search_running"]: tips.append("a search is running, check its progress")
    if o["send_running"]: tips.append("a send is running, check its progress")
    return dict(overview=o, tips=tips)


def t_runs(a):
    kind, lim = a.get("kind"), clamp(int(a.get("limit") or 6), 1, 15)
    w = "WHERE source='whatsapp'" if kind == "send" else "WHERE source!='whatsapp'" if kind == "search" else ""
    out = []
    for r in rows(f"SELECT id,at,query,source,fetched,added,changed,status,location,error FROM runs {w} ORDER BY id DESC LIMIT ?", lim):
        d = dict(r); d["at"] = str(d["at"])[:16]
        if d["source"] == "whatsapp": d["sent"], d["failed"] = d.pop("added"), d.pop("changed"); d.pop("fetched")   # send runs store sent/failed in added/changed
        out.append({k: v for k, v in d.items() if v not in (None, "")})
    return dict(runs=out)


def t_run(a):
    try: rid = int(a.get("rid"))
    except (TypeError, ValueError): return dict(error="rid required (get it from insight.runs)")
    r = rows("SELECT id,at,query,source,requested,fetched,added,changed,calls,location,status,finished_at,error,no_contact FROM runs WHERE id=?", rid)
    if not r: return dict(error="no such run")
    ev = rows("SELECT at,kind,text FROM run_events WHERE run_id=? ORDER BY id DESC LIMIT 8", rid)
    return dict(run={k: v for k, v in dict(r[0]).items() if v not in (None, "")}, events=[dict(at=str(e["at"])[11:19], kind=e["kind"], text=str(e["text"])[:160]) for e in ev])


# ================= leads =================
def fsrc(a):
    """Model args -> the dict lead_filter() expects. Bool-ish flags become '1'; contacted keeps 0/1."""
    s = {}
    for k in ("q", "status", "min_score", "min_rating"):
        if a.get(k) not in (None, "", 0): s[k] = a[k]
    if a.get("cat"): s["category"] = a["cat"]
    for k in ("mobile", "phone", "website", "email", "ready"):
        if a.get(k): s[k] = "1"
    if a.get("contacted") is not None: s["contacted"] = "1" if a["contacted"] else "0"
    return s


def t_search(a):
    w, p = lead_filter(fsrc(a)); lim = clamp(int(a.get("limit") or 8), 1, 20); off = max(0, int(a.get("offset") or 0))
    order = SORTS.get(a.get("sort"), SORTS["score"])
    c = P.db()
    try:
        total = c.execute(f"SELECT COUNT(*) FROM leads WHERE {w}", p).fetchone()[0]
        items = [dict(x) for x in c.execute(f"SELECT id,name,category,phone,score,outreach,address FROM leads WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?", p + [lim, off])]
    finally: c.close()
    return dict(total_matching=total, top=items)


def t_find_lead(a):
    """Look up ONE person/business by name or phone, any status (not limited to ready leads)."""
    q = str(a.get("q") or a.get("query") or "").strip(); toks = [t for t in re.split(r"\s+", q) if t][:5]; digits = re.sub(r"\D", "", q)
    if not toks: return dict(error="q required")
    w = "dup_of IS NULL AND ((" + " AND ".join(["name ILIKE ?"] * len(toks)) + ")" + (" OR phone LIKE ?" if len(digits) >= 6 else "") + ")"
    args = [f"%{t}%" for t in toks] + ([f"%{digits[-10:]}%"] if len(digits) >= 6 else [])
    c = P.db()
    try: rs = [dict(x) for x in c.execute(f"SELECT id,name,category,phone,is_mobile,score,outreach,contacted_at FROM leads WHERE {w} ORDER BY score DESC LIMIT 6", args)]
    finally: c.close()
    return dict(count=len(rs), matches=rs)


def t_lead_get(a):
    """Full record: notes, rating, website, status and the last 5 field changes."""
    lid = str(a.get("id") or "")
    if not lid:
        m = t_find_lead(a)
        if m.get("error") or m["count"] != 1: return dict(error="Need exactly one lead (pass id or a specific q).", matches=m.get("matches", []))
        lid = str(m["matches"][0]["id"])
    c = P.db()
    try:
        r = c.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
        if not r: return dict(error="not found")
        d = {k: (r[k][:160] if isinstance(r[k], str) else r[k]) for k in r.keys() if k not in ("hash", "priority")}
        d["changes"] = [dict(x) for x in c.execute("SELECT at,field,old,new FROM changes WHERE lead_id=? ORDER BY id DESC LIMIT 5", (lid,))]
    finally: c.close()
    return d


def t_cats(a):
    r = rows("SELECT category AS name, COUNT(*) AS n FROM leads WHERE dup_of IS NULL AND category IS NOT NULL AND category != '' GROUP BY category ORDER BY COUNT(*) DESC, category LIMIT ?", clamp(int(a.get("limit") or 25), 1, 60))
    return dict(categories=[[x["name"], x["n"]] for x in r])


def pick_leads(a):
    """Resolve the lead(s) a write op targets: ids / id / one lookup by q / all=true + filters. Returns (ids, sample_names, error)."""
    ids = [str(i) for i in (a.get("ids") or [])]
    if not ids and a.get("id"): ids = [str(a["id"])]
    c = P.db()
    try:
        if not ids and a.get("all"):
            s = fsrc(a)
            if not s: return None, None, dict(error="Refusing to touch every lead: add a filter (cat, status, min_score, q...).")
            w, p = lead_filter(s); ids = [str(r[0]) for r in c.execute(f"SELECT id FROM leads WHERE {w} LIMIT 5001", p)]
        elif not ids and a.get("q"):
            m = t_find_lead(a)["matches"]
            if len(m) != 1: return None, None, dict(error="Need exactly one lead. Several or none matched: use ids, or all=true with filters.", matches=m)
            ids = [str(m[0]["id"])]
        if not ids: return None, None, dict(error="No lead given: pass ids, q (one lead) or all=true with filters.")
        if len(ids) > 5000: return None, None, dict(error="Too many leads (max 5000). Narrow the filter.")
        names = [r["name"] for r in c.execute("SELECT name FROM leads WHERE id = ANY(?) LIMIT 3", (ids,))]
        if not names: return None, None, dict(error="No such lead.")
    finally: c.close()
    return ids, names, None


def t_lead_set(a):
    """Set status and/or notes (same effects as PATCH /api/leads/<id> and the bulk status action)."""
    ids, to, notes = a["ids"], a.get("to"), a.get("notes"); n = 0
    c = P.db()
    try:
        if notes is not None:
            for lid in ids[:50]:
                r = c.execute("SELECT outreach FROM leads WHERE id=?", (lid,)).fetchone()
                if r: P.set_outreach(c, lid, to or r["outreach"], str(notes)[:1000]); n += 1
        elif to:
            n = c.execute("UPDATE leads SET contacted_at = CASE WHEN outreach='new' AND ? != 'new' THEN ? ELSE contacted_at END, outreach=? WHERE id = ANY(?)", (to, P.now(), to, ids)).rowcount
        if to: c.execute("UPDATE leads SET priority=0 WHERE id = ANY(?)", (ids,))
        c.commit()
    finally: c.close()
    REFRESH.update(["leads", "queue", "stats"]); return dict(ok=True, updated=n)


def t_lead_del(a):
    ids = a["ids"]; c = P.db()
    try:
        c.execute("UPDATE leads SET dup_of=NULL WHERE dup_of = ANY(?)", (ids,))
        c.execute("DELETE FROM changes WHERE lead_id = ANY(?)", (ids,))
        n = c.execute("DELETE FROM leads WHERE id = ANY(?)", (ids,)).rowcount; c.commit()
    finally: c.close()
    REFRESH.update(["leads", "queue", "stats"]); return dict(ok=True, deleted=n)


def t_queue_front(a):
    """Move ready lead(s) to the front of the send queue (same logic as /api/leads/<id>/front)."""
    ids = [str(i) for i in (a.get("ids") or [])][:50]
    if (a.get("q") or a.get("query")) and not ids:
        m = t_find_lead(a)["matches"]
        if len(m) != 1: return dict(error="Need exactly one matching lead.", matches=m)
        ids = [str(m[0]["id"])]
    if not ids: return dict(error="No lead given")
    c = P.db(); moved = 0; base = int(time.time() * 1000)
    try:
        for k, lid in enumerate(ids):
            if c.execute(f"SELECT 1 FROM leads WHERE id=? AND {P.SENDABLE}", (lid,)).fetchone():
                c.execute("UPDATE leads SET priority=? WHERE id=?", (base + len(ids) - k, lid)); moved += 1
        c.commit()
    finally: c.close()
    if not moved: return dict(error="Not in the send queue (already contacted, no mobile number, or excluded). Open the lead and send it by hand.")
    REFRESH.add("queue"); return dict(ok=True, moved=moved)


# ================= scout: places + areas =================
# The map only VERIFIES places; it holds no place knowledge. Regions, metros, synonyms are the model's job.
# Unknown/ambiguous places never start a search: the tool returns a `next` hint and the model decides (split, retry, or ask).
UA = {"User-Agent": "leadpipe/1.4 (set-your-email@example.com)"}   # Nominatim policy: put a real contact email here
OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
PLACE = {}   # query / label (lowercase) -> resolved place, lives for the process
GENERIC = ["Railway Station", "Main Market", "Bus Stand", "Civil Lines", "Old City", "Sadar Bazar", "Industrial Area", "New Town", "Highway", "Central"]
SETTLE = {"city", "town", "village", "suburb", "municipality", "city_district", "hamlet", "state_district", "county", "district"}   # real settlements only, no hotels/schools
PHOTON_OK = {"city", "town", "village", "suburb", "district", "county", "locality"}


def _get(url, **kw):
    try:
        r = requests.get(url, headers=UA, timeout=20, **kw); r.raise_for_status(); return r.json()
    except Exception: return None


def _label(addr, fallback):
    name = next((addr[k] for k in ("city", "town", "village", "municipality", "suburb", "county") if addr.get(k)), fallback.split(",")[0])
    st = addr.get("state") or addr.get("state_district") or ""
    return f"{name}, {st}" if st else name


def _box(lat, lon, d=.08): return (lat - d, lat + d, lon - d, lon + d)   # south, north, west, east


def geo_candidates(q):
    """Settlements matching q in India. Tries 3 free geocoders until one answers."""
    out = []
    for x in _get("https://nominatim.openstreetmap.org/search", params=dict(q=q, format="jsonv2", limit=8, countrycodes="in", addressdetails=1, featuretype="settlement")) or []:
        if x.get("addresstype") not in SETTLE: continue
        s, n, w, e = map(float, x["boundingbox"])
        out.append(dict(name=x["display_name"].split(",")[0], label=_label(x.get("address", {}), x["display_name"]),
                        lat=float(x["lat"]), lon=float(x["lon"]), bbox=(s, n, w, e), imp=x.get("importance") or 0))
    if not out:   # Photon (Komoot)
        for f in (_get("https://photon.komoot.io/api/", params=dict(q=q + ", India", limit=6)) or {}).get("features", []):
            p = f["properties"]
            if p.get("countrycode") != "IN" or p.get("osm_value") not in PHOTON_OK: continue
            lon, lat = f["geometry"]["coordinates"]; ext = p.get("extent")   # [minLon, maxLat, maxLon, minLat]
            nm = p.get("name") or q
            out.append(dict(name=nm, label=f"{nm}, {p['state']}" if p.get("state") else nm, lat=lat, lon=lon,
                            bbox=(ext[3], ext[1], ext[0], ext[2]) if ext else _box(lat, lon), imp=0))
    if not out:   # Open-Meteo geocoding (settlements only)
        for x in (_get("https://geocoding-api.open-meteo.com/v1/search", params=dict(name=q.split(",")[0], count=6, country_code="IN")) or {}).get("results", []):
            out.append(dict(name=x["name"], label=f"{x['name']}, {x['admin1']}" if x.get("admin1") else x["name"],
                            lat=x["latitude"], lon=x["longitude"], bbox=_box(x["latitude"], x["longitude"]), imp=0))
    seen, res = set(), []
    for c in out:
        if c["label"].lower() not in seen: seen.add(c["label"].lower()); res.append(c)
    return res


def resolve_place(q):
    """-> {status: ok|ambiguous|unknown, place?, candidates?}. 'Aurangabad' is ambiguous, 'Aurangabad, Bihar' is not."""
    q = re.sub(r"\s+", " ", str(q or "")).strip(); k = q.lower()
    if not k: return dict(status="unknown", candidates=[])
    if k in PLACE: return dict(status="ok", place=PLACE[k])
    cs = geo_candidates(q)
    if not cs and "," in q: cs = geo_candidates(q.split(",")[0])
    head = q.split(",")[0].strip().lower()[:4]
    close = [c for c in cs if head in c["name"].lower()] or cs
    if not close: return dict(status="unknown", candidates=[])
    if len(close) > 1 and "," not in q and close[0]["imp"] - close[1]["imp"] < .15:
        return dict(status="ambiguous", candidates=[c["label"] for c in close][:4])
    pl = close[0]; PLACE[k] = PLACE[pl["label"].lower()] = pl
    return dict(status="ok", place=pl)


def check_place(city):
    """-> (error_dict_or_None, exact_label). Errors carry a `next` hint so the MODEL reasons first and only asks Vansh as a last resort."""
    r = resolve_place(city)
    if r["status"] == "ok": return None, r["place"]["label"]
    if r["status"] == "ambiguous":
        return dict(error=f"'{city}' matches several places.", clarify=True, options=r["candidates"],
                    next="If context (his messages, memory) says which one, pick it and call again. Else ask_user ONE question, these options as buttons (exact strings)."), None
    return dict(error=f"'{city}' is not a single city on the map.", clarify=True, unknown=True,
                next="Think first. Region/metro: split it into its real cities with your own knowledge and call scout.plan(cities=[...], steps, total). "
                     "One city, odd spelling: retry as 'City, State'. Only if you don't recognise it: ask_user text=true."), None


def _km(a, b, c, d):
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def overpass(q):
    """Try each Overpass mirror until one answers."""
    for url in OVERPASS:
        try:
            r = requests.post(url, data=dict(data=q), headers=UA, timeout=40)
            if r.ok: return r.json().get("elements", [])
        except Exception: continue
    return []


def osm_areas(pl, n):
    """Real localities inside the place's bbox and within 9 km of its centre, nearest first (nearest = densest)."""
    s, nn, w, e = pl["bbox"]; lat, lon = pl["lat"], pl["lon"]
    q = (f'[out:json][timeout:25];(node["place"~"^(suburb|neighbourhood|quarter|locality)$"]({s},{w},{nn},{e});'
         f'node["place"~"^(suburb|neighbourhood|quarter|locality|village|town)$"](around:9000,{lat},{lon}););out body 250;')
    seen, got = {pl["name"].lower()}, []
    for x in overpass(q):
        t = x.get("tags") or {}; nm = t.get("name:en") or t.get("name")
        if not nm or nm.lower() in seen: continue
        seen.add(nm.lower()); got.append((_km(lat, lon, x.get("lat", lat), x.get("lon", lon)), nm))
    return [nm for _, nm in sorted(got)][:n]


def t_areas(a):
    city, n = a["city"], clamp(int(a.get("count") or 14), 3, 60)
    m = groq([{"role": "user", "content": f'List {n} distinct sectors, localities or neighbourhoods inside {city}, India, with many local shops and offices, densest first. '
              'Short names only. If you do not know this place, return an empty list. Reply with JSON only: {"areas":["..."]}'}], effort="low")
    try: out = json.loads(re.search(r"\{.*\}", m.get("content") or "", re.S).group(0)).get("areas", [])
    except Exception: out = []
    return dict(areas=list(dict.fromkeys(str(x).strip() for x in out if str(x).strip())))


def llm_areas_checked(pl, n):
    """LLM suggestions, but only names that Photon finds inside the place's bbox (drops invented localities)."""
    s, nn, w, e = pl["bbox"]; pad = .05; keep = []
    for a in t_areas(dict(city=pl["label"], count=n))["areas"][:n]:
        j = _get("https://photon.komoot.io/api/", params=dict(q=f"{a}, {pl['name']}", limit=1, lat=pl["lat"], lon=pl["lon"], bbox=f"{w - pad},{s - pad},{e + pad},{nn + pad}"))
        f = (j or {}).get("features") or []
        if f:
            p = f[0]["properties"]; txt = " ".join(str(p.get(k, "")) for k in ("name", "street", "district", "locality", "suburb")).lower()
            if a.split()[0].lower() in txt: keep.append(a)
    return keep


def find_areas(city, n):
    """Real OSM localities, then map-checked LLM areas, then earlier runs, then generic spots, finally the city itself."""
    pl = resolve_place(city).get("place"); out = []
    if pl:
        out = osm_areas(pl, n)
        if len(out) < min(n, 8):
            try: out += llm_areas_checked(pl, n)
            except Exception: pass
    else:   # should not happen (prep checks the place first), kept as a safety net
        try: out = t_areas(dict(city=city, count=n))["areas"]
        except Exception: out = []
    head = city.split(",")[0].strip()
    if len(out) < 3:
        out += [r["location"].split(",")[0] for r in rows("SELECT DISTINCT location FROM runs WHERE LOWER(location) LIKE ? AND source!='whatsapp' LIMIT 20", f"%{head.lower()}%")]
    if len(out) < 3: out += GENERIC
    seen, res = {head.lower()}, []
    for a in out:
        a = str(a).strip()
        if a and a.lower() not in seen: seen.add(a.lower()); res.append(a)
    return res or [city]


# ================= scout: find new leads =================
def start_steps(cities, steps, per=25):
    """cities: list of city names. Every step (business type) runs once per city, one after another."""
    if isinstance(cities, str): cities = [cities]
    busy = claim("find")
    if busy: return dict(error=busy)
    plan = [dict(st, city=c) for c in cities for st in steps]
    label = " & ".join(cities); total = sum(x["target"] for x in plan)
    cats = list(dict.fromkeys(x["category"] for x in steps))
    JOB.update(running=True, msg=f"Boss: {label}", total=total, done=0, collected=0, skipped=0, phase="Planning", run_id=None)
    bump(running=True, stop=False, city=label, category=" + ".join(cats), target=total, added=0, areas=[], i=0, done=[], msg="Started")
    threading.Thread(target=steps_work, args=(plan, per), daemon=True).start()
    REFRESH.update(["runs", "stats"]); return dict(started=True, city=label, steps=plan)


def steps_work(plan, per):
    """Runs each (type, city) step in rounds: when the area list runs out before the target, ask for more areas (up to 4 rounds)."""
    multi = len(plan) > 1
    try:
        for st in plan:
            if AG["stop"]: break
            cat, city, target, got = st["category"], st["city"], st["target"], 0
            sat = {x["area"].split(",")[0].strip().lower() for x in covered().get(cat.lower(), []) if x["runs"] >= 2 and x["new"] < 3}
            tried = set()
            for rnd in range(4):
                if AG["stop"] or got >= target: break
                bump(msg=f"Finding {'more ' if rnd else ''}areas for {cat} in {city}")
                pool = (st.get("areas") if rnd == 0 and st.get("areas") else None) or find_areas(city, clamp(target // per + 8 + rnd * 12, 8, 60))
                fresh = [a for a in pool if a.lower() not in sat and a.lower() not in tried]
                if not fresh: break
                for ar in fresh:
                    if AG["stop"] or got >= target: break
                    tried.add(ar.lower())
                    lab = f"{ar} · {cat} · {city}" if multi else ar
                    AG["areas"].append(lab); bump(i=len(AG["areas"]) - 1, msg=f"Searching {lab}")
                    JOB.update(phase=lab, msg=f"Boss: {cat} in {ar}")
                    try:
                        _, added, _ = P.run_scrape(cat, f"{ar}, {city}", min(per, target - got), on_progress=lambda p: JOB.update(p))
                        got += added; AG["added"] += added; AG["done"].append(dict(area=lab, new=added, ok=True))
                    except Exception as e: AG["done"].append(dict(area=lab, new=0, ok=False, err=str(e)[:120]))
                    bump(); JOB.update(done=min(AG["added"], AG["target"]), collected=AG["added"], total=AG["target"])
    finally:
        bump(running=False, i=-1, msg=f"Finished: {AG['added']} new of {AG['target']} wanted across {len(AG['done'])} areas")
        JOB.update(running=False, phase="Finished", msg=AG["msg"])


def t_find(a):
    cat, city = (a.get("category") or "").strip(), (a.get("city") or "").strip()
    if not cat or not city: return dict(error="category and city are required")
    return start_steps([city], [dict(category=cat, target=clamp(int(a.get("target") or 50), 1, 5000), areas=[x for x in (a.get("areas") or []) if str(x).strip()])], clamp(int(a.get("per_area") or 25), 5, 60))


def t_campaign(a):
    """Many cities and/or types. `total` = everything he asked for; the code splits it evenly. Same type twice = one step."""
    cities = [str(c).strip() for c in (a.get("cities") or []) if str(c).strip()]
    one = (a.get("city") or "").strip()
    if one and one not in cities: cities.insert(0, one)
    cities = list(dict.fromkeys(cities))[:10]
    fixed = []
    for c_ in cities:                      # every city must resolve to one exact place, else the model gets a `next` hint
        e, lab = check_place(c_)
        if e: return e
        fixed.append(lab)
    cities = list(dict.fromkeys(fixed))
    seen, steps = set(), []
    for x in (a.get("steps") or [])[:8]:
        cat = str(x.get("category", "")).strip()
        if cat and cat.lower() not in seen:
            seen.add(cat.lower()); steps.append(dict(category=cat, target=clamp(int(x.get("target") or 30), 1, 5000)))
    if not cities or not steps: return dict(error="cities and steps are required")
    total = int(a.get("total") or 0)
    if total:
        each = max(1, total // (len(cities) * len(steps))); steps = [dict(s, target=each) for s in steps]
    uid = uuid.uuid4().hex[:8]
    pend_put(uid, dict(cities=cities, steps=steps, per=clamp(int(a.get("per_area") or 25), 5, 60)))
    return dict(ok=True, id=uid, cities=cities, steps=steps, total=sum(s["target"] for s in steps) * len(cities))


def quick_work(src, cat, loc, n, rad, key, cap):
    """Mirror of POST /api/find: one location, one source (scrape | osm | google)."""
    cb = lambda p: JOB.update(p)
    try:
        if src == "scrape": f, ad, _ = P.run_scrape(cat, loc, n, on_progress=cb)
        else:
            JOB["phase"] = "Finding the location"; lat, lng = geocode(loc)
            f, ad, _ = P.run(cat, lat, lng, rad * 1000, src, key, cap, max_pages=min(5, -(-n // 20)), location=loc, limit=n, on_progress=cb)
        JOB["msg"] = f"Done: {f} businesses with contact info, {ad} new." + (f" Stopped early: {P.LAST_WARNING}" if src == "scrape" and P.LAST_WARNING else "")
    except Exception as e: JOB["msg"] = f"Failed: {e}"
    finally: JOB.update(running=False, phase="Finished")      # lock always released


def t_quick(a):
    src = a.get("source") or "scrape"; cat = (a.get("category") or "").strip(); loc = (a.get("location") or "").strip()
    if src not in ("scrape", "osm", "google"): return dict(error="source must be scrape, osm or google")
    if not cat or not loc: return dict(error="category and location are required")
    n = clamp(int(a.get("n") or 20), 1, 2000 if src == "scrape" else 100); rad = clamp(float(a.get("radius_km") or 5), 1, 50)
    c = P.db()
    try: key = P.get_setting(c, "google_key") or os.getenv("GOOGLE_API_KEY", ""); cap = int(P.get_setting(c, "google_cap") or 900)
    finally: c.close()
    if src == "google" and not key: return dict(error="No Google API key saved. Add it on the Find page first.")
    busy = claim("find")
    if busy: return dict(error=busy)
    try: kvs_loc = P.db(); P.set_setting(kvs_loc, "last_location", loc); kvs_loc.close()
    except Exception: pass
    JOB.update(running=True, msg=f"Searching {cat} in {loc}", total=0, done=0, collected=0, skipped=0, phase="Starting", run_id=None)
    threading.Thread(target=quick_work, args=(src, cat, loc, n, rad, key, cap), daemon=True).start()
    REFRESH.update(["runs", "stats"]); return dict(started=True, source=src, category=cat, location=loc, n=n)


def t_stop(_): AG["stop"] = True; return dict(ok=True, note="Stops after the current area")


def t_status(_):
    ev = [dict(r) for r in rows("SELECT at,kind,text FROM run_events WHERE run_id=? ORDER BY id DESC LIMIT 6", JOB["run_id"])] if JOB.get("run_id") else []
    return dict(plan=pub(), job={k: JOB.get(k) for k in ("running", "phase", "msg", "total", "done", "collected", "skipped")}, recent_events=ev, whatsapp=wa.state["status"])


# ================= send =================
def t_propose_send(a):
    ids = [str(i) for i in (a.get("ids") or [])][:100]; q = a.get("q") or a.get("query")
    if wa.state["status"] != "ready":
        ms = t_find_lead(dict(q=q))["matches"] if q and not ids else []
        return dict(error="WhatsApp is not connected, so nothing can send right now.", wa_off=True, matches=ms[:5])
    if q and not ids:
        m = t_find_lead(dict(q=q))
        if not m.get("matches"): return dict(error=f"No saved lead matches '{q}'.")
        if len(m["matches"]) > 1: return dict(error="Several leads match. Ask which one.", matches=m["matches"])
        ids = [str(m["matches"][0]["id"])]
    flt = {k: v for k, v in fsrc(a).items() if k != "q"}
    c = P.db()
    try:
        room = max(0, int(P.get_setting(c, "daily_limit")) - P.sent_today(c))
        if not room: return dict(error="Daily limit reached")
        n = min(clamp(int(a.get("n") or 10), 1, 100), room)
        if ids: rs = c.execute("SELECT id,name,outreach,is_mobile FROM leads WHERE id = ANY(?) AND phone IS NOT NULL AND outreach NOT IN ('do_not_contact','bad_number')", (ids,)).fetchall()
        elif flt:
            w, p = lead_filter({**flt, "ready": "1"})      # best-scored ready leads matching the filters
            rs = c.execute(f"SELECT id,name,outreach,is_mobile FROM leads WHERE {w} ORDER BY score DESC LIMIT ?", p + [n]).fetchall()
        else: rs = P.sendable(c, n)
        rs = list(rs)[:room]
        if not rs: return dict(error="Nothing sendable: no phone, marked do-not-contact or bad number, or nothing ready")
        items, act = get_templates(c); cfg = wa_cfg(c); warn = []
        again = [r["name"] for r in rs if r["outreach"] != "new"]
        if again: warn.append("Already messaged before, this is a resend: " + ", ".join(again[:3]))
        if any(not r["is_mobile"] for r in rs): warn.append("Includes a landline, WhatsApp may fail")
        return dict(ok=True, count=len(rs), ids=[str(r["id"]) for r in rs], names=[r["name"] for r in rs][:4], room_left=room - len(rs), warnings=warn,
                    template=next((t["name"] for t in items if t["id"] == act), "?"), est_min=max(1, round(len(rs) * (cfg["gap"] + cfg["jitter"] / 2 + 10) / 60)))
    finally: c.close()


def t_send_queue(a):
    c = P.db()
    try:
        room = max(0, int(P.get_setting(c, "daily_limit")) - P.sent_today(c)); n = clamp(int(a.get("n") or 5), 1, 15)
        nxt = [dict(name=d["name"], category=d.get("category"), score=d.get("score")) for d in (dict(r) for r in P.sendable(c, min(n, room)))]
        return dict(ready=P.sendable_count(c), room_today=room, next=nxt)
    finally: c.close()


def t_send_status(_):
    ev = rows("SELECT at,kind,text FROM run_events WHERE run_id=? ORDER BY id DESC LIMIT 5", SJ["run_id"]) if SJ.get("run_id") else []
    return dict(job={k: SJ.get(k) for k in ("running", "msg", "total", "done", "sent", "failed", "unconfirmed", "current", "step", "phase")},
                recent_events=[dict(at=str(e["at"])[11:19], kind=e["kind"], text=str(e["text"])[:140]) for e in ev])


def t_send_stop(_): SJ["stop"] = True; return dict(ok=True, note="Stops before the next lead")


# ================= tpl: templates =================
def _save(c, items, active):
    P.set_setting(c, "templates", json.dumps(items)); P.set_setting(c, "active_template", active)
    P.set_setting(c, "template", next(t["body"] for t in items if t["id"] == active)); REFRESH.update(["settings", "queue"])


def t_tpl_list(a):
    """Full body only for the active template (or the requested id) to keep prompts small."""
    c = P.db()
    try:
        items, act = get_templates(c); want = {act, (a or {}).get("id")}
        return dict(active=act, templates=[dict(id=t["id"], name=t["name"], **({"body": t["body"]} if t["id"] in want else {})) for t in items])
    finally: c.close()


def t_tpl_save(a):
    """Create (no id) or edit (id) a template; optional activate."""
    c = P.db()
    try:
        items, active = get_templates(c); tid = a.get("id")
        if tid:
            t = next((x for x in items if x["id"] == tid), None)
            if not t: return dict(error="Unknown template id")
            t["name"] = a.get("name") or t["name"]; t["body"] = a.get("body") or t["body"]
        else:
            if len(items) >= 20: return dict(error="Template limit (20) reached")
            tid = "ai" + uuid.uuid4().hex[:6]; items.append(dict(id=tid, name=a.get("name") or "Boss draft", body=a.get("body") or ""))
        items = clean_templates(items)
        if not any(x["id"] == tid for x in items): return dict(error="Template body was empty")
        if a.get("activate"): active = tid
        t2 = next(x for x in items if x["id"] == tid); _save(c, items, active); return dict(ok=True, id=tid, active=active == tid, name=t2["name"], body=t2["body"])
    finally: c.close()


def t_tpl_use(a):
    c = P.db()
    try:
        items, _ = get_templates(c)
        if a.get("id") not in [t["id"] for t in items]: return dict(error="Unknown template id")
        _save(c, items, a["id"]); return dict(ok=True)
    finally: c.close()


def t_tpl_del(a):
    c = P.db()
    try:
        items, active = get_templates(c)
        if len(items) < 2: return dict(error="Keep at least one template")
        items = [t for t in items if t["id"] != a.get("id")]; _save(c, items, active if active in [t["id"] for t in items] else items[0]["id"]); return dict(ok=True)
    finally: c.close()


def t_tpl_preview(a):
    """Render a template (default: the active one) exactly as it would be sent to one lead."""
    m = t_find_lead(a)
    if m.get("error") or m["count"] != 1: return dict(error="Need exactly one lead: pass a specific q.", matches=m.get("matches", []))
    c = P.db()
    try:
        r = c.execute("SELECT * FROM leads WHERE id=?", (m["matches"][0]["id"],)).fetchone()
        items, act = get_templates(c); t = next((x for x in items if x["id"] == (a.get("id") or act)), None)
        if not t: return dict(error="Unknown template id")
        return dict(template=t["name"], lead=r["name"], text=render_tpl(t["body"], dict(r)))
    finally: c.close()


# ================= media =================
def _media_pick(a):
    c = P.db()
    try: ms = media_list(c)
    finally: c.close()
    k, q = str(a.get("id") or "").strip(), str(a.get("q") or "").strip().lower()
    m = [x for x in ms if x["id"] == k] or [x for x in ms if q and q in (x["name"] or "").lower()]
    if len(m) != 1: return None, dict(error="Need exactly one media file.", files=[dict(id=x["id"], name=x["name"]) for x in ms][:10])
    return m[0], None


def t_media_list(_):
    c = P.db()
    try: ms = media_list(c)
    finally: c.close()
    return dict(files=[dict(id=m["id"], name=m["name"], kind=m["type"].split("/")[0], mb=round((m["size"] or 0) / 1e6, 1), on=bool(m["enabled"])) for m in ms],
                total_mb=round(sum(m["size"] or 0 for m in ms) / 1e6, 1), max_files=10, max_mb=100)


def t_media_toggle(a):
    c = P.db()
    try: c.execute("UPDATE media SET enabled=? WHERE id=?", (1 if a.get("on") else 0, a["id"])); c.commit()
    finally: c.close()
    REFRESH.update(["settings", "queue"]); return dict(ok=True, on=bool(a.get("on")))


def t_media_del(a):
    c = P.db()
    try:
        r = c.execute("SELECT path FROM media WHERE id=?", (a["id"],)).fetchone()
        c.execute("DELETE FROM media WHERE id=?", (a["id"],)); c.commit()
    finally: c.close()
    if r:
        try: sbstore.delete(r["path"]); sbstore.purge_cache(a["id"])
        except Exception: pass
    REFRESH.update(["settings", "queue"]); return dict(ok=True)


# ================= sys: settings, whatsapp =================
def t_settings(a):
    c = P.db(); done = {}
    try:
        if a.get("daily_limit") is not None:
            v = clamp(int(a["daily_limit"]), 1, 2000); P.set_setting(c, "daily_limit", v); done["daily_limit"] = v
        if a.get("google_cap") is not None:
            v = clamp(int(a["google_cap"]), 10, 100000); P.set_setting(c, "google_cap", v); done["google_cap"] = v
        cfg = wa_cfg(c); ch = {}
        for k, lo, hi in (("step_delay", 0, 30), ("gap", 10, 300), ("jitter", 0, 120)):
            if a.get(k) is not None: ch[k] = clamp(float(a[k]), lo, hi)
        if a.get("order") in ("caption", "text_first", "media_first"): ch["order"] = a["order"]
        if a.get("album") is not None: ch["album"] = bool(a["album"])
        if ch: P.set_setting(c, "wa_cfg", json.dumps({**cfg, **ch})); done.update(ch)
        REFRESH.update(["settings", "wa", "stats", "queue"]); return dict(updated=done, current_pipeline={**cfg, **ch})
    finally: c.close()


def t_cfg(_):
    c = P.db()
    try:
        return dict(daily_limit=int(P.get_setting(c, "daily_limit")), sent_today=P.sent_today(c), pipeline=wa_cfg(c), whatsapp=wa.state["status"],
                    google=dict(has_key=bool(P.get_setting(c, "google_key") or os.getenv("GOOGLE_API_KEY")), cap=int(P.get_setting(c, "google_cap") or 900), used=P.google_used(c)),
                    last_location=P.get_setting(c, "last_location"))
    finally: c.close()


def t_wa(_):
    d = {k: v for k, v in wa.state.items() if k not in ("status", "qr") and len(str(v)) < 80}
    d["status"] = wa.state["status"]; d["busy"] = busy_state(); return d


def _wa_pre(name):
    if JOB["running"] or SJ["running"]: return "Wait for the running search or send to finish first."
    if name == "sync" and not sbstore.configured(): return "Supabase storage is not configured on the server."
    if name == "sync" and wa.state["status"] != "ready": return "WhatsApp is not connected, so there is nothing to back up."


def _wa_do(name):
    e = _wa_pre(name)
    if e: return dict(error=e)
    wa.request_action(name); REFRESH.add("wa"); return dict(ok=True)


def t_sync(_): return _wa_do("sync")
def t_reset(_): return _wa_do("reset")


# ================= live context for the prompt =================
def live():
    c = P.db()
    try: items, act = get_templates(c); tp = "; ".join(f"{t['name']}[{t['id']}]{'*' if t['id'] == act else ''}" for t in items)
    except Exception: tp = "?"
    finally: c.close()
    return live_search() + f" | templates(*=active): {tp}"


def live_search():
    if AG["running"]:
        cur = AG["areas"][AG["i"]] if 0 <= AG["i"] < len(AG["areas"]) else ""
        s = (f"RUNNING {AG['category']} in {AG['city']}: {AG['added']}/{AG['target']} new, area {AG['i'] + 1}/{len(AG['areas'])} ({cur}), "
             f"last done {[(d['area'], d['new']) for d in AG['done'][-4:]]}, whatsapp {wa.state['status']}")
    else:
        s = "no search running" + (f" (last: {AG['msg']})" if AG["city"] else "") + f", whatsapp {wa.state['status']}"
        if JOB.get("running"): s += f" | quick search: {JOB.get('msg')}"
    if SJ.get("running"): s += f" | SEND running {SJ.get('done')}/{SJ.get('total')}, sent {SJ.get('sent')}, failed {SJ.get('failed')}"
    return s


# ================= approval cards =================
MUTATING = {"leads.set", "leads.del", "leads.front", "scout.start", "scout.quick", "scout.stop", "send.stop", "tpl.save", "tpl.use", "tpl.del",
            "media.toggle", "media.del", "sys.setcfg", "sys.sync", "sys.reset", "sys.remember", "sys.forget"}
CARD_TOOLS = MUTATING | {"send.plan", "scout.plan"}   # ops whose result is an approval card


def tpl_names():
    c = P.db()
    try: return {t["id"]: t["name"] for t in get_templates(c)[0]}
    finally: c.close()


def _who(a): return ", ".join(a["names"]) + (" ..." if a["n"] > len(a["names"]) else "")


def describe(k, a):
    nm = tpl_names() if k.startswith("tpl.") else {}
    if k == "scout.start":
        tgt, per = int(a.get("target") or 50), int(a.get("per_area") or 25)
        areas = -(-tgt // max(1, int(per * 0.6)))   # assume ~60% of each area is new; tune from your runs table
        return (f"Search {tgt} new {a.get('category')} in {a.get('city')}?",
                [f"Estimate: ~{areas} areas at up to {per} each, ~{max(1, areas * 2)} min", "Areas come from real map data for this place",
                 "If areas run out before the target, it keeps going with more areas", "Stops at the target or when you press stop"])
    if k == "scout.quick":
        src = a.get("source") or "scrape"
        return (f"Search {a.get('n') or 20} {a.get('category')} at {a.get('location')} ({src})?",
                ["One spot only, no multi-area sweep", "Spends Google API quota" if src == "google" else "No paid API used"])
    if k == "scout.stop": return "Stop the running search?", ["It finishes the current area first"]
    if k == "send.stop": return "Stop the running send?", ["It finishes the lead in progress, then stops"]
    if k == "leads.set":
        return f"Update {a['n']} lead{'s' if a['n'] > 1 else ''}?", [_who(a)] + ([f"Status: {a['to']}"] if a.get("to") else []) + ([f"Notes: {str(a['notes'])[:80]}"] if a.get("notes") is not None else [])
    if k == "leads.del": return f"Delete {a['n']} lead{'s' if a['n'] > 1 else ''}?", [_who(a), "This cannot be undone", "Their change history goes too"]
    if k == "leads.front": return "Put this lead first in the send queue?", ["Nothing is sent yet", "It goes out first once WhatsApp is connected"]
    if k == "tpl.save":
        t = f"Update '{a.get('name') or nm.get(a.get('id'), '?')}'?" if a.get("id") else f"Save new template '{a.get('name')}'?"
        return t, [(a.get("body") or "")[:200], "Will be set active" if a.get("activate") else "Will NOT change the active template"]
    if k == "tpl.use": return f"Make '{nm.get(a.get('id'), '?')}' the active template?", ["Every send uses it from now on"]
    if k == "tpl.del": return f"Delete '{nm.get(a.get('id'), '?')}'?", ["This cannot be undone"]
    if k == "media.toggle": return f"Turn {'on' if a['on'] else 'off'} '{a['name']}'?", ["On means it is attached to every send"]
    if k == "media.del": return f"Delete '{a['name']}'?", ["Removed from storage", "This cannot be undone"]
    if k == "sys.setcfg": return "Change settings?", [f"{kk}: {vv}" for kk, vv in a.items() if vv is not None]
    if k == "sys.sync": return "Back up the WhatsApp session?", ["Saves it to storage", "Nothing is sent"]
    if k == "sys.reset": return "Reset the WhatsApp connection?", ["Resets the link and the saved session", "Expect to scan the QR code again in Settings"]
    if k == "sys.remember": return "Remember this?", [str(a.get("fact", ""))]
    return "Forget memories?", [f"containing: {a.get('contains', '')}"]


def prep(k, a):
    """Validate and resolve BEFORE the card exists, so the card shows exactly what approval will do. Returns (args, error_dict)."""
    if k in ("leads.set", "leads.del", "leads.front"):
        ids, names, err = pick_leads(a)
        if err: return a, err
        if k == "leads.set":
            to = a.get("to")
            if to and to not in OUTREACH: return a, dict(error="Unknown status.", allowed=list(OUTREACH))
            if not to and a.get("notes") is None: return a, dict(error="Pass to (status) and/or notes.")
            if a.get("notes") is not None and len(ids) > 50: return a, dict(error="Notes can be set on up to 50 leads at once.")
        return dict(ids=ids, n=len(ids), names=names, to=a.get("to"), notes=a.get("notes")), None
    if k in ("media.toggle", "media.del"):
        m, err = _media_pick(a)
        if err: return a, err
        return dict(id=m["id"], name=m["name"], on=bool(a["on"]) if a.get("on") is not None else not m["enabled"]), None
    if k in ("scout.start", "scout.quick"):
        if JOB["running"]: return a, dict(error="A search is already running. Check scout.status or stop it first.")
        if not str((a.get("city") if k == "scout.start" else a.get("location")) or "").strip() or not (a.get("category") or "").strip():
            return a, dict(error="category and " + ("city" if k == "scout.start" else "location") + " are required")
        if k == "scout.quick" and (a.get("source") or "scrape") not in ("scrape", "osm", "google"): return a, dict(error="source must be scrape, osm or google")
        if k == "scout.start":
            e, lab = check_place(a.get("city"))      # unknown / ambiguous place: the model gets a `next` hint instead of a guess
            if e: return a, e
            a["city"] = lab                          # exact label, so the card shows e.g. "Gurugram, Haryana"
    if k == "scout.stop" and not AG["running"]: return a, dict(error="No multi-area search is running.")
    if k == "send.stop" and not SJ["running"]: return a, dict(error="No send is running.")
    if k in ("sys.sync", "sys.reset"):
        e = _wa_pre(k[4:])
        if e: return a, e
    if k in ("tpl.use", "tpl.del") and a.get("id") not in tpl_names(): return a, dict(error="Unknown template id.", templates=tpl_names())
    if k == "sys.setcfg" and all(v is None for v in a.values()): return a, dict(error="Nothing to change.")
    if k == "sys.remember" and not str(a.get("fact", "")).strip(): return a, dict(error="empty fact")
    return a, None


def run_tool(name, raw, noask=False):
    """Returns (result for the model, UI block or list of blocks, lead_in). Write ops NEVER run here: they queue an approval card."""
    try: a = json.loads(raw or "{}")
    except Exception: return dict(error="bad arguments"), None, None
    if not isinstance(a, dict): return dict(error="arguments must be an object"), None, None
    if name == "ask_user" and noask: return dict(error="Do not ask again. Decide it yourself and call the right tool now."), None, None
    if name == "ask_user":
        qs = [dict(question=str(q.get("question", ""))[:140], options=[str(o)[:60] for o in (q.get("options") or [])][:6] or (["Yes", "No"] if q.get("yesno") else []),
                   multi=bool(q.get("multi")), text=bool(q.get("text")) and not q.get("options"))
              for q in (a.get("questions") or [])[:2] if q.get("options") or q.get("text") or q.get("yesno")]
        qs = [q for q in qs if not re.search(r"per.?area|how many areas|which areas to (search|cover)", q["question"], re.I)]   # Boss decides internals itself, but may ask WHICH place
        if not qs: return dict(error="Do not ask this. Decide it yourself and call the tool now."), None, None
        return dict(status="shown to user; wait for the answer"), dict(t="ask", questions=qs), str(a.get("lead_in") or "quick q's before i touch anything")
    if name not in DOM: return dict(error=f"unknown tool {name}"), None, None
    k = f"{name}.{a.pop('op', '')}"
    if k not in FN: return dict(error=f"unknown op for {name}", ops=DOM[name]), None, None
    if k in MUTATING:
        a, err = prep(k, a)
        if err: return err, None, None
        uid = uuid.uuid4().hex[:8]; pend_put(uid, dict(fn=k, args=a)); t, lines = describe(k, a)
        return dict(status="pending_user_approval", note="NOT executed. Approval card shown. Do not say it is done."), dict(t="confirm", kind="act", id=uid, title=t, lines=lines), None
    try: out = FN[k](a)
    except Exception as e: out = dict(error=f"{type(e).__name__}: {e}"[:200])
    if k == "send.plan" and out.get("matches"):
        # WhatsApp off or several matches: show the lead(s) as clickable rows, plus a queue card when there is exactly one
        bls = [dict(t="leads", total=len(out["matches"]), items=out["matches"])]
        if out.get("wa_off") and len(out["matches"]) == 1:
            uid = uuid.uuid4().hex[:8]; pend_put(uid, dict(fn="leads.front", args=dict(ids=[str(out["matches"][0]["id"])])))
            bls.append(dict(t="confirm", kind="act", id=uid, title=f"Put {out['matches'][0]['name']} first in the send queue?", lines=["Nothing is sent yet", "It goes out first once WhatsApp is connected"]))
        return out, bls, ("whatsapp is off bro. tap the lead to send it yourself, or approve to put it first in the queue" if out.get("wa_off") else None)
    return out, blockify(k, out), None


def blockify(k, o):
    """A2UI-lite: tool results become typed UI components (fixed catalog, built server-side, never LLM-written)."""
    if not isinstance(o, dict) or o.get("error"): return None
    if k == "insight.overview":
        return dict(t="stats", items=[["Leads", o["total"]], ["Ready", o["ready_to_message"]], ["Contacted", o["contacted"]], ["Warm", o["warm"]],
                                      ["New 24h", o["new_last_24h"]], ["Sent today", f"{o['sent_today']}/{o['daily_limit']}"]])
    if k == "insight.next": return blockify("insight.overview", o["overview"])
    if k == "leads.list": return dict(t="leads", total=o["total_matching"], items=o["top"]) if o["total_matching"] else None
    if k == "leads.lookup": return dict(t="leads", total=o["count"], items=o["matches"]) if o["count"] else None
    if k == "leads.get": return dict(t="leads", total=1, items=[{x: o.get(x) for x in ("id", "name", "category", "phone", "is_mobile", "score", "outreach")}])
    if k == "insight.cover": return dict(t="coverage", data=o["covered_by_category"], saturated=o["saturated"])
    if k == "send.plan":
        return dict(t="confirm", kind="send", title=f"Send to {o['count']} lead{'s' if o['count'] > 1 else ''}?",
                    lines=[", ".join(o["names"]) + (" ..." if o["count"] > len(o["names"]) else ""), "Template: " + o["template"], f"~{o['est_min']} min, {o['room_left']} sends left today"] + o.get("warnings", []), payload=dict(ids=o["ids"]))
    if k == "scout.plan":
        return dict(t="confirm", kind="find", id=o["id"], title=f"Run campaign: {o['total']} leads in {len(o['cities'])} cit{'y' if len(o['cities']) == 1 else 'ies'}?",
                    lines=[f"{x['category']}: ~{x['target']} per city" for x in o["steps"]] + ["Cities: " + ", ".join(o["cities"]), "Approve starts it. You can stop anytime."])
    if k == "tpl.save": return dict(t="tpl", id=o["id"], name=o["name"], body=o["body"], active=o["active"])


# ================= registry: domain.op -> handler =================
FN = {"leads.lookup": t_find_lead, "leads.list": t_search, "leads.get": t_lead_get, "leads.cats": t_cats, "leads.set": t_lead_set, "leads.del": t_lead_del, "leads.front": t_queue_front,
      "scout.start": t_find, "scout.plan": t_campaign, "scout.quick": t_quick, "scout.status": t_status, "scout.stop": t_stop, "scout.areas": t_areas,
      "send.plan": t_propose_send, "send.queue": t_send_queue, "send.status": t_send_status, "send.stop": t_send_stop,
      "tpl.list": t_tpl_list, "tpl.save": t_tpl_save, "tpl.use": t_tpl_use, "tpl.del": t_tpl_del, "tpl.preview": t_tpl_preview,
      "media.list": t_media_list, "media.toggle": t_media_toggle, "media.del": t_media_del,
      "insight.overview": t_overview, "insight.next": t_next, "insight.cover": t_insights, "insight.runs": t_runs, "insight.run": t_run,
      "sys.cfg": t_cfg, "sys.setcfg": t_settings, "sys.wa": t_wa, "sys.sync": t_sync, "sys.reset": t_reset, "sys.remember": t_remember, "sys.forget": t_forget}
DOM = {}   # domain -> ops, built from FN so the tool enums can never drift from the handlers
for _k in FN: _d, _o = _k.split("."); DOM.setdefault(_d, []).append(_o)

# ---------- rescue for models that write tool calls as plain text ----------
# Domain names are common English words ("send", "leads"), so a match only counts as a call when it is `ask_user(`, `domain.op(` or has `op=`.
CALL_RE = re.compile(r"\b(ask_user|" + "|".join(DOM) + r")(?:\.(\w+))?\((.*)\)\s*$", re.S | re.M)


def _is_call(m): return m.group(1) == "ask_user" or bool(m.group(2)) or bool(re.search(r"\bop\s*[=:]", m.group(3)))


def salvage(text):
    """Model wrote `leads(op="list", cat="x")` as text -> turn it into a real call."""
    m = CALL_RE.search(text or "")
    if not m or not _is_call(m): return None
    name, op, argstr = m.groups()
    try:
        node = ast.parse(f"f({argstr})", mode="eval").body
        args = {k.arg: ast.literal_eval(k.value) for k in node.keywords}
    except Exception:
        try: args = json.loads(argstr)
        except Exception: return None
    if op and isinstance(args, dict): args.setdefault("op", op)
    return name, json.dumps(args)


def clean_reply(t):
    """Strip [ctx] notes, leaked 'lead_in:' / 'warning:' labels and tool-call text from anything shown or fed back to the model."""
    t = re.sub(r"\[ctx:.*", "", t or "", flags=re.S)
    t = CALL_RE.sub(lambda m: "" if _is_call(m) else m.group(0), t)
    return re.sub(r"^(lead_in|warning)\s*:\s*", "", t, flags=re.M | re.I).strip()


def key_of(name, raw):
    """'leads' + {"op":"list"} -> 'leads.list' (used for status text, ctx notes, chips)."""
    try: a = json.loads(raw or "{}")
    except Exception: a = {}
    return f"{name}.{a.get('op')}" if name != "ask_user" and isinstance(a, dict) and a.get("op") else name


# ---------- tools the model sees: 7 domains + ask_user, short descriptions = fewer tokens ----------
T, N, I, B = (dict(type=t) for t in ("string", "number", "integer", "boolean"))
def S(p=None, req=()): return dict(type="object", properties=p or {}, required=list(req))
def L(x=T): return dict(type="array", items=x)
def D(name, desc, props): return dict(type="function", function=dict(name=name, description=desc, parameters=S(dict(op=dict(type="string", enum=DOM[name]), **props), ["op"])))


FIL = dict(q=T, cat=T, status=T, ready=B, mobile=B, phone=B, website=B, email=B, contacted=B, min_score=I, min_rating=N)
ST = "|".join(OUTREACH)
TOOLS = [
    D("leads", "Leads. op: lookup(q name/phone) | list(filters,sort,limit,offset) | get(id|q) | cats | set(to status and/or notes) | del | front. "
               "set/del/front target ids, id, q (one lead) or all=true + filters. Filters: q cat status ready mobile phone website email contacted min_score min_rating. "
               f"Statuses: {ST}. set/del/front need approval.",
      dict(FIL, id=T, ids=L(), all=B, to=T, notes=T, sort=dict(type="string", enum=list(SORTS)), limit=I, offset=I)),
    D("scout", "Find NEW leads. op: start(category,city,target) one type, one city | plan(cities[],steps[{category}],total) many cities/types, code splits total | "
               "quick(source scrape|osm|google,category,location,n,radius_km) one spot, google costs quota | status | stop | areas(city,count). start/plan/quick/stop need approval. "
               "clarify=true in a result: follow its `next`.",
      dict(category=T, city=T, target=I, total=I, per_area=I, areas=L(), cities=L(), steps=L(S(dict(category=T, target=I), ["category"])),
           source=dict(type="string", enum=["scrape", "osm", "google"]), location=T, n=I, radius_km=N, count=I)),
    D("send", "WhatsApp sending. op: plan(q name/phone | ids | filters | n next ready) builds a send card | queue(n) | status | stop (needs approval).",
      dict(FIL, ids=L(), n=I)),
    D("tpl", "Templates. op: list(id? adds body) | save(id? name body activate) no id = new | use(id) | del(id) | preview(q lead, id?). save/use/del need approval.",
      dict(id=T, name=T, body=T, activate=B, q=T)),
    D("media", "Files sent with messages. op: list | toggle(id|q, on) | del(id|q). toggle/del need approval.", dict(id=T, q=T, on=B)),
    D("insight", "Read-only stats. op: overview | next | cover(category) | runs(kind send|search, limit) | run(rid).", dict(category=T, kind=T, limit=I, rid=I)),
    D("sys", "op: cfg | setcfg(daily_limit,google_cap,order caption|text_first|media_first,album,step_delay,gap,jitter) | wa | sync | reset | remember(fact) | forget(contains). Writes need approval.",
      dict(daily_limit=I, google_cap=I, order=T, album=B, step_delay=N, gap=N, jitter=N, fact=T, contains=T)),
    dict(type="function", function=dict(name="ask_user", description="Ask 1-2 questions: options=buttons, text=true open answer, yesno=true Yes/No. lead_in = one-line recap. Last resort, never for template text or enabling WhatsApp.",
         parameters=S(dict(lead_in=T, questions=L(S(dict(question=T, options=L(), multi=B, text=B, yesno=B), ["question"]))), ["questions"])))]

CORE = {"ask_user", "leads", "insight"}
TG = {"send": r"send|messag|whatsapp|queue|ping|blast|contact|resend|deliver",
      "scout": r"find|search|campaign|stop|progress|areas?|new leads|more leads|scrape|osm|google|source",
      "tpl": r"templat|funn|better|rewrite|shorter|improv|wording|pitch|prompt|reply stop|v2|preview",
      "media": r"media|image|photo|video|pic|album|gallery|attach",
      "sys": r"limit|setting|gap|delay|jitter|order|album|remember|forget|prefer|always|never|whatsapp|backup|sync|reset|connect|qr|google|quota|cap"}


def pick_tools(text, last):
    """Open questions and long messages get every tool (the model must be free to think). Short commands get only the domains they can need."""
    if "?" in text or len(text) > 70: return TOOLS
    if last and any(b.get("t") == "ask" for b in last.get("blocks") or []): return TOOLS
    prior = {x.split(" ")[0].split(".")[0] for x in ((last or {}).get("ctx") or "").split(" | ") if x}
    keep, hit = set(CORE), False
    for d, rx in TG.items():
        if d in prior or re.search(rx, text, re.I): keep.add(d); hit = True
    if not hit: return TOOLS
    return [t for t in TOOLS if t["function"]["name"] in keep]


def slim(k, o):
    """What the model sees of a tool result: no id lists, phones, plans or addresses it never uses; empty fields dropped."""
    if not isinstance(o, dict): return o
    o = dict(o)
    if k == "send.plan": o.pop("ids", None)
    elif k == "scout.plan": o.pop("id", None)
    elif k == "insight.overview": o.pop("plan", None)
    elif k == "insight.next": o["overview"] = slim("insight.overview", o["overview"])
    elif k == "insight.cover":
        o.pop("overview", None); o["last_runs"] = o.get("last_runs", [])[:4]
        o["covered_by_category"] = {c: [dict(area=x["area"], new=x["new"]) for x in v[:8]] for c, v in o.get("covered_by_category", {}).items()}
    elif k == "leads.list": o["top"] = [{f: m.get(f) for f in ("name", "category", "score", "outreach")} for m in o.get("top", [])]
    elif k == "scout.status":
        p = o.get("plan", {}); o["plan"] = {f: p.get(f) for f in ("running", "city", "category", "target", "added", "msg")}; o["plan"]["last_done"] = [(d["area"], d["new"]) for d in p.get("done", [])[-5:]]
        o["recent_events"] = o.get("recent_events", [])[:4]
    if o.get("matches"): o["matches"] = [{f: m.get(f) for f in ("id", "name", "outreach", "is_mobile")} for m in o["matches"]]
    return {f: v for f, v in o.items() if v not in (None, "", [], {})}


# ---------- proactive "Boss can do this for you" chips (deterministic, zero tokens) ----------
def suggest(used, blocks, text):
    """Each msg is a normal chat message Boss already understands; tapping a chip fills the composer."""
    if any(b.get("t") == "confirm" for b in blocks): return []      # a card is waiting, don't distract
    try: o = t_overview(None)
    except Exception: return []
    out = []

    def add(label, msg=None):
        if len(out) < 3 and all(x["label"] != label for x in out): out.append(dict(label=label, msg=msg or label))

    ready, room, wa_ok = o["ready_to_message"], max(0, o["daily_limit"] - o["sent_today"]), o["whatsapp"] == "ready"
    for b in blocks:
        if b.get("t") == "leads" and len(b.get("items") or []) == 1:
            l = b["items"][0]; add(f"Send to {l['name']}")
            if l.get("outreach") == "new": add(f"Put {l['name']} first in the queue")
        if b.get("t") == "tpl" and not b.get("active"): add(f"Use {b['name']} as my active template")
    if o["search_running"]: add("How is the search going?"); add("Stop the search")
    if o["send_running"]: add("Stop sending")
    if wa_ok and ready and room and not o["send_running"]: add(f"Message the next {min(10, ready, room)} ready leads")
    if ready < 50 and not o["search_running"]:
        cat, city = AG["category"].split(" + ")[0], AG["city"].split(" & ")[0]
        add(f"Find 50 {cat} in {city}" if cat and city else "Find new leads")
    if o["contacted"] >= 100 and o["warm"] == 0: add("Make my template better")
    if not wa_ok and "insight.next" not in used: add("What should I do next?")
    if "insight.overview" not in used: add("How am I doing today?")
    return out


# ---------- no-LLM fast paths for trivial, unambiguous asks (also what the chips send) ----------
FAST_OVERVIEW = re.compile(r"^\s*(how am i doing( today)?|stats?|overview|dashboard|my numbers)\s*[?.!]*\s*$", re.I)
FAST_STOP = re.compile(r"^\s*stop( the)?( search| send(ing)?)?\s*[?.!]*\s*$", re.I)
FAST_NEXT = re.compile(r"^\s*(what should i do next|what('?s| is) next|what next)\s*[?.!]*\s*$", re.I)
FAST_SEARCH = re.compile(r"^\s*(how('?s| is)( the)? search( going)?|search status)\s*[?.!]*\s*$", re.I)


def fast_overview():
    o = t_overview(None)
    s = f"{o['total']} leads total bro. {o['ready_to_message']} ready, {o['contacted']} contacted, {o['warm']} warm, {o['sent_today']}/{o['daily_limit']} sent today."
    if AG["running"]: s += f" search running: {AG['added']}/{AG['target']} new."
    if SJ["running"]: s += f" sending {SJ['done']}/{SJ['total']}."
    if o["whatsapp"] != "ready": s += f" whatsapp is {o['whatsapp']}, connect it before sending."
    return s, blockify("insight.overview", o)


def fast_next():
    d = t_next(None); o = d["overview"]
    s = ("top moves bro: " + ". ".join(d["tips"][:2]) + ".") if d["tips"] else f"all clear bro, {o['ready_to_message']} ready and {o['sent_today']}/{o['daily_limit']} sent today."
    return s, blockify("insight.overview", o)


def fast_search():
    if AG["running"]:
        cur = AG["areas"][AG["i"]] if 0 <= AG["i"] < len(AG["areas"]) else ""
        return f"{AG['category']} in {AG['city']}: {AG['added']}/{AG['target']} new bro, area {AG['i'] + 1}/{len(AG['areas'])} ({cur})."
    if JOB.get("running"): return f"search running bro: {JOB.get('msg')}"
    return "no search running bro" + (f", last one: {AG['msg']}" if AG["city"] else "")


CLAIM_RE = re.compile(r"tap approve|approval card|queued it|on the card|approve (it|the card)", re.I)


@bp.post("/api/agent/chat")
def chat():
    think("reading your message")
    try: return _chat()
    finally: TH.update(on=False, step="")


def _chat():
    text = str((request.json or {}).get("message", "")).strip()[:4000]
    if not text: return jsonify(error="Say something first"), 400
    seq0 = SEQ[0]; dbg("user", text=text)
    hist = kvj("agent_chat", []); last = hist[-1] if hist and hist[-1].get("role") == "assistant" else None
    hist.append(dict(role="user", content=text)); REFRESH.clear(); used = []; blocks = []; ctx = []

    def done(reply):
        hist.append(dict(role="assistant", content=reply, blocks=blocks, ctx=" | ".join(ctx)[:600])); kvs("agent_chat", hist[-40:])
        try: sug = suggest(used, blocks, text)
        except Exception: sug = []
        return jsonify(reply=reply, actions=used, refresh=sorted(REFRESH), blocks=blocks, suggest=sug,
                       **({"trace": [x for x in TRACE if x["seq"] > seq0]} if DEBUG else {}))

    # --- fast paths: no model call at all ---
    if FAST_OVERVIEW.match(text):
        reply, bl = fast_overview(); used.append("insight.overview"); blocks.append(bl); dbg("fast_path", kind="overview"); return done(reply)
    if FAST_NEXT.match(text):
        reply, bl = fast_next(); used.append("insight.next"); blocks.append(bl); dbg("fast_path", kind="next"); return done(reply)
    if FAST_SEARCH.match(text):
        used.append("scout.status"); dbg("fast_path", kind="search"); return done(fast_search())
    if FAST_STOP.match(text):
        dbg("fast_path", kind="stop"); low = text.lower()
        want = "send" if "send" in low else "scout" if "search" in low else ("scout" if AG["running"] else "send")
        if not (AG["running"] if want == "scout" else SJ["running"]): return done(f"no {'search' if want == 'scout' else 'send'} running bro, nothing to stop")
        _, bl, _ = run_tool(want, '{"op":"stop"}'); used.append(f"{want}.stop"); blocks.append(bl); ctx.append(f"{want}.stop {{}}")
        return done("queued it, tap approve on the card")

    # --- model path ---
    def as_msg(h):
        if h["role"] != "assistant": return dict(role="user", content=h["content"][:500])
        c = (clean_reply(h["content"]) or "ok")[:350]
        if h.get("ctx"): c += "\n[ctx: " + h["ctx"][:300] + "]"      # what the cards of that turn contained
        return dict(role="assistant", content=c)

    dyn = DYN.replace("{today}", dt.date.today().isoformat()).replace("{live}", live()).replace("{mem}", "\n".join("- " + m for m in kvj("agent_mem", [])) or "(empty)")
    msgs = [dict(role="system", content=SYSTEM), dict(role="system", content=dyn)] + [as_msg(h) for h in hist[-6:]]
    tools = pick_tools(text, last); dbg("tools", n=len(tools), of=len(TOOLS))
    # after two question turns in a row, block ask_user in run_tool (the tool stays in the list, or Groq rejects the call)
    asks = 0
    for h in reversed(hist[:-1]):
        if h.get("role") == "assistant" and any(b.get("t") == "ask" for b in h.get("blocks") or []): asks += 1
        elif h.get("role") == "assistant": break
    noask = asks >= 2
    effort = "low" if len(text) < 40 and "?" not in text else "medium"     # short commands: cheap; questions and ideas: think more
    cap = 3000 if effort == "medium" else 1500
    try:
        reply, nudged, claimed = None, False, False
        for _ in range(7):
            think("thinking" if not used else "writing it up")
            try: m = groq(msgs, tools, effort=effort, cap=cap)
            except ToolFail:
                if nudged: raise
                nudged = True; tools = TOOLS   # the model may have called a domain outside the routed subset
                msgs.append(dict(role="user", content="SYSTEM: your last tool call was malformed. Call the tool again through function calling with valid JSON arguments (domain tool + op). Do not write calls as text."))
                continue
            calls = m.get("tool_calls")
            if not calls:
                sv = salvage(m.get("content"))
                if sv:
                    dbg("salvaged_text_call", name=sv[0], args=sv[1])
                    calls = [dict(id="s" + uuid.uuid4().hex[:6], type="function", function=dict(name=sv[0], arguments=sv[1]))]
                else:
                    txt = clean_reply(m.get("content"))
                    if CLAIM_RE.search(txt) and not any(b.get("t") == "confirm" for b in blocks) and not claimed:
                        claimed = True; tools = TOOLS; dbg("claimed_without_tool", text=txt[:200])
                        msgs += [dict(role="assistant", content=txt), dict(role="user", content="SYSTEM: you said a card is queued but you called no tool. Call the right tool now through function calling. For 'make it a new template' use tpl op=save with no id and activate false.")]
                        continue
                    reply = txt; break
            msgs.append(dict(role="assistant", content="" if not m.get("tool_calls") else (m.get("content") or ""), tool_calls=calls))
            lead = None; rnd = []; has_card = False
            for tc in calls:
                name = tc["function"]["name"]; name = name[10:] if name.startswith("functions.") else name      # "functions.leads" -> "leads"
                args = tc["function"]["arguments"]; key = key_of(name, args)
                think(STEPS.get(key, key))
                out, bl, ld = run_tool(name, args, noask)
                bls = bl if isinstance(bl, list) else ([bl] if bl else [])
                lead = ld or lead; used.append(key); rnd.append(key); blocks.extend(bls)
                has_card = has_card or any(b.get("t") == "confirm" for b in bls)
                if key in CARD_TOOLS: ctx.append(f"{key} {args[:300]}")
                dbg("tool", name=key, args=args[:300], out=json.dumps(out, default=str)[:400], blocks=[b.get("t") for b in bls])
                msgs.append(dict(role="tool", tool_call_id=tc["id"], content=json.dumps(slim(key, out), default=str, separators=(",", ":"))[:2500]))
            if lead is not None: reply = lead; break
            if has_card and all(x in CARD_TOOLS for x in rnd): reply = "queued it, tap approve on the card"; break
        if not reply:
            reply = "queued it, tap approve on the card" if any(b.get("t") == "confirm" for b in blocks) else "that took too many steps, try a smaller ask Vansh Boss"
        return done(reply)
    except Exception as e:
        dbg("chat_error", err=str(e)[:300])
        if not blocks: return jsonify(error=str(e)), 502
        return done("queued it, tap approve on the card")


@bp.get("/api/agent/thinking")
def thinking(): return jsonify(TH)


@bp.get("/api/agent/history")
def history():
    msgs = kvj("agent_chat", [])
    for m in msgs:
        if m.get("role") == "assistant": m["content"] = clean_reply(m.get("content")) or "ok"
    return jsonify(messages=msgs, memory=kvj("agent_mem", []))


@bp.post("/api/agent/reset")
def reset():
    kvs("agent_chat", [])
    if (request.get_json(silent=True) or {}).get("memory"): kvs("agent_mem", [])
    return jsonify(ok=True)


@bp.post("/api/agent/approve")
def approve():
    p = pend_pop((request.get_json(silent=True) or {}).get("id"))
    if not p: return jsonify(error="That card expired. Ask Boss again."), 410
    if p.get("fn"):
        REFRESH.clear(); out = FN[p["fn"]](p["args"])
        if out.get("error"): return jsonify(error=out["error"]), 409
        return jsonify(ok=True, result=out, refresh=sorted(REFRESH), block=blockify(p["fn"], out))
    r = start_steps(p["cities"], p["steps"], p["per"])
    return (jsonify(r), 409) if r.get("error") else jsonify(r)


@bp.get("/api/agent/plan")
def plan():
    if request.args.get("v", type=int) == AG["v"]: return "", 204
    return jsonify(pub())


@bp.post("/api/agent/stop")
def stop(): return jsonify(t_stop(None))


@bp.get("/api/agent/debug")
def debug_view():
    if not DEBUG: return "", 404
    return jsonify(trace=list(TRACE))