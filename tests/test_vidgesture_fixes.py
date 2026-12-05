"""六个线上故障场景的端到端验证 + 基础设施函数测试。

与 tests/test_vidgesture.py 的契约测试互补：这里验证真实行为是否
满足“步长归一 / 主轴锁定 / 会话恢复 / 合并节流 / 系统回读 / 退出还原”。
"""

import pytest

import mobile.vidgesture as mod
from mobile.vidgesture import SystemBrightness


# ---------------------------------------------------------------------------
# 修复 1：步长按方向归一 —— 横屏高度小，滑到底不能只动一格
# ---------------------------------------------------------------------------

class TestStepNormalize:
    def test_full_travel_covers_full_span_in_both_orientations(self):
        portrait = mod.vgs_step_normalize(
            {"width": 1080, "height": 1920, "orientation": "portrait"})
        landscape = mod.vgs_step_normalize(
            {"width": 1920, "height": 1080, "orientation": "landscape"})

        # 整段主轴行程映射的亮度差恒等于完整区间，与方向无关
        assert portrait["full_travel_delta"] == pytest.approx(1.0)
        assert landscape["full_travel_delta"] == pytest.approx(1.0)

        # 横屏高度小，每像素步长更大，但总量一致
        assert landscape["step_per_px"] > portrait["step_per_px"]
        assert landscape["level_step_px"] < portrait["level_step_px"]

    def test_horizontal_axis_uses_width(self):
        info = mod.vgs_step_normalize(
            {"width": 1920, "height": 1080}, axis="horizontal")
        assert info["axis_length"] == 1920
        assert info["full_travel_delta"] == pytest.approx(1.0)

    def test_landscape_full_swipe_changes_whole_range_in_controller(self):
        # 横屏高度只有 1080：从底边滑到顶边，亮度应覆盖完整区间，而非一格
        screen = {"width": 1920, "height": 1080, "orientation": "landscape"}
        ctrl = mod.build_vidgesture(system=SystemBrightness(0.5), screen=screen)
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -1080})
        ctrl.handle({"type": "touch_up", "t": 3})
        assert ctrl.ui["percent"] == 100

        # 反方向滑满整段回到最暗
        ctrl.handle({"type": "touch_down", "t": 4})
        ctrl.handle({"type": "touch_move", "t": 5, "dx": 0, "dy": 1080})
        ctrl.handle({"type": "touch_up", "t": 6})
        assert ctrl.ui["percent"] == 0

    def test_scalar_input_treated_as_axis_length(self):
        info = mod.vgs_step_normalize(1080)
        assert info["axis_length"] == 1080
        assert info["full_travel_delta"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 修复 2：手势按主轴锁定 —— 调亮度时横向误触不能让进度条跳
# ---------------------------------------------------------------------------

class TestAxisLock:
    def test_vertical_lock_suppresses_horizontal(self):
        result = mod.vgs_axis_lock(dy=-50, dx=0)
        assert result["axis"] == "vertical"
        state = result["state"]

        # 锁成纵向后，40px 的横向抖动被丢弃，dy 照常消费
        noisy = mod.vgs_axis_lock(dx=40, dy=-2, state=state)
        assert noisy["axis"] == "vertical"
        assert noisy["consumed_dx"] == 0.0
        assert noisy["consumed_dy"] == -2.0

    def test_horizontal_lock_suppresses_vertical(self):
        result = mod.vgs_axis_lock(dx=50, dy=0)
        assert result["axis"] == "horizontal"
        noisy = mod.vgs_axis_lock(dx=10, dy=80, state=result["state"])
        assert noisy["consumed_dy"] == 0.0
        assert noisy["consumed_dx"] == 10.0

    def test_below_slop_stays_pending(self):
        result = mod.vgs_axis_lock(dx=3, dy=3, slop=10)
        assert result["axis"] is None
        assert result["accepted"] is False

    def test_brightness_gesture_never_seeks_on_mis_touch(self):
        # 复现线上场景：纵向调亮度 + 横向误触，进度条不应跳动
        ctrl = mod.build_vidgesture(system=SystemBrightness(0.5))
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -300})
        ctrl.handle({"type": "touch_move", "t": 3, "dx": 60, "dy": -1})  # 误触
        ctrl.handle({"type": "touch_move", "t": 4, "dx": 120, "dy": 0})  # 误触
        ctrl.handle({"type": "touch_up", "t": 5})
        assert ctrl.seeks == []
        assert ctrl.ui["seek_seconds"] == 0.0

    def test_pure_horizontal_gesture_still_seeks(self):
        ctrl = mod.build_vidgesture(system=SystemBrightness(0.5))
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 400, "dy": 0})
        ctrl.handle({"type": "touch_up", "t": 3})
        assert len(ctrl.seeks) == 1
        assert ctrl.seeks[0]["seconds"] == pytest.approx(400 / 20.0)


# ---------------------------------------------------------------------------
# 修复 3：亮度按会话恢复 —— 调节是会话内临时值，不污染持久亮度
# ---------------------------------------------------------------------------

class TestSessionRestore:
    def test_session_captures_original_and_keeps_persistent(self):
        sysb = SystemBrightness(0.6)
        session = mod.vgs_session_restore("enter", system=sysb)
        assert session["original"] == pytest.approx(0.6)
        assert session["active"] is True

        sysb.set(0.2)
        assert sysb.persistent == pytest.approx(0.6)  # 持久亮度没被改
        assert sysb.get() == pytest.approx(0.2)        # 只有当前值变了

        ended = mod.vgs_session_restore("exit", system=sysb, session=session)
        assert ended["active"] is False
        assert ended["value"] == pytest.approx(0.6)

    def test_controller_adjustment_does_not_touch_persistent(self):
        sysb = SystemBrightness(0.7)
        ctrl = mod.build_vidgesture(system=sysb)
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -500})
        ctrl.handle({"type": "touch_up", "t": 3})
        assert sysb.persistent == pytest.approx(0.7)  # 回桌面亮度不受影响


# ---------------------------------------------------------------------------
# 修复 4：调节按合并节流 —— 快速来回滑不能刷屏、闪烁
# ---------------------------------------------------------------------------

class TestMergeThrottle:
    def test_burst_events_are_coalesced(self):
        events = [
            {"t": 0, "value": 0.5},
            {"t": 5, "value": 0.55},
            {"t": 10, "value": 0.45},
            {"t": 20, "value": 0.6},
            {"t": 30, "value": 0.4},
        ]
        result = mod.vgs_merge_throttle(events, interval_ms=50)
        assert result["input_count"] == 5
        assert len(result["flushed"]) < 5          # 被合并了
        assert result["dropped"] == 5 - len(result["flushed"])
        # 最后一个目标值一定被应用
        assert result["applied_final"] == pytest.approx(0.4)

    def test_leading_event_fires_immediately(self):
        result = mod.vgs_merge_throttle(
            [{"t": 100, "value": 0.3}], interval_ms=50)
        assert result["flushed"][0]["t"] == 100

    def test_empty_and_scalar(self):
        assert mod.vgs_merge_throttle(50)["flushed"] == []
        assert mod.vgs_merge_throttle([])["input_count"] == 0

    def test_rapid_swipe_few_system_writes_and_no_flicker(self):
        # 亮-暗-亮快速来回：50ms 窗内合并，系统写入次数远少于手势次数，
        # 且生效序列不出现方向反转（闪烁）
        ctrl = mod.build_vidgesture(system=SystemBrightness(0.5))
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        for t, dy in [(2, -80), (4, 90), (6, -85), (8, 95), (10, -90)]:
            ctrl.handle({"type": "touch_move", "t": t, "dx": 0, "dy": dy})
        ctrl.handle({"type": "touch_up", "t": 12})
        assert len(ctrl.targets) == 5
        assert len(ctrl.applied) <= 3
        assert mod._flicker_count(ctrl.applied) == 0


# ---------------------------------------------------------------------------
# 修复 5：状态按系统回读 —— 切后台回来，UI 必须向系统真实值看齐
# ---------------------------------------------------------------------------

class TestSystemReadback:
    def test_readback_corrects_drifted_ui(self):
        sysb = SystemBrightness(0.5)
        result = mod.vgs_system_readback(sysb, ui={"percent": 80, "brightness": 0.8})
        assert result["system"] == pytest.approx(0.5)
        assert result["ui"] == pytest.approx(0.5)
        assert result["percent"] == 50
        assert result["drift"] == pytest.approx(0.3)
        assert result["corrected"] is True

    def test_readback_no_drift_is_synced(self):
        result = mod.vgs_system_readback(SystemBrightness(0.4), ui={"brightness": 0.4})
        assert result["synced"] is True
        assert result["corrected"] is False

    def test_controller_resume_syncs_from_system(self):
        sysb = SystemBrightness(0.5)
        ctrl = mod.build_vidgesture(system=sysb)
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -300})
        ctrl.handle({"type": "touch_up", "t": 3})
        assert ctrl.ui["percent"] > 50

        # 切后台，系统亮度被外部改成 0.5
        ctrl.background(4)
        sysb.external_set(0.5)
        readback = ctrl.resume(5)

        assert readback["system"] == pytest.approx(0.5)
        assert ctrl.ui["percent"] == 50
        assert ctrl.session["value"] == pytest.approx(0.5)

    def test_scalar_system_input(self):
        result = mod.vgs_system_readback(0.25)
        assert result["system"] == pytest.approx(0.25)
        assert result["percent"] == 25


# ---------------------------------------------------------------------------
# 修复 6：退出按原值还原 —— 精确还原且幂等，持久亮度不变
# ---------------------------------------------------------------------------

class TestExitRevert:
    def test_exit_restores_original_exactly(self):
        sysb = SystemBrightness(0.65)
        session = mod.vgs_session_restore("enter", system=sysb)
        sysb.set(0.1)
        sysb.set(0.95)

        result = mod.vgs_exit_revert(session, system=sysb)
        assert result["restored"] is True
        assert result["system_value"] == pytest.approx(0.65)
        assert result["persistent_unchanged"] is True
        assert sysb.get() == pytest.approx(0.65)
        assert sysb.persistent == pytest.approx(0.65)

    def test_revert_is_idempotent(self):
        sysb = SystemBrightness(0.6)
        session = mod.vgs_session_restore("enter", system=sysb)
        sysb.set(0.2)
        first = mod.vgs_exit_revert(session, system=sysb)
        second = mod.vgs_exit_revert(first["session"], system=sysb)
        assert second["noop"] is True
        assert sysb.get() == pytest.approx(0.6)

    def test_controller_exit_fullscreen_restores(self):
        sysb = SystemBrightness(0.7)
        ctrl = mod.build_vidgesture(system=sysb)
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -800})
        ctrl.handle({"type": "touch_up", "t": 3})
        assert sysb.get() != pytest.approx(0.7)

        result = ctrl.exit_fullscreen(4)
        assert sysb.get() == pytest.approx(0.7)
        assert result["persistent_unchanged"] is True
        assert ctrl.ui["visible"] is False


# ---------------------------------------------------------------------------
# 基础设施函数
# ---------------------------------------------------------------------------

class TestInfrastructure:
    def test_load_defaults_and_overrides(self, tmp_path):
        config = mod.load_vidgesture()
        assert config["levels"] == 100
        assert config["screen"]["orientation"] == "landscape"

        p = tmp_path / "cfg.json"
        p.write_text('{"levels": 50, "throttle_ms": 80}', encoding="utf-8")
        loaded = mod.load_vidgesture(p)
        assert loaded["levels"] == 50
        assert loaded["throttle_ms"] == 80.0
        assert loaded["slop_px"] == mod.DEFAULT_SLOP_PX  # 默认项保留

    def test_render_hud_view_model(self):
        hud = mod.render_vidgesture({"brightness": 0.42, "visible": True, "axis": "vertical"})
        assert hud["percent"] == 42
        assert hud["bar"] == pytest.approx(0.42)
        assert hud["axis"] == "vertical"

    def test_validate_accepts_and_rejects(self):
        assert mod.validate_vidgesture(0.5)["valid"] is True
        assert mod.validate_vidgesture(1.5)["valid"] is False
        bad_event = mod.validate_vidgesture({"type": "nope", "t": -1})
        assert bad_event["valid"] is False
        assert len(bad_event["errors"]) == 2
        good = mod.validate_vidgesture({"levels": 10, "throttle_ms": 50,
                                        "screen": {"width": 100, "height": 200}})
        assert good["valid"] is True

    def test_metrics_audit_from_controller(self):
        ctrl = mod.build_vidgesture(system=SystemBrightness(0.5))
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -200})
        ctrl.handle({"type": "touch_up", "t": 3})
        ctrl.exit_fullscreen(4)

        metrics = mod.metrics_vidgesture(ctrl)
        assert metrics["adjustments"] == 1
        assert metrics["restored"] is True
        assert metrics["persistent_unchanged"] is True

        audit = mod.audit_vidgesture(ctrl)
        assert audit["count"] == len(ctrl.audit_log)
        assert audit["ordered"] is True
        assert len(audit["digest"]) == 16

    def test_fallback_when_system_not_writable(self):
        sysb = SystemBrightness(0.5, writable=False)
        ctrl = mod.build_vidgesture(system=sysb)
        ctrl.enter_fullscreen(0)
        ctrl.handle({"type": "touch_down", "t": 1})
        ctrl.handle({"type": "touch_move", "t": 2, "dx": 0, "dy": -400})
        ctrl.handle({"type": "touch_up", "t": 3})

        assert ctrl.fallback_info is not None
        assert ctrl.fallback_info["system_modified"] is False
        assert sysb.get() == pytest.approx(0.5)  # 系统亮度原封不动
        # 横向 seek 仍然可用
        ctrl.handle({"type": "touch_down", "t": 4})
        ctrl.handle({"type": "touch_move", "t": 5, "dx": 200, "dy": 0})
        ctrl.handle({"type": "touch_up", "t": 6})
        assert len(ctrl.seeks) == 1

    def test_replay_and_determinism(self):
        events = [
            {"type": "enter_fullscreen", "t": 0},
            {"type": "touch_down", "t": 1},
            {"type": "touch_move", "t": 2, "dx": 0, "dy": -300},
            {"type": "touch_move", "t": 3, "dx": 50, "dy": -2},
            {"type": "touch_up", "t": 4},
            {"type": "exit_fullscreen", "t": 5},
        ]
        result = mod.replay_vidgesture(events)
        assert result["events"] == 6
        assert result["metrics"]["seek_count"] == 0          # 横向误触被锁掉
        assert result["metrics"]["persistent_unchanged"] is True

        verdict = mod.determinism_vidgesture(events)
        assert verdict["deterministic"] is True
        assert verdict["event_count"] == 6

    def test_default_canonical_determinism(self):
        verdict = mod.determinism_vidgesture()
        assert verdict["deterministic"] is True


# ---------------------------------------------------------------------------
# 六个问题的组合回归：一条完整会话
# ---------------------------------------------------------------------------

def test_full_session_regression():
    sysb = SystemBrightness(0.6)
    screen = {"width": 1920, "height": 1080, "orientation": "landscape"}
    ctrl = mod.build_vidgesture(system=sysb, screen=screen)

    ctrl.enter_fullscreen(0)
    ctrl.handle({"type": "touch_down", "t": 1})
    # 纵向大调 + 横向误触
    ctrl.handle({"type": "touch_move", "t": 2, "dx": 30, "dy": -1080})
    ctrl.handle({"type": "touch_up", "t": 3})
    # 后台被外部改亮度，回来回读
    ctrl.background(4)
    sysb.external_set(0.33)
    ctrl.resume(5)
    assert ctrl.ui["percent"] == 33
    # 退出还原
    result = ctrl.exit_fullscreen(6)

    assert ctrl.seeks == []                            # 误触没产生 seek
    assert result["system_value"] == pytest.approx(0.6)   # 原值还原
    assert sysb.persistent == pytest.approx(0.6)          # 持久亮度没动
