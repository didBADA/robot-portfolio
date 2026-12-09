"""GRU v4 예측기 (numpy만 사용) — RDK X5/라즈베리파이 CPU에서 실행. torch 필요 없음."""
import numpy as np
from math import erf, sqrt

OBS, PRED, DT, MIN_OBS = 10, 20, 0.1, 4


def _sig(x):
    return 1.0 / (1.0 + np.exp(-x))


class GRUPredictor:
    def __init__(self, path):
        d = np.load(path)
        g = lambda k: d[k].astype(np.float64)
        self.Wi, self.bi = g("inp.weight"), g("inp.bias")
        self.eWih, self.eWhh = g("enc.weight_ih_l0"), g("enc.weight_hh_l0")
        self.ebih, self.ebhh = g("enc.bias_ih_l0"), g("enc.bias_hh_l0")
        self.dWih, self.dWhh = g("dec.weight_ih"), g("dec.weight_hh")
        self.dbih, self.dbhh = g("dec.bias_ih"), g("dec.bias_hh")
        self.Wo, self.bo = g("out.weight"), g("out.bias")
        self.k = float(d["sigma_scale"]) if "sigma_scale" in d.files else 1.0
        self.H = self.Wi.shape[0]

    @staticmethod
    def _cell(x, h, Wih, Whh, bih, bhh):
        gi, gh = Wih @ x + bih, Whh @ h + bhh
        H = h.shape[0]
        r = _sig(gi[:H] + gh[:H])
        z = _sig(gi[H:2 * H] + gh[H:2 * H])
        n = np.tanh(gi[2 * H:] + r * gh[2 * H:])
        return (1 - z) * n + z * h

    def _local(self, hist):
        hist = np.asarray(hist, float)[-OBS:]
        L = len(hist)
        w = np.zeros((OBS, 2))
        w[OBS - L:] = hist
        w[:OBS - L] = hist[0]
        origin = w[-1].copy()
        w = w - origin
        dv = w[-1] - w[-4]
        th = 0.0 if np.linalg.norm(dv) < 0.05 else np.arctan2(dv[1], dv[0])
        c, s = np.cos(th), np.sin(th)
        R = np.array([[c, -s], [s, c]])
        return w @ R, R, origin, L

    def predict(self, hist, edge_y=None):
        if len(hist) < MIN_OBS:
            raise ValueError(f"위치가 {MIN_OBS}개(0.3초) 이상 필요해요")
        local, R, origin, L = self._local(hist)
        f = np.zeros((OBS - 1, 4))
        if edge_y is not None:
            wy = origin[1] + R[1, 0] * local[:, 0] + R[1, 1] * local[:, 1]
            f[:, 0] = np.clip(edge_y - wy[1:], -3, 3) / 3
            f[:, 1:3] = [R[1, 0], R[1, 1]]
            f[:, 3] = 1.0
        vel = (local[1:] - local[:-1]) * 10
        valid = (np.arange(OBS - 1) >= OBS - L).astype(float)[:, None]
        h = np.zeros(self.H)
        for t in range(OBS - 1):
            x = np.maximum(self.Wi @ np.r_[vel[t] * valid[t], valid[t], f[t]] + self.bi, 0)
            h = self._cell(x, h, self.eWih, self.eWhh, self.ebih, self.ebhh)
        ctx, step, pos = f[-1], vel[-1], np.zeros(2)
        mus, logs = [], []
        for _ in range(PRED):
            h = self._cell(np.r_[step, ctx], h, self.dWih, self.dWhh, self.dbih, self.dbhh)
            o = self.Wo @ h + self.bo
            step = o[:2]
            pos = pos + step * DT
            mus.append(pos.copy())
            logs.append(o[2:])
        mu = np.array(mus)
        sig = np.exp(np.clip(np.array(logs), -4, 3))
        sig = np.sqrt(np.cumsum(sig ** 2, 0) * DT + 1e-4) * self.k
        mu_w = mu @ R.T + origin
        sig_w = np.sqrt((sig[:, :1] * R[:, 0]) ** 2 + (sig[:, 1:] * R[:, 1]) ** 2)
        return mu_w, sig_w

    def prob_cross(self, hist, edge_y, road="-y"):
        hist = np.asarray(hist, float).copy()
        if road == "-y":
            hist[:, 1] *= -1
            edge_y = -edge_y
        mu, sig = self.predict(hist, edge_y)
        z = (mu[:, 1] - edge_y) / np.maximum(sig[:, 1], 1e-6)
        return float(max(0.5 * (1 + erf(v / sqrt(2))) for v in z))
