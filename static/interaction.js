const el = (id) => document.getElementById(id);
const camera = el('gestureVideo');
const arm = el('gestureArm');
const toggle = el('gestureToggle');
const gestureStatus = el('gestureStatus');
const speakerForm = el('speakerForm');
const speakerSend = el('speakerSend');
const commandButton = el('voiceCommand');
const talkButton = el('petTalk');
const micStatus = el('micStatus');
let micMode = '';
let recorder;
let recordTimer;
let micStream;
let talkSocket;
let talkContext;
let talkCapture;
let micGeneration = 0;
let state = {};
let recognizer;
let stream;
let starting = false;
let speaking = false;
let gesture = '';
let heldSince = 0;
let lastVideoTime = -1;
let lastObservation = 0;
let fired = false;
let processing = false;
const actions = {
  Open_Palm: ['张掌', 'pause'],
  Thumb_Up: ['拇指向上', 'stand'],
  Thumb_Down: ['拇指向下', 'sit'],
};

async function post(path, data) {
  const rsp = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  const result = await rsp.json();
  if (!rsp.ok || !result.ok) throw new Error(result.error || '请求失败');
  return result;
}

function connected() { return state.connected && state.mode === 'official'; }

function updateControls() {
  arm.disabled = !stream || !connected();
  if (arm.disabled) arm.checked = false;
  speakerSend.disabled = speaking || Boolean(micMode) || !connected();
  commandButton.disabled = !connected() || speaking || Boolean(micMode && micMode !== 'command');
  talkButton.disabled = !connected() || speaking || Boolean(micMode && micMode !== 'talking' && micMode !== 'opening');
  commandButton.textContent = micMode === 'command' ? '说完了' : '语音指令';
  talkButton.textContent = ['talking', 'opening'].includes(micMode) ? '结束对讲' : '对宠物说话';
}

const events = new EventSource('/api/events');
events.addEventListener('state', (event) => {
  state = JSON.parse(event.data);
  if (!connected() && micMode) cancelMic();
  updateControls();
});
events.onerror = () => {
  state = {};
  if (micMode) cancelMic();
  updateControls();
};

speakerForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (speaking || !connected()) return;
  speaking = true;
  updateControls();
  el('speakerStatus').textContent = '正在合成并发送给 Beni…';
  try {
    const response = await post('/api/speaker', { text: el('speakerText').value });
    el('speakerStatus').textContent = response.message || '音频已发送，请以 Beni 实际出声为准';
  } catch (error) {
    el('speakerStatus').textContent = error.message;
  } finally {
    speaking = false;
    updateControls();
  }
});

function cancelMic() {
  ++micGeneration;
  clearTimeout(recordTimer);
  if (recorder?.state === 'recording') recorder.stop();
  recorder = null;
  if (talkCapture) {
    talkCapture.port.onmessage = null;
    talkCapture.disconnect();
    talkCapture = null;
  }
  talkSocket?.close();
  talkSocket = null;
  talkContext?.close().catch(() => {});
  talkContext = null;
  micStream?.getTracks().forEach((track) => track.stop());
  micStream = null;
  micMode = '';
  updateControls();
}

function parseVoiceCommand(transcript) {
  const phrase = transcript.toLowerCase().replace(/[\s。！？!?,，、]/g, '')
    .replace(/^(?:请)?(?:让)?beni[，,]?/, '').replace(/^请/, '');
  const direct = { 停下: 'pause', 停止: 'pause', 急停: 'pause', 起身: 'stand', 站起来: 'stand', 收纳: 'sit' };
  if (Object.hasOwn(direct, phrase)) return { action: direct[phrase] };
  const match = /^(前进|往前走|后退|往后走|左转|向左转|右转|向右转)(?:(半|一|二|两|三|[0-9]+(?:\.[0-9]+)?)秒)?$/.exec(phrase);
  if (!match) return null;
  const direction = { 前进: 'forward', 往前走: 'forward', 后退: 'backward', 往后走: 'backward',
    左转: 'left', 向左转: 'left', 右转: 'right', 向右转: 'right' }[match[1]];
  const seconds = match[2] ? ({ 半: 0.5, 一: 1, 二: 2, 两: 2, 三: 3 }[match[2]] ?? Number(match[2])) : 2;
  if (seconds < 0.1 || seconds > 3) return null;
  return { action: 'move', direction, duration_ms: Math.round(seconds * 1000) };
}

commandButton.onclick = async () => {
  if (micMode === 'command') {
    if (recorder?.state === 'recording') recorder.stop();
    else cancelMic();
    return;
  }
  if (micMode || speaking || !connected()) return;
  const generation = ++micGeneration;
  micMode = 'command';
  micStatus.textContent = '正在打开麦克风…';
  updateControls();
  try {
    const source = await navigator.mediaDevices.getUserMedia({ audio: true });
    if (generation !== micGeneration) {
      source.getTracks().forEach((track) => track.stop());
      return;
    }
    micStream = source;
    const chunks = [];
    const capture = new MediaRecorder(source);
    recorder = capture;
    capture.ondataavailable = ({ data }) => { if (data.size) chunks.push(data); };
    capture.onerror = () => {
      if (generation !== micGeneration) return;
      cancelMic();
      micStatus.textContent = '麦克风录音失败';
    };
    capture.onstop = async () => {
      if (generation !== micGeneration) return;
      clearTimeout(recordTimer);
      source.getTracks().forEach((track) => track.stop());
      micMode = 'sending';
      micStatus.textContent = '正在本机识别…';
      updateControls();
      try {
        const audio = new Blob(chunks, { type: capture.mimeType });
        const response = await fetch('/api/voice/recognize', { method: 'POST', body: audio,
          signal: AbortSignal.timeout(23000) });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || '识别失败');
        if (generation !== micGeneration || !connected() || document.hidden) return;
        const command = parseVoiceCommand(data.transcript);
        if (!command) {
          micStatus.textContent = data.transcript ? '未匹配指令：' + data.transcript : '没听清，请再说一次';
          return;
        }
        const result = await post('/api/browser-voice', command);
        if (generation === micGeneration) micStatus.textContent = data.transcript + ' · ' + (result.meaning || '已提交');
      } catch (error) {
        if (generation === micGeneration) micStatus.textContent = error.message;
      } finally {
        if (generation === micGeneration) cancelMic();
      }
    };
    capture.start();
    micStatus.textContent = '请说「前进一秒」或「起身」，说完再点一下';
    updateControls();
    recordTimer = setTimeout(() => { if (capture.state === 'recording') capture.stop(); }, 3500);
  } catch (error) {
    if (generation !== micGeneration) return;
    cancelMic();
    micStatus.textContent = error.name === 'NotAllowedError' ? '请允许浏览器使用麦克风' : error.message;
  }
};

talkButton.onclick = async () => {
  if (micMode === 'talking' || micMode === 'opening') {
    cancelMic();
    micStatus.textContent = '对讲已结束';
    return;
  }
  if (micMode || speaking || !connected()) return;
  if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext || !window.AudioWorkletNode) {
    micStatus.textContent = '请用支持麦克风的浏览器，通过本机地址或 HTTPS 打开中台';
    return;
  }

  const generation = ++micGeneration;
  const current = () => generation === micGeneration;
  micMode = 'opening';
  micStatus.textContent = '正在开启麦克风和 Beni 扬声器…';
  updateControls();
  try {
    const context = new AudioContext({ sampleRate: 48000 });
    talkContext = context;
    await context.resume();
    if (!current()) return;
    const source = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    if (!current()) {
      source.getTracks().forEach((track) => track.stop());
      return;
    }
    micStream = source;
    source.getAudioTracks()[0].addEventListener('ended', () => {
      if (!current()) return;
      cancelMic();
      micStatus.textContent = '麦克风已断开';
    });
    if (context.sampleRate !== 48000) throw new Error('当前浏览器无法以 48 kHz 采集对讲音频');
    await context.audioWorklet.addModule('/talk-capture.js');
    if (!current()) return;

    const url = new URL('/api/speaker/live', location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(url);
    talkSocket = socket;
    socket.onclose = (event) => {
      if (!current()) return;
      cancelMic();
      micStatus.textContent = event.reason || '对讲连接已断开';
    };
    socket.onmessage = ({ data }) => {
      if (!current() || data !== 'ready' || micMode !== 'opening') return;
      const capture = new AudioWorkletNode(context, 'talk-capture', {
        channelCount: 1, channelCountMode: 'explicit',
      });
      talkCapture = capture;
      capture.port.onmessage = ({ data: pcm }) => {
        if (socket.readyState === WebSocket.OPEN && socket.bufferedAmount < 9600) socket.send(pcm);
      };
      const mute = context.createGain();
      mute.gain.value = 0;
      context.createMediaStreamSource(source).connect(capture).connect(mute).connect(context.destination);
      micMode = 'talking';
      micStatus.textContent = '对讲中 · Beni 播放你的原声';
      updateControls();
    };
  } catch (error) {
    if (!current()) return;
    cancelMic();
    micStatus.textContent = error.name === 'NotAllowedError' ? '请允许浏览器使用麦克风' : error.message;
  }
};

function stopCamera() {
  stream?.getTracks().forEach((track) => track.stop());
  stream = null;
  camera.srcObject = null;
  camera.hidden = true;
  arm.checked = false;
  toggle.textContent = '开启识别';
  gesture = '';
  fired = false;
  lastVideoTime = -1;
  lastObservation = 0;
  updateControls();
}

async function detect(source) {
  if (stream !== source) return;
  if (camera.readyState >= 2 && camera.currentTime !== lastVideoTime && !document.hidden) {
    const now = performance.now();
    lastVideoTime = camera.currentTime;
    if (now - lastObservation > 700) {
      gesture = '';
      fired = false;
    }
    lastObservation = now;
    const result = recognizer.recognizeForVideo(camera, now).gestures[0]?.[0];
    const next = result?.score >= 0.65 && actions[result.categoryName] ? result.categoryName : '';
    if (next !== gesture) {
      gesture = next;
      heldSince = now;
      fired = false;
      gestureStatus.textContent = next
        ? actions[next][0] + (arm.checked ? ' · 保持约 0.8 秒' : ' · 勾选「控制 Beni」后发送')
        : '等待手势';
    }
    if (next && !fired && !processing && now - heldSince >= 800 && arm.checked && connected()) {
      fired = true;
      processing = true;
      try {
        const result = await post('/api/control', { action: actions[next][1] });
        gestureStatus.textContent = result.meaning || '动作已提交';
      } catch (error) {
        gestureStatus.textContent = error.message;
      } finally {
        processing = false;
      }
    }
  }
  if (stream === source) setTimeout(() => detect(source).catch(showCameraError), 110);
}

function showCameraError(error) {
  stopCamera();
  gestureStatus.textContent = error.message || '手势识别不可用';
}

arm.onchange = () => {
  heldSince = performance.now();
  fired = false;
  gesture = '';
  gestureStatus.textContent = arm.checked ? '已允许发送动作，请保持手势约 0.8 秒' : '仅识别手势';
};
toggle.onclick = async () => {
  if (starting) return;
  if (stream) {
    stopCamera();
    gestureStatus.textContent = '摄像头已关闭';
    return;
  }
  starting = true;
  toggle.disabled = true;
  gestureStatus.textContent = '正在加载手势模型…';
  try {
    if (!recognizer) {
      const base = '/vendor/gesture';
      const { FilesetResolver, GestureRecognizer } = await import(`${base}/vision_bundle.mjs`);
      recognizer = await GestureRecognizer.createFromOptions(await FilesetResolver.forVisionTasks(`${base}/wasm`), {
        baseOptions: { modelAssetPath: `${base}/gesture_recognizer.task` },
        runningMode: 'VIDEO',
        numHands: 1,
      });
    }
    stream = await navigator.mediaDevices.getUserMedia({ video: { width: 640, height: 480 }, audio: false });
    camera.srcObject = stream;
    camera.hidden = false;
    await camera.play();
    toggle.textContent = '关闭识别';
    gestureStatus.textContent = '等待手势';
    updateControls();
    await detect(stream);
  } catch (error) {
    showCameraError(error);
  } finally {
    starting = false;
    toggle.disabled = false;
  }
};
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (micMode) {
      cancelMic();
      micStatus.textContent = '页面已切到后台，麦克风已关闭';
    }
    arm.checked = false;
    gesture = '';
  }
});
window.addEventListener('pagehide', () => {
  cancelMic();
  stopCamera();
  events.close();
});
