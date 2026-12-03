# -*- coding: utf-8 -*-
"""
NEON PUYO 싱글 모듈 v5.6.0  (tetris.py 와 같은 폴더에 두세요)
- 원작 클래식 6x12 보드 (+ 13번째 유령줄), 4색 고정, 3열 최상단(X) 차면 게임오버
- 완전 원작 조작: 하드드롭/고스트 없음, 소프트드롭(+1점/칸), 벽차기·바닥차기·2연타 퀵턴, 치기리(분리 낙하)
- 원작 점수 방식: 지운 뿌요 수 x 10 x max(1, 연쇄 보너스 + 연결 보너스 + 색 보너스) + 전삭제(+2,100점)
- 네온 테마 연동, 연쇄/전삭제 연출, 점진 가속 (기록·통계·업적 없음)
"""
import math
import time
import random
import collections
import tkinter as tk

VERSION = "5.6.0"                # tetris.py 가 시작할 때 같은 값으로 덮어써요

# ==========================================================
# 1. 상수 및 원작 점수표 (뿌요뿌요 통 / 클래식 기준)
# ==========================================================
PUYO_W = 6
PUYO_VISIBLE_H = 12
PUYO_TOTAL_H = 13                # row 0 = 13번째 유령줄(연쇄 제외), row 1..12 = 가시 보드
SPAWN_X = 2                      # 3번째 열 (0-based)
DEAD_ROW = 1                     # 가시 맨 위 행 (X 마크)
NUM_COLORS = 4                   # 4색 고정 (1:빨강, 2:초록, 3:파랑, 4:노랑)

# 방향: 0=위, 1=오른쪽, 2=아래, 3=왼쪽 (시계 방향)
DIR_OFFSETS = ((0, -1), (1, 0), (0, 1), (-1, 0))

# 원작 연쇄 보너스 (인덱스 = 연쇄 수, 19연쇄 이상은 512)
CHAIN_POWER = (
    0, 0, 8, 16, 32, 64, 96, 128, 160, 192,
    224, 256, 288, 320, 352, 384, 416, 448, 480, 512,
)
# 원작 연결 보너스 (그룹 크기별, 11개 이상은 10)
GROUP_BONUS = {4: 0, 5: 2, 6: 3, 7: 4, 8: 5, 9: 6, 10: 7}
# 원작 색 보너스 (동시 삭제 색 수별)
COLOR_BONUS = {1: 0, 2: 3, 3: 6, 4: 12, 5: 24}
ALL_CLEAR_BONUS = 2100

QUICK_TURN_WINDOW = 0.45         # 양쪽 막힘 시 2연타 180도 퀵턴 인정 시간(초)
LOCK_DELAY = 0.42                # 바닥 착지 후 자연 고정 유예 시간(초)
MAX_LOCK_RESETS = 6              # 착지 유예 리셋 상한
SOFT_DROP_MS = 45                # 소프트드롭 반복 간격(ms)
MAX_LEVEL = 15

# 네온 뿌요 팔레트 (1~4: 빨강, 초록, 파랑, 노랑)
PUYO_COLORS = {
    1: ("#FF3B6B", "#FF9BB3", "#8A1030"),   # 네온 레드/핑크
    2: ("#2BFF88", "#A8FFCE", "#0C7A3D"),   # 네온 그린
    3: ("#29C7FF", "#A8E8FF", "#0E5A8A"),   # 네온 블루/시안
    4: ("#FFD93D", "#FFF2A8", "#8F6B00"),   # 네온 옐로우
}


def _mix_hex(c1, c2, ratio):
    c1 = c1.lstrip("#")
    c2 = c2.lstrip("#")
    r = int(int(c1[0:2], 16) * (1 - ratio) + int(c2[0:2], 16) * ratio)
    g = int(int(c1[2:4], 16) * (1 - ratio) + int(c2[2:4], 16) * ratio)
    b = int(int(c1[4:6], 16) * (1 - ratio) + int(c2[4:6], 16) * ratio)
    return f"#{r:02x}{g:02x}{b:02x}"


def level_gravity_ms(level):
    """레벨별 자연 낙하 간격(ms): LV1 760ms → LV15 110ms 점진 가속"""
    lv = max(1, min(MAX_LEVEL, int(level)))
    return max(110, int(760 * (0.875 ** (lv - 1))))


def calc_puyo_score(groups, chain):
    """원작 뿌요뿌요 점수 공식 계산.
    groups: [(color, [(x, y), ...]), ...]
    반환: (gained_score, total_puyos, multiplier, (chain_b, group_b, color_b))"""
    if not groups or chain <= 0:
        return 0, 0, 1, (0, 0, 0)
    total_puyos = sum(len(cells) for _, cells in groups)
    cb = CHAIN_POWER[chain] if chain < len(CHAIN_POWER) else CHAIN_POWER[-1]
    gb = sum(GROUP_BONUS.get(len(cells), 10) for _, cells in groups)
    colors = len({color for color, _ in groups})
    colb = COLOR_BONUS.get(colors, 24)
    mult = max(1, min(999, cb + gb + colb))
    return total_puyos * 10 * mult, total_puyos, mult, (cb, gb, colb)


# ==========================================================
# 2. PuyoCore — 순수 게임 로직 (Tkinter 무의존)
# ==========================================================
class PuyoCore:
    """뿌요뿌요 싱글 게임 규칙·보드·연쇄·원작 점수 전담."""

    def __init__(self, seed=None):
        self.seed = seed if seed is not None else random.getrandbits(32)
        self.rng = random.Random(self.seed)
        self.reset()

    def reset(self):
        self.board = [[0] * PUYO_W for _ in range(PUYO_TOTAL_H)]
        self.queue = collections.deque()
        self.score = 0
        self.cleared_puyos = 0
        self.level = 1
        self.chain = 0
        self.max_chain = 0
        self.all_clears = 0
        self.pairs_placed = 0
        self.game_over = False
        self.active = False

        # 현재 조작 중인 뿌요 쌍 (축 + 자식)
        self.px = SPAWN_X
        self.py = DEAD_ROW
        self.pdir = 0
        self.p_color = 1
        self.c_color = 1
        self._last_blocked_rot = (0, 0.0)    # (delta, timestamp) 2연타 퀵턴용

        self._refill_queue()
        self.spawn_pair()

    # ---------------- 큐 / 생성 ----------------
    def _refill_queue(self):
        while len(self.queue) < 4:
            self.queue.append((
                self.rng.randint(1, NUM_COLORS),
                self.rng.randint(1, NUM_COLORS),
            ))

    def next_pairs(self, count=2):
        self._refill_queue()
        return list(self.queue)[:count]

    def child_pos(self, px=None, py=None, pdir=None):
        x = self.px if px is None else px
        y = self.py if py is None else py
        d = self.pdir if pdir is None else pdir
        dx, dy = DIR_OFFSETS[d % 4]
        return x + dx, y + dy

    def pair_cells(self, px=None, py=None, pdir=None):
        x = self.px if px is None else px
        y = self.py if py is None else py
        cx, cy = self.child_pos(x, y, pdir)
        return (x, y), (cx, cy)

    def _cell_free(self, x, y):
        if x < 0 or x >= PUYO_W or y < 0 or y >= PUYO_TOTAL_H:
            return False
        return self.board[y][x] == 0

    def _pair_fits(self, px, py, pdir):
        (x1, y1), (x2, y2) = self.pair_cells(px, py, pdir)
        return self._cell_free(x1, y1) and self._cell_free(x2, y2)

    def spawn_pair(self):
        """새 뿌요 쌍 생성. 3열 최상단(DEAD_ROW, SPAWN_X)이 이미 차 있으면 게임오버."""
        if self.board[DEAD_ROW][SPAWN_X] != 0:
            self.active = False
            self.game_over = True
            return False
        self._refill_queue()
        pc, cc = self.queue.popleft()
        self._refill_queue()
        self.px = SPAWN_X
        self.py = DEAD_ROW
        self.pdir = 0
        self.p_color = pc
        self.c_color = cc
        self.chain = 0
        self._last_blocked_rot = (0, 0.0)
        self.active = True
        return True

    # ---------------- 이동 / 회전 / 낙하 ----------------
    def move(self, dx):
        if not self.active or self.game_over:
            return False
        if self._pair_fits(self.px + dx, self.py, self.pdir):
            self.px += dx
            self._last_blocked_rot = (0, 0.0)
            return True
        return False

    def rotate(self, delta, now=None):
        """원작 회전: 제자리 → 벽차기/바닥차기 → 양쪽 막힘 시 2연타 180도 퀵턴."""
        if not self.active or self.game_over:
            return False
        now = time.perf_counter() if now is None else now
        delta = 1 if delta >= 0 else -1
        nd = (self.pdir + delta) % 4

        # 1) 기본 회전 + 원작 벽차기 / 바닥차기
        kicks = [(0, 0)]
        if nd == 1:
            kicks.append((-1, 0))
        elif nd == 3:
            kicks.append((1, 0))
        elif nd == 2:
            kicks.append((0, -1))
        # 세로에서 가로로 돌릴 때 좌우 1칸 밀어내기 보강
        if nd == 0 and self.py == 0:
            kicks.append((0, 1))

        for kx, ky in kicks:
            if self._pair_fits(self.px + kx, self.py + ky, nd):
                self.px += kx
                self.py += ky
                self.pdir = nd
                self._last_blocked_rot = (0, 0.0)
                return True

        # 2) 양쪽이 다 막혀 세로 상태에서 가로 회전 불가 → 2연타 퀵턴 (180도 뒤집기)
        if self.pdir in (0, 2):
            prev_d, prev_t = self._last_blocked_rot
            if prev_d == delta and (now - prev_t) <= QUICK_TURN_WINDOW:
                flip_dir = (self.pdir + 2) % 4
                flip_kicks = [(0, 0), (0, -1), (0, 1)] if flip_dir == 2 else [(0, 0), (0, 1), (0, -1)]
                for kx, ky in flip_kicks:
                    if self._pair_fits(self.px + kx, self.py + ky, flip_dir):
                        self.px += kx
                        self.py += ky
                        self.pdir = flip_dir
                        self._last_blocked_rot = (0, 0.0)
                        return True
            self._last_blocked_rot = (delta, now)
        return False

    def is_grounded(self):
        if not self.active:
            return False
        return not self._pair_fits(self.px, self.py + 1, self.pdir)

    def gravity_step(self):
        """자연 낙하 1칸. 이동하면 True, 바닥에 닿았으면 False."""
        if not self.active or self.game_over:
            return False
        if self._pair_fits(self.px, self.py + 1, self.pdir):
            self.py += 1
            return True
        return False

    def soft_drop(self):
        """소프트드롭 1칸 (+1점). 이동하면 True, 이미 바닥이면 False."""
        if not self.active or self.game_over:
            return False
        if self._pair_fits(self.px, self.py + 1, self.pdir):
            self.py += 1
            self.score += 1
            return True
        return False

    # ---------------- 착지 / 치기리(중력) / 연쇄 ----------------
    def lock_pair(self):
        """현재 뿌요 쌍을 보드에 고정하고 중력(치기리) 낙하 여부를 반환.
        반환: dropped_count (분리 낙하한 뿌요 칸 수)"""
        if not self.active:
            return 0
        (x1, y1), (x2, y2) = self.pair_cells()
        if 0 <= y1 < PUYO_TOTAL_H and 0 <= x1 < PUYO_W:
            self.board[y1][x1] = self.p_color
        if 0 <= y2 < PUYO_TOTAL_H and 0 <= x2 < PUYO_W:
            self.board[y2][x2] = self.c_color
        self.active = False
        self.pairs_placed += 1
        return self.apply_gravity()

    def apply_gravity(self):
        """모든 열에 중력 적용 (빈 칸 위로 떠 있는 뿌요를 아래로 내림).
        반환: 아래로 떨어진 뿌요 수."""
        moved = 0
        for x in range(PUYO_W):
            write_y = PUYO_TOTAL_H - 1
            for y in range(PUYO_TOTAL_H - 1, -1, -1):
                c = self.board[y][x]
                if c != 0:
                    if y != write_y:
                        self.board[write_y][x] = c
                        self.board[y][x] = 0
                        moved += 1
                    write_y -= 1
        return moved

    def find_groups(self):
        """가시 영역(row 1..12)에서 같은 색 4개 이상 연결된 그룹 목록 반환.
        원작 규칙: 13번째 유령줄(row 0)은 연쇄 연결 및 삭제 대상에서 제외."""
        visited = [[False] * PUYO_W for _ in range(PUYO_TOTAL_H)]
        groups = []
        for y in range(DEAD_ROW, PUYO_TOTAL_H):
            for x in range(PUYO_W):
                color = self.board[y][x]
                if color == 0 or visited[y][x]:
                    continue
                comp = []
                dq = collections.deque([(x, y)])
                visited[y][x] = True
                while dq:
                    cx, cy = dq.popleft()
                    comp.append((cx, cy))
                    for dx, dy in DIR_OFFSETS:
                        nx, ny = cx + dx, cy + dy
                        if (0 <= nx < PUYO_W and DEAD_ROW <= ny < PUYO_TOTAL_H
                                and not visited[ny][nx] and self.board[ny][nx] == color):
                            visited[ny][nx] = True
                            dq.append((nx, ny))
                if len(comp) >= 4:
                    groups.append((color, comp))
        return groups

    def clear_groups(self, groups, elapsed_sec=0.0):
        """발견된 그룹들을 보드에서 제거하고 원작 점수를 반영.
        반환: 결과 dict (chain, gained, puyos, mult, bonuses, level_up, cells)"""
        if not groups:
            return None
        self.chain += 1
        if self.chain > self.max_chain:
            self.max_chain = self.chain
        gained, puyos, mult, bonuses = calc_puyo_score(groups, self.chain)
        cells = []
        for color, comp in groups:
            for x, y in comp:
                self.board[y][x] = 0
                cells.append((x, y, color))
        self.score += gained
        self.cleared_puyos += puyos
        level_up = self.update_level(elapsed_sec)
        return {
            "chain": self.chain,
            "gained": gained,
            "puyos": puyos,
            "mult": mult,
            "bonuses": bonuses,
            "level_up": level_up,
            "cells": cells,
        }

    def is_board_empty(self):
        """가시 보드(row 1..12)가 완전히 비었는지 (전삭제 판정)"""
        for y in range(DEAD_ROW, PUYO_TOTAL_H):
            for x in range(PUYO_W):
                if self.board[y][x] != 0:
                    return False
        return True

    def finish_chain_cycle(self):
        """연쇄가 끝난 직후 호출: 전삭제 보너스 체크 + 게임오버 판정 + 다음 쌍 생성.
        반환: {"all_clear": bool, "game_over": bool}"""
        all_clear = False
        if self.chain > 0 and self.is_board_empty():
            all_clear = True
            self.all_clears += 1
            self.score += ALL_CLEAR_BONUS
        if self.board[DEAD_ROW][SPAWN_X] != 0:
            self.game_over = True
            self.active = False
            return {"all_clear": all_clear, "game_over": True}
        ok = self.spawn_pair()
        return {"all_clear": all_clear, "game_over": not ok}

    def update_level(self, elapsed_sec=0.0):
        """삭제 뿌요 수(28개당 +1)와 경과 시간(45초당 +1)으로 점진 가속. 레벨업 시 True."""
        lv_clear = self.cleared_puyos // 28 + 1
        lv_time = int(max(0.0, elapsed_sec) // 45) + 1
        new_lv = max(1, min(MAX_LEVEL, max(self.level, lv_clear, lv_time)))
        if new_lv > self.level:
            self.level = new_lv
            return True
        return False


# ==========================================================
# 3. PuyoView — Tkinter 네온 UI (tetris.py 페이지로 마운트)
# ==========================================================
class PuyoView:
    """NEON TETRIS 앱의 페이지 영역 위에서 동작하는 뿌요뿌요 싱글 뷰."""

    def __init__(self, app, page):
        self.app = app
        self.page = page
        self.th = app.th
        self.alive = True
        self.core = PuyoCore()

        self.phase = "play"              # play / fall / flash / paused / over
        self.start_ts = time.perf_counter()
        self.pause_ts = 0.0
        self.paused_total = 0.0

        self.last_grav_ts = time.perf_counter()
        self.lock_ts = None
        self.lock_resets = 0
        self.phase_until = 0.0
        self.pending_groups = []
        self.flash_tick = 0

        # 이펙트 (팝 파티클 & 연쇄/전삭제 텍스트 팝업)
        self.particles = []              # [x, y, vx, vy, color, life, max_life, r]
        self.banners = []                # [text, sub, color, life, max_life, y_off]

        # 타이머 핸들
        self.loop_job = None
        self.rep_job = None
        self.rep_key = None
        self.soft_job = None

        self._build_ui()
        self._update_hud()
        self.draw()
        self.app.audio.set_track("game")
        self._schedule_loop()

    # ---------------- 수명 / 정리 ----------------
    def close(self):
        self.alive = False
        self._stop_move_rep()
        self._stop_soft_rep()
        if self.loop_job is not None:
            try:
                self.app.root.after_cancel(self.loop_job)
            except Exception:
                pass
            self.loop_job = None

    def elapsed_sec(self):
        now = self.pause_ts if self.phase == "paused" else time.perf_counter()
        return max(0.0, now - self.start_ts - self.paused_total)

    # ---------------- UI 구성 ----------------
    def _build_ui(self):
        th = self.th
        s = self.app.scale
        body = self.app.page_header(self.page, "NEON PUYO  (싱글)", back=self.app.show_menu)

        main = tk.Frame(body, bg=th["C_PANEL"])
        main.pack(expand=True, fill="both")

        # 셀 크기 계산 (6x12 보드가 페이지 높이에 딱 맞도록)
        pw, ph = self.app.page_size()
        avail_h = max(300, ph - int(110 * s))
        avail_w = max(240, pw - int(260 * s))
        self.cell = max(24, min(52, avail_h // PUYO_VISIBLE_H, avail_w // PUYO_W))

        left = tk.Frame(main, bg=th["C_PANEL"])
        left.pack(side="left", expand=True, padx=(8, 12))

        cw = PUYO_W * self.cell
        ch = PUYO_VISIBLE_H * self.cell
        self.cv = tk.Canvas(
            left, width=cw, height=ch, bg=th["C_BG"],
            highlightthickness=2, highlightbackground=th["C_CYAN"],
        )
        self.cv.pack()

        right = tk.Frame(main, bg=th["C_PANEL"], width=int(210 * s))
        right.pack(side="left", fill="y", padx=(4, 8), pady=4)

        # NEXT 2쌍 캔버스
        self.app.lbl(right, "NEXT", 11, True, fg=th["C_CYAN"], anchor="w").pack(fill="x")
        nc = max(20, int(self.cell * 0.78))
        self.ncell = nc
        self.next_cv = tk.Canvas(
            right, width=int(nc * 4.4), height=int(nc * 2.8), bg=th["C_BG"],
            highlightthickness=1, highlightbackground=th["C_GRID"],
        )
        self.next_cv.pack(anchor="w", pady=(3, 10))

        # 점수 / 상태 표시
        self.lbl_score = self.app.lbl(right, "0", 20, True, fg=th["C_CYAN"], anchor="w")
        self.app.lbl(right, "SCORE", 9, True, fg=th["C_PINK"], anchor="w").pack(fill="x")
        self.lbl_score.pack(fill="x", pady=(0, 8))

        info_box = tk.Frame(right, bg=th["C_PANEL"])
        info_box.pack(fill="x", pady=(0, 10))
        info_box.columnconfigure(1, weight=1)
        self.lbl_lv = self._stat_row(info_box, 0, "LEVEL", "1")
        self.lbl_chain = self._stat_row(info_box, 1, "MAX CHAIN", "0")
        self.lbl_clear = self._stat_row(info_box, 2, "CLEARED", "0")
        self.lbl_ac = self._stat_row(info_box, 3, "ALL CLEAR", "0")

        # 버튼
        btns = tk.Frame(right, bg=th["C_PANEL"])
        btns.pack(fill="x", pady=(4, 10))
        self.btn_pause = self.app.make_button(
            btns, "⏸ 일시정지", self.toggle_pause, width=10, font=self.app.F(9, True))
        self.btn_pause.pack(side="left", padx=(0, 4))
        self.app.make_button(
            btns, "↻ 재시작", self.restart, width=9, font=self.app.F(9, True)).pack(side="left")

        # 조작 안내 (현재 테트리스 설정 키 연동 표시)
        k = self.app.keys
        guide = (
            f"이동: {k['왼쪽 이동'].upper()} / {k['오른쪽 이동'].upper()}\n"
            f"소프트드롭: {k['아래 이동'].upper()} (+1점)\n"
            f"회전: {k['시계 회전'].upper()} / {k['반시계 회전'].upper()}\n"
            f"퀵턴: 막힘 시 회전 2연타\n"
            f"일시정지: {k['일시정지'].upper()}  ·  재시작: R\n"
            f"※ 원작 룰 (하드드롭·고스트 없음)"
        )
        self.app.lbl(
            right, guide, 8,
            fg=_mix_hex(th["C_TEXT"], th["C_PANEL"], 0.3),
            justify="left", anchor="w",
        ).pack(fill="x", side="bottom", pady=(6, 0))

    def _stat_row(self, parent, row, title, val):
        th = self.th
        self.app.lbl(parent, title, 9, fg=_mix_hex(th["C_TEXT"], th["C_PANEL"], 0.25),
                     anchor="w").grid(row=row, column=0, sticky="w", pady=2)
        lbl = self.app.lbl(parent, val, 11, True, fg=th["C_TEXT"], anchor="e")
        lbl.grid(row=row, column=1, sticky="e", pady=2)
        return lbl

    # ---------------- 재시작 / 일시정지 ----------------
    def restart(self):
        self._stop_move_rep()
        self._stop_soft_rep()
        self.core = PuyoCore()
        self.phase = "play"
        self.start_ts = time.perf_counter()
        self.pause_ts = 0.0
        self.paused_total = 0.0
        self.last_grav_ts = time.perf_counter()
        self.lock_ts = None
        self.lock_resets = 0
        self.pending_groups = []
        self.particles.clear()
        self.banners.clear()
        self.btn_pause.config(text="⏸ 일시정지")
        self.app.audio.set_track("game")
        self._update_hud()
        self.draw()

    def toggle_pause(self):
        if self.phase == "over":
            return
        if self.phase == "paused":
            self.paused_total += time.perf_counter() - self.pause_ts
            self.phase = "play" if self.core.active else "fall"
            self.last_grav_ts = time.perf_counter()
            if self.lock_ts is not None:
                self.lock_ts = time.perf_counter()
            self.btn_pause.config(text="⏸ 일시정지")
            self.app.audio.set_track("game")
        else:
            self._stop_move_rep()
            self._stop_soft_rep()
            self.pause_ts = time.perf_counter()
            self.phase = "paused"
            self.btn_pause.config(text="▶ 계속")
            self.app.audio.set_track(None)
        self.draw()

    # ---------------- 키 입력 (app.keys + app.sens 연동) ----------------
    def _action_of(self, key):
        for act, k in self.app.keys.items():
            if k == key:
                return act
        return None

    def _stop_move_rep(self):
        if self.rep_job is not None:
            try:
                self.app.root.after_cancel(self.rep_job)
            except Exception:
                pass
        self.rep_job = None
        self.rep_key = None

    def _stop_soft_rep(self):
        if self.soft_job is not None:
            try:
                self.app.root.after_cancel(self.soft_job)
            except Exception:
                pass
        self.soft_job = None

    def _on_player_adjust(self):
        """바닥 착지 상태에서 이동/회전 시 제한적 락 딜레이 리셋"""
        if self.core.is_grounded():
            if self.lock_ts is not None and self.lock_resets < MAX_LOCK_RESETS:
                self.lock_ts = time.perf_counter()
                self.lock_resets += 1
        else:
            self.lock_ts = None

    def on_key(self, key):
        if not self.alive:
            return
        if key == "r":
            self.restart()
            return
        act = self._action_of(key)
        if act == "일시정지":
            self.toggle_pause()
            return
        if self.phase == "over":
            if key in ("space", "return"):
                self.restart()
            return
        if self.phase != "play" or not self.core.active:
            return

        if act == "왼쪽 이동":
            if self.core.move(-1):
                self._on_player_adjust()
                self.draw()
            self._start_move_rep(key, -1)
        elif act == "오른쪽 이동":
            if self.core.move(1):
                self._on_player_adjust()
                self.draw()
            self._start_move_rep(key, 1)
        elif act == "아래 이동":
            self._do_soft_drop()
            self._start_soft_rep(key)
        elif act == "시계 회전":
            if self.core.rotate(1):
                self.app.play("rotate")
                self._on_player_adjust()
                self.draw()
        elif act == "반시계 회전":
            if self.core.rotate(-1):
                self.app.play("rotate")
                self._on_player_adjust()
                self.draw()

    def _start_move_rep(self, key, dx):
        self._stop_move_rep()
        self.rep_key = key
        das = self.app.sens.get("das", 145)
        self.rep_job = self.app.root.after(das, lambda: self._repeat_move(key, dx))

    def _repeat_move(self, key, dx):
        self.rep_job = None
        if not self.alive or self.phase != "play" or key not in self.app.held:
            self.rep_key = None
            return
        if self.core.active and self.core.move(dx):
            self._on_player_adjust()
            self.draw()
        arr = self.app.sens.get("arr", 38)
        self.rep_job = self.app.root.after(arr, lambda: self._repeat_move(key, dx))

    def _start_soft_rep(self, key):
        self._stop_soft_rep()
        self.soft_job = self.app.root.after(SOFT_DROP_MS, lambda: self._repeat_soft(key))

    def _repeat_soft(self, key):
        self.soft_job = None
        if not self.alive or self.phase != "play" or key not in self.app.held:
            return
        self._do_soft_drop()
        if self.alive and self.phase == "play" and key in self.app.held:
            self.soft_job = self.app.root.after(SOFT_DROP_MS, lambda: self._repeat_soft(key))

    def _do_soft_drop(self):
        if not self.core.active:
            return
        if self.core.soft_drop():
            self.last_grav_ts = time.perf_counter()
            self.lock_ts = None
            self._update_hud()
            self.draw()
        else:
            # 원작 감성: 바닥에서 소프트드롭 누르면 즉시 착지
            self._lock_current()

    # ---------------- 착지 / 연쇄 진행 ----------------
    def _lock_current(self):
        self._stop_soft_rep()
        self.lock_ts = None
        self.lock_resets = 0
        dropped = self.core.lock_pair()
        self.app.play("lock")
        if dropped > 0:
            self.phase = "fall"
            self.phase_until = time.perf_counter() + 0.14
        else:
            self._begin_chain_check()
        self.draw()

    def _begin_chain_check(self):
        groups = self.core.find_groups()
        if groups:
            self.pending_groups = groups
            self.flash_tick = 0
            self.phase = "flash"
            self.phase_until = time.perf_counter() + 0.28
        else:
            res = self.core.finish_chain_cycle()
            if res["all_clear"]:
                self.app.play("pc")
                self._add_banner("ALL CLEAR!", f"+{ALL_CLEAR_BONUS:,}", "#FFE45E")
            if res["game_over"]:
                self.phase = "over"
                self._stop_move_rep()
                self._stop_soft_rep()
                self.app.audio.set_track(None)
                self.app.play("gameover")
            else:
                self.phase = "play"
                self.last_grav_ts = time.perf_counter()
                self.lock_ts = None
                self.lock_resets = 0
            self._update_hud()
        self.draw()

    def _resolve_flash(self):
        res = self.core.clear_groups(self.pending_groups, self.elapsed_sec())
        self.pending_groups = []
        if res is None:
            self._begin_chain_check()
            return
        chain = res["chain"]
        gained = res["gained"]

        # 팝 파티클 생성
        if self.app.fx_particles:
            c = self.cell
            for gx, gy, col in res["cells"]:
                cx = gx * c + c * 0.5
                cy = (gy - DEAD_ROW) * c + c * 0.5
                base_col = PUYO_COLORS[col][0]
                for _ in range(5):
                    ang = random.uniform(0, math.tau)
                    spd = random.uniform(1.6, 5.2)
                    self.particles.append([
                        cx, cy, math.cos(ang) * spd, math.sin(ang) * spd - 1.2,
                        base_col, 14, 14, random.uniform(2.5, 4.8),
                    ])

        # 연쇄 배너 & 효과음
        if self.app.fx_combo:
            title = f"{chain} CHAIN!" if chain >= 2 else "POP!"
            sub = f"+{gained:,}  (×{res['mult']})"
            col = self.th["C_PINK"] if chain >= 3 else self.th["C_CYAN"]
            self._add_banner(title, sub, col)

        if chain >= 4:
            self.app.play("tetris", combo=chain)
        else:
            self.app.play("clear", combo=chain)
        if res["level_up"]:
            self.app.play("levelup")

        # 중력 적용 후 다음 연쇄 검사
        dropped = self.core.apply_gravity()
        self._update_hud()
        if dropped > 0:
            self.phase = "fall"
            self.phase_until = time.perf_counter() + 0.16
        else:
            self._begin_chain_check()
        self.draw()

    def _add_banner(self, title, sub, color):
        self.banners.append([title, sub, color, 26, 26, 0.0])

    # ---------------- 메인 틱 루프 (33ms ≈ 30fps) ----------------
    def _schedule_loop(self):
        if self.alive:
            self.loop_job = self.app.root.after(33, self._tick)

    def _tick(self):
        self.loop_job = None
        if not self.alive:
            return
        now = time.perf_counter()
        dirty = False

        # 파티클 & 배너 업데이트
        if self.particles:
            nxt = []
            for p in self.particles:
                p[0] += p[2]
                p[1] += p[3]
                p[3] += 0.35
                p[5] -= 1
                if p[5] > 0:
                    nxt.append(p)
            self.particles = nxt
            dirty = True
        if self.banners:
            nxt_b = []
            for b in self.banners:
                b[3] -= 1
                b[5] -= 1.2
                if b[3] > 0:
                    nxt_b.append(b)
            self.banners = nxt_b
            dirty = True

        if self.phase == "play" and self.core.active:
            if self.core.update_level(self.elapsed_sec()):
                self.app.play("levelup")
                self._update_hud()
            grav_sec = level_gravity_ms(self.core.level) / 1000.0
            if self.core.is_grounded():
                if self.lock_ts is None:
                    self.lock_ts = now
                elif now - self.lock_ts >= LOCK_DELAY:
                    self._lock_current()
                    dirty = True
            else:
                self.lock_ts = None
                if now - self.last_grav_ts >= grav_sec:
                    self.last_grav_ts = now
                    if self.core.gravity_step():
                        dirty = True
                    else:
                        self.lock_ts = now
        elif self.phase == "fall":
            if now >= self.phase_until:
                self._begin_chain_check()
                dirty = True
        elif self.phase == "flash":
            self.flash_tick += 1
            dirty = True
            if now >= self.phase_until:
                self._resolve_flash()

        if dirty:
            self.draw()
        self._schedule_loop()

    # ---------------- 렌더링 ----------------
    def _update_hud(self):
        self.lbl_score.config(text=f"{self.core.score:,}")
        self.lbl_lv.config(text=str(self.core.level))
        self.lbl_chain.config(text=str(self.core.max_chain))
        self.lbl_clear.config(text=str(self.core.cleared_puyos))
        self.lbl_ac.config(text=str(self.core.all_clears))

    def _draw_puyo(self, cv, x0, y0, size, color_id, links=0, flash=False, is_pivot=False):
        """네온 젤리 뿌요 1칸 그리기.
        links 비트마스크: 1=위, 2=오른, 4=아래, 8=왼 (같은 색 인접 시 부드럽게 연결)"""
        base, hi, dark = PUYO_COLORS[color_id]
        fill = "#FFFFFF" if flash else base
        pad = max(2, int(size * 0.08))

        # 인접 같은 색 연결 브릿지
        if not flash:
            cx = x0 + size * 0.5
            cy = y0 + size * 0.5
            half = size * 0.5 - pad
            if links & 1:
                cv.create_rectangle(cx - half * 0.72, y0, cx + half * 0.72, cy, fill=fill, outline="")
            if links & 2:
                cv.create_rectangle(cx, cy - half * 0.72, x0 + size, cy + half * 0.72, fill=fill, outline="")
            if links & 4:
                cv.create_rectangle(cx - half * 0.72, cy, cx + half * 0.72, y0 + size, fill=fill, outline="")
            if links & 8:
                cv.create_rectangle(x0, cy - half * 0.72, cx, cy + half * 0.72, fill=fill, outline="")

        # 본체 원
        cv.create_oval(
            x0 + pad, y0 + pad, x0 + size - pad, y0 + size - pad,
            fill=fill, outline=hi if is_pivot else dark, width=2 if is_pivot else 1,
        )
        if flash:
            return

        # 상단 네온 하이라이트
        cv.create_oval(
            x0 + size * 0.22, y0 + size * 0.16,
            x0 + size * 0.48, y0 + size * 0.34,
            fill=hi, outline="",
        )

        # 귀여운 눈동자 (색별 살짝 다른 형태 → 시인성 향상)
        ey1 = y0 + size * 0.38
        ey2 = y0 + size * 0.62
        ex_l1, ex_l2 = x0 + size * 0.25, x0 + size * 0.45
        ex_r1, ex_r2 = x0 + size * 0.55, x0 + size * 0.75
        cv.create_oval(ex_l1, ey1, ex_l2, ey2, fill="#FFFFFF", outline="")
        cv.create_oval(ex_r1, ey1, ex_r2, ey2, fill="#FFFFFF", outline="")
        pw = max(2, size * 0.08)
        cv.create_oval(ex_l1 + pw, ey1 + pw, ex_l2 - pw * 0.4, ey2 - pw * 0.4, fill="#10121C", outline="")
        cv.create_oval(ex_r1 + pw * 0.4, ey1 + pw, ex_r2 - pw, ey2 - pw * 0.4, fill="#10121C", outline="")

    def draw(self):
        if not self.alive:
            return
        th = self.th
        c = self.cell
        cv = self.cv
        cv.delete("all")

        cw = PUYO_W * c
        ch = PUYO_VISIBLE_H * c

        # 1) 배경 격자
        for x in range(1, PUYO_W):
            cv.create_line(x * c, 0, x * c, ch, fill=th["C_GRID"])
        for y in range(1, PUYO_VISIBLE_H):
            cv.create_line(0, y * c, cw, y * c, fill=th["C_GRID"])

        # 2) 3열 최상단 게임오버 X 마크 (SPAWN_X, row 0 in visible coords)
        x0, y0 = SPAWN_X * c, 0
        m = int(c * 0.24)
        xcol = _mix_hex(th["C_PINK"], th["C_BG"], 0.35)
        cv.create_line(x0 + m, y0 + m, x0 + c - m, y0 + c - m, fill=xcol, width=3)
        cv.create_line(x0 + c - m, y0 + m, x0 + m, y0 + c - m, fill=xcol, width=3)

        # 3) 깜빡임 대상 셀 집합
        flash_set = set()
        flash_on = (self.phase == "flash" and (self.flash_tick % 4) < 2)
        if self.phase == "flash":
            for _, comp in self.pending_groups:
                flash_set.update(comp)

        # 4) 고정된 보드 뿌요 그리기 (가시 영역 row 1..12)
        board = self.core.board
        for y in range(DEAD_ROW, PUYO_TOTAL_H):
            vy = y - DEAD_ROW
            for x in range(PUYO_W):
                col = board[y][x]
                if col == 0:
                    continue
                links = 0
                if y > DEAD_ROW and board[y - 1][x] == col:
                    links |= 1
                if x + 1 < PUYO_W and board[y][x + 1] == col:
                    links |= 2
                if y + 1 < PUYO_TOTAL_H and board[y + 1][x] == col:
                    links |= 4
                if x > 0 and board[y][x - 1] == col:
                    links |= 8
                self._draw_puyo(
                    cv, x * c, vy * c, c, col,
                    links=links, flash=(flash_on and (x, y) in flash_set),
                )

        # 5) 현재 조작 중인 뿌요 쌍 (고스트 없음!)
        if self.core.active and self.phase in ("play", "paused"):
            (px, py), (cx, cy) = self.core.pair_cells()
            if py >= DEAD_ROW:
                self._draw_puyo(cv, px * c, (py - DEAD_ROW) * c, c, self.core.p_color, is_pivot=True)
            if cy >= DEAD_ROW:
                self._draw_puyo(cv, cx * c, (cy - DEAD_ROW) * c, c, self.core.c_color)

        # 6) 팝 파티클
        for px, py, _, _, pcol, life, ml, r in self.particles:
            rr = max(1.0, r * (life / ml))
            cv.create_oval(px - rr, py - rr, px + rr, py + rr, fill=pcol, outline="")

        # 7) 연쇄 / 전삭제 팝업 배너
        for title, sub, bcol, life, ml, y_off in self.banners:
            by = ch * 0.42 + y_off
            cv.create_text(cw / 2 + 2, by + 2, text=title, fill="#000000", font=self.app.F(18, True))
            cv.create_text(cw / 2, by, text=title, fill=bcol, font=self.app.F(18, True))
            if sub:
                cv.create_text(cw / 2, by + int(24 * self.app.scale), text=sub,
                               fill=th["C_TEXT"], font=self.app.F(10, True))

        # 8) 일시정지 / 게임오버 오버레이
        if self.phase == "paused":
            cv.create_rectangle(0, 0, cw, ch, fill=th["C_BG"], stipple="gray50", outline="")
            cv.create_text(cw / 2, ch * 0.46, text="PAUSED", fill=th["C_CYAN"], font=self.app.F(22, True))
            cv.create_text(cw / 2, ch * 0.56, text="일시정지 키로 계속 · R 재시작",
                           fill=th["C_TEXT"], font=self.app.F(9, True))
        elif self.phase == "over":
            cv.create_rectangle(0, 0, cw, ch, fill=th["C_BG"], stipple="gray50", outline="")
            cv.create_text(cw / 2, ch * 0.36, text="GAME OVER", fill=th["C_PINK"], font=self.app.F(20, True))
            summary = (
                f"SCORE  {self.core.score:,}\n"
                f"MAX CHAIN  {self.core.max_chain}   ·   LV {self.core.level}\n"
                f"CLEARED  {self.core.cleared_puyos}"
            )
            cv.create_text(cw / 2, ch * 0.52, text=summary, fill=th["C_TEXT"],
                           font=self.app.F(10, True), justify="center")
            cv.create_text(cw / 2, ch * 0.68, text="R / Space: 다시 시작   ·   Esc: 메뉴",
                           fill=th["C_CYAN"], font=self.app.F(9, True))

        # 9) NEXT 2쌍 렌더링
        self._draw_next()

    def _draw_next(self):
        ncv = self.next_cv
        ncv.delete("all")
        pairs = self.core.next_pairs(2)
        nc = self.ncell
        if len(pairs) >= 1:
            pc, cc = pairs[0]
            self._draw_puyo(ncv, nc * 0.5, nc * 0.35, nc, cc)
            self._draw_puyo(ncv, nc * 0.5, nc * 1.40, nc, pc, is_pivot=True)
        if len(pairs) >= 2:
            pc2, cc2 = pairs[1]
            snc = int(nc * 0.76)
            self._draw_puyo(ncv, nc * 2.5, nc * 0.65, snc, cc2)
            self._draw_puyo(ncv, nc * 2.5, nc * 0.65 + snc * 1.05, snc, pc2, is_pivot=True)
