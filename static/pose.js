const get = (id) => document.getElementById(id);
const open = get('poseOpen');
const panel = get('posePanel');
const view = get('poseView');
const status = get('poseStatus');
const orbit = get('poseOrbit');
const names = ['左髋', '左膝', '左轮', '右髋', '右膝', '右轮', '云台'];
const degrees = (radians) => radians * 180 / Math.PI;

function part(parent, className) {
  const node = document.createElement('div');
  node.className = className;
  parent.append(node);
  return node;
}

function box(parent, className) {
  const node = part(parent, `pose-box ${className}`);
  for (const direction of ['front', 'back', 'left', 'right', 'top', 'bottom']) {
    part(node, `pose-face pose-${direction}`);
  }
  return node;
}

const body = part(view, 'pose-body');
box(body, 'pose-shell');
const gimbal = part(body, 'pose-gimbal');
box(gimbal, 'pose-camera');
const pivots = ['left', 'right'].flatMap((side) => {
  const hip = part(body, `pose-hip pose-side-${side}`);
  box(hip, 'pose-upper');
  const knee = part(hip, 'pose-knee');
  box(knee, 'pose-lower');
  const wheel = part(knee, 'pose-wheel-pivot');
  box(wheel, 'pose-wheel');
  return [hip, knee, wheel];
});
pivots.push(gimbal);

const readouts = names.map((name) => {
  const cell = part(get('poseReadout'), 'pose-reading');
  const label = document.createElement('span');
  label.textContent = name;
  const value = document.createElement('strong');
  cell.append(label, value);
  return value;
});

let timer;
let generation = 0;
let session;
let lastBatch;

function attitude(sample) {
  if (!sample?.online || !sample.angles?.every(Number.isFinite)) return '';
  const [roll, pitch, yaw] = sample.angles.map(degrees);
  return `rotateY(${yaw}deg) rotateZ(${roll}deg) rotateX(${pitch}deg)`;
}

function render(batch) {
  const sample = batch?.joints?.at(-1);
  for (const [index, pivot] of pivots.entries()) {
    const value = sample?.angles?.[index];
    const online = Number.isFinite(value) && Boolean(sample.online_mask & (1 << index));
    const angle = online ? degrees(value) : 0;
    pivot.style.setProperty('--joint', `${angle}deg`);
    readouts[index].textContent = online ? `${angle.toFixed(1)}°` : '—';
  }
  body.style.transform = attitude(batch?.body_imu?.at(-1));
  lastBatch = batch?.batch_seq;
}

async function poll(run) {
  try {
    const response = await fetch('/api/pose', { signal: AbortSignal.timeout(1500) });
    if (!response.ok) throw new Error('姿态接口暂不可用');
    const data = await response.json();
    if (run !== generation) return;
    if (session !== data.session) {
      session = data.session;
      render(null);
    }
    if (!data.pose || data.pose.batch_seq !== lastBatch) render(data.pose);
    status.textContent = !data.connected ? '等待真机连接'
      : data.pose ? '正在接收姿态数据' : '等待新版固件的传感器推送';
  } catch {
    if (run === generation) {
      render(null);
      status.textContent = '姿态接口暂不可用';
    }
  } finally {
    if (run === generation) timer = setTimeout(() => poll(run), 40);
  }
}

function setOrbit() {
  view.style.setProperty('--orbit', `${orbit.valueAsNumber}deg`);
}

orbit.addEventListener('input', setOrbit);
setOrbit();
render(null);
open.addEventListener('click', () => {
  panel.hidden = !panel.hidden;
  open.setAttribute('aria-expanded', String(!panel.hidden));
  generation++;
  clearTimeout(timer);
  if (!panel.hidden) {
    render(null);
    poll(generation);
  }
});
