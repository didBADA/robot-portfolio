"""⑥ 위험 판단: GRU 예측 + 위험도 지도(사각지대) + 다가오는 차 + 안전 규칙 → 경고 단계 0~3.

기본 단계는 Colab에서 현장 영상으로 고른 risk_level.py 기준을 그대로 쓴다(값도 그 파일에서 읽음).
    위험 = GRU 차도 진입 확률 ≥ 60% / 1초 안에 경계 도착 예상 / 이미 차도 안
    주의 = GRU 확률 ≥ 30% / 3초 안에 도착 예상 / 경계 2 m 안
risk_level.py 는 골목 입구 한 곳만 봤다. 여기서는 config.json 의 zones 여러 곳(골목, 학교 쪽 보도 …)에
같은 기준을 쓴다. 차도가 -y 쪽이면 좌표를 뒤집어 GRU에 넣는다(학습 때와 같은 방법).

그 위에 두 가지를 더해 0~3 단계로 만든다 (팀 약속 ②: 0 안전 · 1 주의 · 2 위험 · 3 매우 위험)
    3 매우 위험: 기본 '위험' 이고
                - 다가오는 차가 정지거리 + 1초 거리 안에 있거나
                - 아이가 지금 운전석에서 안 보이는 자리(사각지대: 가려짐 또는 지도 주황·빨강)
                - (다가오는 차를 못 봤을 때) 그 자리가 위험도 지도 빨강
    2 위험   : 기본 '위험', 또는 기본 '주의' + 사각지대 + 차가 가까움
    숨은 아이: 추적이 끊긴 아이의 마지막 위치에서 최대 3 m/s로 갈 수 있는 범위를 시간에 따라 넓히고,
              그 범위가 차도 경계에 닿으면 '위험' (딥러닝은 안 보이는 아이를 예측할 수 없으므로 물리 계산)

운전자에게 보여줄 값 (driver)
    speed_kmh      다가오는 차의 지금 속도 (추적 결과)
    speed_1s_kmh   1초 뒤 예상 속도 (최근 1초 가속도)
    safe_kmh       아이가 나올 지점 앞에서 멈출 수 있는 최고 속도 (반응 1초 + 0.7 g 제동)
    impact_kmh     지금 속도로 계속 오다 경고 보고 1초 뒤 제동하면 충돌 지점에서의 속도 (0 = 멈춤)
    car_eta_s / child_eta_s  충돌 지점까지 차 / 아이 도착 예상 시간
"""
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "gru"))

import risk_level as RL                                     # noqa: E402  (기준값을 한곳에서 관리)
from gru_predictor_v4 import DT, GRUPredictor               # noqa: E402

from blindspot import impact_speed, safe_speed_mps, stopping_distance  # noqa: E402

MAX_CHILD_SPEED = 3.0           # 숨은 아이가 달릴 수 있는 최대 속도 [m/s]
VISIBLE_GRACE_S = 0.35          # 카메라 FPS가 낮아 한두 칸 탐지가 빠진 것은 '보임'으로 (칼만 예측 위치 사용)
NAMES = {0: "안전", 1: "주의", 2: "위험", 3: "매우 위험"}
PI_TEXT = {0: "안전", 1: "주의 · 서행", 2: "어린이 주의", 3: "아이 돌출! 정지"}
HOLD = {3: 1.0, 2: RL.HOLD.get("위험", 1.0), 1: RL.HOLD.get("주의", 0.5)}
BASE = {"안전": 0, "주의": 1, "위험": 2}


def _phi(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


class Zone:
    def __init__(self, d):
        self.name = d["name"]
        self.x, self.y = d["x"], d["y"]
        self.edge = float(d["edge"])
        self.sign = -1.0 if d["road"] == "-y" else 1.0     # 차도 쪽 방향 (y 기준)

    def contains(self, x, y):
        return self.x[0] <= x <= self.x[1] and self.y[0] <= y <= self.y[1]

    def dist(self, y):
        """차도 경계까지 남은 거리 (+ = 보도 쪽)."""
        return (self.edge - y) * self.sign


class FusionJudge:
    def __init__(self, model_path, zones, road, bmap=None, vstate=None, default_kmh=30.0, red_without_car=True):
        self.pred = GRUPredictor(model_path)
        self.zones = [Zone(z) for z in zones]
        self.road = road
        self.bmap, self.vstate = bmap, vstate
        self.default_mps = default_kmh / 3.6
        self.red_without_car = red_without_car    # 차를 못 봤어도 지도 빨강 자리면 3단계
        self.hist, self.last_seen = {}, {}
        self.level, self.level_since = 0, -1e9

    # ---------- 영역 ----------
    def zone_of(self, x, y):
        for z in self.zones:
            if z.contains(x, y):
                return z
        return None

    def in_road(self, x, y):
        return self.road["x"][0] <= x <= self.road["x"][1] and self.road["y"][0] <= y <= self.road["y"][1]

    def nearest_edge_y(self, x, y):
        z = self.zone_of(x, y)
        if z:
            return z.edge
        return self.road["y"][1] if y > 0 else self.road["y"][0]

    # ---------- GRU ----------
    def gru(self, h, zone):
        """h: (n, 2) 최근 위치. 반환 (차도 진입 확률, 예측 평균 (20,2), 표준편차 (20,2), 처음 넘는 칸 번호)."""
        hist = np.array(h, float)[-10:].copy()
        e = zone.edge
        if zone.sign < 0:
            hist[:, 1] *= -1
            e = -e
        mu, sig = self.pred.predict(hist, e)
        p = max(_phi(v) for v in (mu[:, 1] - e) / np.maximum(sig[:, 1], 1e-6))
        cross = np.flatnonzero(mu[:, 1] >= e)
        k = int(cross[0]) if cross.size else None
        if zone.sign < 0:
            mu = mu.copy()
            mu[:, 1] *= -1
        return p, mu, sig, k

    def base_level(self, h, zone):
        """risk_level.RiskJudge._person_level 과 같은 기준 (영역만 일반화)."""
        x, y = h[-1]
        dist = zone.dist(y)
        info = {"prob": None, "ttc": None, "mean": None, "sigma": None, "cross_k": None}
        if len(h) >= 4:
            toward = (zone.dist(h[-4][1]) - dist) / 0.3
            if toward > RL.MIN_TOWARD:
                info["ttc"] = dist / toward
        if len(h) < 4:
            return ("주의" if dist < RL.NEAR_EDGE else "안전"), info
        p, mu, sig, k = self.gru(h, zone)
        info.update(prob=p, mean=mu, sigma=sig, cross_k=k)
        ttc = info["ttc"]
        if p >= RL.P_DANGER or (ttc is not None and ttc < RL.TTC_DANGER):
            return "위험", info
        if p >= RL.P_CAUTION or dist < RL.NEAR_EDGE or (ttc is not None and ttc < RL.TTC_CAUTION):
            return "주의", info
        return "안전", info

    # ---------- 차·지도 ----------
    def _cars_for(self, px, py, cars):
        """이 지점으로 오는 차 (충돌 지점을 아직 안 지난 차) 중 가장 먼저 닿는 차."""
        best = None
        if not self.bmap:
            return None
        for c in cars:
            loc = self.bmap.locate_vehicle(c["x"], c["y"], c["vx"], c["vy"])
            if loc is None:
                continue
            r, car_s, _ = loc
            s_c = self.bmap.conflict_s(r, px, py)
            d = s_c - car_s
            if d < -1.0 or d > 80.0:
                continue
            v = max(c["speed"], 0.1)
            eta = max(d, 0.0) / v
            if best is None or eta < best["eta"]:
                best = {"car": c, "route": r, "car_s": car_s, "s_c": s_c, "d": max(d, 0.0), "v": v, "eta": eta}
        return best

    def _place(self, x, y, hit, speed):
        """지도 값: 다가오는 차가 있으면 그 차 기준(지금 위치), 없으면 두 방향 '경로 전체' 중 나쁜 쪽."""
        if not self.bmap:
            return None
        if hit:
            q = self.bmap.query(hit["route"], [(x, y)], hit["car_s"], hit["v"])[0]
            return q
        worst = None
        for r in self.bmap.route_ids:
            q = self.bmap.query(r, [(x, y)], None, speed)[0]
            if q and q["grade"] is not None and (worst is None or q["grade"] > worst["grade"]):
                worst = q
        return worst

    # ---------- 한 번 판단 (0.1초마다) ----------
    def update(self, t, tracks, cars=()):
        people, seen = [], set()
        for tr in tracks:
            if tr["cls"] != "person":
                continue
            pid = tr["id"]
            if not tr.get("seen", True) and tr.get("lost_s", 0.0) > VISIBLE_GRACE_S:
                continue                      # 정말 안 보이는 동안은 아래 '숨은 아이'로 처리
            x, y = float(tr["x"]), float(tr["y"])
            h = self.hist.setdefault(pid, [])
            if h and t - h[-1][0] > 0.35:
                h.clear()
            h.append((t, x, y))
            del h[:-10]
            zone = self.zone_of(x, y)
            road = self.in_road(x, y)
            self.last_seen[pid] = (t, x, y, zone.name if zone else None, road)
            seen.add(pid)
            if zone is None and not road:
                continue
            pts = [(a, b) for _, a, b in h]
            if road:
                base, info = "위험", {"prob": None, "ttc": 0.0, "mean": None, "sigma": None, "cross_k": None}
                cpt, child_eta = (x, y), 0.0
            else:
                base, info = self.base_level(pts, zone)
                if info["cross_k"] is not None:
                    cpt, child_eta = tuple(info["mean"][info["cross_k"]]), (info["cross_k"] + 1) * DT
                else:
                    cpt, child_eta = (x, zone.edge), info["ttc"]
            people.append(self._grade(pid, x, y, zone, base, info, cpt, child_eta, cars, hidden=False))

        # 숨은 아이: 추적이 끊긴 사람
        for pid, (ts, x, y, zname, road) in list(self.last_seen.items()):
            if pid in seen:
                continue
            gap = t - ts
            if gap > RL.HIDDEN_KEEP:
                del self.last_seen[pid]
                self.hist.pop(pid, None)
                continue
            reach = MAX_CHILD_SPEED * gap + 0.3
            zone = next((z for z in self.zones if z.name == zname), None)
            if road:
                base = "위험"
            elif zone is not None:
                left = zone.dist(y) - reach
                base = "위험" if left <= 0 else ("주의" if left < RL.NEAR_EDGE else "안전")
            else:
                continue
            if base == "안전":
                continue
            edge = zone.edge if zone else y
            info = {"prob": None, "ttc": None, "mean": None, "sigma": None, "cross_k": None, "reach": reach}
            people.append(self._grade(pid, x, y, zone, base, info, (x, edge), None, cars, hidden=True))

        now = max((p["level"] for p in people), default=0)
        # 올라갈 때는 바로, 내려갈 때는 HOLD 초 동안 유지 (깜빡임 방지, risk_level.py 와 같은 방식)
        if now >= self.level or t - self.level_since > HOLD.get(self.level, 0.0):
            self.level, self.level_since = now, t
        top = max(people, key=lambda p: (p["level"], -(p["child_eta"] if p["child_eta"] is not None else 99)),
                  default=None)
        return self._result(t, people, top, cars)

    def _grade(self, pid, x, y, zone, base, info, cpt, child_eta, cars, hidden):
        lvl = BASE[base]
        hit = self._cars_for(cpt[0], cpt[1], cars)
        speed = hit["v"] if hit else self.default_mps
        place = self._place(x, y, hit, speed)
        blind = bool(place and (place["hidden"] or (place["grade"] is not None and place["grade"] >= 2)))
        reasons = []
        if hit:
            d_stop = stopping_distance(hit["v"])
            close = hit["d"] < d_stop + hit["v"] * 1.0
            if lvl == 2 and (close or blind):
                lvl = 3
                reasons.append("차가 정지거리 안" if close else "운전자 사각지대")
            elif lvl == 1 and blind and hit["d"] < 2 * d_stop + 5:
                lvl = 2
                reasons.append("사각지대 + 차 접근")
        elif self.red_without_car and lvl == 2 and place and place["grade"] == 3:
            lvl = 3
            reasons.append("지도 빨강 자리")
        if hidden:
            reasons.append("가려진 아이")
        driver = self._driver(hit, place, child_eta)
        return {"id": pid, "x": x, "y": y, "zone": zone.name if zone else "차도", "base": base,
                "level": lvl, "name": NAMES[lvl], "hidden": hidden, "reasons": reasons,
                "prob": info.get("prob"), "ttc": info.get("ttc"), "reach": info.get("reach"),
                "mean": None if info.get("mean") is None else np.round(info["mean"], 2).tolist(),
                "sigma": None if info.get("sigma") is None else np.round(info["sigma"], 2).tolist(),
                "conflict": [round(cpt[0], 2), round(cpt[1], 2)], "child_eta": child_eta,
                "place": place, "car_id": hit["car"]["id"] if hit else None, "driver": driver}

    def _driver(self, hit, place, child_eta):
        if hit:
            v, d = hit["v"], hit["d"]
            vid = hit["car"]["id"]
            v1 = self.vstate.predict_speed(vid, 1.0) if self.vstate else None
            avail = max(d - 1.0, 0.0)                    # 1 m 여유
            return {"speed_kmh": round(v * 3.6, 1),
                    "speed_1s_kmh": None if v1 is None else round(v1 * 3.6, 1),
                    "safe_kmh": round(min(safe_speed_mps(avail), self.default_mps) * 3.6, 1),
                    "impact_kmh": round(float(impact_speed(v, d)) * 3.6, 1),
                    "dist_m": round(d, 1), "car_eta_s": round(hit["eta"], 2),
                    "child_eta_s": None if child_eta is None else round(child_eta, 2)}
        sight = place["sight"] if place else None
        safe = self.default_mps if sight is None or not math.isfinite(sight) else min(safe_speed_mps(sight),
                                                                                       self.default_mps)
        return {"speed_kmh": None, "speed_1s_kmh": None, "safe_kmh": round(safe * 3.6, 1), "impact_kmh": None,
                "dist_m": None, "car_eta_s": None,
                "child_eta_s": None if child_eta is None else round(child_eta, 2)}

    def _result(self, t, people, top, cars):
        lvl = self.level
        text = PI_TEXT[lvl]
        if top and lvl >= 2:
            where = top["zone"]
            text = f"{where} {'가려진 아이' if top['hidden'] else '아이'} {'돌출! 정지' if lvl == 3 else '주의'}"
        fastest = max(cars, key=lambda c: c["speed"], default=None)
        driver = top["driver"] if top else {
            "speed_kmh": round(fastest["speed"] * 3.6, 1) if fastest else None,
            "speed_1s_kmh": None, "safe_kmh": round(self.default_mps * 3.6, 1), "impact_kmh": None,
            "dist_m": None, "car_eta_s": None, "child_eta_s": None}
        return {"t": round(t, 3), "level": lvl, "name": NAMES[lvl], "text": text,
                "driver": driver, "people": people, "top_id": top["id"] if top else None}
