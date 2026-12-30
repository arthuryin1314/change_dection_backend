VECTOR_URL = "/api/exports/vector"


def vector_request(source, result_id, file_format="gpkg"):
    return {"source": source, "result_id": str(result_id), "format": file_format}


def process_export(env, payload):
    response = env.client.post(VECTOR_URL, json=payload)
    assert response.status_code == 202, response.text
    row = response.json()["data"]
    assert row["status"] == "queued"
    assert env.client.portal.call(env.client.app.state.vector_exports.process_next)
    return env.client.get(f"/api/exports/{row['id']}").json()["data"]


def download_product(env, payload):
    row = process_export(env, payload)
    assert row["status"] == "ready", row
    grant = env.client.post(f"/api/exports/{row['id']}/download")
    assert grant.status_code == 200, grant.text
    return env.client.get(grant.json()["data"]["url"])
