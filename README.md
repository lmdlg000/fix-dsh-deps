# fix-dsh-deps
Fixed pnpm resolution failures for the DSH profile plugin caused by metadata lag on npmmirror

修复 DSH profile 插件依赖因 npmmirror 元数据滞后导致的 pnpm 解析失败。

背景:
  DSH 的插件更新器（update-checker）会把新版本装进 node_modules 并改写 package.json 的
  dependencies，但不回写 pnpm-lock.yaml；而 npmmirror 对部分包同步滞后（甚至长期不同步），
  于是下一次 pnpm 操作（移除/安装/更新插件）解析依赖时报：
      [ERR_PNPM_NO_MATCHING_VERSION] No matching version found for <pkg>@<spec>
        while fetching it from https://registry.npmmirror.com/
  过去只能手工把 package.json 里的版本改成 tarball URL 再 pnpm install。

本脚本做的事:
  1. 预扫描 package.json 所有普通版本范围（或 dist-tag）的直接依赖，在 npmmirror 元数据里
     找不到满足该范围的版本时，选定目标版本（优先已安装且满足范围的版本，否则取 npmjs 上
     满足范围的最高版本），把依赖改写为 tarball URL（优先腾讯镜像，失败回退 npmjs 官方源），
     绕过注册表元数据缺失，同时避开 minimumReleaseAge 的等待。
  2. 运行 `pnpm install` 重新同步 lockfile 与 node_modules；若 pnpm 仍报某个直接依赖
     NO_MATCHING_VERSION，继续钉 URL 并重试（直到成功或达到 --max-rounds）。
  3. `pnpm install --frozen-lockfile` 验证 lockfile 与 manifest 一致、供应链策略通过。
  4. 改写前自动备份 package.json / pnpm-lock.yaml / pnpm-workspace.yaml（带时间戳后缀）。
  5. Windows 上若 profile 目录残留 DSH 沙箱权限（根上有 Everyone 的 DENY DC 和 S-1-4-*
     授权，普通终端/插件管理器的 pnpm 会报 ERR_PNPM_EPERM importPackage），先备份 ACL，
     再用 icacls 重置为继承权限并恢复 Medium 完整性级别，然后重试 pnpm install。

用法:
  python fix-dsh-deps.py                # 修复默认 profile（~/.dsh/profiles/desktop）
  python fix-dsh-deps.py --dry-run      # 只诊断、不改文件、不跑 pnpm
  python fix-dsh-deps.py --profile DIR  # 指定别的 profile 目录
退出码: 0 成功；1 pnpm 失败或无法自动修复；2 参数/环境问题。
