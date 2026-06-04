#!/usr/bin/env python3
"""
build_ev_geojson.py
-------------------
Fetches fast EV charging stations from the NREL Alternative Fuels Station API
and writes ev_chargers.geojson for the EV Charger Map app.

Filters applied:
  - DC fast chargers >= 125 kW only
  - Must support Tesla-compatible connector (NACS / CCS1)
  - Public access only
  - Duplicates collapsed — one point per physical location

Requirements:  pip install requests
               tkinter  (bundled with the Windows Python installer)
"""

import os
import sys
import json
import math
import threading

try:
    import tkinter as tk
    from tkinter import ttk, scrolledtext, messagebox
except ImportError:
    print("ERROR: tkinter not found. Please install Python from python.org (the official installer includes tkinter).")
    input("\nPress Enter to close...")
    sys.exit(1)

try:
    import requests
except ImportError:
    # Show a GUI error if we can
    try:
        root = tk.Tk(); root.withdraw()
        messagebox.showerror(
            "Missing library",
            "The 'requests' library is not installed.\n\n"
            "Open a Command Prompt and run:\n\n    pip install requests\n\nThen try again."
        )
        root.destroy()
    except Exception:
        print("ERROR: 'requests' is not installed.  Run:  pip install requests")
        input("\nPress Enter to close...")
    sys.exit(1)

# ── Configuration ─────────────────────────────────────────────────────────────

NREL_URL        = "https://developer.nlr.gov/api/alt-fuel-stations/v1.json"
MIN_KW          = 125
DEDUP_RADIUS_M  = 50
DEFAULT_OUTPUT  = "ev_chargers.geojson"
DEFAULT_API_KEY = "DEMO_KEY"

NETWORK_MAP = {
    "Tesla":                 "tesla",
    "Tesla Destination":     "tesla",
    "ChargePoint Network":   "chargepoint",
    "Electrify America":     "electrifyamerica",
    "EVgo Network":          "evgo",
    "Blink Network":         "blink",
    "Walmart":               "walmart",
}

TESLA_COMPATIBLE = {"NACS", "J1772COMBO", "TESLA"}

# ── Core logic (same as before) ───────────────────────────────────────────────

def haversine_m(lat1, lon1, lat2, lon2):
    R = 6_371_000
    d = math.pi / 180
    dlat = (lat2 - lat1) * d
    dlon = (lon2 - lon1) * d
    a = math.sin(dlat/2)**2 + math.cos(lat1*d)*math.cos(lat2*d)*math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))

def classify_network(raw):
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned in NETWORK_MAP:
        return NETWORK_MAP[cleaned]
    for k, v in NETWORK_MAP.items():
        if k.upper() == cleaned.upper():
            return v
    return None

def station_max_kw(s):
    for field in ("ev_dc_fast_level2_max_kw", "ev_max_power_kw", "max_power_kw"):
        val = s.get(field)
        if val and isinstance(val, (int, float)) and val > 0:
            return int(val)
    if (s.get("ev_dc_fast_num") or 0) > 0:
        net = classify_network(s.get("ev_network", ""))
        if net in ("tesla", "electrifyamerica", "evgo", "blink", "chargepoint", "walmart"):
            return 150
    return 0

def has_tesla_connector(s):
    connectors = s.get("ev_connector_types") or []
    if isinstance(connectors, str):
        connectors = connectors.split()
    for c in connectors:
        if c.upper() in {x.upper() for x in TESLA_COMPATIBLE}:
            return True
    if classify_network(s.get("ev_network", "")) == "tesla":
        return True
    return False

def is_public(s):
    access = (s.get("access_code") or "").lower()
    detail = (s.get("access_detail_code") or "").lower()
    if access not in ("public", ""):
        return False
    if detail in ("government_only", "military_only", "card_key_required"):
        return False
    return True

def deduplicate(features):
    kept = []
    for feat in features:
        lon, lat = feat["geometry"]["coordinates"]
        net_id = feat["properties"]["network_id"]
        kw     = feat["properties"]["max_kw"]
        dup = False
        for ex in kept:
            if ex["properties"]["network_id"] != net_id:
                continue
            elon, elat = ex["geometry"]["coordinates"]
            if haversine_m(lat, lon, elat, elon) < DEDUP_RADIUS_M:
                if kw > ex["properties"]["max_kw"]:
                    ex["properties"]["max_kw"] = kw
                dup = True
                break
        if not dup:
            kept.append(feat)
    return kept

def fetch_and_build(api_key, output_path, log, done_callback):
    """
    Runs in a background thread.
    log(msg)  — append a line to the GUI log.
    done_callback(success, msg) — called when finished.
    """
    import datetime

    all_stations = []
    limit  = 200
    offset = 0

    log(f"API key: {'DEMO_KEY (rate limited)' if api_key == 'DEMO_KEY' else '***' + api_key[-4:]}")
    log(f"Output:  {output_path}\n")
    log("Fetching stations from NREL...")

    while True:
        params = {
            "api_key":            api_key,
            "fuel_type":          "ELEC",
            "ev_charging_level":  "dc_fast",
            "access":             "public",
            "status":             "E",
            # Filter by our 6 networks server-side (faster, less data)
            "ev_network":         "Tesla,Tesla Destination,ChargePoint Network,"
                                  "Electrify America,eVgo Network,Blink Network,WALMART",
            # Only NACS/CCS1 connectors (Tesla-compatible)
            "ev_connector_type":  "TESLA,J1772COMBO",
            # Minimum 125 kW server-side
            "ev_power_kw_min":    MIN_KW,
            "limit":              limit,
            "offset":             offset,
        }
        try:
            resp = requests.get(NREL_URL, params=params, timeout=30)
            resp.raise_for_status()
        except requests.RequestException as e:
            done_callback(False, f"Network error: {e}\n\nCheck your internet connection and try again.")
            return

        data     = resp.json()
        stations = data.get("fuel_stations", [])
        total    = data.get("total_results", 0)

        if not stations:
            break

        all_stations.extend(stations)
        fetched = offset + len(stations)
        log(f"  Fetched {fetched} / {total}")

        if fetched >= total:
            break
        offset += limit

    log(f"\nTotal raw stations: {len(all_stations)}")

    # Filter
    features = []
    sk_net = sk_kw = sk_conn = sk_acc = 0

    for s in all_stations:
        net_id = classify_network(s.get("ev_network", ""))
        if net_id is None:           sk_net += 1;  continue
        lat = s.get("latitude");  lon = s.get("longitude")
        if lat is None or lon is None: continue
        kw = station_max_kw(s)
        if kw < MIN_KW:              sk_kw += 1;   continue
        if not has_tesla_connector(s): sk_conn += 1; continue
        if not is_public(s):         sk_acc += 1;  continue

        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [float(lon), float(lat)]},
            "properties": {
                "name":       s.get("station_name") or net_id,
                "network_id": net_id,
                "network":    s.get("ev_network", ""),
                "icon":       net_id,
                "max_kw":     kw,
                "dc_fast_num":s.get("ev_dc_fast_num") or 0,
                "address":    s.get("street_address", ""),
                "city":       s.get("city", ""),
                "state":      s.get("state", ""),
                "zip":        s.get("zip", ""),
            },
        })

    log(f"\nFilter results:")
    log(f"  Passed all filters:      {len(features)}")
    log(f"  Skipped (wrong network): {sk_net}")
    log(f"  Skipped (<{MIN_KW} kW):    {sk_kw}")
    log(f"  Skipped (no NACS/CCS1):  {sk_conn}")
    log(f"  Skipped (not public):    {sk_acc}")

    before = len(features)
    features = deduplicate(features)
    log(f"  After dedup:             {len(features)}  (removed {before - len(features)} duplicates)")

    geojson = {
        "type":      "FeatureCollection",
        "generated": datetime.datetime.utcnow().isoformat() + "Z",
        "features":  features,
    }

    try:
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(geojson, f, separators=(",", ":"))
    except OSError as e:
        done_callback(False, f"Could not write file:\n{e}")
        return

    done_callback(True, f"Done!  {len(features)} charging locations written to:\n{output_path}")

# ── GUI ───────────────────────────────────────────────────────────────────────

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("EV Charger GeoJSON Builder")
        self.resizable(False, False)
        self._build_ui()
        self._center()

    def _center(self):
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"+{(sw-w)//2}+{(sh-h)//2}")

    def _build_ui(self):
        PAD = dict(padx=12, pady=6)

        # ── Header ──
        header = tk.Frame(self, bg="#1a1a2e")
        header.pack(fill="x")
        tk.Label(header, text="⚡ EV Fast Charger GeoJSON Builder",
                 bg="#1a1a2e", fg="#e0e0ff",
                 font=("Segoe UI", 14, "bold"), pady=10).pack()
        tk.Label(header,
                 text="Fetches 125 kW+ public chargers with Tesla-compatible connectors from NREL AFDC",
                 bg="#1a1a2e", fg="#8888aa",
                 font=("Segoe UI", 9)).pack(pady=(0, 10))

        body = tk.Frame(self, padx=16, pady=10)
        body.pack(fill="both")

        # ── API Key ──
        tk.Label(body, text="NREL API Key:", font=("Segoe UI", 10, "bold"),
                 anchor="w").grid(row=0, column=0, sticky="w", pady=(4, 2))

        key_row = tk.Frame(body)
        key_row.grid(row=1, column=0, sticky="ew", pady=(0, 4))

        self.api_key_var = tk.StringVar(value=DEFAULT_API_KEY)
        self.key_entry = tk.Entry(key_row, textvariable=self.api_key_var,
                                  font=("Consolas", 11), width=42)
        self.key_entry.pack(side="left", fill="x", expand=True)

        tk.Label(key_row, text=" ", width=1).pack(side="left")

        tk.Button(key_row, text="Clear", font=("Segoe UI", 9),
                  command=lambda: self.api_key_var.set("")).pack(side="left")

        tk.Label(body,
                 text="Get a free key → https://developer.nlr.gov/signup/",
                 fg="#555", font=("Segoe UI", 8)).grid(row=2, column=0, sticky="w", pady=(0, 8))

        # ── Output path ──
        tk.Label(body, text="Output file:", font=("Segoe UI", 10, "bold"),
                 anchor="w").grid(row=3, column=0, sticky="w", pady=(4, 2))

        out_row = tk.Frame(body)
        out_row.grid(row=4, column=0, sticky="ew", pady=(0, 10))

        # Default output: same folder as this script
        default_out = os.path.join(os.path.dirname(os.path.abspath(__file__)), DEFAULT_OUTPUT)
        self.out_var = tk.StringVar(value=default_out)
        tk.Entry(out_row, textvariable=self.out_var,
                 font=("Consolas", 9), width=42).pack(side="left", fill="x", expand=True)
        tk.Label(out_row, text=" ", width=1).pack(side="left")
        tk.Button(out_row, text="Browse…", font=("Segoe UI", 9),
                  command=self._browse).pack(side="left")

        # ── Run button ──
        self.run_btn = tk.Button(body, text="▶  Fetch & Build GeoJSON",
                                 font=("Segoe UI", 11, "bold"),
                                 bg="#2962ff", fg="white",
                                 activebackground="#1a3fbb", activeforeground="white",
                                 relief="flat", padx=14, pady=8,
                                 command=self._run)
        self.run_btn.grid(row=5, column=0, sticky="ew", pady=(0, 10))

        # ── Log box ──
        tk.Label(body, text="Log:", font=("Segoe UI", 9, "bold"),
                 anchor="w").grid(row=6, column=0, sticky="w")

        self.log_box = scrolledtext.ScrolledText(body, height=14, width=68,
                                                  font=("Consolas", 9),
                                                  bg="#0d0d0d", fg="#ccffcc",
                                                  insertbackground="white",
                                                  state="disabled")
        self.log_box.grid(row=7, column=0, sticky="nsew", pady=(2, 6))

        # ── Status bar ──
        self.status_var = tk.StringVar(value="Ready.")
        tk.Label(body, textvariable=self.status_var,
                 fg="#555", font=("Segoe UI", 8),
                 anchor="w").grid(row=8, column=0, sticky="w")

        body.columnconfigure(0, weight=1)

    def _browse(self):
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            defaultextension=".geojson",
            filetypes=[("GeoJSON files", "*.geojson"), ("All files", "*.*")],
            initialfile=DEFAULT_OUTPUT,
            title="Save GeoJSON as…"
        )
        if path:
            self.out_var.set(path)

    def _log(self, msg):
        """Append a line to the log box (thread-safe via after())."""
        def _append():
            self.log_box.config(state="normal")
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
            self.log_box.config(state="disabled")
        self.after(0, _append)

    def _set_status(self, msg):
        self.after(0, lambda: self.status_var.set(msg))

    def _run(self):
        api_key = self.api_key_var.get().strip()
        if not api_key:
            messagebox.showwarning("No API key", "Please enter an NREL API key before running.")
            return

        output_path = self.out_var.get().strip()
        if not output_path:
            messagebox.showwarning("No output path", "Please choose an output file path.")
            return

        # Clear log, disable button
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")
        self.run_btn.config(state="disabled", text="⏳  Running…")
        self._set_status("Fetching data from NREL…")

        def done(success, msg):
            def _ui():
                self.run_btn.config(state="normal", text="▶  Fetch & Build GeoJSON")
                if success:
                    self._set_status("Complete ✓")
                    self._log("\n" + "─"*50)
                    self._log(msg)
                    messagebox.showinfo("Done!", msg)
                else:
                    self._set_status("Error — see log.")
                    self._log("\nERROR: " + msg)
                    messagebox.showerror("Error", msg)
            self.after(0, _ui)

        thread = threading.Thread(
            target=fetch_and_build,
            args=(api_key, output_path, self._log, done),
            daemon=True,
        )
        thread.start()

# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = App()
    app.mainloop()
