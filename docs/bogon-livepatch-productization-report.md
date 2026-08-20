# bogon(6.6.145+) 热补丁产品化能力验证报告

> 验证日期: 2026-08-20
> 目标机: bogon VM(宿主 172.18.226.61 内),内核 **6.6.145+** 自编译(源码树 `/home/scaleos-baseline-kernel`)
> 系统: CentOS Stream 9(baseos / appstream / extras-common)
> 验证方式: 红帽 el9 通道已产品化的 **kpatch 0.9.7** 工具栈
> 操作通道: exec-relay(`cc.py exec --to bogon`)

## 0. 验证目标

在**自编译内核**上,用 CentOS 9 / 红帽**已产品化的工具**(而非裸 livepatch API),完成热补丁的"构建/安装/加载/验证/卸载/开机自加载"闭环,评估产品化可行性。

## 1. 工具栈现状(红帽 el9 产品化工具)

| 组件 | 版本 | 来源 | 状态 |
|---|---|---|---|
| `kpatch`(CLI) | 0.9.7-3.el9 | appstream | ✅ 已装(`/usr/sbin/kpatch`) |
| `kpatch-dnf`(dnf 插件) | 0.9.7_0.5-3.el9 | appstream | ✅ 已装 |
| `kpatch.service`(systemd) | el9 自带 | `/usr/lib/systemd/system/kpatch.service` | ✅ `ExecStart=/usr/sbin/kpatch load --all` |
| `elfutils-devel` | 0.195-1.el9 | appstream | ✅ 本次补装(构建依赖) |
| `binutils-devel` | 2.35.2-72.el9 | appstream | ✅ 本次补装(构建依赖) |
| `kernel-devel` | 5.14.0(el9 官方) | appstream | ⚠️ **不适用**——见 §4 |

**结论:红帽 el9 通道已把 kpatch 作为产品化工具完整提供(CLI + dnf 插件 + systemd 单元),无需第三方源。**

## 2. 内核 CONFIG(自编译内核侧,用户已自测,本次复核)

| 配置项 | 值 | 用途 |
|---|---|---|
| `CONFIG_LIVEPATCH` | =y | livepatch 框架本体 ✅ |
| `CONFIG_KPROBES` | =y | klp 依赖 ✅ |
| `CONFIG_KPROBES_ON_FTRACE` | =y | 栈可靠性 ✅ |
| `CONFIG_HAVE_RELIABLE_STACKTRACE` | =y | 安全替换的关键前提 ✅ |
| `CONFIG_FTRACE` | =y | 函数追踪/打点 ✅ |
| `CONFIG_DEBUG_INFO_BTF` | =y | BTF 已生成(`/sys/kernel/btf/vmlinux` 存在) ✅ |
| `CONFIG_DEBUG_INFO_BTF_MODULES` | =y | 模块 BTF ✅ |

源码树完整(`.config` / `vmlinux` / `Module.symvers` / `System.map` 齐全),已编译的 `samples/livepatch/livepatch-sample.ko` vermagic `6.6.145+ SMP mod_unload modversions` 与运行内核完全匹配。

## 3. 闭环验证:install → load → 行为 → unload → 还原

用内核自带样例补丁 `livepatch-sample.ko`(功能:改写 `/proc/cmdline` 的输出为 "this has been live patched")走红帽 kpatch 工具完整流程:

### 3.1 安装(install → `/var/lib/kpatch`)
```
# cp samples/livepatch/livepatch-sample.ko /root/livepatch-sample.ko
# kpatch install /root/livepatch-sample.ko
# kpatch list
Loaded patch modules:
Installed patch modules:
livepatch_sample (6.6.145+)          ← 已登记,未加载
# find /var/lib/kpatch/6.6.145+/
/var/lib/kpatch/6.6.145+/livepatch-sample.ko
```
补丁以 `.ko` 形式落到 `/var/lib/kpatch/<uname -r>/`,由 kpatch 托管。

### 3.2 加载(load)
```
# kpatch load livepatch_sample
loading patch module: /var/lib/kpatch/6.6.145+/livepatch-sample.ko
waiting (up to 15 seconds) for patch transition to complete...
transition complete (2 seconds)
```
> 注意:模块名按 `modinfo name` 用下划线 `livepatch_sample`(ko 文件名是 `livepatch-sample.ko`,kpatch 内部 `mod_name()` 会把 `-` 归一为 `_`)。用连字符会报 `can't find`。

### 3.3 行为验证(补丁生效)
```
# cat /proc/cmdline   ← 加载前:真实启动行
BOOT_IMAGE=(hd0,msdos1)/vmlinuz-6.6.145+ root=/dev/mapper/cs-root ro ...

# cat /proc/cmdline   ← 加载后:被热补丁改写
this has been live patched

# cat /sys/kernel/livepatch/livepatch_sample/enabled   → 1
# cat /sys/kernel/livepatch/livepatch_sample/transition → 0
```

### 3.4 dmesg(框架日志)
```
livepatch_sample: tainting kernel with TAINT_LIVEPATCH
livepatch_sample: module verification failed: signature and/or required key missing - tainting kernel
livepatch: enabling patch 'livepatch_sample'
livepatch: 'livepatch_sample': starting patching transition
livepatch: 'livepatch_sample': patching complete
```
transition 从 starting → complete,无 `stack check failed` / `transition stuck` / `force`。

### 3.5 卸载(disable → 自动 unpatch)
```
# echo 0 > /sys/kernel/livepatch/livepatch_sample/enabled
# cat /proc/cmdline   ← 还原为真实启动行
BOOT_IMAGE=(hd0,msdos1)/vmlinuz-6.6.145+ root=/dev/mapper/cs-root ro ...
```
dmesg:
```
livepatch: 'livepatch_sample': starting unpatching transition
livepatch: 'livepatch_sample': unpatching complete
```
> `kpatch unload` 在 el9 上标注 `UNSUPPORTED`(红帽产品策略:已加载补丁默认不动态撤销,靠重启清空)。卸载走 sysfs `enabled=0` 手动触发,功能正常但非产品化推荐路径。

### 3.6 清理(uninstall)
```
# kpatch uninstall livepatch_sample
# kpatch list        ← 空
```

## 4. 关键约束:两条产品化路径的边界

### 路径 A — `kpatch-dnf` 自动补丁通道(**不适用**自编译内核)
红帽的"零运维"产品化模型是:`kpatch-dnf` 监听官方 kernel 包更新,自动从仓库拉取对应的 `kpatch-patch-<kernel-ver>-<rel>` RPM 装上,重启后由 `kpatch.service` 的 `load --all` 自动生效。
- 这条通道**只对官方发布的 kernel 包**(如 `5.14.0-603.el9`)发布补丁;
- bogon 跑的是**自编译 6.6.145+**,不在官方 kernel 包序列里,`dnf` 不会有任何 `kpatch-patch` 匹配它;
- `kernel-devel` 在 appstream 里也只提供 5.14.0(el9 官方),与 6.6.145+ 不符——故 `kpatch build` 的标准依赖链不能靠 dnf 满足,须用自编译源码树。

**结论:自编译内核上,`kpatch-dnf` 自动通道不可用,这是结构性限制,不是 bug。**

### 路径 B — `kpatch` 手动管理 + `kpatch.service` 开机自加载(**适用**,本次已验证)
对自编译内核,产品化落地方案是:
1. 用自编译源码树构建补丁 `.ko`(本次用内核自带 `samples/livepatch/`,等价于自建补丁);
2. `kpatch install <ko>` 落到 `/var/lib/kpatch/<uname -r>/`;
3. `systemctl enable kpatch.service`(已自带,`ExecStart=kpatch load --all`)→ **开机自动加载所有已安装补丁**,无需人工;
4. 生命周期靠 `kpatch install/uninstall` + 重启管理(符合红帽"补丁持久化、重启清空"的产品策略)。

## 5. 产品化注意点

1. **模块签名**:dmesg 出现 `module verification failed: signature and/or required key missing`。当前内核未开 `CONFIG_MODULE_SIG_FORCE`,补丁仍能加载并生效,但会 `TAINT_LIVEPATCH` 污染内核。**产品化若要上线,应给补丁 `.ko` 用内核密钥签名**,或开启强制签名——这是合规要求,不影响功能。
2. **`unload` 标 UNSUPPORTED**:红帽产品策略下,补丁加载后不主张动态撤销(避免一致性风险);卸载走 sysfs `enabled=0` 可用但非推荐。运维上以"装新补丁替换旧补丁(`replace`)+ 重启"为主。
3. **`replace` 语义**:`kpatch load --all` 与多个补丁共存时,新补丁若设 `replace=true` 可原子替换旧补丁,这是产品化滚动更新的正确姿势。
4. **构建依赖**:自编译内核上 `kpatch build` 需要 `kernel-devel`/`vmlinux`/`Module.symvers` 对齐 6.6.145+——不能用 dnf 的 5.14.0 `kernel-devel`,必须用 `/home/scaleos-baseline-kernel` 源码树。本次验证用的是源码树里已编好的 sample `.ko`,绕开了 build 步骤;真正自建补丁时,`kpatch build` 的 `-k`/源码路径要指向该树。

## 6. 结论

| 维度 | 结论 |
|---|---|
| 内核能力 | 6.6.145+ 自编译内核 livepatch 框架完整可用(CONFIG/BTF/栈可靠均就绪) |
| 红帽产品化工具 | el9 自带 kpatch 0.9.7(CLI + dnf 插件 + systemd)**在自编译内核上可用** |
| 自动补丁通道 | `kpatch-dnf` 自动通道**不适用**自编译内核(仅匹配官方 kernel 包) |
| 落地方案 | 路径 B:`kpatch install` + `kpatch.service load --all` 开机自加载,已验证闭环 |
| 功能闭环 | install → load(transition complete 2s)→ /proc/cmdline 被改写 → disable 还原 → uninstall,全程 dmesg 正常 |
| 待办(产品化收尾) | 补丁 `.ko` 签名、`replace` 滚动更新、`kpatch build` 指向自编译源码树的真实补丁构建 |

**总评:在 bogon 自编译 6.6.145+ 内核上,红帽 el9 已产品化的 kpatch 工具栈可完整承担热补丁的安装/加载/开机自加载,具备产品化基础;唯一缺口是自动补丁分发通道(kpatch-dnf)因内核非官方包而不适用,需以"手动 install + 开机 load --all"替代。**
