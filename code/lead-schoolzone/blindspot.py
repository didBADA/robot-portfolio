"""③ 위험도 지도(사각지대) 연결.

- 정적 층: 브이월드 건물 (riskmap_core/site_buguk_gate.json, 건물 그림자는 cache 에 미리 계산됨)
- 동적 층: YOLO가 찾은 '서 있는 차'(몇 초 이상 안 움직임) → 지도 위 차 직사각형 → 배치가 바뀌면 다시 계산
- 다가오는 차: 추적한 차의 위치·속도 → 차 경로(북행/남행 등) 위 위치 car_s

사람 한 명에 대해 묻는 값 (query)
    sight   시야거리 S [m] (운전자가 이 자리의 아이를 계속 볼 수 있게 된 곳 ~ 충돌 지점). inf = 계속 보임
    grade   0 초록 1 노랑 2 주황 3 빨강 (위험도 지도와 같은 기준)
    hidden  지금 이 순간 운전석에서 이 자리가 가려져 있는지
    s_c     충돌 지점의 경로 위치 [m]

전체 격자 계산(대시보드 색칠)은 무거우므로 1초에 한 번만 한다. 사람 위치 질의는 칸 몇 개만 보므로 1 ms 안팎이다.
"""
import os
import sys
import threading
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.join(HERE, "riskmap_core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

from dynamic_layer import DynamicLayer                                   # noqa: E402
from geometry import Box, impact_speed, points_in_poly, stopping_distance  # noqa: E402
from risk import NOT_RATED, RoutePlan, classify, sight_distance          # noqa: E402
from routes import make_routes                                           # noqa: E402
from site_map import Site                                                # noqa: E402
from visibility import _shadow_polys, shadow_mask                        # noqa: E402

ROUTE_NORTH, ROUTE_SOUTH = 0, 1           # site_buguk_gate.json routes 순서: 북행 직진, 남행 직진


class BlindSpotMap:
    def __init__(self, route_ids=(ROUTE_NORTH, ROUTE_SOUTH), cache_dir=None, background=True):
        t = time.time()
        self.site = Site.load(os.path.join(CORE, "site_buguk_gate.json"))
        self.grid = self.site.grid
        self.routes = make_routes(self.site)
        self.route_ids = list(route_ids)
        cache_dir = cache_dir or os.path.join(CORE, "cache")
        self.plans = {r: RoutePlan(self.site, self.routes[r], cache_dir) for r in self.route_ids}
        # 격자 칸 → plan.rel_idx 안의 위치 (-1 = 평가 안 함)
        self.lookup = {}
        for r, p in self.plans.items():
            lk = np.full(self.grid.X.size, -1, np.int64)
            lk[p.rel_idx] = np.arange(len(p.rel_idx))
            self.lookup[r] = lk
        self.layer = DynamicLayer()
        self.clear_from = {r: p.last_hidden([]) for r, p in self.plans.items()}
        self.boxes, self.version_done = [], self.layer.version
        self.compute_s = time.time() - t
        self._lock = threading.Lock()
        self._wake = threading.Event()
        if background:
            threading.Thread(target=self._loop, daemon=True).start()
        print(f"[지도] 위험도 지도 준비 {self.compute_s:.1f}초 (경로 {[self.routes[r].name for r in self.route_ids]})")

    # ---------- 동적 층 ----------
    def set_parked(self, boxes):
        if self.layer.set("camera:yolo", boxes):
            self._wake.set()

    def _recompute(self):
        version, boxes = self.layer.snapshot()
        t = time.time()
        obstacles = [b.to_obstacle() for b in boxes]
        cf = {r: p.last_hidden(obstacles) for r, p in self.plans.items()}
        with self._lock:
            self.clear_from, self.boxes, self.version_done = cf, boxes, version
        self.compute_s = time.time() - t

    def _loop(self):
        while True:
            self._wake.wait(0.5)
            self._wake.clear()
            if self.layer.version != self.version_done:
                self._recompute()

    def recompute_now(self):
        self._recompute()

    # ---------- 다가오는 차 ----------
    def locate_vehicle(self, x, y, vx, vy):
        """도로 위 차 → (경로 번호, 경로 위치 s, 경로까지 거리). 진행 방향이 맞는 경로만."""
        best = None
        for r in self.route_ids:
            route = self.routes[r]
            d, s = route.project(np.array([x]), np.array([y]))
            d, s = float(d[0]), float(s[0])
            k = route.index_at(s)
            along = vx * route.headings[k][0] + vy * route.headings[k][1]
            if along <= 0:
                continue
            if best is None or d < best[2]:
                best = (r, s, d)
        return best

    def conflict_s(self, route_id, x, y):
        _, s = self.routes[route_id].project(np.array([x]), np.array([y]))
        return float(s[0])

    # ---------- 사람 위치 질의 ----------
    def _hidden_at(self, eye, pts, boxes):
        obstacles = self.site.buildings + [b.to_obstacle() for b in boxes]
        convex, general = _shadow_polys(eye[0], eye[1], obstacles, self.site.eye_h, self.site.child_h)
        hid = np.zeros(len(pts), bool)
        px, py = pts[:, 0], pts[:, 1]
        for poly in convex + general:
            hid |= points_in_poly(np.asarray(poly, float), px, py)
        return hid

    def query(self, route_id, pts, car_s=None, speed_mps=30 / 3.6):
        """pts (N, 2) 지도 좌표. car_s=None 이면 '경로 전체' 기준 (장소 자체의 위험)."""
        pts = np.atleast_2d(np.asarray(pts, float))
        with self._lock:
            cf, boxes = self.clear_from[route_id], list(self.boxes)
        plan, lk, g = self.plans[route_id], self.lookup[route_id], self.grid
        out = []
        hidden = np.zeros(len(pts), bool)
        if car_s is not None:
            eye = self.routes[route_id].at(car_s)[2]
            hidden = self._hidden_at(eye, pts, boxes)
        for k, (x, y) in enumerate(pts):
            if not g.inside(x, y):
                out.append(None)
                continue
            i, j = g.cell_index(x, y)
            idx = lk[i * g.shape[1] + j]
            if idx < 0:
                out.append({"sight": None, "grade": None, "hidden": bool(hidden[k]), "s_c": None})
                continue
            s_c = plan.s_c[idx]
            sight = sight_distance(np.array([s_c]), np.array([cf[idx]]), car_s,
                                   np.array([hidden[k]]) if car_s is not None else None)[0]
            grade = int(classify(np.array([sight]), speed_mps)[0])
            out.append({"sight": None if np.isnan(sight) else float(sight),
                        "grade": None if grade == NOT_RATED else grade,
                        "hidden": bool(hidden[k]), "s_c": float(s_c)})
        return out

    # ---------- 대시보드용 전체 격자 ----------
    def levels_grid(self, route_id, car_s=None, speed_mps=30 / 3.6):
        with self._lock:
            cf, boxes = self.clear_from[route_id], list(self.boxes)
        plan, g = self.plans[route_id], self.grid
        hidden_rel = None
        if car_s is not None:
            eye = self.routes[route_id].at(car_s)[2]
            obstacles = self.site.buildings + [b.to_obstacle() for b in boxes]
            hidden_rel = shadow_mask(g, eye[0], eye[1], obstacles, self.site.eye_h, self.site.child_h).ravel()[plan.rel_idx]
        sight_rel = sight_distance(plan.s_c, cf, car_s, hidden_rel)
        sight = np.full(g.X.size, np.nan)
        sight[plan.rel_idx] = sight_rel
        sight = sight.reshape(g.shape)
        if boxes:
            sight[g.poly_mask([b.to_obstacle().points for b in boxes])] = np.nan
        return classify(sight, speed_mps)


# ---------- 운전자에게 보여줄 속도 ----------
def safe_speed_mps(avail_m, reaction_s=1.0, decel_g=0.7):
    """avail_m 안에 멈출 수 있는 가장 빠른 속도 (반응 reaction_s 초 + 0.7 g 제동)."""
    a = decel_g * 9.8
    if avail_m <= 0:
        return 0.0
    return float(a * (-reaction_s + np.sqrt(reaction_s ** 2 + 2 * avail_m / a)))


def make_parked_box(x, y, site, cfg, name="YOLO 차"):
    """서 있는 차의 바퀴(박스 아래 가운데) 점 → 지도 위 차 직사각형. 도로 가장자리 쪽으로 차 폭 절반만큼 민다."""
    heading = site.default_heading(x, y)
    out = site.outward(x, y)
    w = cfg["car_width"]
    cx, cy = x + out[0] * w * 0.5, y + out[1] * w * 0.5
    return Box(cx, cy, cfg["car_length"], w, cfg["car_height"], heading, name, "camera:yolo")


__all__ = ["BlindSpotMap", "safe_speed_mps", "make_parked_box", "stopping_distance", "impact_speed",
           "ROUTE_NORTH", "ROUTE_SOUTH"]
