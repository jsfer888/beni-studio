/* BENI CONTROL 前端逻辑：摇杆位域、SSE 状态、视频与控制交互 */

const $ = (id) => document.getElementById(id);

const ui = {
  linkChip: $('linkChip'), phaseText: $('phaseText'),
  robotIp: $('robotIp'), credentials: $('credentials'), credentialReport: $('credentialReport'),
  connectBtn: $('connectBtn'), disconnectBtn: $('disconnectBtn'), inspectBtn: $('inspectBtn'), probeBtn: $('probeBtn'),
  sessionId: $('sessionId'), batteryFill: $('batteryFill'), batteryText: $('batteryText'),
  robotState: $('robotState'),
  videoStage: $('videoStage'), videoFeed: $('videoFeed'), videoPlaceholder: $('videoPlaceholder'),
  videoBadge: $('videoBadge'), previewBtn: $('previewBtn'), snapshotBtn: $('snapshotBtn'),
  slamCaptureBtn: $('slamCaptureBtn'), slamCaptureStatus: $('slamCaptureStatus'),
  redBallBtn: $('redBallBtn'), redBallStatus: $('redBallStatus'), redBallBox: $('redBallBox'),
  hudSpeed: $('hudSpeed'), hudMode: $('hudMode'),
  drivePad: $('drivePad'), driveKnob: $('driveKnob'), driveReadout: $('driveReadout'),
  gimbalPad: $('gimbalPad'), gimbalKnob: $('gimbalKnob'), gimbalReadout: $('gimbalReadout'),
  controlState: $('controlState'),
  speedGear: $('speedGear'), navFlag: $('navFlag'),
  paramSelect: $('paramSelect'), paramRange: $('paramRange'), paramValue: $('paramValue'), paramRet: $('paramRet'),
  telemetry: {
    speed: $('telSpeed'), odom: $('telOdom'), obstacle: $('telObstacle'), pitch: $('telPitch'),
    gimbal: $('telGimbal'), roll: $('telRoll'), height: $('telHeight'), mode: $('telMode'),
  },
  hmsList: $('hmsList'), logList: $('logList'),
};

let state = {};
let currentMode = { mission_id: 1, sub_mode: 0 };

const stick = { forward: 1000, turn: 1000, yaw: 1000, pitch: 31, roll: 31, height: 16 };
const webControlSource = crypto.randomUUID();
let webFramePending = false;
let webActionPending = false;
const keys = new Set();

const PARAM_LIMITS = {
  1: [0, 8, 0.1], 2: [30, 250, 1], 3: [1, 3, 1],
  16: [0, 1, 0.01], 17: [0.01, 1, 0.005], 18: [0, 1, 1],
};

function toast(message, bad = false) {
  const el = $('toast');
  el.textContent = message;
  el.className = `toast show${bad ? ' bad' : ''}`;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { el.className = 'toast'; }, 2600);
}

async function post(url, body = {}) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.ok === false) {
    const error = new Error(data.error || `请求失败 ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function clamp(value, lo, hi) { return Math.max(lo, Math.min(hi, value)); }

function packBits(value, start, width, fieldValue) {
  const mask = (1n << BigInt(width)) - 1n;
  const shifted = mask << BigInt(start);
  return (value & ~shifted) | ((BigInt(fieldValue) & mask) << BigInt(start));
}

function buildBits() {
  let bits = 0n;
  bits = packBits(bits, 0, 11, clamp(Math.round(stick.forward), 0, 2000));
  bits = packBits(bits, 11, 11, clamp(Math.round(stick.turn), 0, 2000));
  bits = packBits(bits, 22, 11, clamp(Math.round(stick.yaw), 0, 2000));
  bits = packBits(bits, 33, 6, clamp(Math.round(stick.pitch), 0, 62));
  bits = packBits(bits, 39, 6, clamp(Math.round(stick.roll), 0, 62));
  bits = packBits(bits, 45, 5, clamp(Math.round(stick.height), 0, 31));
  return bits & 0xffffffffffffffffn;
}

// ---------------------------------------------------------------------------
// 摇杆
// ---------------------------------------------------------------------------

function moveKnob(pad, knob, nx, ny) {
  const radius = pad.clientWidth * 0.32;
  knob.style.transform = `translate(${nx * radius}px, ${ny * radius}px)`;
}

function setupJoystick(pad, knob, apply) {
  let dragging = false;
  const update = (event) => {
    const rect = pad.getBoundingClientRect();
    const nx = clamp((event.clientX - rect.left - rect.width / 2) / (rect.width / 2), -1, 1);
    const ny = clamp((event.clientY - rect.top - rect.height / 2) / (rect.height / 2), -1, 1);
    moveKnob(pad, knob, nx, ny);
    apply(nx, ny);
  };
  const reset = () => {
    dragging = false;
    moveKnob(pad, knob, 0, 0);
    apply(0, 0);
  };
  pad.addEventListener('pointerdown', (event) => {
    if (!controlEnabled()) { toast('请先建立连接', true); return; }
    dragging = true;
    pad.setPointerCapture(event.pointerId);
    update(event);
  });
  pad.addEventListener('pointermove', (event) => { if (dragging) update(event); });
  pad.addEventListener('pointerup', reset);
  pad.addEventListener('pointercancel', reset);
  pad.addEventListener('lostpointercapture', reset);
}

setupJoystick(ui.drivePad, ui.driveKnob, (nx, ny) => {
  stick.forward = Math.round(1000 - ny * 1000);
  stick.turn = Math.round(1000 + nx * 1000);
  ui.driveReadout.textContent = `F ${stick.forward} · T ${stick.turn}`;
});

setupJoystick(ui.gimbalPad, ui.gimbalKnob, (nx, ny) => {
  stick.yaw = Math.round(1000 + nx * 1000);
  stick.pitch = Math.round(31 - ny * 31);
  ui.gimbalReadout.textContent = `YAW ${stick.yaw} · P ${stick.pitch}`;
});

function controlEnabled() {
  return Boolean(state.connected);
}

let trackingHere = false;
let trackingPending = false;

function drawRedBall() {
  const tracking = state.red_ball;
  ui.redBallStatus.textContent = tracking?.reason || '等待真机图传';
  ui.redBallBtn.textContent = trackingHere ? '停止追踪' : '开始红球追踪';
  ui.redBallBtn.disabled = trackingPending || (!trackingHere &&
    (!controlEnabled() || !state.preview || state.mode !== 'official' || !tracking?.box));
  const box = tracking?.box;
  const { naturalWidth: width, naturalHeight: height } = ui.videoFeed;
  ui.redBallBox.hidden = !box || !state.preview || !width || !height;
  if (ui.redBallBox.hidden) return;
  const w = ui.videoStage.clientWidth;
  const h = ui.videoStage.clientHeight;
  const scale = Math.max(w / width, h / height);
  const [x, y, bw, bh] = box;
  Object.assign(ui.redBallBox.style, {
    left: `${(w - width * scale) / 2 + x * width * scale}px`,
    top: `${(h - height * scale) / 2 + y * height * scale}px`,
    width: `${bw * width * scale}px`, height: `${bh * height * scale}px`,
  });
}

function stopRedBall() {
  if (!trackingHere && !trackingPending) return;
  trackingHere = false;
  fetch('/api/red-ball', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
    body: JSON.stringify({ action: 'stop', source: webControlSource }),
  }).catch(() => {});
  drawRedBall();
}

ui.redBallBtn.addEventListener('click', async () => {
  if (trackingHere) { stopRedBall(); return; }
  if (!controlEnabled() || document.hidden || trackingPending) return;
  trackingPending = true;
  drawRedBall();
  try {
    await post('/api/red-ball', {
      action: 'start', source: webControlSource,
    });
    trackingHere = true;
    if (!controlEnabled() || document.hidden) stopRedBall();
  } catch (error) {
    toast(error.message, true);
  } finally {
    trackingPending = false;
    drawRedBall();
  }
});

let renewPending = false;
setInterval(async () => {
  if (!trackingHere || renewPending) return;
  if (!controlEnabled() || document.hidden) { stopRedBall(); return; }
  renewPending = true;
  try {
    const result = await post('/api/red-ball', { action: 'renew', source: webControlSource });
    if (!result.active) trackingHere = false;
  } catch {
    stopRedBall();
  } finally {
    renewPending = false;
    drawRedBall();
  }
}, 250);
document.addEventListener('visibilitychange', () => { if (document.hidden) stopRedBall(); });
window.addEventListener('pagehide', stopRedBall);
new ResizeObserver(drawRedBall).observe(ui.videoStage);
ui.videoFeed.addEventListener('load', drawRedBall);

function resetSticks() {
  stick.forward = 1000; stick.turn = 1000; stick.yaw = 1000; stick.pitch = 31;
  moveKnob(ui.drivePad, ui.driveKnob, 0, 0);
  moveKnob(ui.gimbalPad, ui.gimbalKnob, 0, 0);
  ui.driveReadout.textContent = 'F 1000 · T 1000';
  ui.gimbalReadout.textContent = 'YAW 1000 · P 31';
}

// ---------------------------------------------------------------------------
// 动作与键盘
// ---------------------------------------------------------------------------

async function triggerAction(action) {
  if (!controlEnabled()) { toast('请先连接机器人', true); return; }
  const commands = {
    'flip:1': 'flip_forward', 'flip:2': 'flip_backward',
    'flip:3': 'flip_left', 'flip:4': 'flip_right',
    third: 'third_person', pitchStick: 'pitch_stick', speedUp: 'gear_up', speedDown: 'gear_down',
    pause: state.scheduler?.paused ? 'resume' : 'pause',
  };
  const command = commands[action] || action;
  if (webActionPending && command !== 'pause') return;
  const ownsPending = !webActionPending;
  if (ownsPending) webActionPending = true;
  try {
    const result = await post('/api/control', { action: command });
    if (typeof result.gear === 'number') ui.speedGear.textContent = result.gear;
    if (typeof result.enabled === 'boolean') {
      document.querySelector(`[data-action="${action}"]`).classList.toggle('active', result.enabled);
    }
    toast(result.meaning, result.confirmed === false);
  } catch (error) {
    toast(error.message, true);
  } finally {
    if (ownsPending) webActionPending = false;
  }
}

document.querySelectorAll('.action-btn').forEach((button) => {
  button.addEventListener('click', () => triggerAction(button.dataset.action));
});

function handleKey(event, down) {
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;
  const key = event.key.toLowerCase();
  const mapping = {
    w: () => { stick.forward = down ? 2000 : 1000; },
    s: () => { stick.forward = down ? 0 : 1000; },
    a: () => { stick.turn = down ? 0 : 1000; },
    d: () => { stick.turn = down ? 2000 : 1000; },
    arrowleft: () => { stick.yaw = down ? 0 : 1000; },
    arrowright: () => { stick.yaw = down ? 2000 : 1000; },
    arrowup: () => { stick.pitch = down ? 62 : 31; },
    arrowdown: () => { stick.pitch = down ? 0 : 31; },
  };
  if (mapping[key]) {
    event.preventDefault();
    if (down) keys.add(key); else keys.delete(key);
    mapping[key]();
    ui.driveReadout.textContent = `F ${stick.forward} · T ${stick.turn}`;
    ui.gimbalReadout.textContent = `YAW ${stick.yaw} · P ${stick.pitch}`;
    const nxDrive = (stick.turn - 1000) / 1000;
    const nyDrive = (1000 - stick.forward) / 1000;
    const nxGimbal = (stick.yaw - 1000) / 1000;
    const nyGimbal = (31 - stick.pitch) / 31;
    moveKnob(ui.drivePad, ui.driveKnob, nxDrive, nyDrive);
    moveKnob(ui.gimbalPad, ui.gimbalKnob, nxGimbal, nyGimbal);
  }
  if (down && key === ' ' && !event.repeat) {
    event.preventDefault();
    triggerAction('jump');
  }
}
window.addEventListener('keydown', (event) => handleKey(event, true));
window.addEventListener('keyup', (event) => handleKey(event, false));

// 以 50 Hz 发送完整 64 位摇杆值
setInterval(() => {
  const enabled = controlEnabled();
  ui.controlState.textContent = enabled ? '控制就绪' : '等待连接';
  ui.controlState.className = `chip ${enabled ? 'chip-on' : 'chip-off'}`;
  document.querySelectorAll('.action-btn').forEach((b) => { b.disabled = !enabled; });

  if (!enabled) { resetSticks(); return; }

  if (webFramePending || webActionPending) return;
  webFramePending = true;
  post('/api/joystick', { bits: buildBits().toString(), follow_posture: true, source: webControlSource })
    .catch((error) => {
      if (error.status === 409) resetSticks();
    })
    .finally(() => { webFramePending = false; });
}, 20);

// ---------------------------------------------------------------------------
// 连接与凭据
// ---------------------------------------------------------------------------

ui.credentials.addEventListener('change', () => {
  try {
    const parsed = JSON.parse(ui.credentials.value);
    if (parsed.local_ip && !ui.robotIp.value.trim()) ui.robotIp.value = parsed.local_ip;
  } catch (_) { /* 用户可能还在输入 */ }
});

$('credFile').addEventListener('change', async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  try {
    const text = await file.text();
    const parsed = JSON.parse(text);
    ui.credentials.value = JSON.stringify(parsed, null, 2);
    if (parsed.local_ip && !ui.robotIp.value.trim()) ui.robotIp.value = parsed.local_ip;
    toast(`已载入 ${file.name}`);
  } catch (error) {
    toast('凭据文件不是有效的 JSON', true);
  }
});

ui.inspectBtn.addEventListener('click', async () => {
  try {
    const credentials = JSON.parse(ui.credentials.value);
    const { report } = await post('/api/credentials/inspect', { credentials });
    const rows = [
      `<div>SN：<b>${escapeHtml(report.sn || '—')}</b>　局域网 IP：<b>${escapeHtml(report.local_ip || '—')}</b></div>`,
      `<div>pair_id：<code>${escapeHtml(report.pair_id_preview || '—')}</code></div>`,
      `<div>私钥/设备公钥：<span class="${report.has_private_key && report.has_device_public_key ? 'ok' : 'bad'}">${report.has_private_key && report.has_device_public_key ? '齐全' : '缺失'}</span></div>`,
      `<div>外部 PSK：<span class="${report.psk_ready ? 'ok' : 'bad'}">${report.psk_ready ? '派生成功' : '未就绪'}</span> ${report.psk_fingerprint ? `指纹 ${report.psk_fingerprint}` : ''}</div>`,
    ];
    if (report.warning) rows.push(`<div class="bad">${escapeHtml(report.warning)}</div>`);
    ui.credentialReport.innerHTML = rows.join('');
    ui.credentialReport.classList.add('show');
  } catch (error) {
    toast(error.message, true);
  }
});

ui.probeBtn.addEventListener('click', async () => {
  const ip = ui.robotIp.value.trim();
  if (!ip) { toast('请先填写机器人局域网 IP', true); return; }
  ui.probeBtn.disabled = true;
  try {
    const { probe } = await post('/api/probe', { ip });
    const stateMap = { open: '可达', refused: '拒绝连接', timeout: '超时', error: '错误' };
    const cls = probe.ok ? 'ok' : 'bad';
    const rows = [
      `<div>机器人 <b>${escapeHtml(probe.ip)}</b> 的 TCP <b>${probe.port}</b>：<span class="${cls}">${stateMap[probe.tcp] || probe.tcp}${probe.tcp_ms != null ? ` (${probe.tcp_ms}ms)` : ''}</span></div>`,
      `<div class="${cls}">${escapeHtml(probe.hint)}</div>`,
    ];
    ui.credentialReport.innerHTML = rows.join('');
    ui.credentialReport.classList.add('show');
  } catch (error) {
    toast(error.message, true);
  } finally {
    ui.probeBtn.disabled = false;
  }
});

ui.connectBtn.addEventListener('click', async () => {
  const ip = ui.robotIp.value.trim();
  if (!ip) { toast('请先填写机器人局域网 IP', true); return; }
  let credentials = {};
  if (ui.credentials.value.trim()) {
    try { credentials = JSON.parse(ui.credentials.value); }
    catch (error) { toast('凭据 JSON 格式有误', true); return; }
  }
  if (!credentials?.private_key) {
    toast('请载入 Beni SDK 凭据 JSON', true);
    return;
  }
  try {
    ui.connectBtn.disabled = true;
    await post('/api/connect', { mode: 'official', ip, credentials });
    $('deviceSettings').close();
    toast('Beni 已连接，可开启预览');
    ui.disconnectBtn.disabled = false;
  } catch (error) {
    toast(error.message, true);
  } finally {
    ui.connectBtn.disabled = false;
  }
});

ui.disconnectBtn.addEventListener('click', async () => {
  try {
    await post('/api/disconnect');
    ui.disconnectBtn.disabled = true;
    resetSticks();
    toast('会话已断开');
  } catch (error) { toast(error.message, true); }
});

// ---------------------------------------------------------------------------
// 预览与截图
// ---------------------------------------------------------------------------

ui.previewBtn.addEventListener('click', async () => {
  if (!state.connected) { toast('请先建立连接', true); return; }
  try {
    const next = !state.preview;
    await post('/api/preview', { enabled: next });
    toast(next ? '已发送预览开启请求' : '已关闭预览');
  } catch (error) { toast(error.message, true); }
});

ui.snapshotBtn.addEventListener('click', () => {
  const canvas = document.createElement('canvas');
  canvas.width = ui.videoFeed.naturalWidth || 480;
  canvas.height = ui.videoFeed.naturalHeight || 270;
  canvas.getContext('2d').drawImage(ui.videoFeed, 0, 0, canvas.width, canvas.height);
  const link = document.createElement('a');
  link.href = canvas.toDataURL('image/png');
  link.download = `beni-frame-${Date.now()}.png`;
  link.click();
  toast('已保存当前帧');
});

ui.slamCaptureBtn.addEventListener('click', async () => {
  try {
    await post('/api/slam/capture', { enabled: !state.slam_capture?.active });
  } catch (error) { toast(error.message, true); }
});

// ---------------------------------------------------------------------------
// 模式与参数
// ---------------------------------------------------------------------------

document.querySelectorAll('.mode-btn').forEach((button) => {
  button.addEventListener('click', () => {
    document.querySelectorAll('.mode-btn').forEach((b) => b.classList.toggle('active', b === button));
    currentMode = { mission_id: Number(button.dataset.modeId), sub_mode: Number(button.dataset.sub) };
    $('manualOptions').classList.toggle('hidden', !(currentMode.mission_id === 1 && currentMode.sub_mode === 0));
    $('followOptions').classList.toggle('hidden', !(currentMode.mission_id === 1 && currentMode.sub_mode === 2));
  });
});

$('applyMode').addEventListener('click', async () => {
  if (!state.connected) { toast('请先建立连接', true); return; }
  const body = { ...currentMode };
  if (currentMode.mission_id === 1 && currentMode.sub_mode === 0) {
    body.drive_mode = Number($('driveMode').value);
    body.orientation = Number($('orientation').value);
  }
  if (currentMode.mission_id === 1 && currentMode.sub_mode === 2) {
    body.follow_style = Number($('followStyle').value);
    body.follow_distance = Number($('followDistance').value);
  }
  try {
    await post('/api/mission', body);
    toast('模式请求已发送，请等待回执并核对调度状态');
  } catch (error) { toast(error.message, true); }
});

function syncParamRange() {
  const id = Number(ui.paramSelect.value);
  const [lo, hi, step] = PARAM_LIMITS[id];
  ui.paramRange.min = lo; ui.paramRange.max = hi; ui.paramRange.step = step;
  ui.paramValue.min = lo; ui.paramValue.max = hi; ui.paramValue.step = step;
  const current = state.parameters && state.parameters[String(id)];
  const value = current !== undefined ? current : lo;
  ui.paramRange.value = value;
  ui.paramValue.value = value;
}
ui.paramSelect.addEventListener('change', syncParamRange);
ui.paramRange.addEventListener('input', () => { ui.paramValue.value = ui.paramRange.value; });
ui.paramValue.addEventListener('input', () => { ui.paramRange.value = ui.paramValue.value; });

$('queryParam').addEventListener('click', async () => {
  if (!state.connected) { toast('请先建立连接', true); return; }
  try {
    const { result } = await post('/api/parameter', { action: 'query', param_id: Number(ui.paramSelect.value) });
    ui.paramRet.textContent = `ret=${result.ret_code}`;
    if (result.param_value !== undefined) {
      ui.paramRange.value = result.param_value;
      ui.paramValue.value = result.param_value;
    }
  } catch (error) { toast(error.message, true); }
});

$('updateParam').addEventListener('click', async () => {
  if (!state.connected) { toast('请先建立连接', true); return; }
  try {
    const { result } = await post('/api/parameter', {
      action: 'update', param_id: Number(ui.paramSelect.value), value: Number(ui.paramValue.value),
    });
    ui.paramRet.textContent = `ret=${result.ret_code}`;
    toast('参数写入完成，建议再次查询确认');
  } catch (error) { toast(error.message, true); }
});

$('hmsBtn').addEventListener('click', async () => {
  if (!state.connected) { toast('请先建立连接', true); return; }
  try { await post('/api/hms'); toast('HMS 快照已刷新'); }
  catch (error) { toast(error.message, true); }
});

$('clearLog').addEventListener('click', () => { logs = []; lastLogSeq = 0; ui.logList.innerHTML = ''; });
$('helpBtn').addEventListener('click', () => $('helpDialog').showModal());
$('closeHelp').addEventListener('click', () => $('helpDialog').close());

// ---------------------------------------------------------------------------
// 状态渲染
// ---------------------------------------------------------------------------

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[char]));
}

function applyState(next) {
  const wasPreview = Boolean(state.preview && state.connected && state.mode === 'official');
  state = next.mode === 'official' ? next : { ...next, connected: false, preview: false };
  next = state;
  drawRedBall();
  const connected = Boolean(next.connected);
  $('cameraLink').textContent = connected ? '已连接' : next.phase === 'connecting' ? '连接中…' : '未连接';
  ui.linkChip.classList.toggle('online', connected);
  ui.phaseText.textContent = $('cameraLink').textContent;
  ui.sessionId.textContent = connected ? next.session_id || '—' : '—';
  ui.disconnectBtn.disabled = !connected;

  const scheduler = next.scheduler;
  const battery = next.battery;
  const hasBattery = connected && Number.isFinite(battery) && (Boolean(next.power) || battery > 0);
  $('cameraBattery').hidden = !hasBattery;
  ui.batteryFill.style.width = hasBattery ? `${clamp(battery, 0, 100)}%` : '0%';
  ui.batteryText.textContent = hasBattery ? `${Math.round(battery)}%` : '—';
  $('cameraBody').hidden = !connected || !next.robot_state || next.robot_state === '未连接';
  ui.robotState.textContent = next.robot_state === 'Active' ? '活动'
    : next.robot_state === 'Released' ? '已释放' : next.robot_state || '—';
  $('pauseBadge').hidden = !(connected && scheduler?.paused);
  document.querySelector('[data-action="pause"]').classList.toggle('active', connected && Boolean(scheduler?.paused));
  const dockLabel = next.power?.charging ? '正在充电'
    : next.power?.input_present ? '已供电'
    : scheduler?.mode === 3 && scheduler?.sub_mode === 2 ? '回基站模式' : '';
  $('dockBadge').hidden = !connected || !dockLabel;
  $('dockStatus').textContent = dockLabel;

  Object.entries(next.link || {}).forEach(([key, value]) => {
    const item = document.querySelector(`[data-link="${key}"]`);
    if (!item) return;
    item.classList.toggle('on', Boolean(value));
    item.querySelector('b').textContent = value ? 'ONLINE' : '待机';
  });

  const preview = Boolean(next.preview);
  if (preview && !wasPreview) ui.videoFeed.src = `/api/video?t=${Date.now()}`;
  if (!preview && wasPreview) ui.videoFeed.removeAttribute('src');
  ui.previewBtn.disabled = !connected;
  ui.snapshotBtn.disabled = !preview;
  $('openConnection').hidden = connected;
  $('openPreview').hidden = !connected || preview;
  $('previewHint').textContent = connected ? '开启图传，看看它在做什么。' : '连接 Beni，看看家里的小伙伴。';
  ui.videoBadge.textContent = preview ? '预览中' : '预览关闭';
  ui.videoBadge.className = `chip ${preview ? 'chip-on' : 'chip-off'}`;
  ui.previewBtn.textContent = preview ? '关闭预览' : '开启预览';
  const capture = next.slam_capture;
  ui.slamCaptureBtn.textContent = capture?.active ? '停止录制' : capture?.finalizing ? '正在保存' : '录制 SLAM';
  ui.slamCaptureBtn.disabled = Boolean(capture?.finalizing ||
    (!capture?.active && (!next.connected || !preview || next.mode !== 'official')));
  ui.slamCaptureStatus.hidden = !capture;
  ui.slamCaptureStatus.textContent = !capture ? '' : capture.error ||
    `${capture.active || capture.finalizing ? '录制目录' : '已保存至'} slam-recordings/${capture.folder} · ${capture.frames} 帧 · 写入丢帧 ${capture.dropped}`;
  ui.videoStage.classList.toggle('live', preview);
  ui.videoPlaceholder.classList.toggle('hidden', preview);
  ui.videoFeed.style.visibility = preview ? 'visible' : 'hidden';

  ui.hudSpeed.textContent = `${Number(next.velocity || 0).toFixed(2)} m/s`;
  const schedulerLabel = next.scheduler?.label || '未连接';
  ui.hudMode.textContent = next.scheduler?.ego_active ? `${schedulerLabel} · 自主互动中` : schedulerLabel;
  ui.telemetry.speed.textContent = `${Number(next.velocity || 0).toFixed(2)} m/s`;
  ui.telemetry.odom.textContent = `${Number(next.trip_odom || 0).toFixed(2)} m`;
  ui.telemetry.obstacle.textContent = next.obstacle_distance === null || next.obstacle_distance === undefined
    ? '—' : `${next.obstacle_distance} cm`;
  ui.telemetry.pitch.textContent = `${Number(next.pitch || 0).toFixed(1)}°`;
  ui.telemetry.gimbal.textContent = `${Number(next.gimbal || 0).toFixed(1)}°`;
  ui.telemetry.roll.textContent = `${Number(next.roll || 0).toFixed(1)}°`;
  ui.telemetry.height.textContent = `${Number(next.height || 0).toFixed(1)} cm`;
  ui.telemetry.mode.textContent = next.scheduler?.ego_active ? `${schedulerLabel} · 自主互动中` : next.scheduler?.label || '—';

  if (next.hms && next.hms.length) {
    ui.hmsList.innerHTML = next.hms.map((fault) => (
      `<div class="hms-item"><span>模块 ${fault.module_id} / 故障 ${fault.fault_code}</span><b>等级 ${fault.severity ?? '—'}</b></div>`
    )).join('');
  } else {
    ui.hmsList.innerHTML = '<div class="hms-empty">无活跃故障</div>';
  }
}

let lastLogSeq = 0;
function appendLogs(entries) {
  entries.forEach((entry) => {
    // 回放的历史和实时推送可能有重叠，用服务端 seq 去重
    if (entry.seq && entry.seq <= lastLogSeq) return;
    if (entry.seq) lastLogSeq = entry.seq;
    logs.push(entry);
    if (logs.length > 200) logs.shift();
  });
  ui.logList.innerHTML = logs.map((entry) => (
    `<div class="log-line"><span class="log-time">${escapeHtml(entry.time)}</span>` +
    `<span class="log-level ${escapeHtml(entry.level)}">${escapeHtml(entry.level.toUpperCase())}</span>` +
    `<span class="log-msg">${escapeHtml(entry.message)}</span></div>`
  )).join('');
  ui.logList.scrollTop = ui.logList.scrollHeight;
}

const eventSource = new EventSource('/api/events');
eventSource.addEventListener('state', (event) => applyState(JSON.parse(event.data)));
eventSource.addEventListener('logs', (event) => appendLogs(JSON.parse(event.data)));
eventSource.addEventListener('error', () => {
  applyState({});
  $('cameraLink').textContent = '控制台离线';
});

$('settingsBtn').addEventListener('click', () => $('deviceSettings').showModal());
$('closeSettings').addEventListener('click', () => $('deviceSettings').close());
$('openConnection').addEventListener('click', () => $('deviceSettings').showModal());
$('openPreview').addEventListener('click', () => ui.previewBtn.click());

syncParamRange();
