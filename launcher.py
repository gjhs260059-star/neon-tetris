# -*- coding: utf-8 -*-
"""
NEON TETRIS 런처 v1.2
- 실행하면 최신 버전을 확인하고, 새 버전이 있으면 파일들을 받은 뒤 게임을 실행해요.
- 저장소 주소는 launcher_config.json 에서 바꿔요 (이 파일은 안 고쳐도 됨).
- 인터넷이 안 돼도 설치된 게임은 그대로 실행돼요.
- 파일이 여러 개여도 전부 받고 SHA-256·구문 검증이 끝나야 교체해요.
- [v1.2] 모든 업데이트 파일의 SHA-256 해시 검증 필수화, 다중 파일 교체 실패 시 .bak 자동 롤백,
         EXE(frozen) 환경에서 무한 재실행 방지 안전 실행 경로 추가

[개발자용] 새 버전을 올릴 때 (게임 파일들이 있는 폴더에서):
    python launcher.py --make-version 5.5 tetris.py tetris_net.py
  → version.json 이 만들어져요. 파일들과 version.json 을 GitHub 에 올리면 끝.
"""
import os
import sys
import json
import ast
import runpy
import shutil
import hashlib
import subprocess
import urllib.request

LAUNCHER_VERSION = "1.2"
BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG = os.path.join(BASE_DIR, "launcher_config.json")
LOCAL_VER = os.path.join(BASE_DIR, "local_version.json")
DEFAULT_CONFIG = {"base_url": "https://raw.githubusercontent.com/아이디/저장소/main",
                  "game_file": "tetris.py"}
MAX_BYTES = 5 * 1024 * 1024


def say(msg):
    print(msg)


def error_box(msg):
    print("[오류]", msg)
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("NEON TETRIS 런처", msg)
        r.destroy()
    except Exception:
        pass


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def ver_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def is_valid_sha256(h):
    if not isinstance(h, str) or len(h) != 64:
        return False
    try:
        int(h, 16)
        return True
    except ValueError:
        return False


def fetch(url, limit=MAX_BYTES):
    if not url.lower().startswith("https://"):
        raise ValueError("https 주소만 사용할 수 있어요")
    req = urllib.request.Request(url, headers={"User-Agent": "neon-tetris-launcher"})
    with urllib.request.urlopen(req, timeout=6) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("파일이 너무 커요")
    return data


def load_config():
    cfg = read_json(CONFIG, None)
    if not isinstance(cfg, dict):
        try:
            write_json_atomic(CONFIG, DEFAULT_CONFIG)
        except Exception:
            pass
        return dict(DEFAULT_CONFIG)
    out = dict(DEFAULT_CONFIG)
    out.update({k: v for k, v in cfg.items() if isinstance(v, str)})
    return out


def file_list(info, cfg):
    """version.json -> [(파일명, sha256)]  (모든 파일에 유효한 sha256 필수)"""
    out = []
    if isinstance(info.get("files"), list):
        for e in info["files"]:
            if not isinstance(e, dict) or "name" not in e:
                raise ValueError("version.json 의 files 항목 형식이 잘못됐어요")
            out.append((os.path.basename(str(e["name"])), e.get("sha256")))
    else:
        out.append((os.path.basename(str(info.get("file", cfg["game_file"]))), info.get("sha256")))
    if not out:
        raise ValueError("version.json 에 업데이트할 파일 목록이 비어 있어요")
    for name, sha in out:
        if not name.endswith(".py"):
            raise ValueError(f"허용되지 않는 파일: {name}")
        if not is_valid_sha256(sha):
            raise ValueError(f"{name} 의 sha256 해시가 없거나 형식이 잘못됐어요")
    return out


def _rollback(replaced):
    """교체 도중 실패했을 때 이미 바뀐 파일들을 .bak 에서 원래대로 복원"""
    for path, had_backup in reversed(replaced):
        try:
            bak = path + ".bak"
            if had_backup and os.path.exists(bak):
                os.replace(bak, path)
            elif not had_backup and os.path.exists(path):
                os.remove(path)
        except OSError as re_err:
            say(f"[경고] 롤백 실패 ({os.path.basename(path)}): {re_err}")


def check_update(cfg):
    """새 버전이 있으면 모두 받아 검증한 뒤 교체. 실패하면 롤백하고 예외 없이 False"""
    base = cfg["base_url"].rstrip("/")
    if "아이디/저장소" in base:
        say("[알림] launcher_config.json 의 base_url 을 아직 설정하지 않았어요. 업데이트 확인을 건너뛸게요.")
        return False
    try:
        info = json.loads(fetch(base + "/version.json", 100_000).decode("utf-8"))
        remote = str(info["version"])
        files = file_list(info, cfg)
    except Exception as e:
        say(f"[알림] 업데이트 확인 실패 (설치된 버전으로 실행): {e}")
        return False
    local = str(read_json(LOCAL_VER, {}).get("version", "0"))
    missing = any(not os.path.exists(os.path.join(BASE_DIR, n)) for n, _ in files)
    if not missing and ver_tuple(remote) <= ver_tuple(local):
        say(f"최신 버전이에요 (v{local})")
        return False
    say(f"새 버전 v{remote} 을(를) 받는 중... ({len(files)}개 파일)")
    staged = []
    replaced = []
    try:
        for name, want in files:                            # 1) 전부 받아서 SHA-256 + 구문 검증
            data = fetch(base + "/" + name)
            if hashlib.sha256(data).hexdigest().lower() != want.lower():
                raise ValueError(f"{name} 검증(sha256) 실패 - 업로드가 덜 됐거나 변조됐을 수 있어요")
            ast.parse(data.decode("utf-8"))                 # 깨진 파일 방지
            tmp = os.path.join(BASE_DIR, name + ".new")
            with open(tmp, "wb") as f:
                f.write(data)
            staged.append(name)
        for name in staged:                                 # 2) 전부 성공했을 때만 순차 교체
            path = os.path.join(BASE_DIR, name)
            had_backup = os.path.exists(path)
            if had_backup:
                os.replace(path, path + ".bak")             # 이전 버전 백업
            replaced.append((path, had_backup))
            os.replace(path + ".new", path)
        write_json_atomic(LOCAL_VER, {"version": remote})
        say(f"업데이트 완료! v{remote}")
        return True
    except Exception as e:
        say(f"[알림] 업데이트 실패 (기존 버전으로 복원/실행): {e}")
        if replaced:
            _rollback(replaced)
        for name in staged:
            try:
                tmp = os.path.join(BASE_DIR, name + ".new")
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        return False


def make_version(version, paths):
    files = []
    for p in paths:
        with open(p, "rb") as f:
            data = f.read()
        ast.parse(data.decode("utf-8"))
        files.append({"name": os.path.basename(p), "sha256": hashlib.sha256(data).hexdigest()})
    info = {"version": version, "files": files}
    write_json_atomic("version.json", info)
    print("version.json 생성 완료:", json.dumps(info, ensure_ascii=False))


def launch_game(game):
    """일반 Python 실행과 PyInstaller EXE(frozen) 실행 모두 안전하게 게임을 실행"""
    if not getattr(sys, "frozen", False):
        subprocess.Popen([sys.executable, game], cwd=BASE_DIR)
        return
    py = shutil.which("pythonw") or shutil.which("python")
    if py and os.path.abspath(py) != os.path.abspath(sys.executable):
        subprocess.Popen([py, game], cwd=BASE_DIR)
        return
    os.chdir(BASE_DIR)
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    runpy.run_path(game, run_name="__main__")


def main():
    if len(sys.argv) >= 4 and sys.argv[1] == "--make-version":
        make_version(sys.argv[2], sys.argv[3:])
        return
    cfg = load_config()
    game = os.path.join(BASE_DIR, os.path.basename(cfg["game_file"]))
    check_update(cfg)
    if not os.path.exists(game):
        error_box("게임 파일이 없고 내려받지도 못했어요.\n인터넷 연결과 launcher_config.json 주소를 확인해 주세요.")
        return
    try:
        launch_game(game)
    except Exception as e:
        error_box(f"게임을 실행할 수 없어요: {e}")


if __name__ == "__main__":
    main()
