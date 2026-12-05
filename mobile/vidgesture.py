"""视频全屏手势亮度控制。

对应六类线上问题与修复：

1. ``vgs_step_normalize``  步长按方向归一
   旧实现按竖屏屏幕高度算像素步长，横屏高度变小，手指滑到底亮度只动一格。
   现在沿手势主轴、按当前方向的真实轴长归一，整段滑动永远映射完整亮度区间。

2. ``vgs_axis_lock``  手势按主轴锁定
   纵向调亮度时横向误触会让进度条跳几十秒。现在超过 slop 即锁定主轴，
   锁轴后正交轴位移一律丢弃，纵向手势不可能再产生 seek。

3. ``vgs_session_restore``  亮度按会话恢复
   进入全屏时捕获系统原值，调节只作为会话内的临时覆盖，不写系统持久亮度，
   回桌面不会还是暗的。

4. ``vgs_merge_throttle``  调节按合并节流
   快速来回滑动会打出大量系统写入，造成亮度条与画面不同步、画面闪烁。
   节流窗内多次调节合并（首帧立即响应、末帧 trailing 合并），一个窗口只写一次。

5. ``vgs_system_readback``  状态按系统回读
   切后台被系统/其他应用改掉亮度后，回前台以系统真实值为准校正 UI 亮度条。

6. ``vgs_exit_revert``  退出按原值还原
   退出全屏把当前亮度精确还原成进入全屏时捕获的原值，且幂等。

其余 ``load/build/render/validate/metrics/audit/fallback/determinism/replay``
为装配与质量保障入口，全部为纯 Python、无第三方依赖，事件时间戳由调用方提供，
回放结果可复现。
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

AXIS_VERTICAL = "vertical"
AXIS_HORIZONTAL = "horizontal"
AXIS_PENDING = None

DEFAULT_LEVELS = 100              # 亮度 0..100 档
DEFAULT_SLOP_PX = 10              # 主轴判定 slop（像素）
DEFAULT_THROTTLE_MS = 50          # 合并节流窗口（毫秒）
DEFAULT_SEEK_PX_PER_SECOND = 20.0  # 横向手势像素 -> 秒
BRIGHTNESS_MIN = 0.0
BRIGHTNESS_MAX = 1.0
EPS = 1e-9

DEFAULT_CONFIG: Dict[str, Any] = {
    "screen": {"width": 1920, "height": 1080, "orientation": "landscape"},
    "levels": DEFAULT_LEVELS,
    "slop_px": DEFAULT_SLOP_PX,
    "throttle_ms": DEFAULT_THROTTLE_MS,
    "seek_px_per_second": DEFAULT_SEEK_PX_PER_SECOND,
    "brightness_min": BRIGHTNESS_MIN,
    "brightness_max": BRIGHTNESS_MAX,
    "axis_lock": True,
    "session_restore": True,
    "readback_on_resume": True,
}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def clamp(value: float, low: float = BRIGHTNESS_MIN, high: float = BRIGHTNESS_MAX) -> float:
    """把亮度约束在 [low, high]，非数值输入退回边界值而不是抛异常。"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return low
    if math.isnan(value):
        return low
    return max(low, min(high, value))


def _field(obj: Any, key: str, default: Any = None) -> Any:
    """同时支持 dict 与对象属性的取值。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _is_scalar(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _digest(payload: Any) -> str:
    """对任意可 JSON 化的结果算稳定摘要，供确定性校验/审计指纹使用。"""
    raw = json.dumps(payload, sort_keys=True, default=float, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 系统亮度适配器：区分“持久亮度”和“会话期当前亮度”
# ---------------------------------------------------------------------------

class SystemBrightness:
    """平台亮度服务的内存替身。

    ``persistent`` 表示系统设置里的持久亮度（回桌面看到的值），
    ``current`` 表示屏幕当前生效亮度。全屏会话期间的调节只改 ``current``，
    退出时由 ``revert`` 把 ``current`` 还原为进入时的原值，``persistent``
    全程不动，以此修复“退出全屏系统亮度被永久改掉”。
    """

    def __init__(
        self,
        brightness: float = 0.5,
        *,
        writable: bool = True,
        persistent: Optional[float] = None,
    ) -> None:
        self._current = clamp(brightness)
        self._persistent = clamp(self._current if persistent is None else persistent)
        self.writable = writable
        self.writes = 0
        self.denied = 0

    def get(self) -> float:
        return self._current

    @property
    def persistent(self) -> float:
        return self._persistent

    def set(self, value: float) -> bool:
        """会话期临时写入：只改当前亮度，不碰持久亮度。"""
        if not self.writable:
            self.denied += 1
            raise PermissionError("system brightness is not writable")
        self._current = clamp(value)
        self.writes += 1
        return True

    def revert(self, value: float) -> bool:
        """退出会话时还原原值，同样不碰持久亮度。"""
        self._current = clamp(value)
        self.writes += 1
        return True

    def external_set(self, value: float) -> None:
        """模拟切后台期间系统/其他应用改了亮度（不经本应用权限）。"""
        self._current = clamp(value)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "current": self._current,
            "persistent": self._persistent,
            "writable": self.writable,
            "writes": self.writes,
        }


def _as_system(obj: Any = None) -> SystemBrightness:
    """把 None/标量/dict/适配器统一成 SystemBrightness。"""
    if isinstance(obj, SystemBrightness):
        return obj
    if obj is None:
        return SystemBrightness(0.5)
    if _is_scalar(obj):
        return SystemBrightness(float(obj))
    if isinstance(obj, dict):
        return SystemBrightness(
            _field(obj, "brightness", _field(obj, "current", _field(obj, "value", 0.5))),
            writable=bool(_field(obj, "writable", True)),
            persistent=_field(obj, "persistent", None),
        )
    # 鸭子类型：自带 get/set 的外部适配器包一层
    getter = getattr(obj, "get", None)
    if callable(getter):
        wrapped = SystemBrightness(float(getter()), writable=bool(getattr(obj, "writable", True)))
        original_set = getattr(obj, "set", None)
        if callable(original_set):
            def _set(value: float) -> bool:
                original_set(clamp(value))
                wrapped.writes += 1
                return True
            wrapped.set = _set  # type: ignore[method-assign]
        return wrapped
    return SystemBrightness(0.5)


def _as_screen(obj: Any = None) -> Dict[str, Any]:
    """归一化屏幕描述：显式 width/height 优先，orientation 仅作标签。"""
    if obj is None:
        screen = dict(DEFAULT_CONFIG["screen"])
    elif _is_scalar(obj):
        side = int(obj)
        screen = {"width": side, "height": side, "orientation": "square"}
    elif isinstance(obj, dict):
        width = int(_field(obj, "width", DEFAULT_CONFIG["screen"]["width"]))
        height = int(_field(obj, "height", DEFAULT_CONFIG["screen"]["height"]))
        orientation = _field(obj, "orientation")
        if orientation is None:
            orientation = "landscape" if width >= height else "portrait"
        screen = {"width": width, "height": height, "orientation": orientation}
    else:
        screen = dict(DEFAULT_CONFIG["screen"])
    return screen


# ===========================================================================
# 修复 1：步长按方向归一
# ===========================================================================

def vgs_step_normalize(
    screen: Any = None,
    *,
    axis: Optional[str] = AXIS_VERTICAL,
    orientation: Optional[str] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    levels: int = DEFAULT_LEVELS,
    value_min: float = BRIGHTNESS_MIN,
    value_max: float = BRIGHTNESS_MAX,
) -> Dict[str, Any]:
    """沿手势主轴做步长归一。

    旧逻辑用固定的竖屏高度做分母，横屏纵向滑动距离短，累计 dy 跨不过一个
    档位阈值，于是“滑到底只动一格”。这里改成：

      step_per_px   = 亮度区间 / 当前方向上的主轴长度
      level_step_px = 主轴长度 / 档位数

    保证无论横屏竖屏，沿主轴滑满整段都恰好覆盖完整亮度区间。

    接受三种入参：
      - 标量：直接当作主轴像素长度；
      - dict：``{"width", "height", "orientation"}`` 屏幕描述；
      - 关键字 width/height。
    """
    if _is_scalar(screen):
        axis_length = max(1, int(screen))
        screen_info = _as_screen(axis_length)
    else:
        screen_info = _as_screen(screen)
        if width is not None:
            screen_info["width"] = int(width)
        if height is not None:
            screen_info["height"] = int(height)
        if orientation is not None:
            screen_info["orientation"] = orientation

    if axis == AXIS_HORIZONTAL:
        axis_length = max(1, screen_info["width"])
    else:
        axis = AXIS_VERTICAL
        axis_length = max(1, screen_info["height"])

    levels = max(1, int(levels))
    span = float(value_max) - float(value_min)
    step_per_px = span / axis_length
    level_step_px = axis_length / levels

    return {
        "axis": axis,
        "axis_length": axis_length,
        "orientation": screen_info["orientation"],
        "levels": levels,
        "span": span,
        "step_per_px": step_per_px,
        "level_step_px": level_step_px,
        # 不变量：整段主轴行程映射到的亮度差恒等于 span，与方向无关
        "full_travel_delta": step_per_px * axis_length,
        "screen": screen_info,
    }


# ===========================================================================
# 修复 2：手势按主轴锁定
# ===========================================================================

def _fresh_axis_state() -> Dict[str, Any]:
    return {"locked_axis": AXIS_PENDING, "acc_x": 0.0, "acc_y": 0.0}


def vgs_axis_lock(
    event: Any = None,
    dy: Optional[float] = None,
    *,
    dx: Optional[float] = None,
    state: Optional[Dict[str, Any]] = None,
    slop: float = DEFAULT_SLOP_PX,
) -> Dict[str, Any]:
    """主轴锁定判定（纯函数，返回新 state，不改入参）。

    规则：
      - 未锁定时累计两个方向的位移，谁先超过 slop 就锁谁，slop 内返回 pending；
      - 锁定后只放行主轴分量，正交轴分量直接清零（``consumed_dx/dy``），
        纵向亮度手势中的横向抖动因此不可能触发进度条 seek；
      - 单标量入参按纵向 dy 处理（亮度手势是主场景）。
    """
    # 入参归一
    if isinstance(event, dict):
        dx = _field(event, "dx", 0.0) if dx is None else dx
        dy = _field(event, "dy", 0.0) if dy is None else dy
    elif _is_scalar(event):
        dy = float(event)
        dx = 0.0 if dx is None else dx
    if dx is None:
        dx = 0.0
    if dy is None:
        dy = 0.0
    dx, dy = float(dx), float(dy)

    old = dict(state) if isinstance(state, dict) else _fresh_axis_state()
    new_state = _fresh_axis_state()
    new_state["acc_x"] = old.get("acc_x", 0.0) + abs(dx)
    new_state["acc_y"] = old.get("acc_y", 0.0) + abs(dy)
    new_state["locked_axis"] = old.get("locked_axis", AXIS_PENDING)

    locked = new_state["locked_axis"]
    if locked is None:
        if new_state["acc_y"] >= slop and new_state["acc_y"] >= new_state["acc_x"]:
            locked = AXIS_VERTICAL
        elif new_state["acc_x"] >= slop and new_state["acc_x"] > new_state["acc_y"]:
            locked = AXIS_HORIZONTAL
        new_state["locked_axis"] = locked

    if locked is None:
        return {
            "axis": AXIS_PENDING,
            "locked": False,
            "accepted": False,
            "reason": "slop",
            "consumed_dx": 0.0,
            "consumed_dy": 0.0,
            "state": new_state,
        }

    if locked == AXIS_VERTICAL:
        consumed_dx, consumed_dy = 0.0, dy
        suppressed = abs(dx) > EPS
    else:
        consumed_dx, consumed_dy = dx, 0.0
        suppressed = abs(dy) > EPS

    return {
        "axis": locked,
        "locked": True,
        "accepted": True,
        "reason": "cross_axis_suppressed" if suppressed else "locked",
        "consumed_dx": consumed_dx,
        "consumed_dy": consumed_dy,
        "state": new_state,
    }


# ===========================================================================
# 修复 3：亮度按会话恢复
# ===========================================================================

def _enter_session(system: SystemBrightness, now: float = 0.0,
                   session_id: str = "session-1") -> Dict[str, Any]:
    original = system.get()
    return {
        "id": session_id,
        "active": True,
        "original": original,          # 进入全屏时的系统原值
        "persistent": system.persistent,  # 持久亮度，会话期间不得改变
        "value": original,             # 会话内当前目标亮度
        "restored": False,
        "entered_at": float(now),
    }


def vgs_session_restore(
    action: Any = None,
    *,
    system: Any = None,
    session: Optional[Dict[str, Any]] = None,
    now: float = 0.0,
) -> Dict[str, Any]:
    """会话生命周期管理。

    ``enter``：捕获系统当前亮度作为会话原值，之后所有调节都是会话内临时值；
    ``status``：查看会话状态；
    ``exit``：标记会话应还原（真正写系统由 :func:`vgs_exit_revert` 执行）。

    单标量入参视为“以该亮度为原值”建立会话，保证契约调用不崩。
    """
    if _is_scalar(action) and system is None and session is None:
        return _enter_session(SystemBrightness(float(action)), now)

    action = (action or "enter") if isinstance(action, str) else "enter"
    sys = _as_system(system)

    if action in ("enter", "begin", "start"):
        return _enter_session(sys, now)

    if action in ("status", "inspect"):
        if isinstance(session, dict):
            return dict(session)
        return {"active": False, "original": sys.get(), "value": sys.get(), "restored": True}

    if action in ("exit", "end"):
        if not isinstance(session, dict):
            return {"active": False, "restored": True, "noop": True}
        ended = dict(session)
        ended["active"] = False
        ended["restored"] = True
        ended["value"] = ended.get("original", sys.get())
        return ended

    raise ValueError(f"unknown session action: {action!r}")


# ===========================================================================
# 修复 4：调节按合并节流
# ===========================================================================

class _Throttle:
    """有状态节流器：leading 立即响应 + trailing 合并末值。"""

    def __init__(self, interval_ms: float) -> None:
        self.interval_ms = max(0.0, float(interval_ms))
        self._anchor: Optional[float] = None
        self._pending: Optional[Dict[str, Any]] = None

    def offer(self, event: Dict[str, Any], t: float) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if self._anchor is None:
            self._anchor = t
            out.append(dict(event, merged=1))
            return out

        window_end = self._anchor + self.interval_ms
        if t >= window_end:
            if self._pending is not None:
                trailing = dict(self._pending)
                trailing["t"] = window_end
                out.append(trailing)
                self._pending = None
            self._anchor = t
            out.append(dict(event, merged=1))
        else:
            # 同一窗口内：合并为最新目标值，merged 计数累加
            if self._pending is None:
                self._pending = dict(event, merged=1)
            else:
                self._pending = dict(event, merged=self._pending["merged"] + 1)
        return out

    def flush(self) -> Optional[Dict[str, Any]]:
        if self._pending is None:
            self._anchor = None
            return None
        trailing = dict(self._pending)
        trailing["t"] = (self._anchor or 0.0) + self.interval_ms
        self._pending = None
        self._anchor = None
        return trailing


def _normalize_event(raw: Any, fallback_t: float) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return {
            "t": float(_field(raw, "t", _field(raw, "ts", _field(raw, "time_ms", fallback_t)))),
            "value": clamp(_field(raw, "value", _field(raw, "brightness", 0.5))),
        }
    return {"t": fallback_t, "value": clamp(raw)}


def vgs_merge_throttle(
    events: Any = None,
    *,
    interval_ms: float = DEFAULT_THROTTLE_MS,
) -> Dict[str, Any]:
    """把一序列调节事件按节流窗口合并。

    每个窗口：首个事件 leading 立即下发，窗口内其余事件合并、在窗口结束时
    只 trailing 下发最后一个目标值（``merged`` 记录被合并的条数）。
    快速亮-暗-亮来回滑动因此只会产生少量单调的系统写入，画面不再闪烁，
    亮度条与实际画面也不会失步；最后一个事件的目标值保证一定被应用。

    标量入参表示节流窗口毫秒数、空事件流；纯标量事件视为同一时刻的突发。
    """
    if _is_scalar(events):
        interval_ms = float(events)
        events = None
    interval_ms = max(0.0, float(interval_ms))

    raw_events: Iterable[Any] = events or []
    normalized = [_normalize_event(raw, 0.0) for raw in raw_events]
    normalized.sort(key=lambda e: e["t"])

    throttle = _Throttle(interval_ms)
    flushed: List[Dict[str, Any]] = []
    windows = 0
    for event in normalized:
        emitted = throttle.offer(event, event["t"])
        if emitted:
            windows += 1
            flushed.extend(emitted)
    trailing = throttle.flush()
    if trailing is not None:
        flushed.append(trailing)

    dropped = len(normalized) - len(flushed)
    return {
        "flushed": flushed,
        "dropped": max(0, dropped),
        "windows": windows,
        "interval_ms": interval_ms,
        "input_count": len(normalized),
        "applied_final": flushed[-1]["value"] if flushed else None,
    }


# ===========================================================================
# 修复 5：状态按系统回读
# ===========================================================================

def vgs_system_readback(
    system: Any = None,
    *,
    ui: Any = None,
    state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """回前台时以系统真实亮度为准校正 UI。

    亮度条显示 80% 但画面只有一半亮，说明 UI 缓存值和系统值发生了漂移。
    系统是唯一事实源：读回实际值，计算 drift，并把 UI 校正到系统值。
    接受 dict/适配器/标量（标量即系统亮度值）。
    """
    if _is_scalar(system):
        sys = _as_system(system)
    else:
        sys = _as_system(system)
    actual = sys.get()

    previous: Optional[float] = None
    for candidate in (ui, state):
        if candidate is None:
            continue
        if _is_scalar(candidate):
            previous = float(candidate)
            break
        if isinstance(candidate, dict):
            if "percent" in candidate and candidate["percent"] is not None:
                previous = float(candidate["percent"]) / 100.0
                break
            previous = float(
                _field(candidate, "brightness", _field(candidate, "value", _field(candidate, "ui", actual)))
            )
            break
    if previous is None:
        previous = actual

    drift = previous - actual
    synced = abs(drift) <= EPS
    return {
        "system": actual,
        "ui": actual,
        "previous_ui": previous,
        "percent": int(round(actual * 100)),
        "drift": 0.0 if synced else drift,
        "synced": synced,
        "corrected": not synced,
    }


# ===========================================================================
# 修复 6：退出按原值还原
# ===========================================================================

def vgs_exit_revert(
    session: Any = None,
    *,
    system: Any = None,
) -> Dict[str, Any]:
    """退出全屏：把当前亮度还原为进入时捕获的原值。

    要求会话里带有 ``original``；还原后会话标记 inactive/restored，且
    ``persistent`` 必须与进入时一致（本模块的临时写入从不改持久亮度）。
    重复调用是幂等 no-op。标量入参表示原值，用内存系统演示一次还原。
    """
    if _is_scalar(session):
        original = clamp(float(session))
        sys = _as_system(system)
        sess = _enter_session(SystemBrightness(original), 0.0)
        return vgs_exit_revert(sess, system=sys)

    if not isinstance(session, dict):
        sys = _as_system(system)
        return {
            "restored": True,
            "noop": True,
            "original": sys.get(),
            "system_value": sys.get(),
            "persistent_unchanged": True,
        }

    if not session.get("active", False):
        return {
            "restored": bool(session.get("restored", True)),
            "noop": True,
            "original": session.get("original"),
            "system_value": _as_system(system).get() if system is not None else session.get("original"),
            "persistent_unchanged": True,
        }

    sys = _as_system(system)
    original = clamp(float(session.get("original", sys.get())))
    sys.revert(original)

    ended = dict(session)
    ended["active"] = False
    ended["restored"] = True
    ended["value"] = original

    persistent_unchanged = sys.persistent == ended.get("persistent", sys.persistent)
    return {
        "restored": True,
        "noop": False,
        "original": original,
        "system_value": sys.get(),
        "persistent_unchanged": persistent_unchanged,
        "session": ended,
    }


# ===========================================================================
# 基础设施：配置加载 / 控制器装配
# ===========================================================================

def load_vidgesture(source: Any = None) -> Dict[str, Any]:
    """加载并归一化配置。

    支持 dict、JSON 字符串、文件路径；None 或标量返回默认配置。
    未知字段忽略，数值字段做安全裁剪，保证下游拿到的结构完整。
    """
    config = json.loads(json.dumps(DEFAULT_CONFIG))  # 深拷贝
    config["screen"] = dict(DEFAULT_CONFIG["screen"])

    if source is None or _is_scalar(source):
        return config
    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            data = json.loads(str(source))
    elif isinstance(source, dict):
        data = source
    else:
        return config

    if not isinstance(data, dict):
        return config

    for key in ("levels",):
        if key in data:
            config[key] = max(1, int(data[key]))
    for key in ("slop_px", "throttle_ms", "seek_px_per_second", "brightness_min", "brightness_max"):
        if key in data and _is_scalar(data[key]):
            config[key] = max(0.0, float(data[key]))
    for key in ("axis_lock", "session_restore", "readback_on_resume"):
        if key in data:
            config[key] = bool(data[key])
    if isinstance(data.get("screen"), dict):
        config["screen"] = _as_screen(data["screen"])
    if config["brightness_max"] <= config["brightness_min"]:
        config["brightness_min"], config["brightness_max"] = BRIGHTNESS_MIN, BRIGHTNESS_MAX
    return config


class VidgestureController:
    """把六个修复串起来的有状态控制器，时间戳全部由事件驱动（可回放）。"""

    def __init__(
        self,
        config: Any = None,
        *,
        system: Any = None,
        screen: Any = None,
    ) -> None:
        self.config = load_vidgesture(config)
        self.system = _as_system(system)
        self.screen = _as_screen(screen or self.config["screen"])
        self.throttle = _Throttle(self.config["throttle_ms"])
        self.session: Optional[Dict[str, Any]] = None
        self.axis_state: Optional[Dict[str, Any]] = None
        self.ui: Dict[str, Any] = {
            "visible": False,
            "axis": AXIS_PENDING,
            "brightness": self.system.get(),
            "percent": int(round(self.system.get() * 100)),
            "seek_seconds": 0.0,
        }
        self.applied: List[float] = []
        self.targets: List[float] = []
        self.seeks: List[Dict[str, Any]] = []
        self.audit_log: List[Dict[str, Any]] = []
        self.fallback_info: Optional[Dict[str, Any]] = None
        self._seq = 0
        self._in_background = False
        self._max_drift = 0.0

    # -- 审计 ---------------------------------------------------------------

    def _audit(self, t: float, action: str, **fields: Any) -> Dict[str, Any]:
        entry = {"seq": self._seq, "t": float(t), "action": action}
        entry.update(fields)
        self._seq += 1
        self.audit_log.append(entry)
        return entry

    # -- 生命周期 -----------------------------------------------------------

    def enter_fullscreen(self, t: float = 0.0) -> Dict[str, Any]:
        self.session = vgs_session_restore("enter", system=self.system, now=t)
        # 用控制器自身的单调序号覆盖会话 ID，保证同事件重放结果一致
        self.session["id"] = f"session-{self._seq + 1}"
        self.ui["visible"] = True
        self.ui["brightness"] = self.session["original"]
        self.ui["percent"] = int(round(self.session["original"] * 100))
        self._audit(t, "enter_fullscreen", original=self.session["original"])
        return self.session

    def exit_fullscreen(self, t: float = 0.0) -> Dict[str, Any]:
        if self.session is None:
            self.enter_fullscreen(t)
        # 先把节流窗里 trailing 的目标刷下去，再整体还原原值
        trailing = self.throttle.flush()
        if trailing is not None and self.fallback_info is None:
            self._apply(trailing, t)
        result = vgs_exit_revert(self.session, system=self.system)
        self.session = result.get("session", self.session)
        self.ui["visible"] = False
        self.ui["axis"] = AXIS_PENDING
        self.ui["brightness"] = result["original"]
        self.ui["percent"] = int(round(float(result["original"]) * 100))
        self.axis_state = None
        self._audit(t, "exit_fullscreen", restored=result["original"],
                    persistent_unchanged=result["persistent_unchanged"])
        return result

    def resume(self, t: float = 0.0) -> Dict[str, Any]:
        """回前台：系统回读，UI 与会话目标都向系统真实值看齐。"""
        self._in_background = False
        if not self.config["readback_on_resume"]:
            return vgs_system_readback(self.system, ui=None)
        readback = vgs_system_readback(self.system, ui=self.ui)
        self.ui["brightness"] = readback["system"]
        self.ui["percent"] = readback["percent"]
        if self.session is not None:
            self.session["value"] = readback["system"]
        self.throttle.flush()  # 丢弃后台期间的陈旧 pending
        self._audit(t, "resume_readback", system=readback["system"],
                    previous_ui=readback["previous_ui"], drift=readback["drift"])
        return readback

    def background(self, t: float = 0.0) -> None:
        self._in_background = True
        self._audit(t, "background")

    # -- 调节 ---------------------------------------------------------------

    def _apply(self, event: Dict[str, Any], t: float) -> None:
        value = clamp(event["value"])
        try:
            self.system.set(value)
        except PermissionError:
            self.fallback_info = fallback_vidgesture("permission_denied", system=self.system)
            self._audit(t, "brightness_fallback", reason=self.fallback_info["reason"])
            return
        self.applied.append(value)
        self._audit(t, "brightness_apply", value=value, merged=event.get("merged", 1))

    def _adjust_brightness(self, t: float, dy: float) -> None:
        if self.session is None or self.fallback_info is not None:
            return
        info = vgs_step_normalize(
            self.screen,
            axis=AXIS_VERTICAL,
            levels=self.config["levels"],
            value_min=self.config["brightness_min"],
            value_max=self.config["brightness_max"],
        )
        # 上滑（dy 为负）变亮；按归一化步长换算，整段行程覆盖完整区间
        target = clamp(self.session["value"] + (-dy) * info["step_per_px"],
                       self.config["brightness_min"], self.config["brightness_max"])
        self.session["value"] = target
        self.targets.append(target)
        self.ui["brightness"] = target
        self.ui["percent"] = int(round(target * 100))
        drift = abs(target - self.system.get())
        self._max_drift = max(self._max_drift, drift)

        for emitted in self.throttle.offer({"t": t, "value": target}, t):
            self._apply(emitted, t)

    def _seek(self, t: float, dx: float) -> None:
        seconds = dx / self.config["seek_px_per_second"]
        self.ui["seek_seconds"] = round(self.ui["seek_seconds"] + seconds, 6)
        entry = {"t": t, "dx": dx, "seconds": seconds, "total": self.ui["seek_seconds"]}
        self.seeks.append(entry)
        self._audit(t, "seek", dx=dx, seconds=seconds, total=self.ui["seek_seconds"])

    # -- 触摸事件 -----------------------------------------------------------

    def handle(self, event: Dict[str, Any]) -> Dict[str, Any]:
        etype = _field(event, "type", "touch_move")
        t = float(_field(event, "t", 0.0))

        if etype == "enter_fullscreen":
            return {"type": etype, "session": self.enter_fullscreen(t)}
        if etype == "exit_fullscreen":
            return {"type": etype, "revert": self.exit_fullscreen(t)}
        if etype == "background":
            self.background(t)
            return {"type": etype}
        if etype == "resume":
            return {"type": etype, "readback": self.resume(t)}
        if etype == "external_brightness":
            self.system.external_set(_field(event, "value", 0.5))
            self._audit(t, "external_brightness", value=_field(event, "value", 0.5))
            return {"type": etype}

        if etype == "touch_down":
            self.axis_state = _fresh_axis_state()
            self._audit(t, "touch_down")
            return {"type": etype}

        if etype == "touch_move":
            if not self.config["axis_lock"]:
                # 兜底：关闭锁轴时按位移绝对值自行其是（不推荐）
                decision = {"axis": AXIS_VERTICAL, "consumed_dx": _field(event, "dx", 0.0),
                            "consumed_dy": _field(event, "dy", 0.0), "state": self.axis_state}
            else:
                decision = vgs_axis_lock(event, state=self.axis_state,
                                         slop=self.config["slop_px"])
                self.axis_state = decision["state"]
            self.ui["axis"] = decision["axis"]
            if not decision["locked"]:
                return {"type": etype, "decision": decision}
            if decision["axis"] == AXIS_VERTICAL and decision["consumed_dy"] != 0.0:
                self._adjust_brightness(t, decision["consumed_dy"])
            elif decision["axis"] == AXIS_HORIZONTAL and decision["consumed_dx"] != 0.0:
                self._seek(t, decision["consumed_dx"])
            return {"type": etype, "decision": decision}

        if etype == "touch_up":
            trailing = self.throttle.flush()
            if trailing is not None and self.fallback_info is None:
                self._apply(trailing, t)
            self.axis_state = None
            self._audit(t, "touch_up")
            return {"type": etype}

        self._audit(t, "unknown_event", raw=etype)
        return {"type": etype, "ignored": True}

    # -- 快照与指标 ---------------------------------------------------------

    @property
    def state(self) -> Dict[str, Any]:
        return {
            "config": self.config,
            "screen": self.screen,
            "session": self.session,
            "ui": dict(self.ui),
            "system": self.system.snapshot(),
            "applied": list(self.applied),
            "targets": list(self.targets),
            "seeks": list(self.seeks),
            "in_background": self._in_background,
            "fallback": self.fallback_info,
        }

    def render(self) -> Dict[str, Any]:
        return render_vidgesture(self)

    def metrics(self) -> Dict[str, Any]:
        return metrics_vidgesture(self)


def build_vidgesture(config: Any = None, *, system: Any = None, screen: Any = None) -> VidgestureController:
    """装配控制器；标量/None 都回落到默认配置。"""
    return VidgestureController(config, system=system, screen=screen)


# ===========================================================================
# 基础设施：渲染 / 校验 / 指标 / 审计 / 兜底
# ===========================================================================

def render_vidgesture(state: Any = None, *, ui: Any = None) -> Dict[str, Any]:
    """把控制器/状态渲染成亮度 HUD 视图模型。"""
    brightness: Optional[float] = None
    visible = True
    axis = AXIS_PENDING
    seek_seconds = 0.0
    orientation = None

    source = ui if ui is not None else state
    if _is_scalar(source):
        brightness = clamp(float(source))
    elif isinstance(source, dict):
        brightness = _field(source, "brightness", _field(source, "value", None))
        visible = bool(_field(source, "visible", True))
        axis = _field(source, "axis", AXIS_PENDING)
        seek_seconds = float(_field(source, "seek_seconds", 0.0) or 0.0)
    elif source is not None:
        brightness = getattr(source, "ui", {}).get("brightness") if hasattr(source, "ui") else None
        visible = getattr(source, "ui", {}).get("visible", True) if hasattr(source, "ui") else True
        axis = getattr(source, "ui", {}).get("axis") if hasattr(source, "ui") else AXIS_PENDING
        seek_seconds = float(getattr(source, "ui", {}).get("seek_seconds", 0.0) or 0.0)
        orientation = _field(getattr(source, "screen", {}), "orientation", None)

    if brightness is None:
        session = _field(state, "session", None)
        if isinstance(session, dict):
            brightness = session.get("value", session.get("original"))
    if brightness is None:
        brightness = BRIGHTNESS_MAX if _is_scalar(state) else 0.5
    brightness = clamp(float(brightness))
    percent = int(round(brightness * 100))

    return {
        "visible": visible,
        "axis": axis,
        "orientation": orientation,
        "brightness": brightness,
        "percent": percent,
        "level": percent,
        "bar": round(brightness, 4),
        "seek_seconds": round(seek_seconds, 6),
    }


def validate_vidgesture(payload: Any = None) -> Dict[str, Any]:
    """校验配置/事件/屏幕/亮度值，不合法返回错误列表，绝不抛异常。"""
    errors: List[str] = []
    warnings: List[str] = []
    kind = "unknown"

    if payload is None:
        return {"valid": True, "kind": "empty", "errors": errors, "warnings": warnings}
    if _is_scalar(payload):
        kind = "brightness"
        if not (BRIGHTNESS_MIN <= float(payload) <= BRIGHTNESS_MAX):
            errors.append(f"brightness {payload} out of [0, 1]")
        return {"valid": not errors, "kind": kind, "errors": errors, "warnings": warnings}

    if not isinstance(payload, dict):
        return {"valid": False, "kind": kind, "errors": ["payload must be a mapping or scalar"],
                "warnings": warnings}

    if "type" in payload:
        kind = "event"
        etype = payload["type"]
        if etype not in ("enter_fullscreen", "exit_fullscreen", "touch_down", "touch_move",
                         "touch_up", "background", "resume", "external_brightness"):
            errors.append(f"unknown event type: {etype!r}")
        if "t" in payload and _is_scalar(payload["t"]) and payload["t"] < 0:
            errors.append("timestamp must be non-negative")
        for key in ("dx", "dy"):
            if key in payload and not _is_scalar(payload[key]):
                errors.append(f"{key} must be numeric")
        if etype == "external_brightness" and not _is_scalar(payload.get("value", 0.5)):
            errors.append("external_brightness value must be numeric")
    elif "width" in payload or "height" in payload:
        kind = "screen"
        if int(payload.get("width", 0)) <= 0 or int(payload.get("height", 0)) <= 0:
            errors.append("screen width/height must be positive")
    elif any(key in payload for key in ("levels", "throttle_ms", "slop_px", "screen")):
        kind = "config"
        if "levels" in payload and int(payload["levels"]) <= 0:
            errors.append("levels must be positive")
        if "throttle_ms" in payload and float(payload["throttle_ms"]) < 0:
            errors.append("throttle_ms must be non-negative")
        if "slop_px" in payload and float(payload["slop_px"]) < 0:
            errors.append("slop_px must be non-negative")
        screen = payload.get("screen")
        if isinstance(screen, dict):
            screen_result = validate_vidgesture(screen)
            errors.extend(screen_result["errors"])
    else:
        kind = "state"
        brightness = payload.get("brightness", payload.get("value"))
        if brightness is not None and not (BRIGHTNESS_MIN <= float(brightness) <= BRIGHTNESS_MAX):
            errors.append(f"brightness {brightness} out of [0, 1]")

    return {"valid": not errors, "kind": kind, "errors": errors, "warnings": warnings}


def _flicker_count(values: List[float]) -> int:
    """实际生效亮度序列中的方向反转次数（闪烁的客观指标）。"""
    if len(values) < 3:
        return 0
    count = 0
    for i in range(1, len(values) - 1):
        a, b, c = values[i - 1], values[i], values[i + 1]
        if (b - a) * (c - b) < 0:
            count += 1
    return count


def metrics_vidgesture(source: Any = None) -> Dict[str, Any]:
    """从控制器/回放结果/原始事件计算质量指标。"""
    empty = {
        "events": 0, "adjustments": 0, "system_writes": 0, "coalesced": 0,
        "seek_count": 0, "flickers": 0, "max_drift": 0.0, "restored": False,
        "persistent_unchanged": True, "fallback_active": False,
    }
    if source is None or _is_scalar(source):
        return empty

    if isinstance(source, VidgestureController):
        ctrl = source
        events = len(ctrl.audit_log)
        applied = list(ctrl.applied)
        targets = list(ctrl.targets)
        seeks = len(ctrl.seeks)
        restored = bool(ctrl.session and ctrl.session.get("restored"))
        persistent_unchanged = ctrl.system.persistent == (
            ctrl.session.get("persistent") if ctrl.session else ctrl.system.persistent)
        max_drift = ctrl._max_drift
        fallback_active = ctrl.fallback_info is not None
    elif isinstance(source, dict):
        metrics = dict(source.get("metrics") or {})
        applied = list(source.get("applied", []))
        targets = list(source.get("targets", []))
        events = int(source.get("events", len(source.get("trace", [])) or 0))
        seeks = len(source.get("seeks", []))
        session = source.get("session") or {}
        restored = bool(session.get("restored"))
        sys_info = source.get("system") or {}
        persistent_unchanged = (
            sys_info.get("persistent") == session.get("persistent")
            if sys_info and session else True
        )
        max_drift = float(metrics.get("max_drift", 0.0))
        fallback_active = bool(source.get("fallback"))
    else:
        return empty

    return {
        "events": events,
        "adjustments": len(targets),
        "system_writes": len(applied),
        "coalesced": max(0, len(targets) - len(applied)),
        "seek_count": seeks,
        "flickers": _flicker_count(applied),
        "max_drift": round(float(max_drift), 9),
        "restored": restored,
        "persistent_unchanged": persistent_unchanged,
        "fallback_active": fallback_active,
    }


def audit_vidgesture(source: Any = None) -> Dict[str, Any]:
    """生成/汇总有序、只增的审计轨迹并给出指纹。"""
    if source is None or _is_scalar(source):
        entries: List[Dict[str, Any]] = []
    elif isinstance(source, VidgestureController):
        entries = [dict(e) for e in source.audit_log]
    elif isinstance(source, dict):
        entries = list(source.get("audit") or source.get("audit_log") or [])
        if not entries and source.get("trace"):
            entries = [dict(e) for e in source["trace"]]
    else:
        entries = []

    seq_seen = [e.get("seq", i) for i, e in enumerate(entries)]
    ordered = all(seq_seen[i] <= seq_seen[i + 1] for i in range(len(seq_seen) - 1))
    return {
        "entries": entries,
        "count": len(entries),
        "ordered": ordered,
        "digest": _digest(entries),
    }


def fallback_vidgesture(reason: Any = None, *, system: Any = None) -> Dict[str, Any]:
    """系统亮度不可写时的安全兜底：不改系统、只保留 overlay 提示与 seek。"""
    reason_map = {
        1: "permission_denied",
        2: "unsupported",
        3: "service_unavailable",
    }
    if reason is None:
        reason_text = "unknown"
    elif _is_scalar(reason):
        reason_text = reason_map.get(int(reason), f"code_{reason}")
    else:
        reason_text = str(reason)

    sys = _as_system(system) if system is not None else None
    return {
        "mode": "overlay_only",
        "reason": reason_text,
        "gesture_brightness_enabled": False,
        "seek_enabled": True,
        "system_modified": False,
        "system_value": sys.get() if sys is not None else None,
        "message": "brightness gesture disabled; system brightness left untouched",
    }


# ===========================================================================
# 基础设施：确定性 / 回放
# ===========================================================================

CANONICAL_EVENTS: List[Dict[str, Any]] = [
    {"type": "enter_fullscreen", "t": 0},
    {"type": "touch_down", "t": 1},
    {"type": "touch_move", "t": 2, "dx": 0, "dy": -300},
    {"type": "touch_move", "t": 3, "dx": 40, "dy": -2},
    {"type": "touch_up", "t": 4},
    {"type": "exit_fullscreen", "t": 5},
]


def replay_vidgesture(
    events: Any = None,
    *,
    config: Any = None,
    system: Any = None,
) -> Dict[str, Any]:
    """按事件时间戳确定性回放整条手势链路，返回完整轨迹。"""
    if _is_scalar(events):
        events = []
    events = list(events or [])
    ctrl = build_vidgesture(config, system=system)
    ordered = sorted(events, key=lambda e: float(_field(e, "t", 0.0)))
    for event in ordered:
        ctrl.handle(event)
    # 会话未显式退出时，把节流窗残留刷掉，保证最终目标一定生效
    if ctrl.session is not None and ctrl.session.get("active"):
        trailing = ctrl.throttle.flush()
        if trailing is not None and ctrl.fallback_info is None:
            ctrl._apply(trailing, float(_field(ordered[-1], "t", 0.0)) if ordered else 0.0)

    return {
        "events": len(ordered),
        "trace": [dict(e) for e in ctrl.audit_log],
        "applied": list(ctrl.applied),
        "targets": list(ctrl.targets),
        "seeks": list(ctrl.seeks),
        "session": ctrl.session,
        "ui": dict(ctrl.ui),
        "system": ctrl.system.snapshot(),
        "fallback": ctrl.fallback_info,
        "metrics": ctrl.metrics(),
        "digest": None,  # 由 determinism 统一计算
    }


def determinism_vidgesture(
    events: Any = None,
    *,
    seed: int = 0,
    config: Any = None,
) -> Dict[str, Any]:
    """同一份事件跑两遍，摘要一致才算确定性通过。"""
    if _is_scalar(events):
        seed = int(events)
        events = None
    script = CANONICAL_EVENTS if events is None else list(events)

    first = replay_vidgesture(script, config=config, system=SystemBrightness(0.5))
    second = replay_vidgesture(script, config=config, system=SystemBrightness(0.5))
    first.pop("digest", None)
    second.pop("digest", None)
    digest_a, digest_b = _digest(first), _digest(second)
    return {
        "deterministic": digest_a == digest_b,
        "seed": seed,
        "runs": 2,
        "digest": digest_a,
        "event_count": len(script),
    }
