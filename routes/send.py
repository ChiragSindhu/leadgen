"""Send queue and automatic WhatsApp sending."""
import threading
import time
from flask import Blueprint, request, jsonify
import pipeline as P
import wa
from sbstore import local_media
from core import SJ, claim, num
from templating import render_tpl
from .media import media_list, pub
from .whatsapp import wa_cfg

bp = Blueprint("send", __name__)

DEF_SENT_SECS = 35.0    # fallback until real history exists
DEF_FAIL_SECS = 15.0
HIST_LIMIT = 300        # how many past deliveries feed the estimate


# ---------------------------------------------------------------- schema
def _migrate():
    """Add the 'secs' (time taken) column if the table does not have it yet."""
    c = P.db()
    try:
        try:
            c.execute("ALTER TABLE run_deliveries ADD COLUMN secs REAL")
            c.commit()
        except Exception:
            c.rollback()        # column already exists
    finally:
        c.close()


def recover_stale():
    """After a crash or restart, rows stuck in 'sending' and runs stuck in
    'running' would stay that way forever. Close them out."""
    c = P.db()
    try:
        c.execute("""
            UPDATE run_deliveries
            SET status='unconfirmed', finished_at=?,
                error='Server stopped during send; delivery unknown'
            WHERE status='sending'
        """, (P.now(),))
        stale = c.execute(
            "SELECT id FROM runs WHERE status='running' AND source='whatsapp'"
        ).fetchall()
        for r in stale:
            rid = r["id"]
            k = c.execute("""
                SELECT
                  SUM(CASE WHEN status IN ('sent','unconfirmed') THEN 1 ELSE 0 END) AS s,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS f
                FROM run_deliveries WHERE run_id=?
            """, (rid,)).fetchone()
            c.execute("""
                UPDATE runs SET status='failed', added=?, changed=?,
                       finished_at=?, error='Interrupted by a server restart'
                WHERE id=?
            """, (k["s"] or 0, k["f"] or 0, P.now(), rid))
        c.commit()
    except Exception:
        c.rollback()
    finally:
        c.close()


try:
    _migrate()
    recover_stale()
except Exception:
    pass


# ---------------------------------------------------------------- timings
def timings(c):
    """Average seconds per sent / failed lead from the most recent deliveries."""
    rows = c.execute(f"""
        SELECT status, AVG(secs) AS a, COUNT(*) AS n FROM (
            SELECT status, secs FROM run_deliveries
            WHERE secs IS NOT NULL AND status IN ('sent','unconfirmed','failed')
            ORDER BY rowid DESC LIMIT {HIST_LIMIT}
        ) GROUP BY status
    """).fetchall()
    ok_n = ok_sum = f_n = f_sum = 0
    for r in rows:
        if r["status"] == "failed":
            f_n, f_sum = r["n"], (r["a"] or 0) * r["n"]
        else:
            ok_n += r["n"]; ok_sum += (r["a"] or 0) * r["n"]
    sa = ok_sum / ok_n if ok_n else DEF_SENT_SECS
    fa = f_sum / f_n if f_n else DEF_FAIL_SECS
    total = ok_n + f_n
    fr = f_n / total if total >= 5 else 0.0
    per = (1 - fr) * sa + fr * fa
    return dict(sent_avg=round(sa, 1), failed_avg=round(fa, 1),
                fail_rate=round(fr, 3), samples=total, sent_n=ok_n,
                failed_n=f_n, per=round(per, 1))


def live_eta(left, hist, live_ok, live_fail):
    """Blend history with this run's own timings (history counts as 3 samples)."""
    W = 3
    sa = (hist["sent_avg"] * W + sum(live_ok)) / (W + len(live_ok))
    fa = (hist["failed_avg"] * W + sum(live_fail)) / (W + len(live_fail))
    done = len(live_ok) + len(live_fail)
    fr = (hist["fail_rate"] * 5 + len(live_fail)) / (5 + done)
    per = (1 - fr) * sa + fr * fa
    return round(left * per), round(sa, 1), round(fa, 1)


@bp.get("/api/send/estimate")
def send_estimate():
    c = P.db()
    try:
        return jsonify(timings(c))
    finally:
        c.close()


# ---------------------------------------------------------------- queue
@bp.get("/api/queue")
def queue():
    c = P.db(); lim, used = int(P.get_setting(c, "daily_limit")), P.sent_today(c)
    tpl = P.get_setting(c, "template"); ms = [pub(m) for m in media_list(c, True)]
    items = [{**dict(r), "link": P.wa_link(r["phone"], render_tpl(tpl, dict(r)))} for r in P.sendable(c, max(0, lim - used))]
    c.close(); return jsonify(used=used, limit=lim, items=items, media=ms, wa=wa.state["status"])


def rlog(rid, kind, text):
    c = P.db()
    try: c.execute("INSERT INTO run_events(run_id,at,kind,text) VALUES(?,?,?,?)", (rid, P.now(), kind, text)); c.commit()
    finally: c.close()


# ---------------------------------------------------------------- deliveries
def delivery_start(rid, lid):
    """Persist the attempt before contacting WhatsApp."""
    c = P.db()
    try:
        c.execute("""
            INSERT INTO run_deliveries (run_id, lead_id, status, at)
            VALUES (?, ?, 'sending', ?)
        """, (rid, str(lid), P.now()))
        c.commit()
    finally:
        c.close()


def delivery_finish(rid, lid, status, error=None, secs=None):
    """Persist result, time taken and run counters in one transaction.
    Returns (sent_confirmed, unconfirmed, failed) from durable records."""
    c = P.db()
    try:
        c.execute("""
            UPDATE run_deliveries
            SET status=?, finished_at=?, error=?, secs=?
            WHERE run_id=? AND lead_id=? AND status='sending'
        """, (status, P.now(), error, secs, rid, str(lid)))

        k = c.execute("""
            SELECT
              SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) AS s,
              SUM(CASE WHEN status='unconfirmed' THEN 1 ELSE 0 END) AS u,
              SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS f
            FROM run_deliveries WHERE run_id=?
        """, (rid,)).fetchone()
        s, u, f = k["s"] or 0, k["u"] or 0, k["f"] or 0

        c.execute("UPDATE runs SET added=?, changed=? WHERE id=?", (s + u, f, rid))
        c.commit()
        return s, u, f
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def deliver(lid, step):
    """Returns 'sent' (server-acknowledged) or 'unconfirmed'. Raises on failure."""
    c = P.db()
    try:
        r = c.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
        if not r or not r["phone"]: raise wa.WAError("No phone number")
        lead = dict(r); text = render_tpl(P.get_setting(c, "template"), lead)
        files = [local_media(m) for m in media_list(c, True)]
        cfg = wa_cfg(c)
    finally: c.close()
    res = wa.send(lead["phone"], text, files, step, cfg)
    c = P.db()
    try: P.set_outreach(c, lid, "messaged", lead.get("notes"))
    finally: c.close()
    return res


# ---------------------------------------------------------------- send
@bp.post("/api/send")
def send_start():
    b = request.json or {}
    if wa.state["status"] != "ready": return jsonify(error="WhatsApp is not connected. Scan the QR code in Settings."), 400
    busy = claim("send")
    if busy: return jsonify(error=busy), 409
    c = P.db()
    try:
        room = max(0, int(P.get_setting(c, "daily_limit")) - P.sent_today(c))
        if room <= 0:
            SJ["running"] = False
            return jsonify(error="Daily limit reached"), 400

        if b.get("ids"):
            ids = [str(i) for i in b["ids"]]            # only the daily limit caps this
            label = "Auto send"
        else:
            n = num(b.get("n"), 1, room, "How many")    # upper bound = what is left today
            ids = [str(r["id"]) for r in P.sendable(c, min(n, room))]
            label = "Send all"
        ids = ids[:room]
        if not ids:
            SJ["running"] = False
            return jsonify(error="No leads ready to send"), 400

        hist = timings(c)
        label += f" ({len(ids)} lead{'s' if len(ids) > 1 else ''})"
        rid = c.execute("INSERT INTO runs(at,query,source,requested,fetched,added,changed,calls,status) VALUES(?,?,?,?,?,0,0,0,'running') RETURNING id",
                        (P.now(), label, "whatsapp", len(ids), len(ids))).fetchone()[0]; c.commit()
    except ValueError as e: SJ["running"] = False; return jsonify(error=str(e)), 400
    except Exception as e: SJ["running"] = False; return jsonify(error=str(e)), 500
    finally: c.close()

    SJ.update(running=True, stop=False, msg=label, total=len(ids), done=0, sent=0,
              failed=0, unconfirmed=0, current="", step="Starting", phase="Sending",
              run_id=rid, last=None, eta=round(len(ids) * hist["per"]),
              sent_avg=hist["sent_avg"], failed_avg=hist["failed_avg"])
    rlog(rid, "info", f"Started: {len(ids)} lead(s) queued, about {round(len(ids) * hist['per'] / 60)} min")

    def work():
        sent = unc = failed = 0
        live_ok, live_fail = [], []
        err = None
        try:
            for i, lid in enumerate(ids):
                if SJ.get("stop"):
                    rlog(rid, "warn", "Stopped by you")
                    break

                c = P.db()
                try:
                    r = c.execute("SELECT name FROM leads WHERE id=?", (lid,)).fetchone()
                finally:
                    c.close()
                name = r["name"] if r else lid

                SJ.update(current=name, step="Starting", phase=f"Sending {i + 1} of {len(ids)}")
                rlog(rid, "info", f"Sending to {name}")

                try:
                    delivery_start(rid, lid)
                except Exception as e:
                    err = f"Could not record attempt: {e}"
                    break

                t0 = time.monotonic()
                status, error, fatal = None, None, None
                try:
                    res = deliver(lid, lambda s: (SJ.update(step=s), rlog(rid, "info", f"{name}: {s}")))
                    status = "unconfirmed" if res == "unconfirmed" else "sent"
                except Exception as e:
                    status = "failed"
                    error = str(e) if isinstance(e, wa.WAError) else f"{type(e).__name__}: {str(e)[:150]}"
                    if "not connected" in error or "restarted" in error:
                        fatal = error
                secs = round(time.monotonic() - t0, 1)

                try:
                    sent, unc, failed = delivery_finish(rid, lid, status, error, secs)
                except Exception as e:
                    err = f"Could not persist delivery result: {e}"
                    break

                if status == "failed":
                    live_fail.append(secs)
                    rlog(rid, "warn", f"{name}: {error} (took {secs:.0f}s)")
                elif status == "unconfirmed":
                    live_ok.append(secs)
                    rlog(rid, "warn", f"{name}: sent but WhatsApp never confirmed delivery to its server (took {secs:.0f}s)")
                else:
                    live_ok.append(secs)
                    rlog(rid, "info", f"Sent to {name} (confirmed, took {secs:.0f}s)")

                eta, sa, fa = live_eta(len(ids) - (i + 1), hist, live_ok, live_fail)
                SJ.update(done=i + 1, sent=sent + unc, failed=failed, unconfirmed=unc,
                          last=lid, eta=eta, sent_avg=sa, failed_avg=fa)

                if fatal:
                    err = fatal
                    break

        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:200]}"

        finally:
            try:
                c = P.db()
                try:
                    c.execute("""
                        UPDATE runs SET status=?, added=?, changed=?, finished_at=?, error=?
                        WHERE id=?
                    """, ("failed" if err else "done", sent + unc, failed, P.now(),
                          err or (f"{failed} failed" if failed else None), rid))
                    c.commit()
                finally:
                    c.close()
            finally:
                SJ.update(running=False, phase="Finished", step="", eta=0,
                          msg=f"Sent {sent + unc}, failed {failed}" +
                              (f", {unc} unconfirmed" if unc else ""))

    threading.Thread(target=work, daemon=True).start()
    return jsonify(ok=True)


@bp.post("/api/send/stop")
def send_stop(): SJ["stop"] = True; return jsonify(ok=True)


@bp.get("/api/send/job")
def send_job():
    if request.args.get("v", type=int) == SJ["v"]: return "", 204
    return jsonify(SJ)