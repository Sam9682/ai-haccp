"""Recorded REST contract suite (task 1.4, Requirements 3.1, 3.2, 3.5, 27.30).

Replays a fixed scenario against the existing endpoints and compares the
status code and the body shape of each step with
`fixtures/rest_contract.json`, which was recorded on the unmigrated schema.

Record (only on an unmigrated schema):  RECORD_BASELINE=1 pytest tests/regression
Compare (default): a baseline field may not disappear or change type. New
fields in a response are allowed.

Body shape: objects map each key to its shape, lists keep the shape of their
first element (or "empty"), scalars become "str", "int", "float", "bool",
"null". Values are never recorded, so ids and timestamps do not matter.
"""
import json
import os
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "rest_contract.json"
RECORDING = os.environ.get("RECORD_BASELINE") == "1"

TEMP_LOG = {"location": "Walk-in", "temperature": 3.5, "equipment_id": "F1", "is_within_limits": True}


# Approved exception (Req 9.6): GET /temperature-ranges on first use returns null
# for the six limit fields. No other step or field is relaxed.
APPROVED_NULL_EXCEPTIONS = {
    "get_temperature_ranges_default": [
        "refrigerated_min", "refrigerated_max", "frozen_min", "frozen_max",
        "ambient_min", "ambient_max",
    ],
    # Approved exception (Req 9.1, 9.8): log location "Walk-in" / equipment "F1"
    # matches no range category, so no confirmed threshold applies and no verdict
    # is given: is_within_limits is null instead of bool. Only these four steps.
    "create_temperature_log": ["is_within_limits"],
    "list_temperature_logs": ["is_within_limits"],
    "update_temperature_log": ["is_within_limits"],
    "create_temperature_log_to_delete": ["is_within_limits"],
}


def relax_to_null(base, actual, fields):
    """Copy of base where the listed fields become null if the actual response has null there."""
    if isinstance(base, list) and base and isinstance(actual, list) and actual:
        return [relax_to_null(base[0], actual[0], fields)]
    if not isinstance(base, dict) or not isinstance(actual, dict):
        return base
    base = dict(base)
    for field in fields:
        if base.get(field) in ("str", "bool") and actual.get(field) == "null":
            base[field] = "null"
    return base


def shape(value):
    if isinstance(value, dict):
        return {k: shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0])] if value else "empty"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"


def violations(base, actual, path="$"):
    """Differences where the baseline is not preserved. Additions are allowed."""
    out = []
    if isinstance(base, dict):
        if not isinstance(actual, dict):
            return [f"{path}: expected object, got {actual!r}"]
        for key, sub in base.items():
            if key not in actual:
                out.append(f"{path}.{key}: field removed")
            else:
                out += violations(sub, actual[key], f"{path}.{key}")
    elif isinstance(base, list):
        if actual == "empty" or not isinstance(actual, list):
            out.append(f"{path}: list element shape lost")
        else:
            out += violations(base[0], actual[0], f"{path}[0]")
    elif base != actual:
        # A previously empty list may now hold items, and int may widen to float.
        if not (base == "empty" and isinstance(actual, list)) and not (base == "int" and actual == "float"):
            out.append(f"{path}: {base} -> {actual}")
    return out


def run_scenario(client):
    """Return an ordered list of (step name, status, body shape)."""
    steps = []
    state = {}

    def call(name, method, url, **kw):
        headers = kw.pop("headers", None)
        if headers is None and state.get("token"):
            headers = {"Authorization": f"Bearer {state['token']}"}
        r = client.request(method, url, headers=headers, **kw)
        try:
            body = r.json()
        except ValueError:
            body = r.text
        steps.append({"step": name, "method": method, "path": url.split("?")[0],
                      "status": r.status_code, "shape": shape(body)})
        return body

    call("health", "GET", "/health")
    call("help", "GET", "/help")
    call("login_bad_password", "POST", "/auth/login",
         json={"email": "admin@ai-automorph.com", "password": "wrong"})
    body = call("login", "POST", "/auth/login",
                json={"email": "admin@ai-automorph.com", "password": "password"})
    state["token"] = body["access_token"]
    call("no_token", "GET", "/temperature-logs", headers={})
    call("bad_token", "GET", "/temperature-logs", headers={"Authorization": "Bearer nope"})

    call("create_organization", "POST", "/organizations", json={"name": "Baseline Org", "type": "restaurant"})
    call("create_user", "POST", "/users", json={
        "email": "baseline@example.com", "password": "secret123", "name": "Baseline",
        "role": "manager", "organization_id": 1})

    log = call("create_temperature_log", "POST", "/temperature-logs", json=TEMP_LOG)
    call("create_temperature_log_invalid", "POST", "/temperature-logs", json={"location": "x"})
    call("list_temperature_logs", "GET", "/temperature-logs")
    call("list_temperature_locations", "GET", "/temperature-locations")
    call("update_temperature_log", "PUT", f"/temperature-logs/{log['id']}", json={**TEMP_LOG, "temperature": 5.0})
    call("update_temperature_log_missing", "PUT", "/temperature-logs/999999", json=TEMP_LOG)
    doomed = call("create_temperature_log_to_delete", "POST", "/temperature-logs", json=TEMP_LOG)
    call("delete_temperature_log", "DELETE", f"/temperature-logs/{doomed['id']}")
    call("delete_temperature_log_missing", "DELETE", "/temperature-logs/999999")

    product = call("create_product", "POST", "/products", json={
        "name": "Chicken", "category": "Meat", "allergens": [], "shelf_life_days": 3,
        "storage_temp_min": 0, "storage_temp_max": 4})
    call("list_products", "GET", "/products")
    call("update_product", "PATCH", f"/products/{product['id']}", json={"name": "Chicken breast"})

    supplier = call("create_supplier", "POST", "/suppliers", json={
        "name": "Supplier A", "contact_info": {"phone": "123"}, "certification_status": "certified", "risk_level": 1})
    call("list_suppliers", "GET", "/suppliers")

    plan = call("create_cleaning_plan", "POST", "/cleaning-plans", json={
        "name": "Kitchen", "description": "Daily", "rooms": [{"name": "Kitchen"}],
        "cleaning_frequency": "daily", "estimated_duration": 30})
    call("list_cleaning_plans", "GET", "/cleaning-plans")
    call("mark_room_cleaned", "POST", "/room-cleaning", json={
        "room_name": "Kitchen", "cleaning_plan_id": plan["id"], "notes": "ok"})
    call("list_room_cleanings", "GET", f"/room-cleanings/{plan['id']}")

    reception_body = {
        "supplier_id": supplier["id"], "product_name": "Chicken", "category": "Meat",
        "quantity": 2.5, "unit": "kg", "batch_number": "B1", "temperature_on_arrival": 3.0}
    reception = call("create_material_reception", "POST", "/material-reception", json=reception_body)
    call("list_material_receptions", "GET", "/material-receptions")
    call("update_material_reception", "PATCH", f"/material-receptions/{reception['id']}",
         json={**reception_body, "quality_notes": "fine"})

    call("get_configuration", "GET", "/configuration")
    call("get_temperature_ranges_default", "GET", "/temperature-ranges")
    call("update_temperature_ranges", "PUT", "/temperature-ranges", json={
        "refrigerated_min": 1, "refrigerated_max": 5, "frozen_min": -24, "frozen_max": -17,
        "ambient_min": 14, "ambient_max": 26})
    call("get_temperature_ranges_updated", "GET", "/temperature-ranges")

    call("create_incident", "POST", "/incidents", json={
        "title": "Fridge door", "description": "Left open", "severity": "medium", "category": "temperature"})
    call("list_incidents", "GET", "/incidents")

    call("create_batch_tracking", "POST", "/batch-tracking", json={
        "batch_number": "B1", "product_id": product["id"], "supplier_id": supplier["id"],
        "production_date": "2024-01-01", "expiry_date": "2024-01-10", "location": "Fridge"})
    call("list_batch_tracking", "GET", "/batch-tracking")

    call("create_cleaning_record", "POST", "/cleaning-records", json={
        "area": "Kitchen", "cleaning_type": "daily", "products_used": ["soap"], "notes": "done"})
    call("list_cleaning_records", "GET", "/cleaning-records")

    call("usage_report", "GET", "/usage-report")
    return steps


def test_rest_contract(client):
    steps = run_scenario(client)

    if RECORDING:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(json.dumps(steps, indent=2, sort_keys=True) + "\n")
        pytest.skip(f"baseline recorded: {len(steps)} steps")

    baseline = json.loads(FIXTURE.read_text())
    assert [s["step"] for s in steps] == [s["step"] for s in baseline], "scenario steps changed"

    problems = []
    for base, actual in zip(baseline, steps):
        label = f"{base['step']} ({base['method']} {base['path']})"
        if base["status"] != actual["status"]:
            problems.append(f"{label}: status {base['status']} -> {actual['status']}")
            continue
        base_shape = base["shape"]
        if base["step"] in APPROVED_NULL_EXCEPTIONS:
            # Approved exception (Req 9.6, see BASELINE.md): on first use these
            # fields are null instead of "str". Only this step, only these fields.
            base_shape = relax_to_null(base_shape, actual["shape"], APPROVED_NULL_EXCEPTIONS[base["step"]])
        problems += [f"{label}: {v}" for v in violations(base_shape, actual["shape"])]
    assert not problems, "\n".join(problems)
