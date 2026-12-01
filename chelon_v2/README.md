# Chelon DC AIOps Engine

Real-time predictive maintenance and anomaly detection engine for **Data Center CBN BRIN Cibinong**.

## 🚀 Overview

Chelon Engine is a specialized AIOps component that continuously monitors data center infrastructure (Routers, Switches, UPS, PAC) by ingesting telemetry from Zabbix. It applies machine learning to detect anomalies, calculate health scores, and project Time-to-Failure (TTF) for critical assets.

## 🧠 Methodology & Calculations

### 1. Anomaly Detection (IsolationForest)
Uses the **IsolationForest** algorithm to identify "outlier" behavior in multi-sensor data streams.
- **Input:** Normalized telemetry (Temp, Load, Voltage, Humidity).
- **Mechanism:** Isolates observations by randomly selecting a feature and a split value. Anomalies are those that require fewer splits to isolate.
- **Benefit:** Detects hidden patterns that threshold-based alerts miss.

### 2. Health Scoring
Calculates a percentage (0-100%) representing the current operational integrity of a host.
- **Formula:** Combined weighted index of sensor stability, deviation from baseline, and active trigger severity.
- **Thresholds:** 
  - `> 80%`: Normal
  - `60% - 80%`: Maintenance Recommended
  - `< 60%`: Critical / Urgent Action

### 3. Time-to-Failure (TTF) Projection
Predicts how many hours remain before a host hits a critical failure threshold.
- **Mechanism:** Linear regression on historical degradation trends (e.g., battery capacity drop, CPU temperature creep).
- **Output:** Hours or days remaining. If no degradation is detected, it reports "Stable".

### 4. Pearson Thermal-Electrical Correlation
Analyzes the coupling between electrical load and thermal output.
- **Formula:**  = \frac{\sum(x_i - \bar{x})(y_i - \bar{y})}{\sqrt{\sum(x_i - \bar{x})^2 \sum(y_i - \bar{y})^2}}$
- **Analysis:** Identifies if rising temperatures are strictly tied to load increases or indicate cooling inefficiency.

## 🛠️ Implementation & Usage

### Prerequisites
- Docker & Docker Compose
- Access to Zabbix API (JSON-RPC)

### Deployment
1. Configure `.env` with Zabbix credentials and DB access.
2. Run via Docker Compose:
   ```bash
   docker-compose up -d
   ```

### API Endpoints
- `GET /api/predictions`: Returns real-time analysis for all 64 hosts.
- `GET /health`: System health and Zabbix push status.

---
© 2026 ddt-mmt | Data Center CBN BRIN Cibinong
