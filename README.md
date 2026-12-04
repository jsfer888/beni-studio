# Beni Studio · 宠物陪伴

Beni Studio 把 Beni 的实时图传、驾驶和扬声器放进一个网页。打开「看看家里」，用 Beni 的视角看看宠物，再点「对宠物说话」，让它听见你的原声。

| 功能 | 怎么用 |
| --- | --- |
| 看看家里 | 连接 Beni 后开启预览。图传内显示连接、电量、机身与供电状态。 |
| 对宠物说话 | 浏览器采集麦克风音频，中台将 20 ms 音频帧编码成 Opus，经 Beni SDK 单向外放。也可输入文字让 Beni 播报。 |
| 驾驶与互动 | 使用摇杆或键盘驾驶。语音指令支持短时方向移动、起身、收纳和停止。手势控制支持张掌暂停及拇指上下控制姿态。 |
| 模式与参数 | 在首页切换手动、聚焦、跟随和宠物模式。运行参数可以查询和写入。 |

## 本地运行

准备 Windows、官方 Python 3.13 或更新版本，以及与电脑同网的 Beni。真机认证所用的 Python 需要支持 TLS 外部 PSK。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py
```

1. 打开 [本地中台](http://127.0.0.1:8765/)。
2. 在 Beni App 启用 SDK 并导出配对 JSON。在中台的「连接与设置」中载入该文件，填写 Beni 当前的局域网 IP，再点击「建立连接」。
3. 开启实时图传。对讲需要浏览器麦克风权限，中文语音指令需要浏览器支持 Web Speech API。手势识别使用浏览器摄像头，并从 CDN 加载 MediaPipe 模型。
4. 文字播报使用 Windows `System.Speech` 和 PATH 中的 FFmpeg。原声对讲由 PyAV 编码。

中台默认监听本机回环地址。异地使用需要另行配置带身份验证的私有接入、HTTPS 和 WebSocket 转发。配对 JSON 在本地载入，请勿提交到 GitHub。

## 验证与演示

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

本机测试覆盖连接协商、语音控制仲裁和红球识别。浏览器原声对讲已验证能在会话期间发送 SDK 音频帧，实际声音与延迟需要连真机验证。

「回基站对接」发送 Beni SDK 的回基站模式请求。能否自动驶入充电坞并充电需现场验证，自定义二维码定位仍处于方案阶段。

投稿录像可以按 [演示步骤](DEMO.md) 拍摄。

## 参考

- [Mondo Robotics Beni SDK 协议](https://github.com/Mondo-Robotics/Beni-SDK/blob/main/docs/protocol-reference.md)
- 离线封面为 [Unsplash 宠物照片](https://images.unsplash.com/photo-1543466835-00a7907e9de1)，按 [Unsplash License](https://unsplash.com/license) 使用。
