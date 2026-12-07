const byId = (id) => document.getElementById(id);
const panel = byId('stereoPanel');
const open = byId('stereoOpen');
const preview = byId('stereoPreview');
const record = byId('stereoRecord');
const status = byId('stereoStatus');
const result = byId('stereoResult');
const eyes = byId('stereoEyes');
const left = byId('stereoLeft');
const right = byId('stereoRight');
const calibrate = byId('stereoCalibrate');
let state = {};
let displayed = null;
let disparity = null;
let scale = null;
let measurement = 0;
let markers = null;

function drawMarkers() {
  if (!markers || performance.now() > markers.expires) return;
  for (const [canvas, x, y] of markers.points) {
    const context = canvas.getContext('2d');
    context.strokeStyle = '#ffb54e';
    context.lineWidth = 3;
    context.strokeRect(x - 8, y - 8, 16, 16);
  }
}
let busy = false;
let timer;
let generation = 0;

async function post(path, body) {
  const response = await fetch(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok || !data.ok) throw new Error(data.error || '请求失败');
  return data;
}

function render() {
  const available = state.connected && state.stereo_available;
  const capture = state.slam_capture;
  preview.disabled = busy || !available;
  preview.textContent = state.stereo_preview ? '关闭双目' : '开启双目';
  record.disabled = busy || !state.stereo_preview || capture?.finalizing || (capture?.active && !capture.stereo);
  record.textContent = capture?.active && capture.stereo ? '停止录制' : '录制双目与传感器';
  status.textContent = capture?.stereo && (capture.active || capture.finalizing || capture.frames || capture.error)
    ? (capture.error || `录制目录 slam-recordings/${capture.folder} · ${capture.frames} 帧 · ${capture.sensor_batches} 批传感器 · 丢弃 ${capture.dropped}`)
    : !available ? '在「连接与设置」勾选双目实验后建立连接。' : state.stereo_preview ? '双目已开启' : '双目已就绪';
  if (state.stereo_preview && !panel.hidden && timer === undefined) {
    timer = setTimeout(poll, 0);
  } else if (!state.stereo_preview || panel.hidden) {
    clearTimeout(timer);
    timer = undefined;
    generation++;
    displayed = null;
    markers = null;
    eyes.hidden = true;
  }
}

async function poll() {
  const requestGeneration = generation;
  try {
    const response = await fetch('/api/stereo/frame', { signal: AbortSignal.timeout(1500) });
    if (response.status === 200) {
      const image = await createImageBitmap(await response.blob());
      try {
        if (requestGeneration !== generation) return;
        left.getContext('2d').drawImage(image, 0, 0, 640, 480, 0, 0, 640, 480);
        right.getContext('2d').drawImage(image, 0, 480, 640, 480, 0, 0, 640, 480);
        drawMarkers();
        displayed = Number(response.headers.get('X-Beni-Frame'));
        eyes.hidden = false;
      } finally { image.close(); }
    } else if (requestGeneration === generation) {
      displayed = null;
      eyes.hidden = true;
    }
  } catch {
    if (requestGeneration === generation) {
      displayed = null;
      eyes.hidden = true;
    }
  } finally {
    if (requestGeneration === generation) timer = setTimeout(poll, 125);
  }
}

const events = new EventSource('/api/events');
events.addEventListener('state', ({ data }) => {
  const next = JSON.parse(data);
  if (next.session_id !== state.session_id) {
    scale = disparity = null;
    calibrate.disabled = true;
    result.textContent = '';
    generation++;
    clearTimeout(timer);
    timer = undefined;
    displayed = null;
    eyes.hidden = true;
  }
  state = next;
  render();
});
events.onerror = () => {
  state = {};
  scale = disparity = null;
  calibrate.disabled = true;
  render();
};

open.onclick = () => {
  panel.hidden = !panel.hidden;
  open.setAttribute('aria-expanded', String(!panel.hidden));
  render();
};

async function command(path, body) {
  busy = true;
  render();
  result.textContent = '';
  try { await post(path, body); }
  catch (error) { result.textContent = error.message; }
  finally { busy = false; render(); }
}

preview.onclick = () => command('/api/stereo/preview', { enabled: !state.stereo_preview });
record.onclick = () => command('/api/slam/capture', { enabled: !state.slam_capture?.active, stereo: true });

left.onclick = async (event) => {
  if (!displayed) return;
  const box = left.getBoundingClientRect();
  const frame = displayed;
  const session = state.session_id;
  const request = ++measurement;
  markers = null;
  const x = Math.floor((event.clientX - box.left) * left.width / box.width);
  const y = Math.floor((event.clientY - box.top) * left.height / box.height);
  disparity = null;
  calibrate.disabled = true;
  try {
    const data = await post('/api/stereo/measure', {
      frame, x, y,
    });
    if (session !== state.session_id || request !== measurement) return;
    const offset = Math.abs(data.vertical_px);
    disparity = offset <= 2 ? data.disparity_px : null;
    calibrate.disabled = disparity === null;
    const detail = `视差 ${data.disparity_px.toFixed(1)} px · 上下偏差 ${offset} px`;
    result.textContent = disparity === null ? detail + ' · 双目需校正后再估算距离'
      : scale === null ? detail : `估算距离 ${(scale / disparity).toFixed(2)} 米 · ${detail}`;
    markers = { points: [[left, x, y], [right, data.right_x, data.right_y]], expires: performance.now() + 700 };
    drawMarkers();
  } catch (error) {
    if (session === state.session_id && request === measurement) result.textContent = error.message;
  }
};

calibrate.onclick = () => {
  const distance = byId('stereoReference').valueAsNumber;
  if (!(distance >= 0.1 && distance <= 10) || !disparity) {
    result.textContent = '请先点一个已知距离的物体，再填写 0.1～10 米的实测距离。';
    return;
  }
  scale = distance * disparity;
  result.textContent = `已用 ${distance} 米校准，可以点其他物体估算距离。`;
};
