# -*- coding: utf-8 -*-
"""
NEON TETRIS 통신 모듈 v5.10.0  (tetris.py 와 같은 폴더에 두세요)
- 로컬 대전: UDP 9998(방 탐색) / TCP 9999(방장 중계 유지) + 12초 재접속 복귀
- 온라인 대전: 공개 MQTT 브로커 TLS(8883) 기반 중계 없는 직접 통신(P2P)
  · 제어(/ctrl), 공격(/atk/{cid}), 보드(/b/{cid}) 토픽 분리 → 방장 중계 부하 제거
  · 방장 자동 승계(입장 순) + 대기실 수동 방장 넘기기 (대전 중 이탈 시 판 유지 후 종료 시 승계)
  · 방장 포함 전원 LWT(OFFLINE) + 12초 자동 재접속 복귀 + rc 접속 검증
- 구조: LocalNet(로컬 TCP/UDP) + OnlineNet(온라인 MQTT P2P) + NetworkManager(공통 상태·공개 API)
- 브로커 주소/포트는 아래 [설정] 에서만 바꾸면 돼요.
"""
import json
import re
import base64
import hashlib
import time
import queue
import socket
import random
import threading
import weakref

# ----- [설정] ---------------------------------------------------------
MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT = 8883               # 8883 = TLS 암호화 (1883 은 암호화 없음)
MQTT_TLS = True
MQTT_ROOT = "neontetris_online_v2"
# ---------------------------------------------------------------------
VERSION = "5.10.0"                # tetris.py 가 시작할 때 같은 값으로 덮어써요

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
                 "PLAYER_OFFLINE", "PLAYER_RECONNECTED", "CHAT", "BG")

MAX_BG_B64 = 24576             # 상대 배경 썸네일 Base64 상한 (약 18KB 바이너리)
_B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")


def _validate_bg_b64(img):
    """공유용 JPEG Base64 썸네일 검증 (길이·문자셋·JPEG 매직바이트 0xFF 0xD8)."""
    if not isinstance(img, str) or not (4 <= len(img) <= MAX_BG_B64):
        return ""
    if not _B64_RE.match(img):
        return ""
    try:
        raw = base64.b64decode(img, validate=True)
    except Exception:
        return ""
    if len(raw) < 4 or raw[0] != 0xFF or raw[1] != 0xD8:
        return ""
    return img


def _hash_pw(pw):
    p = str(pw or "").strip()
    if not p:
        return ""
    return hashlib.sha256(("nt_pw:" + p).encode("utf-8")).hexdigest()[:24]


VALID_KINDS = ("t", "p")


def _norm_kind(k):
    return k if k in VALID_KINDS else "t"


def _norm_kinds_map(raw, ids=None):
    out = {}
    if isinstance(raw, dict):
        for nick, k in raw.items():
            out[str(nick)[:20]] = _norm_kind(k)
    if ids is not None:
        for nick in ids:
            out.setdefault(nick, "t")
    return out


def _ver_ok(other):
    """접속 호환 검사 (시멘틱 버저닝): MAJOR.MINOR 가 같으면 PATCH 가 달라도 접속 허용"""
    def mm(v):
        parts = str(v).split(".")
        return tuple(parts[:2]) if len(parts) >= 2 else None
    a = mm(other)
    return a is not None and a == mm(VERSION)


# ==========================================================
# 1) 로컬 대전 모듈 (UDP 9998 탐색 / TCP 9999 방장 중계 + 12초 재접속)
# ==========================================================
class LocalNet:
    """로컬(같은 Wi-Fi) 방장 중계 + 참가자 TCP + UDP 방 탐색 전담.
    상태 속성은 NetworkManager(self.nm)에 두고 접근한다."""

    def __init__(self, nm):
        self.nm = nm

    # ---------------- 세션 / 소켓 송신 ----------------
    def alive_session(self, sid):
        nm = self.nm
        return nm.connected and nm.is_host and not nm.online and sid == nm.session

    def get_send_lock(self, conn):
        nm = self.nm
        with nm._send_locks_guard:
            lk = nm._send_locks.get(conn)
            if lk is None:
                lk = threading.Lock()
                nm._send_locks[conn] = lk
            return lk

    def send(self, conn, data):
        if conn is None:
            return False
        raw = (json.dumps(data) + "\n").encode("utf-8")
        try:
            with self.get_send_lock(conn):
                conn.sendall(raw)
            return True
        except OSError:
            return False

    def broadcast(self, data):
        nm = self.nm
        with nm.lock:
            conns = [c["conn"] for c in nm.clients.values() if c.get("conn") is not None]
        for conn in conns:
            self.send(conn, data)

    def send_client(self, data):
        sock = self.nm.sock
        if sock is not None:
            raw = (json.dumps(data) + "\n").encode("utf-8")
            try:
                with self.get_send_lock(sock):
                    sock.sendall(raw)
            except OSError:
                pass

    # ---------------- 로컬 방장 ----------------
    def start_host(self, room_name, password=""):
        """로컬 방 만들기. 포트가 이미 쓰이는 중이면 (False, 이유) 를 돌려줌"""
        nm = self.nm
        nm.leave()
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("", TCP_PORT))
            server.listen(MAX_PLAYERS)
            server.settimeout(0.5)
        except OSError as e:
            return False, f"방을 만들 수 없어요 (포트 {TCP_PORT} 사용 중?): {e}"
        with nm.lock:
            nm.session += 1
            sid = nm.session
            nm.reset()
            nm.room_pw_hash = _hash_pw(password)
            nm.is_host = True
            nm.connected = True
            nm.is_ready = True
            nm.room_name = room_name
            nm.server = server
        threading.Thread(target=self._accept_loop, args=(server, sid), daemon=True).start()
        threading.Thread(target=self._udp_loop, args=(sid,), daemon=True).start()
        threading.Thread(target=self._grace_loop, args=(sid,), daemon=True).start()
        self.update_players()
        return True, ""

    def _udp_loop(self, sid):
        nm = self.nm
        try:
            bc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bc.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            return
        while self.alive_session(sid):
            try:
                ip = nm.local_ip(max_age=10.0)   # 락 바깥에서 IP 조회
                with nm.lock:
                    cnt = nm._player_count()
                    info = {"room": nm.room_name, "ip": ip, "port": TCP_PORT,
                            "count": cnt,
                            "specs": len(nm.clients) + 1 - cnt,
                            "max": MAX_PLAYERS, "locked": bool(nm.room_pw_hash),
                            "playing": nm.in_game, "ver": VERSION}
                bc.sendto(json.dumps(info).encode("utf-8"), ("<broadcast>", UDP_PORT))
            except Exception:
                pass
            time.sleep(1.0)
        try:
            bc.close()
        except OSError:
            pass

    def _accept_loop(self, server, sid):
        while self.alive_session(sid):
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

    def _grace_loop(self, sid):
        """로컬 방장: 연결이 끊긴 참가자의 12초 재접속 유예 만료 검사"""
        nm = self.nm
        while self.alive_session(sid):
            time.sleep(0.5)
            now = time.time()
            expired = []
            with nm.lock:
                for pid, info in list(nm.clients.items()):
                    ts = info.get("offline_since")
                    if ts is not None and now - ts >= RECONNECT_GRACE:
                        nm.clients.pop(pid, None)
                        nm.watch.pop(pid, None)
                        expired.append(pid)
            for pid in expired:
                if nm.in_game:
                    self.mark_dead(pid)
                self.update_players()

    def _send_match_state(self, pid):
        """로컬: 대전 도중에 들어온 관전자에게 지금 상황(참가자/탈락자)을 알려줌"""
        nm = self.nm
        with nm.lock:
            info = nm.clients.get(pid)
            if not (nm.in_game and info and info.get("spec")):
                return
            conn = info.get("conn")
            data = {"type": "SPEC_START", "players": list(nm.match_ids),
                    "dead": list(nm.dead_order), "kinds": dict(nm.match_kinds)}
        self.send(conn, data)

    def update_players(self):
        nm = self.nm
        with nm.lock:
            nm.players = [{"id": nm.nickname, "ready": True, "is_host": True,
                           "spec": nm.host_spec, "offline": False, "kind": _norm_kind(nm.host_kind)}]
            for nick, info in nm.clients.items():
                nm.players.append({"id": nick, "ready": info["ready"], "is_host": False,
                                   "spec": bool(info.get("spec")),
                                   "offline": info.get("offline_since") is not None,
                                   "kind": _norm_kind(info.get("kind"))})
            plist = list(nm.players)
            rules_info = dict(nm.rules_info, type="RULES") if nm.rules_info else None
        self.broadcast({"type": "PLAYER_LIST", "list": plist})
        if rules_info:
            self.broadcast(rules_info)
        nm.emit("PLAYER_LIST", list=plist)

    def _handle_host_join(self, conn, msg):
        """로컬 방장: JOIN 처리. 성공 시 pid 반환, 실패 시 None"""
        nm = self.nm
        nick = str(msg.get("id", "")).strip()[:20]
        spec = bool(msg.get("spec"))
        tok = str(msg.get("token", ""))[:32] or nm._new_token()
        pid = None
        with nm.lock:
            existing = set(nm.clients.keys()) | {nm.nickname}
            bad, code = nm._check_join(nick, msg.get("ver"), spec, existing, msg.get("pw", ""))
            if not bad:
                pid = nick
                nm.clients[pid] = {
                    "conn": conn, "ready": False, "spec": spec, "kind": "t",
                    "token": tok, "offline_since": None, "queued_attacks": [],
                }
        if bad:
            self.send(conn, {"type": "JOIN_FAIL", "reason": bad, "code": code})
            return None
        self.update_players()
        self._send_match_state(pid)
        return pid

    def _handle_host_rejoin(self, conn, msg):
        """로컬 방장: REJOIN 처리. 성공 시 pid 반환, 실패 시 None"""
        nm = self.nm
        nick = str(msg.get("id", "")).strip()[:20]
        tok = str(msg.get("token", ""))[:32]
        ver = msg.get("ver")
        pid = None
        old_conn = None
        queued = []
        rejoin_payload = None
        with nm.lock:
            info = nm.clients.get(nick)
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
                    "in_game": nm.in_game,
                    "match_id": nm.match_id,
                    "dead": list(nm.dead_order),
                    "left": len(nm.alive),
                    "kinds": dict(nm.match_kinds),
                    "last_result": nm.last_result if not nm.in_game else None,
                }
        if bad:
            self.send(conn, {"type": "JOIN_FAIL", "reason": bad, "code": code})
            return None
        if old_conn is not None and old_conn is not conn:
            try:
                old_conn.close()
            except OSError:
                pass
        self.send(conn, rejoin_payload)
        for atk in queued:
            self.send(conn, atk)
        self.broadcast({"type": "PLAYER_RECONNECTED", "id": pid})
        nm.emit("PLAYER_RECONNECTED", id=pid)
        self.update_players()
        return pid

    def _handle_client(self, conn, sid):
        nm = self.nm
        pid = None
        buf = b""
        explicit_leave = False
        conn.settimeout(None)
        try:
            while self.alive_session(sid):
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
                        pid = self._handle_host_join(conn, msg)
                        if pid is None:
                            return
                    elif kind == "REJOIN":
                        pid = self._handle_host_rejoin(conn, msg)
                        if pid is None:
                            return
                    elif pid is None:
                        continue
                    elif kind == "LEAVE":
                        explicit_leave = True
                        break
                    elif kind == "READY":
                        with nm.lock:
                            if pid in nm.clients:
                                nm.clients[pid]["ready"] = bool(msg.get("ready"))
                        self.update_players()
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
                    elif kind == "KIND":
                        self.set_client_kind(pid, msg.get("kind"))
                    elif kind == "CHAT":
                        txt = str(msg.get("text", "")).strip()[:120]
                        if txt:
                            em = bool(msg.get("emote"))
                            self.broadcast({"type": "CHAT", "id": pid, "text": txt, "emote": em})
                            nm.emit("CHAT", id=pid, text=txt, emote=em)
                    elif kind == "BG_REQ":
                        self._route_bg_req(pid, conn, msg)
                    elif kind == "BG":
                        self._route_bg_reply(pid, msg)
                if explicit_leave:
                    break
        except Exception:
            pass
        finally:
            dropped_now = False
            went_offline = False
            with nm.lock:
                info = nm.clients.get(pid) if pid is not None else None
                if info is not None and info.get("conn") is conn:
                    if explicit_leave or not self.alive_session(sid):
                        del nm.clients[pid]
                        nm.watch.pop(pid, None)
                        dropped_now = True
                    else:
                        info["conn"] = None
                        info["offline_since"] = time.time()
                        went_offline = True
            try:
                conn.close()
            except OSError:
                pass
            if self.alive_session(sid):
                if dropped_now:
                    if nm.in_game:
                        self.mark_dead(pid)
                    self.update_players()
                elif went_offline:
                    self.broadcast({"type": "PLAYER_OFFLINE", "id": pid, "grace": int(RECONNECT_GRACE)})
                    nm.emit("PLAYER_OFFLINE", id=pid, grace=int(RECONNECT_GRACE))
                    self.update_players()

    def start_game(self, sid, mid, seed, ids, kinds, rules, limits):
        self.broadcast({"type": "START", "match_id": mid, "seed": seed,
                        "players": ids, "kinds": kinds, "rules": rules, "limits": limits})
        self.nm.emit("START", seed=seed, players=ids, kinds=kinds, rules=rules, limits=limits)
        threading.Thread(target=self._flush_loop, args=(sid, mid), daemon=True).start()

    def _route_bg_req(self, requester, req_conn, msg):
        """로컬 방장: BG_REQ 유니캐스트 처리/전달."""
        nm = self.nm
        target = str(msg.get("target", ""))[:20]
        try:
            mid = int(msg.get("match_id", 0))
        except (TypeError, ValueError):
            return
        with nm.lock:
            if not nm.in_game or mid != nm.match_id or not target or target == requester:
                return
            if target == nm.nickname:
                b64 = nm.my_bg_b64 if nm._allow_bg_reply() else ""
                dst_conn = None
                host_nick = nm.nickname
            else:
                info = nm.clients.get(target)
                dst_conn = info.get("conn") if info else None
                b64 = ""
                host_nick = ""
        if b64:
            self.send(req_conn, {"type": "BG", "id": host_nick, "match_id": mid, "img": b64})
        elif dst_conn is not None:
            self.send(dst_conn, {"type": "BG_REQ", "from": requester, "match_id": mid})

    def _route_bg_reply(self, sender, msg):
        """로컬 방장: 대상 클라이언트 1명(또는 방장)에게만 BG 유니캐스트 중계."""
        nm = self.nm
        to_nick = str(msg.get("to", ""))[:20]
        try:
            mid = int(msg.get("match_id", 0))
        except (TypeError, ValueError):
            return
        b64 = _validate_bg_b64(msg.get("img", ""))
        if not to_nick or not b64:
            return
        with nm.lock:
            if not nm.in_game or mid != nm.match_id:
                return
            if to_nick == nm.nickname:
                dst_conn = None
                to_host = True
            else:
                info = nm.clients.get(to_nick)
                dst_conn = info.get("conn") if info else None
                to_host = False
        if to_host:
            nm.emit("BG", id=sender, match_id=mid, img=b64)
        elif dst_conn is not None:
            self.send(dst_conn, {"type": "BG", "id": sender, "match_id": mid, "img": b64})

    def request_bg(self, target_nick):
        nm = self.nm
        target = str(target_nick or "")[:20]
        if not target:
            return
        with nm.lock:
            if not nm.connected or not nm.in_game or target == nm.nickname:
                return
            mid = nm.match_id
            is_host = nm.is_host
            if is_host:
                info = nm.clients.get(target)
                dst_conn = info.get("conn") if info else None
                me_nick = nm.nickname
            else:
                dst_conn = None
                me_nick = ""
        if is_host:
            if dst_conn is not None:
                self.send(dst_conn, {"type": "BG_REQ", "from": me_nick, "match_id": mid})
        else:
            self.send_client({"type": "BG_REQ", "target": target, "match_id": mid})

    def set_client_kind(self, pid, gkind):
        """로컬 방장: 참가자가 게임 종류(t/p) 변경 요청 (대기실에서만 가능)"""
        if gkind not in VALID_KINDS:
            return
        nm = self.nm
        changed = False
        with nm.lock:
            info = nm.clients.get(pid)
            if info is not None and not nm.in_game:
                info["kind"] = gkind
                info["ready"] = False
                changed = True
        if changed:
            self.update_players()

    def set_role(self, pid, spec):
        """로컬 방장: 참가자가 역할을 바꾸자고 요청 (대기실에서만 가능)"""
        nm = self.nm
        with nm.lock:
            info = nm.clients.get(pid)
            if info is None:
                return
            conn = info.get("conn")
            if nm.in_game:
                bad = "대전 중에는 바꿀 수 없어요"
            elif not spec and nm._player_count() >= MAX_PLAYERS:
                bad = "참가자 자리가 가득 찼어요"
            else:
                bad = ""
                info["spec"] = bool(spec)
                info["ready"] = False
        if bad:
            self.send(conn, {"type": "ROLE_FAIL", "reason": bad})
            return
        self.update_players()

    def route_attack(self, sender, target, lines):
        """로컬 방장이 공격을 대상에게 전달 (살아 있는 사람만 대상; 끊김 유예 중이면 큐에 보관)"""
        nm = self.nm
        if lines <= 0:
            return
        with nm.lock:
            if not nm.in_game:
                return
            valid = [p for p in nm.alive if p != sender]
            if not valid:
                return
            dest = target if target in valid else random.choice(valid)
            info = nm.clients.get(dest)
            payload = {"type": "ATTACK", "from": sender, "lines": lines}
            if dest == nm.nickname:
                conn = "SELF"
            elif info is None:
                return
            elif info.get("conn") is None:
                info.setdefault("queued_attacks", []).append(payload)
                return
            else:
                conn = info["conn"]
        if conn == "SELF":
            nm.emit("ATTACK", **{"from": sender, "lines": lines})
        else:
            self.send(conn, payload)

    def mark_dead(self, pid):
        """로컬 방장: 탈락 기록. 한 명만 남으면 결과(RESULT)를 모두에게 알림"""
        nm = self.nm
        with nm.lock:
            if not nm.in_game or pid not in nm.alive:
                return
            nm.alive.discard(pid)
            nm.dead_order.append(pid)
            left = len(nm.alive)
            finished = left <= 1
            winner = next(iter(nm.alive), None)
            ranking = ([winner] if winner else []) + list(reversed(nm.dead_order))
            if finished:
                nm.in_game = False
                nm.last_result = {"winner": winner, "ranking": ranking}
                for info in nm.clients.values():
                    info["ready"] = False
                    info["queued_attacks"] = []
        self.broadcast({"type": "ELIMINATED", "id": pid, "left": left})
        nm.emit("ELIMINATED", id=pid, left=left)
        if finished:
            res = {"winner": winner, "ranking": ranking}
            self.broadcast(dict(res, type="RESULT"))
            nm.emit("RESULT", **res)
            self.update_players()

    def route_board(self, sender, msg):
        """로컬 방장: 보드 스냅샷을 저장하고 보고 있는 사람에게만 전달.
        관전자/탈락자(방장 본인 포함)에게는 SPEC_INTERVAL 마다 최신 것만 보냄"""
        nm = self.nm
        data = {k: msg[k] for k in nm.BOARD_KEYS if k in msg}
        if "b" not in data:
            return
        now = time.time()
        with nm.lock:
            if not nm.in_game:
                return
            nm.last_board[sender] = data
            dests = []
            for n, targets in nm.watch.items():
                if sender not in targets or n not in nm.clients:
                    continue
                conn = nm.clients[n].get("conn")
                if conn is None:
                    continue
                if n not in nm.alive:               # 관전자 / 탈락자: 느리게
                    key = (n, sender)
                    if now - nm.sent_at.get(key, 0.0) < SPEC_INTERVAL:
                        nm.pending[key] = data
                        continue
                    nm.sent_at[key] = now
                    nm.pending.pop(key, None)
                dests.append(conn)
            mine = False
            if sender in nm.host_watch:
                if nm.nickname not in nm.alive:     # 방장 본인이 관전자/탈락자일 때도 쓰로틀링
                    hkey = ("__HOST__", sender)
                    if now - nm.sent_at.get(hkey, 0.0) < SPEC_INTERVAL:
                        nm.pending[hkey] = data
                    else:
                        nm.sent_at[hkey] = now
                        nm.pending.pop(hkey, None)
                        mine = True
                else:
                    mine = True
        payload = dict(data, type="BOARD", id=sender)
        for conn in dests:
            self.send(conn, payload)
        if mine:
            nm.emit("BOARD", id=sender, **data)

    def _flush_loop(self, sid, match_id):
        """로컬 방장: 간격 제한 때문에 못 보낸 마지막 화면을 늦게라도 보내줌 (match_id 세대 관리)"""
        nm = self.nm
        while self.alive_session(sid) and nm.in_game and nm.match_id == match_id:
            time.sleep(0.1)
            now = time.time()
            items = []
            host_items = []
            with nm.lock:
                if not (nm.in_game and nm.match_id == match_id):
                    break
                for key in list(nm.pending.keys()):
                    if now - nm.sent_at.get(key, 0.0) >= SPEC_INTERVAL:
                        data = nm.pending.pop(key)
                        nm.sent_at[key] = now
                        viewer, sender = key
                        if viewer == "__HOST__":
                            if sender in nm.host_watch:
                                host_items.append((sender, data))
                        else:
                            conn = nm.clients.get(viewer, {}).get("conn")
                            if conn is not None and sender in nm.watch.get(viewer, ()):
                                items.append((conn, sender, data))
            for conn, sender, data in items:
                self.send(conn, dict(data, type="BOARD", id=sender))
            for sender, data in host_items:
                nm.emit("BOARD", id=sender, **data)

    def set_client_watch(self, pid, targets):
        """로컬 방장: 참가자/관전자가 보고 싶은 사람들을 바꿈"""
        nm = self.nm
        new = nm._clean_targets(targets)
        with nm.lock:
            old = nm.watch.get(pid, set())
            nm.watch[pid] = new
            conn = nm.clients.get(pid, {}).get("conn")
            fresh = [(t, nm.last_board.get(t)) for t in sorted(new - old)]
        if conn is not None:
            for t, cached in fresh:
                if cached:
                    self.send(conn, dict(cached, type="BOARD", id=t))

    # ---------------- 로컬 참가자 + 공통 송신 ----------------
    def set_watch(self, new_targets):
        nm = self.nm
        nm._client_watch = set(new_targets)
        if nm.is_host:
            with nm.lock:
                old = nm.host_watch
                nm.host_watch = new_targets
                fresh = [(t, nm.last_board.get(t)) for t in sorted(new_targets - old)]
            for t, cached in fresh:
                if cached:
                    nm.emit("BOARD", id=t, **cached)
        else:
            self.send_client({"type": "WATCH", "targets": sorted(new_targets)})

    def send_board(self, data):
        nm = self.nm
        if nm.is_host:
            self.route_board(nm.nickname, data)
        else:
            self.send_client(dict(data, type="BOARD"))

    def send_attack(self, target, lines):
        nm = self.nm
        if nm.is_host:
            self.route_attack(nm.nickname, target, lines)
        else:
            self.send_client({"type": "ATTACK", "target": target, "lines": lines})

    def report_dead(self):
        nm = self.nm
        if nm.is_host:
            self.mark_dead(nm.nickname)
        else:
            self.send_client({"type": "DEAD"})

    def toggle_ready(self):
        nm = self.nm
        nm.is_ready = not nm.is_ready
        self.send_client({"type": "READY", "ready": nm.is_ready})
        return nm.is_ready

    def connect(self, ip, spectator=False, password=""):
        """로컬 방에 접속"""
        nm = self.nm
        nm.leave()
        with nm.lock:
            nm.session += 1
            sid = nm.session
            nm.reset()
            nm.want_spec = bool(spectator)
            nm.join_pw_hash = _hash_pw(password)
            nm.server_ip = ip
            nm.token = nm._new_token()
        threading.Thread(target=self._client_loop, args=(ip, sid), daemon=True).start()

    def _process_client_msg(self, msg, ip, state):
        """로컬 참가자: 수신 메시지 1건 처리 (state = {'joined', 'room_closed', 'join_failed'})"""
        nm = self.nm
        kind = msg.pop("type", None)
        if kind == "PLAYER_LIST":
            plist = msg.get("list", [])
            if not isinstance(plist, list):
                return
            with nm.lock:
                nm.players = plist
            if not any(isinstance(p, dict) and p.get("id") == nm.nickname for p in nm.players):
                return
            if not state["joined"]:
                state["joined"] = True
                nm.emit("CONNECTED", ip=ip)
            nm.emit("PLAYER_LIST", list=nm.players)
        elif kind == "REJOIN_OK":
            try:
                mid_val = int(msg.get("match_id", nm.match_id))
            except (TypeError, ValueError):
                mid_val = nm.match_id
            with nm.lock:
                nm.in_game = bool(msg.get("in_game"))
                nm.match_id = mid_val
                if isinstance(msg.get("kinds"), dict):
                    nm.match_kinds = _norm_kinds_map(msg.get("kinds"))
                watch = sorted(nm._client_watch)
            if watch:
                self.send_client({"type": "WATCH", "targets": watch})
            nm.emit("RECONNECTED", id=nm.nickname)
            if msg.get("in_game"):
                nm.emit("MATCH_SYNC", dead=msg.get("dead", []), left=msg.get("left", 0))
            elif isinstance(msg.get("last_result"), dict):
                nm.emit("RESULT", **msg["last_result"])
        elif kind == "BG_REQ":
            requester = str(msg.get("from", ""))[:20]
            try:
                mid = int(msg.get("match_id", 0))
            except (TypeError, ValueError):
                return
            with nm.lock:
                if not nm.in_game or mid != nm.match_id or not requester or requester == nm.nickname:
                    return
                b64 = nm.my_bg_b64 if nm._allow_bg_reply() else ""
                me_nick = nm.nickname
            if b64:
                self.send_client({"type": "BG", "to": requester, "id": me_nick, "match_id": mid, "img": b64})
        elif kind in FORWARD_KINDS:
            if kind == "BG":
                b64 = _validate_bg_b64(msg.get("img", ""))
                try:
                    mid = int(msg.get("match_id", 0))
                except (TypeError, ValueError):
                    return
                with nm.lock:
                    if not nm.in_game or mid != nm.match_id or not b64:
                        return
                nm.emit("BG", id=str(msg.get("id", ""))[:20], match_id=mid, img=b64)
                return
            if kind == "ROOM_CLOSED":
                state["room_closed"] = True
            elif kind == "JOIN_FAIL":
                state["join_failed"] = True
            elif kind == "START":
                try:
                    mid_val = int(msg.get("match_id", nm.match_id + 1))
                except (TypeError, ValueError):
                    mid_val = nm.match_id + 1
                ids = msg.get("players", [])
                kinds = _norm_kinds_map(msg.get("kinds"), ids if isinstance(ids, list) else None)
                msg["kinds"] = kinds
                with nm.lock:
                    nm.in_game = True
                    nm.match_id = mid_val
                    nm.match_kinds = dict(kinds)
            elif kind == "SPEC_START":
                ids = msg.get("players", [])
                kinds = _norm_kinds_map(msg.get("kinds"), ids if isinstance(ids, list) else None)
                msg["kinds"] = kinds
                with nm.lock:
                    nm.match_kinds = dict(kinds)
            elif kind == "RESULT":
                with nm.lock:
                    nm.in_game = False
                    nm.is_ready = False
            nm.emit(kind, **msg)

    def _client_loop(self, ip, sid):
        nm = self.nm
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(4.0)
            sock.connect((ip, TCP_PORT))
            sock.settimeout(None)
        except Exception as e:
            nm.emit("STATUS", text=f"접속 실패: {ip} ({e})")
            nm.emit("DISCONNECTED", reason="connect")
            return
        with nm.lock:
            if sid != nm.session:
                sock.close()
                return
            nm.sock = sock
            nm.connected = True
            nm.is_host = False
            nm.is_ready = False
            tok = nm.token
        self.send_client({"type": "JOIN", "id": nm.nickname, "ver": VERSION,
                          "spec": nm.want_spec, "token": tok, "pw": nm.join_pw_hash})
        state = {"joined": False, "room_closed": False, "join_failed": False}

        while nm.connected and sid == nm.session:
            buf = b""
            try:
                while nm.connected and sid == nm.session:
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
                        self._process_client_msg(msg, ip, state)
            except Exception:
                pass
            try:
                sock.close()
            except OSError:
                pass
            with nm.lock:
                if sid != nm.session or not nm.connected:
                    nm.sock = None
                    return
                nm.sock = None

            if state["room_closed"] or state["join_failed"] or not state["joined"]:
                break

            # ---- 비정상 끊김 → 최대 12초 동안 자동 재접속 시도 ----
            nm.emit("RECONNECTING", grace=int(RECONNECT_GRACE))
            deadline = time.time() + RECONNECT_GRACE
            reconnected_sock = None
            while time.time() < deadline and nm.connected and sid == nm.session:
                time.sleep(0.8)
                if not (nm.connected and sid == nm.session):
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
            with nm.lock:
                if sid != nm.session or not nm.connected:
                    try:
                        reconnected_sock.close()
                    except OSError:
                        pass
                    return
                nm.sock = reconnected_sock
                sock = reconnected_sock
            self.send_client({"type": "REJOIN", "id": nm.nickname, "ver": VERSION, "token": tok})

        was = nm.connected and sid == nm.session
        if sid == nm.session:
            nm.connected = False
            nm.sock = None
        if was and not state["room_closed"] and not state["join_failed"]:
            nm.emit("DISCONNECTED", reason="lost")

    def search_rooms(self, seconds=1.5):
        nm = self.nm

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
            nm.emit("ROOMS", rooms=list(found.values()))
        threading.Thread(target=work, daemon=True).start()


# ==========================================================
# 2) 온라인 대전 모듈 (공개 MQTT TLS P2P + 방장 승계 + 12초 재접속)
# ==========================================================
class OnlineNet:
    """온라인 방 MQTT P2P 전담.
    상태 속성은 NetworkManager(self.nm)에 두고 접근한다."""

    def __init__(self, nm):
        self.nm = nm

    @staticmethod
    def new_code():
        return "".join(random.choice(CODE_CHARS) for _ in range(6))

    # ---------------- 브로커 연결 / 발행 ----------------
    def mq_make(self, will_topic=None, will_payload=None):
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

    def mq_publish(self, topic, payload):
        mq = self.nm.mq
        if mq is not None:
            try:
                mq.publish(topic, payload)
            except Exception:
                pass

    # ---------------- 상태 스냅샷 / 동기화 ----------------
    def state_snapshot(self):
        """온라인 방 전체 상태 스냅샷 (lock 안에서 호출)"""
        nm = self.nm
        ordered = sorted(nm.members.values(), key=lambda m: (m["order"], m["cid"]))
        return {
            "room_name": nm.room_name,
            "host_cid": nm.host_cid,
            "next_order": nm.next_order,
            "members": [
                {"cid": m["cid"], "id": m["id"], "order": m["order"],
                 "ready": bool(m["ready"]), "spec": bool(m.get("spec")),
                 "offline": bool(m.get("offline")), "kind": _norm_kind(m.get("kind"))}
                for m in ordered
            ],
            "in_game": nm.in_game,
            "match_id": nm.match_id,
            "match_ids": list(nm.match_ids),
            "match_cids": dict(nm.match_cids),
            "match_kinds": dict(nm.match_kinds),
            "dead": list(nm.dead_order),
            "rules_info": nm.rules_info,
            "pw_hash": nm.room_pw_hash,
            "last_result": nm.last_result if not nm.in_game else None,
        }

    def apply_state(self, st):
        """수신한 상태 스냅샷을 로컬 상태에 반영 (lock 안에서 호출).
        반환: (host_changed_info 또는 None, new_rules_info 또는 None)"""
        nm = self.nm
        if not isinstance(st, dict):
            return None, None
        old_host = nm.host_cid
        if isinstance(st.get("room_name"), str) and st["room_name"]:
            nm.room_name = st["room_name"]
        if isinstance(st.get("next_order"), int):
            nm.next_order = max(nm.next_order, st["next_order"])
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
                        "kind": _norm_kind(m.get("kind")),
                    }
            if new_members:
                nm.members = new_members
                # 오프라인 마감 시간 정리
                for c in list(nm.offline_deadlines.keys()):
                    if c not in nm.members or not nm.members[c].get("offline"):
                        nm.offline_deadlines.pop(c, None)
                for c, m in nm.members.items():
                    if m.get("offline") and c not in nm.offline_deadlines and c != nm.cid:
                        nm.offline_deadlines[c] = time.time() + RECONNECT_GRACE
        new_host = str(st.get("host_cid", ""))[:32]
        host_chg = None
        if new_host:
            nm.host_cid = new_host
            nm.is_host = (nm.cid == new_host)
            if nm.cid in nm.members:
                nm.host_spec = bool(nm.members[nm.cid].get("spec"))
            if old_host and old_host != new_host:
                hnick = nm.members.get(new_host, {}).get("id", "")
                host_chg = (hnick, nm.is_host)
        if isinstance(st.get("match_cids"), dict):
            nm.match_cids = {str(k)[:20]: str(v)[:32] for k, v in st["match_cids"].items()}
        if isinstance(st.get("match_kinds"), dict):
            nm.match_kinds = _norm_kinds_map(st.get("match_kinds"))
        if isinstance(st.get("pw_hash"), str):
            nm.room_pw_hash = st["pw_hash"][:32]
        rinfo = st.get("rules_info")
        rules_changed = None
        if isinstance(rinfo, dict) and rinfo != nm.rules_info:
            nm.rules_info = rinfo
            rules_changed = rinfo
        return host_chg, rules_changed

    def build_players(self):
        """lock 안에서 호출: UI에 전달할 player list 생성"""
        nm = self.nm
        ordered = sorted(nm.members.values(), key=lambda m: (m["order"], m["cid"]))
        plist = []
        for m in ordered:
            ih = (m["cid"] == nm.host_cid)
            plist.append({
                "id": m["id"],
                "ready": True if ih else bool(m.get("ready")),
                "is_host": ih,
                "spec": bool(m.get("spec")),
                "offline": bool(m.get("offline")),
                "kind": _norm_kind(m.get("kind")),
            })
        nm.players = plist
        return list(plist)

    def emit_players(self):
        nm = self.nm
        with nm.lock:
            plist = self.build_players()
        nm.emit("PLAYER_LIST", list=plist)

    # ---------------- 보드 구독 / 공격 / 탈락 / 방장 승계 ----------------
    def clear_board_subs(self):
        nm = self.nm
        mq = nm.mq
        with nm.lock:
            old = list(nm._sub_boards)
            nm._sub_boards.clear()
            root = nm.topic_root
        if mq is not None:
            for tcid in old:
                try:
                    mq.unsubscribe(f"{root}/b/{tcid}")
                except Exception:
                    pass

    def set_watch(self, target_nicks):
        nm = self.nm
        with nm.lock:
            nick_to_cid = dict(nm.match_cids)
            for c, m in nm.members.items():
                nick_to_cid.setdefault(m["id"], c)
            new_cids = set()
            fresh = []
            for nick in sorted(target_nicks):
                tcid = nick_to_cid.get(nick)
                if tcid and tcid != nm.cid:
                    new_cids.add(tcid)
                    if tcid not in nm._sub_boards and nick in nm.last_board:
                        fresh.append((nick, nm.last_board[nick]))
            to_sub = new_cids - nm._sub_boards
            to_unsub = nm._sub_boards - new_cids
            nm._sub_boards = new_cids
            root = nm.topic_root
            mq = nm.mq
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
            nm.emit("BOARD", id=nick, **cached)

    def send_board(self, data):
        nm = self.nm
        if nm.connected and nm.in_game:
            payload = dict(data, id=nm.nickname, cid=nm.cid, mid=nm.match_id)
            self.mq_publish(f"{nm.topic_root}/b/{nm.cid}", json.dumps(payload))

    def send_attack(self, target, lines):
        nm = self.nm
        with nm.lock:
            if not (nm.in_game and nm.connected):
                return
            valid = [p for p in nm.alive if p != nm.nickname]
            if not valid:
                return
            dest = target if target in valid else random.choice(valid)
            dest_cid = nm.match_cids.get(dest)
            if not dest_cid:
                return
            mid = nm.match_id
            root = nm.topic_root
            cid = nm.cid
            nick = nm.nickname
            is_off = nm.members.get(dest_cid, {}).get("offline", False)
            if is_off:
                nm._pending_online_attacks.setdefault(dest_cid, []).append((mid, lines))
                return
        self.mq_publish(f"{root}/atk/{dest_cid}", json.dumps({
            "type": "ATTACK", "from": nick, "from_cid": cid,
            "lines": lines, "match_id": mid,
        }))

    def flush_pending_attacks_for(self, target_cid):
        nm = self.nm
        with nm.lock:
            queued = nm._pending_online_attacks.pop(target_cid, [])
            if not queued or not nm.in_game:
                return
            mid = nm.match_id
            root = nm.topic_root
            cid = nm.cid
            nick = nm.nickname
        for q_mid, lines in queued:
            if q_mid == mid:
                self.mq_publish(f"{root}/atk/{target_cid}", json.dumps({
                    "type": "ATTACK", "from": nick, "from_cid": cid,
                    "lines": lines, "match_id": mid,
                }))

    def report_dead(self):
        nm = self.nm
        with nm.lock:
            mid = nm.match_id
            root = nm.topic_root
            cid = nm.cid
            nick = nm.nickname
        self.mq_publish(f"{root}/ctrl", json.dumps({
            "type": "DEAD", "cid": cid, "id": nick, "match_id": mid,
        }))
        self.mark_dead(nick)

    def start_game(self, mid, seed, ids, mcids, kinds, rules, limits, cid, root):
        self.clear_board_subs()
        self.mq_publish(f"{root}/ctrl", json.dumps({
            "type": "START", "cid": cid, "match_id": mid,
            "seed": seed, "players": ids, "cids": mcids, "kinds": kinds,
            "rules": rules, "limits": limits,
        }))
        self.nm.emit("START", seed=seed, players=ids, kinds=kinds, rules=rules, limits=limits)

    def toggle_ready(self):
        nm = self.nm
        with nm.lock:
            if nm.is_host or nm.in_game:
                return nm.is_ready
            nm.is_ready = not nm.is_ready
            if nm.cid in nm.members:
                nm.members[nm.cid]["ready"] = nm.is_ready
            r = nm.is_ready
            root = nm.topic_root
            cid = nm.cid
        self.mq_publish(f"{root}/ctrl", json.dumps({"type": "READY", "cid": cid, "ready": r}))
        self.emit_players()
        return r

    def transfer_host(self, target_nick):
        """온라인 대기실에서 방장 권한을 다른 멤버에게 넘김. (성공 여부, 안내)"""
        nm = self.nm
        if not nm.is_host:
            return False, "방장만 권한을 넘길 수 있어요"
        with nm.lock:
            if nm.in_game:
                return False, "대전 중에는 방장을 넘길 수 없어요"
            target_cid = None
            for c, m in nm.members.items():
                if m.get("id") == target_nick:
                    target_cid = c
                    break
            if target_cid is None:
                return False, "선택한 플레이어를 찾을 수 없어요"
            if target_cid == nm.cid:
                return False, "이미 내가 방장이에요"
            if nm.members[target_cid].get("offline"):
                return False, "연결이 불안정한 플레이어에게는 넘길 수 없어요"
            old_cid = nm.cid
            nm.host_cid = target_cid
            nm.is_host = False
            nm.is_ready = False
            nm.members[old_cid]["ready"] = False
            nm.members[target_cid]["ready"] = True
            root = nm.topic_root
        self.mq_publish(f"{root}/ctrl", json.dumps({
            "type": "HOST_TRANSFER", "cid": old_cid,
            "to_cid": target_cid, "to": target_nick,
        }))
        nm.emit("HOST_CHANGED", host=target_nick, is_me=False, reason="manual")
        self.emit_players()
        return True, ""

    def elect_host(self, reason="auto"):
        """온라인 방장 자동 승계: 가장 먼저 들어온(order 최소) 생존 온라인 멤버에게 부여"""
        nm = self.nm
        with nm.lock:
            if not nm.members:
                return
            online_cids = [c for c, m in nm.members.items() if not m.get("offline")]
            pool = online_cids if online_cids else list(nm.members.keys())
            new_cid = min(pool, key=lambda c: (nm.members[c]["order"], c))
            nm.host_cid = new_cid
            nm.is_host = (nm.cid == new_cid)
            nm.members[new_cid]["ready"] = True
            if nm.is_host:
                nm.is_ready = True
                nm.host_spec = bool(nm.members[new_cid].get("spec"))
            new_nick = nm.members[new_cid]["id"]
            is_me = nm.is_host
            state = self.state_snapshot() if is_me else None
            rinfo = dict(nm.rules_info, type="RULES", cid=nm.cid) if (is_me and nm.rules_info) else None
            root = nm.topic_root
            cid = nm.cid
        nm.emit("HOST_CHANGED", host=new_nick, is_me=is_me, reason=reason)
        self.emit_players()
        if is_me:
            self.mq_publish(f"{root}/ctrl", json.dumps({"type": "STATE", "cid": cid, "state": state}))
            if rinfo:
                self.mq_publish(f"{root}/ctrl", json.dumps(rinfo))

    def mark_dead(self, pid):
        """온라인 P2P: 탈락 기록 (모든 피어가 동일하게 계산 → 방장 이탈 중에도 판 정상 종료)"""
        nm = self.nm
        with nm.lock:
            if not nm.in_game or pid not in nm.alive:
                return
            nm.alive.discard(pid)
            nm.dead_order.append(pid)
            left = len(nm.alive)
            finished = left <= 1
            winner = next(iter(nm.alive), None)
            ranking = ([winner] if winner else []) + list(reversed(nm.dead_order))
            need_elect = False
            if finished:
                nm.in_game = False
                nm.is_ready = nm.is_host
                nm.last_result = {"winner": winner, "ranking": ranking}
                nm._pending_online_attacks.clear()
                for c, m in nm.members.items():
                    m["ready"] = (c == nm.host_cid)
                need_elect = (nm.host_cid not in nm.members) and bool(nm.members)
        nm.emit("ELIMINATED", id=pid, left=left)
        if finished:
            self.clear_board_subs()
            nm.emit("RESULT", winner=winner, ranking=ranking)
            if need_elect:
                self.elect_host(reason="match_end")
            else:
                self.emit_players()

    def drop_member(self, target_cid, reason="leave"):
        """온라인 멤버 최종 퇴장(정상 퇴장 또는 12초 유예 만료)"""
        nm = self.nm
        with nm.lock:
            info = nm.members.pop(target_cid, None)
            nm.offline_deadlines.pop(target_cid, None)
            nm._pending_online_attacks.pop(target_cid, None)
            if info is None:
                return
            nick = info["id"]
            was_host = (target_cid == nm.host_cid)
            was_in_game = nm.in_game
            was_alive = nick in nm.alive
        if was_in_game and was_alive:
            self.mark_dead(nick)
        with nm.lock:
            still_in_game = nm.in_game
            need_elect = was_host and not still_in_game and (nm.host_cid not in nm.members) and bool(nm.members)
        if was_host and still_in_game:
            nm.emit("STATUS", text=f"방장({nick})이 나갔어요. 이번 판이 끝나면 방장이 자동 승계돼요.")
        if need_elect:
            self.elect_host(reason="auto")
        else:
            self.emit_players()

    def is_sync_responder(self):
        """재접속/관전 피어에게 상태 동기화(SYNC/JOIN)를 보내줄 대표 피어인가 (방장, 또는 방장 이탈 시 최선임)"""
        nm = self.nm
        with nm.lock:
            if nm.is_host:
                return True
            if nm.host_cid in nm.members and not nm.members[nm.host_cid].get("offline"):
                return False
            online_cids = [c for c, m in nm.members.items() if not m.get("offline")]
            if not online_cids:
                return False
            leader = min(online_cids, key=lambda c: (nm.members[c]["order"], c))
            return leader == nm.cid

    def _monitor_loop(self, sid):
        """온라인 백그라운드 감시: 본인 재접속 타임아웃, 타인 12초 유예 만료, 관전자 보드 플러시"""
        nm = self.nm
        while nm.connected and nm.online and sid == nm.session:
            time.sleep(0.15)
            now = time.time()
            timed_out_self = False
            expired_others = []
            flush_boards = []
            with nm.lock:
                if not (nm.connected and nm.online and sid == nm.session):
                    break
                if nm._reconnecting and now - nm._disconnect_ts >= RECONNECT_GRACE:
                    timed_out_self = True
                else:
                    for ocid, dl in list(nm.offline_deadlines.items()):
                        if now >= dl:
                            nm.offline_deadlines.pop(ocid, None)
                            expired_others.append(ocid)
                    if nm.in_game and nm.nickname not in nm.alive:
                        for nick in list(nm._rx_pending.keys()):
                            if now - nm._rx_sent_at.get(nick, 0.0) >= SPEC_INTERVAL:
                                data = nm._rx_pending.pop(nick)
                                nm._rx_sent_at[nick] = now
                                flush_boards.append((nick, data))
            if timed_out_self:
                nm.emit("STATUS", text="재접속 유예 시간(12초)이 초과되어 연결이 종료되었어요.")
                nm.leave()
                nm.emit("DISCONNECTED", reason="lost")
                return
            for ocid in expired_others:
                self.drop_member(ocid, reason="timeout")
            for nick, data in flush_boards:
                nm.emit("BOARD", id=nick, **data)

    # ---------------- 콜백 / 방 생성·입장 / 퇴장 ----------------
    def _attach_callbacks(self, c, sid, is_initial_host):
        nm = self.nm

        def on_connect(cl, u, f, rc):
            if sid != nm.session or not nm.connected:
                return
            if rc != 0:
                nm.emit("STATUS", text=f"온라인 서버 연결 실패 (코드 {rc}). 잠시 후 다시 시도해 주세요.")
                nm.leave()
                nm.emit("DISCONNECTED", reason="connect")
                return
            with nm.lock:
                root = nm.topic_root
                cid = nm.cid
                nick = nm.nickname
                want_spec = nm.want_spec
                was_reconn = nm._reconnecting
                joined = nm._online_joined
                subs = list(nm._sub_boards)
                if is_initial_host and not joined:
                    nm._online_joined = True
                    joined = True
                if was_reconn:
                    nm._reconnecting = False
            cl.subscribe(f"{root}/ctrl")
            cl.subscribe(f"{root}/atk/{cid}")
            cl.subscribe(f"{root}/bg/{cid}")
            for tcid in subs:
                cl.subscribe(f"{root}/b/{tcid}")
            if was_reconn:
                nm.emit("RECONNECTED", id=nick)
                self.mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "RECONNECTED", "cid": cid, "id": nick,
                }))
            elif not is_initial_host and not joined:
                self.mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "JOIN", "cid": cid, "id": nick, "ver": VERSION, "spec": want_spec, "pw": nm.join_pw_hash,
                }))

        def on_disconnect(cl, u, rc):
            if sid != nm.session or not nm.connected:
                return
            if rc != 0:
                with nm.lock:
                    if not nm._reconnecting:
                        nm._reconnecting = True
                        nm._disconnect_ts = time.time()
                        notify = nm._online_joined
                    else:
                        notify = False
                if notify:
                    nm.emit("RECONNECTING", grace=int(RECONNECT_GRACE))

        def on_message(cl, u, m):
            if sid != nm.session or not nm.connected:
                return
            try:
                self.handle_msg(sid, m.topic, m.payload)
            except Exception as e:
                print(f"[경고] 온라인 메시지 처리 오류: {e}")

        c.on_connect = on_connect
        c.on_disconnect = on_disconnect
        c.on_message = on_message

    def start_host(self, room_name, password=""):
        """온라인 방 만들기 (중계 없는 MQTT P2P). 방 코드는 nm.code"""
        nm = self.nm
        nm.leave()
        code = self.new_code()
        cid = "".join(random.choice("abcdef0123456789") for _ in range(12))
        root = f"{MQTT_ROOT}/{code}"
        will_payload = json.dumps({"type": "OFFLINE", "cid": cid, "id": nm.nickname})
        c, err = self.mq_make(f"{root}/ctrl", will_payload)
        if c is None:
            return False, err
        with nm.lock:
            nm.session += 1
            sid = nm.session
            nm.reset()
            nm.room_pw_hash = _hash_pw(password)
            nm.is_host = True
            nm.connected = True
            nm.is_ready = True
            nm.online = True
            nm.room_name = room_name
            nm.code = code
            nm.cid = cid
            nm.topic_root = root
            nm.host_cid = cid
            nm.next_order = 1
            nm.members = {
                cid: {"cid": cid, "id": nm.nickname, "order": 0,
                      "ready": True, "spec": False, "offline": False, "kind": "t"}
            }
            nm.mq = c
        self._attach_callbacks(c, sid, is_initial_host=True)
        try:
            c.connect_async(MQTT_BROKER, MQTT_PORT, MQTT_KEEPALIVE)
            c.loop_start()
        except Exception as e:
            nm.leave()
            return False, f"온라인 서버 연결 실패: {e}"
        threading.Thread(target=self._monitor_loop, args=(sid,), daemon=True).start()
        self.emit_players()
        return True, ""

    def connect(self, code, spectator=False, password=""):
        """온라인 방 접속 (중계 없는 MQTT P2P)"""
        nm = self.nm
        nm.leave()
        code = "".join(ch for ch in code.upper() if ch.strip())
        if not code:
            nm.emit("STATUS", text="방 코드를 입력해 주세요.")
            return
        cid = "".join(random.choice("abcdef0123456789") for _ in range(12))
        root = f"{MQTT_ROOT}/{code}"
        will_payload = json.dumps({"type": "OFFLINE", "cid": cid, "id": nm.nickname})
        c, err = self.mq_make(f"{root}/ctrl", will_payload)
        if c is None:
            nm.emit("STATUS", text=err)
            nm.emit("DISCONNECTED", reason="connect")
            return
        with nm.lock:
            nm.session += 1
            sid = nm.session
            nm.reset()
            nm.want_spec = bool(spectator)
            nm.join_pw_hash = _hash_pw(password)
            nm.online = True
            nm.connected = True
            nm.is_host = False
            nm.is_ready = False
            nm.code = code
            nm.cid = cid
            nm.topic_root = root
            nm.mq = c
        self._attach_callbacks(c, sid, is_initial_host=False)

        def watchdog():
            for i in range(24):                       # 최대 약 12초 기다림
                time.sleep(0.5)
                if sid != nm.session or nm._online_joined or not nm.connected:
                    return
                if i % 6 == 5 and nm.connected:
                    self.mq_publish(f"{root}/ctrl", json.dumps({
                        "type": "JOIN", "cid": cid, "id": nm.nickname,
                        "ver": VERSION, "spec": nm.want_spec, "pw": nm.join_pw_hash,
                    }))
            if sid == nm.session and not nm._online_joined and nm.connected:
                nm.emit("STATUS", text=f"방 {code} 을(를) 찾지 못했어요. 코드를 확인하거나 방장이 방을 만들었는지 확인해 주세요.")
                nm.leave()
                nm.emit("DISCONNECTED", reason="connect")

        try:
            c.connect_async(MQTT_BROKER, MQTT_PORT, MQTT_KEEPALIVE)
            c.loop_start()
        except Exception as e:
            nm.emit("STATUS", text=f"온라인 서버 연결 실패: {e}")
            nm.leave()
            nm.emit("DISCONNECTED", reason="connect")
            return
        threading.Thread(target=watchdog, daemon=True).start()
        threading.Thread(target=self._monitor_loop, args=(sid,), daemon=True).start()

    def leave(self):
        nm = self.nm
        mq = nm.mq
        nm.mq = None
        if mq is None:
            return
        try:
            # 온라인 방은 방장이 나가도 ROOM_CLOSED 를 보내지 않고 LEAVE 를 발행 → 자동 승계
            mq.publish(f"{nm.topic_root}/ctrl", json.dumps({
                "type": "LEAVE", "cid": nm.cid, "id": nm.nickname,
            }))
            time.sleep(0.15)
            mq.disconnect()
            if getattr(mq, "_thread", None) is threading.current_thread():
                threading.Thread(target=mq.loop_stop, daemon=True).start()
            else:
                mq.loop_stop()
        except Exception:
            pass

    # ---------------- 메시지 디스패치 (/b, /atk, /ctrl) ----------------
    def handle_msg(self, sid, topic, payload):
        nm = self.nm
        if not (nm.connected and nm.online and sid == nm.session):
            return
        try:
            msg = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        root = nm.topic_root
        if topic.startswith(f"{root}/b/"):
            self._on_board_msg(msg)
        elif topic == f"{root}/atk/{nm.cid}":
            self._on_attack_msg(msg)
        elif topic == f"{root}/bg/{nm.cid}":
            self._on_bg_msg(msg)
        elif topic == f"{root}/ctrl":
            self._on_ctrl_msg(root, msg)

    def _on_board_msg(self, msg):
        """1) 직접 보드 수신 (/b/{sender_cid})"""
        nm = self.nm
        sender_cid = str(msg.get("cid", ""))[:32]
        if sender_cid == nm.cid:
            return
        nick = str(msg.get("id", ""))[:20]
        data = {k: msg[k] for k in nm.BOARD_KEYS if k in msg}
        if not nick or "b" not in data:
            return
        now = time.time()
        with nm.lock:
            if not nm.in_game:
                return
            nm.last_board[nick] = data
            if nm.nickname not in nm.alive:   # 관전자/탈락자 수신 측 쓰로틀링
                if now - nm._rx_sent_at.get(nick, 0.0) < SPEC_INTERVAL:
                    nm._rx_pending[nick] = data
                    return
                nm._rx_sent_at[nick] = now
                nm._rx_pending.pop(nick, None)
        nm.emit("BOARD", id=nick, **data)

    def _on_attack_msg(self, msg):
        """2) 직접 공격 수신 (/atk/{my_cid})"""
        nm = self.nm
        if msg.get("type") != "ATTACK":
            return
        if str(msg.get("from_cid", "")) == nm.cid:
            return
        try:
            lines = int(msg.get("lines", 0))
            mid = int(msg.get("match_id", 0))
        except (TypeError, ValueError):
            return
        if lines <= 0:
            return
        with nm.lock:
            if not nm.in_game or mid != nm.match_id or nm.nickname not in nm.alive:
                return
        nm.emit("ATTACK", **{"from": str(msg.get("from", ""))[:20], "lines": lines})

    def _on_bg_msg(self, msg):
        """상대 배경 썸네일 직접 수신 (/bg/{my_cid})"""
        nm = self.nm
        if msg.get("type") != "BG":
            return
        scid = str(msg.get("cid", ""))[:32]
        if not scid or scid == nm.cid:
            return
        try:
            mid = int(msg.get("match_id", 0))
        except (TypeError, ValueError):
            return
        b64 = _validate_bg_b64(msg.get("img", ""))
        if not b64:
            return
        with nm.lock:
            if not nm.in_game or mid != nm.match_id:
                return
            m = nm.members.get(scid)
            nick = m["id"] if m is not None else str(msg.get("id", ""))[:20]
        if nick:
            nm.emit("BG", id=nick, match_id=mid, img=b64)

    def _ctrl_bg_req(self, root, scid, msg):
        """상대가 내 배경을 요청할 때(/ctrl BG_REQ) 옵트인·레이트리밋 검증 후 /bg/{scid}로 응답"""
        nm = self.nm
        if not scid or scid == nm.cid:
            return
        if str(msg.get("target_cid", ""))[:32] != nm.cid:
            return
        try:
            mid = int(msg.get("match_id", 0))
        except (TypeError, ValueError):
            return
        with nm.lock:
            if not nm.in_game or mid != nm.match_id or not nm.my_bg_b64:
                return
            if not nm._allow_bg_reply():
                return
            b64 = nm.my_bg_b64
            my_cid = nm.cid
            my_nick = nm.nickname
        self.mq_publish(f"{root}/bg/{scid}", json.dumps({
            "type": "BG", "cid": my_cid, "id": my_nick, "match_id": mid, "img": b64,
        }))

    def request_bg(self, target_nick):
        nm = self.nm
        target = str(target_nick or "")[:20]
        if not target:
            return
        with nm.lock:
            if not nm.connected or not nm.in_game or target == nm.nickname:
                return
            tcid = nm.match_cids.get(target, "")
            if not tcid:
                for cid, m in nm.members.items():
                    if m.get("id") == target:
                        tcid = cid
                        break
            if not tcid or tcid == nm.cid:
                return
            root = nm.topic_root
            my_cid = nm.cid
            mid = nm.match_id
        self.mq_publish(f"{root}/ctrl", json.dumps({
            "type": "BG_REQ", "cid": my_cid, "target_cid": tcid, "match_id": mid,
        }))

    def _on_ctrl_msg(self, root, msg):
        """3) 방 공통 제어 채널 (/ctrl)"""
        kind = msg.get("type")
        scid = str(msg.get("cid", ""))[:32]

        # 입장 전에도 받아야 하는 메시지
        if kind == "JOIN":
            self._ctrl_join(root, scid, msg)
            return
        if kind == "JOIN_FAIL":
            self._ctrl_join_fail(msg)
            return
        if kind == "JOIN_OK":
            self._ctrl_join_ok(scid, msg)
            return
        if not self.nm._online_joined:
            return

        if kind == "STATE":
            self._ctrl_state(scid, msg)
        elif kind == "SYNC":
            self._ctrl_sync(scid, msg)
        elif kind == "READY":
            self._ctrl_ready(scid, msg)
        elif kind == "KIND":
            self._ctrl_kind(scid, msg)
        elif kind == "CHAT":
            self._ctrl_chat(scid, msg)
        elif kind == "BG_REQ":
            self._ctrl_bg_req(root, scid, msg)
        elif kind == "ROLE_REQ":
            self._ctrl_role_req(root, scid, msg)
        elif kind == "ROLE_FAIL":
            self._ctrl_role_fail(msg)
        elif kind == "RULES":
            self._ctrl_rules(scid, msg)
        elif kind == "START":
            self._ctrl_start(scid, msg)
        elif kind == "DEAD":
            self._ctrl_dead(scid, msg)
        elif kind == "HOST_TRANSFER":
            self._ctrl_host_transfer(scid, msg)
        elif kind == "OFFLINE":
            self._ctrl_offline(root, scid)
        elif kind == "RECONNECTED":
            self._ctrl_reconnected(root, scid)
        elif kind == "LEAVE":
            self._ctrl_leave(scid)

    # ---------------- /ctrl 개별 핸들러 ----------------
    def _ctrl_join(self, root, scid, msg):
        nm = self.nm
        if not self.is_sync_responder() or not scid or scid == nm.cid:
            return
        nick = str(msg.get("id", "")).strip()[:20]
        spec = bool(msg.get("spec"))
        with nm.lock:
            existing_m = nm.members.get(scid)
            if existing_m is not None and existing_m["id"] == nick:
                bad, code = "", ""                # 재전송된 JOIN
            else:
                existing_nicks = {m["id"] for m in nm.members.values()}
                bad, code = nm._check_join(nick, msg.get("ver"), spec, existing_nicks, msg.get("pw", ""))
                if not bad:
                    nm.members[scid] = {
                        "cid": scid, "id": nick, "order": nm.next_order,
                        "ready": False, "spec": spec, "offline": False, "kind": "t",
                    }
                    nm.next_order += 1
            state = self.state_snapshot() if not bad else None
        if bad:
            self.mq_publish(f"{root}/ctrl", json.dumps({
                "type": "JOIN_FAIL", "cid": nm.cid, "target_cid": scid,
                "reason": bad, "code": code,
            }))
            return
        self.mq_publish(f"{root}/ctrl", json.dumps({
            "type": "JOIN_OK", "cid": nm.cid, "target_cid": scid, "state": state,
        }))
        self.emit_players()

    def _ctrl_join_fail(self, msg):
        nm = self.nm
        if str(msg.get("target_cid", "")) == nm.cid and not nm._online_joined:
            nm.emit("JOIN_FAIL", reason=msg.get("reason", ""), code=msg.get("code", ""))

    def _ctrl_join_ok(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        tcid = str(msg.get("target_cid", ""))
        st = msg.get("state")
        is_me_joining = (tcid == nm.cid and not nm._online_joined)
        if not is_me_joining and not nm._online_joined:
            return
        spec_start = None
        if not isinstance(st, dict):
            return
        with nm.lock:
            host_chg, rules_chg = self.apply_state(st)
            if is_me_joining:
                nm._online_joined = True
                if st.get("in_game"):
                    try:
                        mid_val = int(st.get("match_id", 0))
                    except (TypeError, ValueError):
                        mid_val = 0
                    mids = st.get("match_ids")
                    dids = st.get("dead")
                    nm.in_game = True
                    nm.match_id = mid_val
                    nm.match_ids = list(mids) if isinstance(mids, list) else []
                    nm.dead_order = list(dids) if isinstance(dids, list) else []
                    nm.alive = set(nm.match_ids) - set(nm.dead_order)
                    kinds = _norm_kinds_map(st.get("match_kinds"), nm.match_ids)
                    nm.match_kinds = dict(kinds)
                    spec_start = (list(nm.match_ids), list(nm.dead_order), dict(kinds))
        if is_me_joining:
            nm.emit("CONNECTED", ip=nm.code)
        if rules_chg:
            nm.emit("RULES", rules=rules_chg.get("rules"), limits=rules_chg.get("limits"))
        if host_chg:
            nm.emit("HOST_CHANGED", host=host_chg[0], is_me=host_chg[1], reason="sync")
        self.emit_players()
        if spec_start is not None:
            nm.emit("SPEC_START", players=spec_start[0], dead=spec_start[1], kinds=spec_start[2])

    def _ctrl_state(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        st = msg.get("state")
        with nm.lock:
            if nm.host_cid and nm.host_cid in nm.members and scid != nm.host_cid:
                # 방장 자동 승계 직후 옛 방장 LEAVE 보다 새 방장 STATE 가 먼저 도착한 경우만 허용
                allow_elected = False
                if isinstance(st, dict) and str(st.get("host_cid", "")) == scid and scid in nm.members:
                    mems = st.get("members")
                    st_cids = {str(m.get("cid", "")) for m in mems if isinstance(m, dict)} if isinstance(mems, list) else set()
                    if nm.host_cid not in st_cids:
                        others = [c for c, m in nm.members.items()
                                  if c != nm.host_cid and not m.get("offline")]
                        if others and min(others, key=lambda c: (nm.members[c]["order"], c)) == scid:
                            allow_elected = True
                if not allow_elected:
                    return
            host_chg, rules_chg = self.apply_state(st)
        if rules_chg:
            nm.emit("RULES", rules=rules_chg.get("rules"), limits=rules_chg.get("limits"))
        if host_chg:
            nm.emit("HOST_CHANGED", host=host_chg[0], is_me=host_chg[1], reason="sync")
        self.emit_players()

    def _ctrl_sync(self, scid, msg):
        nm = self.nm
        if str(msg.get("target_cid", "")) != nm.cid or scid == nm.cid:
            return
        st = msg.get("state")
        dead_diff = []
        sync_result = None
        with nm.lock:
            host_chg, rules_chg = self.apply_state(st)
            if isinstance(st, dict):
                if nm.in_game and st.get("in_game") and st.get("match_id") == nm.match_id:
                    dids = st.get("dead", [])
                    if isinstance(dids, list):
                        for dnick in dids:
                            if dnick in nm.alive:
                                dead_diff.append(dnick)
                elif nm.in_game and not st.get("in_game") and isinstance(st.get("last_result"), dict):
                    sync_result = st["last_result"]
                    nm.in_game = False
                    nm.is_ready = nm.is_host
        for dnick in dead_diff:
            self.mark_dead(dnick)
        if sync_result is not None:
            self.clear_board_subs()
            nm.emit("RESULT", **sync_result)
        if rules_chg:
            nm.emit("RULES", rules=rules_chg.get("rules"), limits=rules_chg.get("limits"))
        if host_chg:
            nm.emit("HOST_CHANGED", host=host_chg[0], is_me=host_chg[1], reason="sync")
        self.emit_players()

    def _ctrl_ready(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        with nm.lock:
            if scid in nm.members:
                nm.members[scid]["ready"] = bool(msg.get("ready"))
        self.emit_players()

    def _ctrl_role_req(self, root, scid, msg):
        nm = self.nm
        if not nm.is_host or scid not in nm.members:
            return
        want_spec = bool(msg.get("spec"))
        with nm.lock:
            if nm.in_game:
                bad = "대전 중에는 바꿀 수 없어요"
            elif not want_spec and nm._player_count() >= MAX_PLAYERS:
                bad = "참가자 자리가 가득 찼어요"
            else:
                bad = ""
                nm.members[scid]["spec"] = want_spec
                nm.members[scid]["ready"] = False
            state = self.state_snapshot() if not bad else None
        if bad:
            self.mq_publish(f"{root}/ctrl", json.dumps({
                "type": "ROLE_FAIL", "cid": nm.cid, "target_cid": scid, "reason": bad,
            }))
            return
        self.mq_publish(f"{root}/ctrl", json.dumps({
            "type": "STATE", "cid": nm.cid, "state": state,
        }))
        self.emit_players()

    def _ctrl_role_fail(self, msg):
        nm = self.nm
        if str(msg.get("target_cid", "")) == nm.cid:
            nm.emit("ROLE_FAIL", reason=msg.get("reason", ""))

    def _ctrl_rules(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        rinfo = {"rules": msg.get("rules"), "limits": msg.get("limits")}
        with nm.lock:
            if nm.host_cid and nm.host_cid in nm.members and scid != nm.host_cid:
                return
            nm.rules_info = rinfo
        nm.emit("RULES", rules=rinfo["rules"], limits=rinfo["limits"])

    def _ctrl_chat(self, scid, msg):
        nm = self.nm
        if not scid or scid == nm.cid:
            return
        txt = str(msg.get("text", "")).strip()[:120]
        if not txt:
            return
        with nm.lock:
            m = nm.members.get(scid)
            if m is None:
                return
            nick = m["id"]
        nm.emit("CHAT", id=nick, text=txt, emote=bool(msg.get("emote")))

    def _ctrl_kind(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        gkind = msg.get("kind")
        if gkind not in VALID_KINDS:
            return
        changed = False
        with nm.lock:
            if not nm.in_game and scid in nm.members:
                nm.members[scid]["kind"] = gkind
                if scid != nm.host_cid:
                    nm.members[scid]["ready"] = False
                changed = True
        if changed:
            self.emit_players()

    def _ctrl_start(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        ids = msg.get("players", [])
        if not isinstance(ids, list):
            return
        mcids = msg.get("cids", {})
        kinds = _norm_kinds_map(msg.get("kinds"), ids)
        with nm.lock:
            if nm.host_cid and nm.host_cid in nm.members and scid != nm.host_cid:
                return
            try:
                nm.match_id = int(msg.get("match_id", nm.match_id + 1))
            except (TypeError, ValueError):
                return
            nm.match_ids = list(ids)
            nm.match_cids = {str(k)[:20]: str(v)[:32] for k, v in mcids.items()} if isinstance(mcids, dict) else {}
            nm.match_kinds = dict(kinds)
            nm.alive = set(ids)
            nm.dead_order = []
            nm.last_result = None
            nm.in_game = True
            nm.last_board.clear()
            nm._pending_online_attacks.clear()
            nm._rx_sent_at.clear()
            nm._rx_pending.clear()
        self.clear_board_subs()
        nm.emit("START", seed=msg.get("seed", 0), players=ids, kinds=kinds,
                rules=msg.get("rules"), limits=msg.get("limits"))

    def _ctrl_dead(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        try:
            mid = int(msg.get("match_id", 0))
        except (TypeError, ValueError):
            return
        with nm.lock:
            if mid != nm.match_id:
                return
            nick = nm.members.get(scid, {}).get("id") or str(msg.get("id", ""))[:20]
        if nick:
            self.mark_dead(nick)

    def _ctrl_host_transfer(self, scid, msg):
        nm = self.nm
        if scid == nm.cid:
            return
        to_cid = str(msg.get("to_cid", ""))[:32]
        with nm.lock:
            if scid != nm.host_cid or nm.in_game or to_cid not in nm.members:
                return
            if scid in nm.members:
                nm.members[scid]["ready"] = False
            nm.host_cid = to_cid
            nm.is_host = (nm.cid == to_cid)
            nm.members[to_cid]["ready"] = True
            if nm.is_host:
                nm.is_ready = True
                nm.host_spec = bool(nm.members[to_cid].get("spec"))
            to_nick = nm.members[to_cid]["id"]
            is_me = nm.is_host
        nm.emit("HOST_CHANGED", host=to_nick, is_me=is_me, reason="manual")
        self.emit_players()

    def _ctrl_offline(self, root, scid):
        nm = self.nm
        if not scid:
            return
        if scid == nm.cid:
            with nm.lock:
                alive_self = nm._online_joined and not nm._reconnecting
                my_cid = nm.cid
                my_nick = nm.nickname
            if alive_self:
                self.mq_publish(f"{root}/ctrl", json.dumps({
                    "type": "RECONNECTED", "cid": my_cid, "id": my_nick,
                }))
            return
        with nm.lock:
            m = nm.members.get(scid)
            if m is None or m.get("offline"):
                return
            m["offline"] = True
            nm.offline_deadlines[scid] = time.time() + RECONNECT_GRACE
            nick = m["id"]
        nm.emit("PLAYER_OFFLINE", id=nick, grace=int(RECONNECT_GRACE))
        self.emit_players()

    def _ctrl_reconnected(self, root, scid):
        nm = self.nm
        if not scid or scid == nm.cid:
            return
        with nm.lock:
            m = nm.members.get(scid)
            if m is None:
                return
            m["offline"] = False
            nm.offline_deadlines.pop(scid, None)
            nick = m["id"]
        self.flush_pending_attacks_for(scid)
        nm.emit("PLAYER_RECONNECTED", id=nick)
        self.emit_players()
        if self.is_sync_responder():
            with nm.lock:
                state = self.state_snapshot()
                my_cid = nm.cid
            self.mq_publish(f"{root}/ctrl", json.dumps({
                "type": "SYNC", "cid": my_cid, "target_cid": scid, "state": state,
            }))

    def _ctrl_leave(self, scid):
        if not scid or scid == self.nm.cid:
            return
        self.drop_member(scid, reason="leave")


# ==========================================================
# 3) 통합 통신 관리자 (공통 상태 + 로컬/온라인 공개 API 파사드)
# ==========================================================
class NetworkManager:
    BOARD_KEYS = ("b", "pi", "r", "x", "y", "sc", "ln", "inc", "k")

    def __init__(self):
        self.events = queue.Queue()
        self.lock = threading.RLock()
        self._send_locks_guard = threading.Lock()
        self._send_locks = weakref.WeakKeyDictionary()
        self.nickname = f"Player_{random.randint(100, 999)}"
        self.my_bg_b64 = ""          # 공유용 보드 배경 JPEG Base64 (reset()에서 보존)
        self._bg_rl_ts = []          # BG 응답 레이트 리밋 (1초 최대 2회)
        self.session = 0
        self._ip_cache = ("127.0.0.1", 0.0)
        self.local = LocalNet(self)
        self.online_net = OnlineNet(self)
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
        self.host_kind = "t"         # 로컬 방장 본인의 게임 종류 ("t" / "p")
        self.match_kinds = {}        # 이번 대전 {닉네임: "t" | "p"}
        self.room_pw_hash = ""       # 방 비밀번호 해시 (빈 문자열 = 공개 방)
        self.join_pw_hash = ""       # 입장 시 입력한 비밀번호 해시
        self._last_chat_ts = 0.0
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

    # ---------------- 공통 유틸 ----------------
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

    @staticmethod
    def new_code():
        return OnlineNet.new_code()

    # ---------------- 공통 상태 질의 ----------------
    def _player_count(self):
        """참가자 수 (방장 포함, 관전자 제외). lock 안에서 호출"""
        if self.online:
            return sum(1 for m in self.members.values() if not m.get("spec"))
        n = 0 if self.host_spec else 1
        return n + sum(1 for i in self.clients.values() if not i.get("spec"))

    def _check_join(self, nick, ver, spec, existing_nicks, pw_hash=""):
        """입장 검사 (lock 안에서 호출). (실패 이유, 코드) - 통과하면 ("", "")"""
        if not _ver_ok(ver):
            return f"버전이 달라요 (방장 v{VERSION}). 같은 버전(MAJOR.MINOR)으로 맞춰 주세요", "VERSION"
        if self.room_pw_hash and str(pw_hash or "") != self.room_pw_hash:
            return "방 비밀번호가 틀렸어요", "PASSWORD"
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

    # ---------------- 통합 공개 API (로컬 / 온라인 분기) ----------------
    def start_host(self, room_name, password=""):
        return self.local.start_host(room_name, password=password)

    def connect(self, ip, spectator=False, password=""):
        return self.local.connect(ip, spectator=spectator, password=password)

    def start_online_host(self, room_name, password=""):
        return self.online_net.start_host(room_name, password=password)

    def connect_online(self, code, spectator=False, password=""):
        return self.online_net.connect(code, spectator=spectator, password=password)

    def send_chat(self, text, emote=False):
        """대기실/관전 채팅 및 빠른 이모티콘 전송 (0.35초 쿨다운)"""
        txt = str(text or "").strip()[:120]
        if not txt or not self.connected:
            return False
        now = time.time()
        with self.lock:
            if now - self._last_chat_ts < 0.35:
                return False
            self._last_chat_ts = now
            online = self.online
            is_host = self.is_host
            root = self.topic_root
            cid = self.cid
            nick = self.nickname
        em = bool(emote)
        if online:
            self.online_net.mq_publish(f"{root}/ctrl", json.dumps({
                "type": "CHAT", "cid": cid, "id": nick, "text": txt, "emote": em,
            }))
            self.emit("CHAT", id=nick, text=txt, emote=em)
        elif is_host:
            self.local.broadcast({"type": "CHAT", "id": nick, "text": txt, "emote": em})
            self.emit("CHAT", id=nick, text=txt, emote=em)
        else:
            self.local.send_client({"type": "CHAT", "text": txt, "emote": em})
        return True

    def search_rooms(self, seconds=1.5):
        return self.local.search_rooms(seconds=seconds)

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
            self.online_net.mq_publish(f"{root}/ctrl", json.dumps(info))
        else:
            self.local.broadcast(info)

    def start_game(self, rules=None, limits=None):
        """방장: 모두 준비됐으면 같은 시드로 게임 시작 신호. (성공 여부, 안내 문구)"""
        if not self.is_host:
            return False, "방장만 시작할 수 있어요"
        with self.lock:
            if self.online:
                ordered = sorted(self.members.values(), key=lambda m: (m["order"], m["cid"]))
                ids = [m["id"] for m in ordered if not m.get("spec")]
                mcids = {m["id"]: m["cid"] for m in ordered if not m.get("spec")}
                kinds = {m["id"]: _norm_kind(m.get("kind")) for m in ordered if not m.get("spec")}
            else:
                ids = [] if self.host_spec else [self.nickname]
                ids += [n for n, i in self.clients.items() if not i.get("spec")]
                mcids = {}
                kinds = {}
                if not self.host_spec:
                    kinds[self.nickname] = _norm_kind(self.host_kind)
                for n, i in self.clients.items():
                    if not i.get("spec"):
                        kinds[n] = _norm_kind(i.get("kind"))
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
            self.match_kinds = dict(kinds)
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
            self.online_net.start_game(mid, seed, ids, mcids, kinds, rules, limits, cid, root)
        else:
            self.local.start_game(sid, mid, seed, ids, kinds, rules, limits)
        return True, ""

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
                state = self.online_net.state_snapshot()
                root = self.topic_root
                cid = self.cid
            else:
                self.host_spec = bool(spec)
                state = None
        if self.online:
            self.online_net.mq_publish(f"{root}/ctrl", json.dumps({"type": "STATE", "cid": cid, "state": state}))
            self.online_net.emit_players()
        else:
            self.local.update_players()
        return True, ""

    def set_my_kind(self, gkind):
        """대기실에서 내 게임 종류("t" 테트리스 / "p" 뿌요) 변경. (성공 여부, 안내)"""
        if gkind not in VALID_KINDS:
            return False, "지원하지 않는 게임 종류예요"
        with self.lock:
            if not self.connected:
                return False, "방에 연결되어 있지 않아요"
            if self.in_game:
                return False, "대전 중에는 게임 종류를 바꿀 수 없어요"
            if self.online:
                if self.cid in self.members:
                    self.members[self.cid]["kind"] = gkind
                    if not self.is_host:
                        self.members[self.cid]["ready"] = False
                        self.is_ready = False
                state = self.online_net.state_snapshot() if self.is_host else None
                root = self.topic_root
                cid = self.cid
                is_host = self.is_host
                online = True
            else:
                if self.is_host:
                    self.host_kind = gkind
                else:
                    self.is_ready = False
                state = None
                root = ""
                cid = ""
                is_host = self.is_host
                online = False
        if online:
            if is_host:
                self.online_net.mq_publish(f"{root}/ctrl", json.dumps({"type": "STATE", "cid": cid, "state": state}))
            else:
                self.online_net.mq_publish(f"{root}/ctrl", json.dumps({"type": "KIND", "cid": cid, "kind": gkind}))
            self.online_net.emit_players()
        else:
            if is_host:
                self.local.update_players()
            else:
                self.local.send_client({"type": "KIND", "kind": gkind})
        return True, ""

    def toggle_role(self):
        """참가자 <-> 관전자 전환 요청"""
        if self.is_host:
            return self.set_host_spec(not self.host_spec)
        if self.online:
            if self.in_game:
                return False, "대전 중에는 바꿀 수 없어요"
            self.online_net.mq_publish(f"{self.topic_root}/ctrl", json.dumps({
                "type": "ROLE_REQ", "cid": self.cid, "spec": not self.my_spec(),
            }))
            return True, ""
        self.local.send_client({"type": "ROLE", "spec": not self.my_spec()})
        return True, ""

    def toggle_ready(self):
        if self.online:
            return self.online_net.toggle_ready()
        return self.local.toggle_ready()

    def transfer_host(self, target_nick):
        """온라인 대기실에서 방장 권한을 다른 멤버에게 넘김. (성공 여부, 안내)"""
        if not self.online:
            return False, "로컬(같은 와이파이) 방에서는 방장을 넘길 수 없어요"
        return self.online_net.transfer_host(target_nick)

    def set_watch(self, targets):
        """내가 볼 사람(들) 지정 (로컬/온라인 공통)"""
        new = self._clean_targets(targets)
        if self.online:
            self.online_net.set_watch(new)
            return
        self.local.set_watch(new)

    def _allow_bg_reply(self):
        """BG 응답 레이트 리밋 (lock 안에서 호출): 최근 1초 최대 2회."""
        now = time.time()
        self._bg_rl_ts = [t for t in self._bg_rl_ts if now - t < 1.0]
        if len(self._bg_rl_ts) >= 2:
            return False
        self._bg_rl_ts.append(now)
        return True

    def set_share_bg(self, b64):
        """공유할 보드 배경 썸네일 Base64 설정 (빈 문자열이면 공유 해제)."""
        val = _validate_bg_b64(b64) if b64 else ""
        with self.lock:
            self.my_bg_b64 = val

    def request_bg(self, target_nick):
        """관전 중인 단일 상대의 배경 썸네일 온디맨드 요청."""
        if not self.connected or not self.in_game:
            return
        if self.online:
            self.online_net.request_bg(target_nick)
            return
        self.local.request_bg(target_nick)

    def send_board(self, snap):
        data = dict(zip(self.BOARD_KEYS, snap))
        if self.online:
            self.online_net.send_board(data)
            return
        self.local.send_board(data)

    def send_attack(self, target, lines):
        if lines <= 0:
            return
        if self.online:
            self.online_net.send_attack(target, int(lines))
            return
        self.local.send_attack(target, lines)

    def report_dead(self):
        if self.online:
            self.online_net.report_dead()
            return
        self.local.report_dead()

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
            self.online_net.leave()
            conns = []
        elif was_host:
            for conn in conns:
                self.local.send(conn, {"type": "ROOM_CLOSED"})
        elif sock is not None:
            self.local.send(sock, {"type": "LEAVE"})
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

    # ---------------- 하위 호환 위임 메서드 (기존 내부/공개 호출 유지) ----------------
    def broadcast(self, data):
        return self.local.broadcast(data)

    def set_role(self, pid, spec):
        return self.local.set_role(pid, spec)

    def route_attack(self, sender, target, lines):
        return self.local.route_attack(sender, target, lines)

    def mark_dead(self, pid):
        return self.local.mark_dead(pid)

    def route_board(self, sender, msg):
        return self.local.route_board(sender, msg)

    def set_client_watch(self, pid, targets):
        return self.local.set_client_watch(pid, targets)

    def send_client(self, data):
        return self.local.send_client(data)

    def _get_send_lock(self, conn):
        return self.local.get_send_lock(conn)

    def _send(self, conn, data):
        return self.local.send(conn, data)

    def _update_players(self):
        return self.local.update_players()

    def _is_sync_responder(self):
        return self.online_net.is_sync_responder()

    def _mq_publish(self, topic, payload):
        return self.online_net.mq_publish(topic, payload)

    def _online_state_snapshot(self):
        return self.online_net.state_snapshot()

    def _apply_online_state(self, st):
        return self.online_net.apply_state(st)

    def _online_leave(self):
        return self.online_net.leave()

    def _handle_online_msg(self, sid, topic, payload):
        return self.online_net.handle_msg(sid, topic, payload)
