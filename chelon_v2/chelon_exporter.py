#!/usr/bin/env python3
"""
Chelon V2 Metrics Exporter, Zabbix Pusher & Periodic AIOps Engine
- Evaluates all Zabbix hosts using ChelonGroupedAnalyzer
- Pushes Chelon predictions back to Zabbix Server via HTTP JSON-RPC history.push (for Grafana Zabbix plugin)
- Also serves /metrics, /api/predictions, and /health on port 9105
"""

import json
import os
import threading
import time
import logging
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from chelon_integration import (
    ZABBIX_URL,
    ZABBIX_USER,
    ZABBIX_PASS,
    TELEGRAM_TOKEN,
    TELEGRAM_CHAT_ID,
    ZabbixAPIClient,
    ChelonGroupedAnalyzer,
    TelegramNotifier,
    classify_device_type,
    push_predictions_to_zabbix,
    _format_metrics_line,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("chelon_exporter")

EXPORTER_PORT = int(os.getenv("EXPORTER_PORT", "9105"))
METRICS_REFRESH_SECONDS = int(os.getenv("METRICS_REFRESH_SECONDS", "300"))
TELEGRAM_REPORT_INTERVAL_SECONDS = int(os.getenv("TELEGRAM_REPORT_INTERVAL_SECONDS", "0"))
ZABBIX_PUSH_ENABLED = os.getenv("ZABBIX_PUSH_ENABLED", "1") == "1"

_state_lock = threading.Lock()
_latest_state = {
    "updated_at": None,
    "total_hosts": 0,
    "zabbix_pushed": 0,
    "zabbix_pending_cache": 0,
    "results": [],
    "last_error": None,
}


def _prom_escape(val):
    return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _action_code(action_str):
    a = (action_str or "").upper()
    if "CRITICAL" in a or "REPLACE" in a:
        return 2
    if "MAINTENANCE" in a:
        return 1
    return 0


def _confidence_code(conf):
    return {"HIGH": 2, "MEDIUM": 1, "LOW": 0}.get((conf or "").upper(), 0)


def _render_prometheus(state):
    lines = [
        "# HELP chelon_exporter_up 1 if last Zabbix cycle succeeded, 0 otherwise",
        "# TYPE chelon_exporter_up gauge",
        f"chelon_exporter_up {0 if state.get('last_error') else 1}",
        "# HELP chelon_total_hosts Total active Zabbix hosts evaluated",
        "# TYPE chelon_total_hosts gauge",
        f"chelon_total_hosts {state.get('total_hosts', 0)}",
        "# HELP chelon_host_health_score Predicted host health score (0-100)",
        "# TYPE chelon_host_health_score gauge",
        "# HELP chelon_host_ttf_hours Predicted time to failure in hours",
        "# TYPE chelon_host_ttf_hours gauge",
        "# HELP chelon_host_action_code Recommended action code (0=NORMAL, 1=MAINTENANCE, 2=CRITICAL)",
        "# TYPE chelon_host_action_code gauge",
        "# HELP chelon_host_active_problems Active Zabbix trigger count",
        "# TYPE chelon_host_active_problems gauge",
        "# HELP chelon_host_ml_anomaly 1 if IsolationForest detected multivariate anomaly",
        "# TYPE chelon_host_ml_anomaly gauge",
        "# HELP chelon_host_confidence_code Confidence level (0=LOW, 1=MEDIUM, 2=HIGH)",
        "# TYPE chelon_host_confidence_code gauge",
        "# HELP chelon_sensor_value Latest resolved sensor telemetry value",
        "# TYPE chelon_sensor_value gauge",
    ]
    for r in state.get("results", []):
        h = _prom_escape(r["host"])
        t = _prom_escape(r["type"])
        c = _prom_escape(r["category"])
        lbl = f'host="{h}",type="{t}",category="{c}"'
        lines.append(f"chelon_host_health_score{{{lbl}}} {r['health_score']}")
        lines.append(f"chelon_host_ttf_hours{{{lbl}}} {r['ttf_hours']}")
        lines.append(f"chelon_host_action_code{{{lbl}}} {_action_code(r['action'])}")
        lines.append(f"chelon_host_active_problems{{{lbl}}} {r['active_problems']}")
        lines.append(f"chelon_host_ml_anomaly{{{lbl}}} {1 if r.get('ml_anomaly') else 0}")
        lines.append(f"chelon_host_confidence_code{{{lbl}}} {_confidence_code(r.get('confidence'))}")
        for s_name, s_val in (r.get("metrics") or {}).items():
            if s_val is not None:
                sn = _prom_escape(s_name)
                lines.append(f'chelon_sensor_value{{host="{h}",type="{t}",sensor="{sn}"}} {s_val}')
    return "\n".join(lines) + "\n"


class MetricsHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        with _state_lock:
            snapshot = dict(_latest_state)

        if self.path == "/health":
            body = json.dumps({
                "status": "ok" if not snapshot.get("last_error") else "degraded",
                "updated_at": snapshot.get("updated_at"),
                "total_hosts": snapshot.get("total_hosts", 0),
                "zabbix_pushed": snapshot.get("zabbix_pushed", 0),
                "zabbix_pending_cache": snapshot.get("zabbix_pending_cache", 0),
                "last_error": snapshot.get("last_error"),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/metrics":
            body = _render_prometheus(snapshot).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/predictions"):
            body = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def _send_telegram_summary(results):
    notifier = TelegramNotifier(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)
    header = (
        f"🐢 <b>CHELON V2 AIOPS REPORT</b>\n"
        f"<i>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</i> | Total: <b>{len(results)} Hosts</b>"
    )
    notifier.send_message(header)
    priority_hosts = [r for r in sorted(results, key=lambda x: x["health_score"]) if r["action"] != "NORMAL" or r["type"] in ("UPS", "PAC")]
    lines = ["<b>Ringkasan Prioritas & Fasilitas Kritis:</b>\n"]
    for item in priority_hosts[:25]:
        emoji = "🟢" if item["action"] == "NORMAL" else ("🟡" if item["action"] == "MAINTENANCE" else "🔴")
        lines.append(
            f"{emoji} <b>{item['host']}</b> — <code>{item['health_score']}%</code> | TTF: <code>{item['ttf_hours']}h</code>\n"
            f"   <code>{_format_metrics_line(item)}</code> | {item['reasons'][0]}"
        )
    msg = "\n".join(lines)
    for i in range(0, len(msg), 3800):
        notifier.send_message(msg[i:i + 3800])
        time.sleep(0.4)


def evaluation_loop():
    zclient = ZabbixAPIClient(ZABBIX_URL, ZABBIX_USER, ZABBIX_PASS)
    analyzer = ChelonGroupedAnalyzer(zclient)
    last_tg_report = 0.0

    while True:
        try:
            if not zclient.auth_token and not zclient.login():
                raise RuntimeError("Zabbix login failed")
            hosts = analyzer.fetch_hosts()
            results = []
            for h in hosts:
                dev_type = classify_device_type(h["host"])
                has_prob = any(str(t.get("value")) == "1" for t in h.get("triggers", []))
                deep = dev_type in ("UPS", "PAC") or has_prob
                results.append(analyzer.analyze_host(h, fetch_history=deep))

            pushed, created, pending = 0, 0, 0
            if ZABBIX_PUSH_ENABLED:
                pushed, created, pending = push_predictions_to_zabbix(zclient, results)
                logger.info(f"Zabbix push: {pushed} values pushed, {created} new items created, {pending} awaiting cache reload.")
                if created > 0 and pending > 0:
                    # Wait once for Zabbix 60s config cache reload and push newly created items immediately
                    time.sleep(65)
                    pushed2, _, pending2 = push_predictions_to_zabbix(zclient, results)
                    pushed = pushed2
                    pending = pending2
                    logger.info(f"Zabbix post-cache push: {pushed} values pushed, {pending} pending.")

            now_iso = datetime.now(timezone.utc).isoformat()
            with _state_lock:
                _latest_state["updated_at"] = now_iso
                _latest_state["total_hosts"] = len(hosts)
                _latest_state["zabbix_pushed"] = pushed
                _latest_state["zabbix_pending_cache"] = pending
                _latest_state["results"] = results
                _latest_state["last_error"] = None

            logger.info(f"Updated Chelon V2 metrics for {len(hosts)} hosts.")

            now_ts = time.time()
            if TELEGRAM_REPORT_INTERVAL_SECONDS > 0 and (now_ts - last_tg_report) >= TELEGRAM_REPORT_INTERVAL_SECONDS:
                _send_telegram_summary(results)
                last_tg_report = now_ts

        except Exception as e:
            logger.error(f"Chelon evaluation loop error: {e}")
            with _state_lock:
                _latest_state["last_error"] = str(e)

        time.sleep(METRICS_REFRESH_SECONDS)


def main():
    t = threading.Thread(target=evaluation_loop, daemon=True)
    t.start()
    server = ThreadingHTTPServer(("0.0.0.0", EXPORTER_PORT), MetricsHandler)
    logger.info(f"Chelon V2 Zabbix-Pusher & Exporter listening on :{EXPORTER_PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
