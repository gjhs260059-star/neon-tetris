# -*- coding: utf-8 -*-
"""
NEON TETRIS 통신 모듈 v5.5.2  (tetris.py 와 같은 폴더에 두세요)
- 로컬 대전: UDP 9998(방 탐색) / TCP 9999(방장 중계 유지) + 12초 재접속 복귀
- 온라인 대전: 공개 MQTT 브로커 TLS(8883) 기반 중계 없는 직접 통신(P2P)
  · 제어(/ctrl), 공격(/atk/{cid}), 보드(/b/{cid}) 토픽 분리 → 방장 중계 부하 제거
  · 방장 자동 승계(입장 순) + 대기실 수동 방장 넘기기 (대전 중 이탈 시 판 유지 후 종료 시 승계)
  · 방장 포함 전원 LWT(OFFLINE) + 12초 자동 재접속 복귀 + rc 접속 검증
- 브로커 주소/포트는 아래 [설정] 에서만 바꾸면 돼요.
"""
import sys
import json
import time
import queue
import socket
import random
import threading
import weakref
import subprocess
import importlib

# ----- [설정] ---------------------------------------------------------
MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT = 8883               # 8883 = TLS 암호화 (1883 은 암호화 없음)
MQTT_TLS = True
MQTT_ROOT = "neontetris_online_v2"
# ---------------------------------------------------------------------
VERSION = "5.5.2"                # tetris.py 가 시작할 때 같은 값으로 덮어써요

# paho-mqtt: 없으면 온라인 대전만 비활성 (임포트 시 동기 pip install 차단 방지)
MQTT_OK = False
try:
    import paho.mqtt.client
    MQTT_OK = True
except ImportError:
    MQTT_OK = False

# ==========================================================
# 상수
# ==========================================================
UDP_PORT = 9998
TCP_PORT = 9999
MAX_PLAYERS = 40               # 참가자 정원 (관전자는 정원에 포함되지 않고 제한 없음)
SPEC_INTERVAL = 0.5            # 관전자/탈락자 보드 갱신 최소 간격(초)
MAX_WATCH = 12                 # 한 사람이 동시에 볼 수 있는 화면 수 (격자 한 페이지)
RECONNECT_GRACE = 12.0         # 비정상 끊김 시 재접속 유예 시간(초) - 로컬/온라인 공통
MAX_RECV_BUF = 262144          # TCP 수신 버퍼 상한 (256KB)
MQTT_KEEPALIVE = 15            # MQTT keepalive(초)

CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# 로컬 참가자가 방장에게 받아 그대로 화면 이벤트로 넘기는 메시지 종류
FORWARD_KINDS = ("START", "SPEC_START", "ATTACK", "ELIMINATED", "RESULT", "ROOM_CLOSED",
                 "JOIN_FAIL", "RULES", "BOARD", "ROLE_FAIL",
                 "PLAYER_OFFLINE", "PLAYER_RECONNECTED")


def _ver_ok(other):
    """접속 호환 검사 (시멘틱 버저닝): MAJOR.MINOR 가 같으면 PATCH 가 달라도 접속 허용"""
    def mm(v):
        parts = str(v).split(".")
        return tuple(parts[:2]) if len(parts) >= 2 else None
    a = mm(other)
    return a is not None and a == mm(VERSION)


class NetworkManager:
    BOARD_KEYS = ("b", "pi", "r", "x", "y", "sc", "ln", "inc")

    def __init__(self):
        self.events = queue.Queue()
        self.lock = threading.RLock()
        self._send_locks_guard = threading.Lock()
        self._send_locks = weakref.WeakKeyDictionary()
        self.nickname = f"Player_{random.randint(100, 999)}"
        self.session = 0
        self._ip_cache = ("127.0.0.1", 0.0)
        self.reset()

    def reset(self):
        self.is_host = False
        self.connected = False
        self.is_ready = False
        self.in_game = False
        self.room_name = ""
        self.match_id = 0
        self.last_result = None

        # 로컬 방장/참가자 전용 상태
        self.clients = {}            # 로컬 방장 {닉네임: {"conn", "ready", "spec", "token", "offline_since", "queued_attacks"}}
        self.players = []            # [{"id", "ready", "is_host", "spec", "offline"}]
        self.alive = set()
        self.dead_order = []
        self.sock = None
        self.server = None
        self.server_ip = ""
        self.token = ""
        self.watch = {}              # 로컬 방장 {보는 사람: set(보고 있는 사람들)}
        self.host_watch = set()      # 로컬 방장 본인이 보고 있는 사람들
        self._client_watch = set()   # 클라이언트 본인이 보고 있는 사람들 (재접속 시 복구용)
        self.last_board = {}         # {닉네임: 마지막 보드 스냅샷}
        self.host_spec = False       # 로컬 방장 본인이 관전자인가
        self.want_spec = False       # 접속 시 관전 희망 여부
        self.match_ids = []          # 이번 대전 참가자 목록
        self.sent_at = {}            # 로컬 방장 {(보는사람, 보이는사람): 마지막 전송 시각}
        self.pending = {}            # 로컬 방장 {(보는사람, 보이는사람): 아직 못 보낸 최신 스냅샷}
        self.rules_info = None       # 현재 공격 규칙/제약

        # 온라인 P2P(MQTT) 전용 상태
        self.online = False
        self.mq = None
        self.code = ""
        self.cid = ""
        self.topic_root = ""
        self.host_cid = ""           # 온라인 현재 방장의 cid
        self.next_order = 0          # 온라인 입장 순번 카운터
        self.members = {}            # 온라인 {cid: {"cid", "id", "order", "ready", "spec", "offline"}}
        self.match_cids = {}         # 온라인 이번 대전 {닉네임: cid}
        self.offline_deadlines = {}  # 온라인 {cid: 만료 시각}
        self._pending_online_attacks = {}  # 온라인 {target_cid: [(match_id, lines), ...]}
        self._sub_boards = set()     # 온라인 현재 구독 중인 /b/{cid} 집합
        self._rx_sent_at = {}        # 온라인 수신 측 관전 쓰로틀링 {nick: 마지막 전달 시각}
        self._rx_pending = {}        # 온라인 수신 측 관전 대기 스냅샷 {nick: data}
        self._online_joined = False
        self._reconnecting = False
        self._disconnect_ts = 0.0

    def emit(self, kind, **kw):
        kw["type"] = kind
        self.events.put(kw)

    def flush(self):
        while True:
            try:
                self.events.get_nowait()
            except queue.Empty:
                return

    @staticmethod
    def _probe_local_ip():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"
        finally:
            s.close()

    def local_ip(self, max_age=10.0):
        """로컬 IP 조회 (캐싱하여 락 안에서 매초 소켓을 만들지 않음)"""
        ip, ts = self._ip_cache
        now = time.time()
        if now - ts >= max_age:
            ip = self._probe_local_ip()
            self._ip_cache = (ip, now)
        return ip

    @staticmethod
    def _new_token():
        return "".join(random.choice("abcdef0123456789") for _ in range(16))

    @staticmethod
    def _clean_targets(t):
        """보고 싶은 사람 목록 검증 (문자열 또는 목록 -> 최대 MAX_WATCH 명의 집합)"""
        if isinstance(t, str):
            t = [t]
        if not isinstance(t, (list, tuple, set)):
            return set()
        return {str(x)[:20] for x in list(t)[:MAX_WATCH] if isinstance(x, str)}

    # ==========================================================
    # 로컬 방장 (TCP 중계 유지 + 안정화 + 12초 재접속 복귀)
    # ==========================================================
    def start_host(self, room_name):
        """로컬 방 만들기. 포트가 이미 쓰이는 중이면 (False, 이유) 를 돌려줌"""
        self.leave()
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("", TCP_PORT))
            server.listen(MAX_PLAYERS)
            server.settimeout(0.5)
        except OSError as e:
            return False, f"방을 만들 수 없어요 (포트 {TCP_PORT} 사용 중?): {e}"
        with self.lock:
            self.session += 1
            sid = self.session
            self.reset()
            self.is_host = True
            self.connected = True
            self.is_ready = True
            self.room_name = room_name
            self.server = server
        threading.Thread(target=self._accept_loop, args=(server, sid), daemon=True).start()
        threading.Thread(target=self._udp_loop, args=(sid,), daemon=True).start()
        threading.Thread(target=self._local_grace_loop, args=(sid,), daemon=True).start()
        self._update_players()
        return True, ""

    def _alive_session(self, sid):
        return self.connected and self.is_host and not self.online and sid == self.session

    def _udp_loop(self, sid):
        try:
            bc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bc.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            return
        while self._alive_session(sid):
            try:
                ip = self.local_ip(max_age=10.0)   # 락 바깥에서 IP 조회
                with self.lock:
                    cnt = self._player_count()
                    info = {"room": self.room_name, "ip": ip, "port": TCP_PORT,
                            "count": cnt,
                            "specs": len(self.clients) + 1 - cnt,
                            "max": MAX_PLAYERS,
                            "playing": self.in_game, "ver": VERSION}
                bc.sendto(json.dumps(info).encode("utf-8"), ("<broadcast>", UDP_PORT))
            except Exception:
                pass
            time.sleep(1.0)
        try:
            bc.close()
        except OSError:
            pass

    def _accept_loop(self, server, sid):
        while self._alive_session(sid):
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn, sid), daemon=True).start()
        try:
            server.close()
        except OSError:
            pass

    def _local_grace_loop(self, sid):
        """로컬 방장: 연결이 끊긴 참가자의 12초 재접속 유예 만료 검사"""
        while self._alive_session(sid):
            time.sleep(0.5)
            now = time.time()
            expired = []
            with self.lock:
                for pid, info in list(self.clients.items()):
                    ts = info.get("offline_since")
                    if ts is not None and now - ts >= RECONNECT_GRACE:
                        self.clients.pop(pid, None)
                        self.watch.pop(pid, None)
                        expired.append(pid)
            for pid in expired:
                if self.in_game:
                    self.mark_dead(pid)
                self._update_players()

    def _get_send_lock(self, conn):
        with self._send_locks_guard:
            lk = self._send_locks.get(conn)
            if lk is None:
                lk = threading.Lock()
                self._send_locks[conn] = lk
            return lk

    def _send(self, conn, data):
        if conn is None:
            return False
        raw = (json.dumps(data) + "\n").encode("utf-8")
        try:
            with self._get_send_lock(conn):
                conn.sendall(raw)
            return True
        except OSError:
            return False

    def broadcast(self, data):
        with self.lock:
            conns = [c["conn"] for c in self.clients.values() if c.get("conn") is not None]
        for conn in conns:
            self._send(conn, data)

    def _player_count(self):
        """참가자 수 (방장 포함, 관전자 제외). lock 안에서 호출"""
        if self.online:
            return sum(1 for m in self.members.values() if not m.get("spec"))
        n = 0 if self.host_spec else 1
        return n + sum(1 for i in self.clients.values() if not i.get("spec"))

    def _check_join(self, nick, ver, spec, existing_nicks):
        """입장 검사 (lock 안에서 호출). (실패 이유, 코드) - 통과하면 ("", "")"""
        if not _ver_ok(ver):
            return f"버전이 달라요 (방장 v{VERSION}). 같은 버전(MAJOR.MINOR)으로 맞춰 주세요", "VERSION"
        if not nick:
            return "닉네임이 비어 있어요", "NICK"
        if nick in existing_nicks:
            return "이미 같은 닉네임이 있어요", "NICK"
        if not spec:
            if self.in_game:
                return "이미 게임이 진행 중이에요", "IN_GAME"
            if self._player_count() >= MAX_PLAYERS:
                return "방이 가득 찼어요", "FULL"
        return "", ""

    def _send_match_state(self, pid):
        """로컬: 대전 도중에 들어온 관전자에게 지금 상황(참가자/탈락자)을 알려줌"""
        with self.lock:
            info = self.clients.get(pid)
            if not (self.in_game and info and info.get("spec")):
                return
            conn = info.get("conn")
            data = {"type": "SPEC_START", "players": list(self.match_ids),
                    "dead": list(self.dead_order)}
        self._send(conn, data)

    def _update_players(self):
        with self.lock:
            self.players = [{"id": self.nickname, "ready": True, "is_host": True,
                             "spec": self.host_spec, "offline": False}]
            for nick, info in self.clients.items():
                self.players.append({"id": nick, "ready": info["ready"], "is_host": False,
                                     "spec": bool(info.get("spec")),
                                     "offline": info.get("offline_since") is not None})
            plist = list(self.players)
            rules_info = dict(self.rules_info, type="RULES") if self.rules_info else None
        self.broadcast({"type": "PLAYER_LIST", "list": plist})
        if rules_info:
            self.broadcast(rules_info)
        self.emit("PLAYER_LIST", list=plist)

    def set_rules_info(self, rules, limits):
        """방장: 규칙/제약이 바뀔 때마다 대기실에 바로 전달"""
        with self.lock:
            self.rules_info = {"rules": rules, "limits": limits}
            info = dict(self.rules_info, type="RULES")
            online = self.online
            cid = self.cid
            root = self.topic_root
        if online:
            info["cid"] = cid
            self._mq_publish(f"{root}/ctrl", json.dumps(info))
        else:
            self.broadcast(info)

    def _handle_client(self, conn, sid):
        pid = None
        buf = b""
        explicit_leave = False
        conn.settimeout(None)
        try:
            while self._alive_session(sid):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_RECV_BUF:
                    break
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    line = raw_line.decode("utf-8", errors="replace")
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    kind = msg.get("type")
                    if kind == "JOIN":
                        nick = str(msg.get("id", "")).strip()[:20]
                        spec = bool(msg.get("spec"))
                        tok = str(msg.get("token", ""))[:32] or self._new_token()
                        with self.lock:
                            existing = set(self.clients.keys()) | {self.nickname}
                            bad, code = self._check_join(nick, msg.get("ver"), spec, existing)
                            if not bad:
                                pid = nick
                                self.clients[pid] = {
                                    "conn": conn, "ready": False, "spec": spec,
                                    "token": tok, "offline_since": None, "queued_attacks": [],
                                }
                        if bad:
                            self._send(conn, {"type": "JOIN_FAIL", "reason": bad, "code": code})
                            return
                        self._update_players()
                        self._send_match_state(pid)
                    elif kind == "REJOIN":
                        nick = str(msg.get("id", "")).strip()[:20]
                        tok = str(msg.get("token", ""))[:32]
                        ver = msg.get("ver")
                        with self.lock:
                            info = self.clients.get(nick)
                            if not _ver_ok(ver):
                                bad, code = f"버전이 달라요 (방장 v{VERSION})", "VERSION"
                            elif info is None or not tok or info.get("token") != tok:
                                bad, code = "재접속 유예 시간이 지났거나 방 정보가 만료되었어요", "EXPIRED"
                            else:
                                bad, code = "", ""
                                old_conn = info.get("conn")
                                info["conn"] = conn
                                info["offline_since"] = None
                                pid = nick
                                queued = list(info.get("queued_attacks", []))
                                info["queued_attacks"] = []
                                rejoin_payload = {
                                    "type": "REJOIN_OK",
                                    "in_game": self.in_game,
                                    "match_id": self.match_id,
                                    "dead": list(self.dead_order),
                                    "left": len(self.alive),
                                    "last_result": self.last_result if not self.in_game else None,
                                }
                        if bad:
                            self._send(conn, {"type": "JOIN_FAIL", "reason": bad, "code": code})
                            return
                        if old_conn is not None and old_conn is not conn:
                            try:
                                old_conn.close()
                            except OSError:
                                pass
                        self._send(conn, rejoin_payload)
                        for atk in queued:
                            self._send(conn, atk)
                        self.broadcast({"type": "PLAYER_RECONNECTED", "id": pid})
                        self.emit("PLAYER_RECONNECTED", id=pid)
                        self._update_players()
                    elif pid is None:
                        continue
                    elif kind == "LEAVE":
                        explicit_leave = True
                        break
                    elif kind == "READY":
                        with self.lock:
                            if pid in self.clients:
                                self.clients[pid]["ready"] = bool(msg.get("ready"))
                        self._update_players()
                    elif kind == "ATTACK":
                        try:
                            lines = int(msg.get("lines", 0))
                        except (TypeError, ValueError):
                            continue
                        self.route_attack(pid, msg.get("target"), lines)
                    elif kind == "DEAD":
                        self.mark_dead(pid)
                    elif kind == "BOARD":
                        self.route_board(pid, msg)
                    elif kind == "WATCH":
                        self.set_client_watch(pid, msg.get("targets", msg.get("target")))
                    elif kind == "ROLE":
                        self.set_role(pid, bool(msg.get("spec")))
        except Exception:
            pass
        finally:
            dropped_now = False
            went_offline = False
            with self.lock:
                info = self.clients.get(pid) if pid is not None else None
                if info is not None and info.get("conn") is conn:
                    if explicit_leave or not self._alive_session(sid):
                        del self.clients[pid]
                        self.watch.pop(pid, None)
                        dropped_now = True
                    else:
                        info["conn"] = None
                        info["offline_since"] = time.time()
                        went_offline = True
            try:
                conn.close()
            except OSError:
                pass
            if self._alive_session(sid):
                if dropped_now:
                    if self.in_game:
                        self.mark_dead(pid)
                    self._update_players()
                elif went_offline:
                    self.broadcast({"type": "PLAYER_OFFLINE", "id": pid, "grace": int(RECONNECT_GRACE)})
                    self.emit("PLAYER_OFFLINE", id=pid, grace=int(RECONNECT_GRACE))
                    self._update_players()

    def check_all_ready(self):
        with self.lock:
            if self.online:
                return [m["id"] for c, m in self.members.items()
                        if c != self.host_cid and not m["ready"] and not m.get("spec")]
            return [n for n, i in self.clients.items() if not i["ready"] and not i.get("spec")]

    def _offline_players(self):
        with self.lock:
            if self.online:
                return [m["id"] for m in self.members.values()
                        if not m.get("spec") and m.get("offline")]
            return [n for n, i in self.clients.items()
                    if not i.get("spec") and i.get("offline_since") is not None]

    def start_game(self, rules=None, limits=None):
        """방장: 모두 준비됐으면 같은 시드로 게임 시작 신호. (성공 여부, 안내 문구)"""
        if not self.is_host:
            return False, "방장만 시작할 수 있어요"
        with self.lock:
            if self.online:
                ordered = sorted(self.members.values(), key=lambda m: (m["order"], m["cid"]))
                ids = [m["id"] for m in ordered if not m.get("spec")]
                mcids = {m["id"]: m["cid"] for m in ordered if not m.get("spec")}
            else:
                ids = [] if self.host_spec else [self.nickname]
                ids += [n for n, i in self.clients.items() if not i.get("spec")]
                mcids = {}
            if len(ids) < 2:
                return False, "참가자가 2명 이상 있어야 시작할 수 있어요 (관전자는 제외)"
            off = self._offline_players()
            if off:
                return False, "재접속 대기 중인 참가자: " + ", ".join(off)
            waiting = self.check_all_ready()
            if waiting:
                return False, "아직 준비하지 않은 사람: " + ", ".join(waiting)
            seed = random.getrandbits(32)
            self.match_id += 1
            mid = self.match_id
            self.match_ids = list(ids)
            self.match_cids = dict(mcids)
            self.alive = set(ids)
            self.dead_order = []
            self.last_result = None
            self.in_game = True
            self.watch.clear()
            self.host_watch = set()
            self.last_board.clear()
            self.sent_at.clear()
            self.pending.clear()
            self._pending_online_attacks.clear()
            self._rx_sent_at.clear()
            self._rx_pending.clear()
            sid = self.session
            online = self.online
            root = self.topic_root
            cid = self.cid
        if online:
            self._clear_board_subs()
            self._mq_publish(f"{root}/ctrl", json.dumps({
                "type": "START", "cid": cid, "match_id": mid,
                "seed": seed, "players": ids, "cids": mcids,
                "rules": rules, "limits": limits,
            }))
            self.emit("START", seed=seed, players=ids, rules=rules, limits=limits)
        else:
            self.broadcast({"type": "START", "match_id": mid, "seed": seed,
                            "players": ids, "rules": rules, "limits": limits})
            self.emit("START", seed=seed, players=ids, rules=rules, limits=limits)
            threading.Thread(target=self._flush_loop, args=(sid, mid), daemon=True).start()
        return True, ""

    # ---------------- 역할 전환 (참가자 <-> 관전자) ----------------
    def set_role(self, pid, spec):
        """로컬 방장: 참가자가 역할을 바꾸자고 요청 (대기실에서만 가능)"""
        with self.lock:
            info = self.clients.get(pid)
            if info is None:
                return
            conn = info.get("conn")
            if self.in_game:
                bad = "대전 중에는 바꿀 수 없어요"
            elif not spec and self._player_count() >= MAX_PLAYERS:
                bad = "참가자 자리가 가득 찼어요"
            else:
                bad = ""
                info["spec"] = bool(spec)
                info["ready"] = False
        if bad:
            self._send(conn, {"type": "ROLE_FAIL", "reason": bad})
            return
        self._update_players()

    def set_host_spec(self, spec):
        """방장 본인의 역할 전환. 방장 권한(시작/규칙/제약)은 그대로 유지"""
        if not self.is_host:
            return False, ""
        with self.lock:
            if self.in_game:
                return False, "대전 중에는 바꿀 수 없어요"
            if not spec and self._player_count() >= MAX_PLAYERS:
                return False, "참가자 자리가 가득 찼어요"
            if self.online:
                if self.cid in self.members:
                    self.members[self.cid]["spec"] = bool(spec)
                self.host_spec = bool(spec)
                state = self._online_state_snapshot()
                root = self.topic_root
                cid = self.cid
            else:
                self.host_spec = bool(spec)
                state = None
        if self.online:
            self._mq_publish(f"{root}/ctrl", json.dumps({"type": "STATE", "cid": cid, "state": state}))
            self._emit_online_players()
        else:
            self._update_players()
        return True, ""

    def my_spec(self):
        """지금 내가 관전자인가"""
        if self.online:
            m = self.members.get(self.cid)
            if m is not None:
                return bool(m.get("spec"))
            return self.want_spec
        if self.is_host:
            return self.host_spec
        for p in self.players:
            if p.get("id") == self.nickname:
                return bool(p.get("spec"))
        return self.want_spec

    def toggle_role(self):
        """참가자 <-> 관전자 전환 요청"""
        if self.is_host:
            return self.set_host_spec(not self.host_spec)
        if self.online:
            if self.in_game:
                return False, "대전 중에는 바꿀 수 없어요"
            self._mq_publish(f"{self.topic_root}/ctrl", json.dumps({
                "type": "ROLE_REQ", "cid": self.cid, "spec": not self.my_spec(),
            }))
            return True, ""
        self.send_client({"type": "ROLE", "spec": not self.my_spec()})
        return True, ""

    # ---------------- 온라인 방장 수동 넘기기 ----------------
    def transfer_host(self, target_nick):
        """온라인 대기실에서 방장 권한을 다른 멤버에게 넘김. (성공 여부, 안내)"""
        if not self.online:
            return False, "로컬(같은 와이파이) 방에서는 방장을 넘길 수 없어요"
        if not self.is_host:
            return False, "방장만 권한을 넘길 수 있어요"
        with self.lock:
            if self.in_game:
                return False, "대전 중에는 방장을 넘길 수 없어요"
            target_cid = None
            for c, m in self.members.items():
                if m.get("id") == target_nick:
                    target_cid = c
                    break
            if target_cid is None:
                return False, "선택한 플레이어를 찾을 수 없어요"
            if target_cid == self.cid:
                return False, "이미 내가 방장이에요"
            if self.members[target_cid].get("offline"):
                return False, "연결이 불안정한 플레이어에게는 넘길 수 없어요"
            old_cid = self.cid
            self.host_cid = target_cid
            self.is_host = False
            self.is_ready = False
            self.members[old_cid]["ready"] = False
            self.members[target_cid]["ready"] = True
            root = self.topic_root
        self._mq_publish(f"{root}/ctrl", json.dumps({
            "type": "HOST_TRANSFER", "cid": old_cid,
            "to_cid": target_cid, "to": target_nick,
        }))
        self.emit("HOST_CHANGED", host=target_nick, is_me=False, reason="manual")
        self._emit_online_players()
        return True, ""

    # ---------------- 로컬 공격 / 탈락 ----------------
    def route_attack(self, sender, target, lines):
        """로컬 방장이 공격을 대상에게 전달 (살아 있는 사람만 대상; 끊김 유예 중이면 큐에 보관)"""
        if lines <= 0:
            return
        with self.lock:
            if not self.in_game:
                return
            valid = [p for p in self.alive if p != sender]
            if not valid:
                return
            dest = target if target in valid else random.choice(valid)
            info = self.clients.get(dest)
            payload = {"type": "ATTACK", "from": sender, "lines": lines}
            if dest == self.nickname:
                conn = "SELF"
            elif info is None:
                return
            elif info.get("conn") is None:
                info.setdefault("queued_attacks", []).append(payload)
                return
            else:
                conn = info["conn"]
        if conn == "SELF":
            self.emit("ATTACK", **{"from": sender, "lines": lines})
        else:
            self._send(conn, payload)

    def mark_dead(self, pid):
        """로컬 방장: 탈락 기록. 한 명만 남으면 결과(RESULT)를 모두에게 알림"""
        with self.lock:
            if not self.in_game or pid not in self.alive:
                return
            self.alive.discard(pid)
            self.dead_order.append(pid)
            left = len(self.alive)
            finished = left <= 1
            winner = next(iter(self.alive), None)
            ranking = ([winner] if winner else []) + list(reversed(self.dead_order))
            if finished:
                self.in_game = False
                self.last_result = {"winner": winner, "ranking": ranking}
                for info in self.clients.values():
                    info["ready"] = False
                    info["queued_attacks"] = []
        self.broadcast({"type": "ELIMINATED", "id": pid, "left": left})
        self.emit("ELIMINATED", id=pid, left=left)
        if finished:
            res = {"winner": winner, "ranking": ranking}
            self.broadcast(dict(res, type="RESULT"))
            self.emit("RESULT", **res)
            self._update_players()

    # ---------------- 로컬 상대 화면 보기 (관전) ----------------
    def route_board(self, sender, msg):
        """로컬 방장: 보드 스냅샷을 저장하고 보고 있는 사람에게만 전달.
        관전자/탈락자(방장 본인 포함)에게는 SPEC_INTERVAL 마다 최신 것만 보냄"""
        data = {k: msg[k] for k in self.BOARD_KEYS if k in msg}
        if "b" not in data:
            return
        now = time.time()
        with self.lock:
            if not self.in_game:
                return
            self.last_board[sender] = data
            dests = []
            for n, targets in self.watch.items():
                if sender not in targets or n not in self.clients:
                    continue
                conn = self.clients[n].get("conn")
                if conn is None:
                    continue
                if n not in self.alive:               # 관전자 / 탈락자: 느리게
                    key = (n, sender)
                    if now - self.sent_at.get(key, 0.0) < SPEC_INTERVAL:
                        self.pending[key] = data
                        continue
                    self.sent_at[key] = now
                    self.pending.pop(key, None)
                dests.append(conn)
            mine = False
            if sender in self.host_watch:
                if self.nickname not in self.alive:   # 방장 본인이 관전자/탈락자일 때도 쓰로틀링
                    hkey = ("__HOST__", sender)
                    if now - self.sent_at.get(hkey, 0.0) < SPEC_INTERVAL:
                        self.pending[hkey] = data
                    else:
                        self.sent_at[hkey] = now
                        self.pending.pop(hkey, None)
                        mine = True
                else:
                    mine = True
        payload = dict(data, type="BOARD", id=sender)
        for conn in dests:
            self._send(conn, payload)
        if mine:
            self.emit("BOARD", id=sender, **data)

    def _flush_loop(self, sid, match_id):
        """로컬 방장: 간격 제한 때문에 못 보낸 마지막 화면을 늦게라도 보내줌 (match_id 세대 관리)"""
        while self._alive_session(sid) and self.in_game and self.match_id == match_id:
            time.sleep(0.1)
            now = time.time()
            items = []
            host_items = []
            with self.lock:
                if not (self.in_game and self.match_id == match_id):
                    break
                for key in list(self.pending.keys()):
                    if now - self.sent_at.get(key, 0.0) >= SPEC_INTERVAL:
                        data = self.pending.pop(key)
                        self.sent_at[key] = now
                        viewer, sender = key
                        if viewer == "__HOST__":
                            if sender in self.host_watch:
                                host_items.append((sender, data))
                        else:
                            conn = self.clients.get(viewer, {}).get("conn")
                            if conn is not None and sender in self.watch.get(viewer, ()):
                                items.append((conn, sender, data))
            for conn, sender, data in items:
                self._send(conn, dict(data, type="BOARD", id=sender))
            for sender, data in host_items:
                self.emit("BOARD", id=sender, **data)

    def set_client_watch(self, pid, targets):
        """로컬 방장: 참가자/관전자가 보고 싶은 사람들을 바꿈"""
        new = self._clean_targets(targets)
        with self.lock:
            old = self.watch.get(pid, set())
            self.watch[pid] = new
            conn = self.clients.get(pid, {}).get("conn")
            fresh = [(t, self.last_board.get(t)) for t in sorted(new - old)]
        if conn is not None:
            for t, cached in fresh:
                if cached:
                    self._send(conn, dict(cached, type="BOARD", id=t))

    # ---------------- 공통 대전 API (로컬/온라인 통합 인터페이스) ----------------
    def set_watch(self, targets):
        """내가 볼 사람(들) 지정 (로컬/온라인 공통)"""
        new = self._clean_targets(targets)
        if self.online:
            self._set_online_watch(new)
            return
        self._client_watch = set(new)
        if self.is_host:
            with self.lock:
                old = self.host_watch
                self.host_watch = new
                fresh = [(t, self.last_board.get(t)) for t in sorted(new - old)]
            for t, cached in fresh:
                if cached:
                    self.emit("BOARD", id=t, **cached)
        else:
            self.send_client({"type": "WATCH", "targets": sorted(new)})

    def send_board(self, snap):
        data = dict(zip(self.BOARD_KEYS, snap))
        if self.online:
            if self.connected and self.in_game:
                payload = dict(data, id=self.nickname, cid=self.cid, mid=self.match_id)
                self._mq_publish(f"{self.topic_root}/b/{self.cid}", json.dumps(payload))
            return
        if self.is_host:
            self.route_board(self.nickname, data)
        else:
            self.send_client(dict(data, type="BOARD"))

    def send_attack(self, target, lines):
        if lines <= 0:
            return
        if self.online:
            self._send_online_attack(target, int(lines))
            return
        if self.is_host:
            self.route_attack(self.nickname, target, lines)
        else:
            self.send_client({"type": "ATTACK", "target": target, "lines": lines})

    def report_dead(self):
        if self.online:
            with self.lock:
                mid = self.match_id
                root = self.topic_root
                cid = self.cid
                nick = self.nickname
            self._mq_publish(f"{root}/ctrl", json.dumps({
                "type": "DEAD", "cid": cid, "id": nick, "match_id": mid,
            }))
            self._online_mark_dead(nick)
            return
        if self.is_host:
            self.mark_dead(self.nickname)
        else:
            self.send_client({"type": "DEAD"})

    # ==========================================================
    # 로컬 참가자 (TCP + 12초 자동 재접속 복귀)
    # ==========================================================
    def connect(self, ip, spectator=False):
        """로컬 방에 접속"""
        self.leave()
        with self.lock:
            self.session += 1
            sid = self.session
            self.reset()
            self.want_spec = bool(spectator)
            self.server_ip = ip
            self.token = self._new_token()
        threading.Thread(target=self._client_loop, args=(ip, sid), daemon=True).start()

    def _client_loop(self, ip, sid):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(4.0)
            sock.connect((ip, TCP_PORT))
            sock.settimeout(None)
        except Exception as e:
            self.emit("STATUS", text=f"접속 실패: {ip} ({e})")
            self.emit("DISCONNECTED", reason="connect")
            return
        with self.lock:
            if sid != self.session:
                sock.close()
                return
            self.sock = sock
            self.connected = True
            self.is_host = False
            self.is_ready = False
            tok = self.token
        self.send_client({"type": "JOIN", "id": self.nickname, "ver": VERSION,
                          "spec": self.want_spec, "token": tok})
        joined = False
        room_closed = False
        join_failed = False

        while self.connected and sid == self.session:
            buf = b""
            try:
                while self.connected and sid == self.session:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > MAX_RECV_BUF:
                        break
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        line = raw_line.decode("utf-8", errors="replace")
                        if not line.strip():
                            continue
                        try:
                            msg = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(msg, dict):
                            continue
                        kind = msg.pop("type", None)
                        if kind == "PLAYER_LIST":
                            with self.lock:
                                self.players = msg.get("list", [])
                            if not any(p.get("id") == self.nickname for p in self.players):
                                continue
                            if not joined:
                                joined = True
                                self.emit("CONNECTED", ip=ip)
                            self.emit("PLAYER_LIST", list=self.players)
                        elif kind == "REJOIN_OK":
                            with self.lock:
                                self.in_game = bool(msg.get("in_game"))
                                self.match_id = int(msg.get("match_id", self.match_id))
                                watch = sorted(self._client_watch)
                            if watch:
                                self.send_client({"type": "WATCH", "targets": watch})
                            self.emit("RECONNECTED", id=self.nickname)
                            if msg.get("in_game"):
                                self.emit("MATCH_SYNC", dead=msg.get("dead", []),
                                          left=msg.get("left", 0))
                            elif msg.get("last_result"):
                                res = msg["last_result"]
                                self.emit("RESULT", **res)
                        elif kind in FORWARD_KINDS:
                            if kind == "ROOM_CLOSED":
                                room_closed = True
                            elif kind == "JOIN_FAIL":
                                join_failed = True
                            elif kind == "START":
                                with self.lock:
                                    self.in_game = True
                                    self.match_id = int(msg.get("match_id", self.match_id + 1))
                            elif kind == "RESULT":
                                with self.lock:
                                    self.in_game = False
                                    self.is_ready = False
                            self.emit(kind, **msg)
            except Exception:
                pass
            try:
                sock.close()
            except OSError:
                pass
            with self.lock:
                if sid != self.session or not self.connected:
                    self.sock = None
                    return
                self.sock = None

            if room_closed or join_failed or not joined:
                break

            # ---- 비정상 끊김 → 최대 12초 동안 자동 재접속 시도 ----
            self.emit("RECONNECTING", grace=int(RECONNECT_GRACE))
            deadline = time.time() + RECONNECT_GRACE
            reconnected_sock = None
            while time.time() < deadline and self.connected and sid == self.session:
                time.sleep(0.8)
                if not (self.connected and sid == self.session):
                    break
                ns = None
                try:
                    ns = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    ns.settimeout(2.5)
                    ns.connect((ip, TCP_PORT))
                    ns.settimeout(None)
                    reconnected_sock = ns
                    break
                except Exception:
                    if ns is not None:
                        try:
                            ns.close()
                        except OSError:
                            pass
            if reconnected_sock is None:
                break
            with self.lock:
                if sid != self.session or not self.connected:
                    try:
                        reconnected_sock.close()
                    except OSError:
                        pass
                    return
                self.sock = reconnected_sock
                sock = reconnected_sock
            self.send_client({"type": "REJOIN", "id": self.nickname, "ver": VERSION, "token": tok})

        was = self.connected and sid == self.session
        if sid == self.session:
            self.connected = False
            self.sock = None
        if was and not room_closed and not join_failed:
            self.emit("DISCONNECTED", reason="lost")

    def send_client(self, data):
        sock = self.sock
        if sock is not None:
            raw = (json.dumps(data) + "\n").encode("utf-8")
            try:
                with self._get_send_lock(sock):
                    sock.sendall(raw)
            except OSError:
                pass

    def toggle_ready(self):
        if self.online:
            with self.lock:
                if self.is_host or self.in_game:
                    return self.is_ready
                self.is_ready = not self.is_ready
                if self.cid in self.members:
                    self.members[self.cid]["ready"] = self.is_ready
                r = self.is_ready
                root = self.topic_root
                cid = self.cid
            self._mq_publish(f"{root}/ctrl", json.dumps({"type": "READY", "cid": cid, "ready": r}))
            self._emit_online_players()
            return r
        self.is_ready = not self.is_ready
        self.send_client({"type": "READY", "ready": self.is_ready})
        return self.is_ready

    # ==========================================================
    # 온라인 대전 (MQTT 브로커 경유 중계 없는 P2P + 방장 승계 + 12초 재접속)
    # ==========================================================
    @staticmethod
    def new_code():
        return "".join(random.choice(CODE_CHARS) for _ in range(6))

    def _mq_make(self, will_topic=None, will_payload=None):
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            return None, "paho-mqtt 가 필요해요. 명령 프롬프트에서  pip install paho-mqtt  실행해 주세요."
        try:
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
        except AttributeError:
            c = mqtt.Client()
        if MQTT_TLS:
            try:
                c.tls_set()                 # 시스템 기본 인증서로 서버 확인 + 암호화
            except Exception as e:
                return None, f"TLS 설정 실패: {e}"
        if will_topic:
            c.will_set(will_topic, will_payload, qos=0)
        return c, ""

    def _mq_publish(self, topic, payload):
        mq = self.mq
        if mq is not None:
            try:
                mq.publish(topic, payload)
            except Exception:
                pass

    def _online_state_snapshot(self):
        """온라인 방 전체 상태 스냅샷 (lock 안에서 호출)"""
        ordered = sorted(self.members.values(), key=lambda m: (m["order"], m["cid"]))
        return {
            "room_name": self.room_name,
            "host_cid": self.host_cid,
            "next_order": self.next_order,
            "members": [
                {"cid": m["cid"], "id": m["id"], "order": m["order"],
                 "ready": bool(m["ready"]), "spec": bool(m.get("spec")),
                 "offline": bool(m.get("offline"))}
                for m in ordered
            ],
            "in_game": self.in_game,
            "match_id": self.match_id,
            "match_ids": list(self.match_ids),
            "match_cids": dict(self.match_cids),
            "dead": list(self.dead_order),
            "rules_info": self.rules_info,
            "last_result": self.last_result if not self.in_game else None,
        }

    def _apply_online_state(self, st):
        """수신한 상태 스냅샷을 로컬 상태에 반영 (lock 안에서 호출).
        반환: (host_changed_info 또는 None, new_rules_info 또는 None)"""
        if not isinstance(st, dict):
            return None, None
        old_host = self.host_cid
        if isinstance(st.get("room_name"), str) and st["room_name"]:
            self.room_name = st["room_name"]
        if isinstance(st.get("next_order"), int):
            self.next_order = max(self.next_order, st["next_order"])
        mems = st.get("members")
        if isinstance(mems, list):
            new_members = {}
            for m in mems:
                if isinstance(m, dict) and m.get("cid") and m.get("id"):
                    c = str(m["cid"])[:32]
                    try:
                        order_val = int(m.get("order", 0))
                    except (TypeError, ValueError):
                        continue
                    new_members[c] = {
                        "cid": c,
                        "id": str(m["id"])[:20],
                        "order": order_val,
                        "ready": bool(m.get("ready")),
                        "spec": bool(m.get("spec")),
                        "offline": bool(m.get("offline")),
                    }
            if new_members:
                self.members = new_members
                # 오프라인 마감 시간 정리
                for c in list(self.offline_deadlines.keys()):
                    if c not in self.members or not self.members[c].get("offline"):
                        self.offline_deadlines.pop(c, None)
                for c, m in self.members.items():
                    if m.get("offline") and c not in self.offline_deadlines and c != self.cid:
                        self.offline_deadlines[c] = time.time() + RECONNECT_GRACE
        new_host = str(st.get("host_cid", ""))[:32]
        host_chg = None
        if new_host:
            self.host_cid = new_host
            self.is_host = (self.cid == new_host)
            if self.cid in self.members:
                self.host_spec = bool(self.members[self.cid].get("spec"))
            if old_host and old_host != new_host:
                hnick = self.members.get(new_host, {}).get("id", "")
                host_chg = (hnick, self.is_host)
        if isinstance(st.get("match_cids"), dict):
            self.match_cids = {str(k)[:20]: str(v)[:32] for k, v in st["match_cids"].items()}
        rinfo = st.get("rules_info")
        rules_changed = None
        if isinstance(rinfo, dict) and rinfo != self.rules_info:
            self.rules_info = rinfo
            rules_changed = rinfo
        return host_chg, rules_changed

    def _build_online_players(self):
        """lock 안에서 호출: UI에 전달할 player list 생성"""
        ordered = sorted(self.members.values(), key=lambda m: (m["order"], m["cid"]))
        plist = []
        for m in ordered:
            ih = (m["cid"] == self.host_cid)
            plist.append({
                "id": m["id"],
                "ready": True if ih else bool(m.get("ready")),
                "is_host": ih,
                "spec": bool(m.get("spec")),
                "offline": bool(m.get("offline")),
            })
        self.players = plist
        return list(plist)

    def _emit_online_players(self):
        with self.lock:
            plist = self._build_online_players()
        self.emit("PLAYER_LIST", list=plist)

    def _clear_board_subs(self):
        mq = self.mq
        with self.lock:
            old = list(self._sub_boards)
            self._sub_boards.clear()
            root = self.topic_root
        if mq is not None:
            for tcid in old:
                try:
                    mq.unsubscribe(f"{root}/b/{tcid}")
                except Exception:
                    pass

    def _set_online_watch(self, target_nicks):
        with self.lock:
            nick_to_cid = dict(self.match_cids)
            for c, m in self.members.items():
                nick_to_cid.setdefault(m["id"], c)
            new_cids = set()
            fresh = []
            for nick in sorted(target_nicks):
                tcid = nick_to_cid.get(nick)
                if tcid and tcid != self.cid:
                    new_cids.add(tcid)
                    if tcid not in self._sub_boards and nick in self.last_board:
                        fresh.append((nick, self.last_board[nick]))
            to_sub = new_cids - self._sub_boards
            to_unsub = self._sub_boards - new_cids
            self._sub_boards = new_cids
            root = self.topic_root
            mq = self.mq
        if mq is not None:
            for tcid in to_unsub:
                try:
                    mq.unsubscribe(f"{root}/b/{tcid}")
                except Exception:
                    pass
            for tcid in to_sub:
                try:
                    mq.subscribe(f"{root}/b/{tcid}")
                except Exception:
                    pass
        for nick, cached in fresh:
            self.emit("BOARD", id=nick, **cached)

    def _send_online_attack(self, target, lines):
        with self.lock:
            if not (self.in_game and self.connected):
                return
            valid = [p for p in self.alive if p != self.nickname]
            if not valid:
                return
            dest = target if target in valid else random.choice(valid)
            dest_cid = self.match_cids.get(dest)
            if not dest_cid:
                return
            mid = self.match_id
            root = self.topic_root
            cid = self.cid
            nick = self.nickname
            is_off = self.members.get(dest_cid, {}).get("offline", False)
            if is_off:
                self._pending_online_attacks.setdefault(dest_cid, []).append((mid, lines))
                return
        self._mq_publish(f"{root}/atk/{dest_cid}", json.dumps({
            "type": "ATTACK", "from": nick, "from_cid": cid,
            "lines": lines, "match_id": mid,
        }))

    def _flush_pending_attacks_for(self, target_cid):
        with self.lock:
            queued = self._pending_online_attacks.pop(target_cid, [])
            if not queued or not self.in_game:
                return
            mid = self.match_id
            root = self.topic_root
            cid = self.cid
            nick = self.nickname
        for q_mid, lines in queued:
            if q_mid == mid:
                self._mq_publish(f"{root}/atk/{target_cid}", json.dumps({
                    "type": "ATTACK", "from": nick, "from_cid": cid,
                    "lines": lines, "match_id": mid,
                }))

    def _elect_online_host(self, reason="auto"):
        """온라인 방장 자동 승계: 가장 먼저 들어온(order 최소) 생존 온라인 멤버에게 부여"""
        with self.lock:
            if not self.members:
                return
            online_cids = [c for c, m in self.members.items() if not m.get("offline")]
            pool = online_cids if online_cids else list(self.members.keys())
            new_cid = min(pool, key=lambda c: (self.members[c]["order"], c))
            self.host_cid = new_cid
            self.is_host = (self.cid == new_cid)
            self.members[new_cid]["ready"] = True
            if self.is_host:
                self.is_ready = True
                self.host_spec = bool(self.members[new_cid].get("spec"))
            new_nick = self.members[new_cid]["id"]
            is_me = self.is_host
            state = self._online_state_snapshot() if is_me else None
            rinfo = dict(self.rules_info, type="RULES", cid=self.cid) if (is_me and self.rules_info) else None
            root = self.topic_root
            cid = self.cid
        self.emit("HOST_CHANGED", host=new_nick, is_me=is_me, reason=reason)
        self._emit_online_players()
        if is_me:
            self._mq_publish(f"{root}/ctrl", json.dumps({"type": "STATE", "cid": cid, "state": state}))
            if rinfo:
                self._mq_publish(f"{root}/ctrl", json.dumps(rinfo))

    def _online_mark_dead(self, pid):
        """온라인 P2P: 탈락 기록 (모든 피어가 동일하게 계산 → 방장 이탈 중에도 판 정상 종료)"""
        with self.lock:
            if not self.in_game or pid not in self.alive:
                return
            self.alive.discard(pid)
            self.dead_order.append(pid)
            left = len(self.alive)
            finished = left <= 1
            winner = next(iter(self.alive), None)
            ranking = ([winner] if winner else []) + list(reversed(self.dead_order))
            need_elect = False
            if finished:
                self.in_game = False
                self.is_ready = self.is_host
                self.last_result = {"winner": winner, "ranking": ranking}
                self._pending_online_attacks.clear()
                for c, m in self.members.items():
                    m["ready"] = (c == self.host_cid)
                need_elect = (self.host_cid not in self.members) and bool(self.members)
        self.emit("ELIMINATED", id=pid, left=left)
        if finished:
            self._clear_board_subs()
            self.emit("RESULT", winner=winner, ranking=ranking)
            if need_elect:
                self._elect_online_host(reason="match_end")
            else:
                self._emit_online_players()

    def _online_drop_member(self, target_cid, reason="leave"):
        """온라인 멤버 최종 퇴장(정상 퇴장 또는 12초 유예 만료)"""
        with self.lock:
            info = self.members.pop(target_cid, None)
            self.offline_deadlines.pop(target_cid, None)
            self._pending_online_attacks.pop(target_cid, None)
            if info is None:
                return
            nick = info["id"]
            was_host = (target_cid == self.host_cid)
            was_in_game = self.in_game
            was_alive = nick in self.alive
        if was_in_game and was_alive:
            self._online_mark_dead(nick)
        with self.lock:
            still_in_game = self.in_game
            need_elect = was_host and not still_in_game and (self.host_cid not in self.members) and bool(self.members)
        if was_host and still_in_game:
            self.emit("STATUS", text=f"방장({nick})이 나갔어요. 이번 판이 끝나면 방장이 자동 승계돼요.")
        if need_elect:
            self._elect_online_host(reason="auto")
        else:
            self._emit_online_players()

    def _is_sync_responder(self):
        """재접속한 피어에게 상태 동기화(SYNC)를 보내줄 대표 피어인가 (방장, 또는 방장 이탈 시 최선임)"""
        with self.lock:
            if self.is_host:
                return True
            if self.host_cid in self.members and not self.members[self.host_cid].get("offline"):
                return False
            online_cids = [c for c, m in self.members.items() if not m.get("offline")]
            if not online_cids:
                return False
            leader = min(online_cids, key=lambda c: (self.members[c]["order"], c))
            return leader == self.cid

    def _online_monitor(self, sid):
        """온라인 백그라운드 감시: 본인 재접속 타임아웃, 타인 12초 유예 만료, 관전자 보드 플러시"""
        while self.connected and self.online and sid == self.session:
            time.sleep(0.15)
            now = time.time()
            # 1) 본인 재접속 유예 만료 검사
            timed_out_self = False
            expired_others = []
            flush_boards = []
            with self.lock:
                if not (self.connected and self.online and sid == self.session):
                    break
                if self._reconnecting and now - self._disconnect_ts >= RECONNECT_GRACE:
                    timed_out_self = True
                else:
                    for ocid, dl in list(self.offline_deadlines.items()):
                        if now >= dl:
                            self.offline_deadlines.pop(ocid, None)
                            expired_others.append(ocid)
                    if self.in_game and self.nickname not in self.alive:
                        for nick in list(self._rx_pending.keys()):
                            if now - self._rx_sent_at.get(nick, 0.0) >= SPEC_INTERVAL:
                                data = self._rx_pending.pop(nick)
                                self._rx_sent_at[nick] = now
                                flush_boards.append((nick, data))
            if timed_out_self:
                self.emit("STATUS", text="재접속 유예 시간(12초)이 초과되어 연결이 종료되었어요.")
                self.leave()
                self.emit("DISCONNECTED", reason="lost")
                return
            for ocid in expired_others:
                self._online_drop_member(ocid, reason="timeout")
            for nick, data in flush_boards:
                self.emit("BOARD", id=nick, **data)

    def _attach_online_callbacks(self, c, sid, is_initial_host):
        def on_connect(cl, u, f, rc):
            if sid != self.session or not self.connected:
                return
            if rc != 0:
                self.emit("STATUS", text=f"온라인 서버 연결 실패 (코드 {rc}). 잠시 후 다시 시도해 주세요.")
                self.leave()
                self.emit("DISCONNECTED", reason="connect")
                return
            with self.lock:
                root = self.topic_root
                cid = self.cid
                nick = self.nickname
                want_spec = self.want_spec
                was_reconn = self._reconnecting
                joined = self._online_joined
                subs = list(self._sub_boards)
                if is_initial_host and not joined:
                    self._online_joined = True
                    joined = True
                if was_reconn:
                    self._reconnecting = False
            cl.subscribe(f"{root}/ctrl")
            cl.subscribe(f"{root}/atk/{cid}")
            for tcid in subs:
                cl.subscribe(f"{root}/b/{tcid}")
            if was_reconn:
                self.emit("RECONNECTED", id=nick)
                self._mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "RECONNECTED", "cid": cid, "id": nick,
                }))
            elif not is_initial_host and not joined:
                self._mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "JOIN", "cid": cid, "id": nick, "ver": VERSION, "spec": want_spec,
                }))

        def on_disconnect(cl, u, rc):
            if sid != self.session or not self.connected:
                return
            if rc != 0:
                with self.lock:
                    if not self._reconnecting:
                        self._reconnecting = True
                        self._disconnect_ts = time.time()
                        notify = self._online_joined
                    else:
                        notify = False
                if notify:
                    self.emit("RECONNECTING", grace=int(RECONNECT_GRACE))

        def on_message(cl, u, m):
            if sid != self.session or not self.connected:
                return
            try:
                self._handle_online_msg(sid, m.topic, m.payload)
            except Exception as e:
                print(f"[경고] 온라인 메시지 처리 오류: {e}")

        c.on_connect = on_connect
        c.on_disconnect = on_disconnect
        c.on_message = on_message

    def start_online_host(self, room_name):
        """온라인 방 만들기 (중계 없는 MQTT P2P). 방 코드는 self.code"""
        self.leave()
        code = self.new_code()
        cid = "".join(random.choice("abcdef0123456789") for _ in range(12))
        root = f"{MQTT_ROOT}/{code}"
        will_payload = json.dumps({"type": "OFFLINE", "cid": cid, "id": self.nickname})
        c, err = self._mq_make(f"{root}/ctrl", will_payload)
        if c is None:
            return False, err
        with self.lock:
            self.session += 1
            sid = self.session
            self.reset()
            self.is_host = True
            self.connected = True
            self.is_ready = True
            self.online = True
            self.room_name = room_name
            self.code = code
            self.cid = cid
            self.topic_root = root
            self.host_cid = cid
            self.next_order = 1
            self.members = {
                cid: {"cid": cid, "id": self.nickname, "order": 0,
                      "ready": True, "spec": False, "offline": False}
            }
            self.mq = c
        self._attach_online_callbacks(c, sid, is_initial_host=True)
        try:
            c.connect_async(MQTT_BROKER, MQTT_PORT, MQTT_KEEPALIVE)
            c.loop_start()
        except Exception as e:
            self.leave()
            return False, f"온라인 서버 연결 실패: {e}"
        threading.Thread(target=self._online_monitor, args=(sid,), daemon=True).start()
        self._emit_online_players()
        return True, ""

    def connect_online(self, code, spectator=False):
        """온라인 방 접속 (중계 없는 MQTT P2P)"""
        self.leave()
        code = "".join(ch for ch in code.upper() if ch.strip())
        if not code:
            self.emit("STATUS", text="방 코드를 입력해 주세요.")
            return
        cid = "".join(random.choice("abcdef0123456789") for _ in range(12))
        root = f"{MQTT_ROOT}/{code}"
        will_payload = json.dumps({"type": "OFFLINE", "cid": cid, "id": self.nickname})
        c, err = self._mq_make(f"{root}/ctrl", will_payload)
        if c is None:
            self.emit("STATUS", text=err)
            self.emit("DISCONNECTED", reason="connect")
            return
        with self.lock:
            self.session += 1
            sid = self.session
            self.reset()
            self.want_spec = bool(spectator)
            self.online = True
            self.connected = True
            self.is_host = False
            self.is_ready = False
            self.code = code
            self.cid = cid
            self.topic_root = root
            self.mq = c
        self._attach_online_callbacks(c, sid, is_initial_host=False)

        def watchdog():
            for i in range(24):                       # 최대 약 12초 기다림
                time.sleep(0.5)
                if sid != self.session or self._online_joined or not self.connected:
                    return
                if i % 6 == 5 and self.connected:
                    self._mq_publish(f"{root}/ctrl", json.dumps({
                        "type": "JOIN", "cid": cid, "id": self.nickname,
                        "ver": VERSION, "spec": self.want_spec,
                    }))
            if sid == self.session and not self._online_joined and self.connected:
                self.emit("STATUS", text=f"방 {code} 을(를) 찾지 못했어요. 코드를 확인하거나 방장이 방을 만들었는지 확인해 주세요.")
                self.leave()
                self.emit("DISCONNECTED", reason="connect")

        try:
            c.connect_async(MQTT_BROKER, MQTT_PORT, MQTT_KEEPALIVE)
            c.loop_start()
        except Exception as e:
            self.emit("STATUS", text=f"온라인 서버 연결 실패: {e}")
            self.leave()
            self.emit("DISCONNECTED", reason="connect")
            return
        threading.Thread(target=watchdog, daemon=True).start()
        threading.Thread(target=self._online_monitor, args=(sid,), daemon=True).start()

    def _handle_online_msg(self, sid, topic, payload):
        if not (self.connected and self.online and sid == self.session):
            return
        try:
            msg = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        root = self.topic_root
        # ---- 1) 직접 보드 수신 (/b/{sender_cid}) ----
        if topic.startswith(f"{root}/b/"):
            sender_cid = str(msg.get("cid", ""))[:32]
            if sender_cid == self.cid:
                return
            nick = str(msg.get("id", ""))[:20]
            data = {k: msg[k] for k in self.BOARD_KEYS if k in msg}
            if not nick or "b" not in data:
                return
            now = time.time()
            with self.lock:
                if not self.in_game:
                    return
                self.last_board[nick] = data
                if self.nickname not in self.alive:   # 관전자/탈락자 수신 측 쓰로틀링
                    if now - self._rx_sent_at.get(nick, 0.0) < SPEC_INTERVAL:
                        self._rx_pending[nick] = data
                        return
                    self._rx_sent_at[nick] = now
                    self._rx_pending.pop(nick, None)
            self.emit("BOARD", id=nick, **data)
            return

        # ---- 2) 직접 공격 수신 (/atk/{my_cid}) ----
        if topic == f"{root}/atk/{self.cid}":
            if msg.get("type") != "ATTACK":
                return
            if str(msg.get("from_cid", "")) == self.cid:
                return
            try:
                lines = int(msg.get("lines", 0))
                mid = int(msg.get("match_id", 0))
            except (TypeError, ValueError):
                return
            if lines <= 0:
                return
            with self.lock:
                if not self.in_game or mid != self.match_id or self.nickname not in self.alive:
                    return
            self.emit("ATTACK", **{"from": str(msg.get("from", ""))[:20], "lines": lines})
            return

        # ---- 3) 방 공통 제어 채널 (/ctrl) ----
        if topic != f"{root}/ctrl":
            return
        kind = msg.get("type")
        scid = str(msg.get("cid", ""))[:32]

        if kind == "JOIN":
            if not self._is_sync_responder() or not scid or scid == self.cid:
                return
            nick = str(msg.get("id", "")).strip()[:20]
            spec = bool(msg.get("spec"))
            with self.lock:
                existing_m = self.members.get(scid)
                if existing_m is not None and existing_m["id"] == nick:
                    bad, code = "", ""                # 재전송된 JOIN
                else:
                    existing_nicks = {m["id"] for m in self.members.values()}
                    bad, code = self._check_join(nick, msg.get("ver"), spec, existing_nicks)
                    if not bad:
                        self.members[scid] = {
                            "cid": scid, "id": nick, "order": self.next_order,
                            "ready": False, "spec": spec, "offline": False,
                        }
                        self.next_order += 1
                state = self._online_state_snapshot() if not bad else None
            if bad:
                self._mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "JOIN_FAIL", "cid": self.cid, "target_cid": scid,
                    "reason": bad, "code": code,
                }))
                return
            self._mq_publish(f"{root}/ctrl", json.dumps({
                "type": "JOIN_OK", "cid": self.cid, "target_cid": scid, "state": state,
            }))
            self._emit_online_players()
            return

        if kind == "JOIN_FAIL":
            if str(msg.get("target_cid", "")) == self.cid and not self._online_joined:
                self.emit("JOIN_FAIL", reason=msg.get("reason", ""), code=msg.get("code", ""))
            return

        if kind == "JOIN_OK":
            if scid == self.cid:
                return
            tcid = str(msg.get("target_cid", ""))
            st = msg.get("state")
            is_me_joining = (tcid == self.cid and not self._online_joined)
            if not is_me_joining and not self._online_joined:
                return
            spec_start = None
            if not isinstance(st, dict):
                return
            with self.lock:
                host_chg, rules_chg = self._apply_online_state(st)
                if is_me_joining:
                    self._online_joined = True
                    if st.get("in_game"):
                        try:
                            mid_val = int(st.get("match_id", 0))
                        except (TypeError, ValueError):
                            mid_val = 0
                        mids = st.get("match_ids")
                        dids = st.get("dead")
                        self.in_game = True
                        self.match_id = mid_val
                        self.match_ids = list(mids) if isinstance(mids, list) else []
                        self.dead_order = list(dids) if isinstance(dids, list) else []
                        self.alive = set(self.match_ids) - set(self.dead_order)
                        spec_start = (list(self.match_ids), list(self.dead_order))
            if is_me_joining:
                self.emit("CONNECTED", ip=self.code)
            if rules_chg:
                self.emit("RULES", rules=rules_chg.get("rules"), limits=rules_chg.get("limits"))
            if host_chg:
                self.emit("HOST_CHANGED", host=host_chg[0], is_me=host_chg[1], reason="sync")
            self._emit_online_players()
            if spec_start is not None:
                self.emit("SPEC_START", players=spec_start[0], dead=spec_start[1])
            return

        if not self._online_joined:
            return

        if kind == "STATE":
            if scid == self.cid:
                return
            st = msg.get("state")
            with self.lock:
                if self.host_cid and self.host_cid in self.members and scid != self.host_cid:
                    # 방장 자동 승계 직후 옛 방장 LEAVE 보다 새 방장 STATE 가 먼저 도착한 경우만 허용
                    allow_elected = False
                    if isinstance(st, dict) and str(st.get("host_cid", "")) == scid and scid in self.members:
                        mems = st.get("members")
                        st_cids = {str(m.get("cid", "")) for m in mems if isinstance(m, dict)} if isinstance(mems, list) else set()
                        if self.host_cid not in st_cids:
                            others = [c for c, m in self.members.items()
                                      if c != self.host_cid and not m.get("offline")]
                            if others and min(others, key=lambda c: (self.members[c]["order"], c)) == scid:
                                allow_elected = True
                    if not allow_elected:
                        return
                host_chg, rules_chg = self._apply_online_state(st)
            if rules_chg:
                self.emit("RULES", rules=rules_chg.get("rules"), limits=rules_chg.get("limits"))
            if host_chg:
                self.emit("HOST_CHANGED", host=host_chg[0], is_me=host_chg[1], reason="sync")
            self._emit_online_players()
            return

        if kind == "SYNC":
            if str(msg.get("target_cid", "")) != self.cid or scid == self.cid:
                return
            st = msg.get("state")
            dead_diff = []
            sync_result = None
            with self.lock:
                host_chg, rules_chg = self._apply_online_state(st)
                if isinstance(st, dict):
                    if self.in_game and st.get("in_game") and st.get("match_id") == self.match_id:
                        for dnick in st.get("dead", []):
                            if dnick in self.alive:
                                dead_diff.append(dnick)
                    elif self.in_game and not st.get("in_game") and st.get("last_result"):
                        sync_result = st["last_result"]
                        self.in_game = False
                        self.is_ready = self.is_host
            for dnick in dead_diff:
                self._online_mark_dead(dnick)
            if sync_result is not None:
                self._clear_board_subs()
                self.emit("RESULT", **sync_result)
            if rules_chg:
                self.emit("RULES", rules=rules_chg.get("rules"), limits=rules_chg.get("limits"))
            if host_chg:
                self.emit("HOST_CHANGED", host=host_chg[0], is_me=host_chg[1], reason="sync")
            self._emit_online_players()
            return

        if kind == "READY":
            if scid == self.cid:
                return
            with self.lock:
                if scid in self.members:
                    self.members[scid]["ready"] = bool(msg.get("ready"))
            self._emit_online_players()
            return

        if kind == "ROLE_REQ":
            if not self.is_host or scid not in self.members:
                return
            want_spec = bool(msg.get("spec"))
            with self.lock:
                if self.in_game:
                    bad = "대전 중에는 바꿀 수 없어요"
                elif not want_spec and self._player_count() >= MAX_PLAYERS:
                    bad = "참가자 자리가 가득 찼어요"
                else:
                    bad = ""
                    self.members[scid]["spec"] = want_spec
                    self.members[scid]["ready"] = False
                state = self._online_state_snapshot() if not bad else None
            if bad:
                self._mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "ROLE_FAIL", "cid": self.cid, "target_cid": scid, "reason": bad,
                }))
                return
            self._mq_publish(f"{root}/ctrl", json.dumps({
                "type": "STATE", "cid": self.cid, "state": state,
            }))
            self._emit_online_players()
            return

        if kind == "ROLE_FAIL":
            if str(msg.get("target_cid", "")) == self.cid:
                self.emit("ROLE_FAIL", reason=msg.get("reason", ""))
            return

        if kind == "RULES":
            if scid == self.cid:
                return
            rinfo = {"rules": msg.get("rules"), "limits": msg.get("limits")}
            with self.lock:
                if self.host_cid and self.host_cid in self.members and scid != self.host_cid:
                    return
                self.rules_info = rinfo
            self.emit("RULES", rules=rinfo["rules"], limits=rinfo["limits"])
            return

        if kind == "START":
            if scid == self.cid:
                return
            ids = msg.get("players", [])
            if not isinstance(ids, list):
                return
            mcids = msg.get("cids", {})
            with self.lock:
                if self.host_cid and self.host_cid in self.members and scid != self.host_cid:
                    return
                try:
                    self.match_id = int(msg.get("match_id", self.match_id + 1))
                except (TypeError, ValueError):
                    return
                self.match_ids = list(ids)
                self.match_cids = {str(k)[:20]: str(v)[:32] for k, v in mcids.items()} if isinstance(mcids, dict) else {}
                self.alive = set(ids)
                self.dead_order = []
                self.last_result = None
                self.in_game = True
                self.last_board.clear()
                self._pending_online_attacks.clear()
                self._rx_sent_at.clear()
                self._rx_pending.clear()
            self._clear_board_subs()
            self.emit("START", seed=msg.get("seed", 0), players=ids,
                      rules=msg.get("rules"), limits=msg.get("limits"))
            return

        if kind == "DEAD":
            if scid == self.cid:
                return
            try:
                mid = int(msg.get("match_id", 0))
            except (TypeError, ValueError):
                return
            with self.lock:
                if mid != self.match_id:
                    return
                nick = self.members.get(scid, {}).get("id") or str(msg.get("id", ""))[:20]
            if nick:
                self._online_mark_dead(nick)
            return

        if kind == "HOST_TRANSFER":
            if scid == self.cid:
                return
            to_cid = str(msg.get("to_cid", ""))[:32]
            with self.lock:
                if scid != self.host_cid or self.in_game or to_cid not in self.members:
                    return
                if scid in self.members:
                    self.members[scid]["ready"] = False
                self.host_cid = to_cid
                self.is_host = (self.cid == to_cid)
                self.members[to_cid]["ready"] = True
                if self.is_host:
                    self.is_ready = True
                    self.host_spec = bool(self.members[to_cid].get("spec"))
                to_nick = self.members[to_cid]["id"]
                is_me = self.is_host
            self.emit("HOST_CHANGED", host=to_nick, is_me=is_me, reason="manual")
            self._emit_online_players()
            return

        if kind == "OFFLINE":
            if not scid:
                return
            if scid == self.cid:
                with self.lock:
                    alive_self = self._online_joined and not self._reconnecting
                    my_cid = self.cid
                    my_nick = self.nickname
                if alive_self:
                    self._mq_publish(f"{root}/ctrl", json.dumps({
                        "type": "RECONNECTED", "cid": my_cid, "id": my_nick,
                    }))
                return
            with self.lock:
                m = self.members.get(scid)
                if m is None or m.get("offline"):
                    return
                m["offline"] = True
                self.offline_deadlines[scid] = time.time() + RECONNECT_GRACE
                nick = m["id"]
            self.emit("PLAYER_OFFLINE", id=nick, grace=int(RECONNECT_GRACE))
            self._emit_online_players()
            return

        if kind == "RECONNECTED":
            if not scid or scid == self.cid:
                return
            with self.lock:
                m = self.members.get(scid)
                if m is None:
                    return
                m["offline"] = False
                self.offline_deadlines.pop(scid, None)
                nick = m["id"]
            self._flush_pending_attacks_for(scid)
            self.emit("PLAYER_RECONNECTED", id=nick)
            self._emit_online_players()
            if self._is_sync_responder():
                with self.lock:
                    state = self._online_state_snapshot()
                    my_cid = self.cid
                self._mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "SYNC", "cid": my_cid, "target_cid": scid, "state": state,
                }))
            return

        if kind == "LEAVE":
            if not scid or scid == self.cid:
                return
            self._online_drop_member(scid, reason="leave")
            return

    def _online_leave(self):
        mq = self.mq
        self.mq = None
        if mq is None:
            return
        try:
            # 온라인 방은 방장이 나가도 ROOM_CLOSED 를 보내지 않고 LEAVE 를 발행 → 자동 승계
            mq.publish(f"{self.topic_root}/ctrl", json.dumps({
                "type": "LEAVE", "cid": self.cid, "id": self.nickname,
            }))
            time.sleep(0.15)
            mq.disconnect()
            if getattr(mq, "_thread", None) is threading.current_thread():
                threading.Thread(target=mq.loop_stop, daemon=True).start()
            else:
                mq.loop_stop()
        except Exception:
            pass

    # ==========================================================
    # 방 탐색 / 나가기
    # ==========================================================
    def search_rooms(self, seconds=1.5):
        def work():
            found = {}
            ls = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                ls.settimeout(0.3)
                ls.bind(("", UDP_PORT))
                end = time.time() + seconds
                while time.time() < end:
                    try:
                        data, addr = ls.recvfrom(2048)
                        info = json.loads(data.decode("utf-8"))
                        if not isinstance(info, dict) or "room" not in info:
                            continue
                        info.setdefault("ip", addr[0])
                        found[(info["ip"], info["room"])] = info
                    except socket.timeout:
                        continue
                    except ValueError:
                        continue
            except Exception:
                pass
            finally:
                ls.close()
            self.emit("ROOMS", rooms=list(found.values()))
        threading.Thread(target=work, daemon=True).start()

    def leave(self):
        """방 나가기 (로컬 방장이면 방 닫기, 온라인 방장이면 LEAVE 발행 → 자동 승계)"""
        with self.lock:
            was_host = self.is_host and self.connected
            was_online = self.online
            conns = [c["conn"] for c in self.clients.values() if c.get("conn") is not None]
            sock, server = self.sock, self.server
            self.session += 1
            self.connected = False
            self.in_game = False
            self._reconnecting = False
            self._online_joined = False
        if was_online:
            self._online_leave()
            conns = []
        elif was_host:
            for conn in conns:
                self._send(conn, {"type": "ROOM_CLOSED"})
        elif sock is not None:
            self._send(sock, {"type": "LEAVE"})
        for s in [sock, server] + conns:
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass
        with self.lock:
            self.reset()
