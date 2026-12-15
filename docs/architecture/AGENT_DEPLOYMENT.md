# AGENT DEPLOYMENT & WINDOWS SESSION ARCHITECTURE (`AGENT_DEPLOYMENT.md`)

- **Document ID**: `ARCH-06`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Windows Session 0 Isolation & MetaTrader 5 Compatibility Analysis

A critical requirement of TASK 02 (`Section 4.6`) is verifying how `MetaTrader5` Python IPC behaves across Windows deployment modes:

| Packaging / Startup Mode | MT5 Named-Pipe IPC Compatibility | User UX & Low-Spec VPS Overhead | Security & Updateability | Evaluation Verdict |
|---|---|---|---|---|
| **1. Headless Windows Service (`Session 0`, `LocalSystem` / `NetworkService`)** | **INCOMPATIBLE / FRAGILE**: Official `terminal64.exe` is a Win32 GUI application running in the customer's interactive Desktop/RDP User Session (`Session 1+`). Windows Session 0 Isolation blocks or destabilizes cross-session GUI automation and MT5 terminal attachment unless hacky session-bridging services are used. | Confusing for retail traders who visually inspect their MT5 chart and PySide6 AI Radar on their VPS via RDP. | Requires UAC Administrator elevation to install/update service (`sc.exe`), which previously triggered Windows UAC/SmartScreen friction for users. | **REJECTED as Primary Mode** |
| **2. Single Giant PyInstaller Monolithic `.exe` (`~650–900 MB`)** | Compatible (runs in user session). | Heavy download (`>700 MB` due to `PyTorch` + `LightGBM` + `PySide6` + `Pandas` + `NumPy`), slow cold-start temp extraction (`_MEI*`), frequent false-positive AV heuristics on PyInstaller bootloaders. | Every 10 KB code update requires re-downloading 700+ MB. | **REJECTED** |
| **3. User-Space `.NET` Native Bootstrapper + Embedded Python 3.11.9 Runtime (`Setup_Apex_Sniper_VIP.exe` ~1.6 MB) + Interactive User-Logon Auto-Start (`HKCU\...\Run` / Scheduled Task)** | **100% VERIFIED COMPATIBLE**: Runs in the exact same interactive Windows User Session as `terminal64.exe` with `asInvoker` manifest (zero UAC admin shield required). | Ultra-light `~1.6 MB` installer, reuses cached `runtime/` Python + AI wheels across `3-second` updates, native system-tray background mode when window is closed. | Separates `%LOCALAPPDATA%\Programs\ApexSniperVIP` (binaries/code) from `%LOCALAPPDATA%\ApexSniperVIP\data` (DPAPI secrets + SQLite state). | **SELECTED PRODUCTION DEPLOYMENT MODEL** |

---

## 2. Recommended Production Directory & Session Layout

```text
%LOCALAPPDATA%\
├── Programs\ApexSniperVIP\          # Immutable Application Payload (Replaced cleanly on update)
│   ├── ApexSniperVIP.exe            # Signed .NET 64-bit Launcher (sets OMP/MKL=1, spawns pythonw.exe)
│   ├── Uninstall_Apex_Sniper_VIP.exe
│   ├── runtime\                     # Embedded Python 3.11.9 + Hash-Verified Wheels (PySide6, MT5, LightGBM, PyTorch CPU)
│   ├── vc_redist\                   # Minimal VC++ 14.0 & OpenMP DLLs
│   ├── agent\                       # Cloud Agent Supervisor, SQLite State, Risk Guard, MT5 Adapter
│   └── main.py, mt5_engine.py, ...  # Preserved Core Quantitative Engine & 4-Tab PySide6 GUI
│
└── ApexSniperVIP\data\              # Persistent Customer State (NEVER wiped on software update)
    ├── agent_state.db               # SQLite WAL (order_intents, local_jobs, candle_locks, event_outbox)
    ├── device_credentials.dpapi     # Windows DPAPI-encrypted Ed25519 Private Key & Refresh Token
    ├── bot_config.json              # Sanitized Trading Parameters (NO plaintext MT5 password)
    ├── account_hwm_state.json       # Per-account High-Water Mark drawdown anchors
    ├── ai_memory.json               # Live learned deal outcomes & loss autopsy journal
    └── logs\agent_audit.jsonl       # Redacted rotating logs
```

---

## 3. VPS Persistence & Crash Recovery Mechanism

1. **Interactive Windows VPS Survival (RDP Disconnect Safe)**:
   - On a Windows VPS, when a customer closes their Remote Desktop (RDP) client window (`tscon` / disconnected active session — **not** "Sign Out"), the user session and both `terminal64.exe` and `ApexSniperVIP.exe` continue running 24/7.
   - Minimizing or closing the PySide6 window minimizes `ApexSniperVIP` to the **Windows System Tray** while `LiveScanWorker` and `AgentHeartbeatWorker` continue running in the background (`--minimized` flag on auto-start).
2. **Automatic Recovery After Windows Reboot or Process Crash**:
   - Optional checkbox in installer & settings registers a per-user startup entry (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run\ApexSniperVIP` -> `"ApexSniperVIP.exe" --autostart --delay 12`) so after a Windows VPS reboot, the Agent starts automatically once the desktop session initializes, waits for `terminal64.exe`, reconciles SQLite `order_intents`, revalidates its signed Entitlement Lease with the Cloud, and resumes monitoring.
3. **Supply-Chain Hardening for Installer & Auto-Updates (`SEC-HIGH-09` Fix)**:
   - Pin exact versions and SHA-256 hashes for `python-3.11.9-embed-amd64.zip` and all Python wheels.
   - Verify Ed25519 release-manifest signature (`version`, `sha256`, `published_at`, `min_protocol_version`) using the pinned Release Signing Public Key before executing any update package.
   - Sign `Setup_Apex_Sniper_VIP.exe` and `ApexSniperVIP.exe` with an OV/EV Authenticode certificate in CI/CD prior to commercial distribution.
