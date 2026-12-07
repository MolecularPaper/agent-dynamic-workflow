#!/usr/bin/env python3
"""The visual check of the merge gate: a model looks at the pictures the program rendered and compares them
with what the plan says must be on the screen.

The organization of the third test run tested its renderer with "the picture is not blank", and so did this
gate. The renderer drew triangles across the frame where a tile map belonged, every test passed, every review
approved, and the milestone would have been merged: its goal said "tiles and buildings as coloured rectangles",
and nothing looked at the picture. This is the step that looks.

    look.py --plan milestones.yaml --milestone M1 [--tree DIR] [--picture FILE ...] [--json OUT]

The criteria are the plan's standing ones (`look.always`) and those of every milestone up to the one given
(`milestones[].look`); the pictures are `look.pictures` (paths inside the tree) unless `--picture` names others.

Exit code 0: no criterion is clearly violated. 1: at least one is, or a picture is missing or unreadable; the
output says what the model saw, and the watchdog hands it to the follow-up run. 75: there is no verdict (the
model could not be called): the gate neither passes nor fails on it and is run again at the next tick.

Runs with ADW's Python: it calls the model the way the runtime calls its agents and uses their `view_image` tool.
"""

# No postponed evaluation of annotations here: pydantic resolves the fields of the result models when the classes
# are made, and by name it could only do that for a module registered in sys.modules (a file loaded by path is not).
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate  # noqa: E402
from lib import UNDECIDED, iso, look_criteria, scrub  # noqa: E402

DEFAULT_MODEL = "claude-opus-5-5"
SYSTEM = """You are the visual check of a build pipeline. A program rendered pictures; a list of criteria says \
what must be on the screen. You decide for each criterion whether the pictures show it.

- Look at every picture with `view_image` before you answer. Judge from what you see in the pictures and from \
nothing else: not from file names, not from what the criteria make you expect.
- First describe what the pictures show, in at most six sentences, as you would to someone who cannot see them: \
the shapes, where they are, their colours.
- Then answer each criterion. `yes`: the pictures clearly show it. `no`: they clearly do not: what the criterion \
asks for is absent, or the pictures show the opposite. `cannot_tell`: the pictures are consistent with it but too \
small or too ambiguous to be sure.
- For each answer say what in the pictures it rests on.
- Write the description and the reasons in Korean."""


class Finding(BaseModel):
    criterion: int = Field(description="the number of the criterion, as listed")
    met: Literal["yes", "no", "cannot_tell"]
    seen: str = Field(description="what in the pictures this answer rests on")


class Seen(BaseModel):
    description: str = Field(description="what the pictures show, to someone who cannot see them")
    findings: list[Finding]


def prompt_for(pictures: list[dict], criteria: list[str]) -> str:
    shown = "\n".join(f"- {p['file']}" + (f": {p['caption']}" if p.get("caption") else "") for p in pictures)
    listed = "\n".join(f"{i}. {c}" for i, c in enumerate(criteria, 1))
    return (f"Pictures (paths for `view_image`):\n{shown}\n\nCriteria:\n{listed}\n\n"
            "Look at each picture, then call `submit` with your description and exactly one finding for each "
            "criterion, numbered as above.")


async def judge(tree: Path, pictures: list[dict], criteria: list[str], model: str, executor: Any = None) -> dict:
    """Ask the model. Returns ``{"description", "findings": [{"criterion", "text", "met", "seen"}], ...}``; raises
    what the executor raises when no accepted answer could be had."""
    from adw.agents.executor import AgentExecutor
    from adw.llm.catalog import ModelCatalog, ModelInfo
    from adw.llm.claude_code_provider import ClaudeCodeProvider
    from adw.tools.base import Tool, ToolBox
    from adw.tools.fs import fs_tools

    look = next(t for t in fs_tools(tree, writable=False) if t.name == "view_image")
    viewed: set[str] = set()

    async def view_image(path: str) -> str:
        out = await look.func(path)
        if not str(out).startswith("error:"):
            viewed.add(os.path.normpath(path))
        return out

    async def check(candidate: Seen) -> str | None:
        missing = [p["file"] for p in pictures if os.path.normpath(p["file"]) not in viewed]
        if missing:
            return f"look at these pictures with `view_image` before you answer: {missing}"
        numbers = sorted(f.criterion for f in candidate.findings)
        if numbers != list(range(1, len(criteria) + 1)):
            return f"give exactly one finding for each criterion 1 to {len(criteria)}; yours are numbered {numbers}"
        return None

    if executor is None:
        catalog = ModelCatalog([ModelInfo(id=model, provider="anthropic", performance_score=90, price_in=5, price_out=25)])
        executor = AgentExecutor({"anthropic": ClaudeCodeProvider()}, catalog, max_turns=12)
    box = ToolBox("gate:look", [Tool("view_image", look.description, look.schema, view_image)])
    seen, usage = await executor.run(agent="gate:look", model=model, system=SYSTEM, prompt=prompt_for(pictures, criteria),
                                     output=Seen, toolbox=box, check=check)
    findings = [{"criterion": f.criterion, "text": criteria[f.criterion - 1], "met": f.met, "seen": f.seen}
                for f in sorted(seen.findings, key=lambda f: f.criterion)]
    return {"description": seen.description, "findings": findings, "input_tokens": usage.input_tokens}


def check(plan: dict, milestone_id: str | None, tree: Path, only: list[str] | None = None, executor: Any = None) -> dict:
    """The whole step. ``verdict`` is ``pass``, ``fail`` or ``undecided``; ``exit_code`` follows it."""
    from adw.tools import pictures as reader

    look = plan.get("look") or {}
    criteria = look_criteria(plan, milestone_id)
    pictures = [{"file": name, "caption": ""} for name in only] if only else list(look.get("pictures") or [])
    result: dict = {"at": iso(), "milestone": milestone_id, "model": look.get("model") or DEFAULT_MODEL,
                    "pictures": pictures, "criteria": criteria, "description": "", "findings": [], "problem": None}

    def done(verdict: str, problem: str | None = None) -> dict:
        result.update({"verdict": verdict, "problem": problem, "exit_code": {"pass": 0, "fail": 1, "undecided": UNDECIDED}[verdict]})
        return result

    if not criteria or not pictures:
        return done("pass", "화면 기준이나 볼 그림이 정해져 있지 않아 확인하지 않았습니다.")
    for picture in pictures:
        file = tree / picture["file"]
        if not file.is_file():
            return done("fail", f"그림 `{picture['file']}` 이 없습니다. 그림을 만드는 수락 명령이 실패했거나 다른 위치에 저장했습니다.")
        seen = reader.view(file, picture["file"])
        if str(seen).startswith("error:"):
            return done("fail", f"그림 `{picture['file']}` 을 읽을 수 없습니다: {str(seen)[7:300]}")
    try:
        result.update(asyncio.run(judge(tree, pictures, criteria, result["model"], executor)))
    except Exception as exc:  # noqa: BLE001 - whatever kept the model from answering: there is no verdict
        return done("undecided", f"모델에게 그림을 보여 주고 답을 받지 못했습니다({type(exc).__name__}): {scrub(str(exc))[:400]}")
    return done("fail" if any(f["met"] == "no" for f in result["findings"]) else "pass")


def render(result: dict) -> str:
    """The result for the gate's output: what a follow-up run is told when the check fails."""
    title = {"pass": "합격", "fail": "불합격", "undecided": "판정 보류"}[result["verdict"]]
    lines = [f"화면 확인: {title}"]
    if result.get("problem"):
        lines.append(result["problem"])
    if result.get("pictures"):
        lines.append("본 그림: " + ", ".join(f"`{p['file']}`" + (f"({p['caption']})" if p.get("caption") else "") for p in result["pictures"]))
    if result.get("description"):
        lines.append(f"모델이 그림에서 본 것: {result['description'].strip()}")
    for met, heading in (("no", "어긋난 화면 기준"), ("cannot_tell", "그림으로 판단하지 못한 화면 기준")):
        found = [f for f in result.get("findings", []) if f["met"] == met]
        if found:
            lines.append(f"{heading}:")
            lines += [f"- 기준 {f['criterion']}. {f['text']}\n  그림에서 본 것: {f['seen'].strip()}" for f in found]
    met = [str(f["criterion"]) for f in result.get("findings", []) if f["met"] == "yes"]
    if met:
        lines.append(f"충족한 화면 기준: {', '.join(met)}")
    return scrub("\n".join(lines))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", type=Path, default=HERE / "milestones.yaml")
    ap.add_argument("--milestone")
    ap.add_argument("--tree", type=Path, default=Path.cwd(), help="the checkout the pictures are in (default: here)")
    ap.add_argument("--picture", action="append", help="a picture inside the tree, instead of the plan's pictures")
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    secrets = Path(os.environ.get("T3_HOME", Path.home() / "adw-test3")) / "env"
    if secrets.is_file():  # the values serve.sh gives the runtime (a login token, when the host uses one); never printed
        for line in secrets.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())
    result = check(gate.load_plan(args.plan), args.milestone, args.tree.resolve(), args.picture)
    print(render(result))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
