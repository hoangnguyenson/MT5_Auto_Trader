import datetime
import json
import os
import sys
import time
import urllib.request
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


_NEWS_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
CACHE_FILE = os.path.join(_NEWS_BASE_DIR, "news_calendar_cache.json")
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# Các từ khóa bản tin kinh tế cực mạnh có thể làm giật giá 50-300 pips trong vài giây
CRITICAL_NEWS_KEYWORDS = (
    "NON-FARM",
    "NONFARM",
    "NFP",
    "CPI",
    "INFLATION",
    "FOMC",
    "FEDERAL FUNDS RATE",
    "INTEREST RATE",
    "POWELL",
    "LAGARDE",
    "BAILEY",
    "UEDA",
    "CORE PCE",
    "GDP",
    "UNEMPLOYMENT CLAIMS",
    "UNEMPLOYMENT RATE",
    "RETAIL SALES",
    "ISM MANUFACTURING",
    "ISM SERVICES",
    "FLASH MANUFACTURING PMI",
    "FLASH SERVICES PMI",
    "JOLTS",
    "ADP NON-FARM",
    "PPI",
    "MONETARY POLICY",
    "BOJ",
    "ECB",
    "BOE",
)


def extract_symbol_currencies(symbol: str) -> List[str]:
    """Trích xuất các đồng tiền bị ảnh hưởng bởi tin tức từ tên cặp giao dịch"""
    s = symbol.upper()
    currencies = set()
    # Mọi cặp báo giá theo USD hoặc Vàng đều chịu tác động trực tiếp của tin USD
    if "USD" in s or "XAU" in s or "GOLD" in s:
        currencies.add("USD")
    if "EUR" in s:
        currencies.add("EUR")
    if "GBP" in s:
        currencies.add("GBP")
    if "JPY" in s:
        currencies.add("JPY")
    if "AUD" in s:
        currencies.add("AUD")
    if "CAD" in s:
        currencies.add("CAD")
    if "CHF" in s:
        currencies.add("CHF")
    if "NZD" in s:
        currencies.add("NZD")
    if not currencies:
        currencies.add("USD")
    return list(currencies)


class NewsAndShockGuard:
    """
    Hệ Thống Lá Chắn Tin Tức & Bảo Toàn Vốn 3 Tầng (3-Layer News & Volatility Shock Guard):
    1. Tầng 1 (Live Calendar): Tự động đồng bộ lịch kinh tế tuần từ ForexFactory/FairEconomy JSON API,
       nhận diện Tin Đỏ (High Impact) & Tin Trọng Yếu (NFP, CPI, FOMC, Lãi suất, GDP, PMI...).
       Khóa vào lệnh mới 30 phút trước tin & 30 phút sau tin.
    2. Tầng 2 (Macro Release Schedule Guard): Bảo vệ trong các khung giờ cố định công bố dữ liệu vĩ mô Mỹ/Âu
       (12:30 UTC / 13:30 UTC / 14:00 UTC / 18:00 UTC) ngay cả khi mất mạng hoặc khi chạy Backtest lịch sử.
    3. Tầng 3 (Real-Time Candle Shock & Whip-Saw Sensor): Phát hiện bão giá bất ngờ (tin chiến sự, địa chính trị,
       phát biểu đột xuất) khi biên độ nến > 2.5x ATR14 hoặc râu nến quét thanh khoản 2 đầu.
    """

    def __init__(self, pre_news_minutes: int = 30, post_news_minutes: int = 30):
        self.pre_news_minutes = pre_news_minutes
        self.post_news_minutes = post_news_minutes
        self.events: List[Dict] = []
        self.last_fetch_ts: float = 0.0
        self._load_cached_or_fetch()

    def _load_cached_or_fetch(self):
        """Đọc cache lịch kinh tế trên máy hoặc tải mới nếu cache đã cũ quá 4 tiếng"""
        now_ts = time.time()
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                cached_ts = float(data.get("fetched_at", 0.0))
                cached_events = data.get("events", [])
                if cached_events:
                    self.events = cached_events
                    self.last_fetch_ts = cached_ts
                if (now_ts - cached_ts) < 4 * 3600 and cached_events:
                    return
            except Exception:
                pass

        self.refresh_calendar_online()

    def refresh_calendar_online(self) -> int:
        """Tải lịch kinh tế trực tuyến từ FairEconomy (ForexFactory Mirror) với timeout ngắn không gây đơ UI"""
        now_ts = time.time()
        # Không gọi lại liên tục nếu vừa thử trong vòng 15 phút
        if (now_ts - self.last_fetch_ts) < 900 and self.events:
            return len(self.events)

        self.last_fetch_ts = now_ts
        try:
            req = urllib.request.Request(
                FF_CALENDAR_URL,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MT5QuantGuard/2.0"},
            )
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                raw_json = json.loads(resp.read().decode("utf-8", errors="ignore"))

            parsed_events = []
            if isinstance(raw_json, list):
                for item in raw_json:
                    impact = str(item.get("impact", "")).strip().upper()
                    title = str(item.get("title", "")).strip()
                    country = str(item.get("country", "")).strip().upper()
                    date_str = str(item.get("date", "")).strip()
                    if not date_str or not title:
                        continue

                    title_up = title.upper()
                    is_high = impact == "HIGH" or (
                        impact == "MEDIUM" and any(k in title_up for k in CRITICAL_NEWS_KEYWORDS)
                    )
                    if not is_high:
                        continue

                    try:
                        dt_obj = datetime.datetime.fromisoformat(date_str)
                        dt_utc = dt_obj.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                        parsed_events.append(
                            {
                                "title": title,
                                "currency": country,
                                "impact": "HIGH" if impact == "HIGH" else "MED_CRITICAL",
                                "time_utc": dt_utc.strftime("%Y-%m-%d %H:%M:%S"),
                                "timestamp_utc": dt_utc.timestamp(),
                            }
                        )
                    except Exception:
                        continue

            if parsed_events:
                self.events = parsed_events
                try:
                    with open(CACHE_FILE, "w", encoding="utf-8") as f:
                        json.dump({"fetched_at": now_ts, "events": parsed_events}, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
        except Exception:
            pass

        return len(self.events)

    def check_live_calendar_news(
        self, symbol: str, now_utc: Optional[datetime.datetime] = None
    ) -> Tuple[bool, str, Optional[Dict]]:
        """
        Kiểm tra xem cặp tiền `symbol` có đang nằm trong vùng cấm giao dịch do Tin Đỏ lịch kinh tế hay không.
        Trả về:
        - (is_blocked, status_message, active_or_upcoming_event)
        """
        if now_utc is None:
            now_utc = datetime.datetime.utcnow()

        # Tự động làm mới lịch nếu đã qua 4 tiếng
        if (time.time() - self.last_fetch_ts) > 4 * 3600:
            self.refresh_calendar_online()

        relevant_ccys = extract_symbol_currencies(symbol)
        upcoming_soon: Optional[Tuple[float, Dict]] = None

        for ev in self.events:
            ccy = ev.get("currency", "USD")
            if ccy not in relevant_ccys and ccy != "ALL":
                continue
            try:
                ev_dt = datetime.datetime.strptime(ev["time_utc"], "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue

            # diff_mins > 0: tin sắp ra sau diff_mins phút
            # diff_mins < 0: tin đã ra cách đây abs(diff_mins) phút
            diff_mins = (ev_dt - now_utc).total_seconds() / 60.0

            if -self.post_news_minutes <= diff_mins <= self.pre_news_minutes:
                if diff_mins >= 0:
                    msg = (
                        f"📰 KHÓA BẢO VỆ TIN ĐỎ ({ccy}): Sắp công bố '{ev['title']}' sau {int(diff_mins)} phút "
                        f"➔ Tạm ngừng vào lệnh mới để giữ vốn!"
                    )
                else:
                    msg = (
                        f"📰 KHÓA BẢO VỆ TIN ĐỎ ({ccy}): Vừa công bố '{ev['title']}' ({int(abs(diff_mins))} phút trước) "
                        f"➔ Chờ bão giá ổn định!"
                    )
                return True, msg, ev

            if 0 < diff_mins <= 180:
                if upcoming_soon is None or diff_mins < upcoming_soon[0]:
                    upcoming_soon = (diff_mins, ev)

        if upcoming_soon is not None:
            mins_left, ev_next = upcoming_soon
            return (
                False,
                f"📰 Tin đỏ tiếp theo ({ev_next['currency']}): {ev_next['title']} sau {int(mins_left)}p",
                ev_next,
            )

        return False, "📰 Tin tức: An toàn (Không có tin đỏ sát giờ)", None

    @staticmethod
    def detect_candle_news_shock(
        df_entry: pd.DataFrame,
        symbol: str = "EURUSD",
        bar_idx: int = -1,
    ) -> Tuple[bool, str]:
        """
        Tầng 2 & Tầng 3: Cảm biến phát hiện Bão Tin Tức / Giật Giá Đột Biến ngay trên dữ liệu nến (dùng cho cả Live & Backtest):
        1. Nến Shock Biên Độ Lớn: Biên độ nến vừa đóng hoặc nến liền trước > 2.65x ATR(14) (bão giá Non-Farm, CPI, tin địa chính trị).
        2. Nến Quét Râu 2 Đầu (Whip-saw): Râu nến chiếm > 75% thân nến đi kèm biên độ > 1.85x ATR(14).
        3. Khung Giờ Nhạy Cảm Tin Mỹ (12:30 UTC / 13:30 UTC / 14:00 UTC / 18:00 UTC):
           Nếu đang ở đúng phút công bố tin (phút 25 -> 40 của giờ 12/13 UTC hoặc phút 55 -> 15 của giờ 14/18 UTC)
           VÀ biên độ nến tăng vọt > 1.65x ATR(14) ➔ Chặn vào lệnh ngay lập tức để tránh trượt giá!
        """
        if df_entry is None or len(df_entry) < 25:
            return False, ""

        idx = len(df_entry) + bar_idx if bar_idx < 0 else bar_idx
        if idx < 16 or idx >= len(df_entry):
            return False, ""

        highs = df_entry["high"].values
        lows = df_entry["low"].values
        opens = df_entry["open"].values
        closes = df_entry["close"].values

        # Tính ATR(14) của 14 cây nến trước cây nến hiện tại (không bị nhiễu bởi chính cây nến shock)
        ranges = highs[idx - 15 : idx - 1] - lows[idx - 15 : idx - 1]
        atr_base = float(np.mean(ranges)) if len(ranges) > 0 else 0.0
        if atr_base <= 1e-9:
            return False, ""

        cur_range = float(highs[idx] - lows[idx])
        prev_range = float(highs[idx - 1] - lows[idx - 1])
        cur_body = abs(float(closes[idx] - opens[idx]))
        prev_body = abs(float(closes[idx - 1] - opens[idx - 1]))

        is_gold = "XAU" in symbol.upper() or "GOLD" in symbol.upper()
        shock_mult = 2.45 if is_gold else 2.65

        # 1. Phát hiện Nến Bão Tin Tức (Volatility Shock Spike)
        if cur_range > atr_base * shock_mult or prev_range > atr_base * (shock_mult + 0.25):
            ratio = max(cur_range, prev_range) / atr_base
            return (
                True,
                f"🌪️ Chặn Bão Tin Tức / Biến Động Sốc: Biên độ nến giật gấp {ratio:.1f}x ATR — Đứng ngoài giữ vốn!",
            )

        # 2. Phát hiện Nến Quét Râu 2 Đầu Hỗn Loạn (News Whip-Saw)
        upper_wick = float(highs[idx] - max(opens[idx], closes[idx]))
        lower_wick = float(min(opens[idx], closes[idx]) - lows[idx])
        if (
            cur_range > atr_base * 1.85
            and upper_wick > cur_range * 0.32
            and lower_wick > cur_range * 0.32
            and cur_body < cur_range * 0.30
        ):
            return (
                True,
                "⚡ Chặn Nến Quét Thanh Khoản 2 Đầu (News Whip-saw) — Tránh bị quét Stop Loss!",
            )

        # 3. Kiểm tra Khung Giờ Công Bố Tin Vĩ Mô Mỹ (CPI, Non-Farm, Core PCE, Unemployment Claims, FOMC)
        if "time" in df_entry.columns:
            bar_dt = pd.Timestamp(df_entry["time"].iloc[idx])
            hr = bar_dt.hour
            mn = bar_dt.minute
            dow = bar_dt.weekday()  # 0=Mon ... 4=Fri

            # Khung 12:30 UTC & 13:30 UTC (19:30 & 20:30 Giờ VN): Giờ công bố CPI, Non-Farm, PPI, Retail Sales, GDP
            in_us_macro_minute = hr in (12, 13) and (20 <= mn <= 45)
            # Khung 14:00 UTC (21:00 Giờ VN): ISM PMI, JOLTS, Consumer Confidence
            in_us_ism_minute = hr == 14 and (0 <= mn <= 20)
            # Khung 18:00 - 19:00 UTC (01:00 - 02:00 Giờ VN Thứ 4/Thứ 5): Biên bản FOMC & Lãi suất Fed
            in_fomc_minute = dow in (2, 3) and hr in (18, 19) and (0 <= mn <= 35)
            # Thứ Sáu đầu tiên của tháng (Non-Farm Payrolls) lúc 12:15 -> 14:00 UTC
            is_nfp_friday = dow == 4 and bar_dt.day <= 7 and hr in (12, 13)

            if is_nfp_friday and cur_range > atr_base * 1.35:
                return (
                    True,
                    "📰 Khóa Bảo Vệ Khung Giờ Non-Farm (Thứ 6 đầu tháng 19:30-21:00 VN) — Bảo toàn vốn!",
                )
            if (in_us_macro_minute or in_us_ism_minute or in_fomc_minute) and (
                cur_range > atr_base * 1.60 or prev_range > atr_base * 1.65
            ):
                return (
                    True,
                    f"📰 Khóa Giờ Công Bố Tin Vĩ Mô Mỹ ({hr:02d}:{mn:02d} UTC) khi biến động dâng cao — Giữ vốn an toàn!",
                )

        return False, ""

    def get_upcoming_news_summary_text(self) -> str:
        """Trả về chuỗi tóm tắt lịch tin đỏ sắp tới để hiển thị trực tiếp trên thanh trạng thái GUI"""
        now_utc = datetime.datetime.utcnow()
        upcoming = []
        for ev in self.events:
            try:
                ev_dt = datetime.datetime.strptime(ev["time_utc"], "%Y-%m-%d %H:%M:%S")
                diff_mins = (ev_dt - now_utc).total_seconds() / 60.0
                if -self.post_news_minutes <= diff_mins <= 720:
                    upcoming.append((diff_mins, ev))
            except Exception:
                continue

        upcoming.sort(key=lambda x: x[0])
        if not upcoming:
            return "📰 Lịch Tin Tức: Không có Tin Đỏ mạnh trong 12 giờ tới (An toàn giao dịch)"

        diff_m, first_ev = upcoming[0]
        vn_dt = (
            datetime.datetime.strptime(first_ev["time_utc"], "%Y-%m-%d %H:%M:%S")
            + datetime.timedelta(hours=7)
        )
        vn_time_str = vn_dt.strftime("%H:%M")
        if diff_m < 0:
            return (
                f"🛑 ĐANG TRONG VÙNG BÃO TIN ({first_ev['currency']}): {first_ev['title']} "
                f"(Vừa công bố {int(abs(diff_m))}p trước ➔ Đang khóa lệnh mới)"
            )
        elif diff_m <= self.pre_news_minutes:
            return (
                f"🛑 KHÓA TRƯỚC TIN ĐỎ ({first_ev['currency']}): {first_ev['title']} lúc {vn_time_str} VN "
                f"(Còn {int(diff_m)}p ➔ Tạm dừng vào lệnh mới & Khóa Hòa Vốn lệnh đang mở!)"
            )
        else:
            hours = int(diff_m // 60)
            mins = int(diff_m % 60)
            time_left = f"{hours}h{mins:02d}p" if hours > 0 else f"{mins}p"
            return (
                f"📰 Tin Đỏ Sắp Tới ({first_ev['currency']}): {first_ev['title']} lúc {vn_time_str} VN "
                f"(Còn {time_left} — Hệ thống sẽ tự khóa trước {self.pre_news_minutes}p)"
            )
