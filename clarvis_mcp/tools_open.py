"""Open tools: list_projects, open_session, open_window, run_plan. Each acting call writes one audit line."""
import os

from clarvis_mcp import allow, audit, projects, sessions, tmux
from clarvis_mcp.errors import ClarvisError

DEFAULT_PROMPT = "Run the plan at {plan}"


def list_projects() -> list[dict]:
    return projects.listing()


async def _audited(tool: str, args: dict, body) -> dict:
    audit.ensure_writable()
    tab = None
    try:
        result = await body(args)
        tab = result["tab"]
    except ClarvisError as e:
        audit.record(tool, getattr(e, "tab", None), args, {"refused": str(e)})
        raise
    audit.record(tool, tab, args, result)
    return result


def _settings(args: dict) -> tuple[dict, str | None, str | None, str | None]:
    p = projects.resolve(args["project"])
    return p, args["mode"] or p["mode"], args["model"] or p["model"], args["effort"] or p["effort"]


async def open_session(project: str, name: str, mode: str | None = None, model: str | None = None,
                       effort: str | None = None) -> dict:
    async def body(args):
        p, m, mo, ef = _settings(args)
        allow.check_dir(p["path"], "project directory")
        w = await sessions.start_session(p["path"], name, m, mo, ef)
        return {"tab": w.index, "name": w.name, "dir": p["path"]}
    return await _audited("open_session", {"project": project, "name": name, "mode": mode,
                                           "model": model, "effort": effort}, body)


async def open_window(dir: str, name: str) -> dict:
    async def body(args):
        sessions.check_name(name)
        if not isinstance(dir, str) or not os.path.isdir(dir):
            raise ClarvisError(f"directory {dir!r} does not exist")
        allow.check_dir(dir)
        w = await tmux.new_window(name, cwd=dir)
        return {"tab": w.index, "name": w.name, "dir": dir}
    return await _audited("open_window", {"dir": dir, "name": name}, body)


async def run_plan(project: str, plan_path: str, mode: str | None = None, model: str | None = None,
                   effort: str | None = None, prompt: str | None = None) -> dict:
    async def body(args):
        if not isinstance(plan_path, str) or not os.path.isfile(plan_path):
            raise ClarvisError(f"plan file {plan_path!r} does not exist or is not a file")
        p, m, mo, ef = _settings(args)
        allow.check_dir(p["path"], "project directory")
        allow.check_dir(plan_path, "plan file")
        sessions.check_options(m, mo, ef)
        sessions.check_name(args["name"])
        text = (prompt or p["prompt"] or DEFAULT_PROMPT).replace("{plan}", plan_path)
        w = await sessions.start_session(p["path"], args["name"], m, mo, ef)
        lines = ([f"/model {mo}"] if mo else []) + ([f"/effort {ef}"] if ef else []) + [text]
        try:
            await sessions.send_startup(w, lines)
        except ClarvisError as e:
            e.tab = w.index
            raise
        return {"tab": w.index, "name": w.name, "dir": p["path"]}
    name = os.path.basename(os.path.splitext(str(plan_path))[0]) or "plan"
    return await _audited("run_plan", {"project": project, "plan_path": plan_path, "mode": mode,
                                       "model": model, "effort": effort, "prompt": prompt, "name": name}, body)
