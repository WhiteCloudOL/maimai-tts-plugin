# 持续集成

PR 和提交会触发 **Plugin CI**。工作流按插件清单选择 SDK 上下限，在 Windows 和 Linux 运行协议测试。宿主集成从 MaiBot 官方 Release 固定源码提交，分别运行最低支持版和兼容范围内的最新正式版。

- 宿主从 Git 源码归档安装插件，启动实际 Runner，通过 RPC 验证加载、配置保存、重载和卸载。回复走宿主的 Planner、Replyer 和扩展链路，支持并行补充器和原生语音的宿主额外检查这两个入口。合成用本地 HTTP 服务，模型回复与聊天发送使用测试替身。
- 浏览器测试使用官方 WebUI SDK 的 iframe 消息桥，覆盖桌面与手机上的服务商切换、音色选择、配置保存、试听和语调开关联动。
- 包检查对齐 manifest、WebUI 声明、README、版本、兼容范围、changelog 和运行文件。Ruff 检查 Python 导入、未定义名称和常见错误，并检查 `.github/scripts` 与 `tests/ci` 中的 Python 格式。
- **Python dependency audit** 每周一扫描可解析的运行时依赖，漏洞列表写入 Actions Summary。扫描报告独立于 PR 检查。

## 兼容性自动发布

**Daily MaiBot compatibility** 每天北京时间 10:23 向 GitHub 查询 MaiBot 和插件 SDK 的最新正式 Release。MaiBot 按主版本与次版本判断，发现更高系列时将最高兼容版本更新为 `主.次.99`。SDK 比较完整三段版本。两个上限均无变化时结束本轮检查。

候选版本基于插件当前 `main`，只递增插件版本的第三段，并同步 README、WebUI 页脚和 changelog。通过 CI 后，工作流用一次原子推送更新 `main` 和版本标签，再基于该标签发布 Release。测试失败、`main` 前进或标签冲突会中止本轮发布。仓库规则需要允许工作流的 `GITHUB_TOKEN` 写入 `main`、创建标签和发布 Release。提交与标签已推送而创建 Release 失败时，如果两者仍指向同一提交，下次运行会复测该提交并重试发布。

可以在 Actions 手动运行日检。默认只检查和测试候选，启用 `publish` 后才会发布通过的兼容更新。
