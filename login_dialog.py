from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from auth_license import (
    AuthAndServerSyncManager,
    PRESET_SERVERS,
    REQUIRE_ONLINE_SERVER_ONLY,
)


class AuthRequestWorker(QThread):
    """Luồng đăng nhập / đăng ký bất đồng bộ để giao diện luôn mượt không đơ khi chờ mạng."""

    finished_signal = Signal(bool, str)

    def __init__(
        self,
        auth_mgr: AuthAndServerSyncManager,
        action: str,
        email: str,
        password: str,
        server_url: str,
        remember_me: bool,
        auto_login: bool,
        full_name: str = "",
        ref_code: str = "",
    ):
        super().__init__()
        self.auth_mgr = auth_mgr
        self.action = action
        self.email = email
        self.password = password
        self.server_url = server_url
        self.remember_me = remember_me
        self.auto_login = auto_login
        self.full_name = full_name
        self.ref_code = ref_code

    def run(self):
        try:
            if self.action == "REGISTER":
                ok, msg = self.auth_mgr.register(
                    email=self.email,
                    password=self.password,
                    full_name=self.full_name,
                    ref_code=self.ref_code,
                    server_url=self.server_url,
                    remember_me=self.remember_me,
                )
            else:
                ok, msg = self.auth_mgr.login(
                    email=self.email,
                    password=self.password,
                    server_url=self.server_url,
                    remember_me=self.remember_me,
                    auto_login=self.auto_login,
                )
            self.finished_signal.emit(bool(ok), str(msg))
        except Exception as exc:
            self.finished_signal.emit(False, str(exc))


class ServerPingWorker(QThread):
    """Luồng ngầm Ping Server định kỳ & đồng bộ số dư/lệnh MT5 lên Web Dashboard."""

    finished_signal = Signal(object)

    def __init__(self, auth_mgr: AuthAndServerSyncManager, mt5_summary=None, open_positions=None):
        super().__init__()
        self.auth_mgr = auth_mgr
        self.mt5_summary = dict(mt5_summary) if isinstance(mt5_summary, dict) else None
        self.open_positions = list(open_positions) if isinstance(open_positions, list) else None

    def run(self):
        try:
            res = self.auth_mgr.ping_and_sync_server(
                mt5_summary=self.mt5_summary,
                open_positions=self.open_positions,
            )
            self.finished_signal.emit(res)
        except Exception as exc:
            self.finished_signal.emit(
                {
                    "approved": not self.auth_mgr.is_online_mode,
                    "hard_denied": False,
                    "mode": "ERROR",
                    "latency_ms": 0,
                    "message": f"Lỗi kiểm tra Server: {exc}",
                    "entitlements": self.auth_mgr.get_entitlements(),
                }
            )


LOGIN_DIALOG_STYLE = """
QDialog {
    background-color: #0b1120;
    color: #f1f5f9;
    font-family: 'Segoe UI', Arial, sans-serif;
}
QLabel {
    color: #e2e8f0;
}
QLineEdit, QComboBox {
    background-color: #151f32;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 8px 10px;
    color: #f8fafc;
    font-size: 13px;
    font-weight: bold;
}
QLineEdit:focus, QComboBox:focus {
    border: 1.5px solid #8b5cf6;
}
QComboBox QAbstractItemView {
    background-color: #0f172a;
    color: #f8fafc;
    selection-background-color: #4f46e5;
}
QCheckBox {
    color: #cbd5e1;
    font-size: 12px;
    font-weight: bold;
    spacing: 6px;
}
"""


class LoginGateDialog(QDialog):
    """
    Cổng Đăng Nhập & Đồng Bộ Bản Quyền Web Server (Bắt buộc xác thực trước khi sử dụng App,
    và tự động bật lên khóa màn hình nếu Server từ chối Ping giữa chừng).
    """

    def __init__(
        self,
        auth_mgr: AuthAndServerSyncManager,
        parent: QWidget = None,
        lock_reason: str = "",
    ):
        super().__init__(parent)
        self.auth_mgr = auth_mgr
        self.lock_reason = str(lock_reason or "").strip()
        self._mode = "LOGIN"
        self._worker = None

        self.setWindowTitle("🔐 Đăng Nhập & Xác Thực Bản Quyền — APEX SNIPER VIP")
        self.setModal(True)
        self.setStyleSheet(LOGIN_DIALOG_STYLE)
        self.setWindowFlags(
            (self.windowFlags() | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
            & ~Qt.WindowContextHelpButtonHint
        )

        self._build_ui()
        self._fit_dialog_to_screen()

    def _fit_dialog_to_screen(self):
        scr = self.screen() or QApplication.primaryScreen()
        target_w = 530
        target_h = 560 if self.lock_reason else 525
        if scr is not None:
            av = scr.availableGeometry()
            target_w = min(target_w, max(440, av.width() - 40))
            target_h = min(target_h, max(460, av.height() - 40))
            self.setFixedSize(target_w, target_h)
            self.move(av.x() + (av.width() - target_w) // 2, av.y() + (av.height() - target_h) // 2)
        else:
            self.setFixedSize(target_w, target_h)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        # Header Thương Hiệu
        hdr = QFrame()
        hdr.setStyleSheet(
            "QFrame { background-color: #171130; border: 1.5px solid #8b5cf6; border-radius: 10px; padding: 8px 12px; }"
        )
        h_vbox = QVBoxLayout(hdr)
        h_vbox.setContentsMargins(6, 4, 6, 4)
        h_vbox.setSpacing(2)
        lbl_brand = QLabel("👑 APEX SNIPER VIP  •  CỔNG XÁC THỰC & ĐỒNG BỘ SERVER")
        lbl_brand.setAlignment(Qt.AlignCenter)
        lbl_brand.setStyleSheet("color: #fde047; font-size: 14px; font-weight: bold; border: none;")
        lbl_sub = QLabel("Đăng nhập tài khoản Web để kích hoạt AI Quant 18D & đồng bộ trạng thái MT5 trực tuyến")
        lbl_sub.setAlignment(Qt.AlignCenter)
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet("color: #c4b5fd; font-size: 11.5px; border: none;")
        h_vbox.addWidget(lbl_brand)
        h_vbox.addWidget(lbl_sub)
        root.addWidget(hdr)

        # Nếu bị khóa do Server từ chối Ping -> Hiện hộp cảnh báo đỏ nổi bật
        if self.lock_reason:
            lock_box = QFrame()
            lock_box.setStyleSheet(
                "QFrame { background-color: #3b0a0a; border: 1.5px solid #ef4444; border-radius: 8px; padding: 6px 10px; }"
            )
            l_lay = QVBoxLayout(lock_box)
            l_lay.setContentsMargins(4, 2, 4, 2)
            lbl_lock = QLabel(f"⛔ <b>TẠM KHÓA THEO PHẢN HỒI TỪ SERVER:</b><br>{self.lock_reason}")
            lbl_lock.setWordWrap(True)
            lbl_lock.setStyleSheet("color: #fecaca; font-size: 12px; border: none;")
            l_lay.addWidget(lbl_lock)
            root.addWidget(lock_box)

        # Chọn Chế Độ Server / URL Máy Chủ
        lbl_srv = QLabel("🌐 Máy chủ xác thực & đồng bộ Web (Server):")
        lbl_srv.setStyleSheet("color: #38bdf8; font-size: 12px; font-weight: bold;")
        root.addWidget(lbl_srv)

        self.cb_server = QComboBox()
        cur_srv = self.auth_mgr.server_url
        matched_preset = False
        for srv_val, srv_label in PRESET_SERVERS:
            if REQUIRE_ONLINE_SERVER_ONLY and srv_val == "OFFLINE":
                continue
            self.cb_server.addItem(srv_label, srv_val)
            if cur_srv.lower() == srv_val.lower():
                self.cb_server.setCurrentIndex(self.cb_server.count() - 1)
                matched_preset = True
        self.cb_server.addItem("🔗 Máy Chủ / VPS Riêng (Nhập Domain https://... bên dưới)", "CUSTOM")
        if not matched_preset and cur_srv and cur_srv.upper() != "OFFLINE":
            self.cb_server.setCurrentIndex(self.cb_server.count() - 1)
        self.cb_server.currentIndexChanged.connect(self._on_server_combo_changed)
        root.addWidget(self.cb_server)

        self.inp_custom_server = QLineEdit()
        self.inp_custom_server.setPlaceholderText("Ví dụ: https://bot.tenmiencuaban.com hoặc http://103.x.x.x:4000")
        if not matched_preset and cur_srv and cur_srv.upper() != "OFFLINE":
            self.inp_custom_server.setText(cur_srv)
        self.inp_custom_server.setVisible(self.cb_server.currentData() == "CUSTOM")
        root.addWidget(self.inp_custom_server)

        # Nút chuyển Đăng Nhập / Đăng Ký
        tab_row = QHBoxLayout()
        tab_row.setSpacing(8)
        self.btn_tab_login = QPushButton("🔑 Đăng Nhập Tài Khoản")
        self.btn_tab_login.clicked.connect(lambda: self._switch_mode("LOGIN"))
        self.btn_tab_reg = QPushButton("✨ Đăng Ký Tài Khoản Mới")
        self.btn_tab_reg.clicked.connect(lambda: self._switch_mode("REGISTER"))
        tab_row.addWidget(self.btn_tab_login, 1)
        tab_row.addWidget(self.btn_tab_reg, 1)
        root.addLayout(tab_row)

        # Các ô nhập thông tin
        form_grid = QGridLayout()
        form_grid.setHorizontalSpacing(8)
        form_grid.setVerticalSpacing(7)

        self.lbl_name = QLabel("👤 Họ & Tên:")
        self.lbl_name.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.inp_name = QLineEdit()
        self.inp_name.setPlaceholderText("Nguyễn Văn A")

        lbl_email = QLabel("📧 Email:")
        lbl_email.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.inp_email = QLineEdit()
        self.inp_email.setPlaceholderText("email@domain.com")
        self.inp_email.setText(self.auth_mgr.saved_email or "demo@aurafx.vn")

        lbl_pw = QLabel("🔒 Mật khẩu:")
        lbl_pw.setStyleSheet("font-weight: bold; font-size: 12px;")
        pw_row = QHBoxLayout()
        pw_row.setSpacing(6)
        self.inp_password = QLineEdit()
        self.inp_password.setEchoMode(QLineEdit.Password)
        self.inp_password.setPlaceholderText("Nhập mật khẩu tài khoản Web...")
        if (self.inp_email.text().strip().lower() == "demo@aurafx.vn"):
            self.inp_password.setText("123456")
        self.inp_password.returnPressed.connect(self._on_submit_clicked)

        self.btn_toggle_pw = QPushButton("👁️")
        self.btn_toggle_pw.setFixedWidth(40)
        self.btn_toggle_pw.setToolTip("Hiện / Ẩn mật khẩu")
        self.btn_toggle_pw.setStyleSheet(
            "background-color: #1e293b; color: #cbd5e1; border: 1px solid #475569; border-radius: 6px; padding: 6px;"
        )
        self.btn_toggle_pw.clicked.connect(self._toggle_pw_visibility)
        pw_row.addWidget(self.inp_password, 1)
        pw_row.addWidget(self.btn_toggle_pw)

        self.lbl_ref = QLabel("🎁 Mã GT:")
        self.lbl_ref.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.inp_ref = QLineEdit()
        self.inp_ref.setPlaceholderText("Mã giới thiệu (Tùy chọn — VD: AURA8888)")

        form_grid.addWidget(self.lbl_name, 0, 0)
        form_grid.addWidget(self.inp_name, 0, 1)
        form_grid.addWidget(lbl_email, 1, 0)
        form_grid.addWidget(self.inp_email, 1, 1)
        form_grid.addWidget(lbl_pw, 2, 0)
        form_grid.addLayout(pw_row, 2, 1)
        form_grid.addWidget(self.lbl_ref, 3, 0)
        form_grid.addWidget(self.inp_ref, 3, 1)
        root.addLayout(form_grid)

        # Hàng điền nhanh tài khoản test 1 chạm (Đồng bộ với Web Demo)
        quick_row = QHBoxLayout()
        quick_row.setSpacing(6)
        lbl_q = QLabel("⚡ Điền nhanh TK mẫu:")
        lbl_q.setStyleSheet("color: #94a3b8; font-size: 11.5px; font-weight: bold;")
        btn_q_pro = QPushButton("👤 Khách PRO (demo@aurafx.vn)")
        btn_q_pro.setStyleSheet(
            "background-color: #1e293b; color: #38bdf8; border: 1px solid #0284c7; border-radius: 5px; padding: 4px 8px; font-size: 11px; font-weight: bold;"
        )
        btn_q_pro.clicked.connect(lambda: self._fill_quick_account("demo@aurafx.vn", "123456"))
        btn_q_adm = QPushButton("👑 Admin (admin@aurafx.vn)")
        btn_q_adm.setStyleSheet(
            "background-color: #1e293b; color: #fde047; border: 1px solid #d97706; border-radius: 5px; padding: 4px 8px; font-size: 11px; font-weight: bold;"
        )
        btn_q_adm.clicked.connect(lambda: self._fill_quick_account("admin@aurafx.vn", "admin123"))
        quick_row.addWidget(lbl_q)
        quick_row.addWidget(btn_q_pro, 1)
        quick_row.addWidget(btn_q_adm, 1)
        root.addLayout(quick_row)

        # Tùy chọn ghi nhớ & tự động đăng nhập
        opt_row = QHBoxLayout()
        self.chk_remember = QCheckBox("Ghi nhớ phiên đăng nhập")
        self.chk_remember.setChecked(True)
        self.chk_auto_login = QCheckBox("Tự động đăng nhập lần sau")
        self.chk_auto_login.setChecked(bool(self.auth_mgr.auto_login))
        opt_row.addWidget(self.chk_remember)
        opt_row.addStretch()
        opt_row.addWidget(self.chk_auto_login)
        root.addLayout(opt_row)

        # Mã phần cứng HWID
        hwid_row = QHBoxLayout()
        short_hwid = self.auth_mgr.hwid_hash[:24].upper()
        lbl_hwid = QLabel(f"🖥️ Mã thiết bị / VPS (HWID): <b style='color:#fde047;'>{short_hwid}...</b>")
        lbl_hwid.setStyleSheet("font-size: 11.5px; color: #94a3b8;")
        btn_copy_hwid = QPushButton("📋 Copy HWID")
        btn_copy_hwid.setStyleSheet(
            "background-color: #1e293b; color: #e2e8f0; border: 1px solid #475569; border-radius: 5px; padding: 3px 8px; font-size: 11px;"
        )
        btn_copy_hwid.clicked.connect(lambda: QApplication.clipboard().setText(self.auth_mgr.hwid_hash))
        hwid_row.addWidget(lbl_hwid)
        hwid_row.addStretch()
        hwid_row.addWidget(btn_copy_hwid)
        root.addLayout(hwid_row)

        self.lbl_status = QLabel("✅ Sẵn sàng xác thực — Vui lòng đăng nhập để mở khóa hệ thống.")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("color: #93c5fd; font-size: 12px; font-weight: bold;")
        root.addWidget(self.lbl_status)

        root.addStretch()

        # Nút bấm chính
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.btn_submit = QPushButton("🔐 ĐĂNG NHẬP & MỞ HỆ THỐNG")
        self.btn_submit.setFixedHeight(42)
        self.btn_submit.setStyleSheet(
            "background-color: #059669; color: #ffffff; border: 2px solid #34d399; "
            "border-radius: 8px; font-size: 13.5px; font-weight: bold; padding: 8px 16px;"
        )
        self.btn_submit.clicked.connect(self._on_submit_clicked)

        self.btn_exit = QPushButton("Thoát")
        self.btn_exit.setFixedSize(92, 42)
        self.btn_exit.setStyleSheet(
            "background-color: #334155; color: #f8fafc; border-radius: 8px; font-size: 12.5px; font-weight: bold;"
        )
        self.btn_exit.clicked.connect(self.reject)

        btn_row.addWidget(self.btn_submit, 1)
        btn_row.addWidget(self.btn_exit)
        root.addLayout(btn_row)

        self._switch_mode("LOGIN")

    def _on_server_combo_changed(self):
        is_custom = self.cb_server.currentData() == "CUSTOM"
        self.inp_custom_server.setVisible(is_custom)

    def _get_selected_server_url(self) -> str:
        sel = str(self.cb_server.currentData() or "OFFLINE")
        if sel == "CUSTOM":
            return self.inp_custom_server.text().strip()
        return sel

    def _toggle_pw_visibility(self):
        if self.inp_password.echoMode() == QLineEdit.Password:
            self.inp_password.setEchoMode(QLineEdit.Normal)
        else:
            self.inp_password.setEchoMode(QLineEdit.Password)

    def _fill_quick_account(self, email: str, pw: str):
        self._switch_mode("LOGIN")
        self.inp_email.setText(email)
        self.inp_password.setText(pw)

    def _switch_mode(self, mode: str):
        self._mode = mode
        is_reg = mode == "REGISTER"
        self.lbl_name.setVisible(is_reg)
        self.inp_name.setVisible(is_reg)
        self.lbl_ref.setVisible(is_reg)
        self.inp_ref.setVisible(is_reg)
        if is_reg:
            self.btn_tab_reg.setStyleSheet(
                "background-color: #6d28d9; color: #fde047; border: 1px solid #c084fc; border-radius: 6px; padding: 7px; font-weight: bold;"
            )
            self.btn_tab_login.setStyleSheet(
                "background-color: #1e293b; color: #94a3b8; border: 1px solid #334155; border-radius: 6px; padding: 7px; font-weight: bold;"
            )
            self.btn_submit.setText("✨ TẠO TÀI KHOẢN & ĐĂNG NHẬP NGAY")
        else:
            self.btn_tab_login.setStyleSheet(
                "background-color: #2563eb; color: #ffffff; border: 1px solid #60a5fa; border-radius: 6px; padding: 7px; font-weight: bold;"
            )
            self.btn_tab_reg.setStyleSheet(
                "background-color: #1e293b; color: #94a3b8; border: 1px solid #334155; border-radius: 6px; padding: 7px; font-weight: bold;"
            )
            self.btn_submit.setText("🔐 ĐĂNG NHẬP & MỞ HỆ THỐNG")

    def _on_submit_clicked(self):
        if self._worker is not None and self._worker.isRunning():
            return
        srv_url = self._get_selected_server_url()
        if self.cb_server.currentData() == "CUSTOM" and not srv_url:
            QMessageBox.warning(self, "Thiếu địa chỉ Server", "Vui lòng nhập đường dẫn Domain / IP Server của bạn!")
            return

        self.btn_submit.setEnabled(False)
        self.lbl_status.setStyleSheet("color: #fde047; font-size: 12px; font-weight: bold;")
        self.lbl_status.setText(
            "⏳ Đang kết nối & xác thực chữ ký bản quyền với Server..."
            if srv_url.upper() != "OFFLINE"
            else "⏳ Đang xác thực thông tin tài khoản..."
        )

        self._worker = AuthRequestWorker(
            auth_mgr=self.auth_mgr,
            action=self._mode,
            email=self.inp_email.text().strip(),
            password=self.inp_password.text(),
            server_url=srv_url,
            remember_me=self.chk_remember.isChecked(),
            auto_login=self.chk_auto_login.isChecked(),
            full_name=self.inp_name.text().strip(),
            ref_code=self.inp_ref.text().strip(),
        )
        self._worker.finished_signal.connect(self._on_auth_finished)
        self._worker.start()

    def _on_auth_finished(self, ok: bool, msg: str):
        self.btn_submit.setEnabled(True)
        if ok:
            self.lbl_status.setStyleSheet("color: #4ade80; font-size: 12px; font-weight: bold;")
            self.lbl_status.setText(f"✅ {msg}")
            self.accept()
        else:
            self.lbl_status.setStyleSheet("color: #f87171; font-size: 12px; font-weight: bold;")
            self.lbl_status.setText(f"❌ {msg.splitlines()[0]}")
            QMessageBox.warning(self, "Xác Thực Chưa Thành Công", msg)


class AccountLicenseDialog(QDialog):
    """Hộp thoại Quản lý Phiên Đăng Nhập, License Key, Đổi Server URL & Ping Kiểm Tra Ngay trong App."""

    def __init__(self, auth_mgr: AuthAndServerSyncManager, on_force_ping_cb=None, on_logout_cb=None, parent=None):
        super().__init__(parent)
        self.auth_mgr = auth_mgr
        self.on_force_ping_cb = on_force_ping_cb
        self.on_logout_cb = on_logout_cb

        self.setWindowTitle("👤 Thông Tin Tài Khoản, License & Đồng Bộ Web Server")
        self.setModal(True)
        self.setStyleSheet(LOGIN_DIALOG_STYLE)
        self.setFixedSize(520, 440)
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        u = self.auth_mgr.user or {}
        sub = self.auth_mgr.subscription or {}
        ent = self.auth_mgr.get_entitlements()
        lic_key = str(sub.get("licenseKey", "N/A"))
        srv_txt = (
            f"🌐 Online ({self.auth_mgr.server_url})"
            if self.auth_mgr.is_online_mode
            else "🛡️ Nội Bộ Tạm Thời (Chờ nối Server)"
        )
        lot_lim = f"Tối đa {ent['maxLotSize']} lot" if ent.get("maxLotSize") else "Không giới hạn Lot (Unlimited)"
        real_ok = "✅ Cho phép MT5 Real & Demo" if ent.get("allowRealAccount") else "⚠️ Chỉ cho phép MT5 Demo (Gói FREE)"

        info_box = QFrame()
        info_box.setStyleSheet(
            "QFrame { background-color: #151f32; border: 1.5px solid #38bdf8; border-radius: 10px; padding: 10px; }"
        )
        iv = QVBoxLayout(info_box)
        iv.setSpacing(5)

        lbl_info = QLabel(
            f"👤 <b>Tài khoản:</b> <span style='color:#fde047;'>{u.get('fullName', 'Trader')}</span> ({u.get('email', '')})<br>"
            f"🏆 <b>Gói bản quyền:</b> <span style='color:#4ade80; font-weight:bold;'>{sub.get('planName', 'PRO')} [{sub.get('tier', 'PRO')}]</span> "
            f"• <b style='color:#38bdf8;'>{self.auth_mgr.get_remaining_days_text()}</b><br>"
            f"🔑 <b>License Key:</b> <code style='color:#fde047; font-weight:bold;'>{lic_key}</code><br>"
            f"🛡️ <b>Quyền hạn gói:</b> {real_ok} • {lot_lim}<br>"
            f"📡 <b>Máy chủ đồng bộ:</b> {srv_txt}<br>"
            f"💓 <b>Trạng thái Ping gần nhất:</b> <span style='color:#86efac;'>{self.auth_mgr.last_status_message}</span>"
        )
        lbl_info.setWordWrap(True)
        lbl_info.setStyleSheet("font-size: 12.5px; border: none;")
        iv.addWidget(lbl_info)

        copy_row = QHBoxLayout()
        btn_cp_lic = QPushButton("📋 Copy License Key")
        btn_cp_lic.setStyleSheet("background-color: #1e293b; color: #fde047; border: 1px solid #f59e0b; border-radius: 6px; padding: 5px 10px; font-weight: bold;")
        btn_cp_lic.clicked.connect(lambda: QApplication.clipboard().setText(lic_key))
        btn_cp_hwid = QPushButton("📋 Copy Mã Máy HWID")
        btn_cp_hwid.setStyleSheet("background-color: #1e293b; color: #7dd3fc; border: 1px solid #0284c7; border-radius: 6px; padding: 5px 10px; font-weight: bold;")
        btn_cp_hwid.clicked.connect(lambda: QApplication.clipboard().setText(self.auth_mgr.hwid_hash))
        copy_row.addWidget(btn_cp_lic)
        copy_row.addWidget(btn_cp_hwid)
        iv.addLayout(copy_row)
        root.addWidget(info_box)

        # Khung đổi nhanh địa chỉ Server khi triển khai Web lên Hosting/VPS
        lbl_sw = QLabel("🔗 Cấu hình địa chỉ Web Server (Dán URL khi bạn đã đẩy Web lên VPS / Cloud):")
        lbl_sw.setStyleSheet("color: #c4b5fd; font-size: 12px; font-weight: bold;")
        root.addWidget(lbl_sw)

        self.inp_srv_url = QLineEdit()
        self.inp_srv_url.setPlaceholderText("Để trống = Chế độ Nội Bộ | Hoặc nhập http://localhost:4000 / https://domain.com")
        self.inp_srv_url.setText("" if not self.auth_mgr.is_online_mode else self.auth_mgr.server_url)
        root.addWidget(self.inp_srv_url)

        root.addStretch()

        act_row = QHBoxLayout()
        act_row.setSpacing(8)

        btn_ping = QPushButton("📡 Lưu URL & Ping Đồng Bộ Ngay")
        btn_ping.setStyleSheet(
            "background-color: #0284c7; color: #ffffff; border-radius: 7px; padding: 9px 12px; font-weight: bold;"
        )
        btn_ping.clicked.connect(self._on_save_and_ping)

        btn_logout = QPushButton("🚪 Đăng Xuất / Đổi TK")
        btn_logout.setStyleSheet(
            "background-color: #dc2626; color: #ffffff; border-radius: 7px; padding: 9px 12px; font-weight: bold;"
        )
        btn_logout.clicked.connect(self._on_logout)

        btn_close = QPushButton("Đóng")
        btn_close.setStyleSheet(
            "background-color: #334155; color: #f8fafc; border-radius: 7px; padding: 9px 14px; font-weight: bold;"
        )
        btn_close.clicked.connect(self.accept)

        act_row.addWidget(btn_ping, 1)
        act_row.addWidget(btn_logout)
        act_row.addWidget(btn_close)
        root.addLayout(act_row)

    def _on_save_and_ping(self):
        new_raw = self.inp_srv_url.text().strip() or "OFFLINE"
        new_norm = self.auth_mgr.normalize_server_url(new_raw)
        switched_to_online = (new_norm != "OFFLINE") and (
            new_norm != self.auth_mgr.server_url or self.auth_mgr.token.startswith("offline_tok_")
        )
        self.auth_mgr.server_url = new_norm
        self.auth_mgr.save_state_to_disk()
        if switched_to_online:
            QMessageBox.information(
                self,
                "Đã chuyển sang Máy Chủ Online",
                f"Đã cập nhật địa chỉ Server thành:\n{new_norm}\n\nVui lòng đăng nhập lại bằng tài khoản trên Server này để nhận Token & License đồng bộ!",
            )
            self.accept()
            if self.on_logout_cb:
                self.on_logout_cb(keep_server_url=new_norm)
            return
        if self.on_force_ping_cb:
            self.on_force_ping_cb(manual_notify=True)
        self.accept()

    def _on_logout(self):
        self.accept()
        if self.on_logout_cb:
            self.on_logout_cb(keep_server_url=None)
