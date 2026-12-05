# -*- coding: utf-8 -*-
"""
NEON PUYO 싱글/대전/AI 모듈 v5.10.0  (tetris.py 와 같은 폴더에 두세요)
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

VERSION = "5.10.0"                # tetris.py 가 시작할 때 같은 값으로 덮어써요

# ==========================================================
# 1. 상수 및 원작 점수표 (뿌요뿌요 통 / 클래식 기준)
# ==========================================================
PUYO_W = 6
PUYO_VISIBLE_H = 12
PUYO_TOTAL_H = 13                # row 0 = 13번째 유령줄(연쇄 제외), row 1..12 = 가시 보드
SPAWN_X = 2                      # 3번째 열 (0-based)
DEAD_ROW = 1                     # 가시 맨 위 행 (X 마크)
NUM_COLORS = 4                   # 4색 고정 (1:빨강, 2:초록, 3:파랑, 4:노랑)
OJAMA_COLOR = 5                  # 대전 전용 방해뿌요 (그룹으로 묶이지 않음)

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
COUNTDOWN_NUM_MS = 700           # 3·2·1 각 표시 시간(ms, 테트리스와 동일)
COUNTDOWN_GO_MS = 500            # START! 표시 시간(ms, 테트리스와 동일)

# 네온 뿌요 팔레트 (1~4: 빨강, 초록, 파랑, 노랑)
PUYO_COLORS = {
    1: ("#FF3B6B", "#FF9BB3", "#8A1030"),   # 네온 레드/핑크
    2: ("#2BFF88", "#A8FFCE", "#0C7A3D"),   # 네온 그린
    3: ("#29C7FF", "#A8E8FF", "#0E5A8A"),   # 네온 블루/시안
    4: ("#FFD93D", "#FFF2A8", "#8F6B00"),   # 네온 옐로우
    5: ("#9AA3B8", "#E6ECF8", "#4A5264"),   # 방해뿌요 (회색/실버)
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


def draw_puyo(cv, x0, y0, size, color_id, links=0, flash=False, is_pivot=False, dim=False, bg="#080814"):
    """네온 젤리 뿌요 1칸 그리기 (싱글/대전/관전 공용).
    links 비트마스크: 1=위, 2=오른, 4=아래, 8=왼 (방해뿌요 5는 연결 안 함)"""
    base, hi, dark = PUYO_COLORS.get(color_id, PUYO_COLORS[5])
    if dim:
        base = _mix_hex(base, bg, 0.58)
        hi = _mix_hex(hi, bg, 0.58)
        dark = _mix_hex(dark, bg, 0.58)
    fill = "#FFFFFF" if flash else base
    pad = max(1, int(size * 0.08))

    # 방해뿌요는 인접 연결 브릿지 없음
    if not flash and color_id != OJAMA_COLOR and links:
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
    if flash or size < 10:
        return

    # 상단 네온 하이라이트
    cv.create_oval(
        x0 + size * 0.22, y0 + size * 0.16,
        x0 + size * 0.48, y0 + size * 0.34,
        fill=hi, outline="",
    )

    if color_id == OJAMA_COLOR:
        # 방해뿌요는 반투명 느낌의 안쪽 링으로 구분
        ip = max(2, int(size * 0.24))
        cv.create_oval(
            x0 + ip, y0 + ip, x0 + size - ip, y0 + size - ip,
            fill="", outline=dark, width=1,
        )
        return

    # 귀여운 눈동자
    ey1 = y0 + size * 0.38
    ey2 = y0 + size * 0.62
    ex_l1, ex_l2 = x0 + size * 0.25, x0 + size * 0.45
    ex_r1, ex_r2 = x0 + size * 0.55, x0 + size * 0.75
    cv.create_oval(ex_l1, ey1, ex_l2, ey2, fill="#FFFFFF", outline="")
    cv.create_oval(ex_r1, ey1, ex_r2, ey2, fill="#FFFFFF", outline="")
    pw = max(1.5, size * 0.08)
    cv.create_oval(ex_l1 + pw, ey1 + pw, ex_l2 - pw * 0.4, ey2 - pw * 0.4, fill="#10121C", outline="")
    cv.create_oval(ex_r1 + pw * 0.4, ey1 + pw, ex_r2 - pw, ey2 - pw * 0.4, fill="#10121C", outline="")


# ==========================================================
# 2. PuyoCore — 순수 게임 로직 (Tkinter 무의존)
# ==========================================================
class PuyoCore:
    """뿌요뿌요 싱글 게임 규칙·보드·연쇄·원작 점수 전담."""

    def __init__(self, seed=None, puyo_div=70, puyo_max_drop=30):
        self.seed = seed if seed is not None else random.getrandbits(32)
        self.puyo_div = max(1, int(puyo_div))
        self.puyo_max_drop = max(1, int(puyo_max_drop))
        self.rng = random.Random(self.seed)
        self.ojama_rng = random.Random(self.seed ^ 0x5A3C9E17)
        self.reset()

    def reset(self):
        self.rng = random.Random(self.seed)
        self.ojama_rng = random.Random(self.seed ^ 0x5A3C9E17)
        self.board = [[0] * PUYO_W for _ in range(PUYO_TOTAL_H)]
        self.queue = collections.deque()
        self.score = 0
        self.cleared_puyos = 0
        self.level = 1
        self.chain = 0
        self.max_chain = 0
        self.all_clears = 0
        self.pairs_placed = 0
        self.incoming = 0
        self.attack_carry = 0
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
                if color == 0 or color == OJAMA_COLOR or visited[y][x]:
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
        popped_set = set()
        for color, comp in groups:
            for x, y in comp:
                self.board[y][x] = 0
                cells.append((x, y, color))
                popped_set.add((x, y))
        # 인접 가시 영역 방해뿌요(5) 함께 제거 (유령줄 제외)
        ojama_cells = []
        seen_ojama = set()
        for x, y in popped_set:
            for dx, dy in DIR_OFFSETS:
                nx, ny = x + dx, y + dy
                if (0 <= nx < PUYO_W and DEAD_ROW <= ny < PUYO_TOTAL_H
                        and (nx, ny) not in seen_ojama
                        and self.board[ny][nx] == OJAMA_COLOR):
                    self.board[ny][nx] = 0
                    seen_ojama.add((nx, ny))
                    ojama_cells.append((nx, ny, OJAMA_COLOR))
        self.score += gained
        self.cleared_puyos += puyos
        level_up = self.update_level(elapsed_sec)

        # 공격력 계산 + 즉시 상쇄 (소프트드롭 점수 미포함)
        total_pts = gained + self.attack_carry
        raw_atk = total_pts // self.puyo_div
        self.attack_carry = total_pts % self.puyo_div
        canceled = min(self.incoming, raw_atk)
        self.incoming -= canceled
        attack = raw_atk - canceled
        return {
            "chain": self.chain,
            "gained": gained,
            "puyos": puyos,
            "mult": mult,
            "bonuses": bonuses,
            "level_up": level_up,
            "cells": cells,
            "ojama_cells": ojama_cells,
            "attack": attack,
            "canceled": canceled,
        }

    def add_incoming(self, count):
        """받을 방해뿌요 누적"""
        n = max(0, int(count))
        if n > 0:
            self.incoming += n

    def drop_incoming(self):
        """받은 방해뿌요를 한 번에 최대 puyo_max_drop 개까지 낙하.
        꽉 찬 줄(6개 단위) + 나머지 무작위 열 배치 후 중력 적용. 배치된 개수 반환."""
        if self.incoming <= 0:
            return 0
        drop_n = min(self.incoming, self.puyo_max_drop)
        self.incoming -= drop_n
        full_rows = drop_n // PUYO_W
        rem = drop_n % PUYO_W
        col_counts = [full_rows] * PUYO_W
        if rem > 0:
            for col in self.ojama_rng.sample(range(PUYO_W), rem):
                col_counts[col] += 1
        placed = 0
        for x in range(PUYO_W):
            need = col_counts[x]
            if need <= 0:
                continue
            # 위쪽(row 0..12) 빈 칸에 채우고, 공간 부족분은 버림
            empty_ys = [y for y in range(PUYO_TOTAL_H) if self.board[y][x] == 0]
            for y in empty_ys[:need]:
                self.board[y][x] = OJAMA_COLOR
                placed += 1
        if placed > 0:
            self.apply_gravity()
        return placed

    def board_snapshot(self):
        """네트워크 전송용 9원소 스냅샷 (b, pi, r, x, y, sc, ln, inc, 'p')"""
        b = "".join(str(self.board[y][x]) for y in range(PUYO_TOTAL_H) for x in range(PUYO_W))
        pi = (self.p_color * 10 + self.c_color) if self.active else -1
        return (b, pi, self.pdir, self.px, self.py, self.score, self.cleared_puyos, self.incoming, "p")

    def is_board_empty(self):
        """가시 보드(row 1..12)가 완전히 비었는지 (전삭제 판정)"""
        for y in range(DEAD_ROW, PUYO_TOTAL_H):
            for x in range(PUYO_W):
                if self.board[y][x] != 0:
                    return False
        return True

    def finish_chain_cycle(self):
        """연쇄가 끝난 직후 호출: 전삭제 보너스 → (0연쇄 시) 방해뿌요 낙하 → 게임오버 판정 → 다음 쌍 생성.
        반환: {"all_clear": bool, "game_over": bool, "dropped_ojama": int, "ac_attack": int, "ac_canceled": int}"""
        all_clear = False
        ac_attack = 0
        ac_canceled = 0
        if self.chain > 0 and self.is_board_empty():
            all_clear = True
            self.all_clears += 1
            self.score += ALL_CLEAR_BONUS
            total_pts = ALL_CLEAR_BONUS + self.attack_carry
            raw_ac = total_pts // self.puyo_div
            self.attack_carry = total_pts % self.puyo_div
            ac_canceled = min(self.incoming, raw_ac)
            self.incoming -= ac_canceled
            ac_attack = raw_ac - ac_canceled
        # 원작 규칙: 뿌요를 못 터뜨린 턴(0연쇄)에만 남은 incoming 낙하
        dropped_ojama = 0
        if self.chain == 0 and self.incoming > 0:
            dropped_ojama = self.drop_incoming()
        if self.board[DEAD_ROW][SPAWN_X] != 0:
            self.game_over = True
            self.active = False
            return {
                "all_clear": all_clear, "game_over": True,
                "dropped_ojama": dropped_ojama, "ac_attack": ac_attack, "ac_canceled": ac_canceled,
            }
        ok = self.spawn_pair()
        return {
            "all_clear": all_clear, "game_over": not ok,
            "dropped_ojama": dropped_ojama, "ac_attack": ac_attack, "ac_canceled": ac_canceled,
        }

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

    def _make_core(self):
        return PuyoCore()

    def _header_title(self):
        return "NEON PUYO  (싱글)"

    def _header_back(self):
        return self.app.show_menu

    def _allow_pause_restart(self):
        return True

    def _build_extra_panel(self, main):
        pass

    def _on_chain_clear(self, res):
        pass

    def _on_cycle_done(self, res):
        pass

    def _on_extra_key(self, key):
        return False

    def _update_extra_hud(self):
        pass

    def __init__(self, app, page):
        self.app = app
        self.page = page
        self.th = app.th
        self.alive = True
        self.core = self._make_core()

        self.phase = "countdown"         # countdown / play / fall / flash / paused / over
        self.start_ts = time.perf_counter()
        self.pause_ts = 0.0
        self.paused_total = 0.0

        self.last_grav_ts = time.perf_counter()
        self.lock_ts = None
        self.lock_resets = 0
        self.phase_until = 0.0
        self.pending_groups = []
        self.flash_tick = 0
        self.count_num = 0
        self.count_text = ""
        self._resume_phase = "play"
        self._counting_from_pause = False

        # 이펙트 (팝 파티클 & 연쇄/전삭제 텍스트 팝업)
        self.particles = []              # [x, y, vx, vy, color, life, max_life, r]
        self.banners = []                # [text, sub, color, life, max_life, y_off]

        # 타이머 핸들
        self.loop_job = None
        self.rep_job = None
        self.rep_key = None
        self.soft_job = None
        self.count_job = None

        self._build_ui()
        self._update_hud()
        self.app.audio.set_track("game")
        self._schedule_loop()
        self.begin_countdown(resume_phase="play", from_pause=False)

    # ---------------- 수명 / 정리 ----------------
    def _cancel_countdown(self):
        if self.count_job is not None:
            try:
                self.app.root.after_cancel(self.count_job)
            except Exception:
                pass
            self.count_job = None

    def close(self):
        self.alive = False
        self._stop_move_rep()
        self._stop_soft_rep()
        self._cancel_countdown()
        if self.loop_job is not None:
            try:
                self.app.root.after_cancel(self.loop_job)
            except Exception:
                pass
            self.loop_job = None

    def elapsed_sec(self):
        if self.phase == "paused" or (self.phase == "countdown" and self._counting_from_pause):
            now = self.pause_ts
        elif self.phase == "countdown":
            return 0.0
        else:
            now = time.perf_counter()
        return max(0.0, now - self.start_ts - self.paused_total)

    # ---------------- 3-2-1 카운트다운 (테트리스와 동일 타이밍) ----------------
    def begin_countdown(self, resume_phase="play", from_pause=False):
        self._stop_move_rep()
        self._stop_soft_rep()
        self._cancel_countdown()
        self.phase = "countdown"
        self._resume_phase = resume_phase
        self._counting_from_pause = bool(from_pause)
        self.count_num = 3
        self.count_text = "3"
        self._countdown_step()

    def _countdown_step(self):
        self.count_job = None
        if not self.alive or self.phase != "countdown":
            return
        self.count_text = str(self.count_num) if self.count_num > 0 else "START!"
        self.draw()
        if self.count_num > 0:
            self.count_num -= 1
            self.count_job = self.app.root.after(COUNTDOWN_NUM_MS, self._countdown_step)
        else:
            self.count_job = self.app.root.after(COUNTDOWN_GO_MS, self._finish_countdown)

    def _finish_countdown(self):
        self.count_job = None
        if not self.alive or self.phase != "countdown":
            return
        now = time.perf_counter()
        if self._counting_from_pause:
            self.paused_total += now - self.pause_ts
        else:
            self.start_ts = now
        self._counting_from_pause = False
        self.count_text = ""
        self.phase = self._resume_phase
        self.last_grav_ts = now
        if self.lock_ts is not None:
            self.lock_ts = now
        if self.btn_pause is not None:
            self.btn_pause.config(text="⏸ 일시정지")
        self.app.audio.set_track("game")
        self.draw()

    # ---------------- UI 구성 ----------------
    def _build_ui(self):
        th = self.th
        s = self.app.scale
        body = self.app.page_header(self.page, self._header_title(), back=self._header_back())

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

        # 버튼 (대전에서는 일시정지/재시작 숨김)
        self.btn_pause = None
        if self._allow_pause_restart():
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
        self._build_extra_panel(main)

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
        self._cancel_countdown()
        self.core = PuyoCore()
        self.start_ts = time.perf_counter()
        self.pause_ts = 0.0
        self.paused_total = 0.0
        self.last_grav_ts = time.perf_counter()
        self.lock_ts = None
        self.lock_resets = 0
        self.pending_groups = []
        self.particles.clear()
        self.banners.clear()
        if self.btn_pause is not None:
            self.btn_pause.config(text="⏸ 일시정지")
        self.app.audio.set_track("game")
        self._update_hud()
        self.begin_countdown(resume_phase="play", from_pause=False)

    def toggle_pause(self):
        if self.phase in ("over", "countdown"):
            return
        if self.phase == "paused":
            resume = "play" if self.core.active else "fall"
            if self.btn_pause is not None:
                self.btn_pause.config(text="⏸ 일시정지")
            self.begin_countdown(resume_phase=resume, from_pause=True)
            return
        self._stop_move_rep()
        self._stop_soft_rep()
        self.pause_ts = time.perf_counter()
        self.phase = "paused"
        if self.btn_pause is not None:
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
        if self._on_extra_key(key):
            return
        if self.phase == "countdown":
            return
        if self._allow_pause_restart() and key == "r":
            self.restart()
            return
        act = self._action_of(key)
        if self._allow_pause_restart() and act == "일시정지":
            self.toggle_pause()
            return
        if self.phase == "over":
            if self._allow_pause_restart() and key in ("space", "return"):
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
            self._on_cycle_done(res)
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

        self._on_chain_clear(res)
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
        self._update_extra_hud()

    def _draw_puyo(self, cv, x0, y0, size, color_id, links=0, flash=False, is_pivot=False):
        draw_puyo(cv, x0, y0, size, color_id, links=links, flash=flash, is_pivot=is_pivot)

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
                if col != OJAMA_COLOR:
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
        if self.core.active and self.phase in ("play", "paused", "countdown"):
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

        # 8) 일시정지 / 카운트다운 / 게임오버 오버레이
        if self.phase == "paused":
            cv.create_rectangle(0, 0, cw, ch, fill=th["C_BG"], stipple="gray50", outline="")
            cv.create_text(cw / 2, ch * 0.46, text="PAUSED", fill=th["C_CYAN"], font=self.app.F(22, True))
            cv.create_text(cw / 2, ch * 0.56, text="일시정지 키로 계속 · R 재시작",
                           fill=th["C_TEXT"], font=self.app.F(9, True))
        elif self.phase == "countdown":
            cv.create_rectangle(0, 0, cw, ch, fill=th["C_BG"], stipple="gray50", outline="")
            ct = self.count_text or "3"
            cfont = ("Arial", max(20, int(c * 1.15)), "bold")
            cv.create_text(cw / 2 + 2, ch * 0.48 + 2, text=ct, fill="#000000", font=cfont)
            cv.create_text(cw / 2, ch * 0.48, text=ct, fill=th["C_CYAN"], font=cfont)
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


# ==========================================================
# 4. PuyoVersusView — 뿌뿌전·뿌테전 멀티플레이 대전 뷰
# ==========================================================
class PuyoVersusView(PuyoView):
    """멀티플레이 뿌요 참가자용 대전 화면 (일시정지·재시작 비활성, 방해뿌요·상대 보드 표시)."""

    def __init__(self, app, page, seed, rules=None):
        self._match_seed = seed
        self._match_rules = rules if isinstance(rules, dict) else {}
        self.lbl_inc = None
        self.lbl_status = None
        self.lbl_opp = None
        self.btn_target = None
        self.opp_cv = None
        super().__init__(app, page)

    def _make_core(self):
        return PuyoCore(
            seed=self._match_seed,
            puyo_div=int(self._match_rules.get("puyo_div", 70)),
            puyo_max_drop=int(self._match_rules.get("puyo_max_drop", 30)),
        )

    def _header_title(self):
        return "NEON PUYO  (대전)"

    def _header_back(self):
        return self._confirm_leave

    def _allow_pause_restart(self):
        return False

    def _confirm_leave(self):
        self.app.go_menu()

    def _build_extra_panel(self, main):
        th = self.th
        s = self.app.scale
        vs = tk.Frame(main, bg=th["C_PANEL"], width=int(180 * s))
        vs.pack(side="left", fill="y", padx=(6, 8), pady=4)

        self.app.lbl(vs, "INCOMING", 9, True, fg=th["C_PINK"], anchor="w").pack(fill="x")
        self.lbl_inc = self.app.lbl(vs, "0", 18, True, fg=th["C_CYAN"], anchor="w")
        self.lbl_inc.pack(fill="x", pady=(0, 8))

        self.lbl_status = self.app.lbl(
            vs, "대전 진행 중!", 8, fg=th["C_TEXT"], justify="left", anchor="w", wraplength=int(170 * s)
        )
        self.lbl_status.pack(fill="x", pady=(0, 8))

        self.btn_target = self.app.make_button(
            vs, "대상: 랜덤 (Tab)", self.app.multi.cycle_target, width=16, font=self.app.F(8, True)
        )
        self.btn_target.pack(fill="x", pady=(0, 4))
        self.app.make_button(
            vs, "🏳 서렌 (항복)", self.app.multi.surrender, width=16, font=self.app.F(8, True)
        ).pack(fill="x", pady=(0, 6))

        self.lbl_opp = self.app.lbl(vs, "상대 화면 (V)", 9, True, fg=th["C_CYAN"], anchor="w")
        self.lbl_opp.pack(fill="x", pady=(4, 2))
        sc = max(8, int(self.cell * 0.44))
        self.opp_cv = tk.Canvas(
            vs, width=10 * sc, height=20 * sc, bg=th["C_BG"],
            highlightthickness=1, highlightbackground=th["C_GRID"],
        )
        self.opp_cv.pack(anchor="w")
        self.refresh_opponent()

    def _on_extra_key(self, key):
        if key == "tab":
            self.app.multi.cycle_target()
            self.refresh_opponent()
            return True
        if key == "v":
            self.app.multi.cycle_spec()
            self.refresh_opponent()
            return True
        return False

    def _on_chain_clear(self, res):
        atk = int(res.get("attack", 0))
        if atk > 0:
            self.app.multi.send_puyo_attack(atk)

    def _on_cycle_done(self, res):
        ac_atk = int(res.get("ac_attack", 0))
        if ac_atk > 0:
            self.app.multi.send_puyo_attack(ac_atk)
        if res.get("dropped_ojama", 0) > 0:
            self.app.play("lock")
            self._add_banner("방해뿌요!", f"{res['dropped_ojama']}개 낙하", self.th["C_PINK"])
        if res.get("game_over"):
            self.app.multi.on_puyo_dead()

    def _update_extra_hud(self):
        if self.lbl_inc is not None:
            inc = self.core.incoming
            self.lbl_inc.config(
                text=f"⚠ {inc}개" if inc > 0 else "0",
                fg=self.th["C_PINK"] if inc > 0 else self.th["C_CYAN"],
            )

    def receive_attack(self, sender, count):
        if not self.alive or self.phase == "over":
            return
        self.core.add_incoming(count)
        self.set_status(f"⚠ {sender} 에게 방해뿌요 {count}개 공격 받음!")
        self._update_hud()
        self.draw()

    def set_status(self, text):
        if self.alive and self.lbl_status is not None:
            try:
                self.lbl_status.config(text=text)
            except Exception:
                pass

    def refresh_opponent(self):
        if self.alive and self.opp_cv is not None:
            self.app.multi.draw_puyo_opponent(self.opp_cv, self.lbl_opp, self.btn_target)

    def stop_for_result(self, text=""):
        self._cancel_countdown()
        self.phase = "over"
        self.core.active = False
        self._stop_move_rep()
        self._stop_soft_rep()
        if text:
            self.set_status(text)
        self.draw()


# ==========================================================
# 5. PuyoAI — 순수 Python 휴리스틱 뿌요 AI (난이도 4단계)
# ==========================================================
PUYO_AI_LEVELS = {
    "초급": {"step_ms": 580, "noise": 45.0},
    "중급": {"step_ms": 340, "noise": 16.0},
    "상급": {"step_ms": 200, "noise": 4.0},
    "마스터": {"step_ms": 115, "noise": 0.0},
}


class PuyoAI:
    """현재 뿌요 쌍의 모든 회전(4)×열(6) 착지를 가상 시뮬레이션해 최적 수를 선택."""

    def __init__(self, level="중급"):
        self.level = level if level in PUYO_AI_LEVELS else "중급"
        self.cfg = PUYO_AI_LEVELS[self.level]
        self.rng = random.Random()

    def _clone(self, core):
        c = PuyoCore(seed=core.seed, puyo_div=core.puyo_div, puyo_max_drop=core.puyo_max_drop)
        c.board = [row[:] for row in core.board]
        c.px, c.py, c.pdir = core.px, core.py, core.pdir
        c.p_color, c.c_color = core.p_color, core.c_color
        c.active = core.active
        c.incoming = core.incoming
        c.attack_carry = core.attack_carry
        return c

    def _eval_board(self, board, chain_score, chains):
        heights = []
        adj_same = 0
        for x in range(PUYO_W):
            h = 0
            for y in range(DEAD_ROW, PUYO_TOTAL_H):
                col = board[y][x]
                if col != 0:
                    if h == 0:
                        h = PUYO_TOTAL_H - y
                    if col != OJAMA_COLOR:
                        if x + 1 < PUYO_W and board[y][x + 1] == col:
                            adj_same += 1
                        if y + 1 < PUYO_TOTAL_H and board[y + 1][x] == col:
                            adj_same += 1
            heights.append(h)
        max_h = max(heights) if heights else 0
        col2_h = heights[SPAWN_X] if len(heights) > SPAWN_X else 0
        bump = sum(abs(heights[i] - heights[i + 1]) for i in range(PUYO_W - 1))
        death_pen = 500.0 if board[DEAD_ROW][SPAWN_X] != 0 else 0.0
        return (chain_score * 0.25 + chains * 28.0 + adj_same * 11.0
                - max_h * 7.5 - col2_h * 14.0 - bump * 2.5 - death_pen)

    def choose_placement(self, core):
        """(target_x, target_dir) 반환. 가능한 수가 없으면 (core.px, core.pdir)."""
        if not core.active or core.game_over:
            return core.px, core.pdir
        best = None
        best_score = -1e18
        noise = self.cfg["noise"]
        for d in range(4):
            for x in range(PUYO_W):
                sim = self._clone(core)
                if not sim._pair_fits(x, DEAD_ROW, d):
                    continue
                sim.px, sim.py, sim.pdir = x, DEAD_ROW, d
                while sim.gravity_step():
                    pass
                sim.lock_pair()
                c_score = 0
                chains = 0
                while True:
                    gr = sim.find_groups()
                    if not gr:
                        break
                    r = sim.clear_groups(gr)
                    if r:
                        c_score += r["gained"]
                        chains += 1
                    sim.apply_gravity()
                sc = self._eval_board(sim.board, c_score, chains)
                if noise > 0:
                    sc += self.rng.uniform(-noise, noise)
                if sc > best_score:
                    best_score = sc
                    best = (x, d)
        return best if best is not None else (core.px, core.pdir)
