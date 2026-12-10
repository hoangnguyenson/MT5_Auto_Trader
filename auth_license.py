import base64
import datetime
import hashlib
import json
import os
import platform
import secrets
import sys
import time
from typing import Dict, List, Optional, Tuple

import requests

# ==============================================================================
# CẤU HÌNH SERVER LICENSE & ĐỒNG BỘ WEB (TƯƠNG THÍCH 100% VỚI FX-BOT-WEB)
# - Khi chưa thuê VPS/Server riêng: để REQUIRE_ONLINE_SERVER_ONLY = False (cho phép
#   dùng cả chế độ Đăng nhập Offline tạm thời lẫn test Online với localhost:4000 / Vercel).
# - Khi mở bán thương mại chính thức:
#   1) Điền DEFAULT_PRODUCTION_SERVER_URL = "https://ten-mien-server-cua-ban.com"
#   2) Đổi REQUIRE_ONLINE_SERVER_ONLY = True (bắt buộc 100% phải Ping Server đồng ý mới cho dùng!)
#   3) (Tùy chọn) Dán publicKeyPem trong server/data/ed25519_keys.json vào PINNED_ED25519_PUBLIC_KEY_PEM.
# ==============================================================================
DEFAULT_PRODUCTION_SERVER_URL = "https://aura-fx-pro.vercel.app"
REQUIRE_ONLINE_SERVER_ONLY = False
PINNED_ED25519_PUBLIC_KEY_PEM = ""
PING_INTERVAL_SECONDS = 3600  # Mặc định Ping kiểm tra hạn dùng với Web mỗi 1 Giờ (3600s)
OFFLINE_LEASE_GRACE_SECONDS = 2 * 3600  # Gia hạn Lease tạm 2 giờ nếu mạng chập chờn giữa 2 lần Ping hàng giờ

PING_SCHEDULE_MODES = [
    ("HOURLY", "⏱️ Ping Hàng Giờ (Mỗi 1 Giờ kiểm tra hạn dùng với Web — Khuyến nghị)", 3600),
    ("DAILY", "📅 Ping Hàng Ngày (Mỗi 24 Giờ kiểm tra hạn dùng với Web)", 86400),
    ("FAST_60S", "⚡ Ping Nhanh 60 Giây (Dùng khi đang Test gia hạn trực tiếp với Web)", 60),
]

PRESET_SERVERS = [
    ("https://aura-fx-pro.vercel.app", "☁️ Web Online Chính Thức (https://aura-fx-pro.vercel.app)"),
    ("http://localhost:4000", "🖥️ Web Server Local Dev (http://localhost:4000)"),
    ("OFFLINE", "🛡️ Chế Độ Nội Bộ Dự Phòng (Khi chưa có mạng)"),
]

_AUTH_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
AUTH_SESSION_FILE = os.path.join(_AUTH_BASE_DIR, "auth_session.json")


# ==============================================================================
# XÁC THỰC CHỮ KÝ SỐ ED25519 THUẦN PYTHON (RFC 8032 — KHÔNG CẦN CÀI THÊM THƯ VIỆN)
# Khớp 100% với crypto.sign(null, Buffer.from(payloadString), ed25519PrivateKey) của Node.js
# ==============================================================================
_ED_P = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P) % _ED_P
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    if x % 2 != 0:
        x = _ED_P - x
    return x


_ED_BY = (4 * pow(5, _ED_P - 2, _ED_P)) % _ED_P
_ED_BX = _ed_xrecover(_ED_BY)
_ED_B = (_ED_BX, _ED_BY, 1, (_ED_BX * _ED_BY) % _ED_P)


def _ed_add(P, Q):
    x1, y1, z1, t1 = P
    x2, y2, z2, t2 = Q
    a = ((y1 - x1) * (y2 - x2)) % _ED_P
    b = ((y1 + x1) * (y2 + x2)) % _ED_P
    c = (2 * _ED_D * t1 * t2) % _ED_P
    d = (2 * z1 * z2) % _ED_P
    e = (b - a) % _ED_P
    f = (d - c) % _ED_P
    g = (d + c) % _ED_P
    h = (b + a) % _ED_P
    return ((e * f) % _ED_P, (g * h) % _ED_P, (f * g) % _ED_P, (e * h) % _ED_P)


def _ed_mul(P, e: int):
    R = (0, 1, 1, 0)
    Q = P
    while e > 0:
        if e & 1:
            R = _ed_add(R, Q)
        Q = _ed_add(Q, Q)
        e >>= 1
    return R


def _ed_encode_point(P) -> bytes:
    x, y, z, _ = P
    zi = pow(z, _ED_P - 2, _ED_P)
    xp = (x * zi) % _ED_P
    yp = (y * zi) % _ED_P
    raw = bytearray(yp.to_bytes(32, "little"))
    if xp & 1:
        raw[31] |= 0x80
    return bytes(raw)


def _ed_decode_point(b: bytes):
    if len(b) != 32:
        raise ValueError("Invalid Ed25519 point length")
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _ED_P:
        raise ValueError("Ed25519 y out of range")
    sign = (b[31] >> 7) & 1
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P) % _ED_P
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    if (x * x - xx) % _ED_P != 0:
        raise ValueError("Point not on Ed25519 curve")
    if x == 0 and sign == 1:
        raise ValueError("Invalid x=0 sign")
    if (x & 1) != sign:
        x = _ED_P - x
    return (x, y, 1, (x * y) % _ED_P)


def extract_ed25519_pub32_from_pem(pem_str: str) -> Optional[bytes]:
    if not pem_str or "BEGIN PUBLIC KEY" not in pem_str:
        return None
    try:
        body = "".join(
            ln.strip()
            for ln in pem_str.strip().splitlines()
            if not ln.strip().startswith("-----")
        )
        der = base64.b64decode(body)
        if len(der) >= 32:
            return der[-32:]
    except Exception:
        return None
    return None


def verify_ed25519_signature(public_key_pem: str, message_bytes: bytes, signature_b64: str) -> bool:
    pub32 = extract_ed25519_pub32_from_pem(public_key_pem)
    if not pub32:
        return False
    try:
        sig = base64.b64decode(signature_b64)
        if len(sig) != 64:
            return False
        R_bytes = sig[:32]
        S = int.from_bytes(sig[32:], "little")
        if S >= _ED_L:
            return False
        A = _ed_decode_point(pub32)
        R = _ed_decode_point(R_bytes)
        k = int.from_bytes(hashlib.sha512(R_bytes + pub32 + message_bytes).digest(), "little") % _ED_L
        lhs = _ed_encode_point(_ed_mul(_ED_B, S))
        rhs = _ed_encode_point(_ed_add(R, _ed_mul(A, k)))
        return lhs == rhs
    except Exception:
        return False


# ==============================================================================
# MÃ ĐỊNH DANH PHẦN CỨNG MÁY / VPS (HWID SHA-256)
# ==============================================================================
def get_machine_hwid_hash() -> str:
    parts = [platform.node(), platform.machine(), platform.processor()]
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as k:
                val, _ = winreg.QueryValueEx(k, "MachineGuid")
                if val:
                    parts.insert(0, str(val))
        except Exception:
            pass
    raw = "|".join(str(p or "").strip() for p in parts)
    return hashlib.sha256(f"aurafx_hwid_v1|{raw}".encode("utf-8")).hexdigest()


def _hash_local_pw(pw: str) -> str:
    return hashlib.sha256(f"aurafx_salt_{pw}".encode("utf-8")).hexdigest()


def _default_offline_accounts() -> List[Dict]:
    return []


def translate_bot_verify_error(err_code: str) -> str:
    code = str(err_code or "").strip()
    up = code.upper()
    if "INVALID_LICENSE_KEY" in up:
        return "Mã bản quyền (License Key) không hợp lệ hoặc đã bị thu hồi trên Server."
    if "SUBSCRIPTION_EXPIRED" in up:
        return "Gói bản quyền của bạn trên Web đã hết hạn. Vui lòng gia hạn trên Web Dashboard để tiếp tục sử dụng!"
    if "MT5_ACCOUNT_NOT_BOUND" in up:
        return "Tài khoản MT5 hiện tại chưa được gắn vào License trên Web (hoặc bạn đã dùng hết số slot MT5 tối đa của gói)."
    if "REAL_ACCOUNT_NOT_ALLOWED" in up:
        return "Gói FREE chỉ cho phép chạy trên tài khoản MT5 Demo. Vui lòng nâng cấp gói BASIC hoặc PRO trên Web để chạy tài khoản Real!"
    if "HWID_VPS_MISMATCH" in up:
        return "Tài khoản MT5 này đang khóa bảo vệ trên một máy/VPS khác (sai mã HWID). Hãy vào Web Dashboard bấm [Reset VPS] để chuyển sang máy này!"
    return code or "Server từ chối cấp phép hoạt động."


class AuthAndServerSyncManager:
    """
    Quản lý Đăng Nhập, Phiên Token, Khóa Thiết Bị HWID & Ping Đồng Bộ 2 Chiều Với Web Server:
    - Tương thích trực tiếp 100% với dự án fx-bot-web (`/api/v1/auth/login`, `/api/v1/auth/register`,
      `/api/v1/auth/me`, `/api/v1/licenses/bind-mt5`, `/api/v1/bot/verify` ký số Ed25519).
    - Hỗ trợ chế độ Offline nội bộ khi chưa triển khai Server, và khóa cứng tức thì khi Server từ chối!
    """

    def __init__(self):
        self.hwid_hash: str = get_machine_hwid_hash()
        self.server_url: str = DEFAULT_PRODUCTION_SERVER_URL.strip() or "http://localhost:4000"
        if REQUIRE_ONLINE_SERVER_ONLY and self.server_url.upper() == "OFFLINE":
            self.server_url = DEFAULT_PRODUCTION_SERVER_URL.strip() or "http://localhost:4000"

        self.ping_schedule_mode: str = "HOURLY"
        self.token: str = ""
        self.remember_me: bool = True
        self.auto_login: bool = True
        self.saved_email: str = ""
        self.user: Dict = {}
        self.subscription: Dict = {}
        self.mt5_bindings: List[Dict] = []
        self.server_ed25519_pub_pem: str = PINNED_ED25519_PUBLIC_KEY_PEM
        self.authenticated: bool = False
        self.server_approved: bool = False
        self.is_expired: bool = False
        self.server_clock_offset_sec: float = 0.0
        self.last_server_time_iso: str = ""
        self.mt5_sync_warning: str = ""
        self.last_ping_ok: bool = False
        self.last_ping_time_str: str = "Chưa ping"
        self.last_ping_latency_ms: int = 0
        self.last_status_message: str = "Chưa đăng nhập — Nhập Email & Mật khẩu để kích hoạt ngay 7 Ngày Dùng Thử!"
        self.lease_expires_ts: float = 0.0
        self.device_trial_anchor_iso: str = ""
        self.f1_count: int = 0
        self.local_accounts: List[Dict] = _default_offline_accounts()
        self._load_state_from_disk()

    @property
    def is_online_mode(self) -> bool:
        return bool(self.server_url and self.server_url.strip().upper() != "OFFLINE")

    def get_ping_interval_seconds(self) -> int:
        mode = str(self.ping_schedule_mode or "HOURLY").upper()
        for m_code, _lbl, sec in PING_SCHEDULE_MODES:
            if m_code == mode:
                return int(sec)
        return PING_INTERVAL_SECONDS

    def get_affiliate_invite_link(self) -> str:
        """Tạo Link mời Affiliate 15% trọn đời gắn mã refCode cá nhân của tài khoản đang đăng nhập."""
        ref_code = str((self.user or {}).get("refCode", "") or "").strip()
        if not ref_code:
            return self.get_web_portal_url("/")
        return self.get_web_portal_url(f"/?ref={ref_code}")

    def extend_tool_time_with_commission(self) -> Tuple[bool, str]:
        """Đổi trực tiếp toàn bộ Số dư Hoa hồng Affiliate hiện có thành thêm ngày/giờ sử dụng Tool ngay lập tức."""
        if not self.authenticated:
            return False, "Vui lòng đăng nhập tài khoản trước!"
        comm_bal = float((self.user or {}).get("commissionBalance", 0.0) or 0.0)
        if comm_bal < 0.5:
            return (
                False,
                f"Cần tối thiểu $0.50 hoa hồng để quy đổi thêm thời gian sử dụng Tool (hiện có ${comm_bal:.2f}).\n"
                "Hãy gửi Link mời cho bạn bè — mỗi khi người mới mua gói hệ thống sẽ tự cộng ngay 15% vào quỹ gia hạn của bạn!",
            )
        if not self.is_online_mode:
            cur_tier = str((self.subscription or {}).get("tier", "BASIC")).upper()
            rate_per_day = (100.0 / 30.0) if cur_tier == "PRO" else (50.0 / 30.0)
            add_sec = max(3600, int(round((comm_bal / rate_per_day) * 86400)))
            now_utc = self._get_authoritative_utc_now()
            try:
                cur_exp = datetime.datetime.fromisoformat(str(self.subscription.get("expiresAt", "")).replace("Z", "+00:00"))
                if cur_exp.tzinfo is None:
                    cur_exp = cur_exp.replace(tzinfo=datetime.timezone.utc)
            except Exception:
                cur_exp = now_utc
            base_dt = cur_exp if cur_exp > now_utc else now_utc
            new_exp = (base_dt + datetime.timedelta(seconds=add_sec)).isoformat()
            self.user["commissionBalance"] = 0.0
            self.subscription["expiresAt"] = new_exp
            self.subscription["status"] = "ACTIVE"
            self.is_expired = False
            self.server_approved = True
            self.save_state_to_disk()
            add_days = round(add_sec / 86400.0, 2)
            return True, f"Đã dùng ${comm_bal:.2f} hoa hồng gia hạn thêm +{add_days} ngày sử dụng Tool thành công!"

        try:
            cur_tier = str((self.subscription or {}).get("tier", "")).upper()
            target_tier = "PRO" if cur_tier == "PRO" else "BASIC"
            resp = requests.post(
                f"{self.server_url}/api/v1/affiliate/extend-time",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"targetTier": target_tier},
                timeout=8,
            )
            body = resp.json()
            if resp.status_code != 200:
                return False, str(body.get("error") or f"Gia hạn bằng hoa hồng thất bại (HTTP {resp.status_code}).")
            if body.get("token"):
                self.token = str(body["token"])
            if "commissionBalance" in body:
                self.user["commissionBalance"] = float(body["commissionBalance"])
            if "usdBalance" in body:
                self.user["usdBalance"] = float(body["usdBalance"])
            if body.get("subscription"):
                self.subscription = dict(body["subscription"])
            tc = dict(body.get("timeCheck") or {})
            if tc.get("serverTimeIso"):
                self._update_server_clock_offset(str(tc["serverTimeIso"]))
            self.is_expired = bool(tc.get("isExpired", self._is_subscription_expired(self.subscription)))
            self.server_approved = not self.is_expired
            self.last_ping_ok = True
            self.lease_expires_ts = (time.time() + OFFLINE_LEASE_GRACE_SECONDS) if not self.is_expired else 0.0
            self.save_state_to_disk()
            return True, str(body.get("message") or "Đã dùng hoa hồng gia hạn thêm thời gian sử dụng Tool!")
        except Exception as exc:
            return False, f"Lỗi kết nối Web Server khi gia hạn bằng hoa hồng: {exc}"

    def convert_affiliate_commission_to_wallet(self, amount_usd: float = 0.0) -> Tuple[bool, str]:
        """Gộp 1:1 số dư Hoa hồng Affiliate sang Ví Gia Hạn Tool ngay bên trong Tool Desktop."""
        if not self.authenticated:
            return False, "Vui lòng đăng nhập tài khoản trước!"
        comm_bal = float((self.user or {}).get("commissionBalance", 0.0) or 0.0)
        amt = float(amount_usd) if amount_usd > 0 else comm_bal
        if amt < 0.5:
            return False, f"Số dư hoa hồng tối thiểu để gộp là $0.50 (hiện có ${comm_bal:.2f})."
        if not self.is_online_mode:
            self.user["commissionBalance"] = round(max(0.0, comm_bal - amt), 2)
            self.user["usdBalance"] = round(float(self.user.get("usdBalance", 0.0) or 0.0) + amt, 2)
            self.save_state_to_disk()
            return True, f"Đã quy đổi ${amt:.2f} hoa hồng sang Ví USD thành công!"
        try:
            resp = requests.post(
                f"{self.server_url}/api/v1/affiliate/convert",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"amountUsd": round(amt, 2)},
                timeout=8,
            )
            body = resp.json()
            if resp.status_code != 200:
                return False, str(body.get("error") or f"Quy đổi thất bại (HTTP {resp.status_code}).")
            if body.get("token"):
                self.token = str(body["token"])
            if "usdBalance" in body:
                self.user["usdBalance"] = float(body["usdBalance"])
            if "commissionBalance" in body:
                self.user["commissionBalance"] = float(body["commissionBalance"])
            self.save_state_to_disk()
            return True, str(body.get("message") or f"Đã quy đổi ${amt:.2f} hoa hồng sang Ví USD!")
        except Exception as exc:
            return False, f"Lỗi kết nối Web Server khi quy đổi hoa hồng: {exc}"

    def get_web_portal_url(self, path: str = "/dashboard?tab=wallet") -> str:
        """Trả về địa chỉ giao diện Web Gia Hạn (tự động ánh xạ API localhost:4000 -> Web Frontend localhost:5173)."""
        srv = self.server_url.strip().rstrip("/")
        if not self.is_online_mode or "localhost:4000" in srv or "127.0.0.1:4000" in srv:
            base = "http://localhost:5173"
        else:
            base = srv
        if not path.startswith("/"):
            path = "/" + path
        return f"{base}{path}"

    def _get_authoritative_utc_now(self) -> datetime.datetime:
        """Lấy giờ UTC chuẩn đã cộng độ lệch đồng hồ của Web Server (chống chỉnh lùi giờ máy tính Windows!)."""
        return datetime.datetime.fromtimestamp(
            time.time() + float(self.server_clock_offset_sec),
            tz=datetime.timezone.utc,
        )

    def _update_server_clock_offset(self, server_time_iso: str):
        s = str(server_time_iso or "").strip()
        if not s:
            return
        try:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            self.last_server_time_iso = s
            self.server_clock_offset_sec = float(dt.timestamp() - time.time())
        except Exception:
            pass

    def normalize_server_url(self, raw_url: str) -> str:
        u = str(raw_url or "").strip()
        if not u or u.upper() == "OFFLINE":
            if REQUIRE_ONLINE_SERVER_ONLY:
                return DEFAULT_PRODUCTION_SERVER_URL.strip().rstrip("/") or "http://localhost:4000"
            return "OFFLINE"
        if not u.startswith(("http://", "https://")):
            u = "http://" + u if ("localhost" in u or "127.0.0.1" in u) else "https://" + u
        return u.rstrip("/")

    def _load_state_from_disk(self):
        if not os.path.exists(AUTH_SESSION_FILE):
            return
        try:
            with open(AUTH_SESSION_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_srv = self.normalize_server_url(data.get("server_url", self.server_url))
            if not data.get("migrated_prod_v28") and (
                "localhost:4000" in loaded_srv.lower() or "127.0.0.1:4000" in loaded_srv.lower()
            ):
                loaded_srv = self.normalize_server_url(DEFAULT_PRODUCTION_SERVER_URL)
            self.server_url = loaded_srv
            self.ping_schedule_mode = str(data.get("ping_schedule_mode", "HOURLY") or "HOURLY").upper()
            self.remember_me = bool(data.get("remember_me", True))
            self.auto_login = bool(data.get("auto_login", True))
            self.saved_email = str(data.get("saved_email", "") or "")
            self.device_trial_anchor_iso = str(data.get("device_trial_anchor_iso", "") or "")
            self.f1_count = int(data.get("f1_count", 0) or 0)
            self.server_clock_offset_sec = float(data.get("server_clock_offset_sec", 0.0) or 0.0)
            if self.remember_me:
                self.token = str(data.get("token", "") or "")
                self.user = dict(data.get("user") or {})
                self.subscription = dict(data.get("subscription") or {})
                if not PINNED_ED25519_PUBLIC_KEY_PEM and data.get("server_ed25519_pub_pem"):
                    self.server_ed25519_pub_pem = str(data.get("server_ed25519_pub_pem"))
            custom_locals = data.get("local_accounts")
            if isinstance(custom_locals, list) and custom_locals:
                legacy_demos = {"trial@aurafx.vn", "expired@aurafx.vn", "demo@aurafx.vn", "trader.gold@gmail.com"}
                cleaned_locals = [
                    a for a in custom_locals
                    if isinstance(a, dict) and str(a.get("email", "")).lower() not in legacy_demos
                ]
                existing_emails = {a["email"] for a in cleaned_locals if "email" in a}
                merged = list(cleaned_locals)
                for seed in _default_offline_accounts():
                    if seed["email"] not in existing_emails:
                        merged.append(seed)
                self.local_accounts = merged
        except Exception:
            pass

    def save_state_to_disk(self):
        payload = {
            "migrated_prod_v28": True,
            "server_url": self.server_url,
            "ping_schedule_mode": self.ping_schedule_mode,
            "remember_me": self.remember_me,
            "auto_login": self.auto_login,
            "saved_email": self.user.get("email") or self.saved_email,
            "device_trial_anchor_iso": self.device_trial_anchor_iso,
            "f1_count": int(self.f1_count),
            "server_clock_offset_sec": round(float(self.server_clock_offset_sec), 3),
            "token": self.token if self.remember_me else "",
            "user": self.user if self.remember_me else {},
            "subscription": self.subscription if self.remember_me else {},
            "server_ed25519_pub_pem": self.server_ed25519_pub_pem if self.remember_me else "",
            "local_accounts": self.local_accounts,
        }
        try:
            with open(AUTH_SESSION_FILE, "w", encoding="utf-8") as wf:
                json.dump(payload, wf, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def prepare_saved_session_on_boot(self):
        """Nạp tức thì phiên đã lưu trên đĩa (< 1ms, không chặn mở App); việc Ping xác thực Web chạy ở luồng ngầm ngay sau khi mở UI."""
        if self.remember_me and self.auto_login and self.token and self.user.get("email"):
            self.authenticated = True
            self.is_expired = self._is_subscription_expired(self.subscription)
            if not self.is_online_mode:
                self.server_approved = not self.is_expired
                self.last_ping_ok = True
                self.last_status_message = (
                    "⛔ Gói nội bộ đã hết hạn — Vui lòng gia hạn!"
                    if self.is_expired
                    else "Phiên Nội Bộ (Đang hoạt động)"
                )
            else:
                # Ở chế độ Online: tạm áp dụng trạng thái hạn gần nhất và lập tức Ping lên Web Server khi cửa sổ vừa mở!
                self.server_approved = not self.is_expired
                self.lease_expires_ts = time.time() + 120 if not self.is_expired else 0.0
                self.last_status_message = "⏳ Đang đồng bộ kiểm tra hạn dùng với Web Server..."
        else:
            self.authenticated = False
            self.server_approved = False

    def _is_subscription_expired(self, sub: Dict) -> bool:
        if not sub:
            return True
        if str(sub.get("status", "ACTIVE")).strip().upper() == "EXPIRED":
            exp_chk = str(sub.get("expiresAt", "") or "").strip()
            if not exp_chk:
                return True
        exp_str = str(sub.get("expiresAt", "") or "").strip()
        if not exp_str:
            return False
        try:
            clean = exp_str.replace("Z", "+00:00")
            exp_dt = datetime.datetime.fromisoformat(clean)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
            return exp_dt <= self._get_authoritative_utc_now()
        except Exception:
            return False

    def get_remaining_seconds(self) -> int:
        exp_str = str((self.subscription or {}).get("expiresAt", "") or "").strip()
        if not exp_str:
            return 0
        try:
            clean = exp_str.replace("Z", "+00:00")
            exp_dt = datetime.datetime.fromisoformat(clean)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
            return max(0, int((exp_dt - self._get_authoritative_utc_now()).total_seconds()))
        except Exception:
            return 0

    def get_remaining_days_text(self) -> str:
        if not self.authenticated:
            return "Chưa đăng nhập"
        rem_sec = self.get_remaining_seconds()
        if rem_sec <= 0 or self._is_subscription_expired(self.subscription):
            return "ĐÃ HẾT HẠN (0 ngày)"
        days = rem_sec // 86400
        hours = (rem_sec % 86400) // 3600
        mins = (rem_sec % 3600) // 60
        if days > 0:
            return f"Còn {days} ngày {hours} giờ"
        if hours > 0:
            return f"Còn {hours} giờ {mins} phút"
        return f"Còn {max(1, mins)} phút"

    def get_entitlements(self) -> Dict:
        ent = dict((self.subscription or {}).get("entitlements") or {})
        tier = str((self.subscription or {}).get("tier", "FREE") or "FREE").upper()
        if not self.authenticated:
            tier = "GUEST"
        return {
            "allowRealAccount": bool(ent.get("allowRealAccount", tier in ("BASIC", "PRO"))),
            "allowDemoAccount": bool(ent.get("allowDemoAccount", self.authenticated and not self.is_expired)),
            "maxLotSize": ent.get("maxLotSize", 0.01 if tier == "FREE" else (0.50 if tier == "BASIC" else None)),
            "tier": tier,
            "planCode": str((self.subscription or {}).get("planCode", "FREE")),
            "planName": str((self.subscription or {}).get("planName", "Chưa kích hoạt")),
            "licenseKey": str((self.subscription or {}).get("licenseKey", "")),
        }

    def get_feature_access_matrix(self) -> Dict:
        """
        Ma trận Phân Quyền Tính Năng Giao Diện (UI Feature Gate Matrix) theo từng Gói Bản Quyền / Gia Hạn:
        - GUEST: Chưa đăng nhập (Mở phần mềm bình thường, khóa tính năng chạy, mời đăng nhập / nhận 7 ngày dùng thử).
        - EXPIRED: Đã hết hạn 7 ngày dùng thử hoặc hết hạn gói (Khóa tính năng chạy, hướng dẫn gia hạn BASIC / PRO trên Web).
        - TRIAL_7D (FREE): 7 ngày dùng thử — mở Backtest cơ bản (<=30 ngày, 2 mã) & Auto-Trade MT5 Demo (Max 0.01 Lot).
        - BASIC: Đã gia hạn BASIC — mở MT5 Real (Max 0.5–1.0 Lot), tối đa 5 mã FX/Vàng, Lá chắn Tin Đỏ, Backtest 1 Năm.
        - PRO: Đã gia hạn PRO VIP — mở khóa 100% không giới hạn (Siêu AI 18D, Đua Top 7 PP, Train 10 Năm, Chỉ Số Mỹ, Trade Quỹ Prop Firm).
        """
        if not self.authenticated:
            return {
                "state": "GUEST",
                "badge_text": "🔒 CHƯA ĐĂNG NHẬP (Tặng 7 Ngày Dùng Thử)",
                "banner_color": "#4c1d95",
                "border_color": "#a855f7",
                "active_valid": False,
                "can_backtest_single": False,
                "can_tournament_ai": False,
                "can_deep_train_18d": False,
                "max_backtest_days": 0,
                "max_symbols": 0,
                "allow_indices_crypto": False,
                "allow_ai_super_method": False,
                "allow_auto_trade_demo": False,
                "allow_auto_trade_real": False,
                "allow_news_shield": False,
                "allow_prop_firm": False,
                "max_lot": 0.0,
                "summary_vn": "Hãy đăng nhập hoặc đăng ký ngay tại Tab [🔐 4. Tài Khoản & Gói Gia Hạn] để nhận 7 Ngày Dùng Thử miễn phí!",
            }

        expired_now = self._is_subscription_expired(self.subscription) or (
            self.is_online_mode and not self.server_approved and self.is_expired
        )
        self.is_expired = expired_now
        tier = str((self.subscription or {}).get("tier", "FREE") or "FREE").upper()
        plan_name = str((self.subscription or {}).get("planName", tier) or tier)
        ent = dict((self.subscription or {}).get("entitlements") or {})
        rem_txt = self.get_remaining_days_text()

        if expired_now or not self.server_approved:
            reason_lbl = (
                f"⛔ GÓI [{plan_name.upper()}] ĐÃ HẾT HẠN — CẦN GIA HẠN ĐỂ DÙNG TIẾP"
                if expired_now
                else f"⏳ ĐANG CHỜ XÁC THỰC WEB SERVER ({plan_name})"
            )
            return {
                "state": "EXPIRED" if expired_now else "LOCKED_WAIT",
                "badge_text": reason_lbl,
                "banner_color": "#450a0a" if expired_now else "#422006",
                "border_color": "#ef4444" if expired_now else "#f59e0b",
                "active_valid": False,
                "can_backtest_single": False,
                "can_tournament_ai": False,
                "can_deep_train_18d": False,
                "max_backtest_days": 0,
                "max_symbols": 0,
                "allow_indices_crypto": False,
                "allow_ai_super_method": False,
                "allow_auto_trade_demo": False,
                "allow_auto_trade_real": False,
                "allow_news_shield": False,
                "allow_prop_firm": False,
                "max_lot": 0.0,
                "summary_vn": (
                    f"Thời hạn sử dụng gói [{plan_name}] đã kết thúc theo giờ chuẩn Web Server. "
                    "Vui lòng bấm [🌐 Gia Hạn Trên Web] (BASIC hoặc PRO) rồi bấm [🔄 Kiểm Tra Mở Khóa]!"
                    if expired_now
                    else f"Chưa nhận được phản hồi đồng ý từ Web Server: {self.last_status_message}"
                ),
            }

        if tier == "FREE":
            max_lot_f = float(ent.get("maxLotSize") or 0.01)
            return {
                "state": "TRIAL_7D",
                "badge_text": f"🎁 DÙNG THỬ 7 NGÀY ({rem_txt} • Demo 0.01 Lot)",
                "banner_color": "#083344",
                "border_color": "#06b6d4",
                "active_valid": True,
                "can_backtest_single": True,
                "can_tournament_ai": False,
                "can_deep_train_18d": False,
                "max_backtest_days": 30,
                "max_symbols": 2,
                "allow_indices_crypto": False,
                "allow_ai_super_method": False,
                "allow_auto_trade_demo": True,
                "allow_auto_trade_real": False,
                "allow_news_shield": False,
                "allow_prop_firm": False,
                "max_lot": max_lot_f,
                "summary_vn": (
                    f"Đang kích hoạt 7 Ngày Dùng Thử ({rem_txt}): Mở Backtest cơ bản (≤30 ngày, tối đa 2 cặp FX/Vàng) "
                    "& Auto-Trade MT5 Demo (Max 0.01 Lot). Gia hạn BASIC để đánh Real hoặc PRO để mở khóa Full Siêu AI 18D & Trade Quỹ!"
                ),
            }

        if tier == "BASIC":
            max_lot_b = float(ent.get("maxLotSize") or 0.50)
            p_code = str((self.subscription or {}).get("planCode", "B1")).upper()
            max_syms_b = 5 if p_code == "B12" else 3
            return {
                "state": "BASIC",
                "badge_text": f"⚡ GÓI {plan_name.upper()} ({rem_txt} • Real {max_lot_b:.2f} Lot)",
                "banner_color": "#0c4a6e",
                "border_color": "#38bdf8",
                "active_valid": True,
                "can_backtest_single": True,
                "can_tournament_ai": False,
                "can_deep_train_18d": False,
                "max_backtest_days": 365,
                "max_symbols": max_syms_b,
                "allow_indices_crypto": False,
                "allow_ai_super_method": False,
                "allow_auto_trade_demo": True,
                "allow_auto_trade_real": True,
                "allow_news_shield": True,
                "allow_prop_firm": False,
                "max_lot": max_lot_b,
                "summary_vn": (
                    f"Gói {plan_name} ({rem_txt}): Đã mở MT5 Real (Max {max_lot_b:.2f} Lot), tối đa {max_syms_b} cặp FX/Vàng, "
                    "Lá chắn Tin Đỏ & Backtest 1 Năm. Nâng cấp PRO VIP để mở khóa Siêu AI 18D, Đua Top 7 PP, Chỉ Số Mỹ & Luật Trade Quỹ!"
                ),
            }

        # Gói PRO VIP (hoặc ADMIN) -> Mở khóa 100% toàn bộ tính năng đỉnh cao
        return {
            "state": "PRO",
            "badge_text": f"👑 {plan_name.upper()} ({rem_txt} • FULL VIP 100%)",
            "banner_color": "#052e16",
            "border_color": "#22c55e",
            "active_valid": True,
            "can_backtest_single": True,
            "can_tournament_ai": True,
            "can_deep_train_18d": True,
            "max_backtest_days": 3650,
            "max_symbols": 99,
            "allow_indices_crypto": True,
            "allow_ai_super_method": True,
            "allow_auto_trade_demo": True,
            "allow_auto_trade_real": True,
            "allow_news_shield": True,
            "allow_prop_firm": True,
            "max_lot": ent.get("maxLotSize", None),
            "summary_vn": (
                f"Gói {plan_name} ({rem_txt}): Đã mở khóa 100% toàn bộ tính năng VIP — Siêu AI 18D LightGBM+PyTorch, "
                "Đua Top 7 Chiến Thuật Đa Khung, Chỉ Số Mỹ (US30/NAS100/US500), Không giới hạn Lot & Bảo Vệ Trade Quỹ Prop Firm!"
            ),
        }

    def login(
        self,
        email: str,
        password: str,
        server_url: str,
        remember_me: bool = True,
        auto_login: bool = False,
        ref_code: str = "",
    ) -> Tuple[bool, str]:
        clean_email = str(email or "").strip().lower()
        clean_pw = str(password or "")
        if not clean_email or not clean_pw:
            return False, "Vui lòng nhập đầy đủ Email và Mật khẩu!"

        self.server_url = self.normalize_server_url(server_url)
        self.remember_me = bool(remember_me)
        self.auto_login = bool(auto_login and remember_me)
        self.saved_email = clean_email

        if not self.is_online_mode:
            acc = next((u for u in self.local_accounts if u.get("email", "").lower() == clean_email), None)
            if not acc:
                if len(clean_pw) >= 6:
                    return self.register(
                        clean_email,
                        clean_pw,
                        clean_email.split("@")[0],
                        "",
                        "OFFLINE",
                        remember_me=remember_me,
                    )
                return False, "Mật khẩu phải có tối thiểu 6 ký tự!"
            if acc.get("passwordHash") != _hash_local_pw(clean_pw):
                return False, "Mật khẩu nội bộ không chính xác. Vui lòng kiểm tra lại!"
            self.token = f"offline_tok_{secrets.token_hex(12)}"
            self.user = {k: v for k, v in acc.items() if k not in ("passwordHash", "subscription")}
            self.subscription = dict(acc.get("subscription") or {})
            self.authenticated = True
            self.is_expired = self._is_subscription_expired(self.subscription)
            self.server_approved = not self.is_expired
            self.last_ping_ok = True
            self.last_ping_latency_ms = 1
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = time.time() + 365 * 86400 if not self.is_expired else 0.0
            self.last_status_message = (
                "⛔ Gói cước đã hết hạn — Vui lòng gia hạn để mở khóa tính năng!"
                if self.is_expired
                else f"Đang hoạt động ({self.subscription.get('planName', '')} • {self.get_remaining_days_text()})"
            )
            self.save_state_to_disk()
            if self.is_expired:
                return True, f"Đã đăng nhập ({self.user.get('fullName')}) — Gói hiện tại đã hết hạn, vui lòng gia hạn gói BASIC/PRO để mở khóa!"
            return True, f"Đăng nhập thành công ({self.user.get('fullName')} • {self.subscription.get('planName', '')})!"

        # CHẾ ĐỘ ONLINE SERVER: Gọi trực tiếp POST /api/v1/auth/login (Hỗ trợ 1-Click Tự tạo TK 7 ngày nếu chưa có)
        t0 = time.time()
        try:
            payload_login = {
                "email": clean_email,
                "password": clean_pw,
                "hwidHash": self.hwid_hash,
            }
            if ref_code and str(ref_code).strip():
                payload_login["refCode"] = str(ref_code).strip().upper()
            if self.device_trial_anchor_iso:
                payload_login["deviceTrialExpiresAt"] = self.device_trial_anchor_iso
            try:
                resp = requests.post(
                    f"{self.server_url}/api/v1/auth/login",
                    json=payload_login,
                    timeout=8,
                )
            except requests.ConnectionError:
                prod_fb = self.normalize_server_url(DEFAULT_PRODUCTION_SERVER_URL)
                if ("localhost" in self.server_url.lower() or "127.0.0.1" in self.server_url.lower()) and prod_fb:
                    self.server_url = prod_fb
                    self.save_state_to_disk()
                    t0 = time.time()
                    resp = requests.post(
                        f"{self.server_url}/api/v1/auth/login",
                        json=payload_login,
                        timeout=10,
                    )
                else:
                    raise
            latency_ms = int((time.time() - t0) * 1000)
            try:
                body = resp.json()
            except Exception:
                return False, f"Server ({self.server_url}) phản hồi không đúng định dạng API JSON (HTTP {resp.status_code})."

            if resp.status_code != 200:
                return False, str(body.get("error") or f"Đăng nhập thất bại (HTTP {resp.status_code}).")

            sub = dict(body.get("subscription") or {})
            tc = dict(body.get("timeCheck") or {})
            if tc.get("serverTimeIso"):
                self._update_server_clock_offset(str(tc["serverTimeIso"]))
            if not PINNED_ED25519_PUBLIC_KEY_PEM and body.get("ed25519PublicKey"):
                self.server_ed25519_pub_pem = str(body["ed25519PublicKey"])

            self.token = str(body.get("token") or "")
            self.user = dict(body.get("user") or {})
            self.subscription = sub
            if str(sub.get("planCode", "")).upper() == "FREE" and sub.get("expiresAt") and not self.device_trial_anchor_iso:
                self.device_trial_anchor_iso = str(sub["expiresAt"])
            self.authenticated = True
            self.is_expired = bool(tc.get("isExpired", self._is_subscription_expired(sub)))
            self.server_approved = not self.is_expired
            self.last_ping_ok = True
            self.last_ping_latency_ms = latency_ms
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = (time.time() + OFFLINE_LEASE_GRACE_SECONDS) if not self.is_expired else 0.0

            # Gửi ngay 1 lượt Ping đồng bộ thiết bị HWID lên Web Server để hiển thị trạng thái Desktop App trên Web Dashboard!
            self.ping_and_sync_server(mt5_summary=None, open_positions=None)
            self.save_state_to_disk()

            if self.is_expired:
                return (
                    True,
                    f"Đã đăng nhập tài khoản {clean_email}, nhưng gói [{sub.get('planName', '')}] đã hết hạn! "
                    "Hãy bấm [🌐 Gia Hạn Trên Web] để mở khóa tính năng.",
                )
            return True, f"Đăng nhập & đồng bộ Web Server thành công ({sub.get('planName', '')} • {self.get_remaining_days_text()})!"
        except requests.RequestException as exc:
            return (
                False,
                f"Không kết nối được tới Web Server: {self.server_url}\n"
                f"• Hãy kiểm tra Web Server đang chạy tại {self.server_url} (hoặc chọn Chế Độ Nội Bộ Dự Phòng).\n"
                f"Chi tiết: {exc}",
            )

    def register(
        self,
        email: str,
        password: str,
        full_name: str,
        ref_code: str,
        server_url: str,
        remember_me: bool = True,
    ) -> Tuple[bool, str]:
        clean_email = str(email or "").strip().lower()
        clean_pw = str(password or "")
        clean_name = str(full_name or "").strip() or clean_email.split("@")[0]
        if not clean_email or "@" not in clean_email or len(clean_pw) < 6:
            return False, "Vui lòng nhập Email hợp lệ và mật khẩu tối thiểu 6 ký tự!"

        self.server_url = self.normalize_server_url(server_url)
        self.remember_me = bool(remember_me)
        self.saved_email = clean_email

        if not self.is_online_mode:
            if any(u.get("email", "").lower() == clean_email for u in self.local_accounts):
                return False, "Email này đã tồn tại trên máy. Vui lòng chuyển sang chế độ Đăng Nhập!"
            exp_iso = (datetime.datetime.utcnow() + datetime.timedelta(days=7)).isoformat() + "Z"
            new_acc = {
                "id": f"usr_loc_{secrets.token_hex(4)}",
                "email": clean_email,
                "fullName": clean_name,
                "passwordHash": _hash_local_pw(clean_pw),
                "role": "USER",
                "refCode": f"FX{secrets.token_hex(2).upper()}",
                "usdBalance": 0.0,
                "subscription": {
                    "planCode": "FREE",
                    "tier": "FREE",
                    "planName": "Gói Dùng Thử 7 Ngày (Trial)",
                    "licenseKey": f"AURA-FREE-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}",
                    "expiresAt": exp_iso,
                    "status": "ACTIVE",
                    "entitlements": {
                        "allowRealAccount": False,
                        "allowDemoAccount": True,
                        "maxRealAccounts": 0,
                        "maxDemoAccounts": 1,
                        "maxLotSize": 0.01,
                        "newsFilter": False,
                        "dailyEquityGuard": False,
                    },
                },
            }
            self.local_accounts.append(new_acc)
            self.save_state_to_disk()
            return self.login(clean_email, clean_pw, "OFFLINE", remember_me=remember_me, auto_login=True)

        t0 = time.time()
        try:
            reg_payload = {
                "email": clean_email,
                "password": clean_pw,
                "fullName": clean_name,
                "refCode": str(ref_code or "").strip(),
                "hwidHash": self.hwid_hash,
            }
            if self.device_trial_anchor_iso:
                reg_payload["deviceTrialExpiresAt"] = self.device_trial_anchor_iso
            try:
                resp = requests.post(
                    f"{self.server_url}/api/v1/auth/register",
                    json=reg_payload,
                    timeout=8,
                )
            except requests.ConnectionError:
                prod_fb = self.normalize_server_url(DEFAULT_PRODUCTION_SERVER_URL)
                if ("localhost" in self.server_url.lower() or "127.0.0.1" in self.server_url.lower()) and prod_fb:
                    self.server_url = prod_fb
                    self.save_state_to_disk()
                    t0 = time.time()
                    resp = requests.post(
                        f"{self.server_url}/api/v1/auth/register",
                        json=reg_payload,
                        timeout=10,
                    )
                else:
                    raise
            latency_ms = int((time.time() - t0) * 1000)
            body = resp.json()
            if resp.status_code != 200:
                return False, str(body.get("error") or f"Đăng ký thất bại (HTTP {resp.status_code}).")
            tc = dict(body.get("timeCheck") or {})
            if tc.get("serverTimeIso"):
                self._update_server_clock_offset(str(tc["serverTimeIso"]))
            if not PINNED_ED25519_PUBLIC_KEY_PEM and body.get("ed25519PublicKey"):
                self.server_ed25519_pub_pem = str(body["ed25519PublicKey"])

            self.token = str(body.get("token") or "")
            self.user = dict(body.get("user") or {})
            self.subscription = dict(body.get("subscription") or {})
            if (
                str(self.subscription.get("planCode", "")).upper() == "FREE"
                and self.subscription.get("expiresAt")
                and not self.device_trial_anchor_iso
            ):
                self.device_trial_anchor_iso = str(self.subscription["expiresAt"])
            self.authenticated = True
            self.auto_login = True
            self.is_expired = bool(tc.get("isExpired", self._is_subscription_expired(self.subscription)))
            self.server_approved = not self.is_expired
            self.last_ping_ok = True
            self.last_ping_latency_ms = latency_ms
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = (time.time() + OFFLINE_LEASE_GRACE_SECONDS) if not self.is_expired else 0.0
            self.ping_and_sync_server(mt5_summary=None, open_positions=None)
            self.save_state_to_disk()
            if body.get("reusedDeviceTrial") and self.is_expired:
                return (
                    True,
                    "Thiết bị này đã sử dụng hết 7 ngày dùng thử miễn phí trước đó! Vui lòng gia hạn gói BASIC hoặc PRO trên Web để mở khóa.",
                )
            return True, f"🎁 Đã kích hoạt thành công 7 NGÀY DÙNG THỬ MIỄN PHÍ trên Web Server ({self.get_remaining_days_text()})!"
        except Exception as exc:
            return False, f"Không thể đăng ký tới Web Server ({self.server_url}): {exc}"

    def _hydrate_online_auth_payload(
        self,
        body: Dict,
        latency_ms: int = 0,
        remember_me: bool = True,
        auto_login: bool = True,
    ) -> Tuple[bool, str]:
        tc = dict(body.get("timeCheck") or {})
        if tc.get("serverTimeIso"):
            self._update_server_clock_offset(str(tc["serverTimeIso"]))
        if not PINNED_ED25519_PUBLIC_KEY_PEM and body.get("ed25519PublicKey"):
            self.server_ed25519_pub_pem = str(body["ed25519PublicKey"])

        self.remember_me = bool(remember_me)
        self.auto_login = bool(auto_login and remember_me)
        self.token = str(body.get("token") or "")
        self.user = dict(body.get("user") or {})
        if self.user.get("email"):
            self.saved_email = str(self.user["email"])
        self.subscription = dict(body.get("subscription") or {})
        self.authenticated = True
        self.is_expired = bool(tc.get("isExpired", self._is_subscription_expired(self.subscription)))
        self.server_approved = not self.is_expired
        self.last_ping_ok = True
        self.last_ping_latency_ms = int(latency_ms)
        self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
        self.lease_expires_ts = (time.time() + OFFLINE_LEASE_GRACE_SECONDS) if not self.is_expired else 0.0
        self.ping_and_sync_server(mt5_summary=None, open_positions=None)
        self.save_state_to_disk()

        if body.get("reusedDeviceTrial") and self.is_expired:
            return (
                True,
                "Thiết bị này đã sử dụng hết 7 ngày dùng thử miễn phí trước đó! Vui lòng gia hạn gói BASIC hoặc PRO trên Web để mở khóa.",
            )
        if self.is_expired:
            return (
                True,
                f"Đã đăng nhập tài khoản {self.user.get('email', '')}, nhưng gói [{self.subscription.get('planName', '')}] đã hết hạn! "
                "Hãy bấm [🌐 Gia Hạn Trên Web] để mở khóa tính năng.",
            )
        custom_msg = str(body.get("message") or "").strip()
        if custom_msg:
            return True, f"{custom_msg} ({self.get_remaining_days_text()})"
        return True, f"Đăng nhập & đồng bộ Web Server thành công ({self.subscription.get('planName', '')} • {self.get_remaining_days_text()})!"

    def fetch_providers_config(self, server_url: str = "") -> Dict:
        """Kiểm tra Server đã gắn cấu hình Google OAuth / Gmail SMTP chưa để tự động ẩn/hiện nút trên UI."""
        srv = self.normalize_server_url(server_url or self.server_url)
        if not srv or srv.upper() == "OFFLINE":
            return {"googleConfigured": False, "realMailConfigured": False}
        try:
            resp = requests.get(f"{srv}/api/v1/auth/providers-config", timeout=4)
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "googleConfigured": bool(data.get("googleConfigured") and data.get("googleClientId")),
                    "realMailConfigured": bool(data.get("realMailConfigured")),
                }
        except Exception:
            pass
        return {"googleConfigured": False, "realMailConfigured": False}

    def request_email_otp(self, email: str, server_url: str) -> Tuple[bool, str, str, str]:
        """Yêu cầu gửi Key xác nhận (AURA-XXXXXX + nút duyệt 1-Click) về Email."""
        clean_email = str(email or "").strip().lower()
        if not clean_email or "@" not in clean_email:
            return False, "Vui lòng nhập địa chỉ Email hợp lệ trước khi nhận Key xác nhận!", "", ""

        self.server_url = self.normalize_server_url(server_url)
        self.saved_email = clean_email

        if not self.is_online_mode:
            otp_local = f"{secrets.randbelow(900000) + 100000}"
            fmt_key = f"AURA-{otp_local}"
            self._offline_pending_otp = (clean_email, otp_local, time.time() + 600)
            return True, f"Chế độ Nội Bộ: Key xác nhận của bạn là {fmt_key}", fmt_key, ""

        try:
            resp = requests.post(
                f"{self.server_url}/api/v1/auth/email-otp/request",
                json={
                    "email": clean_email,
                    "purpose": "LOGIN",
                    "createHandoff": True,
                    "hwidHash": self.hwid_hash,
                },
                timeout=12,
            )
            body = resp.json()
            if resp.status_code != 200:
                return False, str(body.get("error") or f"Không thể gửi Key (HTTP {resp.status_code})."), "", ""
            dev_key = str(body.get("devFormattedKeyPreview") or body.get("devOtpPreview") or "").strip()
            handoff_code = str(body.get("handoffCode") or "").strip()
            msg = str(body.get("message") or f"Đã gửi Key xác nhận tới {clean_email}!")
            return True, msg, dev_key, handoff_code
        except Exception as exc:
            return False, f"Không kết nối được tới Web Server ({self.server_url}): {exc}", "", ""

    def verify_email_otp(
        self,
        email: str,
        otp_code: str,
        server_url: str,
        ref_code: str = "",
        remember_me: bool = True,
    ) -> Tuple[bool, str]:
        """Xác thực Key gửi tới Email (chấp nhận cả AURA-123456 hoặc 6 số 123456)."""
        clean_email = str(email or "").strip().lower()
        clean_otp = "".join(ch for ch in str(otp_code or "") if ch.isdigit())
        if not clean_email or "@" not in clean_email or len(clean_otp) < 6:
            return False, "Vui lòng nhập đúng Email và Key xác nhận (ví dụ AURA-123456)!"

        self.server_url = self.normalize_server_url(server_url)
        if not self.is_online_mode:
            pend = getattr(self, "_offline_pending_otp", None)
            if not pend or pend[0] != clean_email or time.time() > pend[2]:
                return False, "Key nội bộ chưa được tạo hoặc đã hết hạn. Hãy bấm [📨 Gửi Key Đến Mail]!"
            if pend[1] != clean_otp:
                return False, "Key xác nhận không chính xác!"
            self._offline_pending_otp = None
            found = next((u for u in self.local_accounts if u.get("email", "").lower() == clean_email), None)
            if not found:
                return self.register(clean_email, secrets.token_hex(6), clean_email.split("@")[0], ref_code, "OFFLINE", remember_me=remember_me)
            self.user = {k: v for k, v in found.items() if k != "passwordHash"}
            self.subscription = dict(found.get("subscription") or {})
            self.token = f"offline_otp_{secrets.token_hex(12)}"
            self.authenticated = True
            self.is_expired = self._is_subscription_expired(self.subscription)
            self.server_approved = not self.is_expired
            self.save_state_to_disk()
            return True, f"Xác nhận Key Email thành công ({clean_email})!"

        t0 = time.time()
        try:
            resp = requests.post(
                f"{self.server_url}/api/v1/auth/email-otp/verify",
                json={
                    "email": clean_email,
                    "otpCode": str(otp_code or "").strip(),
                    "refCode": str(ref_code or "").strip(),
                    "hwidHash": self.hwid_hash,
                },
                timeout=10,
            )
            lat = int((time.time() - t0) * 1000)
            body = resp.json()
            if resp.status_code != 200:
                return False, str(body.get("error") or f"Xác thực Key thất bại (HTTP {resp.status_code}).")
            return self._hydrate_online_auth_payload(body, latency_ms=lat, remember_me=remember_me, auto_login=remember_me)
        except Exception as exc:
            return False, f"Lỗi xác thực Key với Web Server ({self.server_url}): {exc}"

    def start_desktop_browser_handoff(
        self,
        server_url: str,
        provider: str = "google",
        require_email_key: bool = False,
    ) -> Tuple[bool, str, str]:
        """Khởi tạo phiên mở thẳng Form Chọn Tài Khoản Google trên trình duyệt và đồng bộ ngược về Desktop App."""
        self.server_url = self.normalize_server_url(server_url)
        if not self.is_online_mode:
            return (
                False,
                "",
                "Đăng nhập bằng Google yêu cầu chọn Máy chủ Web Online (ví dụ http://localhost:4000 hoặc Domain Server)!",
            )
        try:
            resp = requests.post(
                f"{self.server_url}/api/v1/auth/desktop-handoff/start",
                json={
                    "hwidHash": self.hwid_hash,
                    "provider": provider,
                    "requireEmailKey": bool(require_email_key),
                },
                timeout=8,
            )
            body = resp.json()
            if resp.status_code != 200 or not body.get("code"):
                return False, "", str(body.get("error") or "Không tạo được phiên kết nối đăng nhập trình duyệt.")
            code = str(body["code"])
            rk_flag = "1" if require_email_key else "0"
            auth_url = f"{self.server_url}/api/v1/auth/google/start?desktop_auth={code}&require_key={rk_flag}"
            return True, code, auth_url
        except Exception as exc:
            return False, "", f"Không kết nối được tới Web Server ({self.server_url}): {exc}"

    def poll_desktop_browser_handoff(self, code: str, remember_me: bool = True) -> Tuple[str, str]:
        """Kiểm tra trạng thái hoàn tất đăng nhập Google từ trình duyệt (PENDING / COMPLETED / EXPIRED)."""
        if not self.is_online_mode or not code:
            return "EXPIRED", "Phiên kết nối không hợp lệ."
        t0 = time.time()
        try:
            resp = requests.get(
                f"{self.server_url}/api/v1/auth/desktop-handoff/poll/{code}",
                timeout=7,
            )
            lat = int((time.time() - t0) * 1000)
            body = resp.json()
            if resp.status_code == 404 or body.get("status") == "EXPIRED":
                return "EXPIRED", str(body.get("error") or "Phiên chờ đăng nhập trình duyệt đã hết hạn.")
            if body.get("status") != "COMPLETED":
                return "PENDING", ""
            _ok, msg = self._hydrate_online_auth_payload(
                body,
                latency_ms=lat,
                remember_me=remember_me,
                auto_login=remember_me,
            )
            return "COMPLETED", msg
        except Exception as exc:
            return "PENDING", str(exc)

    def try_auto_resume_session(self) -> Tuple[bool, str]:
        """Khôi phục phiên tự động nếu người dùng bật [Tự động đăng nhập lần sau] và Server xác nhận hợp lệ."""
        if not (self.remember_me and self.auto_login and self.token and self.user.get("email")):
            return False, "Chưa bật tự động đăng nhập."
        if not self.is_online_mode:
            self.authenticated = True
            self.server_approved = True
            self.last_ping_ok = True
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = time.time() + 365 * 86400
            self.last_status_message = "Phiên Nội Bộ (Chờ cấu hình Server)"
            return True, "Đã khôi phục phiên đăng nhập nội bộ."

        res = self.ping_and_sync_server(mt5_summary=None, open_positions=None)
        if res["approved"]:
            self.authenticated = True
            return True, "Đã xác thực phiên đăng nhập với Server thành công!"
        return False, res.get("message", "Phiên đăng nhập cũ đã hết hạn.")

    def logout(self):
        self.authenticated = False
        self.server_approved = False
        self.is_expired = False
        self.token = ""
        self.user = {}
        self.subscription = {}
        self.auto_login = False
        self.mt5_sync_warning = ""
        self.last_status_message = "Chưa đăng nhập — Đăng nhập hoặc Đăng ký nhận 7 Ngày Dùng Thử!"
        self.save_state_to_disk()

    def _fetch_me_profile(self) -> Tuple[bool, int, str]:
        if not self.is_online_mode or not self.token:
            return False, 0, "No online token"
        t0 = time.time()
        resp = requests.get(
            f"{self.server_url}/api/v1/auth/me",
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=7,
        )
        lat = int((time.time() - t0) * 1000)
        if resp.status_code in (401, 403):
            try:
                err = resp.json().get("error", "Phiên đăng nhập không còn hiệu lực.")
            except Exception:
                err = "Phiên đăng nhập không còn hiệu lực."
            return False, resp.status_code, str(err)
        resp.raise_for_status()
        data = resp.json()
        if data.get("token"):
            self.token = str(data["token"])
        if data.get("user"):
            self.user = dict(data["user"])
        if data.get("subscription"):
            self.subscription = dict(data["subscription"])
        tc = data.get("timeCheck") or {}
        if tc.get("serverTimeIso"):
            self._update_server_clock_offset(str(tc["serverTimeIso"]))
        if isinstance(data.get("f1List"), list):
            self.f1_count = len(data["f1List"])
        if isinstance(data.get("mt5Bindings"), list):
            self.mt5_bindings = list(data["mt5Bindings"])
        if not PINNED_ED25519_PUBLIC_KEY_PEM and data.get("ed25519PublicKey"):
            self.server_ed25519_pub_pem = str(data["ed25519PublicKey"])
        self.last_ping_latency_ms = lat
        return True, 200, "OK"

    def ping_and_sync_server(
        self,
        mt5_summary: Optional[Dict] = None,
        open_positions: Optional[List[Dict]] = None,
    ) -> Dict:
        """
        Ping Hàng Giờ / Hàng Ngày / Tức Thì lên Web Server (`/api/v1/bot/app-ping` ký số Ed25519):
        - Đối chiếu giờ chuẩn UTC của Web Server với thời hạn 7 ngày dùng thử hoặc gói gia hạn BASIC / PRO.
        - Nếu đã hết hạn -> `approved = False`, `is_expired = True` (App tự động khóa các tính năng giao dịch và mở bảng hướng dẫn gia hạn!).
        - Nếu người dùng vừa gia hạn trên Web xong -> mở khóa tức thì toàn bộ tính năng tương ứng với gói mới!
        """
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        if not self.authenticated:
            self.server_approved = False
            self.last_ping_ok = False
            self.last_status_message = "Chưa đăng nhập tài khoản trong Tool"
            return {
                "approved": False,
                "is_expired": False,
                "unauthenticated": True,
                "hard_denied": False,
                "mode": "GUEST",
                "latency_ms": 0,
                "message": self.last_status_message,
                "entitlements": self.get_entitlements(),
            }

        if not self.is_online_mode:
            self.is_expired = self._is_subscription_expired(self.subscription)
            self.server_approved = not self.is_expired
            self.last_ping_ok = True
            self.last_ping_time_str = now_str
            self.last_status_message = (
                f"⛔ Gói nội bộ [{self.subscription.get('planName', '')}] đã hết hạn — Vui lòng gia hạn!"
                if self.is_expired
                else f"🟢 Chế độ Nội Bộ ({self.subscription.get('planName', '')} • {self.get_remaining_days_text()})"
            )
            return {
                "approved": self.server_approved,
                "is_expired": self.is_expired,
                "hard_denied": self.is_expired,
                "mode": "OFFLINE",
                "latency_ms": 1,
                "message": self.last_status_message,
                "entitlements": self.get_entitlements(),
            }

        if not self.token:
            self.authenticated = False
            self.server_approved = False
            self.last_ping_ok = False
            return {
                "approved": False,
                "is_expired": False,
                "unauthenticated": True,
                "hard_denied": True,
                "mode": "ONLINE",
                "latency_ms": 0,
                "message": "Chưa có phiên đăng nhập hợp lệ. Vui lòng đăng nhập trong Tab Tài Khoản!",
                "entitlements": self.get_entitlements(),
            }

        nonce = secrets.token_hex(12)
        mt5_payload = None
        formatted_pos = []
        if mt5_summary and int(mt5_summary.get("login", 0) or 0) > 0:
            srv_name = str(mt5_summary.get("server", "") or "")
            trade_mode_int = int(mt5_summary.get("trade_mode", 2))
            is_demo = (trade_mode_int == 0) or any(k in srv_name.upper() for k in ("DEMO", "TRIAL", "PRACTICE"))
            mt5_payload = {
                "login": str(mt5_summary["login"]).strip(),
                "server": srv_name,
                "accountMode": "DEMO" if is_demo else "REAL",
                "balance": float(mt5_summary.get("balance", 0.0)),
                "equity": float(mt5_summary.get("equity", 0.0)),
                "profit": float(mt5_summary.get("profit", 0.0)),
                "todayProfit": float(mt5_summary.get("today_profit", mt5_summary.get("profit", 0.0))),
            }
            for p in (open_positions or []):
                formatted_pos.append(
                    {
                        "ticket": int(p.get("ticket", 0)),
                        "symbol": str(p.get("symbol", "")),
                        "side": "BUY" if str(p.get("type", "BUY")).upper() == "BUY" else "SELL",
                        "lots": float(p.get("volume", 0.01)),
                        "openPrice": float(p.get("price_open", 0.0)),
                        "currentPrice": float(p.get("price_current", 0.0)),
                        "sl": float(p.get("sl", 0.0)),
                        "tp": float(p.get("tp", 0.0)),
                        "profitUsd": float(p.get("profit", 0.0)),
                        "strategy": "APEX_AI_18D",
                        "openedAt": now_str,
                    }
                )

        try:
            t_p = time.time()
            p_resp = requests.post(
                f"{self.server_url}/api/v1/bot/app-ping",
                headers={"Authorization": f"Bearer {self.token}"},
                json={
                    "licenseKey": str(self.subscription.get("licenseKey", "") or ""),
                    "hwidHash": self.hwid_hash,
                    "deviceLabel": f"{platform.node()} (Windows)",
                    "appVersion": "2.7",
                    "pingSchedule": self.ping_schedule_mode,
                    "nonce": nonce,
                    "mt5Summary": mt5_payload,
                    "openPositions": formatted_pos,
                },
                timeout=8,
            )
            self.last_ping_latency_ms = int((time.time() - t_p) * 1000)

            # Fallback tương thích ngược nếu kết nối vào bản Server cũ chưa có /api/v1/bot/app-ping
            if p_resp.status_code == 404:
                ok_me, _code_me, msg_me = self._fetch_me_profile()
                if not ok_me:
                    self.server_approved = False
                    self.last_ping_ok = False
                    self.last_status_message = f"⛔ Server từ chối: {msg_me}"
                    return {
                        "approved": False,
                        "is_expired": False,
                        "hard_denied": True,
                        "mode": "ONLINE",
                        "latency_ms": self.last_ping_latency_ms,
                        "message": msg_me,
                        "entitlements": self.get_entitlements(),
                    }
                self.is_expired = self._is_subscription_expired(self.subscription)
                self.server_approved = not self.is_expired
                self.last_ping_ok = True
                self.last_ping_time_str = now_str
                self.lease_expires_ts = (time.time() + OFFLINE_LEASE_GRACE_SECONDS) if self.server_approved else 0.0
                self.last_status_message = (
                    f"⛔ Gói {self.subscription.get('planName', '')} đã hết hạn trên Web!"
                    if self.is_expired
                    else f"🟢 Web Đồng Ý ({self.last_ping_latency_ms}ms • {self.get_remaining_days_text()})"
                )
                self.save_state_to_disk()
                return {
                    "approved": self.server_approved,
                    "is_expired": self.is_expired,
                    "hard_denied": self.is_expired,
                    "mode": "ONLINE",
                    "latency_ms": self.last_ping_latency_ms,
                    "message": self.last_status_message,
                    "entitlements": self.get_entitlements(),
                }

            body = p_resp.json()
            if p_resp.status_code == 401:
                self.authenticated = False
                self.server_approved = False
                self.last_ping_ok = False
                msg_401 = str(body.get("message") or body.get("error") or "Phiên đăng nhập không còn hiệu lực.")
                self.last_status_message = f"⛔ {msg_401}"
                self.save_state_to_disk()
                return {
                    "approved": False,
                    "is_expired": False,
                    "unauthenticated": True,
                    "hard_denied": True,
                    "mode": "ONLINE",
                    "latency_ms": self.last_ping_latency_ms,
                    "message": msg_401,
                    "entitlements": self.get_entitlements(),
                }

            if body.get("token"):
                self.token = str(body["token"])
            if "f1Count" in body:
                self.f1_count = int(body.get("f1Count") or 0)
            if body.get("user"):
                self.user = dict(body["user"])
            if body.get("subscription"):
                self.subscription = dict(body["subscription"])
            if not PINNED_ED25519_PUBLIC_KEY_PEM and body.get("ed25519PublicKey"):
                self.server_ed25519_pub_pem = str(body["ed25519PublicKey"])

            tc = dict(body.get("timeCheck") or {})
            if tc.get("serverTimeIso"):
                self._update_server_clock_offset(str(tc["serverTimeIso"]))

            signed_payload = dict(body.get("payload") or {})
            payload_raw = str(body.get("payloadRaw") or "")
            sig_b64 = str(body.get("signatureEd25519Base64") or "")

            if signed_payload.get("nonce") and signed_payload.get("nonce") != nonce:
                msg_n = "Phản hồi Ping từ Server không khớp Nonce chống giả mạo!"
                self.server_approved = False
                self.last_ping_ok = False
                self.last_status_message = f"⛔ {msg_n}"
                return {
                    "approved": False,
                    "is_expired": False,
                    "hard_denied": True,
                    "mode": "ONLINE",
                    "latency_ms": self.last_ping_latency_ms,
                    "message": msg_n,
                    "entitlements": self.get_entitlements(),
                }

            eff_pub_pem = PINNED_ED25519_PUBLIC_KEY_PEM or self.server_ed25519_pub_pem
            if eff_pub_pem and payload_raw and sig_b64:
                if not verify_ed25519_signature(eff_pub_pem, payload_raw.encode("utf-8"), sig_b64):
                    msg_sig = "Chữ ký số Ed25519 của Web Server không hợp lệ!"
                    self.server_approved = False
                    self.last_ping_ok = False
                    self.last_status_message = f"⛔ {msg_sig}"
                    return {
                        "approved": False,
                        "is_expired": False,
                        "hard_denied": True,
                        "mode": "ONLINE",
                        "latency_ms": self.last_ping_latency_ms,
                        "message": msg_sig,
                        "entitlements": self.get_entitlements(),
                    }

            approved = bool(body.get("approved", False))
            is_exp = bool(body.get("isExpired", not approved))
            self.is_expired = is_exp
            self.server_approved = bool(approved and not is_exp)
            self.mt5_sync_warning = str(body.get("mt5SyncWarning") or "")
            self.last_ping_ok = True
            self.last_ping_time_str = now_str
            self.lease_expires_ts = (time.time() + OFFLINE_LEASE_GRACE_SECONDS) if self.server_approved else 0.0

            srv_msg = str(body.get("message") or "")
            if self.server_approved:
                self.last_status_message = (
                    f"🟢 Web Cho Phép ({self.last_ping_latency_ms}ms • Lúc {now_str} • {self.get_remaining_days_text()})"
                )
            else:
                self.last_status_message = f"⛔ Web Từ Chối (Hết hạn): {srv_msg}"

            self.save_state_to_disk()
            return {
                "approved": self.server_approved,
                "is_expired": self.is_expired,
                "mt5_sync_warning": self.mt5_sync_warning,
                "hard_denied": not self.server_approved,
                "mode": "ONLINE",
                "latency_ms": self.last_ping_latency_ms,
                "message": srv_msg or self.last_status_message,
                "entitlements": self.get_entitlements(),
            }

        except requests.RequestException as net_exc:
            rem_lease = int(self.lease_expires_ts - time.time())
            self.last_ping_ok = False
            if rem_lease > 0 and not self._is_subscription_expired(self.subscription):
                mins = max(1, rem_lease // 60)
                self.server_approved = True
                self.last_status_message = f"🟡 Tạm mất kết nối Web Server (Còn {mins}p Lease tạm — Sẽ tự Ping lại)"
                return {
                    "approved": True,
                    "is_expired": False,
                    "hard_denied": False,
                    "mode": "ONLINE_GRACE",
                    "latency_ms": 0,
                    "message": self.last_status_message,
                    "entitlements": self.get_entitlements(),
                }

            msg_timeout = f"Không kết nối được tới Web Server ({self.server_url}) để kiểm tra hạn dùng: {net_exc}"
            self.server_approved = False
            self.last_status_message = f"⛔ {msg_timeout}"
            return {
                "approved": False,
                "is_expired": self._is_subscription_expired(self.subscription),
                "hard_denied": False,
                "mode": "ONLINE",
                "latency_ms": 0,
                "message": msg_timeout,
                "entitlements": self.get_entitlements(),
            }
