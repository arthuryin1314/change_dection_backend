import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import Containers, pause_input_preparation, register, switch_owner, worker


pytestmark = [pytest.mark.postgres, pytest.mark.parametrize("inference_env", ["orm"], indirect=True)]


def data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def references(env, image_id):
    from crud.image.references import list_image_references

    async def list_for_image():
        async with env.sessions() as db:
            return await list_image_references(db, image_id)

    return asyncio.run(list_for_image())


def prioritize_queued_image(env, image_id):
    # Two jobs admitted in one transaction can have the same database creation time.
    with env.connection.cursor() as cursor:
        cursor.execute("""
            UPDATE inference_jobs AS job SET created_at = job.created_at - INTERVAL '1 second'
            FROM classification_results AS result
            WHERE job.result_id = result.id AND job.status = 'QUEUED' AND result.source_image_id = %s
        """, (image_id,))


@pytest.mark.parametrize("finish_shared_work", [True, False])
def test_cancelled_identification_of_a_distinct_image_releases_its_reference(inference_env, finish_shared_work):
    env = inference_env
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path) VALUES (%s,'相同内容的另一幅影像',%s) RETURNING id",
            (env.user.id, str(env.source)),
        )
        other_image, = cursor.fetchone()
    model_id = register(env)["model_id"]
    for image_id in (env.image_id, other_image):
        submitted = env.client.post("/api/identification-results", json={"image_id": image_id, "model_id": model_id})
        assert submitted.status_code == 202, submitted.text
    tasks = {task["target"]["image_id"]: task for task in data(env.client.get("/api/tasks"))["items"]}
    cancelled = tasks[env.image_id]
    other = tasks[other_image]
    path = f"/api/tasks/{cancelled['id']}"
    data(env.client.post(f"{path}/cancel", json={"expected_attempt_no": 1}))
    assert [(ref.task_id, ref.status) for ref in references(env, env.image_id)] == [(cancelled["id"], "CANCELLED")]
    preview = data(env.client.post(f"{path}/removal-preview"))
    assert preview["images"] == [{"id": env.image_id, "name": "真实影像"}]
    data(env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
    assert env.client.get(path).status_code == 404
    assert references(env, env.image_id) == []

    other_path = f"/api/tasks/{other['id']}"
    classification = worker(env, Containers())
    if finish_shared_work:
        assert asyncio.run(classification.run_once())
        assert data(env.client.get(other_path))["status"] == "SUCCEEDED"
    else:
        data(env.client.post(f"{other_path}/cancel", json={"expected_attempt_no": 1}))
        assert data(env.client.get(other_path))["status"] == "CANCELLED"
    assert not asyncio.run(classification.run_once())
    assert env.client.get(f"/api/identification-results/history/{cancelled['target']['id']}").status_code == 404
    assert references(env, env.image_id) == []


@pytest.mark.parametrize("finish_first", [True, False])
def test_removed_cancelled_identification_preserves_comparisons_using_the_same_input(inference_env, monkeypatch, finish_first):
    import rasterio
    from rasterio.transform import from_origin
    from services.change import orchestration, submissions
    from services.identification.errors import IdentificationConflictError
    from services.inference.queue import get_inference_runtime

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(env.root / "snapshots"))
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = from_origin(121, 32, 0.00001, 0.00001)
    images = pair(env)
    model_id = register(env)["model_id"]
    identified = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model_id})
    assert identified.status_code == 202, identified.text
    result_id = identified.json()["data"]["result_id"]
    (task,) = data(env.client.get("/api/tasks"))["items"]
    compared = env.client.post("/api/change-results", json={**images, "request_id": str(uuid4()), "model_id": model_id})
    assert compared.status_code == 202, compared.text
    comparison_id = compared.json()["data"]["result_id"]
    task_path = f"/api/tasks/{task['id']}"
    data(env.client.post(f"{task_path}/cancel", json={"expected_attempt_no": 1}))
    assert [(ref.kind, ref.status) for ref in references(env, env.image_id)] == [
        ("classification_change", "PROCESSING"), ("identification", "CANCELLED"),
    ]

    async def wait_for_cancelled_identification():
        async with env.sessions() as db:
            with pytest.raises(IdentificationConflictError) as cancelled:
                await get_inference_runtime().wait(db, result_id, timeout_seconds=1)
            assert cancelled.value.data["error_code"] == "TASK_CANCELLED"

    asyncio.run(wait_for_cancelled_identification())

    def complete_comparison():
        classification = worker(env, Containers())
        assert asyncio.run(classification.run_once())
        assert asyncio.run(classification.run_once())
        assert not asyncio.run(classification.run_once())
        [run_args] = scheduled
        asyncio.run(orchestration.run_change_orchestration(*run_args))

    compare_history = "/api/change-results/history"
    identification_history = "/api/identification-results/history"
    if finish_first:
        complete_comparison()
        referenced = data(env.client.post(f"{identification_history}/delete-preview", json={"result_ids": [result_id]}))
        assert [(item["reason"], [reference["result_id"] for reference in item["references"]])
                for item in referenced["excluded"]] == [("REFERENCED", [comparison_id])]
        preview = data(env.client.post(f"{compare_history}/delete-preview", json={"result_ids": [comparison_id]}))
        removed = data(env.client.post(f"{compare_history}/delete-confirm", json={"confirmation_token": preview["confirmation_token"]}))
        assert removed["deleted_ids"] == [comparison_id]
        blocked = data(env.client.post(f"{identification_history}/delete-preview", json={"result_ids": [result_id]}))
        assert blocked["excluded"] == [{"result_id": result_id, "reason": "CANCELLED_TASK", "references": []}]

    preview = data(env.client.post(f"{task_path}/removal-preview"))
    assert preview["retained_results"] == ([{"id": result_id, "name": "真实影像"}] if finish_first else [])
    data(env.client.post(f"{task_path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
    assert env.client.get(task_path).status_code == 404
    if not finish_first:
        complete_comparison()
        saved = data(env.client.get(f"{compare_history}/{comparison_id}"))
        assert saved["periods"]["before"]["result_id"] == result_id
    else:
        preview = data(env.client.post(f"{identification_history}/delete-preview", json={"result_ids": [result_id]}))
        assert preview["deletable_ids"] == [result_id]
    assert env.client.get(f"{identification_history}/{result_id}").status_code == 200


@pytest.mark.parametrize("kind", ["binary_change", "classification_change"])
def test_removing_a_cancelled_comparison_releases_both_original_images(inference_env, monkeypatch, kind):
    from services.change import submissions

    env = inference_env
    images = pair(env)
    if kind == "binary_change":
        submit(env, {**images, "model_id": register_binary(env)["model_id"]})
    else:
        monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
        submitted = env.client.post("/api/change-results", json={
            **images, "request_id": str(uuid4()), "model_id": register(env)["model_id"],
        })
        assert submitted.status_code == 202, submitted.text

    (task,) = data(env.client.get("/api/tasks"))["items"]
    path = f"/api/tasks/{task['id']}"
    data(env.client.post(f"{path}/cancel", json={"expected_attempt_no": 1}))
    for image_id in images.values():
        assert [(ref.kind, ref.status) for ref in references(env, image_id)] == [(kind, "CANCELLED")]
    preview = data(env.client.post(f"{path}/removal-preview"))
    assert {image["id"] for image in preview["images"]} == set(images.values())
    data(env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
    assert env.client.get(path).status_code == 404
    assert all(references(env, image_id) == [] for image_id in images.values())
    (message,) = data(env.client.get("/api/notifications"))["items"]
    opened = data(env.client.post(f"/api/notifications/{message['id']}/open"))
    assert opened["item"]["outcome"] == "cancelled"
    assert opened["target"]["status"] == "deleted"
    assert env.source.is_file()


def test_owner_can_remove_failed_binary_and_keep_original_images_and_old_message(inference_env):
    from utils.security.jwt_utils import create_access_token

    env = inference_env
    images = pair(env)
    submission = submit(env, {**images, "model_id": register_binary(env)["model_id"]})
    (task,) = data(env.client.get("/api/tasks"))["items"]
    path = f"/api/tasks/{task['id']}"
    assert env.client.post(f"{path}/removal-preview").status_code == 409

    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    assert asyncio.run(consumer(env, runtime).run_once())
    (message,) = data(env.client.get("/api/notifications"))["items"]
    assert message["reason"] == "变化检测超时，请查看任务详情中可用的重试或新建操作"
    preview = data(env.client.post(f"{path}/removal-preview"))
    assert {image["id"]: image["name"] for image in preview["images"]} == {
        images["before_image_id"]: "真实影像", images["after_image_id"]: "后期",
    }
    assert preview["retained_results"] == []
    payload = {"confirmation_token": preview["confirmation_token"]}
    for token in ("not-a-signed-token", create_access_token(env.user.id)):
        rejected = env.client.post(f"{path}/remove", json={"confirmation_token": token})
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["data"]["error_code"] == "TASK_REMOVAL_PREVIEW_EXPIRED"
    assert data(env.client.get(path))["status"] == "FAILED"
    for image_id in images.values():
        assert [(ref.kind, ref.task_id) for ref in references(env, image_id)] == [("binary_change", task["id"])]

    owner_id = env.user.id
    switch_owner(env)
    env.user.is_admin = True
    assert env.client.post(f"{path}/removal-preview").status_code == 404
    assert env.client.post(f"{path}/remove", json=payload).status_code == 404
    env.user.id = owner_id
    env.user.is_admin = False

    assert data(env.client.post(f"{path}/remove", json=payload)) is None
    assert env.client.get(path).status_code == 404
    assert data(env.client.get("/api/tasks"))["items"] == []
    assert env.client.get(f"{TASKS}/{submission['task_id']}").status_code == 404
    opened = data(env.client.post(f"/api/notifications/{message['id']}/open"))
    assert opened["item"]["outcome"] == "failed"
    assert opened["target"]["status"] == "deleted"
    assert env.source.is_file()
    assert (env.root / "after.tif").is_file()
    assert all(references(env, image_id) == [] for image_id in images.values())


def test_removing_a_failed_binary_task_keeps_the_other_tasks_shared_result_and_receipt(inference_env):
    env = inference_env
    model = register_binary(env)
    inputs = {**pair(env), "model_id": model["model_id"]}
    first_request = {**inputs, "request_id": str(uuid4()),
                     "selected_version_id": model["version_id"], "selected_version": "1.0.0"}
    first = submit(env, first_request)
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())
    original = data(env.client.get(f"/api/tasks/{first['personal_task_id']}"))["target"]
    assert original["request_id"] == first_request["request_id"]
    assert (original["selected_model_version_id"], original["selected_model_version"]) == (model["version_id"], "1.0.0")
    assert original["before_image_content_version"] == first["source"]["before"]["content_version"]
    assert original["after_image_content_version"] == first["source"]["after"]["content_version"]

    second_request = {**inputs, "request_id": str(uuid4())}
    second = submit(env, second_request)
    assert first["task_id"] != second["task_id"]
    retry_request = {
        "request_id": str(uuid4()), "personal_task_id": first["personal_task_id"],
        "expected_attempt_no": first["attempt_no"],
    }
    retry = env.client.post(f"{TASKS}/{first['task_id']}/retry", json=retry_request)
    assert retry.status_code in (200, 202), retry.text
    assert retry.json()["data"]["task_id"] == second["task_id"]
    assert retry.json()["data"]["personal_task_id"] == first["personal_task_id"]
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())

    def remove(task):
        path = f"/api/tasks/{task['personal_task_id']}"
        confirmation = data(env.client.post(f"{path}/removal-preview"))["confirmation_token"]
        assert data(env.client.post(f"{path}/remove", json={"confirmation_token": confirmation})) is None

    def receipt(request):
        return env.client.get(f"{TASKS}/requests/{request['request_id']}")

    def assert_deleted(response):
        assert response.status_code == 410, response.text
        assert response.json()["data"]["error_code"] == "BINARY_REQUEST_DELETED"

    messages = data(env.client.get("/api/notifications"))["items"]
    assert len(messages) == 2
    remove(second)
    assert_deleted(receipt(second_request))
    assert_deleted(env.client.post(TASKS, json=second_request))
    assert data(receipt(retry_request))["task_id"] == second["task_id"]
    assert data(receipt(first_request))["personal_task_id"] == first["personal_task_id"]
    remaining = data(env.client.get(f"/api/tasks/{first['personal_task_id']}"))
    assert [attempt["status"] for attempt in remaining["attempts"]] == ["TIMEOUT", "TIMEOUT"]
    assert remaining["target"]["threshold"] == 0.25
    assert remaining["target"]["request_id"] == retry_request["request_id"]
    for image_id in (inputs["before_image_id"], inputs["after_image_id"]):
        assert [(ref.kind, ref.task_id) for ref in references(env, image_id)] == [("binary_change", first["personal_task_id"])]
    assert [data(env.client.post(f"/api/notifications/{message['id']}/open"))["target"]["status"]
            for message in messages] == ["deleted", "available"]

    remove(first)
    assert_deleted(receipt(first_request))
    assert_deleted(receipt(retry_request))
    assert_deleted(env.client.post(f"{TASKS}/{first['task_id']}/retry", json=retry_request))
    assert env.client.get(f"{TASKS}/{second['task_id']}/result").status_code == 404
    assert references(env, inputs["before_image_id"]) == []


def test_failed_comparison_keeps_saved_identification_and_retires_all_accepted_numbers(inference_env, monkeypatch):
    from services.change import orchestration, submissions

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    source = {**pair(env), "model_id": register(env)["model_id"]}
    started = env.client.post("/api/identification-results", json={
        "image_id": source["before_image_id"], "model_id": source["model_id"],
    })
    assert started.status_code == 202, started.text
    saved_id = started.json()["data"]["result_id"]
    assert asyncio.run(worker(env, Containers()).run_once())

    first, retried, merged = [str(uuid4()) for _ in range(3)]
    results = "/api/change-results"
    assert env.client.post(results, json={**source, "request_id": first}).status_code == 202

    failure = Containers()
    failure.failure = "NONZERO_EXIT"
    classification = worker(env, failure)
    assert asyncio.run(classification.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled[0]))

    (task,) = data(env.client.get("/api/tasks?status=failed"))["items"]
    task_path = f"/api/tasks/{task['id']}"
    expired = data(env.client.post(f"{task_path}/removal-preview"))["confirmation_token"]
    retry = env.client.post(f"{results}/{first}/retry", json={"request_id": retried})
    assert retry.status_code == 202, retry.text
    active = env.client.post(f"{task_path}/remove", json={"confirmation_token": expired})
    assert active.status_code == 409 and active.json()["data"]["error_code"] == "TASK_NOT_REMOVABLE"
    alias = env.client.post(results, json={**source, "request_id": merged})
    assert alias.status_code == 202, alias.text
    assert alias.json()["data"]["result_id"] == retry.json()["data"]["result_id"]
    assert asyncio.run(classification.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled[1]))

    with env.connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO change_results (
                request_id, user_id, before_image_id, after_image_id, phase, submitted_inputs,
                calculation_version, grid_policy_version, status, lease_owner, started_at,
                heartbeat_at, completed_at, error_data, created_at
            )
            SELECT %s, user_id, before_image_id, after_image_id, 'MERGED', submitted_inputs,
                   calculation_version, grid_policy_version, 'FAILED', lease_owner, started_at,
                   heartbeat_at, completed_at, json_build_object('merged_into', id), created_at
            FROM change_results WHERE request_id=%s AND user_id=%s
        """, (merged, retried, env.user.id))

    assert [(ref.kind, ref.task_id) for ref in references(env, source["after_image_id"])] == [
        ("classification_change", task["id"]),
    ]
    preview = data(env.client.post(f"{task_path}/removal-preview"))
    assert preview["retained_results"] == [{"id": saved_id, "name": "真实影像"}]
    assert len(preview["images"]) == 2
    paused, resume = pause_input_preparation(monkeypatch, env.source)
    concurrent_retry_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as requests:
        concurrent_retry = requests.submit(env.client.post, f"{results}/{retried}/retry",
                                           json={"request_id": concurrent_retry_id})
        try:
            assert paused.wait(5)
            assert data(env.client.post(f"{task_path}/remove", json={
                "confirmation_token": preview["confirmation_token"],
            })) is None
        finally:
            resume.set()
        rejected = concurrent_retry.result(timeout=10)
    assert rejected.status_code == 410, rejected.text
    assert rejected.json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"

    assert data(env.client.get("/api/tasks?status=failed"))["items"] == []
    assert env.client.get(f"/api/identification-results/history/{saved_id}").status_code == 200
    assert references(env, source["after_image_id"]) == []
    assert [(ref.kind, ref.business_id) for ref in references(env, source["before_image_id"])] == [
        ("identification", saved_id),
    ]
    for number in (first, retried, merged):
        checked = env.client.get(f"{results}/{number}")
        replayed = env.client.post(results, json={**source, "request_id": number})
        for response in (checked, replayed):
            assert response.status_code == 410, response.text
            assert response.json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"
    assert not asyncio.run(classification.run_once())


def test_removing_failed_comparison_retires_redirected_retry_but_keeps_its_independent_winner(
    inference_env, monkeypatch,
):
    from services.change import orchestration, submissions

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    source = {**pair(env), "model_id": register(env)["model_id"]}
    results = "/api/change-results"
    first, winner, retry_alias = [str(uuid4()) for _ in range(3)]
    assert env.client.post(results, json={**source, "request_id": first}).status_code == 202
    runtime = Containers()
    runtime.failure = "NONZERO_EXIT"
    classification = worker(env, runtime)
    assert asyncio.run(classification.run_once())
    assert asyncio.run(classification.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled[0]))

    winning = env.client.post(results, json={**source, "request_id": winner})
    assert winning.status_code == 202, winning.text
    redirected = env.client.post(f"{results}/{first}/retry", json={"request_id": retry_alias})
    assert redirected.status_code == 202, redirected.text
    assert redirected.json()["data"]["result_id"] == winning.json()["data"]["result_id"]
    (task,) = data(env.client.get("/api/tasks?status=failed"))["items"]
    path = f"/api/tasks/{task['id']}"
    preview = data(env.client.post(f"{path}/removal-preview"))
    data(env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}))

    replay = env.client.get(f"{results}/{retry_alias}")
    assert replay.status_code == 410, replay.text
    assert replay.json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"
    assert env.client.get(f"{results}/{winner}").status_code == 202
    (active,) = data(env.client.get("/api/tasks?status=active"))["items"]
    assert active["target"]["id"] == winner
    assert [ref.task_id for ref in references(env, source["after_image_id"])] == [active["id"]]


def test_removing_failed_comparison_keeps_independent_partial_history_and_source_files(inference_env, monkeypatch):
    import rasterio
    from rasterio.transform import from_origin

    from services.change import orchestration, submissions

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = from_origin(121, 32, 0.00001, 0.00001)
    images = pair(env)
    payload = {**images, "model_id": register(env)["model_id"]}
    results = "/api/change-results"

    def submit_comparison():
        submitted = env.client.post(results, json={**payload, "request_id": str(uuid4())})
        assert submitted.status_code == 202, submitted.text
        return submitted.json()["data"]

    def fail_matrix(*args):
        raise RuntimeError("受控矩阵计算失败")

    first = submit_comparison()
    classification = worker(env, Containers())
    assert asyncio.run(classification.run_once())
    assert asyncio.run(classification.run_once())
    with monkeypatch.context() as faults:
        faults.setattr(orchestration, "compute_transition_matrix_m2", fail_matrix)
        asyncio.run(orchestration.run_change_orchestration(*scheduled[0]))
    first_task = f"/api/tasks/{first['task_id']}"
    assert data(env.client.get(first_task))["status"] == "FAILED"

    from services.change import mapping_execution

    def fail_map(*args, **kwargs):
        raise OSError("受控制图写入失败")

    second = submit_comparison()
    assert second["result_id"] != first["result_id"]
    for period in ("before", "after"):
        assert second["periods"][period]["source"] == "REUSED"
    assert not asyncio.run(classification.run_once())
    monkeypatch.setattr(mapping_execution, "_prepare", fail_map)
    asyncio.run(orchestration.run_change_orchestration(*scheduled[1]))
    history_path = f"{results}/history/{second['result_id']}"
    saved = data(env.client.get(history_path))
    assert (saved["matrix_status"], saved["mapping_status"]) == ("READY", "FAILED")
    assert data(env.client.get(f"/api/tasks/{second['task_id']}"))["status"] == "PARTIAL"

    period_ids = {period: saved["periods"][period]["result_id"] for period in ("before", "after")}
    protected_files = [env.source, env.root / "after.tif", *(
        env.root / "results" / result_id / filename for result_id in period_ids.values()
        for filename in ("classes.tif", "valid_mask.tif")
    )]
    original_bytes = {path: path.read_bytes() for path in protected_files}
    preview = data(env.client.post(f"{first_task}/removal-preview"))
    assert {item["id"] for item in preview["retained_results"]} == set(period_ids.values())
    data(env.client.post(f"{first_task}/remove", json={"confirmation_token": preview["confirmation_token"]}))

    assert env.client.get(first_task).status_code == 404
    assert env.client.get(f"{results}/{first['request_id']}").status_code == 410
    preserved = data(env.client.get(history_path))
    assert (preserved["matrix_m2"], preserved["calculated_at"], preserved["mapping_status"]) == (
        saved["matrix_m2"], saved["calculated_at"], "FAILED",
    )
    assert {path: path.read_bytes() for path in protected_files} == original_bytes

    identification = "/api/identification-results/history"
    for period, result_id in period_ids.items():
        image_id = images[f"{period}_image_id"]
        assert {(ref.kind, ref.business_id, ref.task_id, ref.status) for ref in references(env, image_id)} == {
            ("classification_change", str(second["result_id"]), second["task_id"], "PARTIAL"),
            ("identification", result_id, None, "SUCCEEDED"),
        }
        assert env.client.get(f"{identification}/{result_id}").status_code == 200
        blocked = data(env.client.post(f"{identification}/delete-preview", json={"result_ids": [result_id]}))
        assert blocked["deletable_ids"] == []
        [excluded] = blocked["excluded"]
        assert excluded["reason"] == "REFERENCED"
        assert [ref["result_id"] for ref in excluded["references"]] == [second["result_id"]]


@pytest.mark.parametrize("shared_after", [False, True])
def test_failed_comparison_preserves_a_queued_period_until_safe_to_remove(inference_env, monkeypatch, shared_after):
    from model_worker.runtime import RuntimeFailure
    from services.change import orchestration, submissions

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    images = pair(env)
    model_id = register(env)["model_id"]
    response = env.client.post("/api/change-results", json={
        **images, "model_id": model_id, "request_id": str(uuid4()),
    })
    assert response.status_code == 202, response.text
    assert response.json()["data"]["periods"]["after"]["task_status"] == "QUEUED"
    prioritize_queued_image(env, images["before_image_id"])
    if shared_after:
        submitted = env.client.post("/api/identification-results", json={
            "image_id": images["after_image_id"], "model_id": model_id,
        })
        assert submitted.status_code == 202, submitted.text
        (standalone,) = data(env.client.get("/api/tasks?kind=identification"))["items"]

    runtime = Containers()
    runtime.failure = "NONZERO_EXIT"
    classification = worker(env, runtime)
    assert asyncio.run(classification.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled[0]))
    (failed,) = data(env.client.get("/api/tasks?kind=classification_change&status=failed"))["items"]
    path = f"/api/tasks/{failed['id']}"

    if not shared_after:
        for response in (
            env.client.post(f"{path}/removal-preview"),
            env.client.post(f"{path}/remove", json={"confirmation_token": "token"}),
        ):
            assert response.status_code == 409, response.text
            assert response.json()["data"]["error_code"] == "TASK_REMOVAL_PENDING"
        assert data(env.client.get(path))["status"] == "FAILED"

        def cleanup_blocked(_name):
            raise PermissionError("test workspace is busy")

        with monkeypatch.context() as blocked:
            blocked.setattr(runtime, "cleanup", cleanup_blocked)
            with pytest.raises(RuntimeFailure, match="停止消费队列"):
                asyncio.run(classification.run_once())
        cleaning = env.client.post(f"{path}/removal-preview")
        assert cleaning.status_code == 409
        assert cleaning.json()["data"]["error_code"] == "TASK_REMOVAL_PENDING"
        asyncio.run(classification.recover())

    preview = data(env.client.post(f"{path}/removal-preview"))
    data(env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
    assert env.client.get(path).status_code == 404
    assert references(env, images["before_image_id"]) == []
    if shared_after:
        assert asyncio.run(classification.run_once())
        assert data(env.client.get(f"/api/tasks/{standalone['id']}"))["status"] == "FAILED"
        assert [ref.task_id for ref in references(env, images["after_image_id"])] == [standalone["id"]]
    else:
        assert references(env, images["after_image_id"]) == []


@pytest.mark.parametrize("period_succeeds", [True, False])
def test_preview_rechecks_an_unshared_period_finishing_during_read(
    inference_env, monkeypatch, period_succeeds,
):
    from services.change import orchestration, submissions
    from services.personal_tasks import removal

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    images = pair(env)
    with env.connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO images (user_id,image_name,img_path,capture_date)
            VALUES (%s,'另一前期',%s,'2025-01-01') RETURNING id
        """, (env.user.id, str(env.source)))
        other_before, = cursor.fetchone()

    model_id = register(env)["model_id"]
    request_a, request_b = str(uuid4()), str(uuid4())
    for before, request_id in ((images["before_image_id"], request_a), (other_before, request_b)):
        submitted = env.client.post("/api/change-results", json={
            "before_image_id": before, "after_image_id": images["after_image_id"],
            "model_id": model_id, "request_id": request_id,
        })
        assert submitted.status_code == 202, submitted.text

    prioritize_queued_image(env, images["before_image_id"])
    failure = Containers()
    failure.failure = "NONZERO_EXIT"
    assert asyncio.run(worker(env, failure).run_once())
    for orchestration_args in scheduled:
        asyncio.run(orchestration.run_change_orchestration(*orchestration_args))
    tasks = {task["target"]["id"]: task for task in data(env.client.get("/api/tasks?status=failed"))["items"]}
    path_a, path_b = (f"/api/tasks/{tasks[request_id]['id']}" for request_id in (request_a, request_b))
    preview_a = data(env.client.post(f"{path_a}/removal-preview"))
    assert preview_a["retained_results"] == []
    preview_b = data(env.client.post(f"{path_b}/removal-preview"))
    data(env.client.post(f"{path_b}/remove", json={"confirmation_token": preview_b["confirmation_token"]}))
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT submitted_inputs->'after'->>'result_id' FROM change_results WHERE request_id=%s",
                       (request_a,))
        after_result_id, = cursor.fetchone()

    get_job = removal.get_classification_job
    final_runtime = Containers()
    if not period_succeeds:
        final_runtime.failure = "NONZERO_EXIT"

    async def finish_worker_before_reading_job(db, result_id, *, lock):
        if not lock and result_id == after_result_id:
            assert await asyncio.wait_for(worker(env, final_runtime).run_once(), timeout=10)
        return await get_job(db, result_id, lock=lock)

    with monkeypatch.context() as during_preview:
        during_preview.setattr(removal, "get_classification_job", finish_worker_before_reading_job)
        checked = env.client.post(f"{path_a}/removal-preview")
    if not period_succeeds:
        refreshed = data(checked)
        assert refreshed["retained_results"] == []
        data(env.client.post(f"{path_a}/remove", json={"confirmation_token": refreshed["confirmation_token"]}))
        assert references(env, images["after_image_id"]) == []
        return

    assert checked.status_code == 409, checked.text
    assert checked.json()["data"]["error_code"] == "TASK_REMOVAL_PENDING"
    assert data(env.client.get(path_a))["status"] == "FAILED"
    stale = env.client.post(f"{path_a}/remove", json={"confirmation_token": preview_a["confirmation_token"]})
    assert stale.status_code == 409
    assert stale.json()["data"]["error_code"] == "TASK_REMOVAL_PREVIEW_EXPIRED"

    refreshed = data(env.client.post(f"{path_a}/removal-preview"))
    assert refreshed["retained_results"] == [{"id": after_result_id, "name": "后期"}]
    data(env.client.post(f"{path_a}/remove", json={"confirmation_token": refreshed["confirmation_token"]}))
    assert env.client.get(f"/api/identification-results/history/{after_result_id}").status_code == 200


def test_merged_comparison_releases_its_distinct_period_after_its_retry_receipt_is_retired(inference_env, monkeypatch):
    from services.change import orchestration, submissions

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    verify = orchestration.verify_classification_periods
    frozen, resume = Event(), Event()
    winning_result = None

    async def wait_after_freeze(db, row):
        if row.id == winning_result and not frozen.is_set():
            frozen.set()
            assert await asyncio.to_thread(resume.wait, 10)
        return await verify(db, row)

    monkeypatch.setattr(orchestration, "verify_classification_periods", wait_after_freeze)
    images = pair(env)
    source = {**images, "model_id": register(env)["model_id"]}
    results = "/api/change-results"
    first, winner, merged = str(uuid4()), str(uuid4()), str(uuid4())
    original = env.client.post(results, json={**source, "request_id": first})
    assert original.status_code == 202, original.text
    runtime = Containers()
    runtime.failure = "NONZERO_EXIT"
    classification = worker(env, runtime)
    assert asyncio.run(classification.run_once())
    assert asyncio.run(classification.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled[0]))
    (original_task,) = data(env.client.get("/api/tasks?kind=classification_change&status=failed"))["items"]
    original_path = f"/api/tasks/{original_task['id']}"
    winning = env.client.post(results, json={**source, "request_id": winner})
    assert winning.status_code == 202, winning.text
    winning_result = winning.json()["data"]["result_id"]
    prioritize_queued_image(env, images["before_image_id"])

    def run_winner():
        asyncio.run(orchestration.run_change_orchestration(*scheduled[1]))

    with ThreadPoolExecutor(max_workers=1) as runners:
        winning_attempt = runners.submit(run_winner)
        try:
            assert frozen.wait(5)
            assert asyncio.run(classification.run_once())
            duplicate = env.client.post(f"{results}/{first}/retry", json={"request_id": merged})
            assert duplicate.status_code == 202, duplicate.text
            assert duplicate.json()["data"]["result_id"] != winning_result
            asyncio.run(orchestration.run_change_orchestration(*scheduled[2]))
            merged_receipt = env.client.get(f"{results}/{merged}")
            assert merged_receipt.status_code == 202
            assert merged_receipt.json()["data"]["result_id"] == winning_result
            with env.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT phase, submitted_inputs->'before'->>'result_id' FROM change_results
                    WHERE request_id IN (%s, %s) ORDER BY id
                """, (winner, merged))
                (_, winning_before), (phase, merged_before) = cursor.fetchall()
            assert phase == "MERGED"
            assert winning_before != merged_before

            original_preview = data(env.client.post(f"{original_path}/removal-preview"))
            data(env.client.post(f"{original_path}/remove", json={
                "confirmation_token": original_preview["confirmation_token"],
            }))
            assert env.client.get(f"{results}/{merged}").status_code == 410
            assert env.client.get(f"{results}/{winner}").status_code == 202
            prioritize_queued_image(env, images["after_image_id"])
            assert asyncio.run(classification.run_once())
        finally:
            resume.set()
        winning_attempt.result(timeout=10)

    (failed,) = data(env.client.get("/api/tasks?kind=classification_change&status=failed"))["items"]
    path = f"/api/tasks/{failed['id']}"
    pending = env.client.post(f"{path}/removal-preview")
    assert pending.status_code == 409, pending.text
    assert pending.json()["data"]["error_code"] == "TASK_REMOVAL_PENDING"
    assert [(ref.kind, ref.task_id) for ref in references(env, images["before_image_id"])] == [
        ("classification_change", failed["id"]),
    ]
    assert asyncio.run(classification.run_once())
    preview = data(env.client.post(f"{path}/removal-preview"))
    data(env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
    assert references(env, images["before_image_id"]) == []
    assert references(env, images["after_image_id"]) == []
    assert env.client.get(f"{results}/{merged}").status_code == 410


def test_independent_old_and_new_failures_release_same_image_one_at_a_time(inference_env):
    env = inference_env
    model_id = register(env)["model_id"]
    started = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model_id})
    assert started.status_code == 202, started.text
    new_result = started.json()["data"]["result_id"]
    failure = Containers()
    failure.failure = "TIMEOUT"
    assert asyncio.run(worker(env, failure).run_once())

    old_result = uuid4().hex
    with env.connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO classification_results (
                id, user_id, source_image_id, source_snapshot, identity_sha256, image_content_sha256,
                weight_content_sha256, inference_parameters, classification_scheme_version, pipeline_version,
                grid_policy_version, status, started_at, heartbeat_at, lease_owner, completed_at, created_at
            )
            SELECT %s, user_id, source_image_id, '{"image":{"name":"真实影像"}}', identity_sha256,
                   image_content_sha256, weight_content_sha256, inference_parameters, classification_scheme_version,
                   pipeline_version, grid_policy_version, 'FAILED', started_at, heartbeat_at, lease_owner,
                   completed_at, created_at - INTERVAL '1 day'
            FROM classification_results WHERE id = %s
        """, (old_result, new_result))
        cursor.execute(Path("migrations/027_personal_tasks.sql").read_text(encoding="utf-8"))
        cursor.execute("""
            UPDATE personal_task_attempts SET status='PROCESSING', finished_at=NULL WHERE business_id=%s
        """, (old_result,))

    tasks = data(env.client.get("/api/tasks?status=failed"))["items"]
    new, old = tasks
    assert new["target"]["id"] == new_result and old["target"]["id"] == old_result
    assert old["legacy_unverified"] is True
    assert data(env.client.get(f"/api/tasks/{old['id']}"))["retry_unavailable_reason"]
    old_path, new_path = f"/api/tasks/{old['id']}", f"/api/tasks/{new['id']}"
    preview = data(env.client.post(f"{old_path}/removal-preview"))
    assert preview["images"] == [{"id": env.image_id, "name": "真实影像"}]
    assert preview["retained_results"] == []
    cross_task = env.client.post(f"{new_path}/remove", json={"confirmation_token": preview["confirmation_token"]})
    assert cross_task.status_code == 409, cross_task.text
    assert cross_task.json()["data"]["error_code"] == "TASK_REMOVAL_PREVIEW_EXPIRED"
    assert {ref.task_id for ref in references(env, env.image_id)} == {old["id"], new["id"]}

    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET image_name='改名后' WHERE id=%s", (env.image_id,))
    stale = env.client.post(f"{old_path}/remove", json={"confirmation_token": preview["confirmation_token"]})
    assert stale.status_code == 409
    assert stale.json()["data"]["error_code"] == "TASK_REMOVAL_PREVIEW_EXPIRED"
    assert {ref.task_id for ref in references(env, env.image_id)} == {old["id"], new["id"]}

    for path, remaining in ((old_path, [new_result]), (new_path, [])):
        preview = data(env.client.post(f"{path}/removal-preview"))
        data(env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
        assert [ref.business_id for ref in references(env, env.image_id)] == remaining
    assert env.source.is_file()


def test_removing_primary_identification_preserves_other_image_and_shared_job(inference_env):
    env = inference_env
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path) VALUES (%s,'另存影像',%s) RETURNING id",
            (env.user.id, str(env.source)),
        )
        other_image, = cursor.fetchone()
    model_id = register(env)["model_id"]
    for image_id in (env.image_id, other_image):
        response = env.client.post("/api/identification-results", json={"image_id": image_id, "model_id": model_id})
        assert response.status_code == 202, response.text

    runtime = Containers()
    runtime.failure = "TIMEOUT"
    shared = worker(env, runtime)
    assert asyncio.run(shared.run_once())
    assert not asyncio.run(shared.run_once())
    tasks = data(env.client.get("/api/tasks?status=failed"))["items"]
    other, primary = tasks
    assert [task["target"]["image_id"] for task in tasks] == [other_image, env.image_id]
    primary_path = f"/api/tasks/{primary['id']}"
    preview = data(env.client.post(f"{primary_path}/removal-preview"))
    data(env.client.post(f"{primary_path}/remove", json={"confirmation_token": preview["confirmation_token"]}))
    assert references(env, env.image_id) == []
    assert [ref.task_id for ref in references(env, other_image)] == [other["id"]]
    detail = data(env.client.get(f"/api/tasks/{other['id']}"))
    assert detail["status"] == "FAILED"
    assert detail["failure_reason"]
    assert data(env.client.get(f"/api/identification-results/{other['target']['id']}"))["status"] == "FAILED"
