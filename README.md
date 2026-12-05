# pairwise-video-gesture-brightness

## 领域

应用开发

## 主题

视频手势亮度与音量

## 说明

步长按方向归一、亮度按会话恢复、状态按系统回读。

## 目录

- `mobile/__init__.py`
- `mobile/vidgesture.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_vidgesture.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
