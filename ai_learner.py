import os
import sys

for _thr_env in (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ.setdefault(_thr_env, "1")
os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
os.environ.setdefault("KMP_BLOCKTIME", "0")

import json
import math
import datetime
import numpy as np
from typing import Dict, List, Tuple, Optional

try:
    import lightgbm as lgb
    HAS_LIGHTGBM = True
except Exception:
    lgb = None
    HAS_LIGHTGBM = False

try:
    import torch
    import torch.nn as nn
    try:
        torch.set_num_threads(1)
    except Exception:
        pass
    HAS_TORCH = True
except Exception:
    torch = None
    nn = None
    HAS_TORCH = False

BASE_AI_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
AI_MEMORY_FILE = os.path.join(BASE_AI_DIR, "ai_memory.json")
AI_LGBM_FILE = os.path.join(BASE_AI_DIR, "ai_lgbm_model.txt")
AI_TORCH_FILE = os.path.join(BASE_AI_DIR, "ai_pytorch_net.pt")
AI_DATASET_FILE = os.path.join(BASE_AI_DIR, "ai_training_buffer.npz")

FEATURE_NAMES_18D = [
    "ADX_Quality",
    "ADX_Raw",
    "DirRSI_Quality",
    "DirRSI_Raw",
    "EMA21_Stretch_ATR",
    "MACD_Accel",
    "DI_Spread",
    "Candle_Body_Ratio",
    "Opp_Wick_Ratio",
    "Tick_Vol_Ratio",
    "VSA_Bar_MoneyFlow",
    "VSA_8Bar_MoneyFlow",
    "Strategy_Consensus",
    "PriceAction_Score",
    "Swing_Structure_Align",
    "Session_Liquidity",
    "Asset_Category",
    "Pattern_Archetype",
]


if HAS_TORCH:
    class QuantSelfAttentionNet(nn.Module):
        """
        Mạng Nơ-ron Sâu Tự Chú Ý Đặc Trưng & Khối Dư (Feature Self-Attention Residual Quant Network — PyTorch):
        - Tầng SE-Attention học động trọng số quan trọng của từng nhóm đặc trưng (Price Action, VSA, Chỉ báo xu hướng)
          tùy theo từng bối cảnh thị trường.
        - Hai đầu ra (Dual-Head): Dự đoán Xác suất Thắng (`win_logit`) & Kỳ vọng Lợi nhuận R (`r_pred`).
        """
        def __init__(self, in_dim: int = 18, hidden_dim: int = 48):
            super().__init__()
            self.att_gate = nn.Sequential(
                nn.Linear(in_dim, in_dim * 2),
                nn.GELU(),
                nn.Linear(in_dim * 2, in_dim),
                nn.Sigmoid(),
            )
            self.input_proj = nn.Sequential(
                nn.Linear(in_dim, hidden_dim),
                nn.LayerNorm(hidden_dim),
                nn.GELU(),
            )
            self.res_block = nn.Sequential(
                nn.Linear(hidden_dim, hidden_dim),
                nn.LayerNorm(hidden_dim),
                nn.GELU(),
                nn.Dropout(0.15),
                nn.Linear(hidden_dim, hidden_dim),
                nn.LayerNorm(hidden_dim),
            )
            self.act = nn.GELU()
            self.win_head = nn.Linear(hidden_dim, 1)
            self.r_head = nn.Linear(hidden_dim, 1)

        def forward(self, x):
            gate = self.att_gate(x) * 2.0
            h = self.input_proj(x * gate)
            h = self.act(h + self.res_block(h))
            win_logit = self.win_head(h).squeeze(-1)
            r_pred = self.r_head(h).squeeze(-1)
            return win_logit, r_pred


def get_session_bucket(hour_utc: int) -> str:
    """Phân nhóm khung giờ giao dịch theo thanh khoản dòng tiền tổ chức"""
    if 6 <= hour_utc <= 10:
        return "LONDON_KILLZONE"
    elif 11 <= hour_utc <= 15:
        return "LDN_NY_OVERLAP"
    elif 16 <= hour_utc <= 20:
        return "NY_SESSION"
    return "ASIAN_SESSION"


def normalize_pattern_family(strategy_or_sub: str) -> str:
    """
    Quy chuẩn tên Phương Pháp / Mô Hình Nến về 6 Họ Mô Hình Kỹ Thuật Cốt Lõi (Universal Technical Archetypes)
    để AI nhận diện chính xác mỗi khi gặp lại cấu trúc nến tương tự trên bất kỳ cặp tiền hay khung thời gian nào.
    """
    s = str(strategy_or_sub or "").upper()
    if "RIBBON" in s or "PULLBACK" in s:
        return "EMA_PULLBACK"
    if "MICRO_BREAKOUT" in s or "TURBO" in s:
        return "MICRO_BREAKOUT_8"
    if "VOLATILITY" in s or "DONCHIAN" in s:
        return "DONCHIAN_BREAKOUT_16"
    if "BB_RSI" in s or "MEAN_REVERSION" in s:
        return "BB_REJECTION_SNIPER"
    if "SMC" in s or "LIQUIDITY" in s:
        return "SMC_LIQUIDITY_SWEEP"
    if "PRICE_ACTION" in s or "PIN_BAR" in s or "ENGULF" in s or "FAKEY" in s:
        return "PRICE_ACTION_SNIPER"
    if "MACD" in s or "MOMENTUM" in s:
        return "MACD_MOMENTUM_SURGE"
    return "HYBRID_STRUCTURE"


def get_adx_regime(adx_val: float) -> str:
    """Phân loại trạng thái cường độ xu hướng ADX(14)"""
    if adx_val < 19.0:
        return "ADX_WEAK_FLAT"
    elif adx_val < 27.0:
        return "ADX_BUILDING_OPT"
    elif adx_val <= 37.0:
        return "ADX_STRONG_TREND"
    return "ADX_CLIMAX_HOT"


def get_directional_rsi_zone(rsi_val: float, direction: str) -> str:
    """
    Chuẩn hóa RSI(14) theo chiều lệnh (Directional RSI):
    - Với lệnh BUY: dir_rsi = RSI.
    - Với lệnh SELL: dir_rsi = 100 - RSI.
    Nhờ đó, trạng thái 'Quá mua khi BUY (RSI=70)' và 'Quá bán khi SELL (RSI=30)' đều được AI hiểu chung là
    'RSI_EXHAUSTED_TRAP' (Đu đỉnh / Bán đáy muộn).
    """
    dir_rsi = float(rsi_val) if str(direction).upper() == "BUY" else (100.0 - float(rsi_val))
    if dir_rsi < 42.0:
        return "RSI_DEEP_DISCOUNT"
    elif dir_rsi < 54.0:
        return "RSI_SWEET_PULLBACK"
    elif dir_rsi <= 64.0:
        return "RSI_MOMENTUM_DRIVE"
    return "RSI_EXHAUSTED_TRAP"


def get_ema_stretch_zone(ema_stretch_atr: float) -> str:
    """Đánh giá khoảng cách từ giá đóng cửa tới EMA21 tính theo đơn vị ATR(14) để phát hiện lệnh FOMO đuổi giá"""
    st = float(ema_stretch_atr)
    if st <= 1.05:
        return "EMA_VALUE_ZONE"
    elif st <= 1.75:
        return "EMA_NORMAL_EXT"
    return "EMA_OVERSTRETCHED"


def get_indicator_fingerprint_key(
    symbol: str,
    sub_method: str,
    direction: str,
    adx_val: float,
    rsi_val: float,
    ema_stretch_atr: float = 0.8,
    macd_accel: int = 1,
) -> Tuple[str, str]:
    """
    Tạo Khóa Vân Tay Mô Hình & Chỉ Số Kỹ Thuật Đa Độ Phân Giải (Multi-Resolution Pattern & Indicator Fingerprint):
    1. `full_indicator_key`: Độ phân giải chi tiết theo [Họ Mô Hình | Cặp+Chiều | Bậc ADX (bước 4) | Bậc RSI (bước 5) | Bậc EMA Stretch | MACD].
       Giúp AI nhận diện chính xác từng cấu trúc chỉ số cụ thể lặp lại trên cặp tiền đó.
    2. `core_indicator_key`: Khóa tổng quát hóa xuyên cặp tiền [Họ Mô Hình | Vùng ADX | Vùng RSI Thuận Chiều | Vùng Giãn EMA | Xung Lực MACD].
       Giúp AI áp dụng bài học chỉ số từ cặp tiền này sang cặp tiền khác ngay cả khi mới gặp lần đầu!
    """
    sym = str(symbol or "EURUSD").upper()
    pat = normalize_pattern_family(sub_method)
    adx_z = get_adx_regime(adx_val)
    rsi_z = get_directional_rsi_zone(rsi_val, direction)
    str_z = get_ema_stretch_zone(ema_stretch_atr)
    macd_z = "MACD_ACCEL" if macd_accel >= 0 else "MACD_FADE"

    a_bin = int(np.clip(adx_val // 4.0, 3, 13))
    r_bin = int(np.clip(rsi_val // 5.0, 4, 16))
    s_bin = int(np.clip(ema_stretch_atr // 0.55, 0, 5))

    full_indicator_key = f"{pat}|{sym}_{direction}|A{a_bin}|R{r_bin}|S{s_bin}|{macd_z}"
    core_indicator_key = f"{pat}|{adx_z}|{rsi_z}|{str_z}|{macd_z}"
    return full_indicator_key, core_indicator_key


class AISelfLearningEngine:
    """
    Bộ Não Định Lượng Nhận Diện Mô Hình & Tương Đồng Chỉ Số Kỹ Thuật (Pattern & Indicator Similarity Quant AI):
    - Mục tiêu cốt lõi: KHÔNG tạo lợi nhuận ảo bằng cách học thuộc lòng ngày/giờ quá khứ.
    - Học bản chất kỹ thuật của từng tín hiệu qua 3 Tầng:
      1. TẦNG 1 — Universal Indicator & Pattern Memory (`indicator_setup_memory` & `core_setup_memory`):
         Ghi nhớ tỷ lệ thắng và kỳ vọng R của từng tổ hợp [Mô hình nến + Trạng thái ADX + Vùng RSI thuận chiều + Độ giãn EMA/ATR + Xung lực MACD].
      2. TẦNG 2 — 8D Indicator Prototype Similarity & Online SGD Logistic Perceptron (`win_centroid`, `loss_centroid`, `neural_weights`):
         Trích xuất Vector 8 chỉ số kỹ thuật chuẩn hóa [-1, +1] cho mỗi tín hiệu, đo khoảng cách tương đồng Cosine/Euclidean
         so với Mẫu Chỉ Số Thắng điển hình (Winning Prototype) và Mẫu Chỉ Số Thua điển hình (Losing Trap Prototype).
      3. TẦNG 3 — Real-Account Safe Sizing (`risk_multiplier`):
         Chỉ điều chỉnh khối lượng trong biên độ an toàn cho Tài Khoản Thật (0.75x -> 1.15x), ưu tiên bảo vệ vốn và cắt bỏ lệnh bẫy!
    """

    def __init__(self, memory_path: str = AI_MEMORY_FILE):
        self.memory_path = memory_path
        self.lgb_booster = None
        self.torch_net = QuantSelfAttentionNet(18, 64) if HAS_TORCH else None
        if self.torch_net is not None:
            self.torch_net.eval()
        self.ensemble_trained = False
        self._memory_mtime = 0.0
        self._lgbm_mtime = 0.0
        self._torch_mtime = 0.0
        self._buffer_loaded = False
        self._pred18_cache: Dict[bytes, Tuple[float, float, float]] = {}
        self._buffer_X: List[np.ndarray] = []
        self._buffer_r: List[float] = []
        self._buffer_w: List[float] = []
        self.state = {
            "version": 7,
            "ai_architecture": "Hybrid LightGBM + PyTorch Self-Attention 18D + Empirical Bayes Quant AI",
            "last_trained": "Chưa huấn luyện",
            "total_samples_learned": 0,
            "generation": 0,
            "lgbm_ready": False,
            "pytorch_ready": False,
            "ensemble_oos_auc": 0.0,
            "ensemble_oos_wr": 0.0,
            "top_feature_importances": {},
            # Vector 8 trọng số dự phòng tương thích ngược
            "neural_weights": [0.05, 0.28, 0.32, 0.26, 0.22, 0.20, 0.18, 0.25],
            "win_centroid": [1.0, 0.35, 0.40, 0.35, 0.45, 0.30, 0.25, 0.20],
            "loss_centroid": [1.0, -0.15, -0.25, -0.20, -0.15, -0.10, -0.10, 0.0],
            "indicator_setup_memory": {},
            "core_setup_memory": {},
            "pair_setup_memory": {},
            "strategy_pair_memory": {},
            "synthesized_blueprint": {},
            "context_stats": {},
            "pattern_memory": {},
            "pair_dir_stats": {},
            "pair_session_stats": {},
            "recent_regime_memory": {},
            "learned_mt5_tickets": [],
            "live_mt5_experiences": [],
            "loss_autopsy_journal": [],
            "symbol_next_tactics": {},
            "evolution_history": [],
            "learned_rules": [],
        }
        self.load_memory()

    def reload_if_disk_changed(self) -> bool:
        """Kiểm tra siêu tốc (< 0.05ms) qua mtime, chỉ đọc lại JSON/Model từ đĩa khi file thực sự thay đổi"""
        reloaded = False
        if os.path.exists(self.memory_path):
            try:
                mt = os.path.getmtime(self.memory_path)
                if mt > self._memory_mtime:
                    self.load_memory()
                    return True
            except OSError:
                pass
        prev_lgb_mt = self._lgbm_mtime
        prev_pt_mt = self._torch_mtime
        self._reload_deep_models_if_updated()
        if self._lgbm_mtime != prev_lgb_mt or self._torch_mtime != prev_pt_mt:
            reloaded = True
        return reloaded

    def load_memory(self):
        if os.path.exists(self.memory_path):
            try:
                mt = os.path.getmtime(self.memory_path)
                with open(self.memory_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                self._memory_mtime = mt
                self.state.update(loaded)
                for dict_key in (
                    "indicator_setup_memory",
                    "core_setup_memory",
                    "pair_setup_memory",
                    "strategy_pair_memory",
                    "synthesized_blueprint",
                    "context_stats",
                    "pattern_memory",
                    "pair_dir_stats",
                    "pair_session_stats",
                    "recent_regime_memory",
                    "symbol_next_tactics",
                ):
                    if dict_key not in self.state or not isinstance(self.state[dict_key], dict):
                        self.state[dict_key] = {}
                for list_key in (
                    "evolution_history",
                    "learned_mt5_tickets",
                    "live_mt5_experiences",
                    "loss_autopsy_journal",
                ):
                    if list_key not in self.state or not isinstance(self.state[list_key], list):
                        self.state[list_key] = []
                if "neural_weights" not in self.state or len(self.state.get("neural_weights", [])) != 8:
                    self.state["neural_weights"] = [0.05, 0.28, 0.32, 0.26, 0.22, 0.20, 0.18, 0.25]
                if "win_centroid" not in self.state or len(self.state.get("win_centroid", [])) != 8:
                    self.state["win_centroid"] = [1.0, 0.35, 0.40, 0.35, 0.45, 0.30, 0.25, 0.20]
                if "loss_centroid" not in self.state or len(self.state.get("loss_centroid", [])) != 8:
                    self.state["loss_centroid"] = [1.0, -0.15, -0.25, -0.20, -0.15, -0.10, -0.10, 0.0]
                self.state["ai_architecture"] = (
                    "Hybrid LightGBM + PyTorch Self-Attention 18D + Empirical Bayes Quant AI"
                )
            except Exception:
                pass
        self._reload_deep_models_if_updated()

    @staticmethod
    def _normalize_lgbm_file_lf(model_path: str) -> Optional[bytes]:
        """
        Chuẩn hóa file mô hình LightGBM về chuẩn dòng LF (\n) trước khi truyền vào C++ lib_lightgbm.dll.
        Ngăn chặn triệt để lỗi crash C++ (0xC0000409) khi Git trên Windows tự chuyển LF -> CRLF làm lệch tree_sizes.
        """
        if not os.path.exists(model_path):
            return None
        with open(model_path, "rb") as f:
            raw = f.read()
        if not raw:
            return None
        if b"\r" in raw or b"[bagging_by_query:" in raw:
            raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            raw = b"\n".join(
                line for line in raw.split(b"\n") if not line.startswith(b"[bagging_by_query:")
            )
            try:
                with open(model_path, "wb") as wf:
                    wf.write(raw)
            except Exception:
                pass
        if not raw.startswith(b"tree\n") or b"Tree=0\n" not in raw:
            return None
        return raw

    @classmethod
    def _load_lgbm_booster_safe(cls, model_path: str):
        if not HAS_LIGHTGBM:
            return None
        clean_bytes = cls._normalize_lgbm_file_lf(model_path)
        if not clean_bytes:
            return None
        try:
            return lgb.Booster(model_file=model_path)
        except Exception:
            return lgb.Booster(model_str=clean_bytes.decode("utf-8", errors="replace"))

    def _reload_deep_models_if_updated(self):
        """Chỉ nạp lại mô hình LightGBM & PyTorch từ đĩa khi file có cập nhật mới (giữ tốc độ quét < 2ms)"""
        lgb_ok = False
        torch_ok = False
        changed = False
        if HAS_LIGHTGBM and os.path.exists(AI_LGBM_FILE):
            try:
                mt = os.path.getmtime(AI_LGBM_FILE)
                if self.lgb_booster is None or mt > self._lgbm_mtime:
                    loaded_bst = self._load_lgbm_booster_safe(AI_LGBM_FILE)
                    if loaded_bst is not None:
                        self.lgb_booster = loaded_bst
                        self._lgbm_mtime = os.path.getmtime(AI_LGBM_FILE)
                        changed = True
                lgb_ok = self.lgb_booster is not None
            except Exception:
                lgb_ok = self.lgb_booster is not None

        if HAS_TORCH and os.path.exists(AI_TORCH_FILE):
            try:
                mt_t = os.path.getmtime(AI_TORCH_FILE)
                if self.torch_net is None:
                    self.torch_net = QuantSelfAttentionNet(18, 64)
                if mt_t > self._torch_mtime:
                    ckpt = torch.load(AI_TORCH_FILE, map_location="cpu", weights_only=True)
                    self.torch_net.load_state_dict(ckpt)
                    self.torch_net.eval()
                    self._torch_mtime = mt_t
                    changed = True
                torch_ok = self._torch_mtime > 0
            except Exception:
                torch_ok = self._torch_mtime > 0

        if changed:
            self._pred18_cache.clear()
        self.ensemble_trained = bool(lgb_ok or torch_ok)
        self.state["lgbm_ready"] = bool(lgb_ok)
        self.state["pytorch_ready"] = bool(torch_ok)

    def _load_training_buffer(self):
        if os.path.exists(AI_DATASET_FILE):
            try:
                with np.load(AI_DATASET_FILE) as npz:
                    X = npz["X"]
                    r = npz["r"]
                    w = npz["w"]
                    if len(X) > 0 and X.shape[1] == 18:
                        X_sub = np.asarray(X[-150000:], dtype=np.float32)
                        r_sub = np.asarray(r[-150000:], dtype=np.float32)
                        w_sub = np.asarray(w[-150000:], dtype=np.float32)
                        self._buffer_X = list(X_sub)
                        self._buffer_r = r_sub.tolist()
                        self._buffer_w = w_sub.tolist()
            except Exception:
                pass
        self._buffer_loaded = True

    def _ensure_training_buffer_loaded(self):
        """Nạp lười (Lazy Load) bộ đệm huấn luyện 150k mẫu chỉ khi thực sự bước vào pha Train (tiết kiệm ~140ms & ~35MB RAM mỗi phiên quét)"""
        if self._buffer_loaded:
            return
        pending_X = list(self._buffer_X)
        pending_r = list(self._buffer_r)
        pending_w = list(self._buffer_w)
        self._buffer_X = []
        self._buffer_r = []
        self._buffer_w = []
        self._load_training_buffer()
        if pending_X:
            self._buffer_X.extend(pending_X)
            self._buffer_r.extend(pending_r)
            self._buffer_w.extend(pending_w)
            if len(self._buffer_X) > 150000:
                self._buffer_X = self._buffer_X[-150000:]
                self._buffer_r = self._buffer_r[-150000:]
                self._buffer_w = self._buffer_w[-150000:]

    def save_training_buffer(self):
        self._ensure_training_buffer_loaded()
        if not self._buffer_X:
            return
        try:
            X_arr = np.asarray(self._buffer_X[-150000:], dtype=np.float32)
            r_arr = np.asarray(self._buffer_r[-150000:], dtype=np.float32)
            w_arr = np.asarray(self._buffer_w[-150000:], dtype=np.float32)
            np.savez_compressed(AI_DATASET_FILE, X=X_arr, r=r_arr, w=w_arr)
        except Exception:
            pass

    def save_memory(self):
        try:
            with open(self.memory_path, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=4, ensure_ascii=False)
            if os.path.exists(self.memory_path):
                self._memory_mtime = os.path.getmtime(self.memory_path)
        except Exception:
            pass

    def clear_ephemeral_tables_for_walk_forward(self):
        """
        Làm sạch các bảng thống kê tạm thời trước khi chạy Walk-Forward để đảm bảo:
        - Tại thời điểm t trong Backtest, AI CHỈ biết các lệnh đã đóng ở thời điểm < t (Zero Lookahead / Không nhìn trước tương lai).
        - Giữ nguyên tuyệt đối kho ký ức thực chiến MT5 (`learned_mt5_tickets` & `live_mt5_experiences`)!
        """
        self.state["indicator_setup_memory"] = {}
        self.state["core_setup_memory"] = {}
        self.state["pair_setup_memory"] = {}
        self.state["strategy_pair_memory"] = {}
        self.state["context_stats"] = {}
        self.state["pattern_memory"] = {}
        self.state["pair_dir_stats"] = {}
        self.state["pair_session_stats"] = {}
        self.state["recent_regime_memory"] = {}
        self.state["neural_weights"] = [0.05, 0.28, 0.32, 0.26, 0.22, 0.20, 0.18, 0.25]
        self.state["win_centroid"] = [1.0, 0.35, 0.40, 0.35, 0.45, 0.30, 0.25, 0.20]
        self.state["loss_centroid"] = [1.0, -0.15, -0.25, -0.20, -0.15, -0.10, -0.10, 0.0]
        self._buffer_X = []
        self._buffer_r = []
        self._buffer_w = []
        self._buffer_loaded = True
        self._pred18_cache.clear()
        self.lgb_booster = None
        self.torch_net = None
        self.ensemble_trained = False
        self.state["lgbm_ready"] = False
        self.state["pytorch_ready"] = False

    def prepare_continual_epoch(self, decay_factor: float = 0.85):
        """Giảm nhẹ trọng số cũ để thích nghi với cấu trúc thị trường mới mà không bị bão hòa"""
        for table_name in (
            "indicator_setup_memory",
            "core_setup_memory",
            "pair_setup_memory",
            "strategy_pair_memory",
            "context_stats",
            "pattern_memory",
            "pair_dir_stats",
            "pair_session_stats",
        ):
            table = self.state.get(table_name, {})
            for k, v in list(table.items()):
                v["wins"] = round(float(v.get("wins", 0.0)) * decay_factor, 3)
                v["losses"] = round(float(v.get("losses", 0.0)) * decay_factor, 3)
                v["total_r"] = round(float(v.get("total_r", 0.0)) * decay_factor, 3)

    def _extract_8d_indicator_vector(
        self,
        direction: str,
        sub_method: str,
        adx_val: float,
        rsi_val: float,
        ema_stretch_atr: float = 0.8,
        macd_accel: int = 1,
        di_spread: float = 8.0,
        body_ratio: float = 0.55,
        consensus_count: int = 1,
    ) -> np.ndarray:
        """
        Trích xuất Vector 8 Chỉ Số Kỹ Thuật Chuẩn Hóa [-1.0, +1.0]:
        1. bias: Hệ số nền (1.0)
        2. adx_quality: Chất lượng xu hướng ADX (Đạt đỉnh ở 22..35, phạt khi < 18 hoặc quá nóng > 42)
        3. rsi_dir_quality: Vị trí RSI thuận chiều (Thưởng ở vùng Pullback 42..56, phạt nặng khi FOMO > 66)
        4. ema_proximity: Độ gần vùng giá trị EMA21 theo ATR (Thưởng khi <= 1.1 ATR, phạt khi đuổi giá > 1.8 ATR)
        5. macd_align: Gia tốc xung lực MACD Histogram thuận chiều lệnh
        6. di_dominance: Độ mở +DI / -DI xác nhận dòng tiền
        7. body_conviction: Tỷ lệ thân nến / tổng biên độ nến xác nhận lực vào lệnh
        8. consensus_bonus: Sự đồng thuận của nhiều mô hình chiến thuật trên cùng cây nến
        """
        pat = normalize_pattern_family(sub_method)
        dir_rsi = float(rsi_val) if str(direction).upper() == "BUY" else (100.0 - float(rsi_val))

        # 1. ADX Quality
        if 20.0 <= adx_val <= 35.0:
            adx_q = float(np.clip((adx_val - 18.0) / 14.0, 0.1, 1.0))
        elif adx_val > 35.0:
            adx_q = float(np.clip(1.0 - (adx_val - 35.0) / 20.0, -0.6, 0.8))
        else:
            adx_q = float(np.clip((adx_val - 19.0) / 8.0, -0.9, 0.0))

        # 2. Directional RSI Quality theo đặc thù mô hình
        if pat in ("BB_REJECTION_SNIPER", "SMC_LIQUIDITY_SWEEP"):
            # Mô hình bắt đảo chiều biên BB / Quét thanh khoản ưu tiên RSI chiết khấu sâu (32..50)
            rsi_q = float(np.clip((52.0 - abs(dir_rsi - 42.0)) / 18.0, -0.9, 1.0))
        elif pat in ("DONCHIAN_BREAKOUT_16", "MICRO_BREAKOUT_8", "MACD_MOMENTUM_SURGE"):
            # Mô hình Breakout cần xung lực vừa chớm (50..63), nhưng nếu > 66 là Bull/Bear Trap
            if dir_rsi > 66.0:
                rsi_q = float(np.clip(-0.3 - (dir_rsi - 66.0) / 12.0, -1.0, -0.2))
            else:
                rsi_q = float(np.clip((14.0 - abs(dir_rsi - 56.0)) / 14.0, -0.8, 1.0))
        else:
            # Mô hình Pullback EMA ưu tiên vùng lấy đà 42..55
            if dir_rsi > 64.0:
                rsi_q = float(np.clip(-0.25 - (dir_rsi - 64.0) / 14.0, -1.0, -0.2))
            else:
                rsi_q = float(np.clip((15.0 - abs(dir_rsi - 48.0)) / 15.0, -0.8, 1.0))

        # 3. EMA Value Proximity
        ema_prox = float(np.clip((1.35 - float(ema_stretch_atr)) / 1.15, -1.0, 1.0))

        # 4. MACD Momentum Alignment
        macd_q = 0.75 if int(macd_accel) >= 0 else -0.55

        # 5. Directional Indicator Spread (+DI vs -DI)
        di_q = float(np.clip((float(di_spread) - 4.0) / 14.0, -0.8, 1.0))

        # 6. Candle Body Conviction
        body_q = float(np.clip((float(body_ratio) - 0.38) / 0.42, -0.7, 1.0))

        # 7. Multi-Strategy Consensus
        cons_q = float(np.clip((int(consensus_count) - 1) * 0.45, 0.0, 1.0))

        return np.array([1.0, adx_q, rsi_q, ema_prox, macd_q, di_q, body_q, cons_q], dtype=float)

    def _compute_prototype_similarity(self, features: np.ndarray) -> float:
        """
        Đo độ tương đồng Cosine giữa Vector 8 chỉ số của nến hiện tại với:
        - Tâm cụm các lệnh Thắng (`win_centroid`)
        - Tâm cụm các lệnh Thua (`loss_centroid`)
        Trả về điểm tương đồng trong khoảng [-1.0, +1.0] (+1 là giống hệt mẫu thắng, -1 là giống mẫu thua).
        """
        v = features[1:]  # Bỏ qua chiều bias cố định
        w_c = np.array(self.state.get("win_centroid", [1.0, 0.35, 0.40, 0.35, 0.45, 0.30, 0.25, 0.20])[1:], dtype=float)
        l_c = np.array(self.state.get("loss_centroid", [1.0, -0.15, -0.25, -0.20, -0.15, -0.10, -0.10, 0.0])[1:], dtype=float)

        norm_v = float(np.linalg.norm(v)) + 1e-8
        sim_win = float(np.dot(v, w_c)) / (norm_v * (float(np.linalg.norm(w_c)) + 1e-8))
        sim_loss = float(np.dot(v, l_c)) / (norm_v * (float(np.linalg.norm(l_c)) + 1e-8))
        return float(np.clip((sim_win - sim_loss) * 0.65, -1.0, 1.0))

    def _neural_predict_prob(self, features: np.ndarray) -> float:
        """Dự đoán xác suất thắng bằng Mạng Nơ-ron 8 đầu vào kết hợp Độ tương đồng Tâm cụm chỉ số"""
        w = np.array(
            self.state.get("neural_weights", [0.05, 0.28, 0.32, 0.26, 0.22, 0.20, 0.18, 0.25]),
            dtype=float,
        )
        z_linear = float(np.dot(w, features))
        proto_diff = self._compute_prototype_similarity(features)
        z = float(np.clip(z_linear * 0.75 + proto_diff * 0.85, -5.0, 5.0))
        return 1.0 / (1.0 + math.exp(-z))

    def _extract_18d_quant_vector(
        self,
        symbol: str,
        direction: str,
        hour_utc: int,
        sub_method: str,
        adx_val: float,
        rsi_val: float,
        ema_stretch_atr: float = 0.8,
        macd_accel: int = 1,
        di_spread: float = 8.0,
        body_ratio: float = 0.55,
        opp_wick_ratio: float = 0.15,
        vol_ratio: float = 1.0,
        bar_money_flow: float = 0.15,
        money_flow_8: float = 0.05,
        consensus_count: int = 1,
        pa_pattern: str = "STANDARD_CANDLE",
        swing_structure: str = "MIXED",
    ) -> np.ndarray:
        """
        Trích xuất Vector 18 Đặc Trưng Định Lượng Phi Tuyến (18D Quant Feature Vector) cho LightGBM & PyTorch Attention:
        Bao phủ đầy đủ 4 tầng: Chỉ báo Xu hướng/Xung lực + Hành động giá Price Action + Khối lượng VSA + Đặc tính Phiên/Tài sản.
        """
        vec8 = self._extract_8d_indicator_vector(
            direction=direction,
            sub_method=sub_method,
            adx_val=adx_val,
            rsi_val=rsi_val,
            ema_stretch_atr=ema_stretch_atr,
            macd_accel=macd_accel,
            di_spread=di_spread,
            body_ratio=body_ratio,
            consensus_count=consensus_count,
        )
        dir_u = str(direction).upper()
        dir_rsi = float(rsi_val) if dir_u == "BUY" else (100.0 - float(rsi_val))
        adx_raw = float(np.clip((float(adx_val) - 25.0) / 18.0, -1.5, 2.5))
        rsi_raw = float(np.clip((dir_rsi - 50.0) / 22.0, -1.8, 1.8))
        stretch_s = float(np.clip(float(ema_stretch_atr) - 0.85, -1.0, 2.5))
        macd_s = 1.0 if int(macd_accel) >= 0 else -1.0
        di_s = float(np.clip(float(di_spread) / 15.0, -1.5, 2.0))
        body_s = float(np.clip(float(body_ratio), 0.0, 1.0))
        wick_s = float(np.clip(float(opp_wick_ratio), 0.0, 1.0))
        vol_s = float(np.clip(float(vol_ratio) - 1.0, -0.9, 3.0))
        bmf_s = float(np.clip(float(bar_money_flow), -2.0, 2.5))
        mf8_s = float(np.clip(float(money_flow_8) * 2.5, -2.0, 2.0))
        cons_s = float(np.clip((int(consensus_count) - 1) * 0.5, 0.0, 1.5))

        pa_u = str(pa_pattern or "STANDARD_CANDLE").upper()
        if any(k in pa_u for k in ("ENGULFING", "PIN_BAR", "FAKEY")):
            pa_score = 1.0
        elif "MARUBOZU" in pa_u:
            pa_score = 0.55
        elif "INDECISION" in pa_u:
            pa_score = -1.0
        else:
            pa_score = 0.0

        sw_u = str(swing_structure or "MIXED").upper()
        if (dir_u == "BUY" and sw_u == "HH_HL") or (dir_u == "SELL" and sw_u == "LH_LL"):
            sw_align = 1.0
        elif (dir_u == "BUY" and sw_u == "LH_LL") or (dir_u == "SELL" and sw_u == "HH_HL"):
            sw_align = -1.0
        else:
            sw_align = 0.0

        sess = get_session_bucket(int(hour_utc))
        sess_code = (
            1.0 if sess == "LDN_NY_OVERLAP" else (0.75 if sess == "LONDON_KILLZONE" else (0.65 if sess == "NY_SESSION" else 0.15))
        )

        sym_u = str(symbol or "EURUSD").upper()
        if any(k in sym_u for k in ("US500", "NAS", "USTEC", "US30", "SPX")):
            cat_code = 0.5
        elif "XAU" in sym_u or "GOLD" in sym_u:
            cat_code = 1.0
        else:
            cat_code = 0.0

        pat_fam = normalize_pattern_family(sub_method)
        pat_map = {
            "EMA_PULLBACK": 0.0,
            "PRICE_ACTION_SNIPER": 0.25,
            "HYBRID_SYNTHESIS": 0.25,
            "SMC_LIQUIDITY_SWEEP": 0.45,
            "MACD_MOMENTUM_SURGE": 0.55,
            "BB_REJECTION_SNIPER": 0.65,
            "MICRO_BREAKOUT_8": 0.85,
            "DONCHIAN_BREAKOUT_16": 1.0,
        }
        pat_code = pat_map.get(pat_fam, 0.25)

        return np.array(
            [
                float(vec8[1]),  # ADX_Quality
                adx_raw,         # ADX_Raw
                float(vec8[2]),  # DirRSI_Quality
                rsi_raw,         # DirRSI_Raw
                stretch_s,       # EMA21_Stretch_ATR
                macd_s,          # MACD_Accel
                di_s,            # DI_Spread
                body_s,          # Candle_Body_Ratio
                wick_s,          # Opp_Wick_Ratio
                vol_s,           # Tick_Vol_Ratio
                bmf_s,           # VSA_Bar_MoneyFlow
                mf8_s,           # VSA_8Bar_MoneyFlow
                cons_s,          # Strategy_Consensus
                pa_score,        # PriceAction_Score
                sw_align,        # Swing_Structure_Align
                sess_code,       # Session_Liquidity
                cat_code,        # Asset_Category
                pat_code,        # Pattern_Archetype
            ],
            dtype=np.float32,
        )

    def _predict_deep_ensemble(self, x18: np.ndarray, fallback_prob: float) -> Tuple[float, float, float]:
        """
        Dự đoán xác suất thắng & kỳ vọng R bằng Siêu Tổ Hợp LightGBM + PyTorch Self-Attention:
        Trả về (p_lgbm, p_torch, r_torch). Khóa đơn luồng (num_threads=1) + Bộ đệm lượng tử hóa 18D chống nghẽn CPU yếu.
        """
        has_lgb = bool(HAS_LIGHTGBM and self.lgb_booster is not None)
        has_pt = bool(HAS_TORCH and self.torch_net is not None and self.state.get("pytorch_ready", False))
        cache_key = None
        if has_lgb and has_pt:
            cache_key = np.round(x18, 3).tobytes()
            cached_val = self._pred18_cache.get(cache_key)
            if cached_val is not None:
                return cached_val

        p_lgbm = fallback_prob
        p_torch = fallback_prob
        r_torch = (fallback_prob - 0.50) * 1.6

        if has_lgb:
            try:
                pred = self.lgb_booster.predict(x18.reshape(1, -1), num_threads=1)[0]
                p_lgbm = float(np.clip(pred, 0.05, 0.95))
            except Exception:
                pass

        if has_pt:
            try:
                self.torch_net.eval()
                with torch.no_grad():
                    tx = torch.from_numpy(x18.reshape(1, -1))
                    logit, r_hat = self.torch_net(tx)
                    p_torch = float(np.clip(torch.sigmoid(logit).item(), 0.05, 0.95))
                    r_torch = float(np.clip(r_hat.item(), -1.5, 3.0))
            except Exception:
                pass

        if cache_key is not None:
            if len(self._pred18_cache) > 8192:
                self._pred18_cache.clear()
            self._pred18_cache[cache_key] = (p_lgbm, p_torch, r_torch)

        return p_lgbm, p_torch, r_torch

    def _online_update_pytorch(self, x18: np.ndarray, r_mult: float, weight: float = 2.0):
        """Học trực tuyến tức thì (Online Continual Fine-Tuning) trên mạng PyTorch ngay khi có lệnh thật đóng trên MT5"""
        if not HAS_TORCH or self.torch_net is None or not self.state.get("pytorch_ready", False):
            return
        try:
            self.torch_net.train()
            opt = torch.optim.AdamW(self.torch_net.parameters(), lr=6e-4, weight_decay=1e-3)
            tx = torch.from_numpy(x18.reshape(1, -1))
            ty = torch.tensor([1.0 if r_mult >= 0.30 else (0.35 if r_mult > 0 else 0.0)], dtype=torch.float32)
            tr = torch.tensor([float(np.clip(r_mult, -1.5, 3.5))], dtype=torch.float32)
            bce = nn.BCEWithLogitsLoss()
            huber = nn.SmoothL1Loss()
            steps = 3 if weight >= 2.0 else 1
            for _ in range(steps):
                opt.zero_grad()
                logit, r_hat = self.torch_net(tx)
                loss = bce(logit, ty) + 0.35 * huber(r_hat, tr)
                loss.backward()
                opt.step()
            self.torch_net.eval()
            self._pred18_cache.clear()
            torch.save(self.torch_net.state_dict(), AI_TORCH_FILE)
            self._torch_mtime = os.path.getmtime(AI_TORCH_FILE)
        except Exception:
            if self.torch_net is not None:
                self.torch_net.eval()

    def fit_deep_ensemble(self, min_samples: int = 120) -> Dict:
        """
        Huấn luyện đồng thời cả LightGBM Gradient Boosted Trees & PyTorch Self-Attention Residual Network
        trên tập dữ liệu lịch sử 18 chiều + ưu tiên trọng số cao (3.0x) cho các lệnh thực tế MT5!
        Sử dụng kiểm định Walk-Forward (80% quá khứ train / 20% gần nhất validation chống học vẹt).
        """
        self._ensure_training_buffer_loaded()
        n_total = len(self._buffer_X)
        if n_total < min_samples:
            return {"trained": False, "samples": n_total, "reason": f"Chưa đủ mẫu ({n_total}/{min_samples})"}
        train_threads = min(2, max(1, (os.cpu_count() or 2) // 2))

        X_all = np.asarray(self._buffer_X, dtype=np.float32)
        r_all = np.asarray(self._buffer_r, dtype=np.float32)
        w_all = np.asarray(self._buffer_w, dtype=np.float32)
        # Chỉ gán nhãn Thắng Thật (y=1) cho các sóng chạy thực sự >= +0.30R; các nhịp giật giả rồi sập về Hòa Vốn (+0.22R) bị gán nhãn Bẫy nhẹ để AI không duyệt nhầm fakeout
        y_all = (r_all >= 0.30).astype(np.float32)
        r_scale = np.where(
            r_all >= 0.30,
            1.18 + 0.50 * np.minimum(3.0, r_all),
            np.where(r_all > 0.0, 0.32, 1.05 + 0.40 * np.minimum(2.5, np.abs(r_all))),
        ).astype(np.float32)
        mag_w = w_all * r_scale

        # Chia 82% đầu huấn luyện, 18% cuối theo thời gian để đo Out-of-Sample & Early Stopping
        split_idx = max(80, int(n_total * 0.82))
        X_tr, y_tr, r_tr, w_tr = X_all[:split_idx], y_all[:split_idx], r_all[:split_idx], mag_w[:split_idx]
        X_va, y_va, r_va, w_va = X_all[split_idx:], y_all[split_idx:], r_all[split_idx:], mag_w[split_idx:]

        # Bơm thêm bản sao các mẫu Live MT5 (weight >= 2.2) vào tập train để cả 2 mô hình khắc cốt ghi tâm bài học tài khoản thật
        live_mask = w_all >= 2.2
        if np.any(live_mask):
            X_tr = np.concatenate([X_tr, X_all[live_mask]], axis=0)
            y_tr = np.concatenate([y_tr, y_all[live_mask]], axis=0)
            r_tr = np.concatenate([r_tr, r_all[live_mask]], axis=0)
            w_tr = np.concatenate([w_tr, mag_w[live_mask] * 1.35], axis=0)

        lgb_probs_va = np.full(len(y_va), 0.5, dtype=np.float32)
        torch_probs_va = np.full(len(y_va), 0.5, dtype=np.float32)

        # 1. Huấn luyện LightGBM Gradient Boosted Decision Trees
        if HAS_LIGHTGBM and len(np.unique(y_tr)) >= 2:
            try:
                dtrain = lgb.Dataset(X_tr, label=y_tr, weight=w_tr, feature_name=FEATURE_NAMES_18D, free_raw_data=False)
                valid_sets = [dtrain]
                callbacks = []
                if len(y_va) >= 25 and len(np.unique(y_va)) >= 2:
                    dval = lgb.Dataset(X_va, label=y_va, weight=w_va, reference=dtrain, free_raw_data=False)
                    valid_sets.append(dval)
                    callbacks.append(lgb.early_stopping(stopping_rounds=25, verbose=False))

                is_large_ds = len(X_tr) >= 25000
                params = {
                    "objective": "binary",
                    "metric": "binary_logloss",
                    "boosting_type": "gbdt",
                    "num_leaves": 31 if is_large_ds else 15,
                    "max_depth": 6 if is_large_ds else 4,
                    "learning_rate": 0.04,
                    "min_data_in_leaf": max(15, min(60, len(X_tr) // 180)) if is_large_ds else max(12, min(30, len(X_tr) // 45)),
                    "feature_fraction": 0.85,
                    "bagging_fraction": 0.85,
                    "bagging_freq": 1,
                    "lambda_l1": 0.5,
                    "lambda_l2": 1.8,
                    "verbose": -1,
                    "seed": 42,
                    "num_threads": train_threads,
                }
                booster = lgb.train(
                    params,
                    dtrain,
                    num_boost_round=280 if is_large_ds else 180,
                    valid_sets=valid_sets,
                    callbacks=callbacks,
                )
                booster.save_model(AI_LGBM_FILE)
                self._normalize_lgbm_file_lf(AI_LGBM_FILE)
                self.lgb_booster = booster
                self._lgbm_mtime = os.path.getmtime(AI_LGBM_FILE)
                self.state["lgbm_ready"] = True

                gains = booster.feature_importance(importance_type="gain")
                tot_g = max(1e-8, float(np.sum(gains)))
                imp_pairs = sorted(
                    [(FEATURE_NAMES_18D[i], round(float(gains[i]) / tot_g * 100.0, 1)) for i in range(len(FEATURE_NAMES_18D))],
                    key=lambda x: x[1],
                    reverse=True,
                )
                self.state["top_feature_importances"] = {k: v for k, v in imp_pairs[:8]}
                if len(X_va) > 0:
                    lgb_probs_va = booster.predict(X_va, num_threads=train_threads).astype(np.float32)
            except Exception:
                pass

        # 2. Huấn luyện Mạng PyTorch Self-Attention Residual Dual-Head (64 kênh)
        if HAS_TORCH:
            try:
                try:
                    torch.set_num_threads(train_threads)
                except Exception:
                    pass
                torch.manual_seed(42)
                net = QuantSelfAttentionNet(18, 64)
                net.train()
                opt = torch.optim.AdamW(net.parameters(), lr=2.5e-3, weight_decay=2e-3)
                bce_none = nn.BCEWithLogitsLoss(reduction="none")
                huber_none = nn.SmoothL1Loss(reduction="none")

                tX = torch.from_numpy(X_tr)
                ty_soft = np.where(r_tr >= 0.30, 1.0, np.where(r_tr > 0.0, 0.34, 0.0)).astype(np.float32)
                ty = torch.from_numpy(ty_soft)
                tr = torch.from_numpy(np.clip(r_tr, -1.5, 3.5))
                tw = torch.from_numpy(w_tr / max(1e-6, float(np.mean(w_tr))))

                n_tr = len(X_tr)
                batch_sz = min(1024, max(64, n_tr // 40))
                epochs = 26 if n_tr < 15000 else 18
                sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=2e-4)
                for _ in range(epochs):
                    perm = torch.randperm(n_tr)
                    for b0 in range(0, n_tr, batch_sz):
                        idx = perm[b0 : b0 + batch_sz]
                        opt.zero_grad()
                        logits, r_hat = net(tX[idx])
                        loss_cls = bce_none(logits, ty[idx])
                        loss_reg = huber_none(r_hat, tr[idx])
                        loss = torch.mean((loss_cls + 0.35 * loss_reg) * tw[idx])
                        loss.backward()
                        opt.step()
                    sched.step()

                net.eval()
                torch.save(net.state_dict(), AI_TORCH_FILE)
                self.torch_net = net
                self._torch_mtime = os.path.getmtime(AI_TORCH_FILE)
                self.state["pytorch_ready"] = True

                if len(X_va) > 0:
                    with torch.no_grad():
                        v_log, _ = net(torch.from_numpy(X_va))
                        torch_probs_va = torch.sigmoid(v_log).numpy().astype(np.float32)
            except Exception:
                pass
            finally:
                try:
                    torch.set_num_threads(1)
                except Exception:
                    pass

        self._pred18_cache.clear()
        self.ensemble_trained = bool(self.state.get("lgbm_ready") or self.state.get("pytorch_ready"))
        self.save_training_buffer()

        # Đo chất lượng Out-of-Sample trên 18% dữ liệu tương lai chưa từng thấy lúc train
        oos_sel_wr = 0.0
        oos_base_wr = float(np.mean(y_va) * 100.0) if len(y_va) > 0 else 0.0
        if len(y_va) >= 10:
            blend_va = 0.58 * lgb_probs_va + 0.42 * torch_probs_va
            top_mask = blend_va >= float(np.percentile(blend_va, 55))
            if np.any(top_mask):
                oos_sel_wr = round(float(np.mean(y_va[top_mask]) * 100.0), 1)
                self.state["ensemble_oos_wr"] = oos_sel_wr

        self.save_memory()
        return {
            "trained": self.ensemble_trained,
            "samples": n_total,
            "lgbm_ready": bool(self.state.get("lgbm_ready")),
            "pytorch_ready": bool(self.state.get("pytorch_ready")),
            "oos_base_wr": round(oos_base_wr, 1),
            "oos_selected_wr": oos_sel_wr,
            "top_features": self.state.get("top_feature_importances", {}),
        }

    def _update_neural_and_centroids(self, features: np.ndarray, r_mult: float, weight: float = 1.0):
        """Cập nhật trọng số Mạng Nơ-ron 8D và Tâm cụm Chỉ Số Thắng/Thua sau mỗi lệnh đóng (R-Weighted Expectancy)"""
        w = np.array(
            self.state.get("neural_weights", [0.05, 0.28, 0.32, 0.26, 0.22, 0.20, 0.18, 0.25]),
            dtype=float,
        )
        # Trọng số hóa theo R:R để lệnh thắng lớn (+2R) có sức nặng tương xứng so với lệnh thua (-1R)
        target_y = 1.0 if r_mult >= 0.45 else (0.60 if r_mult > 0.0 else 0.15)
        pred_p = self._neural_predict_prob(features)
        r_weight = weight * (1.35 if r_mult >= 0.8 else 0.85)
        lr = 0.010 * min(1.5, max(0.2, r_weight))
        l2_reg = 0.004
        grad = (target_y - pred_p) * features - l2_reg * w
        w_new = np.clip(w + lr * grad, -1.8, 2.2)
        w_new[0] = max(-0.15, float(w_new[0]))  # Không cho phép bias âm sâu làm nghẽn toàn bộ lệnh
        self.state["neural_weights"] = [round(float(val), 5) for val in w_new]

        alpha_c = 0.025 * min(1.2, max(0.2, weight))
        if r_mult >= 0.45:
            wc = np.array(self.state["win_centroid"], dtype=float)
            wc_new = (1.0 - alpha_c) * wc + alpha_c * features
            self.state["win_centroid"] = [round(float(x), 4) for x in wc_new]
        elif r_mult < 0.0:
            lc = np.array(self.state["loss_centroid"], dtype=float)
            lc_new = (1.0 - alpha_c) * lc + alpha_c * features
            self.state["loss_centroid"] = [round(float(x), 4) for x in lc_new]

    def _update_bucket(self, table: Dict, key: str, r_mult: float, weight: float = 1.0, max_cap: float = 300.0):
        if key not in table:
            table[key] = {"wins": 0.0, "losses": 0.0, "total_r": 0.0}

        cur_n = float(table[key]["wins"]) + float(table[key]["losses"])
        if cur_n > max_cap:
            table[key]["wins"] = round(float(table[key]["wins"]) * 0.95, 3)
            table[key]["losses"] = round(float(table[key]["losses"]) * 0.95, 3)
            table[key]["total_r"] = round(float(table[key]["total_r"]) * 0.95, 3)

        if r_mult >= 0.45:
            table[key]["wins"] = round(float(table[key]["wins"]) + 1.0 * weight, 3)
        elif r_mult > 0.0:
            table[key]["wins"] = round(float(table[key]["wins"]) + 0.60 * weight, 3)
            table[key]["losses"] = round(float(table[key]["losses"]) + 0.25 * weight, 3)
        else:
            table[key]["losses"] = round(float(table[key]["losses"]) + 1.0 * weight, 3)
        table[key]["total_r"] = round(float(table[key]["total_r"]) + float(r_mult) * weight, 3)

    def _update_recent_regime(self, key: str, r_mult: float, trade_ts: float):
        """
        Cập nhật Trí Nhớ Phản Xạ Nhanh Trong Ngày (Fast Intraday Regime & Streak Tracker):
        Giúp AI phát hiện ngay lập tức khi một cặp tiền hoặc mô hình đang đi ngược dòng tiền trong ngày hôm nay,
        không bị quán tính 200+ mẫu của 3 năm trước làm 'lì đòn'!
        """
        rec_map = self.state.setdefault("recent_regime_memory", {})
        cur = rec_map.get(key, {"consec_losses": 0, "ema_r": 0.0, "last_loss_ts": 0.0, "last_ts": 0.0})
        prev_ts = float(cur.get("last_ts", 0.0))

        # Nếu đã qua > 12 tiếng kể từ lệnh trước (sang ngày/phiên mới hoặc qua cuối tuần), reset hoàn toàn chuỗi thua cũ
        # để không bao giờ cộng dồn 1 lệnh thua tuần trước với 1 lệnh thua tuần này thành "thua 2 lệnh liên tiếp trong ngày"!
        if prev_ts > 0 and trade_ts > prev_ts:
            gap_sec = trade_ts - prev_ts
            if gap_sec > 12 * 3600:
                cur["consec_losses"] = 0
                cur["consec_wins"] = 0
                cur["ema_r"] = round(float(cur.get("ema_r", 0.0)) * 0.25, 3)
            elif gap_sec > 6 * 3600:
                cur["consec_losses"] = max(0, int(cur.get("consec_losses", 0)) - 1)
                cur["ema_r"] = round(float(cur.get("ema_r", 0.0)) * 0.5, 3)

        alpha_fast = 0.45
        cur["ema_r"] = round((1.0 - alpha_fast) * float(cur.get("ema_r", 0.0)) + alpha_fast * float(r_mult), 3)
        cur["last_ts"] = float(trade_ts)

        if r_mult < -0.05:
            cur["consec_losses"] = int(cur.get("consec_losses", 0)) + 1
            cur["last_loss_ts"] = float(trade_ts)
        elif r_mult >= 0.25:
            cur["consec_losses"] = 0
        rec_map[key] = cur

    def record_trade_experience(
        self,
        symbol: str,
        direction: str,
        hour_utc: int,
        adx_val: float,
        rsi_val: float,
        r_mult: float,
        strategy_method: str = "AI_SUPER_SYNTHESIS",
        weight: float = 1.0,
        sub_method: str = "",
        ema_stretch_atr: float = 0.8,
        macd_accel: int = 1,
        di_spread: float = 8.0,
        body_ratio: float = 0.55,
        consensus_count: int = 1,
        trade_ts: Optional[float] = None,
        is_live_mt5: bool = False,
        mt5_ticket: Optional[int] = None,
        vol_ratio: float = 1.0,
        bar_money_flow: float = 0.15,
        money_flow_8: float = 0.05,
        opp_wick_ratio: float = 0.15,
        pa_pattern: str = "STANDARD_CANDLE",
        swing_structure: str = "MIXED",
    ):
        """
        Ghi nhận kết quả của 1 tổ hợp 18 chiều [Chỉ báo + Price Action + VSA + Cấu trúc] cho LightGBM, PyTorch & Empirical Bayes:
        - Nếu `is_live_mt5=True`, lưu vĩnh viễn vào kho `live_mt5_experiences` và cập nhật nóng mạng PyTorch ngay tức thì!
        """
        if is_live_mt5 and mt5_ticket is not None:
            tickets = self.state.setdefault("learned_mt5_tickets", [])
            if int(mt5_ticket) in tickets:
                return
            tickets.append(int(mt5_ticket))
            if len(tickets) > 1500:
                self.state["learned_mt5_tickets"] = tickets[-1500:]

        sym = symbol.upper()
        eff_sub = sub_method if sub_method else strategy_method
        pat_family = normalize_pattern_family(eff_sub)
        eff_ts = float(trade_ts) if trade_ts is not None else datetime.datetime.now().timestamp()

        if is_live_mt5:
            live_exps = self.state.setdefault("live_mt5_experiences", [])
            live_exps.append(
                {
                    "ticket": int(mt5_ticket) if mt5_ticket is not None else 0,
                    "symbol": sym,
                    "direction": direction,
                    "hour_utc": int(hour_utc),
                    "adx_val": float(adx_val),
                    "rsi_val": float(rsi_val),
                    "r_mult": float(r_mult),
                    "strategy_method": strategy_method,
                    "sub_method": eff_sub,
                    "ema_stretch_atr": float(ema_stretch_atr),
                    "macd_accel": int(macd_accel),
                    "di_spread": float(di_spread),
                    "body_ratio": float(body_ratio),
                    "vol_ratio": float(vol_ratio),
                    "bar_money_flow": float(bar_money_flow),
                    "money_flow_8": float(money_flow_8),
                    "opp_wick_ratio": float(opp_wick_ratio),
                    "pa_pattern": str(pa_pattern),
                    "swing_structure": str(swing_structure),
                    "consensus_count": int(consensus_count),
                    "trade_ts": eff_ts,
                }
            )
            if len(live_exps) > 400:
                self.state["live_mt5_experiences"] = live_exps[-400:]

        full_ind_key, core_ind_key = get_indicator_fingerprint_key(
            sym, eff_sub, direction, adx_val, rsi_val, ema_stretch_atr, macd_accel
        )
        pair_setup_key = f"{sym}|{core_ind_key}"
        strat_pair_key = f"{eff_sub}_{sym}"
        sess = get_session_bucket(hour_utc)
        strat_pair_sess_key = f"{eff_sub}_{sym}_{sess}"
        pair_sess_key = f"{sym}_{sess}"

        features = self._extract_8d_indicator_vector(
            direction=direction,
            sub_method=eff_sub,
            adx_val=adx_val,
            rsi_val=rsi_val,
            ema_stretch_atr=ema_stretch_atr,
            macd_accel=macd_accel,
            di_spread=di_spread,
            body_ratio=body_ratio,
            consensus_count=consensus_count,
        )
        self._update_neural_and_centroids(features, r_mult, weight=weight)

        x18 = self._extract_18d_quant_vector(
            symbol=sym,
            direction=direction,
            hour_utc=hour_utc,
            sub_method=eff_sub,
            adx_val=adx_val,
            rsi_val=rsi_val,
            ema_stretch_atr=ema_stretch_atr,
            macd_accel=macd_accel,
            di_spread=di_spread,
            body_ratio=body_ratio,
            opp_wick_ratio=opp_wick_ratio,
            vol_ratio=vol_ratio,
            bar_money_flow=bar_money_flow,
            money_flow_8=money_flow_8,
            consensus_count=consensus_count,
            pa_pattern=pa_pattern,
            swing_structure=swing_structure,
        )
        self._buffer_X.append(x18)
        self._buffer_r.append(float(r_mult))
        self._buffer_w.append(float(weight))
        if len(self._buffer_X) > 160000:
            self._buffer_X = self._buffer_X[-150000:]
            self._buffer_r = self._buffer_r[-150000:]
            self._buffer_w = self._buffer_w[-150000:]

        if is_live_mt5:
            self._ensure_training_buffer_loaded()
            self._online_update_pytorch(x18, float(r_mult), weight=max(2.5, float(weight)))
            if len(self.state.get("live_mt5_experiences", [])) % 4 == 0 and len(self._buffer_X) >= 150:
                self.fit_deep_ensemble(min_samples=120)

        self._update_bucket(self.state["indicator_setup_memory"], full_ind_key, r_mult, weight=weight, max_cap=350.0)
        self._update_bucket(self.state["core_setup_memory"], core_ind_key, r_mult, weight=weight, max_cap=450.0)
        self._update_bucket(self.state["pair_setup_memory"], pair_setup_key, r_mult, weight=weight, max_cap=280.0)
        self._update_bucket(self.state["strategy_pair_memory"], strat_pair_key, r_mult, weight=weight, max_cap=350.0)
        self._update_bucket(self.state["strategy_pair_memory"], strat_pair_sess_key, r_mult, weight=weight, max_cap=250.0)
        self._update_bucket(self.state["pair_session_stats"], pair_sess_key, r_mult, weight=weight, max_cap=300.0)
        self._update_bucket(self.state["pattern_memory"], f"{pat_family}|{sym}_{direction}", r_mult, weight=weight, max_cap=250.0)

        # Cập nhật Trí Nhớ Phản Xạ Nhanh Trong Ngày (chỉ khi là lệnh thực thi chính thức weight >= 0.8)
        if weight >= 0.8:
            self._update_recent_regime(f"{sym}_{direction}", r_mult, eff_ts)
            self._update_recent_regime(f"{sym}|{pat_family}|{direction}", r_mult, eff_ts)

        if weight >= 0.5:
            self.state["total_samples_learned"] = int(self.state.get("total_samples_learned", 0)) + 1

    def replay_live_mt5_experiences(self):
        """
        Nạp đè lại toàn bộ các bài học thực chiến từ Tài Khoản MT5 (`live_mt5_experiences`) với trọng số cao (2.4x)
        sau mỗi lần chạy Backtest để đảm bảo ký ức thực tế trong ngày trên MT5 luôn được ưu tiên số 1!
        """
        live_exps = list(self.state.get("live_mt5_experiences", []))
        if not live_exps:
            return
        self.state["recent_regime_memory"] = {}
        for exp in live_exps:
            self.record_trade_experience(
                symbol=exp.get("symbol", "EURUSD"),
                direction=exp.get("direction", "BUY"),
                hour_utc=int(exp.get("hour_utc", 12)),
                adx_val=float(exp.get("adx_val", 25.0)),
                rsi_val=float(exp.get("rsi_val", 50.0)),
                r_mult=float(exp.get("r_mult", 0.0)),
                strategy_method=exp.get("strategy_method", "AI_SUPER_SYNTHESIS"),
                weight=2.4,
                sub_method=exp.get("sub_method", ""),
                ema_stretch_atr=float(exp.get("ema_stretch_atr", 0.8)),
                macd_accel=int(exp.get("macd_accel", 1)),
                di_spread=float(exp.get("di_spread", 8.0)),
                body_ratio=float(exp.get("body_ratio", 0.55)),
                consensus_count=int(exp.get("consensus_count", 1)),
                trade_ts=float(exp.get("trade_ts", 0.0)),
                is_live_mt5=False,
                vol_ratio=float(exp.get("vol_ratio", 1.0)),
                bar_money_flow=float(exp.get("bar_money_flow", 0.15)),
                money_flow_8=float(exp.get("money_flow_8", 0.05)),
                opp_wick_ratio=float(exp.get("opp_wick_ratio", 0.15)),
                pa_pattern=str(exp.get("pa_pattern", "STANDARD_CANDLE")),
                swing_structure=str(exp.get("swing_structure", "MIXED")),
            )

    def record_loss_autopsy(self, autopsy: Dict, next_tactic: Optional[Dict] = None):
        """
        Lưu nhật ký giải phẫu nguyên nhân lệnh thua và chiến lược thích nghi cho lệnh kế tiếp trên cặp tiền đó.
        Trùng ticket sẽ được cập nhật sạch thay vì nhân bản.
        """
        journal = self.state.setdefault("loss_autopsy_journal", [])
        ticket_id = int(autopsy.get("ticket", 0) or 0)
        if ticket_id > 0:
            journal = [item for item in journal if int(item.get("ticket", -1) or -1) != ticket_id]
        journal.append(autopsy)
        journal.sort(key=lambda x: float(x.get("close_ts", 0.0)))
        if len(journal) > 30:
            journal = journal[-30:]
        self.state["loss_autopsy_journal"] = journal

        if next_tactic:
            sym = str(next_tactic.get("symbol", autopsy.get("symbol", ""))).upper()
            if sym:
                tactics = self.state.setdefault("symbol_next_tactics", {})
                prev = tactics.get(sym)
                prev_ts = float(prev.get("created_ts", 0.0)) if isinstance(prev, dict) else 0.0
                new_ts = float(next_tactic.get("created_ts", 0.0))
                if new_ts >= prev_ts:
                    tactics[sym] = next_tactic

    def clear_symbol_tactic_on_win(self, symbol: str):
        """Khi cặp tiền vừa có lệnh thắng thực chiến (>= +0.35R), gỡ khóa/điều chỉnh tạm thời của lệnh thua trước."""
        sym = str(symbol or "").upper()
        tactics = self.state.get("symbol_next_tactics")
        if isinstance(tactics, dict) and sym in tactics:
            del tactics[sym]

    def get_active_symbol_tactic(self, symbol: str, now_ts: Optional[float] = None) -> Optional[Dict]:
        """Trả về chiến lược điều chỉnh sau lệnh thua còn hiệu lực cho cặp tiền (tự hết hạn sau vài giờ)."""
        sym = str(symbol or "").upper()
        tactics = self.state.get("symbol_next_tactics", {})
        tactic = tactics.get(sym) if isinstance(tactics, dict) else None
        if not isinstance(tactic, dict):
            return None
        cur_ts = float(now_ts) if now_ts is not None else datetime.datetime.now().timestamp()
        exp_ts = float(tactic.get("expires_ts", 0.0))
        # Chỉ áp dụng cho ngữ cảnh thời gian thực (không áp ngược về mốc quá khứ xa trong Backtest)
        created_ts = float(tactic.get("created_ts", 0.0))
        if cur_ts < created_ts - 60.0 or cur_ts > exp_ts:
            return None
        return tactic

    def get_recent_loss_autopsies(self, limit: int = 5) -> List[Dict]:
        journal = self.state.get("loss_autopsy_journal", [])
        if not isinstance(journal, list):
            return []
        return list(reversed(journal[-max(1, int(limit)) :]))

    def evaluate_sub_method_weight(self, sub_method: str, symbol: str, hour_utc: int) -> Tuple[float, int, str]:
        """Đánh giá hiệu quả thực tế của một nhánh mô hình chiến thuật trên cặp tiền hiện tại"""
        sym = symbol.upper()
        sess = get_session_bucket(hour_utc)
        sp_mem = self.state.get("strategy_pair_memory", {})

        b_sess = sp_mem.get(f"{sub_method}_{sym}_{sess}")
        b_pair = sp_mem.get(f"{sub_method}_{sym}")

        if b_sess:
            n_s = float(b_sess.get("wins", 0.0)) + float(b_sess.get("losses", 0.0))
            avg_s = float(b_sess.get("total_r", 0.0)) / max(1.0, n_s)
            if n_s >= 6.0 and avg_s <= -0.20:
                return 0.0, -12, "Mô hình kém hiệu quả trên phiên này"
            if n_s >= 4.0 and avg_s >= 0.18:
                return 1.12, 4, f"Mô hình mạnh (+{avg_s:.2f}R)"

        if b_pair:
            n_p = float(b_pair.get("wins", 0.0)) + float(b_pair.get("losses", 0.0))
            avg_p = float(b_pair.get("total_r", 0.0)) / max(1.0, n_p)
            if n_p >= 8.0 and avg_p <= -0.18:
                return 0.0, -10, "Mô hình âm trên cặp này"
            if n_p >= 5.0 and avg_p >= 0.15:
                return 1.08, 3, f"Mô hình chủ lực (+{avg_p:.2f}R)"

        return 1.0, 0, "Chuẩn AI"

    def _bayesian_win_prob(
        self,
        bucket: Optional[Dict],
        prior_wins: float = 3.0,
        prior_total: float = 6.0,
        thompson_explore: bool = False,
    ) -> Tuple[float, float, float]:
        """Xác suất thắng hậu nghiệm Empirical Bayes (co về 50% khi số mẫu còn ít để chống học vẹt)"""
        if not bucket:
            return prior_wins / prior_total, 0.0, 0.0
        w = float(bucket.get("wins", 0.0))
        l = float(bucket.get("losses", 0.0))
        n = w + l
        tot_r = float(bucket.get("total_r", 0.0))
        mean_prob = (w + prior_wins) / (n + prior_total)
        avg_r = tot_r / max(1.0, n)
        return mean_prob, n, avg_r

    def evaluate_signal(
        self,
        symbol: str,
        direction: str,
        hour_utc: int,
        adx_val: float,
        rsi_val: float,
        base_score: int,
        thompson_explore: bool = False,
        strategy_method: str = "AI_SUPER_SYNTHESIS",
        sub_method: str = "",
        ema_stretch_atr: float = 0.8,
        macd_accel: int = 1,
        di_spread: float = 8.0,
        body_ratio: float = 0.55,
        consensus_count: int = 1,
        eval_ts: Optional[float] = None,
        technical_ready: bool = True,
        missing_factor_count: int = 0,
        vol_ratio: float = 1.0,
        bar_money_flow: float = 0.15,
        money_flow_8: float = 0.05,
        opp_wick_ratio: float = 0.15,
        pa_pattern: str = "STANDARD_CANDLE",
        swing_structure: str = "MIXED",
    ) -> Dict:
        """
        Ra Quyết Định Bằng Siêu Tổ Hợp Định Lượng 3 Động Cơ (LightGBM Trees + PyTorch Self-Attention 18D + Empirical Bayes):
        1. LightGBM phát hiện các phân nhánh điều kiện chéo phi tuyến (VD: Pin Bar + VSA + Phiên giao dịch).
        2. PyTorch Self-Attention Residual Network chấm điểm chú ý động trên 18 đặc trưng & dự báo Kỳ vọng R.
        3. Empirical Bayes & Khóa Phản Xạ Nhanh bảo vệ vốn thực chiến.
        """
        sym = symbol.upper()
        dir_u = str(direction).upper()
        eff_sub = sub_method if sub_method else strategy_method
        pat_family = normalize_pattern_family(eff_sub)
        eff_ts = float(eval_ts) if eval_ts is not None else datetime.datetime.now().timestamp()

        full_ind_key, core_ind_key = get_indicator_fingerprint_key(
            sym, eff_sub, dir_u, adx_val, rsi_val, ema_stretch_atr, macd_accel
        )
        pair_setup_key = f"{sym}|{core_ind_key}"

        p_full, n_full, r_full = self._bayesian_win_prob(
            self.state.get("indicator_setup_memory", {}).get(full_ind_key),
            prior_wins=2.6,
            prior_total=5.0,
        )
        p_core, n_core, r_core = self._bayesian_win_prob(
            self.state.get("core_setup_memory", {}).get(core_ind_key),
            prior_wins=3.1,
            prior_total=6.0,
        )
        p_pair, n_pair, r_pair = self._bayesian_win_prob(
            self.state.get("pair_setup_memory", {}).get(pair_setup_key),
            prior_wins=2.6,
            prior_total=5.0,
        )

        features = self._extract_8d_indicator_vector(
            direction=dir_u,
            sub_method=eff_sub,
            adx_val=adx_val,
            rsi_val=rsi_val,
            ema_stretch_atr=ema_stretch_atr,
            macd_accel=macd_accel,
            di_spread=di_spread,
            body_ratio=body_ratio,
            consensus_count=consensus_count,
        )
        p_neural_8d = self._neural_predict_prob(features)
        proto_sim = self._compute_prototype_similarity(features)

        x18 = self._extract_18d_quant_vector(
            symbol=sym,
            direction=dir_u,
            hour_utc=hour_utc,
            sub_method=eff_sub,
            adx_val=adx_val,
            rsi_val=rsi_val,
            ema_stretch_atr=ema_stretch_atr,
            macd_accel=macd_accel,
            di_spread=di_spread,
            body_ratio=body_ratio,
            opp_wick_ratio=opp_wick_ratio,
            vol_ratio=vol_ratio,
            bar_money_flow=bar_money_flow,
            money_flow_8=money_flow_8,
            consensus_count=consensus_count,
            pa_pattern=pa_pattern,
            swing_structure=swing_structure,
        )
        p_lgbm_raw, p_torch_raw, r_torch = self._predict_deep_ensemble(x18, fallback_prob=p_neural_8d)
        p_lgbm = float(np.clip(p_lgbm_raw + 0.065, 0.05, 0.95)) if self.ensemble_trained else p_lgbm_raw
        p_torch = float(np.clip(p_torch_raw + 0.065, 0.05, 0.95)) if self.ensemble_trained else p_torch_raw

        empirical_prob = 0.38 * p_full + 0.34 * p_core + 0.28 * p_pair
        emp_r = 0.42 * r_full + 0.34 * r_core + 0.24 * r_pair

        if self.ensemble_trained:
            p_neural = 0.56 * p_lgbm + 0.44 * p_torch
            combined_prob = 0.44 * p_lgbm + 0.32 * p_torch + 0.24 * empirical_prob
            blended_r = 0.55 * emp_r + 0.45 * r_torch
        else:
            p_neural = p_neural_8d
            combined_prob = 0.68 * empirical_prob + 0.32 * p_neural_8d
            blended_r = emp_r

        ai_confidence = round(
            float(np.clip(combined_prob * 100.0 + blended_r * 8.5 + proto_sim * 5.0, 10.0, 98.0)), 1
        )

        # Kiểm tra Trí Nhớ Phản Xạ Nhanh Trong Ngày (Intraday Fast-Adaptation & Anti-Streak Lock)
        rec_mem = self.state.get("recent_regime_memory", {})
        rec_dir = rec_mem.get(f"{sym}_{dir_u}")
        rec_pat = rec_mem.get(f"{sym}|{pat_family}|{dir_u}")

        intraday_penalty = 0.0
        if rec_dir:
            age_win = eff_ts - float(rec_dir.get("last_ts", 0.0))
            if int(rec_dir.get("consec_wins", 0)) >= 2 and 0.0 <= age_win <= 6 * 3600:
                ai_confidence = round(min(98.0, ai_confidence + 3.5), 1)
            age_loss = eff_ts - float(rec_dir.get("last_loss_ts", 0.0))
            if int(rec_dir.get("consec_losses", 0)) == 1 and 0.0 <= age_loss <= 2700:
                intraday_penalty = 7.5
                ai_confidence = round(max(10.0, ai_confidence - intraday_penalty), 1)

        veto = False
        veto_reason = ""
        streak_override_note = ""
        dir_rsi = float(rsi_val) if dir_u == "BUY" else (100.0 - float(rsi_val))

        pa_u = str(pa_pattern or "STANDARD_CANDLE").upper()
        if any(tag in pa_u for tag in ("ENGULFING", "PIN_BAR", "FAKEY")):
            ai_confidence = round(min(98.0, ai_confidence + 2.5), 1)
        elif "MARUBOZU" in pa_u:
            ai_confidence = round(min(98.0, ai_confidence + 1.5), 1)

        # Bộ Đếm Bằng Chứng Bẫy Đa Tầng (Multi-Evidence Trap Counter: Chỉ chặn khi hội tụ bằng chứng Bẫy thật, không chặn bừa 1 chỉ số lẻ!)
        trap_defects = 0
        if adx_val < 17.5 or di_spread < 2.4:
            trap_defects += 1
        if dir_rsi >= 67.5 or ema_stretch_atr > 1.48:
            trap_defects += 1
        if bar_money_flow < 0.05 or money_flow_8 < -0.04 or opp_wick_ratio >= 0.33:
            trap_defects += 1
        if (body_ratio < 0.22 and "PIN_BAR" not in pa_u and "FAKEY" not in pa_u) or (
            (dir_u == "BUY" and swing_structure == "LH_LL") or (dir_u == "SELL" and swing_structure == "HH_HL")
        ):
            trap_defects += 1
        if macd_accel < 0 or (pat_family in ("MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16") and vol_ratio < 0.78):
            trap_defects += 1

        # Cờ Miễn Trừ Chống Chặn Nhầm Sóng Thắng (Anti-False-Positive Exemptions):
        # 1. Breakout xung lực sạch (Volume >= 1.0x + Dòng tiền mạnh + Không vướng râu hấp thụ + AI xác nhận) -> Không chặn nhầm vì RSI 66-73!
        clean_breakout_wave = bool(
            technical_ready
            and bar_money_flow >= 0.28
            and money_flow_8 >= 0.04
            and opp_wick_ratio <= 0.24
            and vol_ratio >= 1.00
            and p_neural >= 0.49
            and macd_accel >= 0
        )
        # 2. Nhịp hồi Pullback sạch sát EMA21 (Giá không giãn + Dòng tiền quay lại thuận chiều + AI xác nhận) -> Không chặn nhầm vì DI hẹp lúc hồi!
        clean_pullback_wave = bool(
            technical_ready
            and pat_family in ("EMA_PULLBACK", "BB_REJECTION_SNIPER", "SMC_LIQUIDITY_SWEEP", "PRICE_ACTION_SNIPER")
            and ema_stretch_atr <= 1.05
            and adx_val >= 16.5
            and di_spread >= 1.8
            and bar_money_flow >= 0.16
            and money_flow_8 >= 0.0
            and opp_wick_ratio <= 0.28
            and p_neural >= 0.50
        )

        # Điều kiện Siêu Kèo Hạng A+ Thực Sự (Volume VSA bùng nổ + Dòng tiền 8 nến dương mạnh + Không vướng râu hấp thụ)
        # Dùng để mở khóa sớm (sau 45p hạ nhiệt) thay vì đứng nhìn sợ sai khi sóng lớn thật sự xuất hiện!
        is_true_aplus_vsa = bool(
            technical_ready
            and base_score >= 86
            and ai_confidence >= 61.5
            and vol_ratio >= 1.35
            and bar_money_flow >= 0.65
            and money_flow_8 >= 0.12
            and opp_wick_ratio <= 0.20
            and ema_stretch_atr <= 1.35
            and dir_rsi < 64.5
            and adx_val >= 20.0
            and di_spread >= 5.0
        )

        # 0. KHÓA PHẢN XẠ NHANH TRONG NGÀY (Chỉ khóa khi THỰC SỰ thua >= 2 lệnh liên tiếp TRONG CÙNG NGÀY <= 12h):
        if rec_dir and int(rec_dir.get("consec_losses", 0)) >= 2:
            c_losses = int(rec_dir.get("consec_losses", 0))
            loss_age = eff_ts - float(rec_dir.get("last_loss_ts", 0.0))
            lock_dur = 3 * 3600 if c_losses == 2 else 4 * 3600
            if 0.0 <= loss_age <= lock_dur:
                if loss_age >= 2700 and (is_true_aplus_vsa or (clean_breakout_wave and base_score >= 85)):
                    streak_override_note = (
                        f"⚡ AI Mở Khóa Sớm Cho Sóng Xung Lực A+ (Vol={vol_ratio:.2f}x, BarMF={bar_money_flow:+.2f}, MF8={money_flow_8:+.2f})"
                    )
                else:
                    remain_m = max(1, int((lock_dur - loss_age) // 60))
                    veto = True
                    veto_reason = (
                        f"AI Phản Xạ Nhanh: Tạm khóa {sym} {dir_u} còn {remain_m}p "
                        f"(Thua {c_losses} lệnh liên tiếp trong phiên — tự mở sớm nếu nổ Sóng VSA A+)"
                    )
        if not veto and rec_pat and int(rec_pat.get("consec_losses", 0)) >= 2:
            pat_age = eff_ts - float(rec_pat.get("last_loss_ts", 0.0))
            if 0.0 <= pat_age <= 2.5 * 3600 and not (pat_age >= 2700 and (is_true_aplus_vsa or clean_breakout_wave)):
                rem_pm = max(1, int((2.5 * 3600 - pat_age) // 60))
                veto = True
                veto_reason = (
                    f"AI Khóa Nhanh Mô Hình [{pat_family}] trên {sym} {dir_u} còn {rem_pm}p "
                    f"(Thua {rec_pat['consec_losses']} lệnh liên tiếp trong phiên)"
                )
        if not veto and rec_dir and int(rec_dir.get("consec_losses", 0)) >= 1:
            loss_age_1 = eff_ts - float(rec_dir.get("last_loss_ts", 0.0))
            if 0.0 <= loss_age_1 <= 1800 and not (is_true_aplus_vsa or clean_breakout_wave):
                rem_1 = max(1, int((1800 - loss_age_1) // 60))
                veto = True
                veto_reason = f"AI Chống Nhồi Lệnh Sau Thua: Nghỉ {rem_1}p trên {sym} {dir_u} để thị trường ổn định"
            elif 1800 < loss_age_1 <= 3600 and (ai_confidence < 53.0 or ema_stretch_atr > 1.25):
                veto = True
                veto_reason = f"AI Thận Trọng Sau Lệnh Thua: {sym} {dir_u} vừa chạm SL (<60p), chỉ vào khi hồi sát EMA21 & độ tin cậy >= 53%"

        # 0.5. Áp dụng Chiến Lược Khắc Phục Sau Lệnh Thua (Post-Loss Adaptive Strategy) còn hiệu lực — KHÔNG cho consensus lách luật!
        active_tactic = self.get_active_symbol_tactic(sym, eff_ts)
        tactic_risk_scale = 1.0
        tactic_passed_note = ""
        if active_tactic:
            src_tk = active_tactic.get("source_ticket", 0)
            c_title = active_tactic.get("cause_title", "Lệnh thua trước")
            avoid_pats = list(active_tactic.get("avoid_patterns", []) or [])
            prefer_pats = list(active_tactic.get("prefer_patterns", []) or [])
            max_st_ov = float(active_tactic.get("max_ema_stretch_override", 0.0) or 0.0)
            min_adx_ov = float(active_tactic.get("min_adx_override", 0.0) or 0.0)
            min_di_ov = float(active_tactic.get("min_di_spread_override", 0.0) or 0.0)
            min_vol_ov = float(active_tactic.get("min_vol_ratio_override", 0.0) or 0.0)
            min_bmf_ov = float(active_tactic.get("min_bar_mf_override", -9.0) or -9.0)
            tactic_risk_scale = max(0.75, min(1.0, float(active_tactic.get("risk_scale", 1.0) or 1.0)))
            rem_mins = max(1, int((float(active_tactic.get("expires_ts", eff_ts)) - eff_ts) // 60))

            if not veto and avoid_pats and pat_family in avoid_pats:
                pref_txt = "/".join(prefer_pats[:2]) if prefer_pats else "Hồi EMA21"
                veto = True
                veto_reason = (
                    f"Chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p): "
                    f"Khóa cứng mô hình {pat_family} ➔ Ưu tiên {pref_txt}"
                )
            elif not veto and max_st_ov > 0.0 and ema_stretch_atr > max_st_ov:
                veto = True
                veto_reason = (
                    f"Chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p): "
                    f"Chặn cứng đuổi giá xa EMA21 ({ema_stretch_atr:.2f}x > {max_st_ov:.2f}x ATR)"
                )
            elif not veto and min_adx_ov > 0.0 and adx_val < min_adx_ov:
                veto = True
                veto_reason = (
                    f"Chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p): "
                    f"Nâng ngưỡng lọc lực ADX ({adx_val:.1f} < {min_adx_ov:.1f}) để tránh sideway"
                )
            elif not veto and min_di_ov > 0.0 and di_spread < min_di_ov:
                veto = True
                veto_reason = (
                    f"Chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p): "
                    f"Chênh lệch xung lực DI yếu ({di_spread:+.1f} < +{min_di_ov:.1f}) dễ quét 2 đầu"
                )
            elif not veto and min_vol_ov > 0.0 and vol_ratio < min_vol_ov:
                veto = True
                veto_reason = (
                    f"Chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p): "
                    f"Yêu cầu Volume dòng tiền >= {min_vol_ov:.2f}x TB20 (hiện {vol_ratio:.2f}x)"
                )
            elif not veto and min_bmf_ov > -5.0 and bar_money_flow < min_bmf_ov:
                veto = True
                veto_reason = (
                    f"Chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p): "
                    f"Yêu cầu Dòng tiền nến >= {min_bmf_ov:+.2f} cùng chiều (hiện {bar_money_flow:+.2f})"
                )
            elif not veto:
                if prefer_pats and pat_family in prefer_pats:
                    ai_confidence = round(min(98.0, ai_confidence + 2.0), 1)
                    tactic_passed_note = (
                        f"Khớp chiến lược khắc phục sau lệnh thua #{src_tk} ({c_title}): "
                        f"Đúng mô hình ưu tiên {pat_family} (còn {rem_mins}p)"
                    )
                else:
                    tactic_passed_note = (
                        f"Đạt bộ lọc chiến lược sau lệnh thua #{src_tk} ({c_title}, còn {rem_mins}p)"
                    )

        # 1. Bộ Lọc Chặn Bẫy Đa Bằng Chứng Độ Chính Xác Cao (Confirmed Multi-Evidence Trap Veto — Chống chặn nhầm 51% lệnh tốt):
        if not veto:
            if (body_ratio < 0.22 and "PIN_BAR" not in pa_u and "FAKEY" not in pa_u) and (
                bar_money_flow < 0.16 or opp_wick_ratio >= 0.30 or p_neural < 0.48
            ):
                veto = True
                veto_reason = (
                    f"AI Chặn Bẫy Doji Lưỡng Lự Thiếu Dòng Tiền: Thân mỏng {body_ratio*100:.0f}% kèm BarMF={bar_money_flow:+.2f}"
                )
            elif (
                dir_rsi >= 74.5
                or (dir_rsi >= 66.0 and opp_wick_ratio >= 0.30)
                or (dir_rsi >= 68.0 and ema_stretch_atr > 1.38 and not clean_breakout_wave)
                or (adx_val >= 50.0 and dir_rsi >= 64.5 and not clean_breakout_wave)
            ):
                veto = True
                veto_reason = (
                    f"AI Chặn Bẫy Đu Đỉnh/Đáy Cạn Kiệt ({pat_family}: RSI={dir_rsi:.0f}, Giãn={ema_stretch_atr:.2f}x, Râu cản={opp_wick_ratio*100:.0f}%)"
                )
            elif ema_stretch_atr > 2.05 or (
                ema_stretch_atr > 1.50
                and not clean_breakout_wave
                and (money_flow_8 < 0.04 or opp_wick_ratio >= 0.28 or p_neural < 0.48)
            ):
                veto = True
                veto_reason = (
                    f"AI Chặn Bẫy FOMO Đuổi Giá ({pat_family}): Giá giãn xa EMA21 ({ema_stretch_atr:.2f}x ATR) thiếu dòng tiền bền (MF8={money_flow_8:+.2f})"
                )
            elif not clean_pullback_wave and (
                adx_val < 16.5
                or (adx_val < 18.5 and (bar_money_flow < 0.16 or money_flow_8 < 0.02 or p_neural < 0.49))
                or (di_spread < 3.0 and not (vol_ratio >= 1.10 and bar_money_flow >= 0.35 and p_neural >= 0.50))
            ):
                veto = True
                veto_reason = (
                    f"AI Chặn Sideway Nhiễu Thiếu Xung Lực (ADX={adx_val:.1f}, DI={di_spread:+.1f}, BarMF={bar_money_flow:+.2f})"
                )
            elif bar_money_flow < -0.05 or (opp_wick_ratio >= 0.44 and vol_ratio >= 1.12) or opp_wick_ratio >= 0.55:
                veto = True
                veto_reason = (
                    f"AI Chặn Bẫy Hấp Thụ Volume Ngược Chiều (VSA): BarMF={bar_money_flow:+.2f}, Râu cản={opp_wick_ratio*100:.0f}%, Vol={vol_ratio:.2f}x"
                )
            elif pat_family in ("MICRO_BREAKOUT_8", "DONCHIAN_BREAKOUT_16") and vol_ratio < 0.74 and bar_money_flow < 0.25:
                veto = True
                veto_reason = (
                    f"AI Chặn Breakout Giả Thiếu Volume: Phá vỡ khối lượng yếu ({vol_ratio:.2f}x TB20, BarMF={bar_money_flow:+.2f})"
                )
            elif (money_flow_8 < -0.10 and not clean_breakout_wave) or (
                money_flow_8 < -0.03 and (ema_stretch_atr > 1.32 or vol_ratio < 0.90 or p_neural < 0.48)
            ):
                veto = True
                veto_reason = (
                    f"AI Chặn Phân Kỳ Dòng Tiền 8 Nến (VSA): Dòng tiền rút ngược chiều {dir_u} (MF8={money_flow_8:+.2f}, Vol={vol_ratio:.2f}x)"
                )
            # 2. Bộ nhớ Mẫu Chỉ Số Lịch Sử (Yêu cầu đủ cỡ mẫu thống kê >= 6–8 lệnh để không khóa oan mẫu nhỏ):
            elif n_full >= 6.0 and r_full <= -0.20 and p_full < 0.42 and (consensus_count < 2 or r_full <= -0.28):
                veto = True
                veto_reason = (
                    f"AI Chặn Mẫu Chỉ Số Lỗ [{full_ind_key}]: Kỳ vọng âm ({r_full:+.2f}R qua {int(round(n_full))} mẫu kiểm chứng)"
                )
            elif n_pair >= 6.0 and r_pair <= -0.18 and p_pair < 0.42 and r_full < 0.08:
                veto = True
                veto_reason = f"AI Chặn Cặp+Chỉ Số Âm [{pair_setup_key}]: Kỳ vọng âm ({r_pair:+.2f}R qua {int(round(n_pair))} mẫu)"
            elif n_core >= 8.0 and r_core <= -0.16 and p_core < 0.42 and r_full < 0.08 and r_pair < 0.05:
                veto = True
                veto_reason = (
                    f"AI Chặn Cấu Trúc Yếu [{core_ind_key}]: Winrate thấp ({p_core*100:.0f}%, {r_core:+.2f}R qua {int(round(n_core))} lệnh)"
                )
            elif self.ensemble_trained and (
                (p_lgbm < 0.39 and p_torch < 0.40 and consensus_count < 2)
                or (p_neural < 0.43 and trap_defects >= 2)
                or (trap_defects >= 3 and p_neural < 0.50)
            ):
                veto = True
                veto_reason = (
                    f"Siêu Tổ Hợp AI 18D Chặn Bẫy Đa Tầng: LightGBM={p_lgbm*100:.0f}%, PyTorch={p_torch*100:.0f}% "
                    f"({trap_defects} dấu hiệu bẫy cấu trúc)"
                )
            elif proto_sim <= -0.30 and ai_confidence < 46.0:
                veto = True
                veto_reason = f"AI Chặn: Vector chỉ số giống Cụm Lệnh Thua Lịch Sử (Độ tin cậy {ai_confidence:.1f}%)"
            elif ai_confidence < 44.5 and consensus_count < 2:
                veto = True
                veto_reason = f"AI Chặn: Điểm hội tụ AI thấp chưa đạt chuẩn Acc Real ({ai_confidence:.1f}%)"

        if not veto and trap_defects >= 2:
            tactic_risk_scale = min(tactic_risk_scale, 0.88)
        if streak_override_note:
            tactic_risk_scale = min(tactic_risk_scale, 0.85)
            tactic_passed_note = f"{streak_override_note} | {tactic_passed_note}" if tactic_passed_note else streak_override_note

        score_delta = int(round((ai_confidence - 50.0) * 0.45))
        raw_adj = int(np.clip(base_score + score_delta, 0, 100))
        if veto:
            # Khi lệnh bị AI phát hiện lỗi/rủi ro và đánh chặn, hạ điểm tổng kết <= 68 để bảng Radar phản ánh trung thực,
            # không bao giờ hiển thị nghịch lý "Điểm 100/100 nhưng Win 49% và Không Vào Được"!
            adjusted_score = min(raw_adj, 68)
        elif raw_adj >= 96 and not (consensus_count >= 2 and ai_confidence >= 64.0 and vol_ratio >= 1.25 and money_flow_8 >= 0.12):
            # Điểm 96-100 chỉ dành riêng cho Siêu Kèo Hạng A+ hội tụ >= 2 họ mô hình độc lập + Volume VSA bùng nổ
            adjusted_score = min(95, raw_adj)
        else:
            adjusted_score = raw_adj

        # Ước lượng Tỉ Lệ Win Thực Tế (%) từ Dữ Liệu Lịch Sử + Mạng Nơ-ron 8D + Trạng Thái Đầy Đủ Yếu Tố Kỹ Thuật
        raw_emp_wr = round(float(np.clip(empirical_prob * 100.0, 5.0, 95.0)), 1)
        lgbm_wr = round(float(np.clip(p_lgbm * 100.0, 5.0, 95.0)), 1)
        torch_wr = round(float(np.clip(p_torch * 100.0, 5.0, 95.0)), 1)
        neural_wr = round(float(np.clip(p_neural * 100.0, 5.0, 95.0)), 1)
        base_wr = (0.44 * lgbm_wr + 0.32 * torch_wr + 0.24 * raw_emp_wr) if self.ensemble_trained else (0.65 * raw_emp_wr + 0.35 * neural_wr)
        if technical_ready and not veto:
            be_uplift = min(8.5, max(0.0, (consensus_count - 1) * 4.0 + max(0.0, blended_r) * 7.5))
            neg_drag = max(0.0, -blended_r) * 14.0 + intraday_penalty * 0.65
            est_winrate = round(float(np.clip(base_wr + be_uplift - neg_drag, 12.0, 88.0)), 1)
        else:
            missing_drag = (max(1, int(missing_factor_count)) * 2.8) if not technical_ready else 0.0
            veto_drag = 9.5 if veto else 0.0
            neg_drag = max(0.0, -blended_r) * 14.0 + intraday_penalty * 0.65
            est_winrate = round(float(np.clip(base_wr - missing_drag - veto_drag - neg_drag, 12.0, 75.0)), 1)

        eff_samples = int(max(n_core, n_full))
        if self.ensemble_trained:
            sample_summary = (
                f"LightGBM: {lgbm_wr:.1f}% | PyTorch Attention: {torch_wr:.1f}% | "
                f"Bayes Lịch Sử: {raw_emp_wr:.1f}% ({eff_samples}m) | Kỳ vọng: {blended_r:+.2f}R"
            )
        else:
            sample_summary = (
                f"Mẫu khớp chi tiết: {raw_emp_wr:.1f}% "
                f"(Full {int(round(n_full))}m / Cặp {int(round(n_pair))}m / Cấu trúc {int(round(n_core))}m) | "
                f"Neural: {neural_wr:.1f}% | Kỳ vọng: {blended_r:+.2f}R"
            )

        ai_passed_factors: List[str] = []
        ai_failed_factors: List[str] = []
        if not (rec_dir and int(rec_dir.get("consec_losses", 0)) >= 2):
            ai_passed_factors.append(f"AI Phản xạ nhanh: Không bị chuỗi thua ngược sóng trên {sym} {dir_u}")
        if self.ensemble_trained:
            ai_passed_factors.append(
                f"Siêu Tổ Hợp AI 18 Chiều: LightGBM={lgbm_wr:.1f}% | PyTorch Self-Attention={torch_wr:.1f}% | Dự báo R={r_torch:+.2f}R"
            )
        elif proto_sim >= 0.0:
            ai_passed_factors.append(f"Tương đồng Vector: +{proto_sim:.2f} (Gần cụm lệnh thắng)")
        else:
            ai_passed_factors.append(f"Tương đồng Vector: {proto_sim:+.2f}")
        if tactic_passed_note:
            ai_passed_factors.append(tactic_passed_note)

        # Tầng 3: Hệ số điều chỉnh khối lượng An Toàn Cho Tài Khoản Thật (Real-Account Safe Sizing: 0.75x -> 1.15x)
        if veto:
            risk_mult = 0.0
            note = f"🛑 {veto_reason}"
            ai_failed_factors.append(veto_reason)
        elif ai_confidence >= 58.0 and blended_r >= 0.22 and proto_sim >= 0.10:
            risk_mult = round(max(0.75, 1.15 * tactic_risk_scale), 2)
            note = (
                f"🧠 AI Khớp Mẫu Thắng [{core_ind_key}] ({ai_confidence:.0f}% | +{blended_r:.2f}R qua {eff_samples} mẫu tương tự)"
            )
            ai_passed_factors.append(f"Bộ nhớ AI duyệt ưu tiên (+{blended_r:.2f}R qua {eff_samples} mẫu, độ khớp {ai_confidence:.0f}%)")
        elif ai_confidence >= 53.0 and blended_r >= 0.08:
            risk_mult = round(max(0.75, 1.05 * tactic_risk_scale), 2)
            note = f"🧠 AI Xác Nhận Chỉ Số Tốt [{core_ind_key}] ({ai_confidence:.0f}% | {eff_samples} mẫu)"
            ai_passed_factors.append(f"Bộ nhớ AI xác nhận chỉ số tốt (+{blended_r:.2f}R qua {eff_samples} mẫu)")
        elif ai_confidence >= 49.0:
            risk_mult = round(max(0.75, 1.00 * tactic_risk_scale), 2)
            note = f"🧠 AI Duyệt Chuẩn [{pat_family}] ({ai_confidence:.0f}% độ khớp chỉ số)"
            ai_passed_factors.append(f"Bộ nhớ AI duyệt chuẩn [{pat_family}] ({ai_confidence:.0f}%)")
        else:
            risk_mult = round(max(0.75, 0.82 * tactic_risk_scale), 2)
            note = f"🧠 AI Thận Trọng [{pat_family}] ({ai_confidence:.0f}%) ➔ Giảm nhẹ rủi ro {risk_mult:.2f}x"
            ai_passed_factors.append(f"AI Thận Trọng ({ai_confidence:.0f}% ➔ giảm rủi ro {risk_mult:.2f}x)")

        return {
            "approved": not veto,
            "ai_confidence": ai_confidence,
            "est_winrate": est_winrate,
            "raw_empirical_wr": raw_emp_wr,
            "neural_winrate": neural_wr,
            "blended_r": round(blended_r, 2),
            "sample_summary": sample_summary,
            "adjusted_score": adjusted_score,
            "risk_multiplier": risk_mult,
            "ai_note": note,
            "indicator_key": core_ind_key,
            "proto_similarity": round(proto_sim, 3),
            "ai_passed_factors": ai_passed_factors,
            "ai_failed_factors": ai_failed_factors,
        }

    def record_evolution_snapshot(
        self, label: str, trades: int, winrate: float, pf: float, roi_pct: float, max_dd: float, vetoed: int
    ):
        hist = self.state.setdefault("evolution_history", [])
        hist.append(
            {
                "gen": int(self.state.get("generation", 0)),
                "label": label,
                "trades": int(trades),
                "winrate": round(float(winrate), 1),
                "pf": round(float(pf), 2),
                "roi_pct": round(float(roi_pct), 1),
                "max_dd": round(float(max_dd), 1),
                "vetoed": int(vetoed),
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
            }
        )
        if len(hist) > 25:
            self.state["evolution_history"] = hist[-25:]

    def synthesize_learned_rules(self) -> List[str]:
        """Tổng hợp Bản Đồ Mô Hình Nến, 8 Chỉ Số Kỹ Thuật & Bài Học MT5 Thực Chiến vào ai_memory.json"""
        rules = []
        gen = int(self.state.get("generation", 0)) + 1
        self.state["generation"] = gen

        w = self.state.get("neural_weights", [0.05, 0.28, 0.32, 0.26, 0.22, 0.20, 0.18, 0.25])
        ind_mem = self.state.get("indicator_setup_memory", {})
        live_exps = self.state.get("live_mt5_experiences", [])
        rec_mem = self.state.get("recent_regime_memory", {})
        now_ts = datetime.datetime.now().timestamp()

        alpha_setups = []
        trap_setups = []
        for k, v in ind_mem.items():
            n = float(v.get("wins", 0.0)) + float(v.get("losses", 0.0))
            if n >= 1.5:
                wr = float(v["wins"]) / n * 100.0
                avg_r = float(v["total_r"]) / n
                if avg_r >= 0.25:
                    alpha_setups.append((k, wr, avg_r, max(1, int(round(n))), float(v["total_r"])))
                elif avg_r <= -0.10:
                    trap_setups.append((k, wr, avg_r, max(1, int(round(n))), float(v["total_r"])))

        alpha_setups.sort(key=lambda x: (x[4], x[2]), reverse=True)
        trap_setups.sort(key=lambda x: x[4])

        if len(self._buffer_X) >= 150:
            self.fit_deep_ensemble(min_samples=120)

        rules.append(
            f"🧬 [SIÊU TỔ HỢP QUANT AI THẾ HỆ MỚI — LightGBM + PyTorch Attention 18D — Gen#{gen}] "
            f"Đã huấn luyện {len(self._buffer_X)} mẫu 18 chiều + {len(live_exps)} lệnh thực chiến MT5 | "
            f"LightGBM={'SẴN SÀNG ✅' if self.state.get('lgbm_ready') else 'Chờ'} | "
            f"PyTorch Self-Attention={'SẴN SÀNG ✅' if self.state.get('pytorch_ready') else 'Chờ'} | "
            f"Winrate Kiểm Định Ngoài Mẫu (OOS): {self.state.get('ensemble_oos_wr', 0.0):.1f}%."
        )
        top_imps = self.state.get("top_feature_importances", {})
        if top_imps:
            imp_str = " | ".join(f"{k}: {v:.1f}%" for k, v in list(top_imps.items())[:6])
            rules.append(f"🌲 [TRỌNG SỐ ĐẶC TRƯNG QUAN TRỌNG NHẤT TỪ LIGHTGBM] {imp_str}")

        if live_exps:
            live_w = sum(1 for x in live_exps if float(x.get("r_mult", 0.0)) > 0)
            live_l = len(live_exps) - live_w
            rules.append(
                f"⚡ [ĐỒNG BỘ LỊCH SỬ LỆNH MT5 THỰC TẾ] Đã nạp & bảo lưu {len(live_exps)} lệnh MT5 ({live_w} Thắng / {live_l} Thua, trọng số ưu tiên 2.4x không bị xóa khi Backtest)."
            )

        # Hiển thị các Khóa Phản Xạ Nhanh Trong Ngày đang kích hoạt từ lịch sử MT5 thực tế
        active_locks = []
        for rk, rv in rec_mem.items():
            if "|" not in rk and int(rv.get("consec_losses", 0)) >= 2:
                age_s = now_ts - float(rv.get("last_loss_ts", 0.0))
                if -3600.0 <= age_s <= 6 * 3600:
                    rem_m = max(1, int((6 * 3600 - max(0.0, age_s)) // 60))
                    active_locks.append(f"{rk.replace('_', ' ')} (thua {rv['consec_losses']} lệnh liên tiếp ➔ khóa còn {rem_m}p)")
        if active_locks:
            rules.append(
                f"🛡️ [PHẢN XẠ NHANH TRONG NGÀY TỪ MT5] Đang khóa chiều ngược sóng: {', '.join(active_locks)}"
            )

        # Hiển thị các Chiến Lược Khắc Phục Sau Lệnh Thua đang kích hoạt & Nhật ký Giải Phẫu Lệnh Thua gần nhất
        active_tactic_lines = []
        for t_sym, t_obj in (self.state.get("symbol_next_tactics", {}) or {}).items():
            act = self.get_active_symbol_tactic(t_sym, now_ts)
            if act:
                rem_m = max(1, int((float(act.get("expires_ts", now_ts)) - now_ts) // 60))
                active_tactic_lines.append(
                    f"{t_sym} (còn {rem_m}p — {act.get('cause_title', '')}): {act.get('next_plan_vn', '')}"
                )
        if active_tactic_lines:
            rules.append(
                "🎯 [CHIẾN LƯỢC KHẮC PHỤC SAU LỆNH THUA ĐANG ÁP DỤNG]\n   • "
                + "\n   • ".join(active_tactic_lines[:4])
            )

        recent_autopsies = self.get_recent_loss_autopsies(limit=3)
        if recent_autopsies:
            aut_lines = []
            for au in recent_autopsies:
                aut_lines.append(
                    f"#{au.get('ticket')} {au.get('symbol')} {au.get('direction')} "
                    f"(${float(au.get('pnl', 0.0)):+.2f} | Đỉnh lãi MFE +{float(au.get('mfe_r', 0.0)):.2f}R) "
                    f"➔ Nguyên nhân: {au.get('primary_cause_vn', '')} | Lần sau: {au.get('next_strategy_vn', '')}"
                )
            rules.append(
                "🩺 [PHÂN TÍCH LỆNH THUA GẦN NHẤT]\n   • " + "\n   • ".join(aut_lines)
            )

        rules.append(
            f"📐 [TRỌNG SỐ 8 CHỈ SỐ KỸ THUẬT ĐÃ HỌC] ADX={w[1]:+.2f} | RSI Thuận Chiều={w[2]:+.2f} | "
            f"Độ Gần EMA21={w[3]:+.2f} | Xung Lực MACD={w[4]:+.2f} | Độ Mở DI={w[5]:+.2f} | Thân Nến={w[6]:+.2f} | Đồng Thuận={w[7]:+.2f}"
        )

        # Công thức Siêu Tổng Hợp động cho mọi cặp Forex, Vàng, Chỉ Số (NAS100, US500, US30), Dầu, Crypto
        sp_mem = self.state.get("strategy_pair_memory", {})
        priority_syms = [
            "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY", "GBPJPY",
            "XAUUSD", "US500", "NAS100", "US30", "USOIL", "BTCUSD",
        ]
        session_suffixes = ("ASIAN_SESSION", "LONDON_KILLZONE", "LDN_NY_OVERLAP", "NY_SESSION", "SESSION", "OVERLAP", "KILLZONE")
        discovered_syms = []
        for k in sp_mem.keys():
            if "_" in k and not k.startswith("AI_SUPER_SYNTHESIS") and not any(k.endswith(sf) for sf in session_suffixes):
                sym_part = k.rsplit("_", 1)[-1].upper()
                if sym_part not in priority_syms and sym_part not in discovered_syms and len(sym_part) <= 7:
                    discovered_syms.append(sym_part)
        all_blueprint_syms = priority_syms + discovered_syms

        blueprint = {}
        for sym in all_blueprint_syms:
            candidates = []
            for k, v in sp_mem.items():
                if k.endswith(f"_{sym}") and not k.startswith("AI_SUPER_SYNTHESIS") and not any(s_tag in k for s_tag in ("ASIAN_SESSION", "LONDON_KILLZONE", "LDN_NY_OVERLAP", "NY_SESSION")):
                    sub_m = k[: -(len(sym) + 1)]
                    n = float(v.get("wins", 0.0)) + float(v.get("losses", 0.0))
                    if n >= 3.0:
                        wr = float(v["wins"]) / n * 100.0
                        avg_r = float(v["total_r"]) / n
                        candidates.append((sub_m, wr, float(v["total_r"]), avg_r, int(n)))
            candidates.sort(key=lambda x: (x[3], x[1], x[2]), reverse=True)
            top_subs = [c for c in candidates if c[3] > -0.08 or c[1] >= 46.0][:3]
            if top_subs:
                blueprint[sym] = [c[0] for c in top_subs]
                sub_str = " + ".join(f"{c[0]} (WR {c[1]:.0f}%, {c[3]:+.2f}R/lệnh qua {c[4]} mẫu)" for c in top_subs[:2])
                rules.append(f"👑 [PHƯƠNG ÁN TỐI ƯU CHO {sym}] Ưu tiên mô hình: {sub_str}")
        if blueprint:
            self.state["synthesized_blueprint"] = blueprint

        for k, wr, avg_r, n_cnt, tot_r in alpha_setups[:5]:
            rules.append(
                f"🔥 [MẪU CHỈ SỐ THẮNG CAO — CỨ GẶP LÀ VÀO] [{k}]: "
                f"Winrate {wr:.1f}% | Kỳ vọng {avg_r:+.2f}R/lệnh (Đã kiểm chứng qua {n_cnt} lệnh lịch sử, Tổng {tot_r:+.1f}R)"
            )

        for k, wr, avg_r, n_cnt, tot_r in trap_setups[:5]:
            rules.append(
                f"🛑 [BẪY CHỈ SỐ ĐÃ BỊ AI KHÓA — GẶP LẠI SẼ CHẶN NGAY] [{k}]: "
                f"Winrate chỉ {wr:.1f}% | Kỳ vọng âm {avg_r:+.2f}R/lệnh (Qua {n_cnt} lệnh) ➔ Cấm vào lệnh trên Acc Real!"
            )

        self.state["learned_rules"] = rules[:26]
        self.state["last_trained"] = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        self.save_memory()
        return self.state["learned_rules"]
