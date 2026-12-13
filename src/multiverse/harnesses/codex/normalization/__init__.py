"""Translate between Codex rollouts and normalized transcripts."""


def codecs():
    """Keep the large typed catalog out of ordinary CLI and delivery startup."""
    from . import agent_tools, conversation, file_tools, mcp, network_tools, patch, shell
    return conversation, (shell, patch, file_tools, mcp, network_tools, agent_tools)


def read(rows, **selection):
    from . import reader
    conversation, handlers = codecs()
    return reader.read(rows, conversation=conversation, handlers=handlers, **selection)


def write(transcript, *, cwd, model=None, settings=None, environment=None, account=None, private=False):
    from dataclasses import replace
    from . import target, writer
    destination = target.resolve(model=model, settings=settings, environment=environment)
    if private:
        # run_once uses the stripped catalog and has no script runtime.
        destination = replace(destination, tool_mode='direct', multi_agent_version='disabled', standalone_web=False)
    conversation, handlers = codecs()
    return writer.build(transcript, cwd=cwd, destination=destination, conversation=conversation,
                        handlers=handlers, account=account)
