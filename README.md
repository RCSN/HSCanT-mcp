# HScanT MCP Server

HScanT 的本地 MCP（Model Context Protocol）服务，通过 stdio JSON-RPC 2.0 让 AI 助手或 MCP 客户端枚举 HScanT 设备、打开通道并收发经典 CAN / CAN FD 帧。

服务在主机侧自动识别 HScanT 当前 USB 协议模式并选择对应后端，不要求固件远程切换模式。

## 文档

完整使用指南（环境要求、工具参数、各平台后端说明、注意事项等）请查看 HScanT 文档站：

- MCP 使用指南：<https://hscant.cherry-embedded.org/software/MCP_usage_guide/>
- Windows 二次开发指南：<https://hscant.cherry-embedded.org/software/Windows_SDK_guide/>

## 特性

- 自动识别设备当前 USB 协议模式并选择对应后端（Windows WinUSB gs_usb、Linux SocketCAN、全平台 SLCAN）；
- 支持枚举多台设备并按设备 ID 选择目标设备；
- 支持经典 CAN 与 CAN FD（BRS、扩展帧、远程帧、最长 64 字节）；
- 支持只听模式、120Ω 终端电阻控制、通道状态与收发统计查询；
- `get_capabilities` 查询设备与后端的多帧发送 / USB 合包能力，不打开 CAN 通道；
- `send_frames` 一次提交 1~64 条报文：gs_usb 单接口模式且固件支持合包（v1.0.9+）时，相邻 CAN FD BRS 帧按 `batch_size`（1~4，默认 2）合并为一次 USB 写入，其余逐帧发送；写入失败不重试并在错误中报告已提交数量；
- `send_frame` 与 `send_frames` 默认禁用，需显式传入 `--allow-tx` 开启；
- MCP stdio 协议仅使用 Python 标准库实现，无需安装官方 `mcp` 包；仅 SLCAN 后端需要 `pyserial`；
- 仓库 `sdk/` 目录提供 Windows 二次开发参考 SDK（Python / C，仅主机侧 gs_usb 协议实现，不含固件源码）。

## 环境要求

- Python 3（实测 3.10）；
- 可选：使用 SLCAN 后端时需要 `pyserial`：
  ```bash
  pip install pyserial
  ```
- 设备未被其它程序独占；Linux 下配置 SocketCAN 需要 root 或 `CAP_NET_ADMIN`。更多说明见文档站。

## 快速开始

```bash
git clone https://github.com/RCSN/HSCanT-mcp.git
cd HSCanT-mcp

# 扫描当前连接的 HScanT 设备并输出 JSON
python hscant_mcp_server.py --list-devices

# 启动 stdio MCP 服务（默认禁止发送 CAN 帧）
python hscant_mcp_server.py

# 允许发送 CAN 帧（启用 send_frame 与 send_frames 工具）
python hscant_mcp_server.py --allow-tx
```

MCP 客户端配置示例（stdio），请将路径替换为本机实际路径：

```json
{
  "mcpServers": {
    "hscant": {
      "command": "python",
      "args": [
        "D:/path/to/HSCanT-mcp/hscant_mcp_server.py"
      ]
    }
  }
}
```

需要发送报文时在 `args` 末尾追加 `"--allow-tx"`。服务不依赖工作目录。

## 工具概览

| 工具 | 说明 |
|---|---|
| `list_devices` | 枚举已连接的 HScanT，返回设备 ID、当前模式与状态 |
| `open_channel` | 自动选择后端并打开 CAN 通道，可配置波特率、采样点、FD、只听模式和终端电阻 |
| `close_channel` | 关闭通道并释放对应资源 |
| `get_capabilities` | 查询设备与后端的多帧发送 / USB 合包能力（不打开通道） |
| `send_frames` | 按顺序提交 1~64 条报文，支持 CAN FD BRS 帧 USB 合包（需 `--allow-tx`） |
| `send_frame` | 发送经典 CAN / CAN FD 帧（需 `--allow-tx`） |
| `capture_frames` | 返回自上次采集以来收到的帧与统计 |
| `get_status` | 查询通道配置与收发统计 |
| `set_termination` | 设置通道 120Ω 终端电阻开关 |
| `reset_device` | 释放 MCP 持有的设备句柄 |

完整参数与限制以文档站为准。USB 多帧合包协议说明见文档站《自研上位机接入 CAN FD 多帧合包》。

## Windows 二次开发 SDK

`sdk/` 目录提供两个面向 Windows 的 gs_usb 二次开发参考实现，均只包含主机侧协议代码，不含固件源码：

- `sdk/python/`：纯标准库 `ctypes` 实现的 `hscant` 包，支持 4 路 WinUSB 与单接口模式；
- `sdk/c/`：WinUSB C API 静态库与示例程序（MinGW / MSVC）。

```python
from hscant import Frame, open_device

with open_device() as dev:
    ch = dev.open_channel(0, bitrate=500000)
    ch.send(Frame(can_id=0x123, data=b"\x11\x22"))
    print(ch.recv(timeout=0.5))
```

详见 [sdk/README.md](./sdk/README.md)、[Python SDK](./sdk/python/README.md) 与 [C SDK](./sdk/c/README.md)。

## 安全提示

- `send_frame` 与 `send_frames` 默认关闭，必须显式以 `--allow-tx` 启动服务后才会启用，避免误发总线帧；
- `send_frames` 的写入失败不会自动重发（失败写入可能已到达总线），错误信息会给出已提交帧数，由调用方决定是否补发；
- `reset_device` 仅释放主机侧打开的句柄，不会重启或复位设备固件。

## 许可

BSD-3-Clause，详见 [LICENSE](./LICENSE)。
