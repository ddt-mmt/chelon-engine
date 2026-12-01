#!/usr/bin/env python3
"""
Chelon Conversational AI & Predictive AIOps Bot Daemon (V2)
- Powered by ChelonPredictiveEngine (IsolationForest + 14d Trend RUL + Domain Physics)
- Fixes Zabbix API host relation field (`hosts`) and Indonesian stop-word fuzzy matching
- Supports natural language queries, /status, /predict, UPS/PAC telemetry, and port-down audits
"""

import os
import re
import time
import logging
import requests

from chelon_integration import (
    ZABBIX_URL,
    ZABBIX_USER,
    ZABBIX_PASS,
    TELEGRAM_TOKEN,
    STOP_WORDS,
    ZabbixAPIClient,
    ChelonGroupedAnalyzer,
    TelegramNotifier,
    classify_device_type,
    _format_metrics_line,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("chelon_conversational_bot")


class ChelonConversationalBot:
    def __init__(self, token=TELEGRAM_TOKEN):
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self.zapi = ZabbixAPIClient(ZABBIX_URL, ZABBIX_USER, ZABBIX_PASS)
        self.analyzer = ChelonGroupedAnalyzer(self.zapi)
        self.offset = 0

    def send_message(self, chat_id, text):
        notifier = TelegramNotifier(self.token, chat_id)
        for i in range(0, len(text), 3800):
            notifier.send_message(text[i:i + 3800])
            if len(text) > 3800:
                time.sleep(0.3)

    def get_updates(self):
        url = f"{self.base_url}/getUpdates"
        params = {"offset": self.offset, "timeout": 30}
        try:
            req = requests.get(url, params=params, timeout=35)
            res = req.json()
            if res.get("ok"):
                return res.get("result", [])
        except Exception as e:
            logger.error(f"Telegram getUpdates error: {e}")
        return []

    def _find_best_host(self, query_lower, hosts):
        query_lower = query_lower.lower()
        tokens = [
            t for t in re.split(r"[^a-z0-9]+", query_lower)
            if len(t) >= 2 and t not in STOP_WORDS
        ]
        if not tokens:
            return None

        best_host = None
        best_score = 0
        for h in hosts:
            h_clean = re.sub(r"[^a-z0-9]+", "", h["host"].lower())
            n_clean = re.sub(r"[^a-z0-9]+", "", h.get("name", "").lower())
            combined = f"{h_clean} {n_clean}"

            # Exact substring match of multi-token query gets priority
            joined = "".join(tokens)
            if len(joined) >= 4 and joined in h_clean:
                return h

            score = sum(len(t) for t in tokens if t in combined)
            if score > best_score:
                best_score = score
                best_host = h

        return best_host if best_score >= 3 else None

    def _format_host_detail(self, res):
        emoji = "🟢" if res["action"] == "NORMAL" else ("🟡" if res["action"] == "MAINTENANCE" else "🔴")
        lines = [
            f"{emoji} <b>Diagnostik AIOps: {res['host']}</b>",
            f"• Tipe: <b>{res['type']}</b> | Confidence: <code>{res['confidence']}</code> ({res['quality']})",
            f"• Health Score: <b>{res['health_score']}%</b> | Prediksi TTF: <b>{res['ttf_hours']} jam</b>",
            f"• Rekomendasi: <b>{res['action']}</b>",
            f"• Sensor: <code>{_format_metrics_line(res)}</code>",
        ]
        if res.get("bottleneck"):
            lines.append(f"• Bottleneck Tren: <code>{res['bottleneck']}</code>")
        if res.get("reasons"):
            lines.append("• Analisa: " + "; ".join(res["reasons"]))
        if res.get("problem_list"):
            lines.append("\n<b>Alert Aktif:</b>")
            for p in res["problem_list"]:
                lines.append(f"  - {p}")
        return "\n".join(lines)

    def handle_message(self, chat_id, text):
        query = text.strip()
        query_lower = query.lower()
        logger.info(f"User message: '{query}' from chat {chat_id}")

        if query_lower in {"/start", "/help", "halo", "hi", "hai", "pagi", "siang", "malam", "menu"}:
            reply = (
                "Halo! Saya <b>Chelon V2</b>, asisten AIOps & Prediktif Infrastruktur Anda. 🐢\n\n"
                "Perintah & pertanyaan yang bisa Anda kirim:\n"
                "• <code>/status</code> — ringkasan kesehatan seluruh infrastruktur\n"
                "• <code>/predict</code> — analisa ML & prediksi TTF untuk UPS, PAC, dan alert aktif\n"
                "• <i>\"Bagaimana kondisi UPS?\"</i> atau <i>\"Status PAC\"</i>\n"
                "• <i>\"Tampilkan daftar host network\"</i>\n"
                "• <i>\"Port mana saja yang down?\"</i>\n"
                "• Atau sebutkan nama perangkat, mis. <i>\"Cek ME_UPS1\"</i> / <i>\"CCR2216\"</i>"
            )
            self.send_message(chat_id, reply)
            return

        if query_lower in {"/status", "status", "kondisi", "laporan", "report", "semua"}:
            hosts = self.analyzer.fetch_hosts()
            normal = sum(1 for h in hosts if not [t for t in h.get("triggers", []) if str(t.get("value")) == "1"])
            issues = len(hosts) - normal
            reply = (
                f"📊 <b>Ringkasan Kondisi Infrastruktur</b>\n\n"
                f"Total perangkat aktif: <b>{len(hosts)} Host</b>\n"
                f"🟢 Normal (tanpa alert): {normal}\n"
                f"🔴 Terdapat alert aktif: {issues}\n\n"
                f"Ketik <code>/predict</code> untuk hasil analisa ML & Time-to-Failure."
            )
            self.send_message(chat_id, reply)
            return

        if any(w in query_lower for w in ("/predict", "prediksi", "anomali", "rul", "ttf", "kesehatan")):
            self.send_message(chat_id, "⏳ Menjalankan analisa ML (IsolationForest + tren 14 hari) di Zabbix...")
            hosts = self.analyzer.fetch_hosts()
            targets = [
                h for h in hosts
                if classify_device_type(h["host"]) in ("UPS", "PAC")
                or any(str(t.get("value")) == "1" for t in h.get("triggers", []))
            ]
            results = [self.analyzer.analyze_host(h, fetch_history=True) for h in targets]
            results.sort(key=lambda x: x["health_score"])

            lines = [f"🧠 <b>Hasil Prediksi AIOps Chelon V2 ({len(results)} Host Prioritas)</b>\n"]
            for r in results[:20]:
                emoji = "🟢" if r["action"] == "NORMAL" else ("🟡" if r["action"] == "MAINTENANCE" else "🔴")
                lines.append(
                    f"{emoji} <b>{r['host']}</b> — <code>{r['health_score']}%</code> | "
                    f"TTF: <code>{r['ttf_hours']}h</code> ({r['confidence']})\n"
                    f"   <code>{_format_metrics_line(r)}</code>\n"
                    f"   <i>{r['reasons'][0]}</i>"
                )
            self.send_message(chat_id, "\n".join(lines))
            return

        if any(w in query_lower for w in ("port", "interface", "down", "mati", "link")):
            triggers = self.zapi.request("trigger.get", {
                "output": ["triggerid", "description", "priority"],
                "filter": {"value": 1},
                "selectHosts": ["host"],
            }) or []
            port_issues = []
            for t in triggers:
                desc = t.get("description", "").lower()
                if any(w in desc for w in ("port", "interface", "link", "down", "eth", "ethernet", "sfp")):
                    host_objs = t.get("hosts", [])
                    hname = host_objs[0]["host"] if host_objs else "Unknown"
                    port_issues.append(f"• <b>{hname}</b>: {t.get('description')}")
            if port_issues:
                self.send_message(
                    chat_id,
                    f"🔍 <b>Port / Interface Terpantau Alert ({len(port_issues)}):</b>\n\n" + "\n".join(port_issues[:30]),
                )
            else:
                self.send_message(chat_id, "✨ Tidak ada alert port/interface down yang aktif di Zabbix.")
            return

        if any(w in query_lower for w in ("pac", "suhu", "panas", "thermal", "pendingin")):
            hosts = self.analyzer.fetch_hosts()
            pac_hosts = [h for h in hosts if classify_device_type(h["host"]) == "PAC"]
            lines = ["<b>❄️ Laporan Prediktif PAC (Pendingin Data Center)</b>\n"]
            for h in pac_hosts:
                r = self.analyzer.analyze_host(h, fetch_history=True)
                lines.append(self._format_host_detail(r) + "\n")
            self.send_message(chat_id, "\n".join(lines) if pac_hosts else "Tidak ada host PAC ditemukan.")
            return

        if any(w in query_lower for w in ("ups", "baterai", "battery", "daya", "power")):
            hosts = self.analyzer.fetch_hosts()
            ups_hosts = [h for h in hosts if classify_device_type(h["host"]) == "UPS"]
            lines = ["<b>⚡ Laporan Prediktif UPS & Daya Listrik</b>\n"]
            for h in ups_hosts:
                r = self.analyzer.analyze_host(h, fetch_history=True)
                lines.append(self._format_host_detail(r) + "\n")
            self.send_message(chat_id, "\n".join(lines) if ups_hosts else "Tidak ada host UPS ditemukan.")
            return

        if any(w in query_lower for w in ("daftar", "list", "network", "router", "switch")):
            hosts = self.zapi.request("host.get", {
                "output": ["hostid", "host", "name"],
                "filter": {"status": 0},
                "selectInterfaces": ["ip"],
                "selectTriggers": ["triggerid", "value"],
            }) or []
            net_hosts = []
            for h in hosts:
                if classify_device_type(h["host"]) == "NETWORK":
                    ips = ", ".join(i["ip"] for i in h.get("interfaces", []))
                    probs = [t for t in h.get("triggers", []) if str(t.get("value")) == "1"]
                    status = "🔴" if probs else "🟢"
                    net_hosts.append(f"{status} <b>{h['host']}</b> ({ips or 'No IP'})")
            reply = f"🌐 <b>Perangkat Network ({len(net_hosts)} Host):</b>\n\n" + "\n".join(net_hosts[:35])
            self.send_message(chat_id, reply)
            return

        all_hosts = self.analyzer.fetch_hosts()
        matched = self._find_best_host(query_lower, all_hosts)
        if matched:
            res = self.analyzer.analyze_host(matched, fetch_history=True)
            self.send_message(chat_id, self._format_host_detail(res))
            return

        self.send_message(
            chat_id,
            f"Perangkat untuk kueri <i>\"{query}\"</i> belum ditemukan. "
            "Coba ketik <code>/status</code>, <code>/predict</code>, <i>\"daftar network\"</i>, atau nama perangkat spesifik.",
        )

    def run(self):
        logger.info("Chelon V2 Conversational AIOps Bot running...")
        while True:
            for update in self.get_updates():
                self.offset = update["update_id"] + 1
                msg = update.get("message")
                if msg and "text" in msg:
                    self.handle_message(msg["chat"]["id"], msg["text"])
            time.sleep(1)


if __name__ == "__main__":
    ChelonConversationalBot().run()
