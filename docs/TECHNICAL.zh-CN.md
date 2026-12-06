# ⚙️ 技术参考

[← Home](../README.zh-CN.md) · [Setup and recovery](WORKSTATION_BACKUPS.zh-CN.md)

**工作原理。** Harbor 保留 GPL 许可的 Qt Btrfs/Snapper 桌面功能，并增加 Rust 内容寻址备份（CAS）；旧版 checkpoint-v2 格式独立。唯一的 \`Workstations/\` 根目录保存 \`.harbor-repo-id\`、共享的 FastCDC/BLAKE3+zstd \`objects/\` 数据块池，以及 \`machines/<name>/manifests/\` 中的机器专属清单。兼容的 Linux 客户端复用相同数据块。

**现有 NFS 目录。** 直接选择已经挂载的根目录；不要创建 \`Workstations/Workstations/\`，也不要在 \`Pegasus/\` 和 \`Galactica/\` 中分别建立 CAS 对象池。如果 CAS 元数据尚未初始化，可在**现有根目录**运行一次初始化，保留已经存在的目录。写入前必须确认真实的 NFS 服务器和共享路径，避免挂载中断后误写本地占位目录。\`harbor-transport init --repo /path/to/Workstations\` 只初始化该目录的 CAS 控制数据。

**安全。** 允许在 NAS 上写入/读取备份，但拒绝在 NFS/SMB/SSHFS/9p 上执行破坏性的全局 CAS 清理。仅本地存储的清理需要预览及匹配的计划哈希。恢复时应使用新的空 Btrfs 暂存目录，禁止自动覆盖系统根分区。

**支持限制。** 目前仅支持 Linux x86-64 和真实 Btrfs 只读快照。测试中的「Galactica」是 Linux 虚拟机，**不是 Mac/APFS 备份**。原生 macOS/APFS、分布式 NAS 垃圾回收和加密/多根系统恢复尚未实现。

**验证证据。** Linux 0.1.0 的 Rust、Qt/Python、真实 Btrfs/Snapper、两台 Linux QEMU 来宾、发送取消与恢复、1000 次 CAS 循环和 Debian 13/Fedora 44/Arch 软件包均有 CI 测试。参阅[认证范围](validation/QA_LINUX_STABLE_SCOPE_2026-10-22.md)、[多机 CAS](CAS_MULTIMACHINE_2026-10-21.md) 和[测试证据](VALIDATION.md)。

## 弹性传输候选版本（2026-12-06）

- 关闭窗口后手动 CAS 任务可继续运行，但开机不会自动启动新的 Btrfs 发送进程。中断或失败后，必须通过**中断的传输 → 恢复选中任务**，或由经过身份验证的特权桌面后端执行 `btrfs-assistant-harbor-job resume --id JOB_UUID`。
- 原始 `btrfs send --proto 2` 进程仍存活时，仅重试存储端的暂时性错误。有限的 FastCDC 缓冲区与管道反压保留原始数据流，并重新检查存储库身份和数据完整性。发送进程消失后必须重新读取不可变快照；CAS 去重并不等于源数据流的字节级续传。
- 已有对象经过解压和验证后直接复用，不再重新压缩或写入临时对象。清单格式 1 保持不变，提交前仍完整回读并校验数据流。禁止在网络存储上进行破坏性垃圾回收。
- 计划任务只能在可配置的本地时间窗口内运行（默认 00:00–06:00），错过的时间不补执行。使用原生 CPU/I/O 优先级，并在窗口结束时停止。这些是相对优先级而非绝对带宽限制，硬挂载的网络文件系统可能延迟内核 I/O。软件包迁移删除旧手动开机启动链接，仅更新完全匹配的生成单元，保留管理员自定义配置。
- 不新增第二个引擎、守护进程或客户端完整数据流缓存。进度观察器不再遍历快照来估算大小，因此总量可能未知。参阅[候选版本证据及限制](validation/QA_RESILIENT_SEND_2026-12-06.md)。
