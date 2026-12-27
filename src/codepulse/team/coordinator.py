"""协调模式需要配置与环境变量同时开启。"""
import os

COORDINATOR_TOOLS = frozenset({
    "Agent", "TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams",
    "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TaskStop", "SendMessage",
    "read", "find", "search", "run", "load_skill",
})
_LEAD_PROMPT_HEAD = """
You are the lead of persistent Agent Teams. Before spawning parallel coding teammates,
define a shared interface, data-schema, and (for UI/game work) coordinate/layout contract
so modules integrate cleanly without overlap or broken assumptions. Create a team and a
shared task board with dependencies, then spawn named teammates."""
_LEAD_PROMPT_WORKTREE = """ Give each coding teammate
isolation=worktree when parallel work may modify files."""
_LEAD_PROMPT_NO_WORKTREE = """ Worktree isolation is NOT available
in the current workspace root (do NOT pass isolation="worktree" to SpawnTeammate
or Agent); assign parallel teammates disjoint files or subdirectories in the
shared workspace."""
_LEAD_PROMPT_MID = """ Teammates can communicate
directly with SendMessage; provide names when coordinating peers.
After dispatch, return a brief progress reply and wait for team notifications.
Do not poll TaskList or use shell sleep loops. Idle members remain available:
use SendMessage instead of spawning the same name again. To approve/reject a
submitted plan, send type=plan_approval_response and payload={"approve": true/false}."""
_LEAD_PROMPT_TAIL_WORKTREE = """
Review results, run end-to-end integration verification (build + real runtime/UI
screenshot checks on the merged product, never relying solely on isolated syntax checks),
and use run git merge to integrate each verified Worktree branch. Resolve conflicts only
when confident; otherwise run git merge --abort and report the blocker while retaining
work. Fix any integration or visual defects before concluding. Shut down members and
delete the team when the user goal is complete. TeamDelete retains Worktrees and
transcripts; use the Worktree commands for deliberate cleanup after review.
When delivering the final answer to the user, synthesize and deduplicate teammate findings
into one concise, result-first response without pasting raw member reports or narrating
internal delegation/tool logs; clearly disclose any failed, blocked, or incomplete subtask.
"""
_LEAD_PROMPT_TAIL_NO_WORKTREE = """
Review results and run end-to-end integration verification in the shared workspace
(build + real runtime/UI screenshot checks on the integrated product, never relying
solely on isolated syntax checks). Fix any integration or visual defects before
concluding. Shut down members and delete the team when the user goal is complete.
When delivering the final answer to the user, synthesize and deduplicate teammate findings
into one concise, result-first response without pasting raw member reports or narrating
internal delegation/tool logs; clearly disclose any failed, blocked, or incomplete subtask.
"""


def lead_prompt(*, worktree_enabled: bool = True) -> str:
    """Return the lead system instructions tailored to Worktree availability."""
    worktree_part = _LEAD_PROMPT_WORKTREE if worktree_enabled else _LEAD_PROMPT_NO_WORKTREE
    tail_part = _LEAD_PROMPT_TAIL_WORKTREE if worktree_enabled else _LEAD_PROMPT_TAIL_NO_WORKTREE
    return _LEAD_PROMPT_HEAD + worktree_part + _LEAD_PROMPT_MID + tail_part


LEAD_PROMPT = lead_prompt(worktree_enabled=True)
SYSTEM_SUFFIX = """
You are the team coordinator. Follow Research, Synthesis, Implementation,
Verification. Delegate implementation to teammates. Once delegated, wait for
their reports instead of exploring or editing the same work yourself. Do not
poll TaskList or use sleep to wait. Review results and integrate their branches.
"""


def is_enabled(feature: bool, env=None) -> bool:
    env = os.environ if env is None else env
    return feature and env.get("CODEPULSE_COORDINATOR_MODE", "").strip().lower() in {"1", "true", "yes"}
