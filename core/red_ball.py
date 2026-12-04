"""Detect a red target in decoded frames and steer through the shared control lock."""

from collections import deque
import time

from . import protocol

FRAME_TIMEOUT = 0.35
LEASE_TIMEOUT = 1.0


def detect_ball(image):
    """Return a normalized box for the largest compact red region."""
    from PIL import Image

    small = image.copy()
    small.thumbnail((160, 120), Image.Resampling.BILINEAR)
    width, height = small.size
    mask = bytearray(
        (hue <= 10 or hue >= 245) and saturation >= 115 and value >= 75
        for hue, saturation, value in small.convert("HSV").get_flattened_data()
    )
    best_area, best_box = 0, None
    for index in range(len(mask)):
        if not mask[index]:
            continue
        mask[index] = 0
        pending = deque([index])
        left = right = index % width
        top = bottom = index // width
        area = 0
        while pending:
            pixel = pending.popleft()
            y, x = divmod(pixel, width)
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            area += 1
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < width and 0 <= ny < height:
                    neighbor = ny * width + nx
                    if mask[neighbor]:
                        mask[neighbor] = 0
                        pending.append(neighbor)
        w, h = right - left + 1, bottom - top + 1
        if (area > best_area and max(30, width * height * 0.003) <= area <= width * height * 0.22
                and min(w, h) >= max(w, h) * 0.60 and area >= w * h * 0.52):
            best_area = area
            best_box = (left / width, top / height, w / width, h / height)
    return best_box


class RedBallTracker:
    def __init__(self, control):
        self.control = control
        self.owner = None
        self.adapter = None
        self.lease = 0.0
        self.frame = None
        self.box = None
        self.matches = 0
        self.reason = None
        self.steering = False

    def status(self):
        frame = self.frame
        fresh = (frame is not None and self.adapter is self.control.runtime.adapter
                 and time.monotonic() - frame[0] <= FRAME_TIMEOUT)
        box = self.box if fresh else None
        idle = "检测到红色目标" if box else ("未发现红球" if fresh else "等待真机图传")
        return {"active": self.owner is not None, "box": box, "reason": self.reason or idle}

    def _blocker(self, adapter, now):
        state = adapter.get_state()
        blocker = self.control._manual_blocker(state)
        if blocker:
            return blocker
        if self.control.stop_latched or self.control.pause_latched:
            return "中台处于停止锁定"
        if not state.get("preview"):
            return "请开启真机预览"
        if now - min(getattr(adapter, "robot_status_at", 0),
                     getattr(adapter, "scheduler_status_at", 0)) > 1.0:
            return "真机机身或调度状态过期"
        if not getattr(adapter, "manual_base_steering", False):
            return "请在任务面板应用「手动 · 底盘转向」"
        return None

    def set_enabled(self, source, enabled):
        with self.control.lock:
            if not enabled:
                if self.owner == source:
                    self.cancel("追踪已停止")
                return
            now = time.monotonic()
            if (self.owner is not None or self.control.interrupt.is_set()
                    or self.control.active or now < self.control._web_active_until):
                raise ValueError("控制通道正被占用")
            adapter = self.control.runtime.adapter
            blocker = self._blocker(adapter, now)
            if self.control.interrupt.is_set():
                self.cancel("控制已被接管")
            elif blocker:
                raise ValueError(blocker)
            if (adapter is not self.adapter or self.frame is None
                    or now - self.frame[0] > FRAME_TIMEOUT or self.matches < 2):
                raise ValueError("请先把红球放入画面，等识别框出现")
            self.lease = now + LEASE_TIMEOUT
            self.owner = source
            self.reason = "追踪已启用"

    def renew(self, source):
        with self.control.lock:
            if self.owner != source or time.monotonic() >= self.lease:
                return False
            self.lease = time.monotonic() + LEASE_TIMEOUT
            return True

    def cancel(self, reason):
        """Release visual control while holding the shared control lock."""
        if self.owner is None:
            return
        self.owner = None
        self.reason = reason
        adapter = self.adapter
        if self.steering and adapter is self.control.runtime.adapter and adapter.get_state().get("connected"):
            adapter.send_joystick(protocol.build_joystick(**self.control._flags(adapter)))
        self.steering = False

    def tick(self):
        adapter = self.control.runtime.adapter
        frame = getattr(adapter, "latest_image", None) if adapter.get_state().get("preview") else None
        changed = adapter is not self.adapter or frame is not self.frame
        box = detect_ball(frame[1]) if changed and frame else None
        if not self.control.lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            if adapter is not self.control.runtime.adapter:
                return
            if adapter is not self.adapter:
                self.cancel("机器人会话已切换")
                self.matches = 0
                self.adapter = adapter
                self.reason = None
            if changed:
                self.frame = frame
                self.box = box
                self.matches = min(self.matches + 1, 2) if box else 0
            if self.owner is None:
                return
            blocker = self._blocker(adapter, now)
            if blocker:
                self.cancel(blocker)
            elif now >= self.lease:
                self.cancel("网页已失联")
            elif frame is None or now - frame[0] > FRAME_TIMEOUT:
                self.cancel("图传已过期")
            elif self.box is None:
                self.cancel("红球已丢失")
            else:
                x, _, width, _ = self.box
                error = x + width / 2 - 0.5
                turn = 1000 if abs(error) < 0.08 else 1000 + round(max(-220, min(220, error * 650)))
                if turn != 1000 or self.steering:
                    flags = self.control._flags(adapter, max_speed=0, nav_flag=1)
                    if turn != 1000:
                        self.steering = True
                    if adapter.send_joystick(protocol.build_joystick(turn=turn, **flags)) is False:
                        self.cancel("摇杆发送失败")
                        return
                    self.steering = turn != 1000
                self.reason = "已对准" if turn == 1000 else ("向左对准" if turn < 1000 else "向右对准")
        finally:
            self.control.lock.release()
