# 渠道校验失败（11-128 / 11128）

若服务端返回 `11-128` 或 `11128`，并明确提示“渠道校验”“channel verification”或“official client”，配套聊天网关会以 `channel_check_rejected` 返回本次错误。只看到数字时，请同时查看错误说明。同一业务码也可能用于内容审核。

这类拒绝只涉及当前请求。网关不会因此停用账号、记一次登录失败或给模型加冷却。它也不会改写提示词、改变请求路径或切换账号重发。请按服务方的客户端要求处理。如另有凭证撤销或访问受限的提示，参见[登录排查指南](usage.md#排查账号失效或频繁重登)。

## 历史背景

早期版本把部分带有 `request illegal` 的渠道校验错误误判为账号失效，导致面板提示重新登录。#193、#201 和 #324 记录了当时的现象。旧补丁曾在校验失败后改走备用路径，引出了 [#245 的模型冷却误判](console-fallback-model-missing.md)。新版已经移除收到拒绝后的自动回退。下文保留的是早期补丁记录。

## 上游源码发布条件

实现位于 `dev/upstream-patches/0006-channel-check-console-fallback.patch`
（请求级语义见后面的 `0039-channel-check-request-scope.patch`），基于

```text
size:   874638
sha256: 29718acd31a5e9aa41b0dfb2829a70cfa2852e5410836e76248a32ae76371f56
```

应用后重打包得到的资产（**已上传**）：

```text
size:   878890
sha256: 587b0abd7b112de18fef4b40d2b08cea3dbc94575f2136e4508f0c2724688447
```

## 补丁流水线的一处加固

加第 6 个补丁时踩到：新补丁改动前一个补丁的**上下文邻域**，`git apply --reverse --check`
失败，于是重打包报「patch does not match this snapshot」——而内容其实完全正确。
`dev/apply_upstream_patches.py` 的「已应用」判定改为**按新增行内容**判定（反向 apply 仍
作兜底），并用 `server/tests/test_apply_upstream_patches.py` 钉住这个语义（含上下文漂移
的用例）。顺序切片的补丁天然会有这种漂移，判定不该依赖上下文精确匹配。
