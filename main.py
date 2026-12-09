"""用法:
  python main.py "给 utils.py 写单元测试"              # 单任务，自动路由
  python main.py "总结这篇文章" --to deepseek           # 指定 harness
  python main.py "调研 X 并写 demo 和报告" --plan        # 拆解成子任务并行执行
  python main.py serve                                  # Web 控制台 + REST API（/api/*）
"""
import argparse, asyncio, logging
from core.orchestrator import Orchestrator, load_config
from core.planner import Planner
from core.models import Task

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

async def once(prompt, to, notes, plan, team=False):
    cfg = load_config()
    o = Orchestrator(cfg)
    await o.start()
    if team:
        from core.team import TeamRunner
        run = await TeamRunner(o, cfg.get("team") or {}).run(prompt)
        for t in run.tasks.values():
            print(f"  {t.status:8} {t.id} [{t.harness}] role={t.role} rounds={t.rounds} {t.prompt[:40]}")
        v = (run.audit or {}).get("verdict")
        print(f"\n审计: {v}（{(run.audit or {}).get('harness')}）· 成本 ¥{run.total_cost:.4f} · 报告 plans/{run.id}.md")
        print(f"\n=== 团队交付 ===\n{run.final}")
    elif plan:
        p = await Planner(o).run(prompt)
        for s in p.subtasks.values():
            print(f"  {s.status:8} {s.id} [{s.harness}] {s.prompt[:50]}")
        if p.final is None:
            # P2-08：规划/汇总失败时 final 可能是 None，旧代码直接取 .output 抛 AttributeError
            print(f"\n=== 最终结果（已写入 plans/{p.id}.md）===\n（没有生成最终结果：子任务全部失败或被跳过）")
        else:
            print(f"\n=== 最终结果（已写入 plans/{p.id}.md）===\n{p.final.output or p.final.error}")
    else:
        tid = await o.submit(Task(prompt=prompt, harness=to, context_notes=notes))
        await o.queue.join()
        r = o.results.get(tid)
        if r is None:
            # P2-08：旧代码 o.results[tid] 直接下标；worker 崩溃/任务被取消时这里 KeyError，
            # 把真正的失败原因盖掉了。改为如实报告 job 里的错误。
            j = o.jobs.get(tid) or {}
            print(f"\n[任务失败] {j.get('error') or '没有产生结果（执行中异常/被取消，详见日志）'}")
        else:
            u = r.usage or {}
            print(f"\n[{r.harness}] ok={r.ok} {r.seconds:.1f}s  tokens "
                  f"{u.get('input',0)+u.get('cached',0)}→{u.get('output',0)}"
                  f"{'(估算)' if u.get('estimated') else ''}  ¥{r.cost:.4f}\n{r.output or r.error}")
    await o.close()

def serve():
    from core.console import serve as serve_console   # 延迟导入：命令行模式不需要装 fastapi
    serve_console(load_config())

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt")
    ap.add_argument("--to")
    ap.add_argument("--plan", action="store_true", help="先拆解成子任务再并行执行")
    ap.add_argument("--team", action="store_true", help="团队模式：指挥官拆解 → 分派 → 审计 → 交付")
    ap.add_argument("--note", action="append", default=[], help="注入的 Vault 笔记路径")
    a = ap.parse_args()
    from core.stdio import utf8_stdio
    utf8_stdio()
    serve() if a.prompt == "serve" else asyncio.run(once(a.prompt, a.to, a.note, a.plan, a.team))
