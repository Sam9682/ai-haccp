# REST regression baseline (task 1.4)

Recorded before any schema change, on the unmigrated schema built by the legacy `create_all` path (SQLite, throwaway file).

## Existing backend tests

- Starting count: **0**. No pytest suite exists (see `docs/feasibility/audit.md`, section 4). `pytest` collected nothing before this task.
- `scripts/test_auth.py`, `scripts/test_login.py` and `scripts/test_sso_integration.py` are manual scripts against a running server and are not part of the count.

## Recorded contract suite

- `test_rest_contract.py` replays 40 steps over the existing endpoints (auth, temperature logs including legacy `PUT` and `DELETE`, products, suppliers, cleaning, material reception, temperature ranges, incidents, batches, cleaning records, usage report).
- `fixtures/rest_contract.json` stores the status code and the body shape of each step. Values are not stored.
- Result at recording: 1 test, passing in compare mode.
- Skipped on purpose: `/auth/sso` and `/debug/sso` (need the external SSO provider) and `/analyze-reception-image` (AI vision).

## Approved exception (task 2.8)

The user approved one deviation from the baseline. On first use, `GET /temperature-ranges` returns `null` instead of a string for `refrigerated_min`, `refrigerated_max`, `frozen_min`, `frozen_max`, `ambient_min` and `ambient_max` (Requirement 9.6). The step `get_temperature_ranges_default` accepts `null` for those six fields only, through `APPROVED_NULL_EXCEPTIONS` in `test_rest_contract.py`. The fixture is unchanged and no other step is relaxed. Database-related work stays unverified because no PostgreSQL is available.

## Use

```
pip install fastapi sqlalchemy "pydantic[email]" "python-jose[cryptography]" "passlib[bcrypt]" "bcrypt<4.1" python-multipart pyyaml requests pytest httpx mangum Pillow
pytest tests/regression                      # compare
RECORD_BASELINE=1 pytest tests/regression    # re-record, only on an unmigrated schema
```

Compare mode fails if a status code changes, or a baseline field is removed or changes type. New fields are allowed.
