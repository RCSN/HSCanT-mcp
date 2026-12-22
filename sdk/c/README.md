# HScanT C SDK (Windows)

轻量级 Windows C 库，通过 WinUSB 直接访问 HScanT 的 gs_usb 模式（4 路 WinUSB 与单接口均支持）。仅依赖 Windows 自带 `winusb` 与 `cfgmgr32`，无需额外驱动或第三方库。

## 构建

要求：Windows 10/11，MinGW-w64 GCC 或 MSVC，CMake 3.16+。

```powershell
cd sdk\c
cmake -S . -B build
cmake --build build
```

生成物：

- `build/libhscant.a`（或 MSVC 下的 `hscant.lib`）：静态库；
- `build/list_devices.exe`、`build/send_receive.exe`：示例程序。

MinGW 单文件编译示例：

```powershell
gcc -Iinclude src\hscant.c examples\list_devices.c -o list_devices.exe -lwinusb -lcfgmgr32
```

## 快速开始

```c
#include <stdio.h>
#include "hscant.h"

int main(void)
{
    hscant_device_t *dev = NULL;
    int rc = hscant_open(NULL, &dev);            /* 仅一台设备时可传 NULL */
    if (rc != HSCANT_OK) return 1;

    hscant_channel_config_t cfg;
    hscant_channel_config_default(&cfg);
    cfg.bitrate = 500000;                        /* 经典 CAN 500 kbit/s */
    /* cfg.termination 保持 -1；改为 0/1 会写入设备配置，测试后请恢复 */
    hscant_timing_t timing;
    rc = hscant_open_channel(dev, 0, &cfg, &timing);

    hscant_frame_t frame;
    uint8_t data[4] = {0x11, 0x22, 0x33, 0x44};
    hscant_frame_init(&frame, 0x123, data, sizeof(data), 0);
    frame.channel = 0;
    uint32_t echo_id = 0;
    hscant_send(dev, &frame, &echo_id);

    hscant_frame_t rx;
    while (hscant_recv(dev, &rx, 500) == HSCANT_OK) {
        int is_echo = rx.echo_id != 0xFFFFFFFFu;
        printf("%s id=0x%X len=%u\n", is_echo ? "echo" : "rx", rx.can_id, rx.length);
    }

    hscant_close_channel(dev, 0);
    hscant_close(dev);
    return 0;
}
```

CAN FD 示例：

```c
hscant_channel_config_t cfg;
hscant_channel_config_default(&cfg);
cfg.bitrate = 1000000;
cfg.data_bitrate = 8000000;
cfg.fd = 1;
hscant_open_channel(dev, 1, &cfg, NULL);

uint8_t payload[64] = {0};
hscant_frame_t frame;
hscant_frame_init(&frame, 0x1ABCDE, payload, sizeof(payload),
                  HSCANT_FLAG_FD | HSCANT_FLAG_BRS | HSCANT_FLAG_EXT);
frame.channel = 1;
hscant_send(dev, &frame, NULL);
```

## API 概览

| 函数 | 说明 |
|---|---|
| `hscant_list_devices(infos, max_infos, &count)` | 枚举设备，填充序列号、模式、固件版本、通道数、WinUSB 路径与特性位 |
| `hscant_open(serial_or_path, &dev)` | 按序列号（支持唯一前缀）、WinUSB 路径或自动选择唯一设备打开 |
| `hscant_close(dev)` | 复位已打开通道、停止读线程并释放所有句柄 |
| `hscant_open_channel(dev, channel, &config, &timing)` | 打开通道，自动计算并下发位时序；`config` 可传 `NULL` 使用默认 500 kbit/s 经典 CAN |
| `hscant_close_channel(dev, channel)` | 关闭通道（发送 RESET） |
| `hscant_send(dev, &frame, &echo_id)` | 发送一帧，返回分配的 `echo_id` |
| `hscant_send_frames(dev, frames, count, batch_size, &submitted)` | 按顺序提交多条报文；单接口模式可合并相邻 CAN FD BRS 帧（`batch_size` 1~4） |
| `hscant_recv(dev, &frame, timeout_ms)` | 接收一帧（含回显）；`timeout_ms` 为 0 非阻塞、负数阻塞 |
| `hscant_set_termination(dev, channel, enable)` / `hscant_get_termination(dev, channel, &enabled)` | 120Ω 终端电阻开关（gs_usb 请求 12/13；设置会写入设备配置） |
| `hscant_max_batch_frames(dev)` | 查询 USB 合包能力（4 路模式返回 1） |
| `hscant_channel_config_default(&cfg)` | 初始化默认通道配置（500 kbit/s，`termination = -1`） |
| `hscant_frame_init(&frame, id, data, len, flags)` | 初始化帧，自动推导 `dlc` 并填充数据 |
| `hscant_strerror(rc)` | 返回错误码描述 |

## 帧结构

```c
typedef struct {
    uint32_t can_id;        /* 不含扩展帧/RTR 标志位，标志放在 flags */
    uint32_t echo_id;       /* 发送时由 SDK 分配；接收帧 0xFFFFFFFF 表示总线帧 */
    uint64_t timestamp_us;  /* 设备时间戳（4 路模式 64 位，单接口模式 32 位） */
    uint8_t dlc;            /* 0~8，CAN FD 9~15；为 0 且 length > 0 时按 length 推导 */
    uint8_t flags;          /* HSCANT_FLAG_FD / BRS / EXT / RTR */
    uint8_t channel;        /* 0~3 */
    uint8_t length;         /* 有效数据长度 */
    uint8_t data[64];
} hscant_frame_t;
```

## 说明

- **4 路 WinUSB 模式**：`CHx` 对应 `MI_xx` 接口，每个接口有独立 Bulk IN/OUT；控制请求的 `wValue` 为通道号、`wIndex` 为接口号。
- **单接口模式**：4 个通道共用一个接口，帧头 `channel` 字段区分通道；`hscant_send_frames` 在固件支持 `HGB1` 合包（v1.0.9+）时可合并发送 2~4 帧 CAN FD BRS 数据帧，其他情况逐帧发送。
- **回显**：`hscant_send` 返回后需通过 `hscant_recv` 等待 `echo_id` 相同的回显帧确认发送完成；`echo_id == 0xFFFFFFFF` 的帧为总线接收帧。
- **位时序**：`hscant_open_channel` 根据设备返回的 `BT_CONST` / `BT_CONST_EXT` 约束自动计算 `brp/tseg1/tseg2/sjw`，并通过 `timing` 返回实际波特率与采样点。
- **失败不重试**：`hscant_send_frames` 写入失败时返回错误码，并通过 `submitted` 给出失败前已提交的帧数，不会自动重发。
- **独占访问**：同一 WinUSB 接口同一时间只能被一个进程打开；使用前关闭其它占用设备的程序。
- 本 SDK 只包含主机侧 gs_usb 协议实现，不含任何固件源码。

## 示例程序

```powershell
.\build\list_devices.exe
.\build\send_receive.exe 0123456789ABCDEF 0 500000
.\build\send_receive.exe 0123456789ABCDEF 1 1000000 8000000
```

## 许可

BSD-3-Clause，详见仓库根目录 [LICENSE](../../LICENSE)。
