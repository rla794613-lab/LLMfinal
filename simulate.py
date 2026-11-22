"""AI 10명만으로 게임을 돌리고 로그를 남깁니다 (사람은 관전만).

사용법
  python simulate.py                          한 판, 진행 상황을 터미널에 보여 줌
  python simulate.py --games 5 --tag v1       5판을 돌려 logs/eval/v1/ 에 저장 (평가용)
  python simulate.py --games 20 --mock        LLM 없이 규칙만 빠르게 확인
  python simulate.py --games 4 --parallel 2   2판씩 동시에 (API 한도가 넉넉할 때만)

평가는 python evaluate.py 로 합니다. (태그별로 묶어서 비교)
"""
import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import server  # .env 읽기와 설정값을 그대로 씀 (서버는 켜지지 않음)
from engine import LOG_DIR, Game
from llm import LLMClient

ap = argparse.ArgumentParser(description="AI끼리 마피아 게임 돌리기")
ap.add_argument("--games", type=int, default=1, help="돌릴 판 수")
ap.add_argument("--tag", default=None, help="실험 이름. 주면 logs/eval/<tag>/ 에 저장")
ap.add_argument("--mock", action="store_true", help="LLM 없이 무작위로 (규칙 확인용)")
ap.add_argument("--parallel", type=int, default=1, help="동시에 돌릴 판 수")
ap.add_argument("--seed", type=int, default=None, help="첫 판의 시드 (배역 고정용, 판마다 +1)")
ap.add_argument("--quiet", action="store_true", help="한 판일 때도 진행 상황을 출력하지 않음")
args = ap.parse_args()

backend = "mock" if args.mock else server.BACKEND
tag = args.tag or ("mock" if args.mock else None)
log_dir = LOG_DIR / "eval" / tag if tag else LOG_DIR
show_live = args.games == 1 and args.parallel == 1 and not args.quiet


def run_one(i):
    llm = LLMClient(backend, server.MODEL if backend != "mock" else None,
                    reasoning_effort=server.REASONING, verbose=show_live)
    seed = None if args.seed is None else args.seed + i
    game = Game(llm, "관전자", seed=seed, discussion_turns=server.TURNS, discussion_seconds=server.SECONDS,
                vote_seconds=server.VOTE_SECONDS, discussion_memory=server.MEMORY, spectator=True)
    game.tag, game.log_dir = tag, log_dir
    if show_live:
        print("모델 순서:", " → ".join(llm.chain))
        print("배역:", ", ".join(f"{p.name}({p.role})" for p in game.players), "\n")
    t0 = time.time()
    game.start()
    shown = 0
    while game.thread.is_alive() or (show_live and shown < len(game.feed)):
        while show_live and shown < len(game.feed):
            e = game.feed[shown]
            shown += 1
            who = f"{e['actor']}: " if e.get("actor") and e["kind"] in ("speech", "mafia") else ""
            if e["kind"] == "vote":
                who = f"{e.get('actor')} → {e.get('target') or '기권'} : "
            secret = " (비밀)" if e["to"] is not None else ""
            print(f"[{e['kind']}{secret}] {who}{e['text']}", flush=True)
        time.sleep(0.5)
    winner = game.result["winner"] if game.result else "-"
    print(f"[{i + 1}/{args.games}] {game.status}  승리: {winner}  {game.day_no}일차  "
          f"호출 {llm.calls}회(예비로 넘김 {llm.overflow_calls})  토큰 {llm.tokens_in + llm.tokens_out:,}  "
          f"{time.time() - t0:.0f}초" + (f"  오류: {game.error}" if game.error else ""), flush=True)
    return game.status


t_all = time.time()
print(f"{args.games}판 시작 (백엔드 {backend}, 태그 {tag or '없음'}, 저장 위치 {log_dir})", flush=True)
with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as ex:
    statuses = list(ex.map(run_one, range(args.games)))
print(f"\n끝: {statuses.count('finished')}/{args.games}판 완료, 총 {time.time() - t_all:.0f}초")
print("평가: python evaluate.py" + (f" --tags {tag}" if tag else ""))
sys.exit(0 if statuses.count("finished") == args.games else 1)
