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
DEFAULT_PRODUCTION_SERVER_URL = ""
REQUIRE_ONLINE_SERVER_ONLY = False
PINNED_ED25519_PUBLIC_KEY_PEM = ""
PING_INTERVAL_SECONDS = 60
OFFLINE_LEASE_GRACE_SECONDS = 15 * 60

PRESET_SERVERS = [
    ("OFFLINE", "🛡️ Chế Độ Nội Bộ Tạm Thời (Chờ cấu hình Server — Đăng nhập trên máy)"),
    ("http://localhost:4000", "🖥️ Web Server Localhost (http://localhost:4000 — Chạy npm run dev)"),
    ("https://aura-fx-pro.vercel.app", "☁️ Server Demo Cloud (https://aura-fx-pro.vercel.app)"),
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
    exp_pro = (datetime.datetime.utcnow() + datetime.timedelta(days=110)).isoformat() + "Z"
    exp_adm = (datetime.datetime.utcnow() + datetime.timedelta(days=400)).isoformat() + "Z"
    pro_ent = {
        "allowRealAccount": True,
        "allowDemoAccount": True,
        "maxRealAccounts": 3,
        "maxDemoAccounts": 2,
        "maxLotSize": None,
        "newsFilter": True,
        "dailyEquityGuard": True,
    }
    return [
        {
            "id": "usr_demo_01",
            "email": "demo@aurafx.vn",
            "fullName": "Nguyễn Minh Quân (Trader Pro)",
            "passwordHash": _hash_local_pw("123456"),
            "role": "USER",
            "refCode": "AURA8888",
            "usdBalance": 185.0,
            "subscription": {
                "planCode": "P3",
                "tier": "PRO",
                "planName": "PRO 3 Tháng (Offline Pre-Server)",
                "licenseKey": "AURA-PRO3-9F4K-82XM",
                "expiresAt": exp_pro,
                "status": "ACTIVE",
                "entitlements": pro_ent,
            },
        },
        {
            "id": "usr_admin_01",
            "email": "admin@aurafx.vn",
            "fullName": "APEX / AURA System Admin",
            "passwordHash": _hash_local_pw("admin123"),
            "role": "ADMIN",
            "refCode": "ADMIN999",
            "usdBalance": 5000.0,
            "subscription": {
                "planCode": "P12",
                "tier": "PRO",
                "planName": "ADMIN VIP UNLIMITED",
                "licenseKey": "AURA-ELIT-0001-ROOT",
                "expiresAt": exp_adm,
                "status": "ACTIVE",
                "entitlements": pro_ent,
            },
        },
    ]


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
        self.server_url: str = DEFAULT_PRODUCTION_SERVER_URL.strip() or "OFFLINE"
        if REQUIRE_ONLINE_SERVER_ONLY and self.server_url.upper() == "OFFLINE":
            self.server_url = DEFAULT_PRODUCTION_SERVER_URL.strip() or "http://localhost:4000"

        self.token: str = ""
        self.remember_me: bool = False
        self.auto_login: bool = False
        self.saved_email: str = "demo@aurafx.vn"
        self.user: Dict = {}
        self.subscription: Dict = {}
        self.mt5_bindings: List[Dict] = []
        self.server_ed25519_pub_pem: str = PINNED_ED25519_PUBLIC_KEY_PEM
        self.authenticated: bool = False
        self.server_approved: bool = False
        self.last_ping_ok: bool = False
        self.last_ping_time_str: str = "Chưa ping"
        self.last_ping_latency_ms: int = 0
        self.last_status_message: str = "Chưa đăng nhập"
        self.lease_expires_ts: float = 0.0
        self.local_accounts: List[Dict] = _default_offline_accounts()
        self._load_state_from_disk()

    @property
    def is_online_mode(self) -> bool:
        return bool(self.server_url and self.server_url.strip().upper() != "OFFLINE")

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
            self.server_url = self.normalize_server_url(data.get("server_url", self.server_url))
            self.remember_me = bool(data.get("remember_me", False))
            self.auto_login = bool(data.get("auto_login", False))
            self.saved_email = str(data.get("saved_email", self.saved_email) or "demo@aurafx.vn")
            if self.remember_me:
                self.token = str(data.get("token", "") or "")
                self.user = dict(data.get("user") or {})
                self.subscription = dict(data.get("subscription") or {})
                if not PINNED_ED25519_PUBLIC_KEY_PEM and data.get("server_ed25519_pub_pem"):
                    self.server_ed25519_pub_pem = str(data.get("server_ed25519_pub_pem"))
            custom_locals = data.get("local_accounts")
            if isinstance(custom_locals, list) and custom_locals:
                existing_emails = {a["email"] for a in custom_locals if isinstance(a, dict) and "email" in a}
                merged = list(custom_locals)
                for seed in _default_offline_accounts():
                    if seed["email"] not in existing_emails:
                        merged.append(seed)
                self.local_accounts = merged
        except Exception:
            pass

    def save_state_to_disk(self):
        payload = {
            "server_url": self.server_url,
            "remember_me": self.remember_me,
            "auto_login": self.auto_login,
            "saved_email": self.user.get("email") or self.saved_email,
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

    def _is_subscription_expired(self, sub: Dict) -> bool:
        exp_str = str(sub.get("expiresAt", "") or "").strip()
        if not exp_str:
            return False
        try:
            clean = exp_str.replace("Z", "+00:00")
            exp_dt = datetime.datetime.fromisoformat(clean)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
            return exp_dt < datetime.datetime.now(datetime.timezone.utc)
        except Exception:
            return False

    def get_remaining_days_text(self) -> str:
        exp_str = str(self.subscription.get("expiresAt", "") or "").strip()
        if not exp_str:
            return "Không giới hạn"
        try:
            clean = exp_str.replace("Z", "+00:00")
            exp_dt = datetime.datetime.fromisoformat(clean)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
            delta = exp_dt - datetime.datetime.now(datetime.timezone.utc)
            days = max(0, int(delta.total_seconds() // 86400))
            return f"Còn {days} ngày"
        except Exception:
            return "Đang hoạt động"

    def get_entitlements(self) -> Dict:
        ent = dict((self.subscription or {}).get("entitlements") or {})
        return {
            "allowRealAccount": bool(ent.get("allowRealAccount", True)),
            "allowDemoAccount": bool(ent.get("allowDemoAccount", True)),
            "maxLotSize": ent.get("maxLotSize", None),
            "tier": str((self.subscription or {}).get("tier", "PRO")),
            "planName": str((self.subscription or {}).get("planName", "PRO")),
            "licenseKey": str((self.subscription or {}).get("licenseKey", "")),
        }

    def login(
        self,
        email: str,
        password: str,
        server_url: str,
        remember_me: bool = True,
        auto_login: bool = False,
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
            if not acc or acc.get("passwordHash") != _hash_local_pw(clean_pw):
                return (
                    False,
                    "Email hoặc mật khẩu nội bộ không đúng!\n"
                    "• Tài khoản mẫu có sẵn: demo@aurafx.vn / 123456 (hoặc admin@aurafx.vn / admin123)\n"
                    "• Hoặc chuyển sang tab [Đăng Ký Mới] để tạo tài khoản riêng.",
                )
            self.token = f"offline_tok_{secrets.token_hex(12)}"
            self.user = {k: v for k, v in acc.items() if k not in ("passwordHash", "subscription")}
            self.subscription = dict(acc.get("subscription") or {})
            self.authenticated = True
            self.server_approved = True
            self.last_ping_ok = True
            self.last_ping_latency_ms = 1
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = time.time() + 365 * 86400
            self.last_status_message = "Chế độ Nội Bộ (Chờ cấu hình Server Online)"
            self.save_state_to_disk()
            return True, f"Đăng nhập thành công ({self.user.get('fullName')})!"

        # CHẾ ĐỘ ONLINE SERVER: Gọi trực tiếp POST /api/v1/auth/login của fx-bot-web
        t0 = time.time()
        try:
            resp = requests.post(
                f"{self.server_url}/api/v1/auth/login",
                json={"email": clean_email, "password": clean_pw},
                timeout=8,
            )
            latency_ms = int((time.time() - t0) * 1000)
            try:
                body = resp.json()
            except Exception:
                return False, f"Server ({self.server_url}) phản hồi không đúng định dạng API JSON (HTTP {resp.status_code})."

            if resp.status_code != 200:
                return False, str(body.get("error") or f"Đăng nhập thất bại (HTTP {resp.status_code}).")

            sub = dict(body.get("subscription") or {})
            if self._is_subscription_expired(sub):
                return (
                    False,
                    f"Tài khoản {clean_email} đã hết hạn gói cước ({sub.get('planName', '')}).\n"
                    f"Vui lòng truy cập Web ({self.server_url}) để gia hạn gói trước khi chạy Bot!",
                )

            self.token = str(body.get("token") or "")
            self.user = dict(body.get("user") or {})
            self.subscription = sub
            self.authenticated = True
            self.server_approved = True
            self.last_ping_ok = True
            self.last_ping_latency_ms = latency_ms
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = time.time() + OFFLINE_LEASE_GRACE_SECONDS
            self.last_status_message = f"Đã đồng bộ Server ({latency_ms}ms)"

            # Đồng bộ thêm Public Key Ed25519 & danh sách MT5 đã gắn qua /api/v1/auth/me
            self._fetch_me_profile()
            self.save_state_to_disk()
            return True, f"Đăng nhập & đồng bộ Server thành công ({latency_ms}ms)!"
        except requests.RequestException as exc:
            return (
                False,
                f"Không kết nối được tới Server: {self.server_url}\n"
                f"• Nếu đang test máy nhà: hãy mở thư mục fx-bot-web chạy lệnh 'npm run dev'.\n"
                f"• Nếu chưa bật Server: hãy chọn [🛡️ Chế Độ Nội Bộ Tạm Thời] ở ô Máy Chủ.\n"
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
                return False, "Email này đã tồn tại trên máy. Vui lòng chuyển sang tab Đăng Nhập!"
            exp_iso = (datetime.datetime.utcnow() + datetime.timedelta(days=30)).isoformat() + "Z"
            new_acc = {
                "id": f"usr_loc_{secrets.token_hex(4)}",
                "email": clean_email,
                "fullName": clean_name,
                "passwordHash": _hash_local_pw(clean_pw),
                "role": "USER",
                "refCode": f"FX{secrets.token_hex(2).upper()}",
                "usdBalance": 0.0,
                "subscription": {
                    "planCode": "P1",
                    "tier": "PRO",
                    "planName": "PRO Nội Bộ (Chờ nối Server)",
                    "licenseKey": f"AURA-LOCL-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}",
                    "expiresAt": exp_iso,
                    "status": "ACTIVE",
                    "entitlements": {
                        "allowRealAccount": True,
                        "allowDemoAccount": True,
                        "maxRealAccounts": 3,
                        "maxDemoAccounts": 2,
                        "maxLotSize": None,
                    },
                },
            }
            self.local_accounts.append(new_acc)
            self.save_state_to_disk()
            return self.login(clean_email, clean_pw, "OFFLINE", remember_me=remember_me)

        t0 = time.time()
        try:
            resp = requests.post(
                f"{self.server_url}/api/v1/auth/register",
                json={
                    "email": clean_email,
                    "password": clean_pw,
                    "fullName": clean_name,
                    "refCode": str(ref_code or "").strip(),
                },
                timeout=8,
            )
            latency_ms = int((time.time() - t0) * 1000)
            body = resp.json()
            if resp.status_code != 200:
                return False, str(body.get("error") or f"Đăng ký thất bại (HTTP {resp.status_code}).")
            self.token = str(body.get("token") or "")
            self.user = dict(body.get("user") or {})
            self.subscription = dict(body.get("subscription") or {})
            self.authenticated = True
            self.server_approved = True
            self.last_ping_ok = True
            self.last_ping_latency_ms = latency_ms
            self.last_ping_time_str = datetime.datetime.now().strftime("%H:%M:%S")
            self.lease_expires_ts = time.time() + OFFLINE_LEASE_GRACE_SECONDS
            self.last_status_message = f"Đã đăng ký & đồng bộ Server ({latency_ms}ms)"
            self._fetch_me_profile()
            self.save_state_to_disk()
            return True, "Đăng ký tài khoản mới trên Server thành công!"
        except Exception as exc:
            return False, f"Không thể đăng ký tới Server ({self.server_url}): {exc}"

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
        self.token = ""
        self.auto_login = False
        self.last_status_message = "Đã đăng xuất"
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
        if data.get("user"):
            self.user = dict(data["user"])
        if data.get("subscription"):
            self.subscription = dict(data["subscription"])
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
        Ping kiểm tra sự đồng ý của Server định kỳ (Heartbeat Gate) & đẩy dữ liệu MT5 Live lên Web Dashboard:
        - Nếu Server trả về từ chối (hết hạn gói, khóa tài khoản, sai HWID VPS, vượt slot MT5) -> approved = False (khóa Bot ngay!).
        - Nếu rớt mạng tạm thời -> cho phép chạy trong thời gian Lease 15 phút gần nhất của Server, quá 15 phút chưa ping lại được -> khóa an toàn!
        """
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        if not self.is_online_mode:
            self.server_approved = True
            self.last_ping_ok = True
            self.last_ping_time_str = now_str
            self.last_status_message = "Chế độ Nội Bộ (Sẵn sàng nối Server khi có Domain/VPS)"
            return {
                "approved": True,
                "hard_denied": False,
                "mode": "OFFLINE",
                "latency_ms": 1,
                "message": self.last_status_message,
                "entitlements": self.get_entitlements(),
            }

        if not self.token:
            self.server_approved = False
            self.last_ping_ok = False
            return {
                "approved": False,
                "hard_denied": True,
                "mode": "ONLINE",
                "latency_ms": 0,
                "message": "Chưa có phiên đăng nhập hợp lệ. Vui lòng đăng nhập!",
                "entitlements": self.get_entitlements(),
            }

        try:
            ok_me, code_me, msg_me = self._fetch_me_profile()
            if not ok_me:
                self.server_approved = False
                self.last_ping_ok = False
                self.last_status_message = f"⛔ Server từ chối: {msg_me}"
                return {
                    "approved": False,
                    "hard_denied": True,
                    "mode": "ONLINE",
                    "latency_ms": self.last_ping_latency_ms,
                    "message": msg_me,
                    "entitlements": self.get_entitlements(),
                }

            if self._is_subscription_expired(self.subscription) or str(self.subscription.get("status", "ACTIVE")).upper() != "ACTIVE":
                msg_exp = f"Gói {self.subscription.get('planName', '')} trên Server đã hết hạn hoặc bị tạm ngưng!"
                self.server_approved = False
                self.last_ping_ok = False
                self.last_status_message = f"⛔ {msg_exp}"
                return {
                    "approved": False,
                    "hard_denied": True,
                    "mode": "ONLINE",
                    "latency_ms": self.last_ping_latency_ms,
                    "message": msg_exp,
                    "entitlements": self.get_entitlements(),
                }

            # Nếu đang kết nối MT5 -> Tự động gắn (nếu còn slot trống) và gọi /api/v1/bot/verify ký số Ed25519!
            if mt5_summary and int(mt5_summary.get("login", 0) or 0) > 0:
                mt5_login_str = str(mt5_summary["login"]).strip()
                srv_name = str(mt5_summary.get("server", "") or "")
                trade_mode_int = int(mt5_summary.get("trade_mode", 2))
                is_demo = (trade_mode_int == 0) or any(k in srv_name.upper() for k in ("DEMO", "TRIAL", "PRACTICE"))
                acc_mode = "DEMO" if is_demo else "REAL"

                bound_already = any(str(b.get("mt5Login", "")).strip() == mt5_login_str for b in self.mt5_bindings)
                if not bound_already:
                    bind_resp = requests.post(
                        f"{self.server_url}/api/v1/licenses/bind-mt5",
                        headers={"Authorization": f"Bearer {self.token}"},
                        json={
                            "mt5Login": mt5_login_str,
                            "brokerServer": srv_name,
                            "accountMode": acc_mode,
                            "vpsLabel": f"{platform.node()} ({self.hwid_hash[:10]})",
                        },
                        timeout=7,
                    )
                    if bind_resp.status_code == 200:
                        b_new = bind_resp.json().get("binding")
                        if b_new:
                            self.mt5_bindings.append(b_new)
                    elif bind_resp.status_code in (400, 403):
                        err_b = bind_resp.json().get("error", "Tài khoản MT5 chưa được cấp phép trên Server.")
                        self.server_approved = False
                        self.last_ping_ok = False
                        self.last_status_message = f"⛔ {err_b}"
                        return {
                            "approved": False,
                            "hard_denied": True,
                            "mode": "ONLINE",
                            "latency_ms": self.last_ping_latency_ms,
                            "message": str(err_b),
                            "entitlements": self.get_entitlements(),
                        }

                lic_key = str(self.subscription.get("licenseKey", "") or "").strip()
                nonce = secrets.token_hex(12)
                formatted_pos = []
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

                t_v = time.time()
                v_resp = requests.post(
                    f"{self.server_url}/api/v1/bot/verify",
                    json={
                        "licenseKey": lic_key,
                        "mt5Login": mt5_login_str,
                        "brokerServer": srv_name,
                        "accountMode": acc_mode,
                        "hwidHash": self.hwid_hash,
                        "nonce": nonce,
                        "balance": float(mt5_summary.get("balance", 0.0)),
                        "equity": float(mt5_summary.get("equity", 0.0)),
                        "floatingPnl": float(mt5_summary.get("profit", 0.0)),
                        "todayProfitUsd": float(mt5_summary.get("today_profit", mt5_summary.get("profit", 0.0))),
                        "openPositions": formatted_pos,
                    },
                    timeout=8,
                )
                self.last_ping_latency_ms = int((time.time() - t_v) * 1000)
                v_body = v_resp.json()
                if v_resp.status_code != 200:
                    human_err = translate_bot_verify_error(v_body.get("error", ""))
                    self.server_approved = False
                    self.last_ping_ok = False
                    self.last_status_message = f"⛔ {human_err}"
                    return {
                        "approved": False,
                        "hard_denied": True,
                        "mode": "ONLINE",
                        "latency_ms": self.last_ping_latency_ms,
                        "message": human_err,
                        "entitlements": self.get_entitlements(),
                    }

                signed_payload = v_body.get("payload") or {}
                payload_raw = str(v_body.get("payloadRaw") or "")
                sig_b64 = str(v_body.get("signatureEd25519Base64") or "")

                if not signed_payload.get("valid") or signed_payload.get("nonce") != nonce:
                    msg_n = "Phản hồi xác thực License từ Server không khớp Nonce chống giả mạo!"
                    self.server_approved = False
                    self.last_ping_ok = False
                    self.last_status_message = f"⛔ {msg_n}"
                    return {
                        "approved": False,
                        "hard_denied": True,
                        "mode": "ONLINE",
                        "latency_ms": self.last_ping_latency_ms,
                        "message": msg_n,
                        "entitlements": self.get_entitlements(),
                    }

                eff_pub_pem = PINNED_ED25519_PUBLIC_KEY_PEM or self.server_ed25519_pub_pem
                if eff_pub_pem and payload_raw and sig_b64:
                    if not verify_ed25519_signature(eff_pub_pem, payload_raw.encode("utf-8"), sig_b64):
                        msg_sig = "Chữ ký số Ed25519 của Server không hợp lệ (Phát hiện can thiệp mạng / giả mạo Server)!"
                        self.server_approved = False
                        self.last_ping_ok = False
                        self.last_status_message = f"⛔ {msg_sig}"
                        return {
                            "approved": False,
                            "hard_denied": True,
                            "mode": "ONLINE",
                            "latency_ms": self.last_ping_latency_ms,
                            "message": msg_sig,
                            "entitlements": self.get_entitlements(),
                        }

                if signed_payload.get("entitlements"):
                    self.subscription["entitlements"] = signed_payload["entitlements"]

            self.server_approved = True
            self.last_ping_ok = True
            self.last_ping_time_str = now_str
            self.lease_expires_ts = time.time() + OFFLINE_LEASE_GRACE_SECONDS
            self.last_status_message = f"🟢 Server Đồng Ý ({self.last_ping_latency_ms}ms • {now_str})"
            self.save_state_to_disk()
            return {
                "approved": True,
                "hard_denied": False,
                "mode": "ONLINE",
                "latency_ms": self.last_ping_latency_ms,
                "message": self.last_status_message,
                "entitlements": self.get_entitlements(),
            }

        except requests.RequestException as net_exc:
            rem_lease = int(self.lease_expires_ts - time.time())
            self.last_ping_ok = False
            if rem_lease > 0:
                mins = max(1, rem_lease // 60)
                self.server_approved = True
                self.last_status_message = f"🟡 Mất kết nối tạm thời tới Server (Còn {mins}p Lease hợp lệ — Tự ping lại sau 60s)"
                return {
                    "approved": True,
                    "hard_denied": False,
                    "mode": "ONLINE_GRACE",
                    "latency_ms": 0,
                    "message": self.last_status_message,
                    "entitlements": self.get_entitlements(),
                }

            msg_timeout = f"Không nhận được phản hồi đồng ý từ Server quá 15 phút ({net_exc}). Đã tạm khóa để bảo vệ bản quyền!"
            self.server_approved = False
            self.last_status_message = f"⛔ {msg_timeout}"
            return {
                "approved": False,
                "hard_denied": False,
                "mode": "ONLINE",
                "latency_ms": 0,
                "message": msg_timeout,
                "entitlements": self.get_entitlements(),
            }
