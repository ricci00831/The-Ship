import json
import math
import signal
import sys
import time
import urllib.error
import urllib.request

HOST = "192.168.101.1"
PORT_NAV = 2009   # set_target
PORT_MAIN = 2011  # pos, stations_in_reach, buy, sell
PORT_HOLD = 2012  # hold

RESOURCE = "IRON"
GOAL_AMOUNT = 12          # so viel muss am Ende an Bord sein
GOAL_STATION = "VESTA"    # dort muss das Schiff am Ende stehen

ARRIVE_RADIUS = 50.0      # Distanz, ab der "angekommen" gilt
STOP_SPEED = 0.5          # darunter gilt das Schiff als stehend
POLL_SECONDS = 0.5        # Abstand zwischen Positions-Abfragen
MAX_TRIP_SECONDS = 900    # Sicherheits-Timeout pro Flug
MAX_TRADE_RUNS = 50       # Notbremse gegen Endlosschleife

# Ziel als Koordinaten statt Stationsname senden.
# Stationsnamen funktionieren offenbar nur bei nahen Stationen.
USE_COORDINATES = True
STALL_SECONDS = 8         # so lange Stillstand, dann Flugbefehl neu senden
MAX_STALL_RETRIES = 3     # danach abbrechen

STATIONS = {
    "CORE":  {"name": "Core Station",  "x": 0,     "y": 0},
    "AZURA": {"name": "Azura Station", "x": -1000, "y": 1000},
    "VESTA": {"name": "Vesta Station", "x": 7000,  "y": 7000},
}

BUY_AT = STATIONS["AZURA"]
SELL_AT = STATIONS["CORE"]
GOAL_AT = STATIONS[GOAL_STATION]

# ---------------------------------------------------------------------------
# HTTP HELFER
# ---------------------------------------------------------------------------

stopping = False


def _on_sigint(signum, frame):
    global stopping
    print("\n[!] Abbruch angefordert, beende nach dem aktuellen Schritt...")
    stopping = True


signal.signal(signal.SIGINT, _on_sigint)


class ApiError(Exception):
    pass


def request(port, path, method="GET", body=None):
    url = "http://%s:%d%s" % (HOST, port, path)
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
    except Exception as err:
        raise ApiError("Netzwerkfehler bei %s %s: %s" % (method, url, err))

    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ApiError("Keine gueltige JSON-Antwort von %s: %s" % (url, raw[:200]))

    if parsed.get("kind") != "success":
        msg = parsed.get("msg") or parsed.get("message") or json.dumps(parsed)
        raise ApiError("API-Fehler bei %s %s: %s" % (method, path, msg))
    return parsed


def retry(label, fn, tries=3):
    last = None
    for i in range(1, tries + 1):
        try:
            return fn()
        except ApiError as err:
            last = err
            print("[warn] %s fehlgeschlagen (%d/%d): %s" % (label, i, tries, err))
            if i < tries:
                time.sleep(i)
    raise last


# ---------------------------------------------------------------------------
# API WRAPPER
# ---------------------------------------------------------------------------

def get_pos():
    return request(PORT_MAIN, "/pos")


def get_hold():
    return request(PORT_HOLD, "/hold")


def get_stations_in_reach():
    return request(PORT_MAIN, "/stations_in_reach")


def set_target(target):
    return request(PORT_NAV, "/set_target", "POST", {"target": target})


def buy(station, what, amount):
    return request(PORT_MAIN, "/buy", "POST",
                   {"station": station, "what": what, "amount": amount})


def sell(station, what, amount):
    return request(PORT_MAIN, "/sell", "POST",
                   {"station": station, "what": what, "amount": amount})


# ---------------------------------------------------------------------------
# ZUSTAND
# ---------------------------------------------------------------------------

def hold_info():
    h = get_hold()["hold"]
    return {
        "iron": h.get("resources", {}).get(RESOURCE, 0),
        "credits": h["credits"],
        "free": h["hold_free"],
        "size": h["hold_size"],
    }


def station_in_reach(name):
    return get_stations_in_reach().get("stations", {}).get(name)


def distance(pos, station):
    return math.hypot(pos["x"] - station["x"], pos["y"] - station["y"])


def speed_of(pos_data):
    v = pos_data.get("velocity", {})
    return math.hypot(v.get("x", 0.0), v.get("y", 0.0))


def price_for(reach_info, field):
    res = (reach_info or {}).get("resources", {}).get(RESOURCE)
    if not res or field not in res:
        raise ApiError("Station handelt nicht mit %s (%s fehlt)." % (RESOURCE, field))
    return res[field]


# ---------------------------------------------------------------------------
# NAVIGATION
# ---------------------------------------------------------------------------

def fly_to(station):
    """Fliegt zur Station, stoppt dort und prueft ob wir wirklich da sind."""
    start = get_pos()
    start_dist = distance(start["pos"], station)

    if start_dist <= ARRIVE_RADIUS and speed_of(start) <= STOP_SPEED:
        print("[nav] Stehe bereits bei %s." % station["name"])
        return station_in_reach(station["name"])

    if USE_COORDINATES:
        target = {"x": station["x"], "y": station["y"]}
    else:
        target = station["name"]

    print("[nav] Ziel: %s (%s/%s) - Distanz %.0f"
          % (station["name"], station["x"], station["y"], start_dist))
    retry("set_target", lambda: set_target(target))

    deadline = time.time() + MAX_TRIP_SECONDS
    last_log = 0.0
    last_progress = time.time()
    best_dist = start_dist
    stall_retries = 0

    while not stopping:
        if time.time() > deadline:
            raise ApiError("Timeout beim Flug zu %s" % station["name"])
        time.sleep(POLL_SECONDS)

        cur = retry("Positionsabfrage", get_pos)
        remaining = distance(cur["pos"], station)

        if time.time() - last_log > 3:
            print("[nav]   noch %.0f entfernt (Speed %.1f)" % (remaining, speed_of(cur)))
            last_log = time.time()

        if remaining <= ARRIVE_RADIUS:
            break

        # Fortschritt? (mindestens 1 Einheit naeher als der bisherige Bestwert)
        if remaining < best_dist - 1:
            best_dist = remaining
            last_progress = time.time()
            continue

        # Stillstand erkannt
        if time.time() - last_progress > STALL_SECONDS:
            stall_retries += 1
            if stall_retries > MAX_STALL_RETRIES:
                raise ApiError(
                    "Schiff bewegt sich nicht Richtung %s (Speed %.1f, Distanz %.0f).\n"
                    "    Moegliche Ursachen: Treibstoff/Energie leer, Antrieb aus,\n"
                    "    oder das Ziel wird nicht akzeptiert."
                    % (station["name"], speed_of(cur), remaining))
            print("[nav] Kein Fortschritt seit %ds - sende Flugbefehl erneut (%d/%d)"
                  % (STALL_SECONDS, stall_retries, MAX_STALL_RETRIES))
            retry("set_target", lambda: set_target(target))
            last_progress = time.time()

    if stopping:
        raise ApiError("Abgebrochen waehrend des Flugs.")

    print("[nav] Bremse bei %s..." % station["name"])
    retry("stop", lambda: set_target("stop"))

    stop_deadline = time.time() + 60
    while time.time() < stop_deadline:
        if speed_of(get_pos()) <= STOP_SPEED:
            break
        time.sleep(POLL_SECONDS)

    reach = station_in_reach(station["name"])
    if not reach:
        raise ApiError("%s ist trotz Ankunft nicht in stations_in_reach - zu weit weg?"
                       % station["name"])

    print("[nav] Angekommen und gestoppt bei %s." % station["name"])
    return reach


# ---------------------------------------------------------------------------
# HANDEL
# ---------------------------------------------------------------------------

def buy_up_to(reach_info, limit):
    """Kauft so viel wie moeglich, maximal `limit` Stueck."""
    price = price_for(reach_info, "buy_price")
    h = hold_info()

    affordable = h["credits"] // price if price > 0 else limit
    amount = max(0, min(limit, h["free"], affordable))

    if amount <= 0:
        print("[buy] Nichts kaufbar (Credits %d, Preis %d, frei %d)."
              % (h["credits"], price, h["free"]))
        return 0

    print("[buy] Kaufe %dx %s @ %d = %d Credits" % (amount, RESOURCE, price, amount * price))
    retry("Kauf", lambda: buy(BUY_AT["name"], RESOURCE, amount))
    return amount


def sell_all(station, reach_info):
    """Verkauft alles vorhandene Eisen."""
    price = price_for(reach_info, "sell_price")
    h = hold_info()
    if h["iron"] <= 0:
        print("[sell] Kein Eisen an Bord.")
        return 0
    print("[sell] Verkaufe %dx %s @ %d = +%d Credits"
          % (h["iron"], RESOURCE, price, h["iron"] * price))
    retry("Verkauf", lambda: sell(station["name"], RESOURCE, h["iron"]))
    return h["iron"]


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    h = hold_info()
    print("[start] Credits: %d | %s: %d | Laderaum: %d/%d"
          % (h["credits"], RESOURCE, h["iron"], h["size"] - h["free"], h["size"]))
    print("[mission] Ziel: %dx %s bei %s\n" % (GOAL_AMOUNT, RESOURCE, GOAL_AT["name"]))

    run = 0

    # --- Phase 1: Credits verdienen bis die volle Ladung bezahlbar ist
    while not stopping:
        h = hold_info()
        reach = station_in_reach(BUY_AT["name"])
        buy_price = price_for(reach, "buy_price") if reach else 5
        still_needed = GOAL_AMOUNT - h["iron"]
        cost = still_needed * buy_price

        if still_needed <= 0:
            print("[plan] Volle Ladung bereits an Bord.")
            break
        if h["credits"] >= cost:
            print("[plan] Genug Credits (%d >= %d) fuer %dx %s."
                  % (h["credits"], cost, still_needed, RESOURCE))
            break

        run += 1
        if run > MAX_TRADE_RUNS:
            raise ApiError("Zu viele Handelsrunden ohne Ziel zu erreichen - abgebrochen.")

        print("\n=== Handelsrunde %d === (Credits %d, brauche %d)" % (run, h["credits"], cost))

        azura = fly_to(BUY_AT)
        bought = buy_up_to(azura, h["free"])
        if bought == 0 and hold_info()["iron"] == 0:
            raise ApiError("Pleite: keine Credits zum Kaufen und kein Eisen zum Verkaufen.")

        core = fly_to(SELL_AT)
        sell_all(SELL_AT, core)

        print("[bilanz] Credits: %d" % hold_info()["credits"])

    if stopping:
        return

    # --- Phase 2: Volle Ladung holen und zum Ziel fliegen
    h = hold_info()
    if h["iron"] < GOAL_AMOUNT:
        print("\n=== Finale Ladung ===")
        azura = fly_to(BUY_AT)
        buy_up_to(azura, GOAL_AMOUNT - h["iron"])

    h = hold_info()
    if h["iron"] < GOAL_AMOUNT:
        raise ApiError("Konnte nur %dx %s laden, brauche %d."
                       % (h["iron"], RESOURCE, GOAL_AMOUNT))

    print("\n=== Anflug auf %s ===" % GOAL_AT["name"])
    fly_to(GOAL_AT)

    end = hold_info()
    pos = get_pos()["pos"]
    print("\n[FERTIG] %dx %s bei %s (%.0f/%.0f), Credits: %d"
          % (end["iron"], RESOURCE, GOAL_AT["name"], pos["x"], pos["y"], end["credits"]))


if __name__ == "__main__":
    try:
        main()
    except ApiError as err:
        print("\n[FEHLER] %s" % err)
        try:
            set_target("stop")
        except Exception:
            pass
        sys.exit(1)
