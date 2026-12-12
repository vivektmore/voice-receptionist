# 0003. Clinic tools as an MCP server, called in process by the voice agent
- Status: Accepted
- Date: 2026-12-12

## Context
The agent books, moves and cancels appointments and looks up patients through six tools.
Their rules (identity check, preview and confirm token, audit row per call) must hold no
matter who calls them. The same tools are useful outside a call: to the clinic owner, or to
another agent, through a standard interface.

## Decision
Define each tool once (name, description, request model) in `mcp_server.TOOLS` and expose
the table two ways: as an MCP server (stdio, and streamable HTTP at `/mcp` behind the access
key) and as the function definitions the Voice Live session registers. Both go through the
same `invoke_tool`, which validates arguments and runs the tool with its audit row. During a
call the orchestrator calls `invoke_tool` in process with the call's own id, not over an
MCP transport.

## Alternatives considered
- Plain functions registered only with Voice Live: simplest, but the tools could not be
  reached or tested from outside a call.
- The voice agent as an MCP client over HTTP: one more network hop and serialisation per
  tool call on a latency-sensitive path, and the call's id (which ties identity and confirm
  tokens to the call) would have to travel through the protocol.

## Consequences
- One source for names, descriptions and schemas, so MCP and Voice Live cannot drift; a test
  checks they match.
- Tool behaviour is tested once, at the dispatch, for both paths.
- The MCP endpoint is an owner tool: calls made there carry no call id, so they cannot use
  identity or confirm tokens issued during a phone or browser call.
- The MCP SDK's major version is pinned (`mcp>=2.3,<3`); revisit on the next major release.
