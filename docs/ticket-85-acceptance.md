# #85 用户管理业务验收

用两个独立的浏览器配置登录原业务系统。A 是管理员，B 是本次允许升级的普通测试账号，有一幅已上传的影像和一条已完成的分析历史。先在 B 的页面记下影像名、历史记录和结果，再开始升级。前端和后端分别使用 `feature/85-user-management-ui` 和 `feature/85-user-management` 的代码，按平常方式重载即可。

## 升级前

1. A 从侧栏打开「用户管理」（`/userManagement`），复制页面地址。切换「普通用户」「管理员」「全部」。普通用户列表里有 B，管理员列表里有 A，全部列表里两人都在。只有普通用户行提供「升级为管理员」。
2. B 的侧栏没有「用户管理」。在 B 的窗口直接打开刚才复制的地址，确认不能进入管理页面。
3. 在 B 窗口的开发者工具控制台执行下面的代码。它保留 B 当前会话的凭证，只显示账号 ID、身份和响应状态。后面的权限复查也在这个窗口执行，中途保持 B 登录且先别刷新。

```javascript
const check85 = (() => {
  const { token } = JSON.parse(localStorage.getItem('users'))
  const headers = { Authorization: `Bearer ${token}` }
  const request = (path, method = 'GET') => fetch(path, { method, headers })
  return {
    list: async () => (await request('/api/users/manage?role=all')).status,
    profile: async () => {
      const { data } = await (await request('/api/users/info')).json()
      return { id: data.id, is_admin: data.is_admin }
    },
    promote: async id => (await request(`/api/users/${id}/promote`, 'POST')).status,
  }
})()
const before85 = await check85.profile()
console.log(before85, await check85.list())
```

预期 B 的 `is_admin` 为 `false`，管理员列表接口返回 `403`。接着在同一个控制台执行以下两行，让 B 直接请求升级自己的测试账号。预期返回 `403`，随后读出的 B 的 ID 相同、身份仍为 `false`。

```javascript
console.log(await check85.promote(before85.id))
console.log(await check85.profile())
```

## 管理员确认升级

1. 在 A 的「用户管理」里选「普通用户」，在开发者工具「网络」面板中用 `promote` 过滤请求。找到 B，点「升级为管理员」，核对提示原文「你确定要升级吗？」。先点「取消」，再打开一次并点右上角关闭。两次都没有升级请求，B 仍在普通用户列表。
2. 第三次打开，点「确认升级」。应有一次 `POST /api/users/{B的ID}/promote`，返回 `200`。B 从普通用户列表消失，管理员列表里同时有 A 和 B，全部列表里 B 只出现一次。

## 用同一旧会话复查

回到 B 原来的控制台，先执行下面两行。它们沿用升级前保留的凭证和相同的列表地址。预期列表接口从 `403` 变为 `200`，B 的 ID 仍与 `before85.id` 相同，`is_admin` 变为 `true`。

```javascript
console.log(await check85.list())
console.log(await check85.profile())
```

最后刷新 B 的原页面。头像应出现皇冠，点击头像打开个人资料应显示「管理员」，侧栏出现「用户管理」并能打开。回到「遥感影像数据管理」和原分析历史，分别找到并打开第一步记下的影像和结果。
