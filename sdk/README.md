# HScanT Windows SDK

面向 Windows 二次开发的参考实现，通过 WinUSB 直接访问 HScanT 的 gs_usb 模式（4 路 WinUSB 与单接口）。两个 SDK 都只包含主机侧 gs_usb 协议实现，不含任何固件源码，且只使用 Windows 自带 WinUSB 驱动，无需厂商驱动或第三方库。

| 目录 | 语言 | 说明 |
|---|---|---|
| [`python/`](./python/README.md) | Python 3.9+ | 纯标准库 `ctypes` 实现，可直接导入 `hscant` 包 |
| [`c/`](./c/README.md) | C11 | WinUSB C API，静态库 + 示例程序，MinGW/MSVC 可编译 |

## 支持的功能

- 枚举设备：按 VID `0x1D50` / PID `0x606F` 与 WinUSB 接口 GUID 发现设备，自动识别 gs_usb 4 路（4 个 MI 接口）与单接口（1 个 MI 接口）模式；
- 按序列号（支持唯一前缀）或 WinUSB 路径打开设备，支持多设备选择；
- 打开/关闭通道：经典 CAN 与 CAN FD，仲裁段/数据段波特率与采样点，自动计算位时序，只听模式；
- 发送/接收经典 CAN 与 CAN FD 帧（BRS、扩展帧、远程帧、最长 64 字节），返回回显与设备时间戳；
- 120Ω 终端电阻开关（gs_usb 控制请求 12/13）；
- 单接口模式下的 USB 多帧合包能力查询与 `send_frames`（v1.0.9+ 固件，`HGB1` 协议）。

## 4 路 WinUSB 模式协议要点

- 设备枚举为 4 个厂商自定义类接口（`MI_00 ~ MI_03`），Windows 10/11 自动绑定系统 WinUSB 驱动；
- 每个接口 1 对 Bulk IN/OUT，`CHx` 对应 `MI_xx`；
- 控制请求 `bmRequestType` 为 `0x41`（OUT）或 `0xC1`（IN），`wValue` 为通道号，`wIndex` 为接口号；
- 标准 gs_usb 控制请求：`HOST_FORMAT(0)`、`BITTIMING(1)`、`MODE(2)`、`BT_CONST(4)`、`DEVICE_CONFIG(5)`、`DATA_BITTIMING(10)`、`BT_CONST_EXT(11)`、`SET_TERMINATION(12)`、`GET_TERMINATION(13)`；
- 帧格式：12 字节头（`echo_id`、`can_id`、`dlc`、`channel`、`flags`、`reserved`）+ 数据；4 路模式接收帧带 64 位微秒时间戳（经典 28 字节、FD 84 字节），单接口模式为 32 位时间戳（经典 24 字节、FD 80 字节）；
- `echo_id == 0xFFFFFFFF` 表示总线接收帧，其他值表示发送回显。

> 通用 candle / gs_usb 开源库通常按“单接口、多通道”设计，而 HScanT 4 路模式是“4 个接口、每接口 1 通道、通道号 = 接口号”，使用前需确认库是否支持多接口枚举与接口号映射；ECUbus-Pro 的 candle WinUSB 实现可直接识别 4 路。

## 快速示例（Python）

```python
from hscant import Frame, list_devices, open_device

for info in list_devices():
    print(info.serial, info.mode, info.firmware)

with open_device() as dev:
    ch = dev.open_channel(0, bitrate=500000)
    ch.send(Frame(can_id=0x123, data=b"\x11\x22\x33\x44"))
    for frame in ch.recv(timeout=0.5):
        print("echo" if frame.is_echo else "rx", hex(frame.can_id), frame.data.hex())
```

## 快速示例（C）

```c
hscant_device_t *dev = NULL;
hscant_open(NULL, &dev);

hscant_channel_config_t cfg;
hscant_channel_config_default(&cfg);
hscant_open_channel(dev, 0, &cfg, NULL);

hscant_frame_t frame;
uint8_t data[4] = {0x11, 0x22, 0x33, 0x44};
hscant_frame_init(&frame, 0x123, data, sizeof(data), 0);
frame.channel = 0;
hscant_send(dev, &frame, NULL);
hscant_close(dev);
```

## 相关文档

- [HScanT 文档站：Windows 二次开发指南](https://hscant.cherry-embedded.org/software/Windows_SDK_guide/)
- [MCP 服务](../README.md)
- [CAN FD 多帧合包协议说明](https://hscant.cherry-embedded.org/software/USB_batch_guide/)

## 许可

BSD-3-Clause，详见 [LICENSE](../LICENSE)。
