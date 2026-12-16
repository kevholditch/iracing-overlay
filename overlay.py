"""
iRacing overlay - Relative + Standings (RaceLab-style)

Run:      python overlay.py           (connects to iRacing, waits if not running)
Demo:     python overlay.py --demo    (fake multi-class field, no iRacing needed)

Controls: drag a panel to move it; right-click for lock / opacity / reset / quit.
iRacing must be in Borderless Windowed or Windowed mode (overlays can't draw
on top of exclusive full screen).
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import math
import os
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QApplication, QMenu, QWidget

# When packaged as an .exe, keep the config next to the .exe (not in the temp unpack dir)
_BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CONFIG_PATH = _BASE_DIR / "overlay_config.json"
LOG_PATH = _BASE_DIR / "overlay.log"

try:
    from _version import VERSION  # written by the GitHub build
except ImportError:
    VERSION = "dev"

log = logging.getLogger("overlay")


def setup_logging():
    log.setLevel(logging.INFO)
    try:
        h = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    except OSError:
        pass

DEFAULT_CONFIG = {
    "opacity": 0.9,
    "font_size": 11,
    "locked": False,
    "relative": {"x": 60, "y": 500, "ahead": 4, "behind": 4, "visible": True},
    "standings": {"x": 60, "y": 60, "top_per_class": 3, "around_player": 2,
                  "max_rows_per_class": 10, "visible": True},
}


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class Car:
    idx: int
    name: str
    number: str
    cls_name: str
    cls_color: str
    cls_est_lap: float
    irating: int
    lic: str
    lic_color: str
    pos: int = 0
    cls_pos: int = 0
    lap: int = 0
    lap_completed: int = -1
    pct: float = 0.0
    est_time: float = 0.0
    f2_time: float = 0.0
    last_lap: float = -1.0
    best_lap: float = -1.0
    on_pit: bool = False
    in_world: bool = True
    is_player: bool = False

    @property
    def dist(self) -> float:
        return self.lap + self.pct


@dataclass
class Snapshot:
    cars: list[Car]
    player_idx: int
    ref_lap: float
    session_type: str = "Race"
    time_remain: float = -1
    laps_remain: int = -1
    track: str = ""
    track_temp: str = ""
    connected: bool = True
    incidents: int = -1
    inc_limit: str = ""
    laps_total: int = -1
    fuel: float = -1.0
    flags: int = 0
    session_num: int = 0
    session_key: tuple = ()    # changes whenever we're in a different session (new sim, new sub-session)
    session_state: int = 4     # irsdk SessionState: 3 parade, 4 racing, 5 chequered, 6 cool-down
    session_time: float = 0.0
    gap_fn: object = None      # set by RaceTracker: gap_fn(car_behind, car_ahead) -> seconds | None

    @property
    def is_race(self) -> bool:
        return "race" in self.session_type.lower()

    def player(self) -> Car | None:
        return next((c for c in self.cars if c.idx == self.player_idx), None)


def _hex_color(v, default="#888888") -> str:
    try:
        if isinstance(v, str):
            v = int(v, 16)
        return f"#{int(v) & 0xFFFFFF:06x}"
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# iRacing data source
# --------------------------------------------------------------------------
class IRacingSource:
    STALL_SECONDS = 5

    def __init__(self, ir=None):
        if ir is None:
            import irsdk  # pyirsdk
            ir = irsdk.IRSDK()
        self.ir = ir
        self.connected = False
        self.conn_id = 0
        self._drivers_siu = None
        self._drivers: dict[int, dict] = {}
        self._player_idx = -1
        self._ref_lap = 90.0
        self._last_siu = 0
        self._last_sim_tick = None
        self._tick_changed_at = 0.0

    def _disconnect(self, reason: str):
        log.info("disconnect: %s", reason)
        self.connected = False
        self.ir.shutdown()

    def _check_connection(self):
        ir = self.ir
        if self.connected:
            if not (ir.is_initialized and ir.is_connected):
                self._disconnect("sim closed")
            else:
                # iRacing launches a new sim for every session you join. If that happens
                # without us seeing a disconnect, pyirsdk keeps serving the PREVIOUS
                # session's driver list (its YAML cache only refreshes when the update
                # counter goes up, and a new sim restarts it). Detect that and reconnect.
                siu = ir.session_info_update
                sim_tick = ir["SessionTick"]
                now = time.monotonic()
                if siu < self._last_siu:
                    self._disconnect(f"new sim detected (session info counter {self._last_siu} -> {siu})")
                elif sim_tick is not None and self._last_sim_tick is not None and sim_tick < self._last_sim_tick:
                    self._disconnect(f"new sim detected (tick {self._last_sim_tick} -> {sim_tick})")
                else:
                    if sim_tick != self._last_sim_tick:
                        self._tick_changed_at = now
                    elif now - self._tick_changed_at > self.STALL_SECONDS:
                        self._disconnect("telemetry stalled")
                    if self.connected:
                        self._last_siu, self._last_sim_tick = siu, sim_tick
        if not self.connected and ir.startup() and ir.is_initialized and ir.is_connected:
            self.connected = True
            self.conn_id += 1
            self._drivers_siu = None
            self._last_siu, self._last_sim_tick = 0, None
            self._tick_changed_at = time.monotonic()
            log.info("connected to iRacing (connection %d)", self.conn_id)

    def _load_drivers(self):
        # Driver list lives in the session YAML; rebuild it whenever iRacing bumps the
        # session-info counter (drivers joining/leaving, new session, etc.).
        siu = self.ir.session_info_update
        if siu == self._drivers_siu:
            return
        self._drivers_siu = siu
        di = self.ir["DriverInfo"] or {}
        self._player_idx = di.get("DriverCarIdx", -1)
        self._ref_lap = float(di.get("DriverCarEstLapTime") or 90.0)
        self._drivers = {}
        for d in di.get("Drivers", []):
            if d.get("CarIsPaceCar") or d.get("IsSpectator"):
                continue
            cls = (d.get("CarClassShortName") or d.get("CarScreenNameShort") or "").strip()
            self._drivers[d["CarIdx"]] = d | {"_cls": cls}
        log.info("driver list loaded: %d cars, player idx %s (session info %s)",
                 len(self._drivers), self._player_idx, siu)

    def poll(self) -> Snapshot | None:
        self._check_connection()
        if not self.connected:
            return None
        ir = self.ir
        ir.freeze_var_buffer_latest()
        try:
            self._load_drivers()
            g = lambda k: ir[k] or []
            pos, cpos = g("CarIdxPosition"), g("CarIdxClassPosition")
            lap, pct = g("CarIdxLap"), g("CarIdxLapDistPct")
            est, f2 = g("CarIdxEstTime"), g("CarIdxF2Time")
            last, best = g("CarIdxLastLapTime"), g("CarIdxBestLapTime")
            pit, surf = g("CarIdxOnPitRoad"), g("CarIdxTrackSurface")
            lapc = g("CarIdxLapCompleted")

            cars = []
            for idx, d in self._drivers.items():
                if idx >= len(pct):
                    continue
                cars.append(Car(
                    idx=idx,
                    name=d.get("UserName", "?"),
                    number=str(d.get("CarNumber", "")),
                    cls_name=d["_cls"],
                    cls_color=_hex_color(d.get("CarClassColor"), "#ffffff"),
                    cls_est_lap=float(d.get("CarClassEstLapTime") or 0),
                    irating=int(d.get("IRating") or 0),
                    lic=str(d.get("LicString") or ""),
                    lic_color=_hex_color(d.get("LicColor")),
                    pos=pos[idx], cls_pos=cpos[idx], lap=lap[idx], pct=pct[idx],
                    lap_completed=lapc[idx] if idx < len(lapc) else -1,
                    est_time=est[idx], f2_time=f2[idx],
                    last_lap=last[idx], best_lap=best[idx],
                    on_pit=bool(pit[idx]),
                    in_world=surf[idx] != -1 and pct[idx] >= 0,
                    is_player=idx == self._player_idx,
                ))

            sess_num = ir["SessionNum"] or 0
            sessions = (ir["SessionInfo"] or {}).get("Sessions", [])
            sess = sessions[sess_num] if sess_num < len(sessions) else {}
            stype = sess.get("SessionType", "")
            try:
                laps_total = int(sess.get("SessionLaps"))
            except (TypeError, ValueError):
                laps_total = -1  # "unlimited" = timed session
            wk = ir["WeekendInfo"] or {}
            ref = self._ref_lap
            me = next((c for c in cars if c.is_player), None)
            if me and me.best_lap and me.best_lap > 0:
                ref = me.best_lap
            return Snapshot(
                cars=cars, player_idx=self._player_idx, ref_lap=ref,
                session_type=stype,
                time_remain=ir["SessionTimeRemain"] if ir["SessionTimeRemain"] is not None else -1,
                laps_remain=ir["SessionLapsRemainEx"] if ir["SessionLapsRemainEx"] is not None else -1,
                track=wk.get("TrackDisplayShortName", ""),
                track_temp=str(wk.get("TrackSurfaceTemp", "")),
                incidents=ir["PlayerCarMyIncidentCount"] if ir["PlayerCarMyIncidentCount"] is not None else -1,
                inc_limit=str((wk.get("WeekendOptions") or {}).get("IncidentLimit", "")),
                laps_total=laps_total,
                fuel=ir["FuelLevel"] if ir["FuelLevel"] is not None else -1.0,
                flags=ir["SessionFlags"] or 0,
                session_num=sess_num,
                session_key=(self.conn_id, ir["SessionUniqueID"], sess_num),
                session_state=ir["SessionState"] or 0,
                session_time=ir["SessionTime"] or 0.0,
            )
        finally:
            ir.unfreeze_var_buffer_latest()


# --------------------------------------------------------------------------
# Demo data source (multi-class field going round a fake track)
# --------------------------------------------------------------------------
class DemoSource:
    NAMES = ["Max Holloway", "Lena Fischer", "Tom Okafor", "Kevin Price", "Ana Ruiz",
             "Jakub Nowak", "Sam Whitley", "Yuki Tanaka", "Marco Bellini", "Chloe Martin",
             "Oskar Lind", "Priya Shah", "Dan Mercer", "Isabel Costa", "Ben Archer",
             "Luca Romano", "Hannah Berg", "Rory Doyle", "Felix Wagner", "Nina Petrova",
             "Josh Carter", "Elena Vidal"]
    CLASSES = [("GT3", "#ffda59", 98.0, 12), ("GT4", "#33ceff", 106.0, 10)]
    LICS = [("A", "#0153db"), ("B", "#00c702"), ("C", "#fec104"), ("Pro", "#000000")]

    def __init__(self):
        rnd = random.Random(7)
        self.t0 = time.monotonic()
        self.cars: list[Car] = []
        self.pace: dict[int, float] = {}
        idx = 0
        for cname, ccol, lap_t, n in self.CLASSES:
            for _ in range(n):
                lic, lcol = rnd.choice(self.LICS)
                c = Car(idx=idx, name=self.NAMES[idx], number=str(rnd.randint(2, 99)),
                        cls_name=cname, cls_color=ccol, cls_est_lap=lap_t,
                        irating=rnd.randint(1200, 5200),
                        lic=f"{lic} {rnd.uniform(1, 4.99):.2f}", lic_color=lcol)
                self.pace[idx] = lap_t * rnd.uniform(0.985, 1.025)
                c.pct = (1 - idx * 0.037) % 1.0
                c.lap = 3 if c.pct > 0.5 else 4
                c.best_lap = self.pace[idx] - rnd.uniform(0.2, 0.8)
                c.last_lap = self.pace[idx] + rnd.uniform(-0.3, 0.6)
                self.cars.append(c)
                idx += 1
        self.player = 3
        self.cars[self.player].is_player = True
        self._start_dist = {c.idx: c.dist for c in self.cars}

    def poll(self) -> Snapshot:
        t = time.monotonic() - self.t0
        for c in self.cars:
            p = self.pace[c.idx]
            d = self._start_dist[c.idx] + t / p + 0.004 * math.sin(t / 7 + c.idx)
            c.lap, c.pct = int(d), d % 1.0
            c.est_time = c.pct * c.cls_est_lap
            c.on_pit = 0.97 < (d * 0.31 + c.idx * 0.13) % 3 < 1.0 and c.idx % 5 == 0
        # Like iRacing, official positions only change when cars cross the line
        for cls in {c.cls_name for c in self.cars}:
            members = sorted((c for c in self.cars if c.cls_name == cls), key=lambda c: -c.lap)
            for i, c in enumerate(members, 1):
                c.cls_pos = i
        overall = sorted(self.cars, key=lambda c: -c.dist)
        leader = overall[0]
        for i, c in enumerate(overall, 1):
            c.pos = i
            c.f2_time = (leader.dist - c.dist) * self.pace[leader.idx]
        for c in self.cars:
            c.lap_completed = c.lap
        me = self.cars[self.player]
        flags = 0x4 | (0x20 if int(t / 20) % 4 == 3 else 0)  # green, blue flag now and then
        return Snapshot(cars=self.cars, player_idx=self.player, ref_lap=self.pace[self.player],
                        session_type="Race", time_remain=max(0, 2700 - t),
                        track="Spa", track_temp="31.4 C",
                        incidents=2 + int(t / 150), inc_limit="17", laps_total=-1,
                        fuel=max(0.0, 95.0 - me.dist * 3.1), flags=flags,
                        session_state=4, session_time=t)


# --------------------------------------------------------------------------
# Calculations
# --------------------------------------------------------------------------
@dataclass
class RelRow:
    car: Car
    gap: float          # seconds, + = ahead of player on track
    lap_diff: int       # + = car is laps ahead of player in the race


def compute_relative(s: Snapshot, n_ahead: int, n_behind: int) -> list[RelRow]:
    me = s.player()
    if not me or not me.in_world:
        return []
    ref = s.ref_lap or 90.0
    rows = []
    for c in s.cars:
        if not c.in_world:
            continue
        d = c.pct - me.pct
        if d > 0.5:
            d -= 1
        elif d < -0.5:
            d += 1
        if c.est_time > 0 and me.est_time > 0:
            gap = c.est_time - me.est_time
            if gap > ref / 2:
                gap -= ref
            elif gap < -ref / 2:
                gap += ref
            if (gap > 0) != (d > 0) and abs(d) > 0.02:  # est time disagrees; trust distance
                gap = d * ref
        else:
            gap = d * ref
        lap_diff = round(c.dist - me.dist - d) if s.is_race else 0
        rows.append(RelRow(c, 0.0 if c.is_player else gap, lap_diff))
    ahead = sorted((r for r in rows if r.gap > 0 and not r.car.is_player), key=lambda r: r.gap)[:n_ahead]
    behind = sorted((r for r in rows if r.gap <= 0 and not r.car.is_player), key=lambda r: -r.gap)[:n_behind]
    mine = next(r for r in rows if r.car.is_player)
    return list(reversed(ahead)) + [mine] + behind


@dataclass
class StandRow:
    car: Car
    cls_pos: int
    gap: str
    interval: str
    is_class_header: bool = False
    cls_count: int = 0


def _fmt_gap(seconds: float, laps: int) -> str:
    if laps >= 1:
        return f"+{laps}L"
    return f"+{seconds:.1f}" if seconds >= 0.05 else "-"


def compute_standings(s: Snapshot, cfg: dict) -> list[StandRow]:
    classes: dict[str, list[Car]] = {}
    for c in s.cars:
        classes.setdefault(c.cls_name, []).append(c)
    # fastest class first
    order = sorted(classes, key=lambda k: min((c.cls_est_lap or 999) for c in classes[k]))
    out: list[StandRow] = []
    for cls in order:
        cars = classes[cls]
        if s.is_race:
            cars.sort(key=lambda c: (c.cls_pos if c.cls_pos > 0 else 999, -c.dist, c.idx))
        else:
            cars.sort(key=lambda c: c.best_lap if c.best_lap > 0 else 9999)
        out.append(StandRow(cars[0], 0, "", "", True, len(cars)))
        leader = cars[0]
        rows = []
        for i, c in enumerate(cars):
            ahead = cars[i - 1] if i else None
            if s.is_race:
                gap = _race_gap(s, c, leader) if i else "Leader"
                interval = _race_gap(s, c, ahead) if ahead else ""
            else:
                if c.best_lap > 0 and leader.best_lap > 0 and i:
                    gap = f"+{c.best_lap - leader.best_lap:.3f}"
                    interval = f"+{c.best_lap - ahead.best_lap:.3f}" if ahead.best_lap > 0 else ""
                else:
                    gap, interval = ("" if i else "Fastest"), ""
            rows.append(StandRow(c, i + 1, gap, interval))
        out.extend(_trim_class(rows, cfg))
    return out


def _race_gap(s: Snapshot, behind: Car, ahead: Car) -> str:
    laps = int(ahead.dist - behind.dist)
    if laps >= 1:
        return f"+{laps}L"
    secs = s.gap_fn(behind, ahead) if s.gap_fn else None
    if secs is None:  # no shared checkpoint yet (e.g. first moments): estimate from distance
        secs = max(0.0, (ahead.dist - behind.dist) * (s.ref_lap or 90))
    return _fmt_gap(secs, 0)


def _trim_class(rows: list[StandRow], cfg: dict) -> list[StandRow]:
    if len(rows) <= cfg["max_rows_per_class"]:
        return rows
    keep = set(range(cfg["top_per_class"]))
    me = next((i for i, r in enumerate(rows) if r.car.is_player), None)
    if me is not None:
        a = cfg["around_player"]
        keep |= set(range(max(0, me - a), min(len(rows), me + a + 1)))
    else:
        keep |= set(range(cfg["max_rows_per_class"]))
    return [rows[i] for i in sorted(keep) if i < len(rows)]


class RaceTracker:
    """Live race order + gaps.

    iRacing's CarIdxPosition / CarIdxClassPosition / CarIdxF2Time only update when a
    car crosses the start/finish line (and are 0 on the opening lap), so ordering by
    them lags reality. Instead we order by distance travelled (lap + lap %), and time
    each car through CHECKPOINTS points per lap, so a gap is the difference in when
    two cars passed the same point - the way timing screens do it.
    """
    CHECKPOINTS = 100
    KEEP = 300  # checkpoints of history per car (~3 laps)

    def __init__(self):
        self.reset(None)

    def reset(self, session):
        self.session = session
        self.last: dict[int, tuple[float, float]] = {}    # idx -> (dist, time)
        self.times: dict[int, dict[int, float]] = {}      # idx -> {checkpoint: time}
        self.dist: dict[int, float] = {}                  # last valid distance per car

    def update(self, s: Snapshot):
        key = s.session_key or (s.session_num,)
        if key != self.session:
            self.reset(key)
        if not s.is_race:
            return
        now = s.session_time
        for c in s.cars:
            if c.pct < 0 or c.lap < 0:      # off-world / towing: hold last known distance
                continue
            d = c.lap + c.pct
            prev = self.last.get(c.idx)
            if prev and d >= prev[0] and d - prev[0] < 0.5 and now > prev[1]:
                d0, t0 = prev
                times = self.times.setdefault(c.idx, {})
                for cp in range(int(d0 * self.CHECKPOINTS) + 1, int(d * self.CHECKPOINTS) + 1):
                    frac = (cp / self.CHECKPOINTS - d0) / (d - d0) if d > d0 else 1.0
                    times[cp] = t0 + frac * (now - t0)          # interpolate crossing time
                if len(times) > self.KEEP:
                    for k in sorted(times)[:len(times) - self.KEEP]:
                        del times[k]
            self.last[c.idx] = (d, now)
            self.dist[c.idx] = d

        # Live positions while racing; before the start and after the chequered
        # flag the official order (grid / finishing order) is the right one.
        if s.session_state == 4:
            live = [c for c in s.cars if c.idx in self.dist]
            live.sort(key=lambda c: -self.dist[c.idx])
            for i, c in enumerate(live, 1):
                c.pos = i
            for cls in {c.cls_name for c in live}:
                for i, c in enumerate((x for x in live if x.cls_name == cls), 1):
                    c.cls_pos = i
        s.gap_fn = self.gap

    def gap(self, behind: Car, ahead: Car) -> float | None:
        tb, ta = self.times.get(behind.idx), self.times.get(ahead.idx)
        if not tb or not ta:
            return None
        cp = max(tb)
        if cp not in ta:
            return None
        return max(0.0, tb[cp] - ta[cp])

    def live_dist(self, c: Car) -> float:
        return self.dist.get(c.idx, c.dist)


class FuelTracker:
    """Learns average fuel used per lap from the player's last few green laps."""

    def __init__(self, keep: int = 5):
        self.keep = keep
        self.samples: list[float] = []
        self._last_lap = None
        self._last_fuel = None
        self._session = None

    def update(self, s: Snapshot, me: Car):
        key = s.session_key or (s.session_num,)
        if key != self._session:
            self.samples, self._last_lap, self._last_fuel, self._session = [], None, None, key
        if s.fuel < 0 or me.lap_completed < 0:
            return
        if self._last_lap is not None and me.lap_completed == self._last_lap + 1 and self._last_fuel is not None:
            used = self._last_fuel - s.fuel
            if 0 < used < 50 and not me.on_pit:  # ignore refuels / pit laps
                self.samples = (self.samples + [used])[-self.keep:]
        if me.lap_completed != self._last_lap:
            self._last_lap, self._last_fuel = me.lap_completed, s.fuel

    @property
    def per_lap(self) -> float:
        return sum(self.samples) / len(self.samples) if self.samples else 0.0


def estimate_irating_change(s: Snapshot, me: Car) -> int | None:
    """Projected iRating change if the race finished in the current class positions.
    Uses the community-derived iRacing formula, so treat it as an estimate."""
    field = [c for c in s.cars if c.cls_name == me.cls_name and c.irating > 0 and c.cls_pos > 0]
    if not s.is_race or len(field) < 2 or me not in field or me.cls_pos <= 0:
        return None
    br1 = 1600 / math.log(2)

    def chance(a, b):
        ea, eb = math.exp(-a / br1), math.exp(-b / br1)
        return ((1 - ea) * eb) / ((1 - eb) * ea + (1 - ea) * eb)

    n = len(field)
    expected = sum(chance(c.irating, me.irating) for c in field) - 0.5
    fudge = ((n / 2) - me.cls_pos) / 100
    return round((n - me.cls_pos - expected - fudge) * 200 / n)


def player_bar(s: Snapshot, fuel_per_lap: float) -> list[tuple[str, str, QColor | None]]:
    me = s.player()
    if not me:
        return []
    cls_count = sum(1 for c in s.cars if c.cls_name == me.cls_name)
    pos = me.cls_pos or me.pos
    done = me.lap_completed if me.lap_completed >= 0 else max(0, me.lap - 1)
    lap_now = done + 1
    lap_txt = f"{lap_now} / {s.laps_total}" if s.laps_total > 0 else str(lap_now)

    # remaining
    clock = fmt_clock(s.time_remain)
    if s.laps_total > 0:
        left = f"{max(0, s.laps_total - done)} laps"
    elif clock:
        est = math.ceil(s.time_remain / s.ref_lap) if s.ref_lap and s.time_remain > 0 else 0
        left = f"{clock}  ~{est} laps" if est else clock
    else:
        left = "-"

    # incidents
    inc_col = None
    try:
        lim = int(s.inc_limit)
        inc_txt = f"{s.incidents}x / {lim}x"
        if s.incidents >= lim - 4:
            inc_col = QColor(255, 90, 80)
        elif s.incidents >= lim / 2:
            inc_col = PIT
    except ValueError:
        inc_txt = f"{s.incidents}x" if s.incidents >= 0 else "-"

    # fuel
    if s.fuel >= 0:
        fuel_txt = f"{s.fuel:.1f} L"
        fuel_col = None
        if fuel_per_lap > 0:
            laps_fuel = s.fuel / fuel_per_lap
            fuel_txt += f" · {laps_fuel:.1f} laps"
            if laps_fuel < 2:
                fuel_col = QColor(255, 90, 80)
            elif laps_fuel < 4:
                fuel_col = PIT
    else:
        fuel_txt, fuel_col = "-", None

    ir = estimate_irating_change(s, me)
    ir_txt = "-" if ir is None else f"{ir:+d}"
    ir_col = None if ir is None else (QColor(90, 220, 120) if ir >= 0 else QColor(255, 90, 80))

    return [
        ("Pos", f"P{pos} / {cls_count}" if pos else "-", None),
        ("Lap", lap_txt, None),
        ("Left", left, None),
        ("Incidents", inc_txt, inc_col),
        ("Fuel", fuel_txt, fuel_col),
        ("Last", fmt_lap(me.last_lap), None),
        ("Best", fmt_lap(me.best_lap), None),
        ("iR est", ir_txt, ir_col),
    ]


FLAG_STYLES = [  # (bitmask, label, colour) in priority order
    (0x1, "CHEQUERED", QColor(230, 230, 230)),
    (0x10, "RED FLAG", QColor(220, 40, 40)),
    (0x10000, "BLACK FLAG", QColor(10, 10, 10)),
    (0x100000, "MEATBALL", QColor(255, 120, 0)),
    (0x8 | 0x100 | 0x4000 | 0x8000, "YELLOW", QColor(240, 200, 0)),
    (0x20, "BLUE FLAG", QColor(40, 110, 240)),
    (0x2, "WHITE FLAG", QColor(240, 240, 240)),
]


def flag_state(flags: int) -> tuple[str, QColor] | None:
    for mask, label, col in FLAG_STYLES:
        if flags & mask:
            return label, col
    return None


def fmt_lap(t: float) -> str:
    if t is None or t <= 0:
        return "--:--.---"
    m, s = divmod(t, 60)
    return f"{int(m)}:{s:06.3f}"


def fmt_ir(ir: int) -> str:
    return f"{ir / 1000:.1f}k" if ir else ""


def fmt_clock(t: float) -> str:
    if t is None or t < 0 or t > 360000:
        return ""
    h, r = divmod(int(t), 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
BG = QColor(12, 14, 18, 215)
ROW_ALT = QColor(255, 255, 255, 10)
PLAYER_BG = QColor(255, 255, 255, 40)
HEADER_BG = QColor(30, 34, 42, 235)
TEXT = QColor(235, 238, 242)
DIM = QColor(150, 156, 166)
PIT = QColor(255, 170, 40)
LAPPING_US = QColor(255, 110, 90)    # car is laps ahead of us (let them by)
LAPPED_BY_US = QColor(90, 170, 255)  # we are laps ahead of them


class Panel(QWidget):
    """Frameless, translucent, always-on-top, draggable panel."""

    def __init__(self, app: "OverlayApp", key: str, title: str, columns: list[tuple[str, int, str]]):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.app, self.key, self.title, self.columns = app, key, title, columns
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle(f"iRacing overlay - {title}")
        self.rows: list = []
        self.subtitle = ""
        self.extra_rows = 0
        self.title_tint: QColor | None = None
        self._drag: QPoint | None = None
        self.apply_font()
        c = app.cfg[key]
        self.move(c["x"], c["y"])

    def apply_font(self):
        self.font_ = QFont("Segoe UI", self.app.cfg["font_size"])
        self.font_b = QFont(self.font_)
        self.font_b.setBold(True)
        self.font_s = QFont(self.font_)
        self.font_s.setPointSizeF(self.font_.pointSizeF() * 0.8)
        fm = QFontMetrics(self.font_)
        self.row_h = int(fm.height() * 1.45)
        self.ch = fm.horizontalAdvance("0")
        self.width_ = sum(w for _, w, _ in self.columns) * self.ch + 16
        self.setWindowOpacity(self.app.cfg["opacity"])

    # -- drag / context menu ------------------------------------------------
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and not self.app.cfg["locked"]:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        if self._drag is not None:
            self._drag = None
            self.app.cfg[self.key]["x"], self.app.cfg[self.key]["y"] = self.x(), self.y()
            self.app.save_config()

    def contextMenuEvent(self, e):
        self.app.show_menu(e.globalPos())

    # -- painting -------------------------------------------------------------
    def set_rows(self, rows, subtitle=""):
        self.rows, self.subtitle = rows, subtitle
        h = self.row_h * (len(rows) + 2 + self.extra_rows) + 6 + (4 if self.extra_rows else 0)
        if self.width() != self.width_ or self.height() != h:
            self.setFixedSize(self.width_, h)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(BG)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(self.rect(), 6, 6)
        # title bar
        p.setBrush(self.title_tint or HEADER_BG)
        p.drawRoundedRect(QRect(0, 0, self.width(), self.row_h + 2), 6, 6)
        p.setFont(self.font_b)
        tint_light = self.title_tint is not None and self.title_tint.lightness() > 140
        p.setPen(QColor(0, 0, 0) if tint_light else TEXT)
        p.drawText(QRect(10, 0, self.width() - 20, self.row_h + 2), Qt.AlignVCenter | Qt.AlignLeft, self.title)
        p.setFont(self.font_s)
        p.setPen(QColor(0, 0, 0) if tint_light else (TEXT if self.title_tint else DIM))
        p.drawText(QRect(10, 0, self.width() - 20, self.row_h + 2), Qt.AlignVCenter | Qt.AlignRight, self.subtitle)
        y = self.row_h + 4
        y = self.paint_extra(p, y)
        # column headings
        p.setFont(self.font_s)
        p.setPen(DIM)
        x = 8
        for name, w, align in self.columns:
            p.drawText(QRect(x, y, w * self.ch, self.row_h), Qt.AlignVCenter | _align(align), name)
            x += w * self.ch
        y += self.row_h
        for i, row in enumerate(self.rows):
            self.paint_row(p, row, QRect(0, y, self.width(), self.row_h), i)
            y += self.row_h
        p.end()

    def paint_extra(self, p: QPainter, y: int) -> int:
        return y

    def paint_row(self, p: QPainter, row, rect: QRect, i: int):
        raise NotImplementedError

    def cells(self, p: QPainter, rect: QRect, values: list[tuple[str, QColor | None, QFont | None]]):
        x = 8
        for (name, w, align), (text, color, font) in zip(self.columns, values):
            p.setPen(color or TEXT)
            p.setFont(font or self.font_)
            r = QRect(x, rect.y(), w * self.ch - 4, rect.height())
            p.drawText(r, Qt.AlignVCenter | _align(align),
                       QFontMetrics(p.font()).elidedText(text, Qt.ElideRight, r.width()))
            x += w * self.ch

    def badge(self, p: QPainter, rect: QRect, col_index: int, text: str, bg: str, fg: QColor | None = None):
        x = 8 + sum(w for _, w, _ in self.columns[:col_index]) * self.ch
        w = self.columns[col_index][1] * self.ch - 6
        r = QRect(x, rect.y() + 3, w, rect.height() - 6)
        bgc = QColor(bg)
        p.setPen(Qt.NoPen)
        p.setBrush(bgc)
        p.drawRoundedRect(r, 3, 3)
        lum = 0.299 * bgc.red() + 0.587 * bgc.green() + 0.114 * bgc.blue()
        p.setPen(fg or (QColor(0, 0, 0) if lum > 150 else QColor(255, 255, 255)))
        p.setFont(self.font_s)
        p.drawText(r, Qt.AlignCenter, text)


def _align(a: str):
    return {"l": Qt.AlignLeft, "r": Qt.AlignRight, "c": Qt.AlignHCenter}[a]


class RelativePanel(Panel):
    def __init__(self, app):
        super().__init__(app, "relative", "Relative", [
            ("P", 4, "c"), ("#", 5, "c"), ("Driver", 22, "l"), ("Class", 6, "c"),
            ("Lic", 8, "c"), ("iR", 6, "r"), ("Gap", 8, "r")])

    def paint_row(self, p, row: RelRow, rect, i):
        c = row.car
        if c.is_player:
            p.fillRect(rect, PLAYER_BG)
        elif i % 2:
            p.fillRect(rect, ROW_ALT)
        # class colour stripe
        p.fillRect(QRect(rect.x() + 2, rect.y() + 2, 3, rect.height() - 4), QColor(c.cls_color))
        name_col = TEXT
        if row.lap_diff > 0:
            name_col = LAPPING_US
        elif row.lap_diff < 0:
            name_col = LAPPED_BY_US
        name = c.name + ("  PIT" if c.on_pit else "")
        gap = "" if c.is_player else f"{abs(row.gap):.1f}"
        self.cells(p, rect, [
            (str(c.cls_pos or c.pos or ""), DIM, None),
            ("", None, None),
            (name, PIT if c.on_pit else name_col, self.font_b if c.is_player else None),
            ("", None, None), ("", None, None),
            (fmt_ir(c.irating), DIM, None),
            (gap, name_col, self.font_b),
        ])
        self.badge(p, rect, 1, c.number, "#2a2f38", TEXT)
        self.badge(p, rect, 3, c.cls_name or "-", c.cls_color)
        self.badge(p, rect, 4, c.lic, c.lic_color)


class StandingsPanel(Panel):
    def __init__(self, app):
        super().__init__(app, "standings", "Standings", [
            ("P", 4, "c"), ("#", 5, "c"), ("Driver", 22, "l"), ("Lic", 8, "c"),
            ("iR", 6, "r"), ("Gap", 8, "r"), ("Int", 7, "r"),
            ("Last", 10, "r"), ("Best", 10, "r")])
        self.bar: list = []
        self.extra_rows = 2

    def set_bar(self, bar):
        self.bar = bar
        self.extra_rows = 2 if bar else 0

    def paint_extra(self, p, y):
        if not self.bar:
            return y
        per_row = 4
        cell_w = (self.width() - 16) / per_row
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 18))
        p.drawRoundedRect(QRect(6, y, self.width() - 12, self.row_h * 2), 4, 4)
        for i, (label, value, col) in enumerate(self.bar):
            r, c = divmod(i, per_row)
            cell = QRect(int(8 + c * cell_w + 4), y + r * self.row_h, int(cell_w - 10), self.row_h)
            p.setFont(self.font_s)
            p.setPen(DIM)
            p.drawText(cell, Qt.AlignVCenter | Qt.AlignLeft, label)
            p.setFont(self.font_b)
            p.setPen(col or TEXT)
            p.drawText(cell, Qt.AlignVCenter | Qt.AlignRight, value)
        return y + self.row_h * 2 + 4

    def paint_row(self, p, row: StandRow, rect, i):
        c = row.car
        if row.is_class_header:
            p.fillRect(rect, QColor(c.cls_color).darker(260))
            p.fillRect(QRect(rect.x(), rect.y(), 4, rect.height()), QColor(c.cls_color))
            p.setPen(QColor(c.cls_color))
            p.setFont(self.font_b)
            p.drawText(rect.adjusted(12, 0, -10, 0), Qt.AlignVCenter | Qt.AlignLeft, c.cls_name or "Class")
            p.setPen(DIM)
            p.setFont(self.font_s)
            p.drawText(rect.adjusted(12, 0, -10, 0), Qt.AlignVCenter | Qt.AlignRight, f"{row.cls_count} cars")
            return
        if c.is_player:
            p.fillRect(rect, PLAYER_BG)
        elif i % 2:
            p.fillRect(rect, ROW_ALT)
        p.fillRect(QRect(rect.x() + 2, rect.y() + 2, 3, rect.height() - 4), QColor(c.cls_color))
        best_overall = min((x.best_lap for x in self.app.snapshot.cars if x.best_lap > 0), default=0) \
            if self.app.snapshot else 0
        best_col = QColor(190, 120, 255) if c.best_lap > 0 and abs(c.best_lap - best_overall) < 1e-4 else None
        self.cells(p, rect, [
            (str(row.cls_pos), TEXT, self.font_b),
            ("", None, None),
            (c.name + ("  PIT" if c.on_pit else ""), PIT if c.on_pit else None,
             self.font_b if c.is_player else None),
            ("", None, None),
            (fmt_ir(c.irating), DIM, None),
            (row.gap, DIM, None), (row.interval, None, None),
            (fmt_lap(c.last_lap), None, None), (fmt_lap(c.best_lap), best_col, None),
        ])
        self.badge(p, rect, 1, c.number, "#2a2f38", TEXT)
        self.badge(p, rect, 3, c.lic, c.lic_color)


class OverlayApp:
    def __init__(self, demo: bool):
        self.cfg = self.load_config()
        self.source = DemoSource() if demo else IRacingSource()
        self.snapshot: Snapshot | None = None
        self.fuel = FuelTracker()
        self.race = RaceTracker()
        self._last_err = 0.0
        self._last_heartbeat = 0.0
        self.relative = RelativePanel(self)
        self.standings = StandingsPanel(self)
        self.timer = QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(100)  # 10 Hz
        self.tick()
        for panel in (self.relative, self.standings):
            if self.cfg[panel.key]["visible"]:
                panel.show()

    # -- config ---------------------------------------------------------------
    @staticmethod
    def load_config() -> dict:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if CONFIG_PATH.exists():
            try:
                saved = json.loads(CONFIG_PATH.read_text())
                for k, v in saved.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
            except (OSError, ValueError):
                pass
        return cfg

    def save_config(self):
        try:
            CONFIG_PATH.write_text(json.dumps(self.cfg, indent=2))
        except OSError:
            pass

    # -- loop -----------------------------------------------------------------
    def tick(self):
        try:
            self._tick()
        except Exception:  # keep the overlay alive, but record what went wrong
            now = time.monotonic()
            if now - self._last_err > 10:
                self._last_err = now
                log.exception("update failed")

    def _tick(self):
        self.snapshot = self.source.poll()
        s = self.snapshot
        now = time.monotonic()
        if s and now - self._last_heartbeat > 30:
            self._last_heartbeat = now
            me = s.player()
            log.info("heartbeat: %s, state %s, %d cars, player P%s lap %s, key %s",
                     s.session_type, s.session_state, len(s.cars),
                     me.cls_pos if me else "?", me.lap if me else "?", s.session_key)
        if s is None:
            self.standings.set_bar([])
            for p in (self.relative, self.standings):
                p.title_tint = None
                p.set_rows([], "waiting for iRacing...")
            return
        self.race.update(s)
        me = s.player()
        if me:
            self.fuel.update(s, me)
        self.standings.set_bar(player_bar(s, self.fuel.per_lap))
        flag = flag_state(s.flags)
        self.standings.title_tint = flag[1] if flag else None
        clock = fmt_clock(s.time_remain)
        sub = s.session_type + (f"  {clock}" if clock else "")
        if flag:
            sub = f"{flag[0]}   " + sub
        rc = self.cfg["relative"]
        self.relative.set_rows(compute_relative(s, rc["ahead"], rc["behind"]),
                               f"{s.track}  {s.track_temp}".strip())
        self.standings.set_rows(compute_standings(s, self.cfg["standings"]), sub)

    # -- menu -----------------------------------------------------------------
    def show_menu(self, pos):
        m = QMenu()
        ver = QAction(f"iRacing Overlay  {VERSION}", m)
        ver.setEnabled(False)
        m.addAction(ver)
        m.addAction("Open log file", lambda: os.startfile(LOG_PATH) if hasattr(os, "startfile") else None)
        m.addSeparator()
        lock = QAction("Lock positions", m, checkable=True, checked=self.cfg["locked"])
        lock.triggered.connect(lambda v: self._set("locked", v))
        m.addAction(lock)
        for panel in (self.relative, self.standings):
            a = QAction(f"Show {panel.title}", m, checkable=True, checked=panel.isVisible())
            a.triggered.connect(lambda v, p=panel: self._toggle(p, v))
            m.addAction(a)
        om = m.addMenu("Opacity")
        for o in (0.6, 0.75, 0.9, 1.0):
            om.addAction(f"{int(o * 100)}%", lambda o=o: self._set("opacity", o, refont=True))
        fm = m.addMenu("Text size")
        for f in (9, 10, 11, 12, 14, 16):
            fm.addAction(str(f), lambda f=f: self._set("font_size", f, refont=True))
        m.addSeparator()
        m.addAction("Quit", QApplication.quit)
        m.exec(pos)

    def _toggle(self, panel, visible):
        panel.setVisible(visible)
        self.cfg[panel.key]["visible"] = visible
        self.save_config()

    def _set(self, key, value, refont=False):
        self.cfg[key] = value
        if refont:
            for p in (self.relative, self.standings):
                p.apply_font()
            self.tick()
        self.save_config()


def main():
    ap = argparse.ArgumentParser(description="iRacing relative + standings overlay")
    ap.add_argument("--demo", action="store_true", help="run with a simulated field")
    args = ap.parse_args()
    setup_logging()
    log.info("starting iRacing Overlay %s%s", VERSION, " (demo)" if args.demo else "")
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    _ = OverlayApp(args.demo)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
