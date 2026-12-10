import datetime
import json
import os
import sys
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

_TOUR_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
ONBOARDING_STATE_FILE = os.path.join(_TOUR_BASE_DIR, "ui_onboarding_state.json")
ONBOARDING_TOUR_VERSION = "2.8"


def should_auto_show_onboarding() -> bool:
    """Kiểm tra xem đây có phải lần đầu mở phần mềm sau khi cài đặt không."""
    if not os.path.exists(ONBOARDING_STATE_FILE):
        return True
    try:
        with open(ONBOARDING_STATE_FILE, "r", encoding="utf-8") as rf:
            data = json.load(rf)
        return not bool(data.get("completed", False))
    except Exception:
        return True


def save_onboarding_completed(completed: bool = True) -> None:
    payload = {
        "completed": bool(completed),
        "version": ONBOARDING_TOUR_VERSION,
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    try:
        with open(ONBOARDING_STATE_FILE, "w", encoding="utf-8") as wf:
            json.dump(payload, wf, indent=2, ensure_ascii=False)
    except Exception:
        pass


class OnboardingTourOverlay(QWidget):
    """
    Lớp phủ Spotlight & Tooltip Bubble Tương Tác (Siêu nhẹ 0% CPU Idle — Không dùng hiệu ứng Blur nặng):
    - Tự động khoanh sáng (Spotlight Cutout) đúng khu vực quan trọng đang giới thiệu.
    - Làm nổi bật đặc biệt các tính năng Trí Tuệ Nhân Tạo (AI Quant 18D, AI Tự Chọn Khung & PP, Cố Vấn AI, AI Chặn Bẫy).
    - Tự động chuyển Tab tương ứng và trả về Tab gốc khi kết thúc.
    """

    def __init__(
        self,
        main_window: QWidget,
        steps: List[Dict],
        initial_tab_index: int = 0,
    ):
        super().__init__(main_window)
        self.main_window = main_window
        self.steps = list(steps)
        self.initial_tab_index = int(initial_tab_index)
        self.current_idx = 0
        self._spotlight_rect = QRect()
        self._arrow_from = QPointF()
        self._arrow_to = QPointF()
        self._is_ai_step = True

        self.setObjectName("OnboardingTourOverlay")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setFocusPolicy(Qt.StrongFocus)

        self._build_callout_card()
        self.main_window.installEventFilter(self)
        self.setGeometry(self.main_window.rect())
        self.show()
        self.raise_()
        self.setFocus()
        self._apply_step(0)

    def _build_callout_card(self):
        self.card = QFrame(self)
        self.card.setObjectName("TourCalloutCard")
        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(14, 12, 14, 12)
        card_lay.setSpacing(8)

        # Hàng 1: Huy hiệu AI / Bước + Nút Bỏ qua nhanh
        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        self.lbl_badge = QLabel("")
        self.lbl_badge.setStyleSheet(
            "background-color: #4c1d95; color: #fde047; border: 1px solid #c084fc; "
            "border-radius: 5px; padding: 3px 8px; font-size: 11px; font-weight: bold;"
        )
        self.btn_close_top = QPushButton("✖ Bỏ qua")
        self.btn_close_top.setCursor(Qt.PointingHandCursor)
        self.btn_close_top.setFixedHeight(24)
        self.btn_close_top.setStyleSheet(
            "QPushButton { background-color: #1e293b; color: #cbd5e1; border: 1px solid #475569; "
            "border-radius: 5px; padding: 2px 8px; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover { background-color: #dc2626; color: #ffffff; border-color: #f87171; }"
        )
        self.btn_close_top.clicked.connect(self.finish_tour)
        top_row.addWidget(self.lbl_badge)
        top_row.addStretch()
        top_row.addWidget(self.btn_close_top)
        card_lay.addLayout(top_row)

        # Hàng 2: Tiêu đề tính năng nổi bật
        self.lbl_title = QLabel("")
        self.lbl_title.setWordWrap(True)
        self.lbl_title.setStyleSheet(
            "color: #fde047; font-size: 14px; font-weight: bold; border: none; background: transparent;"
        )
        card_lay.addWidget(self.lbl_title)

        # Hàng 3: Nội dung giải thích ngắn gọn, súc tích
        self.lbl_body = QLabel("")
        self.lbl_body.setWordWrap(True)
        self.lbl_body.setTextFormat(Qt.RichText)
        self.lbl_body.setStyleSheet(
            "color: #f1f5f9; font-size: 12px; line-height: 1.4; border: none; background: transparent;"
        )
        card_lay.addWidget(self.lbl_body)

        # Hàng 4: Thanh chấm tiến độ (Dots)
        self.lbl_dots = QLabel("")
        self.lbl_dots.setAlignment(Qt.AlignCenter)
        self.lbl_dots.setStyleSheet("font-size: 12px; font-weight: bold; border: none; background: transparent;")
        card_lay.addWidget(self.lbl_dots)

        # Hàng 5: Tùy chọn không hiện lại + Nút Trước / Tiếp theo
        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        self.chk_dont_show = QCheckBox("Không tự hiện lại lần sau")
        self.chk_dont_show.setChecked(True)
        self.chk_dont_show.setStyleSheet(
            "color: #94a3b8; font-size: 11px; font-weight: bold; background: transparent;"
        )

        self.btn_prev = QPushButton("⬅ Trước")
        self.btn_prev.setCursor(Qt.PointingHandCursor)
        self.btn_prev.setFixedHeight(32)
        self.btn_prev.setStyleSheet(
            "QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #475569; "
            "border-radius: 6px; padding: 4px 11px; font-size: 11.5px; font-weight: bold; }"
            "QPushButton:hover { background-color: #334155; }"
            "QPushButton:disabled { color: #64748b; background-color: #0f172a; border-color: #1e293b; }"
        )
        self.btn_prev.clicked.connect(self._go_prev)

        self.btn_next = QPushButton("Tiếp Theo ➔")
        self.btn_next.setCursor(Qt.PointingHandCursor)
        self.btn_next.setFixedHeight(32)
        self.btn_next.clicked.connect(self._go_next)

        nav_row.addWidget(self.chk_dont_show)
        nav_row.addStretch()
        nav_row.addWidget(self.btn_prev)
        nav_row.addWidget(self.btn_next)
        card_lay.addLayout(nav_row)

    def _compute_target_rect(self, getter: Optional[Callable[[], List[QWidget]]]) -> QRect:
        if getter is None:
            return QRect()
        try:
            widgets = [w for w in (getter() or []) if w is not None and w.isVisible()]
        except Exception:
            widgets = []
        if not widgets:
            return QRect()

        combined: Optional[QRect] = None
        for w in widgets:
            tl = w.mapTo(self.main_window, QPoint(0, 0))
            wr = QRect(tl, w.size())
            combined = wr if combined is None else combined.united(wr)

        if combined is None:
            return QRect()

        # Giới hạn khung khoanh sáng gọn đẹp bên trong cửa sổ chính
        win_r = self.main_window.rect().adjusted(4, 4, -4, -4)
        return combined.intersected(win_r)

    def _apply_step(self, index: int):
        if not self.steps:
            self.finish_tour()
            return
        self.current_idx = max(0, min(index, len(self.steps) - 1))
        step = self.steps[self.current_idx]

        tab_idx = step.get("tab_index", None)
        if tab_idx is not None and hasattr(self.main_window, "tabs"):
            if tab_idx == -1:
                self.main_window.tabs.setCurrentIndex(self.initial_tab_index)
            elif 0 <= int(tab_idx) < self.main_window.tabs.count():
                self.main_window.tabs.setCurrentIndex(int(tab_idx))
            QApplication.processEvents()

        self._is_ai_step = bool(step.get("is_ai", True))
        total = len(self.steps)
        step_num = self.current_idx + 1

        badge_prefix = step.get("badge", "🧠 TÍNH NĂNG AI TRỌNG TÂM" if self._is_ai_step else "📌 KHU VỰC QUAN TRỌNG")
        self.lbl_badge.setText(f"{badge_prefix}  •  Bước {step_num}/{total}")
        if self._is_ai_step:
            self.lbl_badge.setStyleSheet(
                "background-color: #581c87; color: #fde047; border: 1px solid #e879f9; "
                "border-radius: 5px; padding: 3px 9px; font-size: 11px; font-weight: bold;"
            )
            self.card.setStyleSheet(
                "QFrame#TourCalloutCard { background-color: #120d26; border: 2.5px solid #a855f7; border-radius: 12px; }"
            )
        else:
            self.lbl_badge.setStyleSheet(
                "background-color: #0c4a6e; color: #fde047; border: 1px solid #38bdf8; "
                "border-radius: 5px; padding: 3px 9px; font-size: 11px; font-weight: bold;"
            )
            self.card.setStyleSheet(
                "QFrame#TourCalloutCard { background-color: #0b172a; border: 2.5px solid #38bdf8; border-radius: 12px; }"
            )

        self.lbl_title.setText(step.get("title", ""))
        self.lbl_body.setText(step.get("body_html", ""))

        dots_parts = []
        for i in range(total):
            if i == self.current_idx:
                color = "#fde047" if self._is_ai_step else "#38bdf8"
                dots_parts.append(f"<span style='color:{color}; font-size:14px;'>●</span>")
            elif i < self.current_idx:
                dots_parts.append("<span style='color:#10b981;'>●</span>")
            else:
                dots_parts.append("<span style='color:#475569;'>○</span>")
        self.lbl_dots.setText(" &nbsp; ".join(dots_parts))

        self.btn_prev.setEnabled(self.current_idx > 0)
        is_last = self.current_idx == total - 1
        if is_last:
            self.btn_next.setText("🚀 Bắt Đầu Sử Dụng Ngay!")
            self.btn_next.setStyleSheet(
                "QPushButton { background-color: #059669; color: #fde047; border: 1.5px solid #fde047; "
                "border-radius: 6px; padding: 4px 13px; font-size: 12px; font-weight: bold; }"
                "QPushButton:hover { background-color: #10b981; color: #022c22; }"
            )
        else:
            self.btn_next.setText("Tiếp Theo ➔")
            btn_bg = "#7c3aed" if self._is_ai_step else "#0284c7"
            btn_bd = "#fde047" if self._is_ai_step else "#7dd3fc"
            self.btn_next.setStyleSheet(
                f"QPushButton {{ background-color: {btn_bg}; color: #ffffff; border: 1.5px solid {btn_bd}; "
                "border-radius: 6px; padding: 4px 13px; font-size: 12px; font-weight: bold; }"
                "QPushButton:hover { background-color: #9333ea; }"
            )

        self._reposition_overlay_and_card()

    def _reposition_overlay_and_card(self):
        self.setGeometry(self.main_window.rect())
        step = self.steps[self.current_idx] if self.steps else {}
        self._spotlight_rect = self._compute_target_rect(step.get("target_getter"))

        win_w = max(400, self.width())
        win_h = max(320, self.height())
        card_w = min(475, max(340, win_w - 36))
        self.card.setFixedWidth(card_w)
        self.card.adjustSize()
        card_h = max(195, self.card.sizeHint().height())
        self.card.setFixedHeight(card_h)

        margin = 16
        gap = 18
        sp = self._spotlight_rect

        if sp.isNull() or not sp.isValid():
            cx = (win_w - card_w) // 2
            cy = (win_h - card_h) // 2
            self.card.move(max(margin, cx), max(margin, cy))
            self._arrow_from = QPointF()
            self._arrow_to = QPointF()
            self.update()
            return

        space_below = win_h - sp.bottom() - margin
        space_above = sp.top() - margin
        space_right = win_w - sp.right() - margin
        space_left = sp.left() - margin

        # Chọn vị trí đặt hộp Tooltip không che khuất vùng đang khoanh sáng
        if space_below >= card_h + gap:
            cx = sp.center().x() - card_w // 2
            cy = sp.bottom() + gap
        elif space_above >= card_h + gap:
            cx = sp.center().x() - card_w // 2
            cy = sp.top() - card_h - gap
        elif space_right >= card_w + gap:
            cx = sp.right() + gap
            cy = sp.center().y() - card_h // 2
        elif space_left >= card_w + gap:
            cx = sp.left() - card_w - gap
            cy = sp.center().y() - card_h // 2
        else:
            # Khi vùng khoanh sáng chiếm khung lớn (VD: cột Trái của Tab 3/Tab 4), đặt sang góc đối diện thoáng nhất
            cx = (win_w - card_w - margin - 8) if sp.center().x() < win_w // 2 else (margin + 8)
            cy = max(margin + 36, min(win_h - card_h - margin, sp.top() + 24))

        cx = max(margin, min(cx, win_w - card_w - margin))
        cy = max(margin, min(cy, win_h - card_h - margin))
        self.card.move(cx, cy)

        card_rect = QRectF(self.card.geometry())
        sp_f = QRectF(sp).adjusted(-5, -5, 5, 5)

        # Tính điểm nối mũi tên chỉ dẫn trực quan từ Hộp Tooltip -> Vùng Spotlight
        if card_rect.top() >= sp_f.bottom():
            ax = max(sp_f.left() + 16, min(sp_f.right() - 16, card_rect.center().x()))
            self._arrow_from = QPointF(ax, card_rect.top())
            self._arrow_to = QPointF(ax, sp_f.bottom() + 2)
        elif card_rect.bottom() <= sp_f.top():
            ax = max(sp_f.left() + 16, min(sp_f.right() - 16, card_rect.center().x()))
            self._arrow_from = QPointF(ax, card_rect.bottom())
            self._arrow_to = QPointF(ax, sp_f.top() - 2)
        elif card_rect.left() >= sp_f.right():
            ay = max(sp_f.top() + 16, min(sp_f.bottom() - 16, card_rect.center().y()))
            self._arrow_from = QPointF(card_rect.left(), ay)
            self._arrow_to = QPointF(sp_f.right() + 2, ay)
        elif card_rect.right() <= sp_f.left():
            ay = max(sp_f.top() + 16, min(sp_f.bottom() - 16, card_rect.center().y()))
            self._arrow_from = QPointF(card_rect.right(), ay)
            self._arrow_to = QPointF(sp_f.left() - 2, ay)
        else:
            self._arrow_from = QPointF()
            self._arrow_to = QPointF()

        self.update()

    def _go_prev(self):
        if self.current_idx > 0:
            self._apply_step(self.current_idx - 1)

    def _go_next(self):
        if self.current_idx < len(self.steps) - 1:
            self._apply_step(self.current_idx + 1)
        else:
            self.finish_tour()

    def finish_tour(self):
        save_onboarding_completed(bool(self.chk_dont_show.isChecked()))
        if hasattr(self.main_window, "tabs") and 0 <= self.initial_tab_index < self.main_window.tabs.count():
            self.main_window.tabs.setCurrentIndex(self.initial_tab_index)
        self.main_window.removeEventFilter(self)
        self.close()

    def eventFilter(self, watched, event):
        if watched is self.main_window and event.type() == QEvent.Resize:
            self._reposition_overlay_and_card()
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key_Escape:
            self.finish_tour()
            return
        if event.key() in (Qt.Key_Right, Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self._go_next()
            return
        if event.key() == Qt.Key_Left:
            self._go_prev()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        full_path = QPainterPath()
        full_path.addRect(QRectF(self.rect()))

        if not self._spotlight_rect.isNull() and self._spotlight_rect.isValid():
            spot = QRectF(self._spotlight_rect).adjusted(-5, -5, 5, 5)
            spot_path = QPainterPath()
            spot_path.addRoundedRect(spot, 9.0, 9.0)
            dim_path = full_path.subtracted(spot_path)
            painter.fillPath(dim_path, QColor(4, 7, 19, 175))

            # Vẽ viền Spotlight đôi làm nổi bật mạnh vùng tính năng AI / Khu vực trọng tâm
            if self._is_ai_step:
                outer_color = QColor(168, 85, 247, 130)
                inner_color = QColor("#fde047")
                tag_bg = QColor("#6d28d9")
                tag_text = "✨ AI NỔI BẬT"
            else:
                outer_color = QColor(56, 189, 248, 120)
                inner_color = QColor("#38bdf8")
                tag_bg = QColor("#0369a1")
                tag_text = "📌 TRỌNG TÂM"

            painter.setPen(QPen(outer_color, 6.0))
            painter.drawRoundedRect(spot.adjusted(-2, -2, 2, 2), 11.0, 11.0)

            painter.setPen(QPen(inner_color, 2.4))
            painter.drawRoundedRect(spot, 9.0, 9.0)

            # Nhãn nhỏ gắn trên góc khung Spotlight nếu phía trên còn chỗ
            if spot.top() >= 22:
                pill_rect = QRectF(spot.left(), spot.top() - 20, 98, 18)
                painter.setPen(Qt.NoPen)
                painter.setBrush(tag_bg)
                painter.drawRoundedRect(pill_rect, 4.0, 4.0)
                painter.setPen(QColor("#fde047"))
                f = QFont("Segoe UI", 8, QFont.Bold)
                painter.setFont(f)
                painter.drawText(pill_rect, Qt.AlignCenter, tag_text)

            # Mũi tên chỉ dẫn nối từ Hộp Tooltip tới Khung Spotlight
            if not self._arrow_from.isNull() and not self._arrow_to.isNull():
                painter.setPen(QPen(inner_color, 2.2, Qt.DashLine))
                painter.drawLine(self._arrow_from, self._arrow_to)

                # Đầu mũi tên tròn sáng tại đích Spotlight
                painter.setPen(Qt.NoPen)
                painter.setBrush(inner_color)
                painter.drawEllipse(self._arrow_to, 4.5, 4.5)
        else:
            painter.fillPath(full_path, QColor(4, 7, 19, 175))
