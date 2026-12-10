import json
import os
import shutil
import struct
import subprocess
import time
import zipfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILDER_DIR = os.path.dirname(os.path.abspath(__file__))
BUILD_WORK = os.path.join(ROOT_DIR, "build")
STAGE_DIR = os.path.join(BUILD_WORK, "online_stage")
OUTPUT_DIR = os.path.join(ROOT_DIR, "Output_Installer")
CSC_EXE = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

CORE_PY_MODULES = [
    "main.py",
    "config.py",
    "auth_license.py",
    "login_dialog.py",
    "onboarding_tour.py",
    "indicators.py",
    "ai_learner.py",
    "news_filter.py",
    "backtest_engine.py",
    "mt5_engine.py",
    "gui_app.py",
]


def run_checked(cmd, cwd=ROOT_DIR):
    print(">>", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def create_sanitized_default_config(src_cfg_path: str, dst_cfg_path: str):
    cfg = {
        "mt5_login": 0,
        "mt5_password": "",
        "mt5_server": "",
        "mt5_Path": "",
        "mt5_terminal_path": "",
        "account_mode": "REAL_INSTITUTIONAL_SHIELD",
        "strategy_method": "AI_SUPER_SYNTHESIS",
        "sensitivity_mode": "BALANCED_SNIPER",
        "auto_trade_enabled": False,
        "backtest_days": 90,
        "backtest_tf_mode": "AUTO",
        "initial_capital": 5000.0,
        "symbols": ["GBPUSD", "US500", "NAS100", "US30"],
        "risk_per_trade_pct": 1.0,
        "max_daily_dd_pct": 4.5,
        "max_total_dd_pct": 10.0,
        "max_overall_dd_pct": 10.0,
        "close_all_on_daily_dd": True,
        "max_open_trades": 3,
        "max_spread_pips": 2.2,
        "trend_timeframe": "H1",
        "entry_timeframe": "M15",
        "atr_sl_multiplier": 1.45,
        "rr_ratio": 2.0,
        "min_confluence_score": 74,
        "use_breakeven": True,
        "breakeven_trigger_r": 1.02,
        "use_trailing_stop": True,
        "trailing_trigger_r": 1.50,
        "use_session_filter": True,
        "use_news_filter": True,
        "news_pause_before_mins": 25,
        "news_pause_after_mins": 25,
        "prop_firm_profile": "AUTO_DETECT",
        "detected_broker_name": "Tự Động Nhận Diện Khi Kết Nối MT5",
        "is_prop_firm_account": False,
        "prop_dd_type": "STATIC",
        "prop_base_capital": 5000.0,
        "prop_firm_daily_limit_pct": 5.0,
        "prop_firm_total_limit_pct": 10.0,
        "prop_max_open_risk_pct": 1.4,
        "prop_profit_target_pct": 8.0,
        "prop_lock_on_target": True,
        "prop_consistency_max_day_pct": 0.0,
        "prop_no_weekend_hold": False,
        "prop_min_hold_sec": 0,
    }
    if os.path.exists(src_cfg_path):
        try:
            with open(src_cfg_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            loaded["mt5_login"] = 0
            loaded["mt5_password"] = ""
            loaded["mt5_server"] = ""
            loaded["mt5_Path"] = ""
            loaded["mt5_terminal_path"] = ""
            loaded["auto_trade_enabled"] = False
            loaded["prop_firm_profile"] = "AUTO_DETECT"
            loaded["detected_broker_name"] = "Tự Động Nhận Diện Khi Kết Nối MT5"
            cfg.update(loaded)
        except Exception:
            pass
    with open(dst_cfg_path, "w", encoding="utf-8") as wf:
        json.dump(cfg, wf, indent=2, ensure_ascii=False)


def export_clean_ai_brain(stage_dir: str):
    """
    Chỉ đóng gói trọng số trí tuệ AI 18D đã huấn luyện (LightGBM 280 cây + PyTorch 18D + Memory nén gọn):
    - Xóa sạch lịch sử ticket MT5 cá nhân trước khi đóng gói.
    - Không đóng gói market_cache.pkl (95 MB) & news_calendar_cache.json vì tool tự tải trực tuyến!
    - Không đóng gói ai_training_buffer.npz (4.9 MB) vì chỉ sinh lại khi bấm huấn luyện mới.
    """
    lgbm_src = os.path.join(ROOT_DIR, "ai_lgbm_model.txt")
    if os.path.exists(lgbm_src):
        with open(lgbm_src, "rb") as rf:
            raw = rf.read().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        with open(os.path.join(stage_dir, "ai_lgbm_model.txt"), "wb") as wf:
            wf.write(raw)

    pt_src = os.path.join(ROOT_DIR, "ai_pytorch_net.pt")
    if os.path.exists(pt_src):
        shutil.copy2(pt_src, os.path.join(stage_dir, "ai_pytorch_net.pt"))

    mem_src = os.path.join(ROOT_DIR, "ai_memory.json")
    if os.path.exists(mem_src):
        try:
            with open(mem_src, "r", encoding="utf-8") as rf:
                mem = json.load(rf)
            mem["learned_mt5_tickets"] = []
            mem["live_mt5_experiences"] = []
            mem["loss_autopsy_journal"] = []
            mem["symbol_next_tactics"] = {}
            mem["recent_regime_memory"] = {}
            with open(os.path.join(stage_dir, "ai_memory.json"), "w", encoding="utf-8") as wf:
                json.dump(mem, wf, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            shutil.copy2(mem_src, os.path.join(stage_dir, "ai_memory.json"))


def bundle_minimal_vc_redist(stage_dir: str):
    """Gói kèm 6 tệp DLL nền VC++ & OpenMP (~0.5 MB nén) + trình cài pip hỗ trợ đường dẫn dài Windows (>260 ký tự)."""
    sys32 = r"C:\Windows\System32"
    vc_dir = os.path.join(stage_dir, "vc_redist")
    os.makedirs(vc_dir, exist_ok=True)
    for dll in (
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "msvcp140.dll",
        "msvcp140_1.dll",
        "concrt140.dll",
        "vcomp140.dll",
    ):
        src = os.path.join(sys32, dll)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(vc_dir, dll))
    pip_lp = os.path.join(BUILDER_DIR, "pip_longpath_runner.py")
    if os.path.exists(pip_lp):
        shutil.copy2(pip_lp, os.path.join(vc_dir, "_pip_runner.py"))


def main():
    t0 = time.time()
    os.makedirs(BUILD_WORK, exist_ok=True)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    if os.path.isdir(STAGE_DIR):
        shutil.rmtree(STAGE_DIR, ignore_errors=True)
    os.makedirs(STAGE_DIR, exist_ok=True)

    icon_path = os.path.join(ROOT_DIR, "apex_vip_icon.ico")
    if not os.path.exists(icon_path):
        icon_path = os.path.join(ROOT_DIR, "app_icon.ico")
    manifest_path = os.path.join(BUILDER_DIR, "app.manifest")

    def maybe_codesign_binary(exe_target: str):
        pfx_path = os.environ.get("CODESIGN_PFX_PATH", "").strip()
        pfx_pass = os.environ.get("CODESIGN_PFX_PASSWORD", "").strip()
        signtool = os.environ.get("SIGNTOOL_EXE", "signtool.exe").strip()
        if not pfx_path or not os.path.exists(pfx_path):
            return
        cmd = [
            signtool,
            "sign",
            "/fd",
            "SHA256",
            "/td",
            "SHA256",
            "/tr",
            "http://timestamp.digicert.com",
            "/f",
            pfx_path,
        ]
        if pfx_pass:
            cmd.extend(["/p", pfx_pass])
        cmd.append(exe_target)
        run_checked(cmd)

    print("=== [1/4] BIÊN DỊCH LAUNCHER (ApexSniperVIP.exe) & UNINSTALLER ===", flush=True)
    launcher_cs = os.path.join(BUILDER_DIR, "Launcher.cs")
    launcher_exe = os.path.join(STAGE_DIR, "ApexSniperVIP.exe")
    run_checked(
        [
            CSC_EXE,
            "/nologo",
            "/codepage:65001",
            "/target:winexe",
            "/optimize+",
            "/platform:x64",
            f"/win32icon:{icon_path}",
            f"/win32manifest:{manifest_path}",
            f"/out:{launcher_exe}",
            "/r:System.Windows.Forms.dll",
            launcher_cs,
        ]
    )
    maybe_codesign_binary(launcher_exe)

    uninst_cs = os.path.join(BUILDER_DIR, "Uninstaller.cs")
    uninst_exe = os.path.join(STAGE_DIR, "Uninstall_Apex_Sniper_VIP.exe")
    run_checked(
        [
            CSC_EXE,
            "/nologo",
            "/codepage:65001",
            "/target:winexe",
            "/optimize+",
            "/platform:x64",
            f"/win32icon:{icon_path}",
            f"/win32manifest:{manifest_path}",
            f"/out:{uninst_exe}",
            "/r:System.Windows.Forms.dll",
            "/r:System.Drawing.dll",
            uninst_cs,
        ]
    )
    maybe_codesign_binary(uninst_exe)

    print("=== [2/4] GOM MÃ NGUỒN CỐT LÕI + TRỌNG SỐ AI 18D SIÊU GỌN (BỎ CACHE TẢI ONLINE) ===", flush=True)
    for py_name in CORE_PY_MODULES:
        src_py = os.path.join(ROOT_DIR, py_name)
        if not os.path.exists(src_py):
            raise FileNotFoundError(f"Missing core module: {src_py}")
        shutil.copy2(src_py, os.path.join(STAGE_DIR, py_name))

    for ico_name in ("apex_vip_icon.ico", "app_icon.ico"):
        src_ico = os.path.join(ROOT_DIR, ico_name)
        if os.path.exists(src_ico):
            shutil.copy2(src_ico, os.path.join(STAGE_DIR, ico_name))

    export_clean_ai_brain(STAGE_DIR)
    create_sanitized_default_config(
        os.path.join(ROOT_DIR, "bot_config.json"),
        os.path.join(STAGE_DIR, "bot_config.json"),
    )
    bundle_minimal_vc_redist(STAGE_DIR)

    print("=== [3/4] NÉN TỐI ĐA (LEVEL 9) GÓI PAYLOAD CỐT LÕI ===", flush=True)
    payload_zip = os.path.join(BUILD_WORK, "payload_online.zip")
    if os.path.exists(payload_zip):
        os.remove(payload_zip)

    file_count = 0
    unpacked_bytes = 0
    with zipfile.ZipFile(payload_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for r_dir, _, files in os.walk(STAGE_DIR):
            for f_name in files:
                full_p = os.path.join(r_dir, f_name)
                rel_p = os.path.relpath(full_p, STAGE_DIR).replace("\\", "/")
                unpacked_bytes += os.path.getsize(full_p)
                zf.write(full_p, arcname=rel_p)
                file_count += 1

    print("=== [4/4] BIÊN DỊCH BỘ CÀI CHUẨN PE SẠCH (.NET EMBEDDED RESOURCE + ASINVOKER MANIFEST) ===", flush=True)
    final_setup_exe = os.path.join(OUTPUT_DIR, "Setup_Apex_Sniper_VIP.exe")
    setup_cs = os.path.join(BUILDER_DIR, "SetupWizard.cs")
    run_checked(
        [
            CSC_EXE,
            "/nologo",
            "/codepage:65001",
            "/target:winexe",
            "/optimize+",
            "/platform:x64",
            f"/win32icon:{icon_path}",
            f"/win32manifest:{manifest_path}",
            f"/resource:{payload_zip},ApexPayload.zip",
            f"/out:{final_setup_exe}",
            "/r:System.dll",
            "/r:System.Windows.Forms.dll",
            "/r:System.Drawing.dll",
            "/r:System.IO.Compression.dll",
            "/r:System.IO.Compression.FileSystem.dll",
            setup_cs,
        ]
    )
    maybe_codesign_binary(final_setup_exe)

    # Dọn thư mục tạm sau khi đóng gói
    shutil.rmtree(STAGE_DIR, ignore_errors=True)
    if os.path.exists(payload_zip):
        try:
            os.remove(payload_zip)
        except OSError:
            pass

    final_mb = os.path.getsize(final_setup_exe) / (1024.0 * 1024.0)
    dt = time.time() - t0
    print(f"\nSUCCESS in {dt:.2f}s! Packed {file_count} core files ({unpacked_bytes / (1024*1024):.2f} MB unpacked)", flush=True)
    print(f"  -> Ultra-Light Online Installer : {final_setup_exe} ({final_mb:.2f} MB)", flush=True)


if __name__ == "__main__":
    main()
