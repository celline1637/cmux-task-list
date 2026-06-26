#!/usr/bin/env python3
"""
fleet — 모든 터미널에서 돌아가는 Claude Code 작업을 한 창에서 본다.

서브커맨드:
  hook        Claude Code hook 입력(stdin JSON)을 받아 레지스트리 갱신. 절대 stdout 출력 안 함.
  view        always-on-top 플로팅 창 (tkinter). 2초마다 폴링.
  list        현재 상태를 터미널에 출력.
  clean       종료/오래된 세션 정리.

레지스트리: ~/.claude/fleet/state.json  (세션 id 별 1 엔트리)
"""

import os
import re
import sys
import json
import time
import uuid
import fcntl
import shlex
import datetime
import threading
import subprocess

HOME = os.path.expanduser("~")
FLEET_DIR = os.path.join(HOME, ".claude", "fleet")
STATE = os.path.join(FLEET_DIR, "state.json")
LOCK = os.path.join(FLEET_DIR, "state.lock")
TODOS = os.path.join(FLEET_DIR, "todos.json")
TODOS_LOCK = os.path.join(FLEET_DIR, "todos.lock")
DISMISSED = os.path.join(FLEET_DIR, "dismissed.json")
TASKS_DIR = os.path.join(HOME, ".claude", "tasks")  # Claude Code 네이티브 Task 저장소
CMUX_BIN = "/Applications/cmux.app/Contents/Resources/bin/cmux"
CMUX_SOCK = os.path.join(HOME, "Library", "Application Support", "cmux", "cmux.sock")


def _cmux_env():
    """cmux CLI 를 외부 클라이언트로 호출 — caller/surface 바인딩 env 제거.

    fleet 뷰어는 cmux surface 에서 떠서 CMUX_PORT·CMUX_SURFACE_ID 등을 상속하는데,
    그 포트는 launch surface 의 helper 에 묶여 있어 helper 가 죽으면 broken pipe(errno 32).
    CMUX_* 를 모두 비우고 안정적인 unix 소켓 경로만 지정한다.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("CMUX_")}
    env["CMUX_SOCKET_PATH"] = CMUX_SOCK
    return env


def _dbg(msg):
    try:
        with open("/tmp/fleet_action.log", "a") as f:
            f.write(msg + "\n")
    except Exception:
        pass


def _cmux(args, timeout=10):
    """cmux CLI 호출. 주의: cmux 는 자기 프로세스 트리(세션) 안의 클라이언트만 소켓 인가한다.
    뷰어가 nohup/launchd 로 reparent 되면(트리 밖) broken pipe(errno 32) → 뷰어는
    반드시 cmux 워크스페이스 안에서 실행할 것(`fleet up`)."""
    try:
        r = subprocess.run([CMUX_BIN, *args], capture_output=True, text=True,
                           env=_cmux_env(), timeout=timeout)
        if r.returncode != 0:
            _dbg(f"[_cmux] args={args} rc={r.returncode} err={(r.stderr or '').strip()[:160]!r}")
        return r
    except Exception as ex:
        _dbg(f"[_cmux] args={args} EXCEPTION {type(ex).__name__}: {ex}")
        raise

ENDED_TTL = 300        # 종료된 세션을 목록에 남겨두는 시간(초)
STALE_TTL = 6 * 3600   # 갱신 없는 세션을 죽은 것으로 간주(초)

# ── 상태 모델 ───────────────────────────────────────────────
# working   : Claude 가 지금 돌고 있음 (프롬프트 제출 후 ~ 응답 종료 전)
# ready     : 턴 종료, 다음 입력 대기 중
# attention : 권한/알림 등 사용자 개입 필요
# ended     : 세션 종료


# ── 레지스트리 I/O (flock 으로 동시 쓰기 보호) ─────────────────
def _load(fp):
    try:
        fp.seek(0)
        raw = fp.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def _save(fp, state):
    fp.seek(0)
    fp.truncate()
    fp.write(json.dumps(state, ensure_ascii=False, indent=1))
    fp.flush()


def _prune(state, now):
    dead = []
    for sid, e in state.items():
        upd = e.get("updated_at", 0)
        if e.get("status") == "ended" and now - e.get("ended_at", upd) > ENDED_TTL:
            dead.append(sid)
        elif now - upd > STALE_TTL:
            dead.append(sid)
    for sid in dead:
        state.pop(sid, None)


def update(mutator):
    """state.json 을 flock 하에 read-modify-write."""
    os.makedirs(FLEET_DIR, exist_ok=True)
    with open(LOCK, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(STATE, "a+") as fp:
                state = _load(fp)
                mutator(state)
                _prune(state, time.time())
                _save(fp, state)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def read_state():
    try:
        with open(STATE) as fp:
            state = json.load(fp)
    except Exception:
        return {}
    _prune(state, time.time())
    return state


# ── git 메타 추출 ───────────────────────────────────────────
def _git(cwd, *args):
    try:
        out = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True, text=True, timeout=2,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def git_info(cwd):
    if not cwd:
        return {}
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return {"project": os.path.basename(cwd.rstrip("/")) or cwd}
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    gitdir = _git(cwd, "rev-parse", "--absolute-git-dir")
    is_wt = "/worktrees/" in gitdir
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo_root = os.path.dirname(common) if common else top
    return {
        "project": os.path.basename(top),
        "branch": branch or "?",
        "is_worktree": is_wt,
        "top": top,
        "repo_root": repo_root,
    }


# ── Claude Code 네이티브 Task 연동 ──────────────────────────
def read_tasks(list_id):
    """~/.claude/tasks/<list_id>/<n>.json 들을 id 순으로 읽는다."""
    if not list_id:
        return []
    d = os.path.join(TASKS_DIR, list_id)
    if not os.path.isdir(d):
        return []
    tasks = []
    try:
        names = os.listdir(d)
    except Exception:
        return []
    for fn in names:
        if fn.startswith(".") or not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, fn)) as f:
                tasks.append(json.load(f))
        except Exception:
            pass
    tasks.sort(key=lambda t: int(t["id"]) if str(t.get("id", "")).isdigit() else 0)
    return tasks


def task_progress(list_id):
    """세션의 Task 체크리스트 요약. 없으면 None."""
    ts = read_tasks(list_id)
    if not ts:
        return None
    done = sum(1 for t in ts if t.get("status") == "completed")
    cur = next((t for t in ts if t.get("status") == "in_progress"), None)
    nxt = next((t for t in ts if t.get("status") == "pending"
                and not t.get("blockedBy")), None)
    current = None
    if cur:
        current = cur.get("activeForm") or cur.get("subject")
    elif nxt and done < len(ts):
        current = "다음: " + (nxt.get("subject") or "")
    return {"total": len(ts), "done": done, "current": current}


# ── 워크플로우 단계 판별 (git + gh) ─────────────────────────
# 사용자 워크플로우: 계획 → 착수 → PR → 리뷰 → CI·충돌 → 배포
PHASE_STEPS = ["계획", "착수", "PR", "리뷰", "CI", "배포"]
PHASE_IDX = {"plan": 0, "build": 1, "pr": 2, "review": 3, "ci": 4, "deploy": 5}

_phase_cache = {}            # cwd -> {"data": {...}, "ts": float}
_phase_lock = threading.Lock()


def _rollup(checks):
    if not checks:
        return "none"
    vals = [(c.get("conclusion") or c.get("status") or "").upper() for c in checks]
    bad = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR", "STARTUP_FAILURE"}
    wait = {"PENDING", "IN_PROGRESS", "QUEUED", "WAITING", "REQUESTED", ""}
    if any(v in bad for v in vals):
        return "failure"
    if any(v in wait for v in vals):
        return "pending"
    return "success"


def detect_phase(cwd, branch):
    """현재 워크트리/브랜치가 워크플로우 6단계 중 어디인지. git + gh 로 판별."""
    if not cwd or not branch or branch in ("main", "master", "HEAD", "?"):
        return {"key": "plan", "label": "계획", "detail": "", "tone": "muted"}

    base = _git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "origin/main"

    def ahead():
        n = _git(cwd, "rev-list", "--count", f"{base}..HEAD")
        try:
            return int(n)
        except Exception:
            return 0

    try:
        r = subprocess.run(
            ["gh", "pr", "view", "--json",
             "number,title,state,isDraft,reviewDecision,mergeStateStatus,statusCheckRollup"],
            cwd=cwd, capture_output=True, text=True, timeout=10,
        )
    except Exception:
        r = None

    if not r or r.returncode != 0:
        a = ahead()
        if a > 0:
            return {"key": "build", "label": "착수", "detail": f"+{a} commit", "tone": "ok"}
        return {"key": "plan", "label": "계획", "detail": "브랜치", "tone": "muted"}

    try:
        pr = json.loads(r.stdout)
    except Exception:
        return {"key": "build", "label": "착수", "detail": "", "tone": "ok"}

    num = pr.get("number")
    tag = f"#{num}"
    ptitle = (pr.get("title") or "").strip() or None
    state = pr.get("state")

    def out(key, label, detail, tone):
        return {"key": key, "label": label, "detail": detail, "tone": tone,
                "pr": num, "title": ptitle}

    if state == "MERGED":
        return out("deploy", "배포", f"{tag} 머지됨", "done")
    if state == "CLOSED":
        return out("build", "착수", f"{tag} closed", "muted")

    ci = _rollup(pr.get("statusCheckRollup"))
    ms = pr.get("mergeStateStatus")
    rd = pr.get("reviewDecision") or ""
    if ms == "DIRTY":
        return out("ci", "충돌", f"{tag} 머지충돌", "bad")
    if ci == "failure":
        return out("ci", "CI 실패", tag, "bad")
    if ci == "pending":
        return out("ci", "CI 진행", tag, "warn")
    if pr.get("isDraft"):
        return out("pr", "PR draft", tag, "info")
    if rd == "CHANGES_REQUESTED":
        return out("review", "변경요청", tag, "bad")
    if rd in ("REVIEW_REQUIRED", ""):
        return out("review", "리뷰 대기", tag, "info")
    return out("deploy", "배포대기", f"{tag} approved·green", "ok")


def _phase_worker():
    """백그라운드: 활성 세션마다 단계 판별해 캐시. gh 호출이 느려 별도 스레드."""
    while True:
        try:
            prune_closed_sessions()        # 닫힌 cmux 탭 세션 정리
            state = read_state()
            # 1) 알려진 repo 들의 worktree 재스캔 (새 워크트리 자동 등록 + 살아있게 유지)
            seen = set()
            for e in list(state.values()):
                if e.get("status") == "ended":
                    continue
                cwd = e.get("cwd")
                if not cwd or not os.path.isdir(cwd):
                    continue
                common = _git(cwd, "rev-parse", "--git-common-dir")
                cid = os.path.realpath(os.path.join(cwd, common)) if common else cwd
                if cid in seen:
                    continue
                seen.add(cid)
                try:
                    update(lambda st, c=cwd: seed_worktrees(st, c, time.time()))
                except Exception:
                    pass
            # 2) 활성 세션마다 워크플로우 단계 판별
            for e in read_state().values():
                if e.get("status") == "ended":
                    continue
                cwd = e.get("cwd")
                if not cwd:
                    continue
                try:
                    data = detect_phase(cwd, e.get("branch"))
                except Exception:
                    data = None
                with _phase_lock:
                    _phase_cache[cwd] = {"data": data, "ts": time.time()}
        except Exception:
            pass
        time.sleep(20)


def phase_for(cwd):
    with _phase_lock:
        pc = _phase_cache.get(cwd)
    return pc["data"] if pc else None


# ── hook 진입점 ─────────────────────────────────────────────
def cmd_hook():
    """stdin 으로 들어온 Claude Code hook payload 처리. 출력 없음, 항상 0 종료."""
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0

    sid = data.get("session_id")
    if not sid:
        return 0
    event = data.get("hook_event_name", "")
    cwd = data.get("cwd") or ""
    now = time.time()

    # Claude Code 의 Task 저장소 dir id: CLAUDE_CODE_TASK_LIST_ID(공유 보드) 우선, 없으면 세션 id.
    # hook 은 Claude Code 프로세스 env 를 상속하므로 환경변수 그대로 읽힌다.
    task_list_id = os.environ.get("CLAUDE_CODE_TASK_LIST_ID") or sid

    def mut(state):
        e = state.get(sid, {})
        e["session_id"] = sid
        e["task_list_id"] = task_list_id
        if cwd:
            e["cwd"] = cwd
        pm = data.get("permission_mode")
        if pm:
            e["mode"] = pm
        # cmux 가 surface 에 주입하는 워크스페이스 식별자 → 카드 클릭 시 그 탭으로 이동
        ws = os.environ.get("CMUX_WORKSPACE_ID")
        if ws:
            e["cmux_workspace"] = ws
        if event in ("SessionStart", "UserPromptSubmit") or "project" not in e:
            e.update(git_info(cwd))
        e["updated_at"] = now
        e.setdefault("started_at", now)

        if event == "SessionStart":
            e["status"] = e.get("status") or "ready"
        elif event == "UserPromptSubmit":
            e["status"] = "working"
            p = (data.get("prompt") or "").strip().replace("\n", " ")
            if p:
                e["last_prompt"] = p[:140]
                if not e.get("title"):       # 첫 요청을 작업 제목으로 고정
                    e["title"] = p[:90]
            e["turn_started"] = now
        elif event in ("Stop", "SubagentStop"):
            e["status"] = "ready"
        elif event == "Notification":
            e["status"] = "attention"
            e["note"] = (data.get("message") or "").strip()[:140]
        elif event == "SessionEnd":
            e["status"] = "ended"
            e["ended_at"] = now

        state[sid] = e

    try:
        update(mut)
    except Exception:
        pass
    return 0


# ── 정렬·포맷 공용 ──────────────────────────────────────────
STATUS_ORDER = {"attention": 0, "working": 1, "ready": 2, "ended": 3}


def _better(a, b):
    # 실제 hook 세션이 scan seed 보다 우선, 그다음 최신 갱신
    ra, rb = a.get("source") != "scan", b.get("source") != "scan"
    if ra != rb:
        return ra
    return a.get("updated_at", 0) > b.get("updated_at", 0)


def _rp(p):
    try:
        return os.path.realpath(p)
    except Exception:
        return str(p)


def sorted_entries(state):
    """라이브 세션은 세션별로 분리(같은 cwd라도 cmux 워크스페이스가 다르면 따로).
    scan worktree 는 라이브 세션이 이미 덮은 cwd 가 아닐 때만 표시. dismissed 제외."""
    hidden = load_dismissed()
    live = [e for e in state.values() if e.get("source") != "scan"]
    scan = [e for e in state.values() if e.get("source") == "scan"]

    # 라이브: cmux_workspace(있으면) 또는 session_id 로 유일화 — 서로 다른 탭은 별도 카드.
    # dismiss 는 유휴 worktree(scan)용 — 활성 세션은 숨기지 않음.
    live_by = {}
    covered = set()
    for e in live:
        cwd = e.get("cwd")
        key = e.get("cmux_workspace") or e.get("session_id") or _rp(cwd or id(e))
        if key not in live_by or e.get("updated_at", 0) > live_by[key].get("updated_at", 0):
            live_by[key] = e
        if cwd:
            covered.add(_rp(cwd))

    items = list(live_by.values())
    for e in scan:                       # 라이브가 안 덮은 worktree 만 보강
        cwd = e.get("cwd")
        rp = _rp(cwd) if cwd else None
        if not rp or rp in hidden or rp in covered:
            continue
        items.append(e)
        covered.add(rp)

    items.sort(key=lambda e: (STATUS_ORDER.get(e.get("status"), 9),
                              -e.get("updated_at", 0)))
    return items


def rel_time(ts, now=None):
    if not ts:
        return ""
    now = now or time.time()
    d = int(now - ts)
    if d < 5:
        return "now"
    if d < 60:
        return f"{d}s"
    if d < 3600:
        return f"{d // 60}m"
    if d < 86400:
        return f"{d // 3600}h"
    return f"{d // 86400}d"


# ── list (터미널 출력) ──────────────────────────────────────
MODE_SHORT = {"plan": "PLAN", "acceptEdits": "EDIT",
              "bypassPermissions": "AUTO", "default": "ASK"}


def cmd_list():
    state = read_state()
    items = sorted_entries(state)
    if not items:
        print("작업 없음. `fleet scan` 으로 현재 worktree 를 등록하거나,")
        print("새 Claude Code 세션이 시작되면 자동 등록됩니다.")
        return 0
    dot = {"working": "●", "ready": "◐", "attention": "▲", "ended": "✓"}
    for e in items:
        s = e.get("status", "?")
        mode = MODE_SHORT.get(e.get("mode"), "")
        title = e.get("title") or e.get("project", "?")
        loc = e.get("project", "?") + (" ⑂" if e.get("is_worktree") else "")
        if e.get("branch"):
            loc += " · " + e["branch"]
        try:
            ph = detect_phase(e.get("cwd"), e.get("branch"))
        except Exception:
            ph = None
        # PR 제목이 있으면 더 사람-친화적인 제목으로 교체
        if ph and ph.get("title"):
            title = ph["title"]
        head = f"{dot.get(s,'·')} "
        if mode:
            head += f"[{mode}] "
        head += title
        print(head)
        stage = f"    {loc}"
        if ph:
            stage += f"  →  {ph['label']}"
            if ph.get("detail"):
                stage += f" ({ph['detail']})"
        stage += f"   {rel_time(e.get('updated_at'))}"
        print(stage)
        prog = task_progress(e.get("task_list_id"))
        if prog and prog["total"]:
            pct = int(100 * prog["done"] / prog["total"])
            cur = f" · {prog['current']}" if prog.get("current") else ""
            print(f"    ☑ {prog['done']}/{prog['total']} ({pct}%){cur}")
        return_sub = e.get("note") if s == "attention" else e.get("last_prompt")
        if return_sub:
            print(f"    ▸ {return_sub[:80]}")
        print()
    return 0


# ── worktree 스캔 (이미 떠 있는 터미널 작업 seed) ───────────
def _worktrees(cwd):
    """cwd 가 속한 repo 의 모든 worktree (main + linked) 목록."""
    try:
        r = subprocess.run(["git", "-C", cwd, "worktree", "list", "--porcelain"],
                           capture_output=True, text=True, timeout=5)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    res, cur = [], {}
    for ln in r.stdout.splitlines():
        if ln.startswith("worktree "):
            if cur:
                res.append(cur)
            cur = {"path": ln[len("worktree "):]}
        elif ln.startswith("branch "):
            cur["branch"] = ln[len("branch "):].replace("refs/heads/", "")
        elif ln.startswith("detached"):
            cur["branch"] = "(detached)"
    if cur:
        res.append(cur)
    return res


def seed_worktrees(state, cwd, now):
    hidden = load_dismissed()
    for wt in _worktrees(cwd):
        path = wt.get("path")
        if not path or not os.path.isdir(path):
            continue
        if os.path.realpath(path) in hidden:
            continue
        key = "wt:" + os.path.realpath(path)
        e = state.get(key, {})
        e.update(git_info(path))
        e["session_id"] = key
        e["cwd"] = path
        e["source"] = "scan"
        e.setdefault("status", "ready")
        e.setdefault("started_at", now)
        e["updated_at"] = now            # scan seed 는 prune 방지 위해 갱신
        state[key] = e


SETTINGS = os.path.join(HOME, ".claude", "settings.json")
HOOK_EVENTS = ["SessionStart", "UserPromptSubmit", "Stop", "Notification", "SessionEnd"]


def cmd_install():
    """받는 사람용 1회 설치: Claude Code hook 등록 + tkinter 확인 + alias 안내."""
    import shutil

    try:
        import tkinter  # noqa: F401
        tk_ok = True
    except Exception:
        tk_ok = False

    py = sys.executable or "python3"
    script = os.path.abspath(__file__)
    cmd = f'{shlex.quote(py)} {shlex.quote(script)} hook'

    settings = {}
    if os.path.exists(SETTINGS):
        try:
            with open(SETTINGS) as f:
                settings = json.load(f)
        except Exception:
            print(f"⚠️  {SETTINGS} 파싱 실패 — 수동 등록이 필요합니다.")
            settings = {}
        shutil.copy(SETTINGS, SETTINGS + ".fleet-bak")

    hooks = settings.setdefault("hooks", {})
    for ev in HOOK_EVENTS:
        arr = hooks.setdefault(ev, [])
        # 기존 fleet hook 제거(경로 변경 대응) 후 새로 등록
        arr[:] = [h for h in arr if "fleet.py" not in json.dumps(h, ensure_ascii=False)]
        arr.append({"hooks": [{"type": "command", "command": cmd}]})

    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    with open(SETTINGS, "w") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)

    print("✅ Claude Code hook 등록 완료:", ", ".join(HOOK_EVENTS))
    print("   command:", cmd)
    if os.path.exists(SETTINGS + ".fleet-bak"):
        print("   백업:", SETTINGS + ".fleet-bak")
    print("✅ tkinter:", "사용 가능" if tk_ok else "❌ 없음 → `brew install python-tk@3.14` (macOS)")
    print()
    print("다음 단계:")
    wrapper = os.path.join(os.path.dirname(script), "fleet")
    print(f"  1) alias 등록:  echo 'alias fleet=\"{wrapper}\"' >> ~/.zshrc && source ~/.zshrc")
    print("  2) 실행:        fleet up   (cmux 사용 시 — 클릭/이동 인가)")
    print("                 fleet      (cmux 없이 단순 모니터)")
    return 0


def cmd_up():
    """뷰어를 cmux 워크스페이스 안에서 실행 — cmux 가 in-tree 클라이언트만 인가하므로
    클릭→탭 이동·🗑 정리·▶시작 등 cmux 제어가 동작하려면 이 방식이 필요."""
    if not os.path.exists(CMUX_BIN):
        print("cmux 미설치 — 직접 실행합니다 (cmux 제어 기능은 비활성).")
        return cmd_view()
    pyexe = sys.executable or "python3"
    script = os.path.abspath(__file__)
    r = _cmux(["new-workspace", "--name", "나뭐하고있더라",
               "--command", f"exec {shlex.quote(pyexe)} {shlex.quote(script)} view"])
    if r.returncode != 0:
        print("cmux 실행 실패:", (r.stderr or "").strip()[:160])
        print("(cmux 탭 안에서 `fleet up` 을 실행했는지 확인하세요)")
        return 1
    print("fleet 뷰어를 cmux 워크스페이스에서 실행했습니다. (클릭/이동 인가 OK)")
    return 0


def cmd_scan():
    cwd = os.getcwd()
    if not _git(cwd, "rev-parse", "--show-toplevel"):
        print("git repo 안에서 실행하세요.")
        return 1
    now = time.time()
    update(lambda st: seed_worktrees(st, cwd, now))
    n = len(_worktrees(cwd))
    print(f"worktree {n}개 등록 완료. `fleet list` 또는 `fleet view` 로 확인.")
    return 0


# ── dismiss (목록에서 숨기기, git 무손상) ───────────────────
def load_dismissed():
    try:
        with open(DISMISSED) as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_dismissed(s):
    try:
        with open(DISMISSED, "w") as f:
            json.dump(sorted(s), f)
    except Exception:
        pass


def dismiss(cwd):
    _dbg(f"[dismiss] cwd={cwd} (cmux 호출 없음)")
    s = load_dismissed()
    s.add(os.path.realpath(cwd))
    save_dismissed(s)
    # state 에서도 즉시 제거
    def mut(state):
        for sid in [k for k, e in state.items()
                    if e.get("cwd") and os.path.realpath(e["cwd"]) == os.path.realpath(cwd)]:
            state.pop(sid, None)
    update(mut)


# ── 계획(todo) 저장소 ───────────────────────────────────────
def load_todos():
    try:
        with open(TODOS) as f:
            return json.load(f)
    except Exception:
        return []


def save_todos(todos):
    os.makedirs(FLEET_DIR, exist_ok=True)
    with open(TODOS_LOCK, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(TODOS, "w") as f:
                json.dump(todos, f, ensure_ascii=False, indent=1)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def add_todo(title, date, repo, branch, mode="default", prompt="",
             isolation="worktree", now=None):
    todos = load_todos()
    todos.append({
        "id": uuid.uuid4().hex[:8], "title": title, "date": date,
        "repo": repo, "branch": branch, "mode": mode, "prompt": prompt,
        "isolation": isolation,        # worktree | branch
        "status": "planned", "created_at": now or time.time(),
    })
    save_todos(todos)


def update_todo(tid, **kw):
    todos = load_todos()
    for t in todos:
        if t["id"] == tid:
            t.update(kw)
    save_todos(todos)


def remove_todo(tid):
    save_todos([t for t in load_todos() if t.get("id") != tid])


def _branch_exists(repo, branch):
    r = subprocess.run(["git", "-C", repo, "show-ref", "--verify", "--quiet",
                        f"refs/heads/{branch}"], capture_output=True)
    return r.returncode == 0


def worktree_path_for(repo, branch):
    base = os.path.basename(repo.rstrip("/"))
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", branch.split("/")[-1] or branch)
    return os.path.join(os.path.dirname(repo.rstrip("/")), f"{base}-{slug}")


def start_todo(t):
    """isolation 에 따라 워크트리 생성 또는 로컬 브랜치 checkout → cmux 새 워크스페이스에서 claude."""
    repo, branch = t["repo"], t["branch"]
    if not os.path.isdir(repo):
        return False, f"repo 경로 없음: {repo}"
    iso = t.get("isolation", "worktree")
    dry = os.environ.get("FLEET_DRYRUN")

    if iso == "branch":
        # 로컬 브랜치: 메인 repo 에서 직접 checkout (작업 디렉토리 공유)
        if _branch_exists(repo, branch):
            cmd = ["git", "-C", repo, "checkout", branch]
        else:
            cmd = ["git", "-C", repo, "checkout", "-b", branch]
        if dry:
            print("DRY checkout:", " ".join(cmd))
        else:
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                return False, "checkout 실패: " + (r.stderr or "").strip()[:120]
        wt = repo
    else:
        # 워크트리: 격리된 디렉토리 생성
        wt = worktree_path_for(repo, branch)
        if not os.path.isdir(wt):
            if _branch_exists(repo, branch):
                cmd = ["git", "-C", repo, "worktree", "add", wt, branch]
            else:
                start = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "origin/main"
                cmd = ["git", "-C", repo, "worktree", "add", "-b", branch, wt, start]
            if dry:
                print("DRY worktree:", " ".join(cmd))
            else:
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0:
                    return False, "worktree 실패: " + (r.stderr or "").strip()[:120]

    parts = ["claude"]
    if t.get("mode") and t["mode"] != "default":
        parts += ["--permission-mode", t["mode"]]
    if t.get("prompt"):
        parts.append(shlex.quote(t["prompt"]))
    launch = ["--id-format", "uuids", "new-workspace",
              "--name", t["title"][:40], "--cwd", wt, "--command", " ".join(parts)]
    ws_ref = None
    if dry:
        print("DRY cmux:", CMUX_BIN, " ".join(launch))
    else:
        if not os.path.exists(CMUX_BIN):
            return False, "cmux 미설치"
        r = _cmux(launch)
        if r.returncode != 0:
            return False, "cmux 실패: " + (r.stderr or "").strip()[:120]
        # 출력은 "OK workspace:30" 형태 → 마지막 토큰(핸들)만 추출
        lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
        ws_ref = lines[-1].split()[-1] if lines else None

    update_todo(t["id"], status="started", worktree=wt, cmux_workspace=ws_ref)
    return True, wt


def live_workspace_ids():
    """현재 cmux 에 존재하는 워크스페이스 UUID 집합. 못 구하면 None(=판단 보류)."""
    if not os.path.exists(CMUX_BIN):
        return None
    try:
        r = _cmux(["--id-format", "uuids", "list-workspaces"])
    except Exception:
        return None
    if r.returncode != 0:
        return None
    ids = set(re.findall(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                         r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}", r.stdout or ""))
    return ids or None


def prune_closed_sessions():
    """cmux 탭이 닫힌(워크스페이스 사라진) 라이브 세션을 state 에서 제거."""
    valid = live_workspace_ids()
    if not valid:
        return

    def mut(state):
        for sid in [k for k, e in state.items()
                    if e.get("source") != "scan" and e.get("cmux_workspace")
                    and e["cmux_workspace"] not in valid]:
            state.pop(sid, None)
    update(mut)


def focus_workspace(ws):
    """cmux 해당 워크스페이스로 전환 + cmux 앱을 앞으로."""
    if not ws:
        return False, "워크스페이스 정보 없음"
    if os.environ.get("FLEET_DRYRUN"):
        print("DRY focus:", ws)
        return True, ws
    if not os.path.exists(CMUX_BIN):
        return False, "cmux 미설치"
    r = _cmux(["select-workspace", "--workspace", ws])
    subprocess.run(["open", "-b", "com.cmuxterm.app"], capture_output=True)
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "Broken pipe" in err or "socket" in err:
            return False, ("cmux 소켓 인가 실패 — 뷰어가 cmux 트리 밖에서 실행 중입니다.\n"
                           "`fleet up` 으로 cmux 안에서 다시 띄워주세요.")
        if "not_found" in err or "not found" in err:
            return False, "이 작업의 cmux 탭이 이미 닫혀 있습니다."
        return False, err[:120]
    return True, ws


def launch_git_tidy(repo):
    """cmux 새 워크스페이스에서 claude 로 /git-tidy 실행 (스킬의 확인 절차 그대로)."""
    if not os.path.isdir(repo):
        return False, f"repo 없음: {repo}"
    launch = ["new-workspace", "--name", "git-tidy",
              "--cwd", repo, "--command", "claude " + shlex.quote("/git-tidy")]
    if os.environ.get("FLEET_DRYRUN"):
        print("DRY git-tidy:", CMUX_BIN, " ".join(launch))
        return True, repo
    if not os.path.exists(CMUX_BIN):
        return False, "cmux 미설치"
    r = _cmux(launch)
    if r.returncode != 0:
        return False, (r.stderr or "").strip()[:120]
    return True, repo


def cmd_clean():
    def mut(state):
        for sid in [s for s, e in state.items() if e.get("status") == "ended"]:
            state.pop(sid, None)
    update(mut)
    print("정리 완료.")
    return 0


# ── view (tkinter 플로팅 창) — Light 테마 + 캘린더 + 플래너 ──
def cmd_view():
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import messagebox

    # Light 테마 (사용자 팔레트: #EBF49F #9AE5E3 #CBE2B1 #D43592)
    BG = "#F4F3EE"
    TXT = "#1b1b1f"
    DIM = "#6b6b73"
    FAINT = "#a6a6ad"
    ACCENT = "#D43592"          # 마젠타 = 강조 (오늘·활성·시작)
    PASTEL = {                   # 카드 배경
        "working": "#CBE2B1", "ready": "#EBF49F",
        "attention": "#F6CFE6", "ended": "#E9E9E5", "plan": "#9AE5E3",
    }
    COLOR = {                    # 상태 점/바
        "working": "#4f9a63", "ready": "#9a8f1c",
        "attention": "#D43592", "ended": "#9a9aa0",
    }
    LABEL = {"working": "작업중", "ready": "대기", "attention": "개입필요", "ended": "완료"}
    TONE = {"muted": "#7a869c", "ok": "#3f9d5b", "info": "#2f7fb5",
            "warn": "#a8791c", "bad": "#D43592", "done": "#8a8a90"}
    MODE = {"plan": ("PLAN", "#2f7fb5"), "acceptEdits": ("EDIT", "#3f9d5b"),
            "bypassPermissions": ("AUTO", "#a8791c"), "default": ("ASK", "#6b6b73")}

    threading.Thread(target=_phase_worker, daemon=True).start()

    root = tk.Tk()
    root.title("나뭐하고있더라,,")
    root.configure(bg=BG)
    root.attributes("-topmost", True)
    root.geometry("390x660+60+60")
    root.minsize(350, 320)

    f_title = tkfont.Font(family="SF Pro Text", size=12, weight="bold")
    f_sub = tkfont.Font(family="SF Mono", size=10)
    f_body = tkfont.Font(family="SF Pro Text", size=10)
    f_time = tkfont.Font(family="SF Mono", size=9)
    f_head = tkfont.Font(family="SF Pro Display", size=16, weight="bold")
    f_day = tkfont.Font(family="SF Pro Text", size=9)
    f_dnum = tkfont.Font(family="SF Pro Display", size=13, weight="bold")
    f_btn = tkfont.Font(family="SF Pro Text", size=10, weight="bold")

    time_labels = []      # (widget, ts) — 깜빡임 없이 시간만 제자리 갱신
    actions = {}          # build/force 전방 참조용

    ui = dict(BG=BG, TXT=TXT, DIM=DIM, FAINT=FAINT, ACCENT=ACCENT,
              PASTEL=PASTEL, COLOR=COLOR, LABEL=LABEL, TONE=TONE, MODE=MODE,
              f_title=f_title, f_sub=f_sub, f_body=f_body, f_time=f_time, f_btn=f_btn,
              reg_time=lambda w, ts: time_labels.append((w, ts)))

    today = datetime.date.today()
    sel = {"date": today.isoformat()}

    def default_repo():
        for e in read_state().values():
            if not e.get("is_worktree") and e.get("repo_root"):
                return e["repo_root"]
            if not e.get("is_worktree") and e.get("top"):
                return e["top"]
        cand = os.path.expanduser("~/scene")
        return cand if os.path.isdir(cand) else os.getcwd()

    # ── 고정 헤더 ──────────────────────────────────────────
    header = tk.Frame(root, bg=BG)
    header.pack(fill="x", padx=16, pady=(12, 2))
    sel_d0 = datetime.date.fromisoformat(sel["date"])
    hl = tk.Label(header, text="나뭐하고있더라,,", fg=TXT, bg=BG, font=f_head)
    hl.pack(side="left")
    date_lbl = tk.Label(header, text=today.strftime("%d %b"), fg=DIM, bg=BG, font=f_body)
    date_lbl.pack(side="left", padx=(8, 0))
    pin_state = {"on": True}

    def toggle_pin():
        pin_state["on"] = not pin_state["on"]
        root.attributes("-topmost", pin_state["on"])
        pin_btn.config(fg=ACCENT if pin_state["on"] else FAINT)

    pin_btn = tk.Label(header, text="📌", fg=ACCENT, bg=BG, font=f_time, cursor="hand2")
    pin_btn.pack(side="right")
    pin_btn.bind("<Button-1>", lambda e: toggle_pin())

    # ── 고정 주간 캘린더 ───────────────────────────────────
    cal = tk.Frame(root, bg=BG)
    cal.pack(fill="x", padx=12, pady=(8, 6))
    monday = today - datetime.timedelta(days=today.weekday())
    wlabels = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    daycells = {}

    def select_day(diso):
        sel["date"] = diso
        actions["force"]()

    for i in range(7):
        d = monday + datetime.timedelta(days=i)
        diso = d.isoformat()
        cell = tk.Frame(cal, bg=BG)
        cell.pack(side="left", expand=True, fill="x")
        wd = tk.Label(cell, text=wlabels[i], bg=BG, fg=FAINT, font=f_day)
        wd.pack()
        num = tk.Label(cell, text=str(d.day), bg=BG, fg=TXT, font=f_dnum, width=2)
        num.pack(pady=(2, 2))
        for w in (cell, wd, num):
            w.config(cursor="hand2")
            w.bind("<Button-1>", lambda e, x=diso: select_day(x))
        daycells[diso] = (wd, num, d == today)

    def restyle_cal():
        for diso, (wd, num, istoday) in daycells.items():
            if diso == sel["date"]:
                num.config(bg=ACCENT, fg="#ffffff")
            elif istoday:
                num.config(bg="#F6CFE6", fg=ACCENT)
            else:
                num.config(bg=BG, fg=TXT)
            n = sum(1 for t in load_todos()
                    if t.get("date") == diso and t.get("status") != "started")
            wd.config(fg=ACCENT if n else FAINT)

    # ── 스크롤 본문 ────────────────────────────────────────
    canvas = tk.Canvas(root, bg=BG, highlightthickness=0)
    sb = tk.Scrollbar(root, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=(0, 10))
    bodywrap = tk.Frame(canvas, bg=BG)
    win = canvas.create_window((0, 0), window=bodywrap, anchor="nw")
    bodywrap.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))

    def _vert_delta(e):
        d = getattr(e, "delta", 0) or 0
        # TouchpadScroll(type 39): delta = (dy<<16)|dx, 각 16비트 signed. 세로는 상위 16비트.
        if getattr(e, "type", None) and str(e.type) == "39":
            dy = (d >> 16) & 0xFFFF
            if dy >= 0x8000:
                dy -= 0x10000
            return dy
        return d                      # 일반 MouseWheel: 그대로 signed

    def on_wheel(e):
        dy = _vert_delta(e)
        if dy:
            canvas.yview_scroll(1 if dy > 0 else -1, "units")
        return "break"
    # Tk 9.0/macOS: 일반 마우스 휠은 <MouseWheel>, 트랙패드는 <TouchpadScroll>(type 39)
    for seq in ("<MouseWheel>", "<TouchpadScroll>", "<Shift-MouseWheel>"):
        try:
            canvas.bind_all(seq, on_wheel)
        except Exception as ex:
            _dbg(f"[wheel] bind {seq} 실패: {ex}")
    canvas.bind_all("<Button-4>", lambda e: canvas.yview_scroll(-1, "units"))
    canvas.bind_all("<Button-5>", lambda e: canvas.yview_scroll(1, "units"))

    rows = []

    def clear_rows():
        for r in rows:
            r.destroy()
        rows.clear()

    # ── 액션 ───────────────────────────────────────────────
    def do_start(t):
        def work():
            ok, info = start_todo(t)
            root.after(0, lambda: actions["force"]() if ok else
                       messagebox.showerror("시작 실패", str(info)))
        threading.Thread(target=work, daemon=True).start()

    def do_del_todo(tid):
        remove_todo(tid)
        actions["force"]()

    def do_dismiss(cwd):
        dismiss(cwd)
        actions["force"]()

    def do_tidy(repo):
        if not messagebox.askyesno(
                "git-tidy", f"cmux 새 창에서 /git-tidy 실행할까요?\n({repo})\n"
                "머지 확인된 worktree·브랜치만 안전 정리됩니다."):
            return
        ok, info = launch_git_tidy(repo)
        if not ok:
            messagebox.showerror("git-tidy", str(info))

    def do_focus(ws):
        ok, info = focus_workspace(ws)
        if not ok:
            messagebox.showinfo("이동 불가", str(info))

    def open_add(diso):
        w = tk.Toplevel(root)
        w.title("할 일 추가")
        w.configure(bg="#ffffff")
        w.attributes("-topmost", True)
        w.geometry("340x500")

        def field(lbl):
            tk.Label(w, text=lbl, bg="#ffffff", fg=DIM, font=f_body,
                     anchor="w").pack(fill="x", padx=14, pady=(10, 1))

        field("제목")
        e_title = tk.Entry(w, font=f_body)
        e_title.pack(fill="x", padx=14)
        field("브랜치 (예: c/feed-grid-gap)")
        e_branch = tk.Entry(w, font=f_body)
        e_branch.pack(fill="x", padx=14)
        field("repo (기준 저장소)")
        e_repo = tk.Entry(w, font=f_body)
        e_repo.insert(0, default_repo())
        e_repo.pack(fill="x", padx=14)
        field("작업 공간")
        iso_var = tk.StringVar(value="worktree")
        irow = tk.Frame(w, bg="#ffffff")
        irow.pack(fill="x", padx=12)
        tk.Radiobutton(irow, text="워크트리 (격리)", variable=iso_var, value="worktree",
                       bg="#ffffff", font=f_body).pack(side="left")
        tk.Radiobutton(irow, text="로컬 브랜치 (checkout)", variable=iso_var, value="branch",
                       bg="#ffffff", font=f_body).pack(side="left")
        field("모드")
        mode_var = tk.StringVar(value="default")
        tk.OptionMenu(w, mode_var, "default", "plan", "acceptEdits",
                      "bypassPermissions").pack(fill="x", padx=14)
        field("날짜")
        date_var = tk.StringVar(value=diso)
        drow = tk.Frame(w, bg="#ffffff")
        drow.pack(fill="x", padx=12)
        for lab, dv in [("오늘", today.isoformat()),
                        ("내일", (today + datetime.timedelta(days=1)).isoformat())]:
            tk.Radiobutton(drow, text=lab, variable=date_var, value=dv,
                           bg="#ffffff", font=f_body).pack(side="left")
        field("초기 프롬프트 (선택)")
        e_prompt = tk.Text(w, height=3, font=f_body)
        e_prompt.pack(fill="x", padx=14)

        def save():
            title = e_title.get().strip()
            branch = e_branch.get().strip()
            repo = e_repo.get().strip()
            if not title or not branch:
                messagebox.showwarning("필수", "제목과 브랜치는 필수입니다.")
                return
            add_todo(title, date_var.get(), repo, branch, mode_var.get(),
                     e_prompt.get("1.0", "end").strip(), iso_var.get())
            w.destroy()
            actions["force"]()

        tk.Button(w, text="추가", command=save).pack(pady=12)

    def build():
        restyle_cal()
        clear_rows()
        time_labels.clear()
        body = bodywrap
        diso = sel["date"]
        tomorrow = (today + datetime.timedelta(days=1)).isoformat()
        dlabel = "오늘" if diso == today.isoformat() else ("내일" if diso == tomorrow else diso)

        # 계획(할 일) 섹션 헤더 + 추가 버튼
        h = tk.Frame(body, bg=BG)
        h.pack(fill="x", padx=4, pady=(4, 2))
        rows.append(h)
        tk.Label(h, text=f"할 일 · {dlabel}", bg=BG, fg=DIM, font=f_btn).pack(side="left")
        addb = tk.Label(h, text="＋ 추가", bg=ACCENT, fg="#ffffff", font=f_btn,
                        padx=8, pady=1, cursor="hand2")
        addb.pack(side="right")
        addb.bind("<Button-1>", lambda e: open_add(diso))

        todos = [t for t in load_todos() if t.get("date") == diso]
        todos.sort(key=lambda t: (t.get("status") == "started", t.get("created_at", 0)))
        if not todos:
            empty = tk.Label(body, text="이 날 계획 없음 · ＋추가로 새 작업 만들기",
                             bg=BG, fg=FAINT, font=f_body, anchor="w")
            empty.pack(fill="x", padx=8, pady=4)
            rows.append(empty)
        for t in todos:
            rows.append(_todo_card(body, t, ui, do_start, do_del_todo, do_focus))

        # 라이브 세션 섹션
        items = sorted_entries(read_state())
        active = sum(1 for e in items if e.get("status") in ("working", "attention"))
        sh = tk.Label(body, text=f"세션 · {len(items)}개 · {active} 작업중",
                      bg=BG, fg=DIM, font=f_btn, anchor="w")
        sh.pack(fill="x", padx=4, pady=(10, 2))
        rows.append(sh)
        if not items:
            empty = tk.Label(body, text="활성 세션 없음 · `fleet scan` 으로 worktree 등록",
                             bg=BG, fg=FAINT, font=f_body, anchor="w")
            empty.pack(fill="x", padx=8, pady=4)
            rows.append(empty)
        else:
            now = time.time()
            for e in items:
                rows.append(_card(body, e, now, ui, do_dismiss, do_tidy, do_focus))

    def snapshot():
        """깜빡임 방지용: 시각(time) 제외, 의미 있는 상태만 해시."""
        sig = [sel["date"]]
        for t in sorted(load_todos(), key=lambda x: x.get("id", "")):
            if t.get("date") == sel["date"]:
                sig.append(("t", t.get("id"), t.get("status"), t.get("title"),
                            t.get("branch"), t.get("cmux_workspace")))
        for e in sorted_entries(read_state()):
            ph = phase_for(e.get("cwd")) or {}
            pr = task_progress(e.get("task_list_id")) or {}
            sig.append(("s", e.get("cwd"), e.get("status"), e.get("title"),
                        e.get("branch"), e.get("mode"), e.get("cmux_workspace"),
                        ph.get("key"), ph.get("label"), ph.get("detail"),
                        pr.get("done"), pr.get("total"), pr.get("current"),
                        e.get("last_prompt"), e.get("note")))
        return tuple(sig)

    last_sig = {"v": None}

    def rebuild_keep_scroll():
        # 다시 그려도 스크롤 위치 보존 (작업 중 카드가 자주 갱신돼 0 으로 튀는 것 방지)
        frac = canvas.yview()[0]
        build()
        canvas.update_idletasks()
        canvas.yview_moveto(frac)

    def force():
        rebuild_keep_scroll()
        last_sig["v"] = snapshot()

    def poll():
        sig = snapshot()
        if sig != last_sig["v"]:
            last_sig["v"] = sig
            rebuild_keep_scroll()
        else:
            now = time.time()                # 변화 없으면 시간 텍스트만 제자리 갱신
            for w, ts in time_labels:
                try:
                    w.config(text=rel_time(ts, now))
                except Exception:
                    pass
        root.after(2500, poll)

    actions["force"] = force
    force()
    poll()
    root.mainloop()


def _todo_card(parent, t, ui, on_start, on_del, on_focus):
    """계획(아직 시작 안 한 할 일) 카드 — ▶시작하기 / ✕삭제 / 시작됨이면 ↗이동."""
    import tkinter as tk

    PASTEL, TXT, DIM, ACCENT = ui["PASTEL"], ui["TXT"], ui["DIM"], ui["ACCENT"]
    COLOR, MODE = ui["COLOR"], ui["MODE"]
    f_title, f_sub, f_body, f_time, f_btn = (ui["f_title"], ui["f_sub"],
                                             ui["f_body"], ui["f_time"], ui["f_btn"])
    started = t.get("status") == "started"
    bg = PASTEL["ended"] if started else PASTEL["plan"]

    card = tk.Frame(parent, bg=bg)
    card.pack(fill="x", pady=3, padx=2)
    inner = tk.Frame(card, bg=bg)
    inner.pack(fill="both", expand=True, padx=11, pady=8)

    head = tk.Frame(inner, bg=bg)
    head.pack(fill="x")
    mode = t.get("mode")
    if mode and mode in MODE:
        mt, mc = MODE[mode]
        tk.Label(head, text=mt, fg=mc, bg=bg, font=f_time).pack(side="left", padx=(0, 6))
    tk.Label(head, text=t.get("title", "?"), fg=TXT, bg=bg, font=f_title,
             anchor="w", justify="left", wraplength=240).pack(side="left", fill="x")
    x = tk.Label(head, text="✕", fg=DIM, bg=bg, font=f_btn, cursor="hand2")
    x.pack(side="right")
    x.bind("<Button-1>", lambda e: on_del(t["id"]))

    if t.get("branch"):
        iso = "⑂ worktree" if t.get("isolation", "worktree") == "worktree" else "⌥ branch"
        tk.Label(inner, text=f"{t['branch']}   {iso}", fg=DIM, bg=bg, font=f_sub,
                 anchor="w").pack(fill="x", pady=(2, 0))
    if t.get("prompt"):
        tk.Label(inner, text="▸ " + t["prompt"], fg=DIM, bg=bg, font=f_body,
                 anchor="w", justify="left", wraplength=260).pack(fill="x", pady=(2, 0))

    if started:
        ws = t.get("cmux_workspace")
        srow = tk.Frame(inner, bg=bg)
        srow.pack(fill="x", pady=(5, 0))
        tk.Label(srow, text="● 시작됨 → " + os.path.basename(t.get("worktree", "")),
                 fg=COLOR["working"], bg=bg, font=f_time, anchor="w").pack(side="left")
        if ws:
            go = tk.Label(srow, text="↗ 이동", fg=ACCENT, bg=bg, font=f_time, cursor="hand2")
            go.pack(side="right")
            go.bind("<Button-1>", lambda e: on_focus(ws))
    else:
        b = tk.Label(inner, text="▶ 시작하기", bg=ACCENT, fg="#ffffff", font=f_btn,
                     padx=12, pady=3, cursor="hand2")
        b.pack(anchor="w", pady=(7, 0))
        b.bind("<Button-1>", lambda e: on_start(t))
    return card


def _card(parent, e, now, ui, on_dismiss, on_tidy, on_focus):
    """라이브 세션 카드: [모드] 제목 / 위치·단계 / 진행률 / 지금 / ↗이동·✕숨김·🗑정리."""
    import tkinter as tk

    PASTEL, TXT, DIM, FAINT = ui["PASTEL"], ui["TXT"], ui["DIM"], ui["FAINT"]
    COLOR, LABEL, TONE, MODE, ACCENT = (ui["COLOR"], ui["LABEL"], ui["TONE"],
                                        ui["MODE"], ui["ACCENT"])
    f_title, f_sub, f_body, f_time = ui["f_title"], ui["f_sub"], ui["f_body"], ui["f_time"]

    status = e.get("status", "ready")
    bg = PASTEL.get(status, PASTEL["ready"])
    accent = COLOR.get(status, "#9a9aa0")
    ended = status == "ended"
    ph = phase_for(e.get("cwd"))
    tone_c = TONE.get(ph["tone"], DIM) if ph else accent

    card = tk.Frame(parent, bg=bg)
    card.pack(fill="x", pady=3, padx=2)
    tk.Frame(card, bg=accent, width=4).pack(side="left", fill="y")
    inner = tk.Frame(card, bg=bg)
    inner.pack(side="left", fill="both", expand=True, padx=10, pady=7)

    # 1행: [모드] 제목 + 우측 ✕(숨기기)·🗑(정리)
    head = tk.Frame(inner, bg=bg)
    head.pack(fill="x")
    mode = e.get("mode")
    if mode and mode in MODE:
        mtxt, mcol = MODE[mode]
        tk.Label(head, text=mtxt, fg=mcol, bg=bg, font=f_time).pack(side="left", padx=(0, 6))
    title = (ph and ph.get("title")) or e.get("title") or e.get("project", "?")
    ws = e.get("cmux_workspace")
    tlbl = tk.Label(head, text=title, fg=DIM if ended else TXT, bg=bg, font=f_title,
                    anchor="w", justify="left", wraplength=210)
    tlbl.pack(side="left", fill="x")
    repo = e.get("repo_root") or e.get("top") or e.get("cwd")
    tidy = tk.Label(head, text="🗑", fg=DIM, bg=bg, font=f_time, cursor="hand2")
    tidy.pack(side="right", padx=(4, 0))
    tidy.bind("<Button-1>", lambda ev: on_tidy(repo))
    xb = tk.Label(head, text="✕", fg=DIM, bg=bg, font=f_title, cursor="hand2")
    xb.pack(side="right", padx=(4, 0))
    xb.bind("<Button-1>", lambda ev: on_dismiss(e.get("cwd")))
    if ws:                                   # cmux 탭으로 이동
        go = tk.Label(head, text="↗", fg=ACCENT, bg=bg, font=f_title, cursor="hand2")
        go.pack(side="right", padx=(4, 0))

    # 2행: 위치 / 단계칩·시간
    meta = tk.Frame(inner, bg=bg)
    meta.pack(fill="x", pady=(2, 0))
    loc = e.get("project", "?") + (" ⑂" if e.get("is_worktree") else "")
    if e.get("branch"):
        loc += "  " + e["branch"]
    tk.Label(meta, text=loc, fg=DIM, bg=bg, font=f_sub, anchor="w").pack(side="left")
    tlab = tk.Label(meta, text=rel_time(e.get("updated_at"), now), fg=FAINT, bg=bg,
                    font=f_time)
    tlab.pack(side="right")
    if ui.get("reg_time"):
        ui["reg_time"](tlab, e.get("updated_at"))
    chip_txt = ph["label"] if ph else LABEL.get(status, status)
    tk.Label(meta, text=f"● {chip_txt}", fg=tone_c, bg=bg,
             font=f_time).pack(side="right", padx=(0, 8))

    # 3행: 파이프라인 스텝퍼
    if ph:
        idx = PHASE_IDX.get(ph["key"], 0)
        marks = []
        for i, name in enumerate(PHASE_STEPS):
            dot = "◉" if i == idx else ("●" if i < idx else "○")
            marks.append(f"{name}{dot}")
        srow = tk.Frame(inner, bg=bg)
        srow.pack(fill="x", pady=(3, 0))
        tk.Label(srow, text="─".join(marks), fg=tone_c, bg=bg, font=f_time,
                 anchor="w").pack(side="left")
        if ph.get("detail"):
            tk.Label(srow, text=ph["detail"], fg=FAINT, bg=bg,
                     font=f_time).pack(side="right")

    # 4행: Task 진행률 바
    prog = task_progress(e.get("task_list_id"))
    if prog and prog["total"]:
        seg = 12
        filled = round(seg * prog["done"] / prog["total"])
        bar = "▰" * filled + "▱" * (seg - filled)
        prow = tk.Frame(inner, bg=bg)
        prow.pack(fill="x", pady=(3, 0))
        tk.Label(prow, text=bar, fg=tone_c if not ended else DIM, bg=bg,
                 font=f_time).pack(side="left")
        pct = int(100 * prog["done"] / prog["total"])
        tk.Label(prow, text=f"{prog['done']}/{prog['total']} · {pct}%", fg=DIM,
                 bg=bg, font=f_time).pack(side="left", padx=(6, 0))

    # 5행: 지금 하는 일
    if status == "attention":
        sub = e.get("note")
    elif prog and prog.get("current"):
        sub = prog["current"]
    else:
        sub = e.get("last_prompt")
    if sub:
        tk.Label(inner, text="▸ " + sub, fg=DIM, bg=bg, font=f_body, anchor="w",
                 justify="left", wraplength=270).pack(fill="x", pady=(3, 0))

    # cmux 워크스페이스가 있으면 카드 전체를 클릭 가능하게 (✕·🗑 제외)
    if ws:
        skip = {xb, tidy}

        def bind_focus(wdg):
            if wdg not in skip:
                wdg.config(cursor="hand2")
                wdg.bind("<Button-1>", lambda ev: on_focus(ws))
            for c in wdg.winfo_children():
                bind_focus(c)
        bind_focus(card)

    return card


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "view"
    if cmd == "hook":
        sys.exit(cmd_hook())
    elif cmd == "view":
        sys.exit(cmd_view() or 0)
    elif cmd == "list":
        sys.exit(cmd_list())
    elif cmd == "install":
        sys.exit(cmd_install())
    elif cmd == "up":
        sys.exit(cmd_up())
    elif cmd == "scan":
        sys.exit(cmd_scan())
    elif cmd == "clean":
        sys.exit(cmd_clean())
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        print("usage: fleet.py [up|view|list|scan|clean|hook]", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
