# 나뭐하고있더라,, (fleet)

여러 터미널/워크트리에서 도는 Claude Code 세션을 always-on-top 플로팅 창에서 보고,
오늘/내일 할 일을 계획해 한 번에 시작까지 하는 macOS 로컬 투두/모니터 앱.

- 라이브 세션: 모드(auto/plan/edit) · 요약 제목 · 워크트리/브랜치 · 워크플로우 단계
  (계획→착수→PR→리뷰→CI→배포) · Claude Task 진행률 · 지금 하는 일
- 주간 캘린더 + 할 일 추가(워크트리/로컬 브랜치 선택) + ▶시작하기(cmux 새 창에서 claude)
- 카드 클릭 → 그 작업의 cmux 탭으로 이동 · ✕ 숨기기 · 🗑 git-tidy 정리

## 요구 사항
- macOS, Python 3 + **tkinter** (`brew install python-tk@3.14`)
- `gh` (워크플로우 단계 판별), [cmux](https://cmux.io) (탭 이동·시작하기·정리 — 선택)

## 설치 (받는 사람)
```bash
git clone <repo-url> ~/fleet          # 원하는 위치
cd ~/fleet
python3 fleet.py install              # Claude Code hook 등록 + tkinter 확인 + 안내
echo 'alias fleet="'"$PWD"'/fleet"' >> ~/.zshrc && source ~/.zshrc
fleet up                              # 실행 (cmux 안에서 — 클릭/이동 인가)
```
`install` 은 `~/.claude/settings.json` 에 5개 hook(SessionStart/UserPromptSubmit/Stop/
Notification/SessionEnd)을 등록(기존 백업 `.fleet-bak`). 런타임 데이터는
`~/.claude/fleet/` 에 사용자별로 생성된다(공유 안 됨).

## 사용
```bash
fleet up        # ★ cmux 워크스페이스 안에서 실행 (클릭→탭 이동·🗑·▶시작 인가)
fleet           # 단순 실행 (cmux 제어 없이 모니터만)
fleet list      # 터미널 출력
fleet scan      # 현재 repo 의 worktree 등록 (이미 떠 있는 작업)
fleet clean     # 완료 세션 정리
```

## ⚠️ cmux 제어는 in-tree 에서만
cmux 는 **자기 프로세스 트리 안의 클라이언트만** 소켓을 인가한다. 뷰어를 `nohup ... &`
로 띄우면 launchd 로 reparent 되어 트리 밖이 되고, 클릭/정리 시
`Failed to write to socket (Broken pipe, errno 32)` 가 난다 → 반드시 **`fleet up`**.

## 동작 원리
1. Claude Code hook 이 세션 이벤트마다 `~/.claude/fleet/state.json` 갱신 (cwd→git 메타,
   cmux 워크스페이스 ID, 모드, 첫 프롬프트 캡처)
2. 뷰어가 변화 감지 시에만 다시 그림(깜빡임 방지) + 백그라운드로 gh/git 단계 판별·worktree 재스캔
3. ▶시작하기 = (워크트리면 `git worktree add` / 브랜치면 `git checkout -b`) → `cmux
   new-workspace --command "claude ..."` → 그 claude 가 hook 으로 라이브 목록에 자동 등장

## 런타임 데이터 (git 제외)
`state.json` `todos.json` `dismissed.json` `*.lock` — `.gitignore` 처리됨.
