# pairwise-video-gesture-brightness

## 领域

应用开发

## 主题

视频手势亮度与音量

## 说明

步长按方向归一、亮度按会话恢复、状态按系统回读。

六类故障与对应修复（均在 `mobile/vidgesture.py` 实现）：

| 故障 | 修复入口 | 做法 |
| --- | --- | --- |
| 横屏高度小，滑到底亮度只动一格 | `vgs_step_normalize` | 沿手势主轴、按当前方向真实轴长归一，整段行程恒映射完整亮度区间 |
| 调亮度时横向误触，进度条跳几十秒 | `vgs_axis_lock` | 超 slop 锁定主轴，锁轴后正交轴位移清零，纵向手势不产生 seek |
| 退出全屏系统亮度被永久改掉 | `vgs_session_restore` | 进入时捕获原值，调节只改会话期当前值，持久亮度全程不动 |
| 快速来回滑，亮度条与画面失步、闪烁 | `vgs_merge_throttle` | leading 立即响应 + 窗口内 trailing 合并，末值必达，系统写入显著减少 |
| 切应用回来，亮度条 80% 而画面半亮 | `vgs_system_readback` | 回前台以系统真实值为唯一事实源，计算 drift 并校正 UI |
| 退出后桌面仍是暗的 | `vgs_exit_revert` | 按进入时捕获的原值精确还原，幂等，且持久亮度不变 |

`VidgestureController`（由 `build_vidgesture` 装配）把六项修复串成完整会话，
事件时间戳全部由调用方提供，`replay_vidgesture` / `determinism_vidgesture`
保证同事件重放结果可复现。

## 目录

- `mobile/__init__.py`
- `mobile/vidgesture.py`：15 个入口函数 + 会话控制器/系统亮度适配器
- `tests/test_vidgesture.py`：15 个参数化契约用例
- `tests/test_vidgesture_fixes.py`：六类故障场景的端到端回归用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

完成状态：45 个用例全部通过（15 契约 + 30 回归）。
