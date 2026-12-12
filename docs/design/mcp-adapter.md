# MCP adapter: Family Assistant as an MCP server

## Problem

Family Assistant can *consume* MCP servers (`mcp_config.mcpServers`), but nothing lets another agent
consume *it*. The motivating case is a Claude chat on claude.ai, or a Claude Code session, that
wants to ask the household assistant a question ("what's on the calendar this weekend?", "add milk
to the shopping list") and get the answer back into its own conversation. The A2A server already
exposes the assistant to other *agents*, but neither claude.ai nor Claude Code speaks A2A; both
speak MCP over Streamable HTTP.

## Approach

Expose one MCP server, mounted inside the existing FastAPI app, with two tools:

- `ask_family_assistant(question, conversation_id=None)` runs the question through a processing
  profile as the authenticated user and returns the reply together with the conversation id, so the
  caller can hold a multi-turn conversation by passing the id back.
- `get_family_assistant_reply(conversation_id)` collects the reply to a turn that outlasted the
  first call.

### Long turns

A turn can run for minutes, and MCP clients do not hold a tool call open that long: ChatGPT abandons
one after about a minute and sends no progress token, so progress notifications cannot extend it,
and Cloudflare cuts any response that is silent for 100 seconds. Raising proxy timeouts therefore
cannot help, and streaming progress helps only clients that ask for it.

So the tool starts the turn as a task of its own and waits at most `mcp_adapter.reply_wait_seconds`
(45s by default). A turn that finishes in time is returned as before, with `status: "complete"`.
Otherwise the call returns `status: "working"` with the conversation id the client already holds,
and the turn carries on; `get_family_assistant_reply` waits the same bound again on the running turn
and returns the reply, or `working` once more. Once no turn is running in the conversation, it
returns the latest reply from message history, so a finished reply needs nothing held in memory and
survives a restart. A dropped call never cancels the turn. This is the start-then-poll shape the MCP
Tasks proposal standardises, built from two ordinary tools because the clients in use do not speak
Tasks yet.

The turn itself is the existing non-streaming chat path (`POST /api/v1/chat/send_message`),
extracted into a function the REST endpoint and the MCP tool both call. Everything that path already
gets right — conversation ownership, one turn per conversation, model tier resolution, durable
deferred confirmations when a tool needs approval, idempotent turn ids — is inherited rather than
re-implemented. The MCP surface adds transport and authentication, not behaviour. MCP conversations
live in their own history partition, and an `mcp`-typed instance of the web chat interface is
registered for it, so work that finishes after the turn (an approved confirmation's result, a
reminder) is delivered into that partition, where the client's next call reads it.

### Transport

Streamable HTTP at `/api/mcp`, stateless with JSON responses: every request is self-contained, so
there are no sessions to make sticky and no SSE keep-alives to hold open. The endpoint lives under
`/api` on purpose. `AuthMiddleware` is fail-closed for everything under `/api` — a request must
carry a session or a bearer token — so the MCP endpoint is authenticated by the same chokepoint as
the rest of the API rather than by a second scheme of its own.

The mount is the SDK's raw ASGI handler rather than the Starlette app it can wrap it in, so the
request the tool sees still belongs to the outer application and `request.app.state` (processing
services, database engine, config) resolves exactly as it does in a router. The SDK's session
manager must be running for the handler to serve requests; the app lifespan runs it.

### Authentication

Two credentials work, and they are the same credential under the hood:

1. **An ordinary API token** from `/api/me/tokens`, sent as `Authorization: Bearer …`. This is what
   Claude Code (`claude mcp add --header`), the Messages API MCP connector (`authorization_token`),
   and any scripted client use. Nothing new is needed for it.

2. **OAuth 2.1**, which is what claude.ai custom connectors require for per-user sign-in (its
   static-header option is a gated beta). Family Assistant becomes an OAuth authorization server for
   this one purpose: the MCP SDK ships the protocol endpoints
   (`/.well-known/oauth-authorization-server`, `/authorize`, `/token`, `/register`, `/revoke`)
   behind an `OAuthAuthorizationServerProvider` interface; we implement the provider and a consent
   page. The flow Claude runs is dynamic client registration, then authorization code with PKCE
   S256, then token exchange with rotating refresh tokens. `/api/mcp` answers an unauthenticated
   request with `401` and a `WWW-Authenticate` header pointing at protected resource metadata served
   at `/.well-known/oauth-protected-resource/api/mcp`, which is how a client discovers the
   authorization server.

   The `/authorize` handler validates the request and redirects to a consent page. The consent page
   is an ordinary authenticated page: with OIDC configured, `AuthMiddleware` sends a signed-out user
   through the existing login and back. Approving mints an authorization code bound to the signed-in
   user; the token endpoint exchanges it for an access token.

An OAuth access token is a row in `api_tokens` with `token_type = "mcp"` and the OAuth client it was
issued to. That row *is* the grant: a refresh rotates its secret and expiry in place and replaces
only the refresh row, so the entry a user sees on the token page keeps its identity however many
times the client has refreshed, and revoking it disconnects the client. It is verified by the same
code path as an API token, with one difference enforced in `AuthMiddleware`: an `mcp` token
authenticates only requests to the MCP endpoint. A connector that was granted "ask the assistant"
cannot use its token to call the rest of the REST API. Refresh tokens reuse the existing `refresh`
token type and parent link, so revoking the access token cascades. Because the tokens are
`api_tokens` rows, the token-management page lists them alongside the user's other tokens and
revocation works from there with no new UI.

### Trust

The tool runs as the authenticated user, under the profile the operator configures for the adapter
(`worker` by default). Setting `mcp_adapter.profile_id` to `null` uses the application default. The
adapter refuses remote delegation-only profiles. The question text arrives from a machine acting for
that user, so the turn starts with the same taint the A2A endpoints give a peer's message —
recognized machine, not direct user input — and the existing taint policy decides what that means
for each tool.

The question is still the request the turn answers, so the tool-call reviewer must see it: a
reviewer with no request to weigh a call against can only refuse it. The question is stamped with an
`agent_request` source naming the client, and the reviewer renders a row whose provenance is only
that as an `agent_relayed_request`, labelled with the agent. The reviewer is told the text is the
agent model's rather than the user's own words, that the agent may have read content it cannot see,
and that any confirmation the client showed its user is not reported to us. No MCP client sends such
a confirmation, and elicitation, the protocol's way to ask the client's user something, is
unsupported in claude.ai and ChatGPT, so FA's own deferred confirmations remain the approval
channel. Work the turn delegates carries the relayed request down as its originating request. It
never feeds the destination echo, which only a human's own words do. Inbound A2A messages that carry
no FA taint metadata get the same treatment. In Rule of Two terms the profile keeps its own
properties; the adapter adds no data access and no side effects beyond what the profile already has.

The whole adapter is off unless `mcp_adapter.enabled` is set. Dynamic client registration is an
unauthenticated write, and an operator who does not use the feature should not carry that surface.
Enabling it with no authentication mode configured (neither OIDC nor a signed-JWT key) is a startup
error: in that mode the application serves every request as a development user, which is tolerable
on a LAN but not on a surface built to be reached by claude.ai.

### Signing in with an external authorization server

The built-in authorization server leaves a deployment's edge unable to authenticate MCP traffic: its
access tokens are opaque rows only the application can check, so a gateway that verifies signed
tokens has to let `/api/mcp` and the OAuth endpoints through and leave the application's own code as
the only gate. A deployment that wants the edge to be that gate can name an external authorization
server instead (`mcp_adapter.authorization_server`), normally the identity provider the web login
already uses.

The application then only publishes protected-resource metadata naming that issuer, and accepts the
issuer's signed tokens at `/api/mcp` for the audience configured for it. Everything else about
signing in — client registration, PKCE, consent, refresh — belongs to the issuer, and the built-in
endpoints are off. A gateway in front verifies the same tokens with the issuer's published keys, so
nothing unauthenticated reaches the application; the application verifies them again, both because
it is also reachable without the gateway on the local network and because it has to map the token to
a user. That mapping is the web login's: the claims are shaped like OIDC userinfo and resolved
against `users`, so a person reaching the assistant through Claude is the same user they are in the
web app.

Clients are registered with the issuer in advance rather than dynamically: a public client per kind
of MCP client (claude.ai and Claude Code), entered by id when connecting. Claude connectors accept a
client id supplied at connection time, and pre-registration keeps the issuer's anonymous
registration endpoint closed.

Cloudflare Access's managed OAuth would move the whole flow to the edge, but at the time of writing
claude.ai's connector fails against it (anthropics/claude-ai-mcp#410), so it is not the default path
here.

## Deliberate simplifications

- **An external issuer's tokens are not checked for revocation.** The application and the gateway
  verify signature, issuer, audience and expiry; a grant revoked at the issuer stops working when
  its current access token expires, which the issuer keeps short, rather than immediately.

- **A running turn is known only to the process running it.** The deployment runs one replica, and a
  restart ends every running turn anyway. A turn that fails after the first call has returned is not
  kept for the follow-up call to report: in production its error is a generic internal error anyway,
  so the follow-up reads the conversation, finds no reply, and says the request failed or was
  interrupted and that anything it did before stopping still stands.

- **One scope.** No profile picker, no attachments, no streaming. A caller that wants a different
  profile is a configuration change (`mcp_adapter.profile_id`), not a tool argument.

- **Authorization codes and pending consents live in process memory**, as the iOS app-auth codes
  already do. They are single-use and expire within minutes; a restart mid-flow means the user
  clicks "connect" again.

- **Dynamic-client secrets are stored as issued.** The SDK's client authenticator compares them in
  clear, and a client secret identifies the *software* (Claude), not a person; the user's authority
  is only ever in the hashed access token. Registered clients are persisted so a restart does not
  invalidate a connector.

- **No Client ID Metadata Documents, no pre-registered clients.** Dynamic registration is what
  claude.ai and Claude Code do out of the box. Because it is an unauthenticated write, it is
  admitted per address at the same rate as public error intake, and the table is capped: past the
  cap, registrations that never produced a live token are pruned oldest first, and a registration is
  refused rather than evicting a working connector.

- **The consent page is server-rendered HTML.** It is one form with two buttons, reached only mid
  OAuth flow, and the OIDC callback precedent already renders server-side; a React route would add a
  frontend build dependency to a protocol handshake.

## Work plan

1. **MCP endpoint with API-token auth.** `mcp_adapter` config, the mounted server, the
   `ask_family_assistant` tool over the shared non-streaming turn function, the taint source, and
   the lifespan wiring. Verified by functional tests that drive the endpoint with the MCP Python
   client against the mock LLM: a question gets the mock reply, a second question with the returned
   conversation id lands in the same conversation, another user's conversation id is refused, a
   request with no credential gets `401`, and the endpoint is `404` when disabled.
2. **OAuth authorization server.** Client storage and migration, the provider, consent page, token
   issuance as `mcp`-typed rows with refresh rotation, the `mcp`-token path restriction in
   `AuthMiddleware`, protected-resource metadata and the `WWW-Authenticate` pointer. Verified by a
   functional test that walks the full flow over HTTP — register, authorize, consent, exchange with
   PKCE, call the tool with the token, refresh, revoke — plus a test that an `mcp` token is rejected
   on a non-MCP API route and a wrong PKCE verifier is rejected.
3. **Documentation.** Operator configuration in `CONFIGURATION_REFERENCE.md`, a user guide page on
   connecting Claude and Claude Code, and the deployment note that `SERVER_URL` must be the public
   HTTPS origin because it is the OAuth issuer and the resource identifier.
