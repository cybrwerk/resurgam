def test_validation_error_names_the_field_and_rule(client, platform_admin_headers):
    response = client.post(
        "/api/v1/customers",
        json={"name": "Acme AG", "slug": "Acme AG", "debitor_number": "D-1", "match_code": "ACM"},
        headers=platform_admin_headers,
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "validation_error"
    assert body["message"].startswith("slug: ")
    assert body["details"]["errors"][0]["field"] == "slug"
    assert body["correlation_id"]


def test_validation_error_never_echoes_submitted_values(client, platform_admin_headers):
    # A wrong-typed field next to a secret-looking value: the response must
    # explain the problem without repeating what was sent.
    response = client.post(
        "/api/v1/pbs-instances",
        json={
            "display_name": "x",
            "host": "pbs.example",
            "port": "not-a-port",
            "api_token": "root@pam!t:super-secret-value",
        },
        headers=platform_admin_headers,
    )
    assert response.status_code == 422
    assert "super-secret-value" not in response.text
    assert "not-a-port" not in response.text


def test_openapi_documents_the_real_422_body(client):
    """/docs used to show FastAPI's `{"detail": [...]}` for every 422, while
    the API answers with ErrorResponse (0.3.3 function test)."""
    spec = client.get("/api/openapi.json").json()
    schemas = spec["components"]["schemas"]
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    assert set(schemas["ErrorResponse"]["properties"]) == {"code", "message", "correlation_id", "details"}
    documented = [
        op["responses"]["422"]
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and "422" in op.get("responses", {})
    ]
    assert documented
    for response in documented:
        content = response["content"]["application/json"]
        assert content["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
        assert content["example"]["code"] == "validation_error"

    real = client.post("/api/v1/auth/local-login", json={"email": "x@example.com"}).json()
    assert set(real) == set(schemas["ErrorResponse"]["properties"])
