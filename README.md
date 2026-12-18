# HScanT MCP Server

HScanT 的本地 MCP（Model Context Protocol）服务，通过 stdio JSON-RPC 2.0 让 AI 助手或 MCP 客户端枚举 HScanT 设备、打开通道并收发经典 CAN / CAN FD 帧。

服务在主机侧自动识别 HScanT 当前 USB 协议模式并选择对应后端，不要求固件远程切换模式。

## 文档

完整使用指南（环境要求、工具参数、各平台后端说明、注意事项等）请查看 HScanT 文档站：

- <https://hscant.cherry-embedded.org/software/MCP_usage_guide/>

## 特性

- 自动识别设备当前 USB 协议模式并选择对应后端（Windows WinUSB gs_usb、Linux SocketCAN、全平台 SLCAN）；
- 支持枚举多台设备并按设备 ID 选择目标设备；
- 支持经典 CAN 与 CAN FD（BRS、扩展帧、远程帧、最长 64 字节）；
- 支持只听模式、120Ω 终端电阻控制、通道状态与收发统计查询；
- `send_frame` 默认禁用，需显式传入 `--allow-tx` 开启；
- MCP stdio 协议仅使用 Python 标准库实现，无需安装官方 `mcp` 包；仅 SLCAN 后端需要 `pyserial`。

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

# 允许发送 CAN 帧（启用 send_frame 工具）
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
| `send_frame` | 发送经典 CAN / CAN FD 帧（需 `--allow-tx`） |
| `capture_frames` | 返回自上次采集以来收到的帧与统计 |
| `get_status` | 查询通道配置与收发统计 |
| `set_termination` | 设置通道 120Ω 终端电阻开关 |
| `reset_device` | 释放 MCP 持有的设备句柄 |

完整参数与限制以文档站为准。

## 安全提示

- `send_frame` 默认关闭，必须显式以 `--allow-tx` 启动服务后才会启用，避免误发总线帧；
- `reset_device` 仅释放主机侧打开的句柄，不会重启或复位设备固件。

## 许可

BSD-3-Clause，详见 [LICENSE](./LICENSE)。
