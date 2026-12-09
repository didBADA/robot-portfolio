"""카메라 흔들림 보정 (웹캠을 기둥·삼각대에 달면 바람·진동으로 화면이 계속 조금씩 움직인다).

12/3 웹캠 녹화에서 두 카메라가 함께 최대 130 px(640 px 화면) 움직였다. 보정(H)은 '기준 사진' 한 장에서 만든 것이므로
화면이 움직이면 발 위치가 몇 m씩 틀어진다. 그래서 매 프레임을 기준 사진에 맞춰(특징점 ORB + RANSAC 호모그래피)
'지금 화면 픽셀 → 기준 사진 픽셀' 변환 G 를 구하고, 발 위치에 G 를 먼저 곱한 뒤 지도 좌표로 바꾼다.

- 카메라가 제자리에서 돌기만 하면(기둥 흔들림) G 는 화면 전체에 정확히 맞는다.
- 계산은 320 px 로 줄인 흑백 영상에서 한다 (RDK CPU 로 카메라당 약 10~20 ms 예상, 실측 필요).
- 맞추기에 실패하면 직전 G 를 쓰고 stale 로 표시. 너무 오래 실패하면 None (보정 없이 원래 H).
"""
import os
import time

import cv2
import numpy as np


class Stabilizer:
    def __init__(self, reference, work_width=320, n_features=1500, min_inliers=25, max_shift_frac=0.4,
                 max_stale_s=3.0, mask_bottom_frac=0.0):
        if isinstance(reference, str):     # cv2.imread 는 윈도우에서 한글 경로를 못 읽어 np.fromfile 로 읽는다
            ref = cv2.imdecode(np.fromfile(reference, np.uint8), cv2.IMREAD_COLOR) if os.path.exists(reference) else None
        else:
            ref = reference
        if ref is None:
            raise FileNotFoundError(f"기준 사진을 열 수 없어요: {reference}")
        self.ref_size = (ref.shape[1], ref.shape[0])
        self.s = work_width / ref.shape[1]
        self.orb = cv2.ORB_create(n_features, fastThreshold=10)
        self.bf = cv2.BFMatcher(cv2.NORM_HAMMING)
        g = self._gray(ref)
        self.kr, self.dr = self.orb.detectAndCompute(g, self._mask(g, mask_bottom_frac))
        if self.dr is None or len(self.kr) < 50:
            raise ValueError("기준 사진에서 특징점을 충분히 못 찾았어요 (너무 밝거나 어두움)")
        self.min_inliers, self.max_shift = min_inliers, max_shift_frac * work_width
        self.max_stale_s, self.mask_bottom_frac = max_stale_s, mask_bottom_frac
        self.G, self.t_ok, self.inliers, self.fails, self.ms = None, -1e9, 0, 0, 0.0

    def _gray(self, img):
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        g = cv2.resize(g, None, fx=self.s, fy=self.s, interpolation=cv2.INTER_AREA)
        return cv2.createCLAHE(2.0, (8, 8)).apply(g)            # 밝기 차이(해·구름)에 덜 민감하게

    @staticmethod
    def _mask(g, bottom_frac):
        if bottom_frac <= 0:
            return None
        m = np.full(g.shape, 255, np.uint8)
        m[int(g.shape[0] * (1 - bottom_frac)):] = 0               # 지나가는 차·사람이 많은 아래쪽은 빼고 싶을 때
        return m

    def update(self, frame, t=None):
        """frame(지금 화면) → 기준 사진 픽셀로 보내는 3x3 G (원래 해상도 기준). 실패가 길면 None."""
        t = time.time() if t is None else t
        t0 = time.perf_counter()
        if frame.shape[1] != self.ref_size[0] or frame.shape[0] != self.ref_size[1]:
            frame = cv2.resize(frame, self.ref_size)
        g = self._gray(frame)
        k, d = self.orb.detectAndCompute(g, self._mask(g, self.mask_bottom_frac))
        G = None
        if d is not None and len(k) >= 20:
            ms = self.bf.knnMatch(d, self.dr, k=2)
            good = [m[0] for m in ms if len(m) == 2 and m[0].distance < 0.8 * m[1].distance]
            if len(good) >= self.min_inliers:
                a = np.float32([k[m.queryIdx].pt for m in good])
                b = np.float32([self.kr[m.trainIdx].pt for m in good])
                Hs, inl = cv2.findHomography(a, b, cv2.RANSAC, 2.5)
                n = int(inl.sum()) if inl is not None else 0
                if Hs is not None and n >= self.min_inliers and self._sane(Hs, g.shape):
                    S = np.diag([self.s, self.s, 1.0])
                    G = np.linalg.inv(S) @ Hs @ S
                    self.inliers = n
        self.ms = (time.perf_counter() - t0) * 1000
        if G is not None:
            self.G, self.t_ok, self.fails = G, t, 0
            return G
        self.fails += 1
        return self.G if t - self.t_ok <= self.max_stale_s else None

    def _sane(self, Hs, shape):
        h, w = shape
        c = np.float32([[0, 0], [w, 0], [w, h], [0, h]])[None]
        q = cv2.perspectiveTransform(c, Hs)[0]
        if np.max(np.linalg.norm(q - c[0], axis=1)) > self.max_shift:
            return False
        area = cv2.contourArea(q)
        return 0.7 < area / float(w * h) < 1.4

    @property
    def stale(self):
        return self.fails > 0


def apply_G(G, u, v):
    if G is None:
        return u, v
    p = G @ np.array([u, v, 1.0])
    return float(p[0] / p[2]), float(p[1] / p[2])
