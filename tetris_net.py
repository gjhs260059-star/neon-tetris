# -*- coding: utf-8 -*-
"""
NEON TETRIS 통신 모듈 v5.3  (tetris.py 와 같은 폴더에 두세요)
- 로컬 대전: UDP 9998(방 탐색) / TCP 9999(접속)
- 온라인 대전: 공개 MQTT 브로커 중계 + 방 코드, 이제 TLS(8883)로 암호화
- 브로커 주소/포트는 아래 [설정] 에서만 바꾸면 돼요.
"""
import sys
import json
import time
import queue
import socket
import random
import threading
import subprocess
import importlib

# ----- [설정] ---------------------------------------------------------
MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT = 8883               # 8883 = TLS 암호화 (1883 은 암호화 없음)
MQTT_TLS = True
MQTT_ROOT = "neontetris_online_v1"
# ---------------------------------------------------------------------
VERSION = "5.3"                # tetris.py 가 시작할 때 같은 값으로 덮어써요

# paho-mqtt: 없으면 자동 설치 (실패해도 온라인 대전만 안 되고 나머지는 정상)
MQTT_OK = False
try:
    import paho.mqtt.client
    MQTT_OK = True
except ImportError:
    try:
        print("[알림] paho-mqtt가 없어 자동 설치를 시도합니다...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "paho-mqtt"])
        importlib.invalidate_caches()
        import paho.mqtt.client
        MQTT_OK = True
    except Exception as e:
        print(f"[경고] paho-mqtt 설치 실패 (온라인 대전 사용 불가): {e}")

# ==========================================================
# 10-2. 로컬 네트워크 대전 (방 탐색 UDP 9998 / 접속 TCP 9999)
#       네트워크 스레드는 화면을 직접 건드리지 않고 이벤트 큐에만 넣는다
# ==========================================================
UDP_PORT = 9998
TCP_PORT = 9999
MAX_PLAYERS = 40

# 온라인 대전 (공개 MQTT 브로커 중계 + 방 코드). 와이파이가 달라도 됨
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class MqttPeer:
    """방장 쪽에서 참가자 소켓 대신 쓰는 가짜 연결 (sendall → MQTT 발행)"""

    def __init__(self, net, cid):
        self.net = net
        self.cid = cid

    def sendall(self, data):
        self.net._mq_publish(f"{self.net.topic_root}/c/{self.cid}", data.decode("utf-8").strip())

    def shutdown(self, how=None):
        pass

    def close(self):
        pass


class NetworkManager:
    def __init__(self):
        self.events = queue.Queue()
        self.lock = threading.RLock()
        self.nickname = f"Player_{random.randint(100, 999)}"
        self.session = 0
        self.reset()

    def reset(self):
        self.is_host = False
        self.connected = False
        self.is_ready = False
        self.in_game = False
        self.room_name = ""
        self.clients = {}            # 방장 전용 {닉네임: {"conn", "ready"}}
        self.players = []            # [{"id", "ready", "is_host"}]
        self.alive = set()
        self.dead_order = []
        self.sock = None
        self.server = None
        self.online = False
        self.mq = None
        self.code = ""
        self.cid = ""
        self.topic_root = ""
        self.cids = {}               # 온라인 방장 전용 {cid: 닉네임}
        self.rules_info = None       # 방장 전용: 현재 공격 규칙/제약 (참가자에게 실시간 공유)
        self.watch = {}              # 방장 전용 {관전자 닉네임: 보고 있는 사람}
        self.host_watch = None       # 방장 본인이 보고 있는 사람
        self.last_board = {}         # 방장 전용 {닉네임: 마지막 보드 스냅샷}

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
    def local_ip():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"
        finally:
            s.close()

    # ---------------- 방장(Host) ----------------
    def start_host(self, room_name):
        """방 만들기. 포트가 이미 쓰이는 중이면 (False, 이유) 를 돌려줌"""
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
        self._update_players()
        return True, ""

    def _alive_session(self, sid):
        return self.connected and self.is_host and sid == self.session

    def _udp_loop(self, sid):
        try:
            bc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bc.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            return
        while self._alive_session(sid):
            try:
                with self.lock:
                    info = {"room": self.room_name, "ip": self.local_ip(), "port": TCP_PORT,
                            "count": len(self.clients) + 1, "max": MAX_PLAYERS,
                            "playing": self.in_game, "ver": VERSION}
                bc.sendto(json.dumps(info).encode("utf-8"), ("<broadcast>", UDP_PORT))
            except Exception:
                pass
            time.sleep(1.0)
        bc.close()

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

    @staticmethod
    def _send(conn, data):
        try:
            conn.sendall((json.dumps(data) + "\n").encode("utf-8"))
            return True
        except OSError:
            return False

    def broadcast(self, data):
        with self.lock:
            conns = [c["conn"] for c in self.clients.values()]
        for conn in conns:
            self._send(conn, data)

    def _update_players(self):
        with self.lock:
            self.players = [{"id": self.nickname, "ready": True, "is_host": True}]
            for nick, info in self.clients.items():
                self.players.append({"id": nick, "ready": info["ready"], "is_host": False})
            plist = list(self.players)
        self.broadcast({"type": "PLAYER_LIST", "list": plist})
        if self.rules_info:
            self.broadcast(dict(self.rules_info, type="RULES"))     # 새로 들어온 사람도 규칙을 봄
        self.emit("PLAYER_LIST", list=plist)

    def set_rules_info(self, rules, limits):
        """방장: 규칙/제약이 바뀔 때마다 참가자 대기실에 바로 전달"""
        with self.lock:
            self.rules_info = {"rules": rules, "limits": limits}
            info = dict(self.rules_info, type="RULES")
        self.broadcast(info)

    def _handle_client(self, conn, sid):
        pid = None
        buf = ""
        conn.settimeout(None)
        try:
            while self._alive_session(sid):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    kind = msg.get("type")
                    if kind == "JOIN":
                        nick = str(msg.get("id", "")).strip()[:20]
                        with self.lock:
                            bad = (f"버전이 달라요 (방장 v{VERSION}). 같은 버전으로 맞춰 주세요" if msg.get("ver") != VERSION else
                           "닉네임이 비어 있어요" if not nick else
                                   "이미 같은 닉네임이 있어요" if (nick in self.clients or nick == self.nickname) else
                                   "이미 게임이 진행 중이에요" if self.in_game else
                                   "방이 가득 찼어요" if len(self.clients) + 1 >= MAX_PLAYERS else "")
                            if not bad:
                                pid = nick
                                self.clients[pid] = {"conn": conn, "ready": False}
                        if bad:
                            self._send(conn, {"type": "JOIN_FAIL", "reason": bad})
                            return
                        self._update_players()
                    elif pid is None:
                        continue
                    elif kind == "READY":
                        with self.lock:
                            if pid in self.clients:
                                self.clients[pid]["ready"] = bool(msg.get("ready"))
                        self._update_players()
                    elif kind == "ATTACK":
                        self.route_attack(pid, msg.get("target"), int(msg.get("lines", 0)))
                    elif kind == "DEAD":
                        self.mark_dead(pid)
                    elif kind == "BOARD":
                        self.route_board(pid, msg)
                    elif kind == "WATCH":
                        self.set_client_watch(pid, msg.get("target"))
        except Exception:
            pass
        finally:
            with self.lock:
                if pid is not None and self.clients.get(pid, {}).get("conn") is conn:
                    del self.clients[pid]
                    gone = True
                else:
                    gone = False
            try:
                conn.close()
            except OSError:
                pass
            if gone and self._alive_session(sid):
                if self.in_game:
                    self.mark_dead(pid)          # 게임 중 나가면 탈락 처리
                self._update_players()

    def check_all_ready(self):
        with self.lock:
            return [n for n, i in self.clients.items() if not i["ready"]]

    def start_game(self, rules=None, limits=None):
        """방장: 모두 준비됐으면 같은 시드로 게임 시작 신호. (성공 여부, 안내 문구)"""
        if not self.is_host:
            return False, "방장만 시작할 수 있어요"
        with self.lock:
            if not self.clients:
                return False, "상대가 한 명 이상 있어야 시작할 수 있어요"
            waiting = self.check_all_ready()
            if waiting:
                return False, "아직 준비하지 않은 사람: " + ", ".join(waiting)
            seed = random.getrandbits(32)
            ids = [self.nickname] + list(self.clients.keys())
            self.alive = set(ids)
            self.dead_order = []
            self.in_game = True
            self.watch.clear()
            self.host_watch = None
            self.last_board.clear()
        self.broadcast({"type": "START", "seed": seed, "players": ids, "rules": rules,
                        "limits": limits})
        self.emit("START", seed=seed, players=ids, rules=rules, limits=limits)
        return True, ""

    # ---------------- 공격 / 탈락 ----------------
    def route_attack(self, sender, target, lines):
        """방장이 공격을 대상에게 전달 (살아 있는 사람만 대상)"""
        if lines <= 0:
            return
        with self.lock:
            if not self.in_game:
                return
            valid = [p for p in self.alive if p != sender]
            if not valid:
                return
            dest = target if target in valid else random.choice(valid)
            conn = self.clients.get(dest, {}).get("conn")
        payload = {"type": "ATTACK", "from": sender, "lines": lines}
        if dest == self.nickname:
            self.emit("ATTACK", **{"from": sender, "lines": lines})
        elif conn is not None:
            self._send(conn, payload)

    def mark_dead(self, pid):
        """탈락 기록. 한 명만 남으면 방장이 결과(RESULT)를 모두에게 알림"""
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
                for info in self.clients.values():     # 다음 판을 위해 준비 상태 초기화
                    info["ready"] = False
        self.broadcast({"type": "ELIMINATED", "id": pid, "left": left})
        self.emit("ELIMINATED", id=pid, left=left)
        if finished:
            res = {"winner": winner, "ranking": ranking}
            self.broadcast(dict(res, type="RESULT"))
            self.emit("RESULT", **res)
            self._update_players()

    # ---------------- 상대 화면 보기 (관전) ----------------
    BOARD_KEYS = ("b", "pi", "r", "x", "y", "sc", "ln", "inc")

    def route_board(self, sender, msg):
        """방장: 보드 스냅샷을 저장하고, 그 사람을 보고 있는 사람에게만 전달 (대역폭 절약)"""
        data = {k: msg[k] for k in self.BOARD_KEYS if k in msg}
        if "b" not in data:
            return
        with self.lock:
            if not self.in_game:
                return
            self.last_board[sender] = data
            dests = [self.clients[n]["conn"] for n, t in self.watch.items()
                     if t == sender and n in self.clients]
            mine = self.host_watch == sender
        payload = dict(data, type="BOARD", id=sender)
        for conn in dests:
            self._send(conn, payload)
        if mine:
            self.emit("BOARD", id=sender, **data)

    def set_client_watch(self, pid, target):
        """방장: 참가자가 보고 싶은 상대를 바꿈 → 마지막 화면을 바로 보내줌"""
        with self.lock:
            self.watch[pid] = target
            cached = self.last_board.get(target)
            conn = self.clients.get(pid, {}).get("conn")
        if cached and conn is not None:
            self._send(conn, dict(cached, type="BOARD", id=target))

    def set_watch(self, target):
        """내가 볼 상대 지정 (방장/참가자 공통)"""
        if self.is_host:
            with self.lock:
                self.host_watch = target
                cached = self.last_board.get(target)
            if cached:
                self.emit("BOARD", id=target, **cached)
        else:
            self.send_client({"type": "WATCH", "target": target})

    def send_board(self, snap):
        data = dict(zip(self.BOARD_KEYS, snap))
        if self.is_host:
            self.route_board(self.nickname, data)
        else:
            self.send_client(dict(data, type="BOARD"))

    def send_attack(self, target, lines):
        if self.is_host:
            self.route_attack(self.nickname, target, lines)
        else:
            self.send_client({"type": "ATTACK", "target": target, "lines": lines})

    def report_dead(self):
        if self.is_host:
            self.mark_dead(self.nickname)
        else:
            self.send_client({"type": "DEAD"})

    # ---------------- 참가자(Client) ----------------
    def connect(self, ip):
        """방에 접속 (결과는 이벤트로: CONNECTED / JOIN_FAIL / DISCONNECTED / STATUS)"""
        self.leave()
        with self.lock:
            self.session += 1
            sid = self.session
            self.reset()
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
        self.send_client({"type": "JOIN", "id": self.nickname, "ver": VERSION})
        buf = ""
        joined = False
        try:
            while self.connected and sid == self.session:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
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
                    elif kind in ("START", "ATTACK", "ELIMINATED", "RESULT", "ROOM_CLOSED", "JOIN_FAIL", "RULES", "BOARD"):
                        if kind == "START":
                            with self.lock:
                                self.in_game = True
                        elif kind == "RESULT":
                            with self.lock:
                                self.in_game = False
                                self.is_ready = False
                        self.emit(kind, **msg)
        except Exception:
            pass
        finally:
            was = self.connected and sid == self.session
            try:
                sock.close()
            except OSError:
                pass
            if sid == self.session:
                self.connected = False
                self.sock = None
            if was:
                self.emit("DISCONNECTED", reason="lost")

    def send_client(self, data):
        if self.online:
            d = dict(data)
            d["cid"] = self.cid
            self._mq_publish(f"{self.topic_root}/h", json.dumps(d))
            return
        sock = self.sock
        if sock is not None:
            try:
                sock.sendall((json.dumps(data) + "\n").encode("utf-8"))
            except OSError:
                pass

    def toggle_ready(self):
        self.is_ready = not self.is_ready
        self.send_client({"type": "READY", "ready": self.is_ready})
        return self.is_ready

    # ---------------- 온라인 (MQTT 중계) ----------------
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

    def start_online_host(self, room_name):
        """온라인 방 만들기. (성공 여부, 안내문구) — 방 코드는 self.code"""
        self.leave()
        code = self.new_code()
        c, err = self._mq_make()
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
            self.topic_root = f"{MQTT_ROOT}/{code}"
            self.mq = c
        c.on_connect = lambda cl, u, f, rc: cl.subscribe(f"{self.topic_root}/h")
        c.on_message = lambda cl, u, m: self._host_online_msg(sid, m.payload)
        try:
            c.connect_async(MQTT_BROKER, MQTT_PORT, 30)
            c.loop_start()
        except Exception as e:
            self.leave()
            return False, f"온라인 서버 연결 실패: {e}"
        self._update_players()
        return True, ""

    def _host_online_msg(self, sid, payload):
        if not (self.connected and self.is_host and self.online and sid == self.session):
            return
        try:
            msg = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        kind = msg.get("type")
        cid = str(msg.get("cid", ""))[:32]
        if not cid:
            return
        if kind == "JOIN":
            nick = str(msg.get("id", "")).strip()[:20]
            with self.lock:
                if self.cids.get(cid) == nick and nick in self.clients:
                    bad = ""                                  # 재전송된 JOIN
                    again = True
                else:
                    again = False
                    bad = (f"버전이 달라요 (방장 v{VERSION}). 같은 버전으로 맞춰 주세요" if msg.get("ver") != VERSION else
                           "닉네임이 비어 있어요" if not nick else
                           "이미 같은 닉네임이 있어요" if (nick in self.clients or nick == self.nickname) else
                           "이미 게임이 진행 중이에요" if self.in_game else
                           "방이 가득 찼어요" if len(self.clients) + 1 >= MAX_PLAYERS else "")
                    if not bad:
                        self.clients[nick] = {"conn": MqttPeer(self, cid), "ready": False}
                        self.cids[cid] = nick
            if bad:
                self._mq_publish(f"{self.topic_root}/c/{cid}",
                                 json.dumps({"type": "JOIN_FAIL", "reason": bad}))
                return
            self._update_players()
            return
        with self.lock:
            pid = self.cids.get(cid)
        if pid is None:
            return
        if kind == "READY":
            with self.lock:
                if pid in self.clients:
                    self.clients[pid]["ready"] = bool(msg.get("ready"))
            self._update_players()
        elif kind == "ATTACK":
            try:
                self.route_attack(pid, msg.get("target"), int(msg.get("lines", 0)))
            except (TypeError, ValueError):
                pass
        elif kind == "DEAD":
            self.mark_dead(pid)
        elif kind == "BOARD":
            self.route_board(pid, msg)
        elif kind == "WATCH":
            self.set_client_watch(pid, msg.get("target"))
        elif kind == "LEAVE":
            with self.lock:
                self.cids.pop(cid, None)
                gone = self.clients.pop(pid, None) is not None
            if gone:
                if self.in_game:
                    self.mark_dead(pid)
                self._update_players()

    def connect_online(self, code):
        """온라인 방 접속 (결과는 이벤트로: CONNECTED / JOIN_FAIL / DISCONNECTED / STATUS)"""
        self.leave()
        code = "".join(ch for ch in code.upper() if ch.strip())
        if not code:
            self.emit("STATUS", text="방 코드를 입력해 주세요.")
            return
        cid = "".join(random.choice("abcdef0123456789") for _ in range(12))
        root = f"{MQTT_ROOT}/{code}"
        c, err = self._mq_make(f"{root}/h", json.dumps({"type": "LEAVE", "cid": cid}))
        if c is None:
            self.emit("STATUS", text=err)
            self.emit("DISCONNECTED", reason="connect")
            return
        with self.lock:
            self.session += 1
            sid = self.session
            self.reset()
            self.online = True
            self.connected = True
            self.is_host = False
            self.is_ready = False
            self.code = code
            self.cid = cid
            self.topic_root = root
            self.mq = c
        state = {"joined": False}

        def on_connect(cl, u, f, rc):
            cl.subscribe(f"{root}/c/{cid}")
            self.send_client({"type": "JOIN", "id": self.nickname, "ver": VERSION})

        def on_message(cl, u, m):
            if sid != self.session or not self.connected:
                return
            try:
                msg = json.loads(m.payload.decode("utf-8"))
            except Exception:
                return
            kind = msg.pop("type", None)
            if kind == "PLAYER_LIST":
                with self.lock:
                    self.players = msg.get("list", [])
                if not any(p.get("id") == self.nickname for p in self.players):
                    return
                if not state["joined"]:
                    state["joined"] = True
                    self.emit("CONNECTED", ip=code)
                self.emit("PLAYER_LIST", list=self.players)
            elif kind in ("START", "ATTACK", "ELIMINATED", "RESULT", "ROOM_CLOSED", "JOIN_FAIL", "RULES", "BOARD"):
                if kind == "START":
                    with self.lock:
                        self.in_game = True
                elif kind == "RESULT":
                    with self.lock:
                        self.in_game = False
                        self.is_ready = False
                self.emit(kind, **msg)

        def watchdog():
            for _ in range(24):                       # 최대 약 12초 기다림
                time.sleep(0.5)
                if sid != self.session or state["joined"]:
                    return
                if _ % 6 == 5 and self.connected:
                    self.send_client({"type": "JOIN", "id": self.nickname, "ver": VERSION})   # 재시도
            if sid == self.session and not state["joined"]:
                self.emit("STATUS", text=f"방 {code} 을(를) 찾지 못했어요. 코드를 확인하거나 방장이 방을 만들었는지 확인해 주세요.")
                self.leave()
                self.emit("DISCONNECTED", reason="connect")

        c.on_connect = on_connect
        c.on_message = on_message
        try:
            c.connect_async(MQTT_BROKER, MQTT_PORT, 30)
            c.loop_start()
        except Exception as e:
            self.emit("STATUS", text=f"온라인 서버 연결 실패: {e}")
            self.leave()
            self.emit("DISCONNECTED", reason="connect")
            return
        threading.Thread(target=watchdog, daemon=True).start()

    def _online_leave(self, was_host):
        mq = self.mq
        if mq is None:
            return
        try:
            if was_host:
                self.broadcast({"type": "ROOM_CLOSED"})
            else:
                mq.publish(f"{self.topic_root}/h", json.dumps({"type": "LEAVE", "cid": self.cid}))
            time.sleep(0.15)
            mq.loop_stop()
            mq.disconnect()
        except Exception:
            pass
        self.mq = None

    # ---------------- 방 탐색 / 나가기 ----------------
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
        """방 나가기 (방장이면 방 닫기)"""
        with self.lock:
            was_host = self.is_host and self.connected
            conns = [c["conn"] for c in self.clients.values()]
            sock, server = self.sock, self.server
            self.session += 1
            self.connected = False
            self.in_game = False
        if self.online:
            self._online_leave(was_host)
            conns = []
        elif was_host:
            for conn in conns:
                self._send(conn, {"type": "ROOM_CLOSED"})
        for s in [sock, server] + conns:
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)      # 받는 중인 스레드를 깨우고 상대에게 종료를 알림
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass
        with self.lock:
            self.clients = {}
            self.players = []
            self.alive = set()
            self.sock = None
            self.server = None
            self.is_host = False
            self.is_ready = False
            self.online = False
            self.cids = {}


