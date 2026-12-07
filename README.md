# Beni Studio · 宠物陪伴

Beni Studio 把 Beni 的实时图传、驾驶和扬声器放进一个网页。打开「看看家里」，用 Beni 的视角看看宠物，再点「对宠物说话」，让它听见你的原声。

| 功能 | 怎么用 |
| --- | --- |
| 看看家里 | 连接 Beni 后开启预览。图传内显示连接、电量、机身与供电状态。 |
| 对宠物说话 | 浏览器采集麦克风音频，中台将 20 ms 音频帧编码成 Opus，经 Beni SDK 单向外放。也可输入文字让 Beni 播报。 |
| 驾驶与互动 | 使用摇杆或键盘驾驶。语音指令支持短时方向移动、起身、收纳和停止。手势控制支持张掌暂停及拇指上下控制姿态。 |
| 模式与参数 | 在首页切换手动、聚焦、跟随和宠物模式。运行参数可以查询和写入。 |
| 画质与双目 | 主摄可切换流畅、高清、原尺寸。连接前勾选「双目实验」可接收左右眼画面、点选匹配并录制双目及传感器数据。 |
| 实时姿态 | 打开「实时姿态」查看机身 IMU 和七个关节角度驱动的示意模型。 |

## 本地运行

准备 Windows、官方 Python 3.13 或更新版本，以及与电脑同网的 Beni。真机认证所用的 Python 需要支持 TLS 外部 PSK。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py
```

1. 打开 [本地中台](http://127.0.0.1:8765/)。
2. 在 Beni App 启用 SDK 并导出配对 JSON。在中台的「连接与设置」中载入该文件，填写 Beni 当前的局域网 IP，再点击「建立连接」。
3. 开启实时图传。允许浏览器使用麦克风后，可开启原声对讲，或点「语音指令」录音、点「说完了」提交。语音指令使用 Windows `System.Speech` 的中文识别器和 PATH 中的 FFmpeg。
4. 手势识别使用本地 MediaPipe 模型。展开「手势动作」，开启摄像头并勾选「控制 Beni」，保持约 0.8 秒。张掌暂停，拇指向上起身，拇指向下收纳。
5. 文字播报依赖 Windows `System.Speech` 与 FFmpeg，原声对讲由 PyAV 编码。

双目测距依赖固件开放双目媒体轨。点左眼画面得到匹配点和视差，确认上下偏差较小后，通过卷尺实测一个参考点来估算距离。距离精度需要实际标定验证。

中台默认监听本机回环地址。异地使用需要另行配置带身份验证的私有接入、HTTPS 和 WebSocket 转发。配对 JSON 在本地载入，请勿提交到 GitHub。

## 验证与演示

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

本机测试覆盖连接协商、语音控制仲裁、双目匹配和时间戳录制。实际对讲延迟、双目距离精度和姿态模型的关节零位以真机验证为准。

「回基站对接」发送 Beni SDK 的回基站模式请求。能否自动驶入充电坞并充电需现场验证，自定义二维码定位仍处于方案阶段。

## 参考

- [Mondo Robotics Beni SDK 协议](https://github.com/Mondo-Robotics/Beni-SDK/blob/main/docs/protocol-reference.md)
- 离线封面为 [Unsplash 宠物照片](https://images.unsplash.com/photo-1543466835-00a7907e9de1)，按 [Unsplash License](https://unsplash.com/license) 使用。
