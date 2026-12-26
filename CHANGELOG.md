# Changelog

## [0.7.1](https://github.com/HackermanMe/flashapi/compare/v0.7.0...v0.7.1) (2026-12-26)


### Documentation

* put the end of the features guide in English ([5af4390](https://github.com/HackermanMe/flashapi/commit/5af439060ef83e001260d4fc37c539f067dc8f38))
* put the end of the features guide in English ([1e6a0fc](https://github.com/HackermanMe/flashapi/commit/1e6a0fc6677f832a5d43093f167cead26e88b67c))

## [0.7.0](https://github.com/HackermanMe/flashapi/compare/v0.6.0...v0.7.0) (2026-12-24)


### ⚠ BREAKING CHANGES

* GET /{id}/history and operations.history() start with the latest change instead of the oldest.
* ?price=abc on a number answers 400 INVALID_NUMBER instead of an empty list. strict_filters=False keeps the previous answer.
* filter, search, sort and paginate in the database, refuse unknown filters

### Features

* describe the models to interfaces and enforce the limits they declare ([2a61f8f](https://github.com/HackermanMe/flashapi/commit/2a61f8f0ca269e453b6741aa885547723c41942b))
* filter, search, sort and paginate in the database, refuse unknown filters ([8af1e09](https://github.com/HackermanMe/flashapi/commit/8af1e099596e5f61617ad1b2eef6ed2f61d5a8aa))
* give the figures of a list, per group ([ab61cb1](https://github.com/HackermanMe/flashapi/commit/ab61cb1f398f611fdab713b332056ab504007191))
* give the history with the latest change first, as the Java server does ([6984fee](https://github.com/HackermanMe/flashapi/commit/6984fee453ca179a6023c6e5ed9bfea4517846e5))
* MCP server for AI agents and an audit trail kept in your database ([e699bd9](https://github.com/HackermanMe/flashapi/commit/e699bd96810839cc6853c6a203d834ec09209846))
* **mcp:** let the application show the approvals on its own page ([2c63541](https://github.com/HackermanMe/flashapi/commit/2c63541702c61912816abf447553d221c2c083fe))
* refuse a filter value the field cannot hold, and test the contract shared with the Java server and the client ([ab56ec0](https://github.com/HackermanMe/flashapi/commit/ab56ec07068d5f740cc7a3a0e4c581dfabf60b59))
* run your code around every write with hooks ([9d5d796](https://github.com/HackermanMe/flashapi/commit/9d5d796bb09c8dbdd49a54ded014c326bf4c6aed))


### Bug Fixes

* answer 409 with the field, and not 500, when the database refuses a duplicate or a record still in use ([9d5d796](https://github.com/HackermanMe/flashapi/commit/9d5d796bb09c8dbdd49a54ded014c326bf4c6aed))
* apply filters to exports, survive malformed input, sign webhooks and forget old clients ([8d1bf6a](https://github.com/HackermanMe/flashapi/commit/8d1bf6a08b4803c5f36ede2368373588575e0c44))
* **django:** refuse bulk updates and deletes on a model that does not allow them ([9d5d796](https://github.com/HackermanMe/flashapi/commit/9d5d796bb09c8dbdd49a54ded014c326bf4c6aed))
* give the installed version in flashapi.__version__ ([9d5d796](https://github.com/HackermanMe/flashapi/commit/9d5d796bb09c8dbdd49a54ded014c326bf4c6aed))
* make every export readable, typed and importable back, and keep JSON and enum columns intact ([8c3438b](https://github.com/HackermanMe/flashapi/commit/8c3438b344cd3ff695622ab2ab4ee0e614a23880))
* refuse the deletion date in a write, only a delete sets it ([58300dc](https://github.com/HackermanMe/flashapi/commit/58300dc7a4c7fcae8598e7b685db41e10f275068))
* say in bulk answers which items were refused and why ([9d5d796](https://github.com/HackermanMe/flashapi/commit/9d5d796bb09c8dbdd49a54ded014c326bf4c6aed))


### Documentation

* say which version brings the conflicts and the bulk errors ([ee774a6](https://github.com/HackermanMe/flashapi/commit/ee774a66a8d00ac8c93c58d9348cd04289e7abf1))

## [0.6.0](https://github.com/HackermanMe/flashapi/compare/v0.5.0...v0.6.0) (2026-12-19)


### ⚠ BREAKING CHANGES

* align with Spring: problem documents, FlashOperations, permissions, import, cache and idempotency ([#6](https://github.com/HackermanMe/flashapi/issues/6))

### Features

* align with Spring: problem documents, FlashOperations, permissions, import, cache and idempotency ([#6](https://github.com/HackermanMe/flashapi/issues/6)) ([01c87f5](https://github.com/HackermanMe/flashapi/commit/01c87f5eddcf2b85abaf83dc1f0a53ad412ec713))

## [0.5.0](https://github.com/HackermanMe/flashapi/compare/v0.4.0...v0.5.0) (2026-12-16)


### ⚠ BREAKING CHANGES

* a scoped model needs an auth_backend, a user without tenant gets a 403, the dashboard metrics are for administrators, WebSocket connections must come from the same origin and bulk requests are limited to 1000 items.

### Bug Fixes

* enforce access, tenant and field visibility rules on every generated route ([96932ab](https://github.com/HackermanMe/flashapi/commit/96932ab526729f9688fcb2eb85b1b87c59f38496))
* refuse cross-origin writes that carry cookies ([7a6e461](https://github.com/HackermanMe/flashapi/commit/7a6e461e1a148e9412d86062679735d54420204a))

## [0.4.0](https://github.com/HackermanMe/flashapi/compare/v0.3.0...v0.4.0) (2026-09-18)


### Features

* add field selection (?fields=id,name,price) ([4c07e45](https://github.com/HackermanMe/flashapi/commit/4c07e4536ab442f3a984ec8108154ef47f361098))
* add idempotency keys, cache layer, and currentUserField auto-injection ([141ae08](https://github.com/HackermanMe/flashapi/commit/141ae084afd4d605540a0cead5c4aac9cd6c41f6))
* add interactive CRUD dashboard with HTMX and real-time WebSocket ([1b1b4a5](https://github.com/HackermanMe/flashapi/commit/1b1b4a5c9924db5858119a69fb9c2585c687fe6d))


### Bug Fixes

* **django:** convert URL path params to OpenAPI format in discover_django_views ([78e5675](https://github.com/HackermanMe/flashapi/commit/78e5675b8fafe0a87a7711f30f9b3db26bfd9dd6))
* simplify nested if statement for ruff linter ([73fb95b](https://github.com/HackermanMe/flashapi/commit/73fb95bdd7282141081a85d0f44d6d8c4478967e))
* sync release-please manifest and README version to 0.3.0 ([1538199](https://github.com/HackermanMe/flashapi/commit/1538199c6f9edc3fb4be9a17d9b69c67838a90bb))

## [0.3.0](https://github.com/HackermanMe/flashapi/compare/v0.2.0...v0.3.0) (2026-08-08)


### Features

* add production health check endpoints (/health and /ready) ([cc4e881](https://github.com/HackermanMe/flashapi/commit/cc4e881f09055fa990bb054298ebc8c1f55af7af))


### Bug Fixes

* corriger les gradients et les couleurs dans les fichiers SVG du logo ([50aadaf](https://github.com/HackermanMe/flashapi/commit/50aadaff44919e5666621cc3f645dd34c1364a64))


### Documentation

* add release-please version marker in README ([515aeb8](https://github.com/HackermanMe/flashapi/commit/515aeb83c2f021bebac25d9690c4726003769746))

## 0.1.0 (2026-07-09)

Initial release.

### Features
- Auto-generate REST API + CRUD from model definitions
- Framework support: FastAPI, Django, Flask
- Model support: Django ORM, SQLAlchemy, Pydantic, dataclass
- Pagination, filtering, sorting, full-text search
- Relation detection: nested routes and `?expand=`
- OpenAPI 3.1.0 schema generation + Swagger UI
- French + English pluralization
- `Model()` wrapper: readonly, exclude, only, plural
- `@api_doc()` decorator for custom routes in Swagger
- `engine=` parameter for SQLAlchemy database reuse
- Custom response formatter support

### Security
- SQL identifier validation (prevents injection via table/column names)
- Session rollback on SQLAlchemy errors
- Input validation for pagination parameters
- CSRF exempt on Django API views (documented behavior)
