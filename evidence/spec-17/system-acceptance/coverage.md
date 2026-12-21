# #54 审查索引

[Spec V1.1](https://github.com/arthuryin1314/change_detection/issues/17) · [系统验收](README.md)

以下按工单原文“对应 Spec”反查责任和证据。索引仅表示可追溯。每项的验证层级、版本、未测边界以对应记录和本次报告为准。点击编号查看专项资料，跨仓采用前端基准提交的固定链接。

## 工单与验收来源

| 工单 | 记录 | 补验及结论 |
|---|---|---|
| [#19 F01 前端统一检查入口](https://github.com/arthuryin1314/change_detection/issues/19) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/19#issuecomment-7828214385) |
| [#20 F02 分类对比超时、404、暂停与恢复](https://github.com/arthuryin1314/change_detection/issues/20) | [记录](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| [#21 F03A API、类型、工具、资源归位](https://github.com/arthuryin1314/change_detection/issues/21) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/21#issuecomment-7829709443) |
| [#22 F03B 页面、组件、组合函数归位](https://github.com/arthuryin1314/change_detection/issues/22) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/22#issuecomment-7831065884) |
| [#23 F04 会话与身份一致性](https://github.com/arthuryin1314/change_detection/issues/23) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/23#issuecomment-7832312413) |
| [#24 F05 账号表单与 Layout 弹窗](https://github.com/arthuryin1314/change_detection/issues/24) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/24#issuecomment-7834411135) |
| [#25 F06 路由模块与自动菜单](https://github.com/arthuryin1314/change_detection/issues/25) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/25#issuecomment-7835848535) |
| [#26 F07 注销与退出反馈](https://github.com/arthuryin1314/change_detection/issues/26) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-26-account-closure.md) | [评论 2](https://github.com/arthuryin1314/change_detection/issues/26#issuecomment-7901279590) · [评论 1](https://github.com/arthuryin1314/change_detection/issues/26#issuecomment-7836734685) |
| [#27 F08 生产模型目录](https://github.com/arthuryin1314/change_detection/issues/27) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/27#issuecomment-7838612960) |
| [#28 F09 影像变更通知](https://github.com/arthuryin1314/change_detection/issues/28) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/28#issuecomment-7841129410) |
| [#29 F10 七个地图场景与资源来源解耦](https://github.com/arthuryin1314/change_detection/issues/29) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-29-map-scenes.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/29#issuecomment-7842889749) |
| [#30 F11 下载保存与错误解析](https://github.com/arthuryin1314/change_detection/issues/30) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/30#issuecomment-7860048183) |
| [#31 F12 两类历史回归与二值结果不可用交互](https://github.com/arthuryin1314/change_detection/issues/31) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/31#issuecomment-7860320477) |
| [#32 F13 两期进度展示](https://github.com/arthuryin1314/change_detection/issues/32) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md) | [评论 2](https://github.com/arthuryin1314/change_detection/issues/32#issuecomment-7901116690) · [评论 1](https://github.com/arthuryin1314/change_detection/issues/32#issuecomment-7861358058) |
| [#33 F14 面积偏好与报告单位](https://github.com/arthuryin1314/change_detection/issues/33) | [记录](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) | [评论 2](https://github.com/arthuryin1314/change_detection/issues/33#issuecomment-7901426295) · [评论 1](https://github.com/arthuryin1314/change_detection/issues/33#issuecomment-7861887194) |
| [#34 S01 后端分级检查、防误写与性能基线](https://github.com/arthuryin1314/change_detection/issues/34) | [记录](../checks/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/34#issuecomment-7862348848) |
| [#35 S02 平台测试与模型源码解耦](https://github.com/arthuryin1314/change_detection/issues/35) | [记录](../platform-tests/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/35#issuecomment-7862736812) |
| [#36 S03 旧推理路径退役](https://github.com/arthuryin1314/change_detection/issues/36) | [记录](../retire-legacy-inference/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/36#issuecomment-7863305382) |
| [#37 S04 模型材料迁出](https://github.com/arthuryin1314/change_detection/issues/37) | [记录](../model-archive/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/37#issuecomment-7865337500) |
| [#38 S05 公共测试夹具与目录规则](https://github.com/arthuryin1314/change_detection/issues/38) | [记录](../shared-test-fixtures/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/38#issuecomment-7865935614) |
| [#39 S06A 公共工具、账号、短信归位](https://github.com/arthuryin1314/change_detection/issues/39) | [记录](../common-account-sms/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/39#issuecomment-7866816256) |
| [#40 S06B 识别、对比、二值、历史归位](https://github.com/arthuryin1314/change_detection/issues/40) | [记录](../detection-modules/README.md) | 见仓内证据 |
| [#41 S07 模型与推理归位](https://github.com/arthuryin1314/change_detection/issues/41) | [记录](../model-inference/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/41#issuecomment-7882429020) |
| [#42 S08 正式配置与环境清理](https://github.com/arthuryin1314/change_detection/issues/42) | [记录](../runtime-config/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/42#issuecomment-7904337909) |
| [#43 S09A 影像提交结果不确定时的误删修复](https://github.com/arthuryin1314/change_detection/issues/43) | [记录](../image-commit-recovery/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/43#issuecomment-7879326521) |
| [#44 S09B 影像与资源清理归位](https://github.com/arthuryin1314/change_detection/issues/44) | [记录](../image-resource/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/44#issuecomment-7881211721) |
| [#45 S10 账号服务抽取](https://github.com/arthuryin1314/change_detection/issues/45) | [记录](../account-services/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/45#issuecomment-7901898322) |
| [#46 S11 历史清理持久化与引用保护](https://github.com/arthuryin1314/change_detection/issues/46) | [记录](../history-cleanup/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/46#issuecomment-7882880288) |
| [#47 S12 任务受理与注销并发保护](https://github.com/arthuryin1314/change_detection/issues/47) | [记录](../task-admission/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/47#issuecomment-7883817936) |
| [#48 S13 注销完整清理](https://github.com/arthuryin1314/change_detection/issues/48) | [记录](../account-closure/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/48#issuecomment-7886310053) |
| [#49 S14 两期真实进度](https://github.com/arthuryin1314/change_detection/issues/49) | [记录](../classification-progress/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/49#issuecomment-7889028965) |
| [#50 S15A 识别历史查询性能](https://github.com/arthuryin1314/change_detection/issues/50) | [记录](../identification-history/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/50#issuecomment-7902998762) |
| [#51 S15B ZIP 压缩并发性能](https://github.com/arthuryin1314/change_detection/issues/51) | [记录](../zip-concurrency/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/51#issuecomment-7903586919) |
| [#52 S16 结果完整性与二值报告单位](https://github.com/arthuryin1314/change_detection/issues/52) | [记录](../result-integrity/README.md) | [评论 2](https://github.com/arthuryin1314/change_detection/issues/52#issuecomment-7901143384) · [评论 1](https://github.com/arthuryin1314/change_detection/issues/52#issuecomment-7899949287) |
| [#53 V01 无模型源码的真实平台验收](https://github.com/arthuryin1314/change_detection/issues/53) | [记录](../platform-acceptance/README.md) | [评论 1](https://github.com/arthuryin1314/change_detection/issues/53#issuecomment-7907192862) |

## 用户故事

| 条款 | 要求 | 专项证据 |
|---|---|---|
| US01 | 作为用户，我离开登录页后希望旧请求不再跳转，以便继续找回密码。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| US02 | 作为用户，我希望登录后各页面展示相同身份与资料，便于了解账号状态。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| US03 | 作为管理员，我希望菜单、资料和实际权限一致，能够正常进入管理页面。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| US04 | 作为用户，我希望注册、换绑和找回密码时都得到准确的短信发送结果。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| US05 | 作为用户，我希望连续点击提交只触发一次有效操作，避免重复注册或写入。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| US06 | 作为用户，我希望换号或关闭弹窗后，旧验证码与迟到响应不影响下一次操作。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| US07 | 作为用户，我希望改密后原会话失效，保护账号。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#45](../account-services/README.md) |
| US08 | 作为用户，我希望退出或换账号后看不到上一账号的影像、选择及任务状态。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md)、[#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md)、[#29](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-29-map-scenes.md) |
| US09 | 作为用户，我希望注销前知道哪些未完成任务阻止注销，便于决定何时再试。 | [#26](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-26-account-closure.md)、[#47](../task-admission/README.md) |
| US10 | 作为用户，我希望增删影像后其他业务页面能获取最新数据。 | [#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md) |
| US11 | 作为用户，我希望各页面独立保留影像筛选、分页和选择。 | [#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md)、[#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| US12 | 作为用户，我希望各地图独立保留中心和缩放等级。 | [#29](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-29-map-scenes.md) |
| US13 | 作为用户，我希望地物识别和地物分类对比提供一致的可用生产模型。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) |
| US14 | 作为管理员，我希望上架、下架或切换生产版本后，业务页面更新模型选项。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) |
| US15 | 作为用户，我希望模型下架或切换版本后仍能查询已提交任务。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md)、[#53](../platform-acceptance/README.md) |
| US16 | 作为用户，我希望历史结果保留实际模型版本，便于追溯分析过程。 | [#41](../model-inference/README.md)、[#50](../identification-history/README.md)、[#53](../platform-acceptance/README.md) |
| US17 | 作为用户，我选择两期影像及同一模型后，希望系统自动复用结果并补算缺失分类。 | [#47](../task-admission/README.md)、[#49](../classification-progress/README.md) |
| US18 | 作为用户，我希望提交后立即知道请求是否已获确认。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md) |
| US19 | 作为用户，我希望分别看到两期分类状态，了解等待原因。 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| US20 | 作为用户，我希望区分复用结果、等待已有任务、新任务排队及后台处理。 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| US21 | 作为用户，我希望看到矩阵计算及结果文件生成阶段。 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md) |
| US22 | 作为用户，我希望提交超时后立即得到提醒。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| US23 | 作为用户，我希望系统用原请求标识确认一次是否已受理，避免重复计算。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#47](../task-admission/README.md) |
| US24 | 作为用户，我希望查不到任务时停止自动查询，由我决定继续查或重新提交。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| US25 | 作为用户，我希望任务明确失败时获得可行动的原因，以便修改输入或重试。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| US26 | 作为用户，我希望刷新页面后能够恢复自己的未完成分析。 | [二值排队刷新后页面状态丢失](capacity.md)、[#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md) |
| US27 | 作为用户，我希望更换影像或模型后，旧结果不会覆盖新选择。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| US28 | 作为用户，我希望历史记录较多时仍能快速打开地物识别历史列表。 | [#50](../identification-history/README.md) |
| US29 | 作为用户，我希望模型下架后仍能查看有效历史结果。 | [#50](../identification-history/README.md)、[#52](../result-integrity/README.md) |
| US30 | 作为用户，我希望区分二值任务已经完成和结果文件当前可以使用。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| US31 | 作为用户，我希望文件缺失或损坏时获得说明，可以返回、删除或重新分析。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md)、[#52](../result-integrity/README.md) |
| US32 | 作为用户，我希望删除一次分类对比后仍保留两期识别结果和原始影像。 | [#46](../history-cleanup/README.md) |
| US33 | 作为用户，我希望系统阻止删除仍被分类对比引用的识别历史。 | [#46](../history-cleanup/README.md) |
| US34 | 作为用户，我希望预览批量删除范围及不能删除的原因。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md)、[#46](../history-cleanup/README.md) |
| US35 | 作为用户，我希望注销成功后个人专属影像和结果得到清理。 | [#26](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-26-account-closure.md)、[#48](../account-closure/README.md) |
| US36 | 作为其他用户，我希望他人的注销和删除操作不影响我的资源。 | [#46](../history-cleanup/README.md)、[#48](../account-closure/README.md) |
| US37 | 作为用户，我希望下载大 ZIP 时其他业务仍能响应。 | [#51](../zip-concurrency/README.md) |
| US38 | 作为用户，我希望下载失败时看到准确的公开原因。 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md)、[#52](../result-integrity/README.md) |
| US39 | 作为用户，我希望单个文件缺失时其他满足条件的结果功能仍能使用。 | [#52](../result-integrity/README.md) |
| US40 | 作为用户，我希望默认以公顷显示面积。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md)、[#52](../result-integrity/README.md) |
| US41 | 作为用户，我希望切换平方米、公顷和平方公里。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| US42 | 作为用户，我希望同一账号在相关页面使用一致的显示单位。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| US43 | 作为用户，我希望重新登录后仍保留自己的面积偏好。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| US44 | 作为用户，我希望分类对比和二值变化报告均使用当前选择的单位。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md)、[#52](../result-integrity/README.md) |
| US45 | 作为用户，我希望单位切换即时生效，无需重新推理或分析。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| US46 | 作为开发者，我希望能快速找到多个业务共享的逻辑和组件。 | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md)、[#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| US47 | 作为开发者，我希望页面专属逻辑就近维护。 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| US48 | 作为后端开发者，我希望能独立于 HTTP Router 维护和验证复杂业务。 | [#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#45](../account-services/README.md) |
| US49 | 作为维护者，我希望清理失败后能够自动恢复，避免无主文件。 | [#43](../image-commit-recovery/README.md)、[#46](../history-cleanup/README.md)、[#48](../account-closure/README.md) |
| US50 | 作为维护者，我希望正式运行配置与临时文件分离。 | [#42](../runtime-config/README.md) |
| US51 | 作为开发者，我希望有统一检查入口，减少漏测。 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md)、[#34](../checks/README.md) |
| US52 | 作为开发者，我希望按风险选择验收层级，无需每次执行完整 GPU 验收。 | [#34](../checks/README.md)、[#54](README.md) |
| US53 | 作为维护者，我希望同一业务的页面、接口、类型、后端处理与测试能按统一规则找到，便于扩展功能。 | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md)、[#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md)、[#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| US54 | 作为维护者，我希望修改路由配置即可更新侧栏，保留既有权限、分组、历史入口和旧链接。 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| US55 | 作为模型管理员，我希望通过上传符合契约的 ZIP 接入两类模型，并在没有具体模型开发目录的环境中继续运行已有版本。 | [#37](../model-archive/README.md)、[#41](../model-inference/README.md)、[#53](../platform-acceptance/README.md) |
| US56 | 作为开发者，我希望测试按业务组织，迁移后仍能自动发现，平台通用验证不依赖某个模型的源码目录。 | [#35](../platform-tests/README.md)、[#38](../shared-test-fixtures/README.md) |

## 业务规则

| 条款 | 要求 | 专项证据 |
|---|---|---|
| BR01 | 登录手机号是登录标识，一个手机号只能对应一个账号。 | [#45](../account-services/README.md) |
| BR02 | 用户名用于资料展示，保留现有唯一性约束。 | [#45](../account-services/README.md) |
| BR03 | 保留普通用户和管理员两种身份。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| BR04 | 注册默认普通用户，保留用户主动选择管理员及原确认流程，不增加邀请码或审批。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)、[#45](../account-services/README.md) |
| BR05 | 后端实际校验用户管理和模型管理权限。保留仅管理员修改模型的边界。 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md)、[#41](../model-inference/README.md)、[#45](../account-services/README.md) |
| BR06 | 身份变更后刷新资料能取得最新身份，原账号、影像及历史归属不变。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| BR07 | 已登录修改密码验证原密码。找回密码使用登录手机号、短信验证及重置授权。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)、[#45](../account-services/README.md) |
| BR08 | 短信凭证按用途、手机号及相应账号绑定信息区分。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)、[#45](../account-services/README.md) |
| BR09 | 已消费的短信凭证不能因后续写入事务回滚而恢复使用资格。 | [#45](../account-services/README.md) |
| BR10 | 退出、注销、切换账号或会话失效后，旧响应不得恢复失效资料。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| BR11 | 普通用户选择逻辑模型，系统锁定提交时的生产版本。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md)、[#47](../task-admission/README.md) |
| BR12 | 技术可用与具体业务入口是否允许调用分别判断。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md)、[#41](../model-inference/README.md) |
| BR13 | 已提交推理作业绑定当时解析的模型版本。 | [#41](../model-inference/README.md)、[#47](../task-admission/README.md) |
| BR14 | 切换生产版本不改历史模型身份。保留原版本、权重、代码配置及运行镜像的可追溯信息，按权限返回。 | [#41](../model-inference/README.md)、[#50](../identification-history/README.md)、[#53](../platform-acceptance/README.md) |
| BR15 | Web 后端继续与深度学习环境隔离。 | [#34](../checks/README.md)、[#41](../model-inference/README.md) |
| BR16 | 模型构建、模型推理由独立 Worker 执行。 | [#41](../model-inference/README.md)、[#42](../runtime-config/README.md)、[#53](../platform-acceptance/README.md) |
| BR17 | 同一用户已有满足完整结果身份条件的有效地物识别结果时，按既有规则复用。 | [#47](../task-admission/README.md)、[#49](../classification-progress/README.md) |
| BR18 | 已有有效分类栅格但缺面积汇总时，可单独统计，无需重新推理。 | [#47](../task-admission/README.md) |
| BR19 | 前后期须为两条不同影像记录。 | [#47](../task-admission/README.md) |
| BR20 | 两期使用同一个确定的模型版本。 | [#47](../task-admission/README.md) |
| BR21 | 用户无需事先手动完成两次识别，缺失分类由提交后的流程补算。 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| BR22 | 单期面积统计覆盖整幅影像有效区域。 | [#52](../result-integrity/README.md) |
| BR23 | 地物类型转移面积矩阵仅统计两期共同有效区域。 | [#52](../result-integrity/README.md) |
| BR24 | 无数据、未覆盖区域不计为其他／背景。其他／背景是有效像素类别。 | [#52](../result-integrity/README.md) |
| BR25 | 矩阵六行六列，行表示变化前，列表示变化后。类别为水系、林地、道路、种植土地、房屋建筑、其他／背景。 | [#52](../result-integrity/README.md) |
| BR26 | 保留现有坐标系、像素网格、分辨率和对齐规则。分类对比沿用共同网格处理，二值模型包负责既有双时相对齐，平台保留空间校验。 | [#41](../model-inference/README.md)、[#52](../result-integrity/README.md) |
| BR27 | 请求超时、前端停止查询、后台任务失败分别表达，不能相互推断。 | [二值状态查询 500 与任务排队同时显示](chrome-pair-status-alert.png)，提示仍需改善。另见 [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| BR28 | 仅访问本人或已获授权的业务资源。 | [#46](../history-cleanup/README.md)、[#47](../task-admission/README.md)、[#52](../result-integrity/README.md) |
| BR29 | 删除一次分类对比不删除两期地物识别结果和原始影像。 | [#46](../history-cleanup/README.md) |
| BR30 | 禁止直接删除仍被分类对比引用的地物识别结果，含准备中已建立的引用。 | [#46](../history-cleanup/README.md) |
| BR31 | 批量删除确认时重新检查归属、状态和引用。 | [#46](../history-cleanup/README.md) |
| BR32 | 确认阶段只能缩小预览时已确认的范围，不能把新近可删的记录自动加入。 | [#46](../history-cleanup/README.md) |
| BR33 | 存在未完成的受保护任务或必要清理工作时禁止注销。 | [#47](../task-admission/README.md) |
| BR34 | 注销不删除共享模型、系统模型包和其他用户资源。 | [#48](../account-closure/README.md) |
| BR35 | 数据库提交结果未确认时，不可永久删除关联文件。 | [#43](../image-commit-recovery/README.md)、[#46](../history-cleanup/README.md)、[#48](../account-closure/README.md) |
| BR36 | 历史任务成功完成与当前文件可用性分别判断。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md)、[#52](../result-integrity/README.md) |
| BR37 | 后端按平方米计算和保存。 | [#52](../result-integrity/README.md) |
| BR38 | 默认显示公顷。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md)、[#52](../result-integrity/README.md) |
| BR39 | 支持平方米、公顷、平方公里。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md)、[#52](../result-integrity/README.md) |
| BR40 | 单位切换只影响展示及报告格式，不重算分析或改写结果。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md)、[#52](../result-integrity/README.md) |
| BR41 | 按账号隔离面积显示偏好。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| BR42 | 保持地物识别主页面现有展示范围，不新增六类面积面板。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |

## 已确认决策

| 条款 | 要求 | 专项证据 |
|---|---|---|
| Q1 | 保留技术栈、主体分层与运行架构，按第 4 节重组目录、统一命名和依赖方向，清理经核实的废弃内容 | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md)、[#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md)、[#36](../retire-legacy-inference/README.md)、[#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| Q2 | 共享 Composable 按业务分类，页面专属逻辑就近维护 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| Q3 | 已识别正确性问题和性能风险全部纳入，性能需测量 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)、[#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md)、[#47](../task-admission/README.md)、[#50](../identification-history/README.md)、[#51](../zip-concurrency/README.md) |
| Q4 | 未完成任务阻止注销，完整清理专属资源 | [#26](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-26-account-closure.md)、[#47](../task-admission/README.md)、[#48](../account-closure/README.md) |
| Q5 | 提交超时立即提示，用原请求确认一次 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| Q5.1 | 真实阶段反馈，不用虚假百分比 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| Q5.1.1 | 矩阵区域步骤展示 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md) |
| Q5.1.2 | 两期独立进度和复用来源 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md)、[#49](../classification-progress/README.md) |
| Q6 | 二值完成状态与文件可用性分开 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md)、[#52](../result-integrity/README.md) |
| Q7 | Pinia 管理用户会话和资料一致性 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| Q7.1 | 生产模型目录内存共享 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) |
| Q7.2 | 影像变更通知，页面自行取数 | [#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md) |
| Q7.3 | 按账号保存面积偏好 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| Q7.4 | 七个独立地图场景 | [#29](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-29-map-scenes.md) |
| Q8 | 共享账号表单提交生命周期 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| Q9 | 拆分 Layout 账号弹窗 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)、[#26](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-26-account-closure.md) |
| Q10 | 普通下载工具仅负责浏览器保存 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| Q11 | 简单 Router 可以直接访问 CRUD | [#40](../detection-modules/README.md)、[#45](../account-services/README.md) |
| Q12 | 复杂账号业务选择性下沉 | [#45](../account-services/README.md) |
| Q13 | 复用并统一资源清理、重试、恢复 | [#43](../image-commit-recovery/README.md)、[#44](../image-resource/README.md)、[#46](../history-cleanup/README.md) |
| Q14 | 按业务管理结果资源 | [#51](../zip-concurrency/README.md)、[#52](../result-integrity/README.md) |
| Q15 | 保留轮询，补全真实服务端状态 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712)、[#49](../classification-progress/README.md) |
| Q16 | 正式运行配置独立于临时目录 | [#42](../runtime-config/README.md) |
| Q17 | PDF 生成时使用当前显示单位 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md)、[#52](../result-integrity/README.md) |
| Q18 | 线程池处理 ZIP 压缩 | [#51](../zip-concurrency/README.md) |
| Q19 | 历史列表按页批量查模型 | [#50](../identification-history/README.md) |
| Q20 | 保留历史 ID 契约，补充边界验证 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md)、[#46](../history-cleanup/README.md) |
| Q21 | 共享基础错误解析，保留业务差异 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| Q22 | 本地统一检查与分级验收 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md)、[#34](../checks/README.md) |
| Q23 | 保留现有分层，业务目录按约定建立，包内文件按实际复杂度拆分 | [#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| Q23.1 | Services 按业务建包，同一业务就近维护，文件名去除重复业务前缀 | [#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| Q24 | Router 按业务建包，包括只有一个路由文件的业务 | [#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| Q25 | 后端 Utils 按职责分类，保留现有主体结构，不新增 Core | [#39](../common-account-sms/README.md) |
| Q26 | CRUD 与 Schemas 均按业务分目录 | [#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| Q27 | 具体模型开发材料迁出，平台保留第 4.5 节列明的五个脚本，保护已上传模型 | [#37](../model-archive/README.md) |
| Q28 | 后端测试按业务组织，提取公共辅助代码和夹具 | [#38](../shared-test-fixtures/README.md)、[#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| Q29 | Views 按业务领域归类，识别与变化各自包含历史页 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| Q30 | 页面入口组装组件，专属 TS 同级放置，不建局部 Composables，专属组件进 components | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| Q31 | 公共组件按业务分类，只存 Vue 文件 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| Q32 | 全局 Composables 初始为 auth、history、report 三组五个文件 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md)、[#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md)、[#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| Q33 | 五个 Store 保持扁平，各自管理状态生命周期 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md)、[#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md)、[#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md)、[#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| Q34 | API 与 Types 按业务分目录并保持对应 | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md) |
| Q35 | 每个业务一个路由模块，统一路由守卫 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| Q35.1 | 路由配置生成侧栏，保留原分组、顺序和权限 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| Q36 | 前端工具按功能分类，Axios 请求及基础错误解析放在 `utils/http/` | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md) |
| Q37 | Icons 并入 Assets，固定下载资源保留在 public | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md) |
| Q38 | 前端测试按业务分目录，统一发现并提取共享测试辅助代码 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md)、[#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md)、[#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |

## T01 前后端目录规范、模型材料分离与运行配置

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T01-01 | 正式大图配置脱离 .tmp，保留原 3600 秒大图超时及其他资源限制、示例配置和敏感信息隔离。 | [#42](../runtime-config/README.md) |
| T01-02 | 核对 IDE 中两个 Worker 的实际启动参数及各自配置。保留可回退旧副本直至新配置生效。 | [#42](../runtime-config/README.md) |
| T01-03 | 复核后清理旧 adapters 缓存、.conda_change_detection_cuda、.conda_cuda、.conda_cuda2、空 .venv_cuda。 | [#42](../runtime-config/README.md) |
| T01-04 | 清理已经失效的 .pytest-handoff-tmp、.pytest-tmp-merge37-admin、.pytest-tmp-ticket38。普通 .venv 仅在确认解释器、脚本及其他工作区均未依赖后清理。 | [#42](../runtime-config/README.md) |
| T01-05 | .tmp 仅选择性清理。保留活动作业、锁、必要验收数据、.codegraph、.omc、有效 IDE 配置、正式模型包和统一推理入口。 | [#42](../runtime-config/README.md) |
| T01-06 | Web 解释器及 Worker 运行正常。按实际目标记录清理与保留原因、释放空间和验证结果。 | [#42](../runtime-config/README.md) |
| T01-07 | 按第 4.5 节核对模型材料归档、版本、权重及 ZIP 校验记录，逐项说明原 27 个脚本的去向。后端 scripts 保留指定五个入口及其运行依赖。 | [#37](../model-archive/README.md) |
| T01-08 | 独立启动两个 Worker，验证容器文件复制清单、Manifest、分类契约及统一运行入口。迁移前后校验旧资产与历史版本的对应关系。 | [#41](../model-inference/README.md) |
| T01-09 | 前端构建后验证登录与注册背景、卫星图标、浏览器图标、打包说明、可复制的 Agent 提示词和示例 ZIP 下载。 | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md) |

## T02 测试目录重组、统一检查与分级验收

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T02-01 | 列出现有 28 个基线测试文件的执行覆盖，新增同类测试能够自动发现。 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md) |
| T02-02 | 地图测试使用必要的加载器，变化分析相关测试保持串行执行。 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md) |
| T02-03 | TypeScript、ESLint、Oxlint 可以只读执行，格式自动修复使用独立入口。 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md) |
| T02-04 | 任一必要检查失败时返回失败状态，记录重构前已有问题与新增回归。 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md) |
| T02-05 | 通过实际执行清单和失败样例验证入口，无须搭建 CI/CD 平台。 | [#19](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-19-checks.md) |
| T02-06 | 日常检查不依赖 GPU，HTTP 与数据库集成测试可单独执行。 | [#34](../checks/README.md) |
| T02-07 | 使用隔离 PostgreSQL/PostGIS 验证业务，检查完成后清理临时资源，不改业务库。 | [#34](../checks/README.md) |
| T02-08 | 无 Torch 环境可实际启动 Web 服务。 | [#34](../checks/README.md) |
| T02-09 | 两类 Worker 有明确的预检、真实运行与结果核对方法。 | [#42](../runtime-config/README.md) |
| T02-10 | 任一步骤失败不会被后续成功覆盖，准确报告通过、失败、跳过、未执行及原因。 | [#34](../checks/README.md) |
| T02-11 | 对照迁移前后的测试清单，说明每项拆分、迁出或替换所覆盖的行为。更新相对路径、模块别名、测试替身匹配、命令与文档，确认新子目录中的测试也会被发现。 | [#21](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-21-resource-migration.md)、[#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md)、[#38](../shared-test-fixtures/README.md)、[#39](../common-account-sms/README.md)、[#40](../detection-modules/README.md)、[#41](../model-inference/README.md)、[#44](../image-resource/README.md) |
| T02-12 | 后端在没有原模型源码目录时可收集并执行通用测试。用独立解释器运行 Worker 入口，覆盖未预先导入 Web 应用时的业务操作。 | [#35](../platform-tests/README.md)、[#41](../model-inference/README.md) |

## T03 前端业务分层、页面组织、公共组件与路由菜单

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T03-01 | 注册、找回密码、换绑三条入口分别验证合法与缺字段、错误类型、非法等待时间的 HTTP 200 回执。无效回执不能提示成功、倒计时或继续校验。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| T03-02 | 改填手机号、关闭弹窗或离开页面后，旧验证码及迟到结果不会污染新操作。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| T03-03 | 重复点击仅提交一次，失败后可修正。保留服务端规定的短信等待时间。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| T03-04 | 匿名找回密码和已登录换绑的认证范围正确，注册身份选择和管理员确认未改变。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| T03-05 | 资料、改密、换绑及注销入口正常，弹窗草稿互不干扰。 | [#24](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-24-account-forms.md) |
| T03-06 | 七个场景各自保存中心及缩放，换号清除旧视图。对比与识别不再相互覆盖。 | [#29](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-29-map-scenes.md) |
| T03-07 | 从当前和历史结果分别验证地图资源、单文件与 ZIP 下载均访问正确接口。 | [#29](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-29-map-scenes.md) |
| T03-08 | 两类历史页面分页、详情路由、返回、刷新和删除后刷新均正常。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| T03-09 | 数据管理与历史来源影像共用预览组件，切换来源、关闭预览后旧响应不会覆盖。 | [#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md) |
| T03-10 | 共享历史逻辑不再直接依赖其他页面私有弹窗。 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| T03-11 | 检查页面和公共组件的实际导入关系，覆盖两类结果详情、报告、矩阵、面积、可视化及预览。公共组件目录只放 Vue 文件，页面专属 TS 和全局共享逻辑符合第 4.3 节。 | [#22](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-22-page-organization.md) |
| T03-12 | 路由调整后用原地址直达、刷新和前进后退。验证历史分页、结果标识和模式筛选，原分析容器及 KeepAlive 页面切换行为不变。 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |
| T03-13 | 逐项对照原菜单标题、图标、顺序、变化检测分组、选中状态及面包屑。历史入口可达且不进入侧栏。修改路由声明可同步更新菜单，无需再修改 Layout 中的菜单项。 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |

## T04 Pinia、会话及跨页面状态一致性

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T04-01 | 真实登录表单提交后立即进入找回密码，旧响应不能写 Token 或跳转。现有规则允许的特殊字符密码原样提交。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| T04-02 | Layout 与管理员守卫同时读取资料时，改变响应返回顺序，页面和权限判断均符合当前身份。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| T04-03 | 迟到资料不能覆盖刚保存的新资料。旧版持久化会话能补齐身份及手机号验证状态。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| T04-04 | 旧 Token 的 401 不会注销新账号。当前会话失效、改密成功和退出均正确清理状态。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| T04-05 | 切换账号后旧页面查询失效，未完成任务恢复数据按账号隔离。 | [#23](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-23-session-identity.md) |
| T04-06 | 地物识别和分类对比共享一致的生产模型，二值入口仅显示符合业务条件的模型。相同业务并发读取不造成冲突。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) |
| T04-07 | 上架、下架、切换生产版本后相关目录更新。验证另一个客户端引发变更后重新激活的情况。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) |
| T04-08 | 失效模型不能用于新普通提交，既有任务仍可按原请求查询，历史版本不变。 | [#27](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-27-production-model-catalog.md) |
| T04-09 | 影像新增、删除、修改后活跃和 KeepAlive 页面按需刷新，筛选、分页、选择状态独立。 | [#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md) |
| T04-10 | 换号后旧目录、旧请求和旧影像通知不影响新账号。 | [#28](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-28-image-change-notification.md) |
| T04-11 | 以真实登录身份核对管理员菜单、守卫与服务端授权。普通用户直达管理地址、管理员身份变更、资料延迟返回及换号时，菜单和访问结果与当前身份一致。 | [#25](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-25-route-modules-auto-menu.md) |

## T05 后端业务目录、依赖方向与服务分层

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T05-01 | HTTP 回归覆盖注册、登录、资料、角色、换绑、改密和找回密码。保留当前响应契约和管理权限。 | [#45](../account-services/README.md) |
| T05-02 | 在隔离数据库验证手机号唯一性、并发写入及账号锁，旧会话不能绕过原密码和版本检查。 | [#45](../account-services/README.md) |
| T05-03 | 绑定手机号变化后，旧重置授权不可用。验证授权过期、成功使用及重复使用。 | [#45](../account-services/README.md) |
| T05-04 | 注册或换绑已消费短信凭证后模拟写入回滚，不能再次消费，提示重新获取。 | [#45](../account-services/README.md) |
| T05-05 | 服务可独立于 HTTP 入口验证，不重复实现重置服务，不给简单查询新增转发层。 | [#45](../account-services/README.md) |
| T05-06 | 核对四层业务包及导入方向，隔离验证识别任务认领、租约、心跳、阶段持久化和失败恢复，保留简单查询路径。 | [#40](../detection-modules/README.md)、[#41](../model-inference/README.md) |
| T05-07 | 在隔离数据库中并发消费同一短信凭证，验证跨用途、错误手机号及绑定版本变化的情况。直接请求用户与模型管理接口，验证普通用户和管理员各自权限及原有资源归属。 | [#41](../model-inference/README.md)、[#45](../account-services/README.md) |

## T06 共享恢复机制与独立删除规则

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T06-01 | 历史删除和二值任务服务不再反向引用 Router，影像替换、删除、应用启动恢复及定时重试仍生效。 | [#44](../image-resource/README.md) |
| T06-02 | 两个账号、混合类型和部分可删记录执行预览与确认。确认时新增引用必须跳过，预览排除项即使解除引用也不自动删除。 | [#46](../history-cleanup/README.md) |
| T06-03 | 删除对比后原影像、两期识别、其他引用结果均可用。受引用识别历史禁止删除。 | [#46](../history-cleanup/README.md) |
| T06-04 | 真实数据库验证并发建立引用与删除、明确回滚、提交回执丢失。数据库保留记录时文件仍在。 | [#46](../history-cleanup/README.md) |
| T06-05 | 对三类历史模拟文件占用、进程重启、重复恢复。影像场景补验 GeoServer 暂时失败及恢复。 | [#43](../image-commit-recovery/README.md)、[#46](../history-cleanup/README.md) |
| T06-06 | 旧清理任务不能删除之后同输入重新生成的新结果，也不能越界清理其他账号资源。 | [#46](../history-cleanup/README.md) |
| T06-07 | 单期识别、分类对比、二值检测分别验证排队、执行或必要清理未完成时拒绝注销，返回公开原因与 409。禁止自动取消任务。 | [#47](../task-admission/README.md) |
| T06-08 | 并发执行提交与注销，验证两种先后顺序，不产生孤立作业或仍在被使用却已删除的资源。 | [#47](../task-admission/README.md) |
| T06-09 | 被拒绝时保留登录，错误只显示一次且不能误报用户取消。主动取消不发请求，成功后清理会话。 | [#26](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-26-account-closure.md) |
| T06-10 | 注销成功后按 T06 清理本人全部专属资源，包括已删除原始影像但仍有分析结果的账号。 | [#48](../account-closure/README.md) |
| T06-11 | 其他账号文件、共享模型和系统版本完整。明确回滚、提交不确定、外部清理失败和重启恢复均有验证。 | [#48](../account-closure/README.md) |
| T06-12 | 覆盖提交仍在计算输入哈希、重试或补算尚未完成受理时的注销竞争。验证准备中引用与删除的两种顺序，以及清理恢复时对原始资源身份的核查。 | [#47](../task-admission/README.md) |

## T07 真实反馈

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T07-01 | 通过模拟时间和请求记录验证提交超时后立即提示，仅用原标识自动确认一次，绝不自动重发 POST。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| T07-02 | 首次确认查到任务后按真实状态处理，再超时或收到 404 时停止。正常轮询收到 404 也停止。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| T07-03 | 正常轮询临时故障提示并有限重试。明确失败立即停止。覆盖 HTTP 202 重放已成功及已失败结果。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| T07-04 | 暂停时界面与提交逻辑都允许继续查询或明确重新提交。继续查询沿用原标识，重提使用新标识，已失败重试遵守专用接口。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| T07-05 | 刷新恢复、换号、换影像或模型、迟到结果都不串用任务，暂停状态恢复策略需验证不会重新进入无限查询。 | [#20](https://github.com/arthuryin1314/change_detection/issues/20#issuecomment-7828964712) |
| T07-06 | 验证双复用、单期补算、双补算和等待已有任务。允许两期同时运行。 | [#49](../classification-progress/README.md) |
| T07-07 | 同一结果对应多个请求，来源按各次请求正确呈现，刷新后仍可解释。 | [#49](../classification-progress/README.md) |
| T07-08 | 区分排队、后台准备、已确认推理、就绪、失败和超时。仅 RUNNING 时不得推断 GPU 正在计算。 | [#49](../classification-progress/README.md) |
| T07-09 | 展示输入准备、两期分类、矩阵计算、结果生成和终态，失败显示期次及公开原因，不伪造百分比。 | [#32](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-32-progress-acceptance.md) |
| T07-10 | 验证重放、旧任务缺字段、旧输入及原模型版本兼容。如有迁移，验证升级、回退和既有结果身份。 | [#49](../classification-progress/README.md) |
| T07-11 | 真实 Worker 提交新推理并在页面观察，另测历史复用，分别记录证据。 | [#53](../platform-acceptance/README.md) |
| T07-12 | 后端分别验证同账号同请求同输入并发、不同输入冲突、跨账号隔离与成功或失败结果重放。前端记录超时后的请求序列，区分继续查询、主动重提和失败重试。 | [#47](../task-admission/README.md) |
| T07-13 | 两期准备之间切换生产版本，核实两期作业、历史及重试保留相同的原始版本。有效分类仅缺面积时，新增推理作业数应为零。 | [#47](../task-admission/README.md) |
| T07-14 | 用已知正确答案的空间样例验证两期有效区域、共同区域、无数据边界、六类转移矩阵及结果空间位置，和 T08、T10 共用预期值。 | [#52](../result-integrity/README.md) |

## T08 结果读取和下载

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T08-01 | 三类业务分别验证所有权、目标路径、合法文件及不完整资源，普通用户看不到内部路径。 | [#52](../result-integrity/README.md) |
| T08-02 | 分类对比逐个移除非必需资源，其他仍满足条件的单文件及矢量导出继续可用。缺必要资源时完整 ZIP 拒绝下载。 | [#52](../result-integrity/README.md) |
| T08-03 | 两类 PDF 按自身资源要求返回成功或具体缺失说明。覆盖旧结果缺少新增文件时仍可使用的能力。 | [#52](../result-integrity/README.md) |
| T08-04 | 当前结果、历史入口和旧记录的权限及资源判断一致，不为统一形式重写已有有效服务。 | [#52](../result-integrity/README.md) |
| T08-05 | 相同输入及并发条件下记录前后压缩耗时、文件大小、并行轻量 API 的响应时间和失败情况。 | [#34](../checks/README.md)、[#51](../zip-concurrency/README.md) |
| T08-06 | 两个入口均验证权限、压缩包名称、文件集合、可解压性和持久化原件未被修改。 | [#51](../zip-concurrency/README.md) |
| T08-07 | 正常发送结束、压缩异常和可预见下载中断均验证临时资源清理。 | [#51](../zip-concurrency/README.md) |
| T08-08 | 大图压缩期间其他请求仍有响应。根据实测评估前端现有 60 秒默认超时，无依据时不任意延长。 | [#51](../zip-concurrency/README.md) |
| T08-09 | 不增加下载队列或永久重复 ZIP。 | [#51](../zip-concurrency/README.md) |
| T08-10 | ZIP、单文件、栅格、矢量和报告可正常保存。临时下载 URL 释放，地图和 PDF 预览 URL 不提前失效。 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| T08-11 | Blob 内 JSON 正确解析。非 JSON 代理响应及网络异常有可读提示，不直接显示内部细节。 | [#54 已知限制](capacity.md)涉及状态查询 500 和分类图 409 的英文报错，不能据下载专项推断所有入口提示均合格。下载专项见 [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| T08-12 | PDF 缺失资源保留具体期次和资源类别。向量下载和报告共用基础解析。 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| T08-13 | 身份失效与业务错误分开处理，一次错误只提示一次，主动取消或页面失效不额外报错。 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |
| T08-14 | 分类对比、分类历史、二值结果均可使用共享报告预览，保留任务超时和业务失败的区分。 | [#30](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-30-download-acceptance.md) |

## T09 历史记录与性能

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T09-01 | 全部模式和仅二值模式下均显示“已完成”。不对列表每行发起文件校验。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| T09-02 | 有效详情正常展示，缺失、损坏及其他读取失败按公开错误区分，无法精确判断时不猜测。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| T09-03 | 可返回列表、按规则删除或主动重新分析，打开损坏记录不会自动发起推理。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| T09-04 | 验证原始二值 ID、带前缀路由、混合批量删除及非法 ID，分类对比和地物识别原链接仍可用。 | [#31](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-31-history-acceptance.md) |
| T09-05 | 同一环境比较每页 20、100 条与同版本、混合版本四种组合，分别记录 SQL 数量和响应时间。 | [#34](../checks/README.md)、[#50](../identification-history/README.md) |
| T09-06 | 模型关联查询次数保持有界，不随当前页记录数逐条增长。 | [#50](../identification-history/README.md) |
| T09-07 | 对照列表字段、记录归属、排序、总数、分页和普通用户与管理员可见范围。 | [#50](../identification-history/README.md) |
| T09-08 | 覆盖旧快照、模型下架、切换生产版本。可用历史仍可看，重新分析资格按原规则判断，版本未被当前版本替换。 | [#50](../identification-history/README.md) |

## T10 显示单位及报告

| 条款 | 要求 | 专项证据 |
|---|---|---|
| T10-01 | 新账号默认公顷，三种单位切换正确，刷新或重新登录后按账号恢复，不在账号间串用。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| T10-02 | 分类两期、转移矩阵、识别历史、二值当前与历史详情均使用当前偏好，识别主页面不新增面积面板。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| T10-03 | 两类报告逐一验证三种单位、省略默认值、非法单位 422。切换单位后重新打开报告不会复用旧单位内容。 | [#52](../result-integrity/README.md) |
| T10-04 | 同一次 PDF 预览和下载内容一致。验证小面积、零值和原精度规则。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
| T10-05 | 切换单位不产生新作业，不更改数据库平方米原值、有效范围、栅格和矢量契约。 | [#33](https://github.com/arthuryin1314/change_detection/blob/0568168c31f4b1e8a6d6a17d7a6c1ab2347968fc/docs/issue-33-area-unit-acceptance.md) |
