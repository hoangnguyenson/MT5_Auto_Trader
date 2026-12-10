import webbrowser
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from auth_license import (
    AuthAndServerSyncManager,
    PING_SCHEDULE_MODES,
    PRESET_SERVERS,
    REQUIRE_ONLINE_SERVER_ONLY,
)


class AuthRequestWorker(QThread):
    """Luồng đăng nhập / đăng ký / xác thực OTP Email bất đồng bộ để giao diện luôn mượt không đơ khi chờ mạng."""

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
        otp_code: str = "",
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
        self.otp_code = otp_code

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
            elif self.action == "EMAIL_OTP":
                ok, msg = self.auth_mgr.verify_email_otp(
                    email=self.email,
                    otp_code=self.otp_code,
                    server_url=self.server_url,
                    ref_code=self.ref_code,
                    remember_me=self.remember_me,
                )
            else:
                ok, msg = self.auth_mgr.login(
                    email=self.email,
                    password=self.password,
                    server_url=self.server_url,
                    remember_me=self.remember_me,
                    auto_login=self.auto_login,
                    ref_code=self.ref_code,
                )
            self.finished_signal.emit(bool(ok), str(msg))
        except Exception as exc:
            self.finished_signal.emit(False, str(exc))


class AffiliateConvertWorker(QThread):
    """Luồng đổi trực tiếp Hoa hồng Affiliate thành thêm Ngày/Giờ sử dụng Tool không gây đơ giao diện."""

    finished_signal = Signal(bool, str)

    def __init__(self, auth_mgr: AuthAndServerSyncManager):
        super().__init__()
        self.auth_mgr = auth_mgr

    def run(self):
        try:
            ok, msg = self.auth_mgr.extend_tool_time_with_commission()
            self.finished_signal.emit(bool(ok), str(msg))
        except Exception as exc:
            self.finished_signal.emit(False, str(exc))


class EmailOtpSendWorker(QThread):
    """Luồng gửi Key xác nhận (AURA-XXXXXX + nút duyệt 1-Click) về Email chạy ngầm không gây đơ giao diện."""

    finished_signal = Signal(bool, str, str, str)

    def __init__(self, auth_mgr: AuthAndServerSyncManager, email: str, server_url: str):
        super().__init__()
        self.auth_mgr = auth_mgr
        self.email = email
        self.server_url = server_url

    def run(self):
        try:
            ok, msg, dev_key, handoff_code = self.auth_mgr.request_email_otp(self.email, self.server_url)
            self.finished_signal.emit(bool(ok), str(msg), str(dev_key), str(handoff_code))
        except Exception as exc:
            self.finished_signal.emit(False, str(exc), "", "")


class DesktopBrowserHandoffWorker(QThread):
    """Luồng mở thẳng Form Chọn Tài Khoản Google (hoặc chờ nút Duyệt Key 1-Click từ Email) và đồng bộ về Desktop App."""

    status_signal = Signal(str)
    finished_signal = Signal(bool, str)

    def __init__(
        self,
        auth_mgr: AuthAndServerSyncManager,
        server_url: str,
        remember_me: bool = True,
        require_email_key: bool = False,
        existing_handoff_code: str = "",
    ):
        super().__init__()
        self.auth_mgr = auth_mgr
        self.server_url = server_url
        self.remember_me = remember_me
        self.require_email_key = bool(require_email_key)
        self.existing_handoff_code = str(existing_handoff_code or "").strip()
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            if self.existing_handoff_code:
                code = self.existing_handoff_code
            else:
                ok, code, url_or_err = self.auth_mgr.start_desktop_browser_handoff(
                    self.server_url,
                    provider="google",
                    require_email_key=self.require_email_key,
                )
                if not ok:
                    self.finished_signal.emit(False, url_or_err)
                    return
                webbrowser.open(url_or_err)
                self.status_signal.emit(
                    "🌐 Đã tự động mở Form Chọn Tài Khoản Google trên trình duyệt! Hãy click vào tài khoản để cấp quyền — Tool sẽ tự mở khóa ngay..."
                )

            deadline = __import__("time").time() + 240.0
            while not self._cancelled and __import__("time").time() < deadline:
                self.msleep(1400)
                if self._cancelled:
                    break
                st, msg = self.auth_mgr.poll_desktop_browser_handoff(code, remember_me=self.remember_me)
                if st == "COMPLETED":
                    self.finished_signal.emit(True, msg)
                    return
                if st == "EXPIRED":
                    if not self.existing_handoff_code:
                        self.finished_signal.emit(False, msg)
                    return
            if not self.existing_handoff_code:
                if self._cancelled:
                    self.finished_signal.emit(False, "Đã hủy chờ chọn tài khoản Google trên trình duyệt.")
                else:
                    self.finished_signal.emit(False, "Hết thời gian chờ (4 phút). Bạn có thể bấm thử lại!")
        except Exception as exc:
            if not self.existing_handoff_code:
                self.finished_signal.emit(False, str(exc))


class ProvidersConfigWorker(QThread):
    """Kiểm tra ngầm xem Web Server đã bật cấu hình Google OAuth / Gmail SMTP chưa để ẩn/hiện nút."""

    finished_signal = Signal(object)

    def __init__(self, auth_mgr: AuthAndServerSyncManager, server_url: str):
        super().__init__()
        self.auth_mgr = auth_mgr
        self.server_url = server_url

    def run(self):
        cfg = self.auth_mgr.fetch_providers_config(self.server_url)
        self.finished_signal.emit(cfg)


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
        self.inp_email.setPlaceholderText("tenban@gmail.com")
        self.inp_email.setText(self.auth_mgr.saved_email or "")

        lbl_pw = QLabel("🔒 Mật khẩu:")
        lbl_pw.setStyleSheet("font-weight: bold; font-size: 12px;")
        pw_row = QHBoxLayout()
        pw_row.setSpacing(6)
        self.inp_password = QLineEdit()
        self.inp_password.setEchoMode(QLineEdit.Password)
        self.inp_password.setPlaceholderText("Nhập mật khẩu tài khoản...")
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


class InAppAccountAndPlansPanel(QWidget):
    """
    Tab Nhúng Trực Tiếp Bên Trong Phần Mềm:
    - Đăng nhập / Đăng ký nhận 7 Ngày Dùng Thử miễn phí ngay trong Tool (không chặn popup lúc mở App).
    - Tùy chỉnh chu kỳ Ping kiểm tra hạn dùng với Web (Hàng Giờ / Hàng Ngày / Test Nhanh 60s) & Ping ngay 1 chạm.
    - Hiển thị trực quan 3 Gói Bản Quyền & Gia Hạn (7 Ngày Dùng Thử / BASIC / PRO VIP) kèm trạng thái Đóng/Mở từng tính năng.
    """

    auth_changed_signal = Signal()
    request_ping_signal = Signal(bool)
    schedule_changed_signal = Signal(int)

    def __init__(self, auth_mgr: AuthAndServerSyncManager, parent: QWidget = None):
        super().__init__(parent)
        self.auth_mgr = auth_mgr
        self._mode = "LOGIN"
        self._worker = None
        self._build_ui()
        self.refresh_panel_state()

    def _build_ui(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(10)

        # ==================== CỘT TRÁI: ĐĂNG NHẬP / ĐĂNG KÝ 7 NGÀY TRIAL & CẤU HÌNH PING WEB ====================
        left_box = QGroupBox("🔐 ĐĂNG NHẬP TRONG TOOL & ĐỒNG BỘ HẠN DÙNG VỚI WEB SERVER")
        self.left_box = left_box
        left_box.setMinimumWidth(360)
        left_box.setMaximumWidth(490)
        l_vbox = QVBoxLayout(left_box)
        l_vbox.setContentsMargins(10, 12, 10, 10)
        l_vbox.setSpacing(8)

        # Cấu hình Server & Chu kỳ Ping
        srv_frame = QFrame()
        srv_frame.setStyleSheet(
            "QFrame { background-color: #0f172a; border: 1px solid #334155; border-radius: 8px; padding: 6px; }"
        )
        sf_lay = QVBoxLayout(srv_frame)
        sf_lay.setContentsMargins(6, 4, 6, 4)
        sf_lay.setSpacing(5)

        lbl_srv = QLabel("🌐 Địa chỉ Web Server xác thực & kiểm tra hạn dùng:")
        lbl_srv.setStyleSheet("color: #38bdf8; font-size: 11.5px; font-weight: bold; border: none;")
        sf_lay.addWidget(lbl_srv)

        self.cb_server = QComboBox()
        self.cb_server.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_server.setMinimumContentsLength(16)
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
        sf_lay.addWidget(self.cb_server)

        self.inp_custom_server = QLineEdit()
        self.inp_custom_server.setPlaceholderText("Ví dụ: https://bot.tenmiencuaban.com hoặc http://localhost:4000")
        if not matched_preset and cur_srv and cur_srv.upper() != "OFFLINE":
            self.inp_custom_server.setText(cur_srv)
        self.inp_custom_server.setVisible(self.cb_server.currentData() == "CUSTOM")
        sf_lay.addWidget(self.inp_custom_server)

        lbl_sched = QLabel("⏱️ Chu kỳ tự động Ping kiểm tra thời gian dùng tiếp lên Web:")
        lbl_sched.setStyleSheet("color: #c4b5fd; font-size: 11.5px; font-weight: bold; border: none;")
        sf_lay.addWidget(lbl_sched)

        self.cb_ping_schedule = QComboBox()
        self.cb_ping_schedule.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cb_ping_schedule.setMinimumContentsLength(16)
        for m_code, m_lbl, _sec in PING_SCHEDULE_MODES:
            self.cb_ping_schedule.addItem(m_lbl, m_code)
            if m_code == self.auth_mgr.ping_schedule_mode:
                self.cb_ping_schedule.setCurrentIndex(self.cb_ping_schedule.count() - 1)
        self.cb_ping_schedule.currentIndexChanged.connect(self._on_ping_schedule_changed)
        sf_lay.addWidget(self.cb_ping_schedule)
        l_vbox.addWidget(srv_frame)

        # Stacked Widget: Trang 0 = Form Đăng Nhập / Đăng Ký 7 Ngày Dùng Thử | Trang 1 = Hồ Sơ Đã Đăng Nhập
        self.auth_stack = QStackedWidget()

        # --- TRANG 0: FORM ĐĂNG NHẬP / ĐĂNG KÝ NHẬN 7 NGÀY TRIAL ---
        page_form = QWidget()
        pf_lay = QVBoxLayout(page_form)
        pf_lay.setContentsMargins(2, 2, 2, 2)
        pf_lay.setSpacing(7)

        trial_promo = QLabel(
            "🎁 <b style='color:#fde047;'>TẶNG NGAY 7 NGÀY DÙNG THỬ MIỄN PHÍ:</b><br>"
            "Đăng ký tài khoản mới ngay bên dưới để Web Server tự động cấp <b>7 ngày dùng thử</b>. "
            "Hàng giờ/ngày App sẽ Ping lên Web kiểm tra thời hạn; khi hết 7 ngày chỉ cần gia hạn trên Web để mở khóa tiếp!"
        )
        trial_promo.setWordWrap(True)
        trial_promo.setStyleSheet(
            "background-color: #064e3b; color: #d1fae5; border: 1.5px solid #10b981; "
            "border-radius: 8px; padding: 7px 9px; font-size: 11.5px;"
        )
        pf_lay.addWidget(trial_promo)

        # Nút Tự động mở Form Chọn Tài Khoản Google (Chỉ hiện khi Web Server đã gắn GOOGLE_CLIENT_ID)
        self._otp_worker = None
        self._handoff_worker = None
        self._mail_link_poll_worker = None
        self._prov_cfg_worker = None
        self.btn_google_oauth = QPushButton("🔵 MỞ FORM CHỌN TÀI KHOẢN GOOGLE (CLICK CẤP QUYỀN ĐĂNG NHẬP)")
        self.btn_google_oauth.setFixedHeight(35)
        self.btn_google_oauth.setStyleSheet(
            "background-color: #f8fafc; color: #0f172a; border: 2px solid #38bdf8; "
            "border-radius: 7px; font-size: 12px; font-weight: bold;"
        )
        self.btn_google_oauth.clicked.connect(self._on_google_handoff_clicked)
        self.btn_google_oauth.setVisible(False)
        pf_lay.addWidget(self.btn_google_oauth)

        self.chk_google_require_key = QCheckBox("🔑 Xác nhận cấp quyền bằng Key gửi đến Mail khi chọn tài khoản")
        self.chk_google_require_key.setChecked(False)
        self.chk_google_require_key.setStyleSheet("color: #fde047; font-size: 11px; font-weight: bold;")
        self.chk_google_require_key.setVisible(False)
        pf_lay.addWidget(self.chk_google_require_key)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(5)
        self.btn_mode_login = QPushButton("🚀 Email & Mật Khẩu (1-Click)")
        self.btn_mode_login.clicked.connect(lambda: self._switch_mode("LOGIN"))
        self.btn_mode_otp = QPushButton("✉️ Key Gửi Đến Mail")
        self.btn_mode_otp.clicked.connect(lambda: self._switch_mode("EMAIL_OTP"))
        self.btn_mode_otp.setVisible(False)
        self.btn_mode_reg = QPushButton("🎁 Đăng Ký Chi Tiết (7N)")
        self.btn_mode_reg.clicked.connect(lambda: self._switch_mode("REGISTER"))
        mode_row.addWidget(self.btn_mode_login, 1)
        mode_row.addWidget(self.btn_mode_otp, 1)
        mode_row.addWidget(self.btn_mode_reg, 1)
        pf_lay.addLayout(mode_row)

        f_grid = QGridLayout()
        f_grid.setHorizontalSpacing(6)
        f_grid.setVerticalSpacing(6)

        self.lbl_name = QLabel("👤 Họ tên:")
        self.inp_name = QLineEdit()
        self.inp_name.setPlaceholderText("Nguyễn Văn A")

        lbl_em = QLabel("📧 Email:")
        self.inp_email = QLineEdit()
        self.inp_email.setPlaceholderText("tenban@gmail.com")
        self.inp_email.setText(self.auth_mgr.saved_email or "")

        self.lbl_pw = QLabel("🔒 Mật khẩu:")
        self.inp_password = QLineEdit()
        self.inp_password.setEchoMode(QLineEdit.Password)
        self.inp_password.setPlaceholderText("Tối thiểu 6 ký tự...")
        self.inp_password.returnPressed.connect(self._on_submit_auth)

        self.lbl_otp = QLabel("🔑 Key Mail:")
        self.otp_row_widget = QWidget()
        otp_h = QHBoxLayout(self.otp_row_widget)
        otp_h.setContentsMargins(0, 0, 0, 0)
        otp_h.setSpacing(5)
        self.inp_otp = QLineEdit()
        self.inp_otp.setMaxLength(14)
        self.inp_otp.setPlaceholderText("AURA-123456 hoặc 6 số...")
        self.inp_otp.returnPressed.connect(self._on_submit_auth)
        self.btn_send_otp = QPushButton("📨 Gửi Key Đến Mail")
        self.btn_send_otp.setStyleSheet(
            "background-color: #b45309; color: #fef08a; border: 1px solid #fbbf24; "
            "border-radius: 6px; padding: 6px 9px; font-size: 11.5px; font-weight: bold;"
        )
        self.btn_send_otp.clicked.connect(self._on_send_email_otp_clicked)
        otp_h.addWidget(self.inp_otp, 1)
        otp_h.addWidget(self.btn_send_otp)

        self.lbl_ref = QLabel("🎁 Mã GT:")
        self.inp_ref = QLineEdit()
        self.inp_ref.setPlaceholderText("Tùy chọn (VD: AURA8888)")

        f_grid.addWidget(self.lbl_name, 0, 0)
        f_grid.addWidget(self.inp_name, 0, 1)
        f_grid.addWidget(lbl_em, 1, 0)
        f_grid.addWidget(self.inp_email, 1, 1)
        f_grid.addWidget(self.lbl_pw, 2, 0)
        f_grid.addWidget(self.inp_password, 2, 1)
        f_grid.addWidget(self.lbl_otp, 3, 0)
        f_grid.addWidget(self.otp_row_widget, 3, 1)
        f_grid.addWidget(self.lbl_ref, 4, 0)
        f_grid.addWidget(self.inp_ref, 4, 1)
        pf_lay.addLayout(f_grid)

        chk_row = QHBoxLayout()
        self.chk_remember = QCheckBox("Ghi nhớ & tự động đăng nhập lần sau")
        self.chk_remember.setChecked(True)
        chk_row.addWidget(self.chk_remember)
        pf_lay.addLayout(chk_row)

        self.lbl_form_msg = QLabel(
            "✅ Nhập Email & Mật khẩu để vào ngay (Nếu Email chưa có tài khoản, Server tự tạo mới & cấp ngay 7 Ngày Dùng Thử!)."
        )
        self.lbl_form_msg.setWordWrap(True)
        self.lbl_form_msg.setStyleSheet("color: #93c5fd; font-size: 11.5px; font-weight: bold;")
        pf_lay.addWidget(self.lbl_form_msg)

        self.btn_submit_auth = QPushButton("🔐 ĐĂNG NHẬP & ĐỒNG BỘ GÓI BẢN QUYỀN")
        self.btn_submit_auth.setFixedHeight(38)
        self.btn_submit_auth.setStyleSheet(
            "background-color: #059669; color: #ffffff; border: 2px solid #34d399; "
            "border-radius: 7px; font-size: 12.5px; font-weight: bold;"
        )
        self.btn_submit_auth.clicked.connect(self._on_submit_auth)
        pf_lay.addWidget(self.btn_submit_auth)
        pf_lay.addStretch()
        self.auth_stack.addWidget(page_form)

        # --- TRANG 1: THẺ HỒ SƠ ĐÃ ĐĂNG NHẬP & KIỂM TRA GIA HẠN TRỰC TIẾP ---
        page_profile = QWidget()
        pp_lay = QVBoxLayout(page_profile)
        pp_lay.setContentsMargins(2, 2, 2, 2)
        pp_lay.setSpacing(8)

        self.profile_card = QFrame()
        self.profile_card.setStyleSheet(
            "QFrame { background-color: #111827; border: 1.5px solid #38bdf8; border-radius: 9px; padding: 8px; }"
        )
        pc_lay = QVBoxLayout(self.profile_card)
        pc_lay.setSpacing(6)

        self.lbl_profile_details = QLabel("")
        self.lbl_profile_details.setWordWrap(True)
        self.lbl_profile_details.setStyleSheet("font-size: 12px; color: #f1f5f9; border: none;")
        pc_lay.addWidget(self.lbl_profile_details)

        cp_row = QHBoxLayout()
        btn_cp_key = QPushButton("📋 Copy License Key")
        btn_cp_key.setStyleSheet("background-color:#1e293b; color:#fde047; border:1px solid #f59e0b; border-radius:5px; padding:4px 8px; font-size:11px; font-weight:bold;")
        btn_cp_key.clicked.connect(lambda: QApplication.clipboard().setText(str((self.auth_mgr.subscription or {}).get("licenseKey", ""))))
        btn_cp_hw = QPushButton("📋 Copy HWID Máy")
        btn_cp_hw.setStyleSheet("background-color:#1e293b; color:#7dd3fc; border:1px solid #0284c7; border-radius:5px; padding:4px 8px; font-size:11px; font-weight:bold;")
        btn_cp_hw.clicked.connect(lambda: QApplication.clipboard().setText(self.auth_mgr.hwid_hash))
        cp_row.addWidget(btn_cp_key)
        cp_row.addWidget(btn_cp_hw)
        pc_lay.addLayout(cp_row)
        pp_lay.addWidget(self.profile_card)

        # --- KHUNG ĐỐI TÁC AFFILIATE 15% TRỌN ĐỜI NGAY BÊN TRONG TOOL DESKTOP ---
        self._aff_convert_worker = None
        self.aff_card = QFrame()
        self.aff_card.setStyleSheet(
            "QFrame { background-color: #052e16; border: 1.5px solid #10b981; border-radius: 9px; padding: 7px; }"
        )
        aff_lay = QVBoxLayout(self.aff_card)
        aff_lay.setSpacing(5)

        lbl_aff_title = QLabel("🎁 <b>AFFILIATE 15% — LINK MỜI TỰ ĐỘNG CỘNG HOA HỒNG GIA HẠN TOOL</b>")
        lbl_aff_title.setStyleSheet("color: #fde047; font-size: 11.5px; border: none;")
        aff_lay.addWidget(lbl_aff_title)

        self.lbl_aff_stats = QLabel("")
        self.lbl_aff_stats.setWordWrap(True)
        self.lbl_aff_stats.setStyleSheet("color: #d1fae5; font-size: 11.5px; border: none;")
        aff_lay.addWidget(self.lbl_aff_stats)

        aff_link_row = QHBoxLayout()
        aff_link_row.setSpacing(5)
        self.inp_aff_link = QLineEdit()
        self.inp_aff_link.setReadOnly(True)
        self.inp_aff_link.setStyleSheet(
            "background-color: #022c22; color: #6ee7b7; border: 1px solid #059669; "
            "border-radius: 5px; padding: 5px 7px; font-size: 11px; font-weight: bold;"
        )
        self.btn_copy_aff_link = QPushButton("📋 Copy Link Mời 15%")
        self.btn_copy_aff_link.setStyleSheet(
            "background-color: #10b981; color: #022c22; border-radius: 5px; "
            "padding: 5px 8px; font-size: 11px; font-weight: bold;"
        )
        self.btn_copy_aff_link.clicked.connect(self._on_copy_affiliate_link_clicked)
        aff_link_row.addWidget(self.inp_aff_link, 1)
        aff_link_row.addWidget(self.btn_copy_aff_link)
        aff_lay.addLayout(aff_link_row)

        aff_act_row = QHBoxLayout()
        aff_act_row.setSpacing(5)
        self.btn_aff_convert = QPushButton("⏳ Dùng Hoa Hồng Cộng Thêm Ngày")
        self.btn_aff_convert.setStyleSheet(
            "background-color: #065f46; color: #fef08a; border: 1px solid #34d399; "
            "border-radius: 5px; padding: 5px 7px; font-size: 11px; font-weight: bold;"
        )
        self.btn_aff_convert.clicked.connect(self._on_convert_affiliate_clicked)
        btn_aff_web = QPushButton("👥 Xem DS Khách F1")
        btn_aff_web.setStyleSheet(
            "background-color: #1e3a8a; color: #ffffff; border: 1px solid #60a5fa; "
            "border-radius: 5px; padding: 5px 7px; font-size: 11px; font-weight: bold;"
        )
        btn_aff_web.clicked.connect(self._on_open_affiliate_web_clicked)
        aff_act_row.addWidget(self.btn_aff_convert, 2)
        aff_act_row.addWidget(btn_aff_web, 1)
        aff_lay.addLayout(aff_act_row)
        pp_lay.addWidget(self.aff_card)

        self.btn_open_web_renew = QPushButton("🌐 MỞ TRANG WEB GIA HẠN / NÂNG CẤP GÓI NGAY")
        self.btn_open_web_renew.setFixedHeight(38)
        self.btn_open_web_renew.setStyleSheet(
            "background-color: #d97706; color: #ffffff; border: 2px solid #fde047; "
            "border-radius: 7px; font-size: 12.5px; font-weight: bold;"
        )
        self.btn_open_web_renew.clicked.connect(lambda: self.open_web_renewal(""))
        pp_lay.addWidget(self.btn_open_web_renew)

        self.btn_ping_now = QPushButton("🔄 PING WEB KIỂM TRA HẠN DÙNG / MỞ KHÓA NGAY")
        self.btn_ping_now.setFixedHeight(36)
        self.btn_ping_now.setStyleSheet(
            "background-color: #0284c7; color: #ffffff; border: 1.5px solid #7dd3fc; "
            "border-radius: 7px; font-size: 12px; font-weight: bold;"
        )
        self.btn_ping_now.clicked.connect(self._on_manual_ping_clicked)
        pp_lay.addWidget(self.btn_ping_now)

        btn_logout_in = QPushButton("🚪 Đăng Xuất / Đổi Tài Khoản Khác")
        btn_logout_in.setStyleSheet(
            "background-color: #334155; color: #fca5a5; border: 1px solid #ef4444; "
            "border-radius: 6px; padding: 6px; font-size: 11.5px; font-weight: bold;"
        )
        btn_logout_in.clicked.connect(self._on_logout_clicked)
        pp_lay.addWidget(btn_logout_in)
        pp_lay.addStretch()
        self.auth_stack.addWidget(page_profile)

        l_vbox.addWidget(self.auth_stack, 1)
        root.addWidget(left_box)

        # ==================== CỘT PHẢI: BẢNG PHÂN QUYỀN TÍNH NĂNG UI THEO GÓI GIA HẠN ====================
        right_box = QGroupBox("👑 BẢNG QUYỀN LỢI & MỞ KHÓA TÍNH NĂNG THEO GÓI BẢN QUYỀN (ĐỒNG BỘ TRỰC TIẾP VỚI WEB)")
        r_vbox = QVBoxLayout(right_box)
        r_vbox.setContentsMargins(10, 12, 10, 10)
        r_vbox.setSpacing(8)

        self.tier_live_banner = QLabel("")
        self.tier_live_banner.setWordWrap(True)
        self.tier_live_banner.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Minimum)
        r_vbox.addWidget(self.tier_live_banner)

        cards_row = QHBoxLayout()
        cards_row.setSpacing(8)

        self.card_trial, self.lbl_trial_tag, self.btn_trial_act = self._create_plan_card(
            title="🎁 DÙNG THỬ 7 NGÀY",
            price="$0 / 7 Ngày Đầu",
            accent="#06b6d4",
            bg="#082f49",
            features_html=(
                "✅ <b>Tự động cấp 7 ngày</b> ngay khi đăng ký tài khoản<br>"
                "✅ Ping kiểm tra thời hạn hàng giờ/ngày với Web<br>"
                "✅ Backtest cơ bản (≤ 30 ngày • Tối đa <b>2 cặp</b> FX/Vàng)<br>"
                "✅ Auto-Trade <b>1 TK MT5 Demo</b> (Max <b>0.01 Lot</b>)<br>"
                "🔒 <span style='color:#94a3b8;'>Khóa tài khoản MT5 Real (Tiền thật)</span><br>"
                "🔒 <span style='color:#94a3b8;'>Khóa Lá chắn Tin Đỏ ForexFactory</span><br>"
                "🔒 <span style='color:#94a3b8;'>Khóa Siêu AI 18D, Đua Top 7 PP & Chỉ Số Mỹ</span><br>"
                "🔒 <span style='color:#94a3b8;'>Khóa Bảo Vệ Luật Trade Quỹ Prop Firm</span>"
            ),
            btn_text="🎁 Đăng Ký Nhận 7 Ngày Dùng Thử",
            on_click=self._focus_register_trial,
        )

        self.card_basic, self.lbl_basic_tag, self.btn_basic_act = self._create_plan_card(
            title="⚡ GÓI GIA HẠN BASIC",
            price="$50 / Tháng (30–395 Ngày)",
            accent="#38bdf8",
            bg="#0c2d48",
            features_html=(
                "✅ Mở khóa <b>1 TK MT5 Real (Tiền Thật)</b> + 1 Demo<br>"
                "✅ Nâng khối lượng lên <b>Max 0.50 – 1.00 Lot</b><br>"
                "✅ Giao dịch tối đa <b>3–5 cặp Forex & Vàng (XAUUSD)</b><br>"
                "✅ Mở khóa <b>Lá Chắn Tin Đỏ 3 Tầng (News Filter)</b><br>"
                "✅ Mở khóa <b>Phanh Bảo Vệ Vốn Ngày</b> & Backtest <b>1 Năm</b><br>"
                "✅ Mở 4 chiến thuật chuẩn (EMA, Ribbon, Breakout, BB)<br>"
                "🔒 <span style='color:#94a3b8;'>Khóa Huấn Luyện Sâu AI 18D (10 Năm) & Đua Top 7 PP</span><br>"
                "🔒 <span style='color:#94a3b8;'>Khóa Chỉ Số Mỹ (US30/NAS100) & Trade Quỹ Prop Firm</span>"
            ),
            btn_text="⚡ Gia Hạn Gói BASIC Trên Web ($50)",
            on_click=lambda: self.open_web_renewal("B1"),
        )

        self.card_pro, self.lbl_pro_tag, self.btn_pro_act = self._create_plan_card(
            title="👑 GÓI GIA HẠN PRO VIP",
            price="$100 / Tháng (30–425 Ngày)",
            accent="#22c55e",
            bg="#052e16",
            features_html=(
                "🔥 <b>MỞ KHÓA 100% TOÀN BỘ TÍNH NĂNG ĐỈNH CAO:</b><br>"
                "✅ Tối đa <b>3–5 TK MT5 Real</b> • <b>Không giới hạn Lot!</b><br>"
                "✅ Mở khóa <b>Siêu Phương Pháp Tổng Hợp AI 18D</b><br>"
                "✅ Mở <b>Đua Top 7 Chiến Thuật Đa Khung Tự Động</b><br>"
                "✅ Mở <b>Huấn Luyện Sâu LightGBM 280 Cây + PyTorch (10 Năm)</b><br>"
                "✅ Full danh mục: <b>Forex + Vàng + US500 + NAS100 + US30 + BTC</b><br>"
                "✅ Mở khóa <b>Tự Động Nhận Diện & Áp Luật Trade Quỹ Prop Firm</b><br>"
                "✅ Tặng thêm <b>+20 đến +60 ngày FREE</b> khi gia hạn 3–12 tháng"
            ),
            btn_text="👑 Gia Hạn Gói PRO VIP Trên Web ($100)",
            on_click=lambda: self.open_web_renewal("P1"),
        )

        cards_row.addWidget(self.card_trial, 1)
        cards_row.addWidget(self.card_basic, 1)
        cards_row.addWidget(self.card_pro, 1)
        r_vbox.addLayout(cards_row, 1)

        guide_lbl = QLabel(
            "💡 <b>QUY TRÌNH ĐỒNG BỘ TỰ ĐỘNG VỚI WEB:</b> "
            "1) Cài phần mềm bình thường ➔ 2) Đăng ký/Đăng nhập ngay tại Tab này để nhận <b>7 Ngày Dùng Thử</b> ➔ "
            "3) Định kỳ hàng giờ/hàng ngày Tool tự Ping lên Web kiểm tra thời gian còn lại (ký số chống giả mạo Ed25519) ➔ "
            "4) Khi hết hạn hoặc muốn dùng tính năng cao cấp, bấm <b>[Gia Hạn Trên Web]</b> rồi bấm <b>[🔄 Ping Web Kiểm Tra]</b> để mở khóa tức thì!"
        )
        guide_lbl.setWordWrap(True)
        guide_lbl.setStyleSheet(
            "background-color: #171130; color: #e9d5ff; border: 1px solid #8b5cf6; "
            "border-radius: 7px; padding: 7px 10px; font-size: 11.5px;"
        )
        r_vbox.addWidget(guide_lbl)
        root.addWidget(right_box, 1)

        self._switch_mode("LOGIN")
        self._refresh_providers_visibility()

    def _create_plan_card(self, title: str, price: str, accent: str, bg: str, features_html: str, btn_text: str, on_click):
        card = QFrame()
        card.setProperty("base_bg", bg)
        card.setProperty("base_accent", accent)
        card.setStyleSheet(
            f"QFrame {{ background-color: {bg}; border: 1.5px solid {accent}; border-radius: 10px; padding: 8px; }}"
        )
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(6, 6, 6, 6)
        vbox.setSpacing(6)

        tag_lbl = QLabel("GÓI BẢN QUYỀN")
        tag_lbl.setAlignment(Qt.AlignCenter)
        tag_lbl.setStyleSheet(
            "background-color: #1e293b; color: #fde047; border-radius: 5px; padding: 2px 6px; font-size: 10.5px; font-weight: bold; border: none;"
        )
        vbox.addWidget(tag_lbl)

        t_lbl = QLabel(title)
        t_lbl.setAlignment(Qt.AlignCenter)
        t_lbl.setStyleSheet("color: #fde047; font-size: 13.5px; font-weight: bold; border: none;")
        vbox.addWidget(t_lbl)

        p_lbl = QLabel(price)
        p_lbl.setAlignment(Qt.AlignCenter)
        p_lbl.setStyleSheet("color: #ffffff; font-size: 12px; font-weight: bold; border: none;")
        vbox.addWidget(p_lbl)

        f_lbl = QLabel(features_html)
        f_lbl.setWordWrap(True)
        f_lbl.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        f_lbl.setStyleSheet("color: #e2e8f0; font-size: 11.5px; line-height: 1.35; border: none;")
        vbox.addWidget(f_lbl, 1)

        btn = QPushButton(btn_text)
        btn.setFixedHeight(34)
        btn.setStyleSheet(
            f"background-color: {accent}; color: #020617; border-radius: 7px; font-size: 11.5px; font-weight: bold; padding: 4px 8px;"
        )
        btn.clicked.connect(on_click)
        vbox.addWidget(btn)
        return card, tag_lbl, btn

    def _refresh_providers_visibility(self):
        srv_url = self._get_selected_server_url()
        if not srv_url or srv_url.upper() == "OFFLINE":
            self.btn_google_oauth.setVisible(False)
            self.chk_google_require_key.setVisible(False)
            self.btn_mode_otp.setVisible(False)
            return
        self._prov_cfg_worker = ProvidersConfigWorker(self.auth_mgr, srv_url)
        self._prov_cfg_worker.finished_signal.connect(self._on_providers_cfg_loaded)
        self._prov_cfg_worker.start()

    def _on_providers_cfg_loaded(self, cfg: object):
        d = dict(cfg) if isinstance(cfg, dict) else {}
        g_ok = bool(d.get("googleConfigured"))
        m_ok = bool(d.get("realMailConfigured"))
        self.btn_google_oauth.setVisible(g_ok)
        self.chk_google_require_key.setVisible(g_ok and m_ok)
        self.btn_mode_otp.setVisible(m_ok)
        if not m_ok and self._mode == "EMAIL_OTP":
            self._switch_mode("LOGIN")

    def _on_server_combo_changed(self):
        is_custom = self.cb_server.currentData() == "CUSTOM"
        self.inp_custom_server.setVisible(is_custom)
        new_srv = self._get_selected_server_url()
        if new_srv:
            self.auth_mgr.server_url = self.auth_mgr.normalize_server_url(new_srv)
            self.auth_mgr.save_state_to_disk()
        self._refresh_providers_visibility()

    def _on_ping_schedule_changed(self):
        code = str(self.cb_ping_schedule.currentData() or "HOURLY")
        self.auth_mgr.ping_schedule_mode = code
        self.auth_mgr.save_state_to_disk()
        self.schedule_changed_signal.emit(self.auth_mgr.get_ping_interval_seconds())

    def _get_selected_server_url(self) -> str:
        sel = str(self.cb_server.currentData() or "http://localhost:4000")
        if sel == "CUSTOM":
            return self.inp_custom_server.text().strip()
        return sel

    def _fill_quick(self, email: str, pw: str):
        self._switch_mode("LOGIN")
        self.inp_email.setText(email)
        self.inp_password.setText(pw)

    def _focus_register_trial(self):
        if self.auth_mgr.authenticated:
            self.open_web_renewal("")
            return
        self._switch_mode("REGISTER")
        self.inp_email.setFocus()

    def _switch_mode(self, mode: str):
        self._mode = mode
        is_reg = mode == "REGISTER"
        is_otp = mode == "EMAIL_OTP"
        self.lbl_name.setVisible(is_reg)
        self.inp_name.setVisible(is_reg)
        self.lbl_pw.setVisible(not is_otp)
        self.inp_password.setVisible(not is_otp)
        self.lbl_otp.setVisible(is_otp)
        self.otp_row_widget.setVisible(is_otp)
        self.lbl_ref.setVisible(True)
        self.inp_ref.setVisible(True)

        inactive_style = (
            "background-color: #1e293b; color: #94a3b8; border: 1px solid #334155; "
            "border-radius: 6px; padding: 6px; font-weight: bold;"
        )
        self.btn_mode_login.setStyleSheet(inactive_style)
        self.btn_mode_otp.setStyleSheet(inactive_style)
        self.btn_mode_reg.setStyleSheet(inactive_style)

        if is_reg:
            self.btn_mode_reg.setStyleSheet(
                "background-color: #059669; color: #fde047; border: 1.5px solid #34d399; border-radius: 6px; padding: 6px; font-weight: bold;"
            )
            self.btn_submit_auth.setText("🎁 ĐĂNG KÝ & NHẬN NGAY 7 NGÀY DÙNG THỬ")
        elif is_otp:
            self.btn_mode_otp.setStyleSheet(
                "background-color: #d97706; color: #ffffff; border: 1.5px solid #fde047; border-radius: 6px; padding: 6px; font-weight: bold;"
            )
            self.btn_submit_auth.setText("✅ XÁC NHẬN KEY MAIL & CẤP QUYỀN ĐĂNG NHẬP")
        else:
            self.btn_mode_login.setStyleSheet(
                "background-color: #2563eb; color: #ffffff; border: 1.5px solid #60a5fa; border-radius: 6px; padding: 6px; font-weight: bold;"
            )
            self.btn_submit_auth.setText("🚀 ĐĂNG NHẬP / KÍCH HOẠT NGAY 7 NGÀY DÙNG THỬ")

    def _on_send_email_otp_clicked(self):
        if self._otp_worker is not None and self._otp_worker.isRunning():
            return
        email_txt = self.inp_email.text().strip()
        if not email_txt or "@" not in email_txt:
            QMessageBox.warning(self, "Thiếu Email", "Vui lòng nhập địa chỉ Email / Gmail cần nhận Key xác nhận!")
            return
        srv_url = self._get_selected_server_url()
        self.btn_send_otp.setEnabled(False)
        self.btn_send_otp.setText("⏳ Đang gửi...")
        self.lbl_form_msg.setStyleSheet("color: #fde047; font-size: 11.5px; font-weight: bold;")
        self.lbl_form_msg.setText(f"⏳ Đang yêu cầu Web Server gửi Key xác nhận tới {email_txt}...")

        self._otp_worker = EmailOtpSendWorker(self.auth_mgr, email_txt, srv_url)
        self._otp_worker.finished_signal.connect(self._on_send_email_otp_done)
        self._otp_worker.start()

    def _on_send_email_otp_done(self, ok: bool, msg: str, dev_key: str, handoff_code: str):
        self.btn_send_otp.setEnabled(True)
        self.btn_send_otp.setText("📨 Gửi lại Key")
        if ok:
            if dev_key:
                self.inp_otp.setText(dev_key)
            self.inp_otp.setFocus()
            self.lbl_form_msg.setStyleSheet("color: #4ade80; font-size: 11.5px; font-weight: bold;")
            self.lbl_form_msg.setText(f"✅ {msg}")
            # Chạy ngầm theo dõi nếu người dùng bấm thẳng nút [✅ CẤP QUYỀN ĐĂNG NHẬP NGAY] trong Email!
            if handoff_code:
                if self._mail_link_poll_worker is not None and self._mail_link_poll_worker.isRunning():
                    self._mail_link_poll_worker.cancel()
                self._mail_link_poll_worker = DesktopBrowserHandoffWorker(
                    auth_mgr=self.auth_mgr,
                    server_url=self._get_selected_server_url(),
                    remember_me=self.chk_remember.isChecked(),
                    existing_handoff_code=handoff_code,
                )
                self._mail_link_poll_worker.finished_signal.connect(self._on_mail_link_approved)
                self._mail_link_poll_worker.start()
        else:
            self.lbl_form_msg.setStyleSheet("color: #f87171; font-size: 11.5px; font-weight: bold;")
            self.lbl_form_msg.setText(f"❌ {msg}")
            QMessageBox.warning(self, "Không gửi được Key", msg)

    def _on_mail_link_approved(self, ok: bool, msg: str):
        if ok and not self.auth_mgr.is_expired or (ok and self.auth_mgr.authenticated):
            self._on_auth_worker_done(True, msg)

    def _on_google_handoff_clicked(self):
        if self._handoff_worker is not None and self._handoff_worker.isRunning():
            self._handoff_worker.cancel()
            self.btn_google_oauth.setText("🔵 MỞ FORM CHỌN TÀI KHOẢN GOOGLE (CLICK CẤP QUYỀN ĐĂNG NHẬP)")
            self.btn_google_oauth.setStyleSheet(
                "background-color: #f8fafc; color: #0f172a; border: 2px solid #38bdf8; "
                "border-radius: 7px; font-size: 12px; font-weight: bold;"
            )
            return

        srv_url = self._get_selected_server_url()
        self.btn_google_oauth.setText("🛑 ĐANG CHỜ CHỌN TÀI KHOẢN TRÊN TRÌNH DUYỆT... (BẤM ĐỂ HỦY)")
        self.btn_google_oauth.setStyleSheet(
            "background-color: #78350f; color: #fef08a; border: 2px solid #fbbf24; "
            "border-radius: 7px; font-size: 12px; font-weight: bold;"
        )
        self.lbl_form_msg.setStyleSheet("color: #fde047; font-size: 11.5px; font-weight: bold;")
        self.lbl_form_msg.setText("⏳ Đang tự động mở Form Chọn Tài Khoản Google trên trình duyệt...")

        self._handoff_worker = DesktopBrowserHandoffWorker(
            auth_mgr=self.auth_mgr,
            server_url=srv_url,
            remember_me=self.chk_remember.isChecked(),
            require_email_key=self.chk_google_require_key.isChecked(),
        )
        self._handoff_worker.status_signal.connect(self.lbl_form_msg.setText)
        self._handoff_worker.finished_signal.connect(self._on_google_handoff_done)
        self._handoff_worker.start()

    def _on_google_handoff_done(self, ok: bool, msg: str):
        self.btn_google_oauth.setText("🔵 MỞ FORM CHỌN TÀI KHOẢN GOOGLE (CLICK CẤP QUYỀN ĐĂNG NHẬP)")
        self.btn_google_oauth.setStyleSheet(
            "background-color: #f8fafc; color: #0f172a; border: 2px solid #38bdf8; "
            "border-radius: 7px; font-size: 12px; font-weight: bold;"
        )
        self._on_auth_worker_done(ok, msg)

    def _on_submit_auth(self):
        if self._worker is not None and self._worker.isRunning():
            return
        srv_url = self._get_selected_server_url()
        if self.cb_server.currentData() == "CUSTOM" and not srv_url:
            QMessageBox.warning(self, "Thiếu địa chỉ Server", "Vui lòng nhập đường dẫn Web Server!")
            return
        raw_otp_digits = "".join(ch for ch in self.inp_otp.text().strip() if ch.isdigit())
        if self._mode == "EMAIL_OTP" and len(raw_otp_digits) < 6:
            self._on_send_email_otp_clicked()
            return
        self.btn_submit_auth.setEnabled(False)
        self.lbl_form_msg.setStyleSheet("color: #fde047; font-size: 11.5px; font-weight: bold;")
        self.lbl_form_msg.setText("⏳ Đang kết nối Web Server xác thực tài khoản & kiểm tra hạn dùng...")

        self._worker = AuthRequestWorker(
            auth_mgr=self.auth_mgr,
            action=self._mode,
            email=self.inp_email.text().strip(),
            password=self.inp_password.text(),
            server_url=srv_url,
            remember_me=self.chk_remember.isChecked(),
            auto_login=self.chk_remember.isChecked(),
            full_name=self.inp_name.text().strip(),
            ref_code=self.inp_ref.text().strip(),
            otp_code=self.inp_otp.text().strip(),
        )
        self._worker.finished_signal.connect(self._on_auth_worker_done)
        self._worker.start()

    def _on_auth_worker_done(self, ok: bool, msg: str):
        self.btn_submit_auth.setEnabled(True)
        if ok:
            self.lbl_form_msg.setStyleSheet("color: #4ade80; font-size: 11.5px; font-weight: bold;")
            self.lbl_form_msg.setText(f"✅ {msg}")
            self.refresh_panel_state()
            self.auth_changed_signal.emit()
        else:
            self.lbl_form_msg.setStyleSheet("color: #f87171; font-size: 11.5px; font-weight: bold;")
            self.lbl_form_msg.setText(f"❌ {msg.splitlines()[0]}")
            QMessageBox.warning(self, "Không thể xác thực", msg)

    def _on_manual_ping_clicked(self):
        srv_url = self._get_selected_server_url()
        if srv_url:
            self.auth_mgr.server_url = self.auth_mgr.normalize_server_url(srv_url)
            self.auth_mgr.save_state_to_disk()
        self.request_ping_signal.emit(True)

    def _on_logout_clicked(self):
        self.auth_mgr.logout()
        self.refresh_panel_state()
        self.auth_changed_signal.emit()

    def open_web_renewal(self, plan_code: str = ""):
        path = f"/dashboard?tab=wallet&buy={plan_code}" if plan_code else "/dashboard?tab=wallet"
        url = self.auth_mgr.get_web_portal_url(path)
        webbrowser.open(url)

    def _on_copy_affiliate_link_clicked(self):
        inv_url = self.auth_mgr.get_affiliate_invite_link()
        QApplication.clipboard().setText(inv_url)
        self.btn_copy_aff_link.setText("✅ Đã Copy Link!")
        QMessageBox.information(
            self,
            "Đã sao chép Link mời Affiliate 15%",
            f"Đã copy Link giới thiệu của bạn:\n{inv_url}\n\n"
            "• Gửi link này cho bạn bè đăng ký / tải Tool: mỗi khi người mới mua hoặc gia hạn gói BASIC / PRO VIP, "
            "hệ thống sẽ TỰ ĐỘNG CỘNG NGAY 15% hoa hồng vào tài khoản của bạn để quy đổi gia hạn thêm ngày sử dụng Tool miễn phí!",
        )
        self.btn_copy_aff_link.setText("📋 Copy Link Mời 15%")

    def _on_open_affiliate_web_clicked(self):
        webbrowser.open(self.auth_mgr.get_web_portal_url("/dashboard?tab=affiliate"))

    def _on_convert_affiliate_clicked(self):
        if self._aff_convert_worker is not None and self._aff_convert_worker.isRunning():
            return
        self.btn_aff_convert.setEnabled(False)
        self.btn_aff_convert.setText("⏳ Đang cộng thêm ngày...")
        self._aff_convert_worker = AffiliateConvertWorker(self.auth_mgr)
        self._aff_convert_worker.finished_signal.connect(self._on_convert_affiliate_done)
        self._aff_convert_worker.start()

    def _on_convert_affiliate_done(self, ok: bool, msg: str):
        self.btn_aff_convert.setEnabled(True)
        self.btn_aff_convert.setText("⏳ Dùng Hoa Hồng Cộng Thêm Ngày")
        self.refresh_panel_state()
        if ok:
            self.auth_changed_signal.emit()
            QMessageBox.information(self, "Gia hạn bằng Hoa hồng thành công", msg)
        else:
            QMessageBox.warning(self, "Chưa thể quy đổi thêm ngày", msg)

    def refresh_panel_state(self):
        mat = self.auth_mgr.get_feature_access_matrix()
        st = mat["state"]

        if self.auth_mgr.authenticated:
            self.auth_stack.setCurrentIndex(1)
            u = self.auth_mgr.user or {}
            sub = self.auth_mgr.subscription or {}
            bal = float(u.get("usdBalance", 0.0) or 0.0)
            comm_bal = float(u.get("commissionBalance", 0.0) or 0.0)
            comm_total = float(u.get("totalCommissionEarned", 0.0) or 0.0)
            ref_code = str(u.get("refCode", "") or "N/A")
            inv_link = self.auth_mgr.get_affiliate_invite_link()
            self.inp_aff_link.setText(inv_link)
            self.lbl_aff_stats.setText(
                f"🔗 Mã mời của bạn: <b style='color:#fde047;'>{ref_code}</b> &nbsp;|&nbsp; "
                f"👥 Khách F1: <b style='color:#38bdf8;'>{self.auth_mgr.f1_count} người</b><br>"
                f"⏳ Hoa hồng gia hạn Tool: <b style='color:#4ade80;'>${comm_bal:,.2f}</b> &nbsp;|&nbsp; "
                f"🏆 Đã tích lũy: <b style='color:#fde047;'>${comm_total:,.2f}</b>"
            )
            exp_raw = str(sub.get("expiresAt", "") or "")
            exp_vn = exp_raw[:19].replace("T", " ") + " UTC" if exp_raw else "N/A"
            srv_time_vn = (
                self.auth_mgr.last_server_time_iso[:19].replace("T", " ") + " UTC"
                if self.auth_mgr.last_server_time_iso
                else "Theo giờ chuẩn Server"
            )
            rem_color = "#f87171" if self.auth_mgr.is_expired else "#4ade80"
            warn_html = (
                f"<br>⚠️ <b style='color:#fbbf24;'>Cảnh báo MT5:</b> {self.auth_mgr.mt5_sync_warning}"
                if self.auth_mgr.mt5_sync_warning
                else ""
            )
            self.lbl_profile_details.setText(
                f"👤 <b>Tài khoản:</b> <span style='color:#fde047;'>{u.get('fullName', '')}</span> ({u.get('email', '')})<br>"
                f"💰 <b>Số dư Ví Web:</b> <b style='color:#4ade80;'>${bal:,.2f} USD</b><br>"
                f"🏆 <b>Gói hiện tại:</b> <b style='color:#38bdf8;'>{sub.get('planName', '')} [{sub.get('tier', '')}]</b><br>"
                f"⏳ <b>Thời hạn còn lại:</b> <b style='color:{rem_color};'>{self.auth_mgr.get_remaining_days_text()}</b> (Hết hạn: {exp_vn})<br>"
                f"🕒 <b>Giờ chuẩn Web Server:</b> {srv_time_vn}<br>"
                f"🔑 <b>License Key:</b> <code style='color:#fde047;'>{sub.get('licenseKey', 'N/A')}</code><br>"
                f"📡 <b>Phản hồi Ping gần nhất:</b> <span style='color:#a7f3d0;'>{self.auth_mgr.last_status_message}</span>"
                f"{warn_html}"
            )
        else:
            self.auth_stack.setCurrentIndex(0)

        self.tier_live_banner.setStyleSheet(
            f"background-color: {mat['banner_color']}; color: #fef08a; border: 2px solid {mat['border_color']}; "
            "border-radius: 8px; padding: 7px 10px; font-size: 12px;"
        )
        self.tier_live_banner.setText(f"<b>{mat['badge_text']}</b><br><span style='color:#f8fafc;'>{mat['summary_vn']}</span>")

        # Làm nổi bật thẻ gói đang áp dụng
        for card_w, tag_w, match_states, default_tag in (
            (self.card_trial, self.lbl_trial_tag, ("TRIAL_7D",), "7 NGÀY ĐẦU MIỄN PHÍ"),
            (self.card_basic, self.lbl_basic_tag, ("BASIC",), "PHỔ BIẾN CHO TK REAL NHỎ"),
            (self.card_pro, self.lbl_pro_tag, ("PRO",), "🔥 KHUYẾN NGHỊ — MỞ FULL 100%"),
        ):
            bg = card_w.property("base_bg")
            ac = card_w.property("base_accent")
            if st in match_states:
                card_w.setStyleSheet(
                    f"QFrame {{ background-color: {bg}; border: 3px solid #fde047; border-radius: 10px; padding: 8px; }}"
                )
                tag_w.setText("✅ ĐANG SỬ DỤNG GÓI NÀY")
                tag_w.setStyleSheet(
                    "background-color: #059669; color: #ffffff; border-radius: 5px; padding: 3px 6px; font-size: 11px; font-weight: bold; border: none;"
                )
            elif st == "EXPIRED" and card_w is self.card_trial and str((self.auth_mgr.subscription or {}).get("tier", "")).upper() == "FREE":
                card_w.setStyleSheet(
                    "QFrame { background-color: #3b0a0a; border: 2.5px solid #ef4444; border-radius: 10px; padding: 8px; }"
                )
                tag_w.setText("⛔ ĐÃ HẾT 7 NGÀY DÙNG THỬ")
                tag_w.setStyleSheet(
                    "background-color: #dc2626; color: #ffffff; border-radius: 5px; padding: 3px 6px; font-size: 11px; font-weight: bold; border: none;"
                )
            else:
                card_w.setStyleSheet(
                    f"QFrame {{ background-color: {bg}; border: 1.5px solid {ac}; border-radius: 10px; padding: 8px; }}"
                )
                tag_w.setText(default_tag)
                tag_w.setStyleSheet(
                    "background-color: #1e293b; color: #fde047; border-radius: 5px; padding: 2px 6px; font-size: 10.5px; font-weight: bold; border: none;"
                )

