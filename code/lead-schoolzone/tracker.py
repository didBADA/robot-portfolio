"""④ 지도 좌표 추적 + 카메라 2대 ID 이어 붙이기.

track_map.py (2학년 ④ 추적 코드)의 칼만 필터·ByteTrack·겹침 합치기를 그대로 쓰고, 아래 두 가지를 더했다.

1) 겹침 합치기 기준 보정
   두 카메라가 같은 사람을 동시에 찍으면 지도 좌표 0.7 m 안의 두 점을 한 사람으로 합친다(track_map 그대로).
   '더 가까이서 찍은 카메라' 판단에 박스 높이를 쓰는데, 카메라 해상도가 다르면(720 vs 1080) 틀리므로
   박스 높이를 영상 높이로 나눈 값으로 비교한다.

2) 카메라 사이 ID 이어 붙이기 (handoff)
   두 화면이 겹치는 곳이 좁거나, 경계에서 잠깐 아무 카메라에도 안 잡히면 새 번호가 생긴다.
   새 번호가 확정되는 순간, 최근 handoff_s 초 안에 사라진 번호 가운데
     - 같은 종류(사람 / 자전거·오토바이 / 차)이고
     - 사라진 곳에서 새로 나타난 곳까지 거리 ≤ 최대속도 × 사라진 시간 + 여유
   인 것이 있으면 그 번호를 물려준다. 후보가 여럿이면 다른 카메라에서 사라진 것, 그다음 거리가 가까운 것.
   같은 카메라 안에서 주차 차량 뒤에 잠깐 숨었다 나온 아이도 같은 방법으로 번호가 이어진다.
"""
import math
import os

import numpy as np

from track_map import CLASS_GROUP, PERSON, MapByteTracker, merge_cameras
from geometry_io import load_calibration


class CameraMapper:
    """픽셀 → 지도 좌표. 실시간 카메라 해상도가 보정 사진과 다르면 비율만큼 맞춘다(같은 카메라·같은 화각일 때만 맞음)."""

    def __init__(self, cam, path, map_x=(-30.0, 30.0), map_y=(-12.0, 46.0)):
        self.cam = cam
        self.H, self.size, self.camera_xy, raw = load_calibration(path, full=True)
        self.map_x, self.map_y = map_x, map_y
        self.warned = False
        self.H_inv = np.linalg.inv(self.H)
        self.dist = raw.get("undistort")              # 광각 렌즈 휨 (없으면 None)
        ref = raw.get("reference_image")
        self.reference = os.path.join(os.path.dirname(os.path.abspath(path)), ref) if ref else None
        self.G_last = None                            # 흔들림 보정: 마지막 '지금 화면 → 기준 사진' 변환 (그림용)

    # 렌즈 휨: 휜 픽셀 <-> 편 픽셀 (k1, k2 방사 왜곡만)
    def _undistort(self, u, v):
        d = self.dist
        if not d:
            return u, v
        x, y = (u - d["cx"]) / d["fx"], (v - d["cy"]) / d["fy"]
        x0, y0 = x, y
        for _ in range(20):                           # 반복으로 역변환
            r2 = x * x + y * y
            k = 1 + d.get("k1", 0) * r2 + d.get("k2", 0) * r2 * r2
            x, y = x0 / k, y0 / k
        return x * d["fx"] + d["cx"], y * d["fy"] + d["cy"]

    def _distort(self, u, v):
        d = self.dist
        if not d:
            return u, v
        x, y = (u - d["cx"]) / d["fx"], (v - d["cy"]) / d["fy"]
        r2 = x * x + y * y
        k = 1 + d.get("k1", 0) * r2 + d.get("k2", 0) * r2 * r2
        return x * k * d["fx"] + d["cx"], y * k * d["fy"] + d["cy"]

    def _scale(self, w, h):
        if not self.size or (w, h) == tuple(self.size):
            return 1.0, 1.0
        if not self.warned:
            print(f"[주의] cam{self.cam}: 영상 {w}x{h} 가 보정 사진 {self.size[0]}x{self.size[1]} 와 달라 비율로 맞춤. "
                  f"카메라를 새로 달았으면 다시 보정해야 함")
            self.warned = True
        return self.size[0] / w, self.size[1] / h

    def to_world(self, u, v, w, h, G=None):
        """G: 흔들림 보정 변환(지금 화면 픽셀 → 기준 사진 픽셀, 보정 사진 해상도 기준)."""
        sx, sy = self._scale(w, h)
        u, v = u * sx, v * sy
        if G is not None:
            q = G @ np.array([u, v, 1.0])
            u, v = q[0] / q[2], q[1] / q[2]
        u, v = self._undistort(u, v)
        p = self.H @ np.array([u, v, 1.0])
        bottom = self.H @ np.array([(self.size or (w, h))[0] / 2, (self.size or (w, h))[1] - 1, 1.0])
        if p[2] * np.sign(bottom[2]) <= 0:            # 수평선 위
            return None
        x, y = p[0] / p[2], p[1] / p[2]
        if not (self.map_x[0] <= x <= self.map_x[1] and self.map_y[0] <= y <= self.map_y[1]):
            return None
        return float(x), float(y)

    def to_image(self, x, y, w=None, h=None, G=None):
        p = self.H_inv @ np.array([x, y, 1.0])
        if abs(p[2]) < 1e-12:
            return None
        u, v = self._distort(p[0] / p[2], p[1] / p[2])
        if G is not None:                             # 기준 사진 픽셀 → 지금 화면 픽셀
            q = np.linalg.inv(G) @ np.array([u, v, 1.0])
            u, v = q[0] / q[2], q[1] / q[2]
        if w and self.size:
            u, v = u * w / self.size[0], v * h / self.size[1]
        return float(u), float(v)

    def ground_polygon(self, top_frac=0.6, n=12):
        """이 카메라가 보는 바닥 범위 (대시보드 그림용)."""
        W, H = self.size or (1280, 720)
        pts = []
        for u in np.linspace(0, W - 1, n):
            pts.append((u, H - 1))
        for u in np.linspace(W - 1, 0, n):
            pts.append((u, H * top_frac))
        out = [self.to_world(u, v, W, H) for u, v in pts]
        return [p for p in out if p is not None]


def record_to_obs(rec, mapper):
    """탐지 한 줄(한 카메라 한 프레임) → 지도 관측 목록."""
    w, h = rec.get("w", 0), rec.get("h", 0)
    obs = []
    for o in rec.get("objects", []):
        if o.get("cls") not in CLASS_GROUP:
            continue
        x1, y1, x2, y2 = o["box"]
        if h and y2 >= h - 3:
            continue                              # 화면 아래 끝에 잘린 상자: 발(바퀴) 위치를 모름
        foot = o.get("foot") or [(x1 + x2) / 2, y2]
        G = rec.get("stab")
        p = mapper.to_world(foot[0], foot[1], w or mapper.size[0], h or mapper.size[1],
                            np.array(G) if G is not None else None)
        if p is None:
            continue
        dist = math.hypot(p[0] - mapper.camera_xy[0], p[1] - mapper.camera_xy[1]) if mapper.camera_xy else None
        obs.append({"x": p[0], "y": p[1], "cls": o["cls"], "conf": float(o.get("conf", 1.0)),
                    "cams": [rec["cam"]], "dist": dist,
                    "box_h": (y2 - y1) / float(h or mapper.size[1]),   # 영상 높이로 나눈 값 (해상도 달라도 비교 가능)
                    "src": {"cam": rec["cam"], "box": o["box"]}})
    return obs


class HandoffTracker(MapByteTracker):
    def __init__(self, handoff_s=3.0, person_speed=3.0, vehicle_speed=15.0, margin=1.2, **kw):
        super().__init__(**kw)
        self.handoff_s, self.margin = handoff_s, margin
        self.same_cam_s, self.same_cam_speed = 2.0, 2.0
        self.turn = {0: 1.5, 1: 2.0, 2: 1.5}     # 예상 위치에서 벗어나도 되는 정도 [m/s]
        self.vmax = {0: person_speed, 1: 8.0, 2: vehicle_speed}
        self.handoffs = []                 # (t, 새 번호 → 물려받은 번호, 카메라 이동)
        self.cam_history = {}              # id → 지금까지 잡힌 카메라 집합

    def _candidates(self, new, t):
        g = CLASS_GROUP.get(new.cls)
        first_t, fx, fy = new.trail[0]
        out = []
        pool = [(tr, tr.last_t) for tr in self.finished if t - tr.last_t <= self.handoff_s]
        pool += [(tr, tr.last_t) for tr in self.tracks if tr is not new and tr.confirmed and tr.lost_s > 0]
        for tr, last_t in pool:
            if CLASS_GROUP.get(tr.cls) != g or getattr(tr, "_handed", False):
                continue
            gap = max(first_t - last_t, 0.0)
            _, lx, ly = tr.trail[-1]
            d = math.hypot(fx - lx, fy - ly)
            if d > self.vmax[g] * gap + self.margin:
                continue
            # 사라지기 직전 1초의 속도로 이어 간 위치와도 가까워야 한다 (반대쪽에서 나타난 다른 대상 막기)
            recent = [p for p in tr.trail if last_t - p[0] <= 1.0]
            vx = vy = 0.0
            if len(recent) >= 2 and recent[-1][0] - recent[0][0] > 0.2:
                span = recent[-1][0] - recent[0][0]
                vx, vy = (recent[-1][1] - recent[0][1]) / span, (recent[-1][2] - recent[0][2]) / span
            d_pred = math.hypot(fx - (lx + vx * gap), fy - (ly + vy * gap))
            if d_pred > self.margin + self.turn[g] * gap:
                continue
            other_cam = not (set(tr.cams) & set(new.cams))
            if not other_cam and (gap > self.same_cam_s or d > self.same_cam_speed * gap + self.margin):
                continue                          # 같은 카메라 안에서는 더 엄격하게 (가림 뒤 다시 나타남만)
            out.append((0 if other_cam else 1, d, tr))
        out.sort(key=lambda c: (c[0], c[1]))
        return out

    def step(self, obs, t, dt):
        before = {id(tr) for tr in self.tracks if tr.confirmed}
        super().step(obs, t, dt)
        # 오래 켜 두어도 메모리가 늘지 않게: 끝난 번호는 잠깐만, 경로는 최근 60초만 기억
        self.finished = [tr for tr in self.finished if t - tr.last_t <= self.handoff_s + 1.0]
        for tr in self.tracks:
            if len(tr.trail) > 600:
                del tr.trail[:-600]
        for tr in self.tracks:
            self.cam_history.setdefault(tr.id, set()).update(tr.cams)
            if not tr.confirmed or id(tr) in before:
                continue
            cands = self._candidates(tr, t)
            if not cands:
                continue
            _, d, old = cands[0]
            old._handed = True
            new_id = tr.id
            tr.id = old.id
            tr.trail = old.trail + tr.trail
            tr.first_t = old.first_t
            if old in self.tracks:                     # 아직 '잠깐 안 보임' 상태였던 번호는 지운다
                self.tracks.remove(old)
            elif old in self.finished:
                self.finished.remove(old)
            cams_old = sorted(self.cam_history.get(old.id, set(old.cams)))
            self.cam_history.setdefault(old.id, set()).update(tr.cams)
            self.handoffs.append({"t": round(t, 2), "id": old.id, "dropped_id": new_id,
                                  "from_cams": cams_old, "to_cams": list(tr.cams), "dist_m": round(d, 2)})


class MultiCamTracker:
    """0.1초마다: 카메라별 최신 탐지 → 지도 좌표 → 겹침 합치기 → 추적(handoff 포함)."""

    def __init__(self, mappers, cfg):
        self.mappers = mappers
        self.cfg = cfg
        self.tracker = HandoffTracker(
            handoff_s=cfg["handoff_s"], person_speed=cfg["handoff_person_speed"],
            vehicle_speed=cfg["handoff_vehicle_speed"], margin=cfg["handoff_margin_m"],
            max_lost_s=cfg["max_lost_s"], min_hits=cfg["min_hits"],
            gate_person=cfg["gate_person_m"], gate_vehicle=cfg["gate_vehicle_m"])
        self.merged = 0
        self.last_obs = []

    def step(self, t, recs_by_cam, dt):
        obs = []
        for cam, rec in recs_by_cam.items():
            if cam in self.mappers:
                obs += record_to_obs(rec, self.mappers[cam])
        n = len(obs)
        obs = merge_cameras(obs, self.cfg["merge_person_m"], self.cfg["merge_vehicle_m"])
        self.merged += n - len(obs)
        self.last_obs = obs
        self.tracker.step(obs, t, dt)
        out = []
        for tr in self.tracker.tracks:
            if not tr.confirmed:
                continue
            out.append({"id": tr.id, "cls": tr.cls, "x": float(tr.x[0]), "y": float(tr.x[1]),
                        "vx": float(tr.x[2]), "vy": float(tr.x[3]), "conf": tr.conf, "cams": list(tr.cams),
                        "seen": tr.lost_s == 0, "lost_s": tr.lost_s, "age_s": t - tr.first_t,
                        "trail": tr.trail[-40:]})
        return out
