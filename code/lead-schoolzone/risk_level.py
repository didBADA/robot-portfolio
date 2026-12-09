"""위험 판단: 추적 결과 → 위험 / 주의 / 안전 (RDK X5에서 실행, numpy만 필요)"""
import numpy as np
from gru_predictor_v4 import GRUPredictor

# ---------- 기준값 (팀이 조정) ----------
EDGE_Y = 3.6              # 큰길 경계 (위험도 지도: 큰길 y -3.6~3.6, 골목은 y > 3.6)
ZONE_X = (-12.0, 10.0)    # 골목 입구 감시 구역 x 범위 [m] (북쪽 +)
ZONE_Y = (3.6, 20.0)      # 골목 입구 감시 구역 y 범위 [m] (큰길 경계 ~ 골목 안 20 m)
P_DANGER = 0.60           # GRU 확률이 이 이상이면 위험
P_CAUTION = 0.30          # GRU 확률이 이 이상이면 주의
NEAR_EDGE = 2.0           # 큰길 경계에서 이만큼 안쪽이면 최소 주의 [m]
HIDDEN_KEEP = 2.0         # 사라진 사람(차 뒤에 가려짐)을 이 시간 동안 기억 [초]
HOLD = {"위험": 1.0, "주의": 0.5}   # 단계가 금방 내려가 깜빡이지 않게 유지하는 시간 [초]
ROAD_WIDTH = 7.2          # 큰길 폭 [m] → 경계 안쪽 7.2 m 까지가 차도
TTC_CAUTION = 3.0         # 큰길 쪽으로 와서 이 시간[초] 안에 경계 도착 예상이면 주의
TTC_DANGER = 1.0          # 이 시간[초] 안에 도착 예상이면 위험
MIN_TOWARD = 0.3          # 큰길 쪽으로 이 속도[m/s] 이상 움직여야 '다가온다'로 봄

LEVELS = ["안전", "주의", "위험"]
MESSAGES = {"위험": "아이가 차도로 나올 확률이 높아요. 차에 바로 알림!",
            "주의": "아이가 나올 수도 있어요. 운전자는 조심하세요.",
            "안전": "골목 입구에 사람이 없거나, 나올 확률이 낮아요."}


def in_zone(x, y):
    return ZONE_X[0] <= x <= ZONE_X[1] and ZONE_Y[0] <= y <= ZONE_Y[1]


def in_road(x, y):        # 골목 입구 앞 큰길(차도) 안에 이미 들어와 있음
    return ZONE_X[0] <= x <= ZONE_X[1] and EDGE_Y - ROAD_WIDTH <= y < EDGE_Y


class RiskJudge:
    def __init__(self, model_path="gru_site.npz"):
        self.pred = GRUPredictor(model_path)
        self.hist = {}
        self.last_seen = {}
        self.level, self.level_since = "안전", -1e9

    def _person_level(self, h):
        x, y = h[-1]
        dist = y - EDGE_Y
        if dist < 0:                              # 이미 차도 안 → 무조건 위험
            return "위험", 1.0
        ttc = None                                # 큰길 경계까지 걸리는 시간 [초]
        if len(h) >= 4:
            toward = (h[-4][1] - h[-1][1]) / 0.3  # 큰길 쪽(-y)으로 가는 속도 [m/s]
            if toward > MIN_TOWARD:
                ttc = dist / toward
        if len(h) < 4:
            return ("주의" if dist < NEAR_EDGE else "안전"), None
        p = self.pred.prob_cross(h[-10:], EDGE_Y, road="-y")
        if p >= P_DANGER or (ttc is not None and ttc < TTC_DANGER):
            return "위험", p
        if p >= P_CAUTION or dist < NEAR_EDGE or (ttc is not None and ttc < TTC_CAUTION):
            return "주의", p
        return "안전", p

    def update(self, t, tracks):
        people, seen = [], set()
        for tr in tracks:
            if tr.get("cls") != "person":
                continue
            pid, x, y = tr["id"], float(tr["x"]), float(tr["y"])
            h = self.hist.setdefault(pid, [])
            if h and t - h[-1][0] > 0.35:
                h.clear()
            h.append((t, x, y))
            del h[:-10]
            self.last_seen[pid] = (t, x, y)
            seen.add(pid)
            if not (in_zone(x, y) or in_road(x, y)):
                continue
            lv, p = self._person_level(np.array([[a, b] for _, a, b in h]))
            people.append({"id": pid, "x": x, "y": y, "level": lv, "prob": p})

        for pid, (ts, x, y) in list(self.last_seen.items()):
            if pid in seen:
                continue
            if t - ts > HIDDEN_KEEP:
                del self.last_seen[pid]
                self.hist.pop(pid, None)
            elif in_road(x, y):                   # 차도에서 안 보이게 됨 → 위험 유지
                people.append({"id": pid, "x": x, "y": y, "level": "위험", "prob": None, "hidden": True})
            elif in_zone(x, y) and y - EDGE_Y < NEAR_EDGE + 1.0:
                people.append({"id": pid, "x": x, "y": y, "level": "주의", "prob": None, "hidden": True})

        now = LEVELS.index(max((p["level"] for p in people), key=LEVELS.index, default="안전"))
        cur = LEVELS.index(self.level)
        if now >= cur:
            self.level, self.level_since = LEVELS[now], t
        elif t - self.level_since > HOLD.get(self.level, 0):
            self.level, self.level_since = LEVELS[now], t
        return self.level, MESSAGES[self.level], people
