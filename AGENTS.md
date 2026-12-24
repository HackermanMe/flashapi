# Working on this repository

FlashAPI (Python) turns models into a REST API and an MCP server on FastAPI, Flask and Django. Package `python-flashapi`, import `flashapi`. The Java version (`spring-flashapi`) and the TypeScript client (`flashapi-client`) share its HTTP contract.

## Commands

```bash
pip install -e ".[all,dev]"
pytest tests/ -q          # about a minute; a single folder runs on its own
ruff check src/           # CI refuses any warning
```

Python 3.10 is supported: no newer syntax or standard library.

## Where things are

| Path | What |
|------|------|
| `src/flashapi/adapters/` | One file per framework: routes only. No rule lives here |
| `core/access.py` | Who may do what: access, tenant, owner. Every route asks it |
| `core/operations.py` | Writes and reads with all their effects. Routes, imports, agents and user code go through it |
| `core/hooks.py`, `core/bulk.py` | The code of the application around writes, and the bulk routes |
| `core/listing.py` | Filters, search, sort, pages |
| `core/stats.py` | Figures about the records of a list |
| `storage/` | SQLite (Pydantic, dataclass), SQLAlchemy, Django ORM. `query()` and `stats()` answer in SQL or return `None` |
| `features/mcp.py` | The MCP server |
| `features/audit.py` | The audit trail, one class per database |
| `tests/contract/` | The cases shared with the other repositories |

## Rules

- A change of behaviour is made for the three frameworks and tested on the three.
- A new access or visibility rule goes in `core/`, never in one adapter.
- `query()` in SQL and the Python rules of `features/filtering.py` must agree: `tests/test_listing.py` compares them. When SQL cannot say the same thing, raise `Untranslatable`.
- Errors are problem documents with a stable `code` (`core/problem.py`). Never send an SQL error or a stack trace.
- Hidden and write-only fields never leave the server: not in answers, errors, OpenAPI, MCP tools, webhooks or events.
- `tests/contract/cases.json` is the same file in the three repositories: change it everywhere or nowhere.
- Commits follow Conventional Commits, the changelog and the versions are written by release-please. Do not edit them.
- Documentation is plain English, without em dashes.
