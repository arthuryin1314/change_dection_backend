# #73 二值后台任务手动验收

以下步骤在 PowerShell 7 中运行，使用独立 PostgreSQL/PostGIS 验收库、两个临时账号和真实 HANet 包。后端环境须能创建临时库，Docker 的 GPU 和批准镜像须可用。所有相对路径以 `E:/change_detection/change_detection_backend` 为起点。下面的临时库通过应用启动自动建表。已有业务库升级时，先执行 `migrations/014_binary_change_tasks.sql`，并在开放二值提交前将消费此队列的推理 Worker 全部更新到本版本。旧 Worker 只认识分类任务。

## 启动验收服务

```powershell
Set-Location E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$samples = 'E:/change_detection/模型库/变化检测/ticket-72-acceptance'
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket73-live --port 8273 `
  --image "$samples/before.tif" --image "$samples/after-partial.tif" --image "$samples/after-empty.tif" serve
```

服务启动后，在第二个 PowerShell 窗口进入同一后端目录。登录隔离管理员，上传模型，再用独立构建 Worker 验证它。

```powershell
Set-Location E:/change_detection/change_detection_backend
$py = 'E:/anaconda3/envs/change-detection-web/python.exe'
$api = 'http://127.0.0.1:8273/api'
$envFile = '.tmp/ticket73-live/worker.env'
$config = 'model_worker/runtime-profiles.example.json'
function Get-Headers($phone) {
    $login = Invoke-RestMethod "$api/users/login" -Method Post -ContentType 'application/json' -Body (@{telNum=$phone; password='Ticket58Pass1'} | ConvertTo-Json)
    @{Authorization="Bearer $($login.data.token)"}
}
$headers = Get-Headers '13900000058'
$zip = Get-Item 'E:/change_detection/模型库/变化检测/hanet-1.1.0.zip'
$model = (Invoke-RestMethod "$api/models/upload" -Method Post -Headers $headers -Form @{model_name='验收 HANet'; file=$zip}).data
& $py -X utf8 -m model_worker --env-file $envFile --config $config --work-dir .tmp/ticket73-live/build-jobs --once
if ($LASTEXITCODE -ne 0) { throw '构建 Worker 执行失败' }
$version = "$api/models/$($model.model_id)/versions/$($model.version_id)"
(Invoke-RestMethod "$version/diagnostics" -Headers $headers).data.status
Invoke-RestMethod "$version/production" -Method Post -Headers $headers
```

预期版本状态为 `AVAILABLE`。后续用同一个终端继续操作。

## 提交、离开、回来查结果

```powershell
$images = (Get-Content .tmp/ticket73-live/state.json -Raw -Encoding utf8 | ConvertFrom-Json).images | Where-Object user_phone -eq '13900000058'
$pair = @{before_image_id=($images | Where-Object name -eq 'before').image_id; after_image_id=($images | Where-Object name -eq 'after-partial').image_id; model_id=$model.model_id}
$tasks = "$api/binary-change-tasks"
function Submit-Pair($pair) {
    (Invoke-RestMethod $tasks -Method Post -Headers $headers -ContentType 'application/json' -Body ($pair | ConvertTo-Json)).data
}
function Invoke-Inference {
    & $py -X utf8 -m inference_worker --env-file $envFile --config $config --work-dir .tmp/ticket73-live/inference-jobs --once
    if ($LASTEXITCODE -ne 0) { throw '推理 Worker 执行失败' }
}
$first = Submit-Pair $pair
$second = Submit-Pair $pair
$first.task_id -eq $second.task_id
$task = "$tasks/$($first.task_id)"
(Invoke-RestMethod $task -Headers $headers).data.status
Invoke-Inference
$result = (Invoke-RestMethod "$task/result" -Headers $headers).data
$result.source.model | Format-List version, version_id, threshold
$result.artifact | Format-List width, height, crs, transform, valid_pixels, nodata
Invoke-WebRequest ("http://127.0.0.1:8273" + $result.raster_url) -Headers $headers -OutFile .tmp/ticket73-live/result.tif
(Submit-Pair $pair).status
Invoke-Inference
```

预期两次提交返回同一 ID。状态先为 `QUEUED`，第一次推理处理一项。结果为 HANet `1.1.0`、阈值 `0.5`。用 GIS 打开下载文件，应为 EPSG:32650、20 列 × 16 行、1 米像素，139 个有效像素，181 个 NoData。可与样例目录中的 `hanet-partial-mask.tif` 对照。再次提交直接返回 `SUCCEEDED`，第二次 Worker 输出 `{"processed": false}`。

## 验证成果丢失后只重算一次

保留刚下载的参考文件，在本次临时库的存储目录中将服务端成果改名，再重复提交。

```powershell
$scratch = (Get-Content .tmp/ticket73-live/state.json -Raw -Encoding utf8 | ConvertFrom-Json).scratch
$served = Join-Path $scratch "artifacts/binary-change/$($first.task_id)/binary.tif"
Rename-Item -LiteralPath $served -NewName 'binary.saved.tif'
(Submit-Pair $pair).status
(Submit-Pair $pair).task_id -eq $first.task_id
Invoke-Inference
Invoke-Inference
(Invoke-RestMethod "$task/result" -Headers $headers).data.status
(Invoke-RestMethod "$tasks/history" -Headers $headers).data.total
```

预期返回 `QUEUED`、相同的任务 ID，两次 Worker 分别报告处理一项和零项。重算后的状态为 `SUCCEEDED`，成功历史仍只有一条。

## 失败、账号隔离和版本切换

- 将 `$pair.after_image_id` 改为 `($images | Where-Object name -eq 'after-empty').image_id`，重新提交并运行 `Invoke-Inference`。查新任务状态，预期 `FAILED`，失败原因提示重新选择两幅有共同有效区域的影像。`GET /api/binary-change-tasks/history` 应仍只有一次成功。
- 以 `Get-Headers '13900000059'` 取得另一个临时账号的请求头，查询第一个账号的 `$task` 和 `"$task/result"`，两次均应返回 HTTP 404。
- 对同一逻辑模型准备权重、阈值都能区分的两个可用版本。选 V1 并提交一组新输入，选 V2 后再提交同一组。两个任务 ID 应不同。分别执行 Worker 后，两个结果的 `source.model.version_id` 与 `threshold` 应各自对应提交时的版本。#72 的 HANet 和 Changer 是两个独立模型，阈值均为 0.5。要复现切换恰好发生在提交事务中间的情况，以及运行中切换、并发重算和清理失败，请运行下面的受控验收。

```powershell
& $py -X utf8 scripts/verify_torch_free_backend.py tests/binary_change/test_binary_change_tasks.py tests/binary_change/test_binary_worker.py tests/binary_change/test_binary_artifacts.py -q
```

## 收尾

```powershell
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket73-live stop
```

等第一个终端的 `serve` 退出，再核对临时库、Worker 凭据、容器及工作目录均已清理。

```powershell
& $py -X utf8 tests/acceptance/model_worker_acceptance.py --directory .tmp/ticket73-live check
```
