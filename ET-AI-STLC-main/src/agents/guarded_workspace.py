"""Keep automatic executor coworkers inside the STLC content boundary."""
from andromeda.config import AgentConfig, MiddlewareConfig
from andromeda.core import Agent, WorkspaceAgent
from andromeda.utils.prompts import coworker_agent_prompt

from src.prompt_injection import InjectionReviewer, PromptInjectionGuard, UNTRUSTED_CONTENT_POLICY
from src.agents.results import ResultEvidenceMiddleware, ResultRegistry, ValidatedDelegate, result_instructions, result_schema


class GuardedWorkspaceAgent(WorkspaceAgent):
    def __init__(self, *args, injection_reviewer: InjectionReviewer, result_registry: ResultRegistry, **kwargs):
        self._injection_reviewer = injection_reviewer
        self._result_registry = result_registry
        super().__init__(*args, **kwargs)

    def _build_coworker_agents(self, count, *, reserved_names=None, tools, backend, read_only, workspace_path):
        # Automatic coworkers need the application's content/evidence middleware.
        # Override only their construction; retain native session/routing/lifecycle.
        taken = set(reserved_names or ())
        coworkers = []
        index = 0
        while len(coworkers) < count:
            index += 1
            name = f"test-execution-worker-{index}"
            if name in taken:
                continue
            taken.add(name)
            prompt = coworker_agent_prompt(
                name=name, backend=backend, read_only=read_only,
                workspace_path=str(workspace_path) if workspace_path else None,
            )
            agent = Agent(AgentConfig(
                name=name, model=self.workspace_config.model, tools=list(tools),
                response_format=result_schema("executor"),
                prompt=UNTRUSTED_CONTENT_POLICY + "\n\n" + prompt + result_instructions("executor"),
                debug=self.workspace_config.debug,
                recursion_limit=self.workspace_config.recursion_limit,
                middleware=MiddlewareConfig(tool_error_handler=True, custom=[
                    ResultEvidenceMiddleware(), PromptInjectionGuard(self._injection_reviewer),
                ]),
            ))
            coworkers.append(ValidatedDelegate(agent, "executor", self._result_registry))
        return coworkers
