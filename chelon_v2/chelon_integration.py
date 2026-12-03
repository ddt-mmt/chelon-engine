#!/usr/bin/env python3
"""
Chelon Core Integration & Predictive AIOps Engine (V2 - Hybrid ML + Trend RUL)
- Connects to Zabbix Server (7.0+ JSON-RPC API)
- Resolves real SNMP/agent telemetry across UPS, PAC, Network/Routers, and Servers
- Combines IsolationForest + Robust Z-Score (MAD) + 14-day Trend Slope TTF/RUL + Domain Physics
- Produces explainable Health Score, TTF/RUL, Bottleneck Sensor, Confidence, and Root Causes
"""

import os
import sys
import time
import logging
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timezone
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("chelon_engine")


def _load_env_file(path="/root/.chelon.env"):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except Exception as e:
            logger.warning(f"Could not load env file {path}: {e}")


_load_env_file()

ZABBIX_URL = os.getenv("ZABBIX_URL", "http://10.28.1.110/zabbix/api_jsonrpc.php")
ZABBIX_USER = os.getenv("ZABBIX_USER", "admin")
ZABBIX_PASS = os.getenv("ZABBIX_PASS", "1sampai6")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "8890204725:AAH0LHTJgVuUDvFlfqpxTWAUz4Z8wQObY1M")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "-4994608149")

STOP_WORDS = {
    "di", "ke", "dari", "yang", "yg", "apa", "ada", "dan", "atau", "untuk",
    "status", "cek", "tolong", "bagaimana", "gimana", "kondisi", "apakah",
    "mana", "saja", "dong", "ya", "yaa", "nih", "sih", "pakai", "pada",
    "host", "perangkat", "server", "device", "info", "detail", "prediksi",
}


class ZabbixAPIClient:
    """Thread-safe Zabbix JSON-RPC client with automatic re-authentication."""

    def __init__(self, url=ZABBIX_URL, user=ZABBIX_USER, password=ZABBIX_PASS):
        self.url = url
        self.user = user
        self.password = password
        self.auth_token = None
        self.session = requests.Session()

    def login(self):
        payload = {
            "jsonrpc": "2.0",
            "method": "user.login",
            "params": {"username": self.user, "password": self.password},
            "id": 1,
        }
        try:
            req = self.session.post(self.url, json=payload, timeout=10)
            res = req.json()
            if "result" in res:
                self.auth_token = res["result"]
                return True
            logger.error(f"Zabbix login rejected: {res.get('error')}")
            return False
        except Exception as e:
            logger.error(f"Zabbix connection error: {e}")
            return False

    def request(self, method, params, _retry=True):
        if not self.auth_token:
            if not self.login():
                return None
        payload = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
            "auth": self.auth_token,
            "id": 1,
        }
        try:
            req = self.session.post(self.url, json=payload, timeout=20)
            res = req.json()
            if "error" in res:
                err_msg = str(res["error"]).lower()
                if _retry and ("session" in err_msg or "auth" in err_msg or "re-login" in err_msg):
                    self.auth_token = None
                    if self.login():
                        return self.request(method, params, _retry=False)
                logger.warning(f"Zabbix API error ({method}): {res['error']}")
                return None
            return res.get("result")
        except Exception as e:
            logger.error(f"Zabbix API request error ({method}): {e}")
            return None


def classify_host_category(host_name):
    h_upper = host_name.upper()
    if "UPS" in h_upper:
        return "⚡ UPS & Power Facility"
    if "PAC" in h_upper or h_upper.startswith("ME_AC") or "_AC" in h_upper:
        return "❄️ PAC & Thermal Facility"
    if any(k in h_upper for k in ("RTR", "SW-", "SW_", "ROUTER", "SWITCH", "CCR", "BDCOM", "RUIJIE", "ARUBA", "JUNIPER", "EDGECORE", "HPE")):
        return "🌐 Network & Routers"
    return "🖥️ Servers & Other Infrastructure"


def classify_device_type(host_name):
    h_upper = host_name.upper()
    if "UPS" in h_upper:
        return "UPS"
    if "PAC" in h_upper or h_upper.startswith("ME_AC") or "_AC" in h_upper:
        return "PAC"
    if any(k in h_upper for k in ("RTR", "SW-", "SW_", "ROUTER", "SWITCH", "CCR", "BDCOM", "RUIJIE", "ARUBA", "JUNIPER", "EDGECORE", "HPE")):
        return "NETWORK"
    return "SERVER"


def _to_float(val):
    try:
        if val is None or val == "":
            return None
        return float(val)
    except (ValueError, TypeError):
        return None


def _pick_item(items_by_key, candidates, require_positive_clock=True):
    best = None
    for key in candidates:
        it = items_by_key.get(key)
        if not it:
            continue
        val = _to_float(it.get("lastvalue"))
        if val is None:
            continue
        lastclock = int(it.get("lastclock") or 0)
        if require_positive_clock and lastclock == 0:
            continue
        if lastclock > 0 or best is None:
            best = it
            if lastclock > 0 and val != 0.0:
                return it
    return best


class ChelonPredictiveEngine:
    """
    Hybrid ML + Trend RUL + Physics Predictive Engine for Zabbix Infrastructure.
    Supports UPS, PAC, Network devices (Routers/Switches), and Servers.
    """

    UPS_RULES = {
        "output_load": {"keys": ["output.load[upsHighPrecOutputLoad]", "output.load"], "label": "Output Load (%)", "direction": "up", "warn_high": 75.0, "crit_high": 90.0},
        "battery_temp": {"keys": ["battery.temperature[upsHighPrecBatteryTemperature]", "battery.temp"], "label": "Battery Temp (°C)", "direction": "up", "warn_high": 32.0, "crit_high": 40.0},
        "battery_voltage": {"keys": ["battery.voltage[upsHighPrecBatteryActualVoltage]", "battery.voltage"], "label": "Battery Voltage (V)", "direction": "down", "warn_low": None, "crit_low": None},
        "battery_capacity": {"keys": ["battery.capacity[upsHighPrecBatteryCapacity]", "battery.capacity"], "label": "Battery Capacity (%)", "direction": "down", "warn_low": 80.0, "crit_low": 50.0},
        "runtime_sec": {"keys": ["battery.runtime_remaining[upsAdvBatteryRunTimeRemaining]", "battery.runtime_remaining"], "label": "Runtime Remaining (s)", "direction": "down", "warn_low": 900.0, "crit_low": 300.0},
        "input_voltage": {"keys": ["input.voltage[upsHighPrecInputLineVoltage]"], "label": "Input Voltage (V)", "direction": "up", "warn_high": 250.0, "crit_high": 265.0, "warn_low": 200.0, "crit_low": 185.0},
    }

    PAC_RULES = {
        "return_temp": {"keys": ["return.temp.c"], "label": "Return Temp (°C)", "direction": "up", "warn_high": 27.0, "crit_high": 32.0},
        "supply_temp": {"keys": ["supply.temp.c"], "label": "Supply Temp (°C)", "direction": "up", "warn_high": 20.0, "crit_high": 25.0},
        "humidity": {"keys": ["return.humidity.rh"], "label": "Return Humidity (%RH)", "direction": "band", "warn_high": 68.0, "crit_high": 80.0, "warn_low": 30.0, "crit_low": 20.0, "min_sigma": 3.0},
        "fan_speed": {"keys": ["evaporator.fan.speed"], "label": "Evaporator Fan (%)", "direction": "down", "warn_low": 20.0, "crit_low": 5.0},
    }

    NET_RULES = {
        "icmp_loss": {"keys": ["icmppingloss"], "label": "ICMP Loss (%)", "direction": "up", "warn_high": 2.0, "crit_high": 20.0},
        "icmp_latency_ms": {"keys": ["icmppingsec"], "label": "ICMP Latency (ms)", "direction": "up", "warn_high": 50.0, "crit_high": 200.0, "scale": 1000.0},
        "cpu_load": {"keys": ["mikrotik.cpu.load"], "label": "CPU Load (%)", "direction": "up", "warn_high": 75.0, "crit_high": 90.0},
        "cpu_temp": {"keys": ["sensor.temp.value[mtxrHlProcessorTemperature.0]"], "label": "CPU Temp (°C)", "direction": "up", "warn_high": 65.0, "crit_high": 75.0},
    }

    def __init__(self, zabbix_client, trend_days=14, history_hours=24):
        self.zapi = zabbix_client
        self.trend_days = trend_days
        self.history_hours = history_hours

    def _fetch_host_items(self, hostid):
        items = self.zapi.request("item.get", {
            "hostids": hostid,
            "output": ["itemid", "name", "key_", "value_type", "lastvalue", "lastclock", "units", "status"],
            "filter": {"status": 0},
        })
        return items or []

    def _resolve_sensors(self, dev_type, items):
        items_by_key = {it["key_"]: it for it in items if "key_" in it}
        rules = self.UPS_RULES if dev_type == "UPS" else (self.PAC_RULES if dev_type == "PAC" else self.NET_RULES)

        resolved = {}
        for metric_name, cfg in rules.items():
            it = _pick_item(items_by_key, cfg["keys"])
            if not it and dev_type == "NETWORK":
                if metric_name == "cpu_load":
                    cpu_items = [x for x in items if "cpu.util" in x["key_"].lower() or "cpu.load" in x["key_"].lower()]
                    it = cpu_items[0] if cpu_items else None
                elif metric_name == "cpu_temp":
                    tmp_items = [x for x in items if "temp" in x["key_"].lower() and _to_float(x.get("lastvalue")) is not None]
                    it = tmp_items[0] if tmp_items else None
            if it:
                resolved[metric_name] = (it, dict(cfg))

        if dev_type == "UPS" and "battery_voltage" in resolved:
            v_now = _to_float(resolved["battery_voltage"][0].get("lastvalue")) or 0.0
            cfg = resolved["battery_voltage"][1]
            if v_now > 150.0:
                cfg["warn_low"] = 205.0
                cfg["crit_low"] = 192.0
            elif v_now > 80.0:
                cfg["warn_low"] = 96.0
                cfg["crit_low"] = 88.0
            elif v_now > 0.0:
                cfg["warn_low"] = 47.0
                cfg["crit_low"] = 44.0

        extras = {}
        if dev_type == "UPS":
            for name, k in [
                ("replace_indicator", "battery.replace_indicator[upsAdvBatteryReplaceIndicator]"),
                ("bad_packs", "battery.external_packs_bad[upsAdvBatteryNumOfBadBattPacks.0]"),
                ("battery_status", "battery.status[upsBasicBatteryStatus]"),
            ]:
                if k in items_by_key:
                    extras[name] = _to_float(items_by_key[k].get("lastvalue"))
        elif dev_type == "PAC":
            for name, k in [
                ("compressor_status", "compressor.1.status"),
                ("fan_status", "fan.status"),
                ("filter_maint", "pac.maintenance.filter.status"),
            ]:
                if k in items_by_key:
                    extras[name] = _to_float(items_by_key[k].get("lastvalue"))
        if "icmpping" in items_by_key:
            extras["icmpping"] = _to_float(items_by_key["icmpping"].get("lastvalue"))

        return resolved, extras

    def _fetch_series(self, item, scale=1.0):
        now_ts = int(time.time())
        itemid = item["itemid"]
        vtype = int(item.get("value_type", 0))

        trend_rows = self.zapi.request("trend.get", {
            "itemids": [itemid],
            "time_from": now_ts - self.trend_days * 86400,
            "time_till": now_ts,
            "output": ["clock", "value_avg", "value_max"],
        }) or []

        trend_series = pd.Series(dtype=float)
        if trend_rows:
            df_t = pd.DataFrame(trend_rows)
            if not df_t.empty and "value_avg" in df_t.columns:
                df_t["clock"] = pd.to_datetime(df_t["clock"].astype(int), unit="s", utc=True)
                df_t["val"] = pd.to_numeric(df_t["value_avg"], errors="coerce") * scale
                df_t = df_t.dropna(subset=["clock", "val"]).sort_values("clock")
                trend_series = df_t.set_index("clock")["val"]

        hist_rows = self.zapi.request("history.get", {
            "itemids": [itemid],
            "history": vtype,
            "time_from": now_ts - self.history_hours * 3600,
            "time_till": now_ts,
            "output": ["clock", "value"],
            "sortfield": "clock",
            "sortorder": "ASC",
            "limit": 1500,
        }) or []

        hist_series = pd.Series(dtype=float)
        if hist_rows:
            df_h = pd.DataFrame(hist_rows)
            if not df_h.empty and "value" in df_h.columns:
                df_h["clock"] = pd.to_datetime(df_h["clock"].astype(int), unit="s", utc=True)
                df_h["val"] = pd.to_numeric(df_h["value"], errors="coerce") * scale
                df_h = df_h.dropna(subset=["clock", "val"]).sort_values("clock")
                hist_series = df_h.set_index("clock")["val"]

        return trend_series, hist_series

    def _analyze_ml_and_trends(self, resolved, fetch_history=True):
        snapshot = {}
        trend_dict = {}
        hist_dict = {}
        latest_clocks = []
        now_ts = int(time.time())

        for m_name, (it, cfg) in resolved.items():
            scale = cfg.get("scale", 1.0)
            val = _to_float(it.get("lastvalue"))
            if val is not None:
                val = round(val * scale, 3)
            snapshot[m_name] = val
            lc = int(it.get("lastclock") or 0)
            if lc > 0:
                latest_clocks.append(now_ts - lc)

            if fetch_history and int(it.get("value_type", 0)) in (0, 3):
                tr_s, hi_s = self._fetch_series(it, scale=scale)
                if len(tr_s) >= 4:
                    trend_dict[m_name] = tr_s
                if len(hi_s) >= 6:
                    hist_dict[m_name] = hi_s

        if not snapshot or all(v is None for v in snapshot.values()):
            quality = "NO_TELEMETRY"
        elif latest_clocks and min(latest_clocks) > 1800:
            quality = "STALE_DATA"
        elif fetch_history and not hist_dict and not trend_dict:
            quality = "DEGRADED_DATA"
        else:
            quality = "NORMAL"

        per_sensor_z = {}
        per_sensor_slope = {}
        ttf_candidates = []

        for m_name, (_, cfg) in resolved.items():
            s = hist_dict.get(m_name)
            t_s = trend_dict.get(m_name)
            cur = snapshot.get(m_name)
            if cur is None:
                continue

            min_sigma = cfg.get("min_sigma", 60.0 if m_name == "runtime_sec" else 2.0)
            ref = s if (s is not None and len(s) >= 8) else t_s
            if ref is not None and len(ref) >= 8:
                med = float(ref.median())
                mad = float(np.median(np.abs(ref.to_numpy() - med)))
                scale_mad = max(min_sigma, 1.4826 * mad)
                z = abs(cur - med) / scale_mad
                per_sensor_z[m_name] = round(float(z), 2)

            slope_series = t_s if (t_s is not None and len(t_s) >= 12) else s
            slope = 0.0
            r2 = 0.0
            span_h = 0.0
            if slope_series is not None and len(slope_series) >= 12:
                times_h = (slope_series.index - slope_series.index[0]).total_seconds().to_numpy() / 3600.0
                span_h = float(times_h[-1]) if len(times_h) else 0.0
                if len(np.unique(times_h)) >= 2 and span_h >= 12.0:
                    y_vals = slope_series.rolling(window=min(6, len(slope_series)), min_periods=1).mean().to_numpy()
                    coef = np.polyfit(times_h, y_vals, 1)
                    slope = float(coef[0])
                    y_pred = np.polyval(coef, times_h)
                    ss_tot = float(np.sum((y_vals - np.mean(y_vals)) ** 2))
                    ss_res = float(np.sum((y_vals - y_pred) ** 2))
                    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-9 else 0.0
            per_sensor_slope[m_name] = round(slope, 5)

            crit_high = cfg.get("crit_high")
            crit_low = cfg.get("crit_low")
            direction = cfg.get("direction", "up")
            trend_reliable = (r2 >= 0.30 and span_h >= 12.0)

            if crit_high is not None:
                if cur >= crit_high:
                    ttf_candidates.append((0.0, cfg["label"], "breached high"))
                elif trend_reliable and slope > 1e-4 and direction == "up":
                    raw_ttf = (crit_high - cur) / slope
                    ttf_candidates.append((max(0.0, min(8760.0, raw_ttf)), cfg["label"], f"+{slope:.3f}/h"))
            if crit_low is not None:
                if cur <= crit_low:
                    ttf_candidates.append((0.0, cfg["label"], "breached low"))
                elif trend_reliable and slope < -1e-4 and direction == "down":
                    raw_ttf = (cur - crit_low) / abs(slope)
                    ttf_candidates.append((max(0.0, min(8760.0, raw_ttf)), cfg["label"], f"{slope:.3f}/h"))

        ml_anomaly = False
        ml_score = 0.0
        aligned_source = hist_dict if len(hist_dict) >= 2 else trend_dict
        if aligned_source:
            try:
                freq = "15min" if aligned_source is hist_dict else "1h"
                resampled = [ser.resample(freq).mean() for ser in aligned_source.values()]
                df_al = pd.concat(resampled, axis=1).ffill(limit=2).dropna()
                if len(df_al) >= 15:
                    X = df_al.to_numpy(dtype=float)
                    if np.isfinite(X).all():
                        scaler = StandardScaler()
                        X_scaled = scaler.fit_transform(X)
                        iso = IsolationForest(contamination=0.05, random_state=42)
                        iso.fit(X_scaled)
                        pred = int(iso.predict(X_scaled[-1:].copy())[0])
                        ml_score = float(iso.decision_function(X_scaled[-1:].copy())[0])
                        ml_anomaly = (pred == -1)
            except Exception as e:
                logger.debug(f"IsolationForest skipped: {e}")

        if ttf_candidates:
            min_ttf, bottleneck_label, bottleneck_rate = min(ttf_candidates, key=lambda x: x[0])
        else:
            min_ttf, bottleneck_label, bottleneck_rate = 8760.0, None, None

        total_points = sum(len(v) for v in hist_dict.values()) + sum(len(v) for v in trend_dict.values())
        confidence = "HIGH" if total_points >= 120 else ("MEDIUM" if total_points >= 20 else "LOW")

        return {
            "snapshot": snapshot,
            "quality": quality,
            "confidence": confidence,
            "per_sensor_z": per_sensor_z,
            "per_sensor_slope": per_sensor_slope,
            "ml_anomaly": ml_anomaly,
            "ml_score": round(ml_score, 4),
            "ttf_hours": round(min_ttf, 1),
            "bottleneck": f"{bottleneck_label} ({bottleneck_rate})" if bottleneck_label else None,
        }

    def analyze_host(self, host, fetch_history=True):
        hostname = host["host"]
        hostid = host["hostid"]
        dev_type = classify_device_type(hostname)
        category = classify_host_category(hostname)
        triggers = host.get("triggers", [])
        active_problems = [t for t in triggers if str(t.get("value")) == "1"]

        items = self._fetch_host_items(hostid) if hostid else []
        resolved, extras = self._resolve_sensors(dev_type, items)
        ml_res = self._analyze_ml_and_trends(resolved, fetch_history=fetch_history)

        snap = ml_res["snapshot"]
        score = 100.0
        reasons = []

        if extras.get("icmpping") == 0.0:
            score -= 60.0
            reasons.append("ICMP Ping DOWN (unreachable)")

        for m_name, (_, cfg) in resolved.items():
            val = snap.get(m_name)
            if val is None:
                continue
            label = cfg["label"]
            ch, wh = cfg.get("crit_high"), cfg.get("warn_high")
            cl, wl = cfg.get("crit_low"), cfg.get("warn_low")
            if ch is not None and val >= ch:
                score -= 30.0
                reasons.append(f"{label} CRITICAL ({val})")
            elif wh is not None and val >= wh:
                score -= 12.0
                reasons.append(f"{label} tinggi ({val})")
            if cl is not None and val <= cl:
                score -= 30.0
                reasons.append(f"{label} CRITICAL rendah ({val})")
            elif wl is not None and val <= wl:
                score -= 12.0
                reasons.append(f"{label} rendah ({val})")

        if dev_type == "UPS":
            if extras.get("replace_indicator") == 2.0:
                score -= 35.0
                reasons.append("Indikator baterai UPS minta ganti (Replace=2)")
            if (extras.get("bad_packs") or 0.0) > 0:
                score -= 25.0
                reasons.append(f"Terdapat {int(extras['bad_packs'])} bad battery pack")

        if dev_type == "PAC":
            rt, st = snap.get("return_temp"), snap.get("supply_temp")
            if rt is not None and st is not None:
                delta_t = round(rt - st, 2)
                snap["delta_t"] = delta_t
                if delta_t < 1.5 and rt > 24.5:
                    score -= 18.0
                    reasons.append(f"Efisiensi pendinginan rendah (ΔT={delta_t}°C)")

        max_prio = max([int(t.get("priority", 0)) for t in active_problems], default=0)
        if active_problems:
            trig_penalty = min(45.0, len(active_problems) * 8.0 + (12.0 if max_prio >= 4 else 0.0))
            score -= trig_penalty
            reasons.append(f"{len(active_problems)} trigger aktif (max prio {max_prio})")

        high_z = [(k, z) for k, z in ml_res["per_sensor_z"].items() if z >= 3.5]
        if ml_res["ml_anomaly"]:
            score -= 12.0
            reasons.append(f"Anomali multivariat IsolationForest (score={ml_res['ml_score']})")
        if high_z:
            top_k, top_z = max(high_z, key=lambda x: x[1])
            score -= 8.0
            reasons.append(f"Lonjakan {top_k} (Z={top_z})")

        ttf = ml_res["ttf_hours"]
        if ttf <= 24.0:
            score -= 20.0
            reasons.append(f"Prediksi batas kritis dalam {ttf} jam ({ml_res['bottleneck']})")
        elif ttf <= 168.0:
            score -= 10.0
            reasons.append(f"Tren menuju kritis dalam {ttf} jam ({ml_res['bottleneck']})")

        health_score = round(max(0.0, min(100.0, score)), 1)

        if extras.get("icmpping") == 0.0 or max_prio >= 4 or ttf <= 24.0 or health_score < 45.0:
            action = "REPLACE / CRITICAL" if dev_type in ("UPS", "PAC") else "CRITICAL"
        elif active_problems or ml_res["ml_anomaly"] or ttf <= 720.0 or health_score < 75.0:
            action = "MAINTENANCE"
        else:
            action = "NORMAL"

        return {
            "hostid": str(hostid),
            "host": hostname,
            "name": host.get("name", hostname),
            "type": dev_type,
            "category": category,
            "active_problems": len(active_problems),
            "problem_list": [t.get("description", "") for t in active_problems[:5]],
            "health_score": health_score,
            "ttf_hours": ttf,
            "bottleneck": ml_res["bottleneck"],
            "action": action,
            "confidence": ml_res["confidence"],
            "quality": ml_res["quality"],
            "ml_anomaly": ml_res["ml_anomaly"],
            "metrics": snap,
            "reasons": reasons if reasons else ["Semua metrik & tren stabil"],
        }

    def analyze_equipment(self, host):
        return self.analyze_host(host, fetch_history=False)


class ChelonGroupedAnalyzer(ChelonPredictiveEngine):
    """Grouped infrastructure analyzer & reporter."""

    def fetch_hosts(self):
        hosts = self.zapi.request("host.get", {
            "output": ["hostid", "host", "name", "status"],
            "filter": {"status": 0},
            "selectTriggers": ["triggerid", "description", "priority", "value"],
        })
        return hosts or []



CHELON_ZABBIX_ITEMS = [
    ("chelon.health.score", "Chelon Health Score (%)", 0, "%"),
    ("chelon.ttf.hours", "Chelon Time-to-Failure (Hours)", 0, "h"),
    ("chelon.action.status", "Chelon Policy Action Status", 3, ""),
    ("chelon.ml.anomaly", "Chelon ML Anomaly Flag", 3, ""),
    ("chelon.root.cause", "Chelon Root Cause Summary", 4, ""),
]


def _action_to_int(action_str):
    a = (action_str or "").upper()
    if "CRITICAL" in a or "REPLACE" in a:
        return 2
    if "MAINTENANCE" in a:
        return 1
    return 0


def _format_root_cause_summary(r):
    """Format Chelon root cause into a concise concluding sentence (max 250 chars)."""
    action_code = _action_to_int(r.get("action"))
    is_anomaly = bool(r.get("ml_anomaly"))
    reasons = [str(x).strip() for x in r.get("reasons", []) if str(x).strip()]

    if action_code == 2:
        prefix = "Kritis"
        fallback = "Segera lakukan pengecekan perangkat."
    elif action_code == 1:
        prefix = "Perlu Perhatian"
        fallback = "Jadwalkan maintenance perangkat."
    elif is_anomaly:
        prefix = "Anomali Terdeteksi"
        fallback = "Perilaku metrik tidak biasa."
    else:
        prefix = "Normal"
        fallback = "Kondisi perangkat stabil, tidak ada kendala."

    detail = "; ".join(reasons) if reasons else fallback
    return f"{prefix} — {detail}"[:250]


def push_predictions_to_zabbix(zapi, results):
    """
    Ensure Chelon Zabbix Trapper items exist on each host and push predictions via Zabbix 7.0 history.push.
    Returns (pushed_count, created_count, pending_cache_count).
    """
    hostids = [str(r["hostid"]) for r in results if r.get("hostid")]
    if not hostids:
        return 0, 0, 0

    existing = zapi.request("item.get", {
        "hostids": hostids,
        "filter": {"key_": [k for k, _, _, _ in CHELON_ZABBIX_ITEMS]},
        "output": ["itemid", "hostid", "key_"],
    }) or []

    item_map = {(str(it["hostid"]), it["key_"]): str(it["itemid"]) for it in existing}
    created_count = 0

    for r in results:
        hid = str(r.get("hostid", ""))
        if not hid:
            continue
        for key, name, vtype, units in CHELON_ZABBIX_ITEMS:
            if (hid, key) not in item_map:
                params = {
                    "name": name,
                    "key_": key,
                    "hostid": hid,
                    "type": 2,
                    "value_type": vtype,
                    "history": "90d",
                }
                if vtype in (0, 3):
                    params["trends"] = "365d"
                if units:
                    params["units"] = units
                cr = zapi.request("item.create", params)
                if cr and cr.get("itemids"):
                    item_map[(hid, key)] = str(cr["itemids"][0])
                    created_count += 1

    now_ts = int(time.time())
    payload = []
    for r in results:
        hid = str(r.get("hostid", ""))
        if not hid:
            continue
        vals = {
            "chelon.health.score": str(r["health_score"]),
            "chelon.ttf.hours": str(r["ttf_hours"]),
            "chelon.action.status": str(_action_to_int(r["action"])),
            "chelon.ml.anomaly": "1" if r.get("ml_anomaly") else "0",
            "chelon.root.cause": _format_root_cause_summary(r),
        }
        for key, val in vals.items():
            iid = item_map.get((hid, key))
            if iid:
                payload.append({"itemid": iid, "clock": now_ts, "value": val})

    pushed = 0
    pending = 0
    for i in range(0, len(payload), 100):
        chunk = payload[i:i + 100]
        res = zapi.request("history.push", chunk)
        if res and isinstance(res, dict):
            for entry in res.get("data", []):
                if "itemid" in entry:
                    pushed += 1
                else:
                    pending += 1

    return pushed, created_count, pending


class TelegramNotifier:
    def __init__(self, token=TELEGRAM_TOKEN, chat_id=TELEGRAM_CHAT_ID):
        self.api_url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id

    def send_message(self, text):
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}
        try:
            res = requests.post(self.api_url, json=payload, timeout=15)
            data = res.json()
            return data.get("ok", False)
        except Exception as e:
            logger.error(f"Telegram send error: {e}")
            return False


def _format_metrics_line(item):
    m = item.get("metrics", {})
    t = item.get("type")
    parts = []
    if t == "UPS":
        if m.get("output_load") is not None:
            parts.append(f"Load {m['output_load']}%")
        if m.get("battery_temp") is not None:
            parts.append(f"Temp {m['battery_temp']}°C")
        if m.get("battery_voltage") is not None:
            parts.append(f"Volt {m['battery_voltage']}V")
        if m.get("battery_capacity") is not None:
            parts.append(f"Cap {m['battery_capacity']}%")
        if m.get("runtime_sec") is not None:
            parts.append(f"Rem {int(m['runtime_sec']//60)}m")
    elif t == "PAC":
        if m.get("return_temp") is not None:
            parts.append(f"Ret {m['return_temp']}°C")
        if m.get("supply_temp") is not None:
            parts.append(f"Sup {m['supply_temp']}°C")
        if m.get("delta_t") is not None:
            parts.append(f"ΔT {m['delta_t']}°C")
        if m.get("humidity") is not None:
            parts.append(f"RH {m['humidity']}%")
        if m.get("fan_speed") is not None:
            parts.append(f"Fan {m['fan_speed']}%")
    else:
        if m.get("icmp_loss") is not None:
            parts.append(f"Loss {m['icmp_loss']}%")
        if m.get("icmp_latency_ms") is not None:
            parts.append(f"RTT {m['icmp_latency_ms']}ms")
        if m.get("cpu_load") is not None:
            parts.append(f"CPU {m['cpu_load']}%")
        if m.get("cpu_temp") is not None:
            parts.append(f"Temp {m['cpu_temp']}°C")
    return " | ".join(parts) if parts else "Trigger-only"


def run_chelon_grouped_cycle(dry_run=False):
    logger.info("=== Starting Chelon V2 Hybrid ML AIOps Cycle ===")
    zclient = ZabbixAPIClient(ZABBIX_URL, ZABBIX_USER, ZABBIX_PASS)
    if not zclient.login():
        logger.error("Zabbix login failed.")
        return False

    analyzer = ChelonGroupedAnalyzer(zclient)
    hosts = analyzer.fetch_hosts()

    categories = {
        "⚡ UPS & Power Facility": [],
        "❄️ PAC & Thermal Facility": [],
        "🌐 Network & Routers": [],
        "🖥️ Servers & Other Infrastructure": [],
    }

    for h in hosts:
        dev_type = classify_device_type(h["host"])
        has_prob = any(str(t.get("value")) == "1" for t in h.get("triggers", []))
        deep = dev_type in ("UPS", "PAC") or has_prob
        analysis = analyzer.analyze_host(h, fetch_history=deep)
        categories.setdefault(analysis["category"], []).append(analysis)

    summary_header = (
        f"🐢 <b>CHELON V2 AIOPS PREDICTIVE REPORT</b>\n"
        f"<i>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</i> | Total: <b>{len(hosts)} Hosts</b>"
    )

    if dry_run:
        print(summary_header)
        for cat_name, host_list in categories.items():
            if not host_list:
                continue
            print(f"\n--- {cat_name} ({len(host_list)}) ---")
            for it in sorted(host_list, key=lambda x: x["health_score"]):
                print(
                    f"[{it['action']}] {it['host']} | Health={it['health_score']}% | "
                    f"TTF={it['ttf_hours']}h | Conf={it['confidence']} | {_format_metrics_line(it)} | "
                    f"Reasons={'; '.join(it['reasons'])}"
                )
        return True

    notifier = TelegramNotifier(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)
    notifier.send_message(summary_header)

    for cat_name, host_list in categories.items():
        if not host_list:
            continue
        lines = [f"<b>{cat_name}</b> (Total: {len(host_list)})\n"]
        for item in sorted(host_list, key=lambda x: x["health_score"]):
            emoji = "🟢" if item["action"] == "NORMAL" else ("🟡" if item["action"] == "MAINTENANCE" else "🔴")
            metrics_str = _format_metrics_line(item)
            reason_str = item["reasons"][0] if item["reasons"] else "-"
            lines.append(
                f"{emoji} <b>{item['host']}</b>\n"
                f"   • Health: <code>{item['health_score']}%</code> | TTF: <code>{item['ttf_hours']}h</code> ({item['confidence']})\n"
                f"   • Sensor: <code>{metrics_str}</code>\n"
                f"   • Action: <b>{item['action']}</b> — {reason_str}\n"
            )
        cat_message = "\n".join(lines)
        for i in range(0, len(cat_message), 3800):
            notifier.send_message(cat_message[i:i + 3800])
            time.sleep(0.4)

    logger.info("Chelon V2 grouped monitoring report sent successfully.")
    return True


if __name__ == "__main__":
    is_dry = os.getenv("DRY_RUN", "0") == "1" or "--dry-run" in sys.argv
    run_chelon_grouped_cycle(dry_run=is_dry)
