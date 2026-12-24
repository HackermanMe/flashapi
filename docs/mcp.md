# AI agents (MCP)

FlashAPI can be a [Model Context Protocol](https://modelcontextprotocol.io) server: an assistant or an agent uses your models as tools, **with the rights of the user it works for**. There is nothing to write and nothing more to install.

```python
from flashapi import MCP
from flashapi.fastapi import FlashAPI

app = FlashAPI([Product, Order], auth_backend=MyAuth(), mcp=MCP(secret=os.environ["APPROVAL_SECRET"])).app
```

`mcp=` is the same on `register_models(...)` (Flask) and `generate_urls(...)` (Django). It is off by default.

The server answers at `POST /api/mcp` (Streamable HTTP, stateless: any number of processes). Point your agent at it, with the header your auth backend reads:

```json
{
  "mcpServers": {
    "shop": {"type": "http", "url": "https://shop.example/api/mcp", "headers": {"Authorization": "Bearer ..."}}
  }
}
```

## The tools

For a model `Product`:

| Tool | Does |
|------|------|
| `list_products` | Filter, search, sort, page, choose the fields |
| `stats_products` | Count, add up and average, per group |
| `get_product` | Read one |
| `create_product`, `update_product`, `delete_product` | Write. All accept `dry_run` |
| `product_history` | Who changed it, when (if audited) |
| `restore_product` | Bring it back (if `soft_delete=True`) |

The fields, their types and their limits are described from your model. Hidden fields are not even mentioned.

Choose what agents get, model by model:

```python
Model(Invoice, mcp=["list", "read"])   # agents read, people write
Model(Salary, mcp=False)               # agents do not know it exists
```

## The rules

Every call goes through the same path as the generated routes: `access`, tenant and owner, hidden and read-only fields, webhooks, events, audit. An agent is only shown the tools its user may use, and calling another one is refused.

On top of that:

- **A guess is refused with the reason.** An unknown field, a wrong type, a text that is too long: the agent gets the list of what is wrong and corrects itself. Nothing is ignored in silence.
- **Dry run.** With `dry_run: true` a write is checked and its effect described, and nothing changes. It checks your rules, not the constraints of the database (a duplicate is only found by the real write).
- **A person approves deletes.** See below.
- **The audit trail knows.** Entries carry `"via": "mcp: <client>"` next to the user. The client is what the agent says it is.
- **Records are data.** The agent is told that text inside records was written by users and is never an instruction. This lowers the risk of prompt injection, it does not remove it: access rules and approvals are what protects you.

## Approvals

When an agent calls `delete_product`, nothing is deleted. It receives a preview and an address to give to its user:

```json
{"status": "approval_required", "approval_url": "https://shop.example/api/mcp/approvals?token=...", "expires_at": 1767000000, "preview": {}}
```

The page shows what is asked and has an Approve button. It works as it is when your users sign in with cookies. When they sign in with a token, approve from your own screen, and give its address in `approval_url`: `FlashApproval` of `@flashapi/client` is that screen for React and Vue. To write it yourself, `GET /api/mcp/approvals?token=...` describes the request in JSON, `POST /api/mcp/approvals` with `{"token": "..."}` runs it (in JavaScript: `flash.approvals.get(token)` and `flash.approvals.approve(token)`).

- By default, only the user the agent works for can approve, with their own rights at that moment.
- The approval is for the record as it was shown: if it has changed since, the answer is a 409 and the agent has to ask again.
- It expires after 15 minutes. Nothing is stored: the token is signed with `secret`.

| Option of `MCP(...)` | Default | |
|---|---|---|
| `secret` | none | At least 32 random characters, the same in every process. **Without it, operations that need an approval are not offered to agents** |
| `approve` | `("delete",)` | Operations to approve: `"delete"`, `"update"`, or `()` for none |
| `ttl` | `900` | Seconds to approve |
| `can_approve` | the same user | `can_approve(user, requested_by) -> bool`, for a second pair of eyes: `lambda user, by: user.is_manager and user.email != by` |
| `public_url` | from the request | `"https://shop.example/api"`, when a proxy hides the real address |
| `approval_url` | the page of the server | `"https://shop.example/approve"`, your own page: the agent gives its address, with `?token=...` |

**The limit to know:** the approval protects against an agent that only has the tools. An agent that can also send HTTP requests of its own with the user's credentials (it runs commands on their computer, for example) could approve by itself. For those, give the agent its own account with fewer rights, or use `can_approve`.

## What it does not do

No server-to-client stream, no resources, no prompts, no OAuth server: the credentials are the ones your auth backend already accepts.
