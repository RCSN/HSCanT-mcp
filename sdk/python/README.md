# HScanT Python SDK (Windows)

纯 Python 标准库（`ctypes`）实现的 Windows WinUSB 二次开发库，不依赖 `pywinusb`、`libusb` 或 `python-can`。支持 HScanT 的 gs_usb 4 路 WinUSB 与 gs_usb 单接口模式。

## 安装

无需安装，直接把 `sdk/python` 加入 `PYTHONPATH` 即可：

```powershell
$env:PYTHONPATH = "D:\path\to\HSCanT-mcp\sdk\python"
python -c "import hscant; print(hscant.__version__)"
```

也可以在本目录执行 `pip install -e .` 安装为可导入包。

## 环境要求

- Windows 10/11，Python 3.9+；
- 设备处于 gs_usb 模式（4 路 WinUSB 或单接口），Windows 会自动绑定 WinUSB 驱动；
- 使用前关闭 ECUbus-Pro、MCP 服务等占用设备的程序；
- 1 路 WinUSB 接口同一时间只能被一个进程打开。

## 快速开始

```python
from hscant import Frame, list_devices, open_device

for info in list_devices():
    print(info.serial, info.mode, info.firmware)

with open_device() as dev:                    # 仅一台设备时可省略序列号
    ch = dev.open_channel(0, bitrate=500000)  # 经典 CAN 500 kbit/s
    ch.send(Frame(can_id=0x123, data=b"\x11\x22\x33\x44"))

    for frame in ch.recv(timeout=0.5, max_frames=32):
        kind = "echo" if frame.is_echo else "rx"
        print(kind, hex(frame.can_id), frame.data.hex(), frame.timestamp_us)

    print("termination:", ch.get_termination())
    # ch.set_termination(True)                # 设置会写入设备配置，测试后请恢复
    ch.close()
```

CAN FD 示例：

```python
with open_device("设备序列号") as dev:
    ch = dev.open_channel(1, bitrate=1000000, data_bitrate=8000000, fd=True)
    ch.send(Frame(can_id=0x1ABCDE, data=bytes(range(64)), fd=True, brs=True))
    frames = ch.recv(timeout=0.5)
```

## API 概览

| 接口 | 说明 |
|---|---|
| `list_devices()` | 枚举设备，返回 `DeviceInfo`（序列号、模式、固件版本、通道数、WinUSB 路径等） |
| `open_device(serial=None, path=None)` | 按序列号（支持唯一前缀）、WinUSB 路径或自动选择唯一设备并打开 |
| `Device.open_channel(channel, bitrate=500000, data_bitrate=None, sample_point=None, data_sample_point=None, fd=None, mode="normal", termination=None)` | 打开通道，自动计算位时序并下发；返回 `Channel` |
| `Device.close_channel(channel)` / `Device.close()` | 关闭通道 / 关闭设备 |
| `Device.set_termination(channel, enabled)` / `Device.get_termination(channel)` | 120Ω 终端电阻开关（gs_usb 请求 12/13；设置会写入设备配置） |
| `Device.max_batch_frames()` | 查询 USB 合包能力（仅 gs_usb 单接口模式） |
| `Device.send_frames(frames, batch_size=2)` | 按顺序提交多条报文，单接口模式下可合并相邻 CAN FD BRS 帧 |
| `Channel.send(frame)` | 发送一帧，返回分配的 `echo_id` |
| `Channel.recv(timeout=0.5, max_frames=100)` | 等待并返回接收/回显帧列表 |
| `Channel.recv_one(timeout=0.5)` | 返回一帧或 `None` |
| `Channel.set_termination(enabled)` / `Channel.get_termination()` | 通道级终端电阻 |
| `Frame(can_id, data, ext=None, rtr=False, fd=False, brs=False, dlc=None)` | 帧对象；`ext` 默认按 ID 是否大于 `0x7FF` 推导，`dlc` 默认按数据长度推导 |

## 说明

- **4 路 WinUSB 模式**：`CHx` 对应 `MI_xx` 接口，`Channel.send` 自动使用对应接口的 Bulk IN/OUT；控制请求的 `wValue` 为通道号、`wIndex` 为接口号。
- **单接口模式**：所有通道共用一个接口，帧内 `channel` 字段区分通道；`send_frames` 在固件返回 `HGB1` 合包能力（v1.0.9+）时可合并发送 2~4 帧 CAN FD BRS 数据帧。
- **回显**：`Channel.send` 只负责写入 USB，不等待总线发送完成；发送结果通过 `recv` 返回的 `echo` 帧确认（`frame.is_echo` 为 `True`，`frame.echo_id` 与 `send` 返回值一致）。`echo_id == 0xFFFFFFFF` 的帧是总线接收帧。
- **时间戳**：4 路模式为 64 位微秒时间戳，单接口模式为 32 位微秒时间戳；`Frame.timestamp_us` 在设备未上报时间戳时为 `None`。
- **位时序**：`open_channel` 根据设备返回的 `BT_CONST` / `BT_CONST_EXT` 约束自动计算 `brp/tseg1/tseg2/sjw`，返回的 `config` 包含实际波特率与采样点。
- **失败不重试**：`send_frames` 写入失败时抛出异常，错误信息包含失败前已提交帧数，不会自动重发。
- 本 SDK 只包含主机侧 gs_usb 协议实现，不含任何固件源码。

## 示例

```powershell
$env:PYTHONPATH = "D:\path\to\HSCanT-mcp\sdk\python"
python examples\list_devices.py
python examples\send_receive.py 0123456789ABCDEF 0 500000
python examples\send_receive.py 0123456789ABCDEF 1 1000000 8000000
```

## 许可

BSD-3-Clause，详见仓库根目录 [LICENSE](../../LICENSE)。
