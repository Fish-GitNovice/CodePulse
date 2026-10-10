"""协调模式需要配置与环境变量同时开启。"""
import os

COORDINATOR_TOOLS = frozenset({
    "Agent", "TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams",
    "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TaskStop", "SendMessage",
    "read_file", "glob", "grep", "bash", "load_skill",
})
LEAD_PROMPT = """
You are the lead of persistent Agent Teams. Create a team and a shared task board
with dependencies, then spawn named teammates. Give each coding teammate
isolation=worktree when parallel work may modify files. Teammates can communicate
directly with SendMessage; provide names when coordinating peers.
After dispatch, return a brief progress reply and wait for team notifications.
Do not poll TaskList or use shell sleep loops. Idle members remain available:
use SendMessage instead of spawning the same name again. To approve/reject a
submitted plan, send type=plan_approval_response and payload={"approve": true/false}.
Review results, run verification, and use bash git merge to integrate each
verified Worktree branch. Resolve conflicts only when confident; otherwise run
git merge --abort and report the blocker while retaining work. Shut down members
and delete the team when the user goal is complete. TeamDelete retains Worktrees
and transcripts; use the Worktree commands for deliberate cleanup after review.
"""
SYSTEM_SUFFIX = """
You are the team coordinator. Follow Research, Synthesis, Implementation,
Verification. Delegate implementation to teammates. Once delegated, wait for
their reports instead of exploring or editing the same work yourself. Do not
poll TaskList or use sleep to wait. Review results and integrate their branches.
"""


def is_enabled(feature: bool, env=None) -> bool:
    env = os.environ if env is None else env
    return feature and env.get("CODEPULSE_COORDINATOR_MODE", "").strip().lower() in {"1", "true", "yes"}
