# 模型删除受阻引用明细验收

截至 2026-12-05，模型删除受阻时按模型版本列出引用。当前登录账号显示「你」，其他账号显示用户名和完整手机号。每个账号显示记录类型和数量。管理员可以从「系统模型库」查看明细，原业务页面待用户验收。

## 原业务系统页面验收

1. 在 PyCharm 启动平时使用的后端，打开原业务前端。用管理员登录「系统模型库」，选择已有历史或仍有推理任务的模型。若有多版本和多账号数据，优先使用这样的模型。
2. 点击「删除模型」并确认。核对弹窗中的版本号、本人「你」、其他账号的完整用户名和手机号，以及各账号的记录类型和数量。成功结果在相应历史类型中计一次。仍在处理、待清理或仍固定模型版本的失败任务单独列出。仍在构建或验证的版本及未清理的构建尝试显示在所属版本下。
3. 关闭明细并打开另一模型的删除操作，确认弹窗只展示当次请求的引用。检查前一个模型仍在目录，相应结果仍可打开。
4. 使用普通账号打开系统模型库，确认目录可查看，页面没有删除操作。普通账号直接请求删除接口也会返回 403。

## 隔离验证

后端沿用现有数据库结构。正式 API 在已知引用受阻时返回 409，并携带按版本、账号和类型汇总的明细。分类对比采用任务保存的模型版本，来源识别作业承担原有外键保护。已完成的构建尝试可按原流程清理。二值失败任务完成资源清理后按原流程释放版本，识别失败任务仍可能保留版本供重试，明细会显示这一引用。

从后端仓库根目录运行以下命令。项目脚本创建独立临时 PostgreSQL 数据库并在完成后删除。

```powershell
& E:/anaconda3/envs/change-detection-web/python.exe scripts/verify_torch_free_backend.py `
    tests/test_model_deletion_references_postgres.py `
    tests/test_model_package_upload_postgres.py `
    tests/test_system_model_permissions.py `
    tests/test_inference_worker.py::test_pinned_production_job_is_queued_then_succeeds_and_can_render_preview `
    tests/test_binary_change_tasks.py::test_timed_out_task_protects_model_until_worker_confirms_cleanup `
    tests/test_binary_change_tasks.py::test_account_closure_keeps_version_protected_until_failed_container_is_cleaned -q
if ($LASTEXITCODE -ne 0) { throw '模型删除引用明细验收失败' }
```

自动验证使用真实 Bearer 登录校验、正式 API 异常处理和 PostgreSQL 两种数据库初始化。覆盖多版本、多账号、完整手机号、无权限账号无法获得明细、成功结果与对应作业只计一次、失败和待清理任务、受阻后模型资产与记录保持可读，以及无引用模型的原有删除行为。用户名有唯一约束，使用仅大小写不同的两个账号验证按账号 ID 归组。

后端组合验证 46 项通过，0 项跳过，退出码 0。无 Torch 的 ASGI 应用启动和关闭通过，隔离库 `torch_free_check_adaf30d0b430468c81a40109d7530316` 已删除。

前端模型目录页面回归 29 项通过，类型检查、修改文件的只读 lint 和生产构建通过。构建仍有大于 500 kB 的分块提示。
