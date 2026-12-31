"""Every Claude tool by name, and the normalized tool it belongs to.

Claude Code renames its tools, and a stored transcript keeps the names it was written with: `canonical` gives today's name.
A tool with no normalized one goes to the fallback, `other_tool`. Those on `FALLBACK` are there on purpose; `is_known` is
False for a name nobody has looked at, which a version check lists.
"""
from .tools import mcp

ALIASES = {  # Claude Code's own table of old names
    'Task': 'Agent', 'KillShell': 'TaskStop', 'KillBash': 'TaskStop', 'ListPeers': 'ListAgents', 'Brief': 'SendUserMessage',
    'ListMcpResources': 'ListMcpResourcesTool', 'ReadMcpResource': 'ReadMcpResourceTool',
    'ReadMcpResourceDir': 'ReadMcpResourceDirTool', 'ProposeGoal': 'SetGoal',
}

MCP = 'mcp__'  # stands for every tool of an MCP server
MCP_AUTHENTICATE = 'mcp__*__authenticate'  # and for Claude Code's own two sign-in tools, named as a server's

CLAUDE_TOOLS = {  # a normalized tool -> the Claude tools it covers. One with two covers each in part, as its call says
    # Files, shell and web
    'shell': ('Bash', 'PowerShell', 'Grep', 'Glob'),
    'pause': ('Bash',), 'current_time': ('Bash',),
    'task_control': ('GetTask', 'TaskStop'),
    'read_file': ('Read',), 'write_file': ('Write',), 'edit_file': ('Edit',), 'edit_notebook': ('NotebookEdit',),
    'enter_worktree': ('EnterWorktree',), 'exit_worktree': ('ExitWorktree',),
    'web_search': ('WebSearch',), 'web_fetch': ('WebFetch',),
    # The user
    'ask_question': ('AskUserQuestion',), 'message_user': ('SendUserMessage',), 'notify_user': ('PushNotification',),
    # Planning
    'update_checklist': ('TodoWrite',),
    'task_board': ('TaskCreate', 'TaskUpdate', 'TaskGet', 'TaskList'),
    'plan_mode': ('EnterPlanMode', 'ExitPlanMode'),
    'set_goal': ('SetGoal',), 'get_goal': ('GetGoal',), 'update_goal': ('PauseGoal',),
    # Subagents and messaging
    'spawn_agent': ('Agent',), 'send_agent_message': ('SendMessage',), 'list_agents': ('ListAgents',),
    'stop_agent': ('TaskStop',),
    # MCP
    'mcp_call': (MCP,), 'mcp_authenticate': (MCP_AUTHENTICATE,),
    'mcp_list_resources': ('ListMcpResourcesTool',), 'mcp_read_resource': ('ReadMcpResourceTool',),
    'mcp_read_resource_dir': ('ReadMcpResourceDirTool',),
    'mcp_enable': ('enable__mcp__claude-in-chrome', 'enable__mcp__remote-devices__Claude_Browser',
                   'enable__mcp__remote-devices__computer', 'request_computer'),
    'mcp_task_control': ('McpTaskCheck', 'McpTaskResumePolling', 'McpTaskShowQuestion'),
    'mcp_wait_for_servers': ('WaitForMcpServers',), 'mcp_refresh_tools': ('RefreshMcpTools',),
    'mcp_registry': ('SearchMcpRegistry', 'ListConnectors', 'SuggestConnectors'),
    # Scheduling
    'schedule_prompt': ('ScheduleWakeup', 'CronCreate'), 'cancel_schedule': ('ScheduleWakeup', 'CronDelete'),
    'list_schedules': ('CronList',), 'monitor': ('Monitor',), 'cloud_schedule': ('RemoteTrigger',),
    # The claude.ai account memory
    'memory_read': ('memory_read',), 'memory_write': ('memory_write',), 'memory_list': ('memory_list',),
    # Others
    'load_skill': ('Skill',), 'tool_search': ('ToolSearch',), 'run_workflow': ('Workflow',),
    'structured_output': ('StructuredOutput',),
}

FALLBACK = frozenset({
    # Waiting, the session and reviews
    'Yield', 'Poll', 'wait', 'EndConversation', 'MarkChapter', 'WrapUp', 'ReportFindings', 'LSP', 'GitStatusCheck',
    'CodeHost', 'SwitchModel', 'OtherAgentsCheck',
    # Team chat (2.1.358)
    'ThreadsSendMessage', 'ThreadsReadMessages', 'NoReplyNeeded',
    # What a subagent sent its caller in 2.1.309 to 2.1.318
    'SubagentHandback',
    # Files and messages through claude.ai
    'SendUserFile', 'SendFile', 'FetchInboxMessage', 'ReadNotifications', 'ReadWidgetContext', 'ReadCloudSession',
    'read_app_message', 'McpEvents',
    # Plugin and skill stores
    'ListPlugins', 'SearchPlugins', 'SuggestPluginInstall', 'PublishPlugin', 'ListSkills', 'SearchSkills', 'SuggestSkills',
    'propose_skills', 'SavePlugin',
    # claude.ai products
    'Artifact', 'ArtifactCheck', 'ArtifactComments', 'ArtifactData', 'AppifactRepl', 'ClaudeDesign', 'DesignSync', 'Projects',
    'SendToProject', 'SendToProjectContext', 'SendFeedback', 'OfferChromeSetup', 'ShareOnboardingGuide',
    'ShowOnboardingRolePicker',
})

NORMALIZED = {}  # a Claude tool -> the normalized tools it can be
for _normalized, _names in CLAUDE_TOOLS.items():
    for _name in _names:
        NORMALIZED[_name] = (*NORMALIZED.get(_name, ()), _normalized)


def canonical(name):
    """Today's name for a stored tool name. An MCP server's tool is `MCP`, whatever its own name."""
    if name.startswith(MCP) and mcp.split_name(name) is not None:
        return MCP_AUTHENTICATE if mcp.is_authentication(name) else MCP
    return ALIASES.get(name, name)


def normalized(name):
    """The normalized tools a call to `name` can be, or () when it goes to the fallback."""
    return NORMALIZED.get(canonical(name), ())


def is_known(name):
    """Whether someone has decided where `name` goes."""
    return canonical(name) in NORMALIZED or canonical(name) in FALLBACK
