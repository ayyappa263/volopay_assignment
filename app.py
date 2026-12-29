"""Nikhaar Salon & Parlour booking. No AI inside: Claude connects over MCP."""
import os, hmac, hashlib, threading, datetime as dt
from html import escape
from zoneinfo import ZoneInfo
from sqlalchemy import create_engine, text
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import HTMLResponse, RedirectResponse
import uvicorn

USER = os.getenv("OWNER_USER", "owner")
PASSWORD = os.getenv("OWNER_PASSWORD", "nikhaar123")
SECRET = os.getenv("MCP_SECRET", "demo-secret")
DB = os.getenv("DATABASE_URL", "sqlite:///nikhaar.db").replace("postgres://", "postgresql://")
IST = ZoneInfo("Asia/Kolkata")
OPEN, CLOSE = 10 * 60, 20 * 60
SERVICES = {"Haircut": (45, 300), "Hair spa": (60, 800), "Hair colour": (90, 1500),
            "Facial": (60, 900), "Threading": (15, 60), "Waxing": (45, 500),
            "Manicure": (45, 450), "Bridal makeup": (180, 8000)}
STYLISTS = ["Priya", "Neha", "Aisha"]

engine = create_engine(DB, pool_pre_ping=True)
lock = threading.RLock()  # one server instance: stops two bookings taking one slot
with engine.begin() as c:
    c.execute(text("CREATE TABLE IF NOT EXISTS bookings (id VARCHAR(36) PRIMARY KEY, day VARCHAR(10), "
                   "start INTEGER, service VARCHAR(40), stylist VARCHAR(20), client VARCHAR(60), "
                   "phone VARCHAR(20), status VARCHAR(12))"))
    c.execute(text("CREATE TABLE IF NOT EXISTS leaves (day VARCHAR(10), stylist VARCHAR(20))"))

def q(sql, **p):
    with engine.begin() as c:
        r = c.execute(text(sql), p)
        return [dict(x._mapping) for x in r] if r.returns_rows else []

def hm(m): return f"{m // 60:02d}:{m % 60:02d}"
def mins(s):
    h, m = s.split(":")[:2]
    return int(h) * 60 + int(m)
def today(): return dt.datetime.now(IST).date().isoformat()

def on_leave(day):
    return {r["stylist"] for r in q("SELECT stylist FROM leaves WHERE day=:d", d=day)}

def free(day, start, service, stylist, ignore=""):
    end = start + SERVICES[service][0]
    if stylist in on_leave(day) or start < OPEN or end > CLOSE:
        return False
    rows = q("SELECT * FROM bookings WHERE day=:d AND stylist=:s AND status='booked' AND id<>:i",
             d=day, s=stylist, i=ignore)
    return all(end <= r["start"] or start >= r["start"] + SERVICES[r["service"]][0] for r in rows)

def check(day, start, service, stylist):
    dt.date.fromisoformat(day)
    if service not in SERVICES: raise ValueError("Unknown service. Choose from: " + ", ".join(SERVICES))
    if stylist and stylist not in STYLISTS: raise ValueError("Unknown stylist. Choose from: " + ", ".join(STYLISTS))
    now = dt.datetime.now(IST)
    if (day, start) < (now.date().isoformat(), now.hour * 60 + now.minute):
        raise ValueError("That time is in the past.")

def slots(day, service, stylist=""):
    out = []
    for t in range(OPEN, CLOSE, 15):
        try: check(day, t, service, stylist)
        except ValueError as e:
            if "past" in str(e): continue
            raise
        names = [s for s in ([stylist] if stylist else STYLISTS) if free(day, t, service, s)]
        if names: out.append({"time": hm(t), "stylists": names})
    return out

def book(day, time, service, client, phone="", stylist=""):
    start = mins(time)
    check(day, start, service, stylist)
    if not client.strip(): raise ValueError("Client name is required.")
    with lock:
        name = next((s for s in ([stylist] if stylist else STYLISTS) if free(day, start, service, s)), None)
        if not name:
            near = [x["time"] for x in sorted(slots(day, service, stylist), key=lambda x: abs(mins(x["time"]) - start))[:3]]
            raise ValueError(f"Slot not available. Nearest free times: {near or 'none that day'}")
        bid = os.urandom(3).hex()
        q("INSERT INTO bookings VALUES (:i,:d,:s,:sv,:st,:c,:p,'booked')",
          i=bid, d=day, s=start, sv=service, st=name, c=client.strip()[:60], p=phone.strip()[:20])
    return {"id": bid, "date": day, "time": hm(start), "service": service, "stylist": name, "client": client}

def change(bid, day="", time="", service="", stylist="", status=""):
    with lock:
        found = q("SELECT * FROM bookings WHERE id=:i", i=bid)
        if not found: raise ValueError("No booking with that id.")
        b = found[0]
        new = dict(d=day or b["day"], s=mins(time) if time else b["start"], sv=service or b["service"],
                   st=stylist or b["stylist"], x=status or b["status"])
        if new["x"] not in ("booked", "done", "cancelled", "no-show"): raise ValueError("Invalid status.")
        moved = (new["d"], new["s"], new["sv"], new["st"]) != (b["day"], b["start"], b["service"], b["stylist"])
        if new["x"] == "booked" and (moved or b["status"] != "booked"):
            check(new["d"], new["s"], new["sv"], new["st"])
            if not free(new["d"], new["s"], new["sv"], new["st"], bid):
                raise ValueError("That stylist is not free then.")
        q("UPDATE bookings SET day=:d,start=:s,service=:sv,stylist=:st,status=:x WHERE id=:i", i=bid, **new)
    return {"id": bid, "date": new["d"], "time": hm(new["s"]), "stylist": new["st"], "status": new["x"]}

def listing(day):
    return [{**r, "time": hm(r["start"])} for r in q("SELECT * FROM bookings WHERE day=:d ORDER BY start", d=day)]

# ---------- MCP tools (what Claude can do) ----------
mcp = FastMCP("Nikhaar Salon", stateless_http=True, json_response=True,
              streamable_http_path=f"/{SECRET}/mcp",
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

@mcp.tool()
def salon_info() -> dict:
    """Services (minutes, price in INR), stylists, opening hours and today's date in India. Call this first."""
    return {"today": today(), "hours": f"{hm(OPEN)}-{hm(CLOSE)}", "stylists": STYLISTS,
            "services": {k: {"minutes": v[0], "price_inr": v[1]} for k, v in SERVICES.items()}}

@mcp.tool()
def check_availability(date: str, service: str, stylist: str = "") -> list:
    """Free start times for a service on a date (YYYY-MM-DD)."""
    return slots(date, service, stylist)

@mcp.tool()
def book_appointment(date: str, time: str, service: str, client: str, phone: str = "", stylist: str = "") -> dict:
    """Book an appointment (date YYYY-MM-DD, time HH:MM). Leave stylist empty to pick any free one."""
    return book(date, time, service, client, phone, stylist)

@mcp.tool()
def list_appointments(date: str) -> list:
    """All appointments on a date, with ids."""
    return listing(date)

@mcp.tool()
def update_appointment(id: str, date: str = "", time: str = "", service: str = "", stylist: str = "", status: str = "") -> dict:
    """Reschedule, reassign or set status (booked, done, cancelled, no-show)."""
    return change(id, date, time, service, stylist, status)

@mcp.tool()
def stylist_on_leave(date: str, stylist: str) -> dict:
    """Mark a stylist absent and move their bookings to free stylists at the same time.
    Returns moved and unmoved bookings; offer to write a short message for each client."""
    if stylist not in STYLISTS: raise ValueError("Unknown stylist.")
    moved, unmoved = [], []
    with lock:
        if stylist not in on_leave(date):
            q("INSERT INTO leaves VALUES (:d,:s)", d=date, s=stylist)
        for b in listing(date):
            if b["stylist"] != stylist or b["status"] != "booked": continue
            for s in STYLISTS:
                try:
                    change(b["id"], stylist=s)
                    moved.append({**b, "stylist": s}); break
                except ValueError: pass
            else: unmoved.append(b)
    return {"moved": moved, "needs_new_time": unmoved}

# ---------- Web pages (what people use) ----------
CSS = """:root{--bg:#fbf7fa;--ink:#2b1230;--card:#fff;--line:#e4d5e3;--accent:#8a1c5c}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#1c0f20;--ink:#f6eaf4;--card:#2a1830;--line:#4b3151;--accent:#c2448c}}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
header{border-bottom:6px double var(--accent);padding:20px;font:italic 30px Georgia,serif}
main{max-width:900px;margin:auto;padding:16px}a{color:var(--accent)}
form.row{display:flex;flex-wrap:wrap;gap:8px;padding:12px 0;border-bottom:1px solid var(--line)}
input,select{font:inherit;padding:8px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:4px}
button{font:inherit;padding:8px 16px;background:var(--accent);color:#fff;border:0;border-radius:20px;cursor:pointer}
.msg{padding:10px;border-left:4px solid var(--accent);background:var(--card)}"""

def page(body, msg=""):
    note = f'<p class="msg">{escape(msg)}</p>' if msg else ""
    return HTMLResponse(f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                        f'<title>Nikhaar Salon &amp; Parlour</title><style>{CSS}</style>'
                        f'<header>Nikhaar Salon &amp; Parlour</header><main>{note}{body}</main>')

def options(items, sel=""):
    return "".join(f'<option{" selected" if i == sel else ""}>{i}</option>' for i in items)

TOKEN = hmac.new((SECRET + PASSWORD).encode(), USER.encode(), hashlib.sha256).hexdigest()

@mcp.custom_route("/", methods=["GET", "POST"])
async def public(req):
    f = await req.form() if req.method == "POST" else req.query_params
    day, service, msg = f.get("date") or today(), f.get("service") or "Haircut", ""
    try:
        if req.method == "POST":
            b = book(day, f["time"], service, f["client"], f["phone"])
            msg = f"Booked: {b['service']} on {b['date']} at {b['time']} with {b['stylist']}."
        times = [s["time"] for s in slots(day, service)]
    except (ValueError, KeyError) as e:
        msg, times = str(e), []
    d, sv = escape(day), escape(service)
    form = (f'<form class="row" method="post"><input type="hidden" name="date" value="{d}">'
            f'<input type="hidden" name="service" value="{sv}"><select name="time" aria-label="Time">{options(times)}</select>'
            '<input name="client" placeholder="Your name" required><input name="phone" type="tel" placeholder="Phone" required>'
            '<button>Book appointment</button></form>') if times else "<p>No free times. Try another date.</p>"
    return page(f'<h2>Book your visit</h2><form class="row"><input type="date" name="date" value="{d}" min="{today()}">'
                f'<select name="service">{options(SERVICES, service)}</select><button>Show free times</button></form>'
                f'{form}<p><a href="/owner">Owner login</a></p>', msg)

@mcp.custom_route("/owner", methods=["GET", "POST"])
async def owner(req):
    f = await req.form() if req.method == "POST" else req.query_params
    if not hmac.compare_digest(req.cookies.get("auth", ""), TOKEN):
        if f.get("user") == USER and f.get("password") == PASSWORD:
            r = RedirectResponse("/owner", 303)
            r.set_cookie("auth", TOKEN, httponly=True, samesite="lax")
            return r
        return page('<h2>Owner login</h2><form class="row" method="post"><input name="user" placeholder="Username">'
                    '<input name="password" type="password" placeholder="Password"><button>Log in</button></form>')
    day, msg = f.get("date") or today(), ""
    if req.method == "POST" and f.get("id"):
        try:
            change(f["id"], f["newdate"], f["time"], f["service"], f["stylist"], f["status"])
            msg, day = "Saved.", f["newdate"]
        except (ValueError, KeyError) as e: msg = str(e)
    try: rows = listing(dt.date.fromisoformat(day).isoformat())
    except ValueError: day, rows = today(), listing(today())
    html = "".join(
        f'<form class="row" method="post"><input type="hidden" name="id" value="{r["id"]}">'
        f'<strong>{escape(r["client"])} {escape(r["phone"])}</strong><input type="date" name="newdate" value="{r["day"]}">'
        f'<input type="time" name="time" value="{r["time"]}"><select name="service">{options(SERVICES, r["service"])}</select>'
        f'<select name="stylist">{options(STYLISTS, r["stylist"])}</select>'
        f'<select name="status">{options(["booked", "done", "cancelled", "no-show"], r["status"])}</select>'
        '<button>Save</button></form>' for r in rows) or "<p>No appointments. Ask Claude to book one.</p>"
    away = ", ".join(on_leave(day)) or "nobody"
    return page(f'<h2>Appointments</h2><form class="row"><input type="date" name="date" value="{day}">'
                f'<button>Show date</button></form><p>On leave: {away}</p>{html}', msg)

app = mcp.streamable_http_app()
if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
