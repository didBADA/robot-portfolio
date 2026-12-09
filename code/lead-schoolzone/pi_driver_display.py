"""⑦ 라즈베리파이 운전자 경고 화면 (도로변 표지판 / 반사경 뒤 작은 화면).

RDK X5 가 0.1초마다 UDP 5005 로 보내는 한 줄을 받아 전체 화면에 띄운다.
    {"level": 0~3, "text": "...", "speed_kmh": 31, "speed_1s_kmh": 29, "safe_kmh": 14, "child_eta_s": 0.8, ...}
level/text 만 와도 된다 (1학년 팀 약속 ② 그대로). 나머지는 있으면 아래 칸에 운전자용 속도로 보여준다.

1초 넘게 신호가 없으면 빨강 "시스템 점검 중 · 서행" (고장 나면 경고 쪽으로 = fail-safe).

준비 (파이에서 한 번):  sudo apt install -y fonts-nanum python3-tk
실행:                   python3 pi_driver_display.py            (Esc 종료, 키보드 0~3 으로 시험)
LED·부저 (선택):        python3 pi_driver_display.py --led 17 --buzzer 27
"""
import argparse
import json
import socket
import time
import tkinter as tk

COLORS = {0: "#1f9d3a", 1: "#f2c200", 2: "#ff7a00", 3: "#e02020", -1: "#e02020"}
FG = {0: "white", 1: "black", 2: "white", 3: "white", -1: "white"}
DEFAULT_TEXT = {0: "안전", 1: "주의 · 서행", 2: "어린이 주의", 3: "아이 돌출! 정지", -1: "시스템 점검 중 · 서행"}
TIMEOUT_S = 1.0


class Display:
    def __init__(self, port, windowed=False, led=None, buzzer=None):
        self.root = tk.Tk()
        self.root.title("어린이보호구역 경고")
        if not windowed:
            self.root.attributes("-fullscreen", True)
            self.root.config(cursor="none")
        else:
            self.root.geometry("1024x600")
        self.root.bind("<Escape>", lambda e: self.root.destroy())
        for k in "0123":
            self.root.bind(k, lambda e, k=int(k): self._fake(k))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", port))
        self.sock.setblocking(False)
        self.msg, self.last_rx = {}, 0.0
        self.font = "NanumGothic"
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bg="black")
        self.canvas.pack(fill="both", expand=True)
        self.led = self.buzzer = None
        try:
            if led is not None or buzzer is not None:
                from gpiozero import LED, Buzzer
                self.led = LED(led) if led is not None else None
                self.buzzer = Buzzer(buzzer) if buzzer is not None else None
        except Exception as e:                       # gpiozero 없음 / 핀 오류 → 화면만
            print("[GPIO 사용 안 함]", e)
        self.root.after(50, self.loop)

    def _fake(self, level):
        self.msg, self.last_rx = {"level": level}, time.time()

    def loop(self):
        try:
            while True:
                data, _ = self.sock.recvfrom(4096)
                try:
                    self.msg = json.loads(data.decode("utf-8"))
                    self.last_rx = time.time()
                except ValueError:
                    pass
        except BlockingIOError:
            pass
        self.draw()
        self.root.after(50, self.loop)

    def draw(self):
        now = time.time()
        lost = now - self.last_rx > TIMEOUT_S
        lv = -1 if lost else int(self.msg.get("level", 0))
        blink_off = lv in (2, 3, -1) and int(now * 2) % 2 == 1          # 0.5초 간격 깜빡임
        bg = "black" if blink_off else COLORS[lv]
        fg = COLORS[lv] if blink_off else FG[lv]
        text = DEFAULT_TEXT[-1] if lost else (self.msg.get("text") or DEFAULT_TEXT[lv])
        c = self.canvas
        c.delete("all")
        W, H = max(c.winfo_width(), 400), max(c.winfo_height(), 300)
        top = int(H * 0.62)
        c.create_rectangle(0, 0, W, top, fill=bg, width=0)
        size = max(int(H * 0.12), 20) if len(text) <= 10 else max(int(H * 0.085), 16)
        c.create_text(W // 2, top // 2, text=text, fill=fg, font=(self.font, size, "bold"), width=W - 40)
        # 아래: 운전자용 속도
        c.create_rectangle(0, top, W, H, fill="#111111", width=0)
        m = {} if lost else self.msg
        sp, safe, sp1 = m.get("speed_kmh"), m.get("safe_kmh"), m.get("speed_1s_kmh")
        eta = m.get("child_eta_s")
        y1, y2 = top + (H - top) * 0.35, top + (H - top) * 0.78
        fs = max(int(H * 0.07), 14)
        if sp is not None:
            c.create_text(W * 0.27, y1, text=f"{sp:.0f}", fill="white", font=(self.font, int(fs * 1.6), "bold"))
            c.create_text(W * 0.27, y2, text="지금 속도 km/h" + (f" (1초 뒤 {sp1:.0f})" if sp1 is not None else ""),
                          fill="#bbbbbb", font=(self.font, int(fs * 0.5)))
        if safe is not None:
            over = sp is not None and sp > safe + 1
            col = "#ff4040" if over else "#40d060"
            c.create_text(W * 0.73, y1, text=f"{safe:.0f} 이하", fill=col, font=(self.font, int(fs * 1.4), "bold"))
            c.create_text(W * 0.73, y2, text="멈출 수 있는 속도 km/h", fill="#bbbbbb", font=(self.font, int(fs * 0.5)))
        if eta is not None and lv >= 2:
            c.create_text(W // 2, top - fs * 0.6, text=f"아이 {eta:.1f}초 뒤 차도", fill=fg,
                          font=(self.font, int(fs * 0.6), "bold"))
        on = lv >= 2 and not blink_off
        if self.led:
            self.led.value = on or lost
        if self.buzzer:
            self.buzzer.value = on and lv == 3

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--windowed", action="store_true", help="노트북에서 창으로 시험")
    ap.add_argument("--led", type=int, default=None, help="LED GPIO 번호 (예: 17)")
    ap.add_argument("--buzzer", type=int, default=None, help="부저 GPIO 번호 (예: 27)")
    a = ap.parse_args()
    Display(a.port, a.windowed, a.led, a.buzzer).run()
