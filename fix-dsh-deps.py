#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复 DSH profile 插件依赖因 npmmirror 元数据滞后导致的 pnpm 解析失败。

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
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

NPMMIRROR = "https://registry.npmmirror.com"
NPMJS = "https://registry.npmjs.org"
# 钉 URL 时依次尝试的 tarball 镜像（base 后接 /<pkg>/-/<basename>-<ver>.tgz）
MIRRORS = [
    ("tencent", "https://mirrors.cloud.tencent.com/npm"),
    ("npmjs", NPMJS),
]
DEFAULT_PROFILE = os.path.join(os.path.expanduser("~"), ".dsh", "profiles", "desktop")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def log(msg: str = "") -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# semver（只覆盖本脚本需要的范围语法：精确 / ^ / ~ / >= <= > < = / x-range / || / dist-tag）
# --------------------------------------------------------------------------
_SEMVER_RE = re.compile(r"^\s*[v=]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\s*$")


def parse_version(v):
    m = _SEMVER_RE.match(v or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4))


def _vs(t):
    s = "%d.%d.%d" % (t[0], t[1], t[2])
    if t[3]:
        s += "-" + t[3]
    return s


def _pre_cmp(a, b):
    if a == b:
        return 0
    if a is None:
        return 1  # 正式版 > 预发布
    if b is None:
        return -1
    pa, pb = a.split("."), b.split(".")
    for x, y in zip(pa, pb):
        if x == y:
            continue
        xn, yn = x.isdigit(), y.isdigit()
        if xn and yn:
            return -1 if int(x) < int(y) else 1
        if xn != yn:
            return -1 if xn else 1  # 数字标识小于字母标识
        return -1 if x < y else 1
    if len(pa) == len(pb):
        return 0
    return -1 if len(pa) < len(pb) else 1


def cmp_version(a, b):
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        raise ValueError("bad version: %r / %r" % (a, b))
    for i in range(3):
        if pa[i] != pb[i]:
            return -1 if pa[i] < pb[i] else 1
    return _pre_cmp(pa[3], pb[3])


def _upper_for_caret(base):
    major, minor, patch, _pre = base
    if major > 0:
        return "%d.0.0-0" % (major + 1)
    if minor > 0:
        return "0.%d.0-0" % (minor + 1)
    return "0.0.%d-0" % (patch + 1)


def _upper_for_tilde(base):
    return "%d.%d.0-0" % (base[0], base[1] + 1)


def _token_ok(pv, token):
    v = _vs(pv)
    if token in ("*", "x", "X", ""):
        return True
    for op in ("^", "~", ">=", "<=", ">", "<", "="):
        if token.startswith(op):
            rest = token[len(op):]
            if rest in ("", "*", "x", "X"):
                return True
            base = parse_version(rest)
            if base is None:
                return False
            if op == "^":
                return cmp_version(v, rest) >= 0 and cmp_version(v, _upper_for_caret(base)) < 0
            if op == "~":
                return cmp_version(v, rest) >= 0 and cmp_version(v, _upper_for_tilde(base)) < 0
            c = cmp_version(v, rest)
            return {">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0, "=": c == 0}[op]
    # 无运算符
    if re.search(r"[xX*]", token):
        parts = token.split(".")
        pvparts = [str(pv[0]), str(pv[1]), str(pv[2])]
        for i, part in enumerate(parts[:3]):
            if part in ("x", "X", "*"):
                return True
            if part != pvparts[i]:
                return False
        return True
    if re.match(r"^\d+$", token):
        return pv[0] == int(token)
    if re.match(r"^\d+\.\d+$", token):
        a = token.split(".")
        return pv[0] == int(a[0]) and pv[1] == int(a[1])
    base = parse_version(token)
    if base is None:
        return False
    return cmp_version(v, token) == 0


def _alt_ok(pv, spec):
    m = re.match(r"^(\S+)\s+-\s+(\S+)$", spec)
    if m:
        spec = ">=%s <=%s" % (m.group(1), m.group(2))
    spec = re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", spec)
    tokens = [t for t in spec.split() if t]
    if pv[3] is not None:
        # 与 npm semver 一致：候选带预发布标签时，要求某个比较符里出现同主.次.修订号的预发布版本
        pre_allowed = False
        for t in tokens:
            tv = re.sub(r"^(>=|<=|>|<|=|\^|~)", "", t)
            tp = parse_version(tv)
            if tp and tp[3] is not None and tp[0:3] == pv[0:3]:
                pre_allowed = True
                break
        if not pre_allowed:
            return False
    for t in tokens:
        if not _token_ok(pv, t):
            return False
    return True


def satisfies(version: str, spec: str) -> bool:
    pv = parse_version(version)
    if pv is None:
        return False
    for alt in spec.split("||"):
        alt = alt.strip()
        if alt and _alt_ok(pv, alt):
            return True
    return False


# --------------------------------------------------------------------------
# 依赖 spec 分类 & HTTP
# --------------------------------------------------------------------------
def is_dist_tag(spec: str) -> bool:
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9._-]*$", spec)) and parse_version(spec) is None


def is_registry_spec(spec: str) -> bool:
    """普通 registry 版本范围 / dist-tag 返回 True；URL、file:、workspace: 等返回 False。"""
    if not isinstance(spec, str):
        return False
    s = spec.strip()
    if not s:
        return False
    for p in ("http://", "https://", "file:", "link:", "portal:", "workspace:", "patch:", "git+", "git:",
              "github:", "gitlab:", "bitbucket:", "npm:", "catalog:", "./", "../", "~/", "/"):
        if s.startswith(p):
            return False
    if re.match(r"^[A-Za-z]:[\\/]", s):  # Windows 绝对路径
        return False
    return True


def _http_json(url: str, timeout: float = 30.0, retries: int = 2):
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "Accept": "application/json",
                "User-Agent": "dsh-deps-fixer/1.0",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            last = e
    raise last  # type: ignore[misc]


def mirror_meta(base: str, pkg: str):
    return _http_json(base + "/" + pkg)


def url_ok(url: str, timeout: float = 20.0) -> bool:
    for method in ("HEAD", "GET"):
        try:
            headers = {"User-Agent": "dsh-deps-fixer/1.0"}
            if method == "GET":
                headers["Range"] = "bytes=0-0"
            req = urllib.request.Request(url, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if 200 <= r.status < 300:
                    return True
        except urllib.error.HTTPError:
            continue
        except Exception:  # noqa: BLE001
            continue
    return False


def tarball_url(base: str, pkg: str, version: str) -> str:
    base_name = pkg.split("/")[-1]
    return "%s/%s/-/%s-%s.tgz" % (base, pkg, base_name, version)


def pick_tarball_url(pkg: str, version: str):
    for name, base in MIRRORS:
        url = tarball_url(base, pkg, version)
        if url_ok(url):
            return url, name
        log("  · %s 镜像不可用: %s" % (name, url))
    return None, None


def installed_version(profile: str, pkg: str):
    p = os.path.join(profile, "node_modules", pkg.replace("/", os.sep), "package.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("version")
    except Exception:  # noqa: BLE001
        return None


def choose_target(profile: str, pkg: str, spec: str):
    """优先已安装且满足 spec 的版本（保持 update-checker 装好的版本），否则取 npmjs 满足范围的最高版本。"""
    inst = installed_version(profile, pkg)
    if inst and not is_dist_tag(spec) and satisfies(inst, spec):
        return inst, "installed"
    try:
        meta = mirror_meta(NPMJS, pkg)
    except Exception as e:  # noqa: BLE001
        log("  ! 读取 npmjs 元数据失败 %s: %s" % (pkg, e))
        return None, None
    if is_dist_tag(spec):
        tagv = (meta.get("dist-tags") or {}).get(spec)
        if tagv:
            if inst == tagv:
                return inst, "installed"
            return tagv, "npmjs dist-tag %s" % spec
        return None, None
    cands = [v for v in (meta.get("versions") or {}).keys() if satisfies(v, spec)]
    if not cands:
        return None, None
    best = cands[0]
    for v in cands[1:]:
        if cmp_version(v, best) > 0:
            best = v
    if inst and satisfies(inst, spec) and cmp_version(inst, best) > 0:
        # 已装版本比 npmjs 上的还新（极少见），但满足范围：保留已装版本
        return inst, "installed"
    return best, "npmjs max satisfying"


def describe_meta(meta) -> str:
    dt = meta.get("dist-tags") or {}
    latest = dt.get("latest")
    extra = ""
    if latest and meta.get("time", {}).get(latest):
        extra = "，latest=%s (%s)" % (latest, meta["time"][latest])
    return "dist-tags=%s%s" % (json.dumps(dt, ensure_ascii=False), extra)


# --------------------------------------------------------------------------
# 扫描 & 修复
# --------------------------------------------------------------------------
def check_one(profile: str, pkg: str, spec: str):
    """返回 None（无需处理）或 (pkg, old_spec, target_version, url, reason)。"""
    try:
        meta = mirror_meta(NPMMIRROR, pkg)
    except Exception as e:  # noqa: BLE001
        return ("skip", pkg, "读取 npmmirror 元数据失败: %s（交给 pnpm 处理）" % e)
    versions = list((meta.get("versions") or {}).keys())
    if is_dist_tag(spec):
        ok = bool((meta.get("dist-tags") or {}).get(spec))
    else:
        ok = any(satisfies(v, spec) for v in versions)
    if ok:
        return None
    reason = "npmmirror 没有满足 %r 的版本（%s）" % (spec, describe_meta(meta))
    target, why = choose_target(profile, pkg, spec)
    if not target:
        return ("fail", pkg, "npmjs 也找不到满足 %r 的版本" % spec)
    url, mirror = pick_tarball_url(pkg, target)
    if not url:
        return ("fail", pkg, "找不到 %s@%s 的可用 tarball（腾讯镜像/npmjs 都失败）" % (pkg, target))
    return ("pin", pkg, spec, target, url, "%s；目标版本 %s（%s），镜像 %s" % (reason, target, why, mirror))


def backup_file(path: str, stamp: str) -> None:
    if os.path.isfile(path):
        dst = path + ".bak-" + stamp
        shutil.copy2(path, dst)
        log("  备份: %s" % dst)


def write_manifest(path: str, doc) -> None:
    data = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(data)
    os.replace(tmp, path)


def run_pnpm(args, cwd: str, timeout: float = 900.0):
    cmd = "pnpm " + " ".join(args)
    log("$ " + cmd)
    p = subprocess.run(cmd, cwd=cwd, shell=True, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=timeout)
    out = (p.stdout or b"").decode("utf-8", "replace")
    return p.returncode, out


# --------------------------------------------------------------------------
# Windows: profile 目录残留 DSH 沙箱 ACL 导致的 pnpm EPERM 修复
# --------------------------------------------------------------------------
# 症状:
#   [ERR_PNPM_EPERM] [importPackage ...\node_modules\<pkg>] EPERM: operation not permitted,
#     rename '...\<pkg>_tmp_<pid>_<n>' -> '...\<pkg>'
#   或 EPERM, Permission denied: '...\<pkg>_tmp_<pid>_<n>\lib'
# 原因: profile 目录被 DSH 沙箱当成 workspace 授权过，根上有显式 ACE:
#   Everyone:(CI)(DENY)(DC)            # 拒绝所有人删除子项（DC=DeleteSubdirectoriesAndFiles）
#   S-1-4-...:(OI)(CI)(W,D,DC)         # 只有带该沙箱 SID 的令牌能删
#   Mandatory Label\Low Mandatory Level
# 插件管理器/普通终端里的 pnpm 不带该 SID，替换 node_modules 下的旧包目录时被拒绝 -> EPERM。
# 修复: 备份 ACL（icacls /save /T）-> 根上 icacls /reset /T 恢复继承权限 -> 完整性级别设为
#   Medium，再验证 deny 与 S-1-4-* 已消失。
EPERM_RE = re.compile(r"ERR_PNPM_EPERM|EPERM[^\n]*(?:importPackage|rename|Permission denied)", re.I)
SANDBOX_SID_RE = re.compile(r"S-1-4-\d+-\d+")


def run_icacls(args, cwd=None, timeout: float = 600.0):
    try:
        p = subprocess.run(["icacls"] + list(args), cwd=cwd, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode, (p.stdout or b"").decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def profile_acl_problems(profile: str):
    """返回 profile 根目录上的沙箱权限问题列表；空列表表示正常（或非 Windows）。"""
    if os.name != "nt":
        return []
    rc, out = run_icacls([profile])
    if rc != 0:
        return []
    problems = []
    for line in out.splitlines():
        up = line.upper()
        if "DENY" in up and "DC" in up:
            problems.append("拒绝删除子项(DENY DC): " + line.strip())
            break
    sids = sorted(set(SANDBOX_SID_RE.findall(out)))
    if sids:
        problems.append("DSH 沙箱授权 SID: " + ", ".join(sids))
    if "Low Mandatory Level" in out:
        problems.append("低完整性级别(Low Mandatory Level)")
    return problems


def repair_profile_acl(profile: str) -> bool:
    """备份并重置 profile 目录的 ACL；成功返回 True。非 Windows 直接返回 True。"""
    problems = profile_acl_problems(profile)
    if not problems:
        return True
    if os.name != "nt":
        log("  ! 检测到非 Windows 环境，跳过 ACL 修复")
        return False
    parent, base = os.path.dirname(profile), os.path.basename(profile)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    acl_file = os.path.join(parent, "%s.acl-before-%s.acl" % (base, stamp))
    txt_file = os.path.join(parent, "%s.acl-before-%s.txt" % (base, stamp))
    log("  检测到 profile 目录残留沙箱权限: %s" % "; ".join(problems))
    log("  备份原 ACL: %s" % acl_file)
    rc, out = run_icacls([base, "/save", acl_file, "/T", "/C", "/Q"], cwd=parent)
    if rc != 0 or not os.path.isfile(acl_file):
        log("  ! ACL 备份失败: %s" % tail_lines(out, 5))
        return False
    rc, out = run_icacls([profile])
    try:
        with open(txt_file, "w", encoding="utf-8") as f:
            f.write(out)
    except Exception:  # noqa: BLE001
        pass
    log("  · 恢复继承权限: icacls <profile> /reset /T")
    rc, out = run_icacls([profile, "/reset", "/T", "/C", "/Q"])
    if rc != 0:
        log("  ! icacls /reset 失败: %s" % tail_lines(out, 5))
        log("  ! 可手动回滚: 在目录 %s 下执行 icacls . /restore \"%s\"" % (parent, acl_file))
        return False
    log("  · 完整性级别设为 Medium: icacls <profile> /setintegritylevel (OI)(CI)M /T")
    rc, out = run_icacls([profile, "/setintegritylevel", "(OI)(CI)M", "/T", "/C", "/Q"])
    if rc != 0:
        log("  ! icacls /setintegritylevel 失败: %s" % tail_lines(out, 5))
        log("  ! 可手动回滚: 在目录 %s 下执行 icacls . /restore \"%s\"" % (parent, acl_file))
        return False
    left = profile_acl_problems(profile)
    if left:
        log("  ! 修复后仍有权限问题: %s" % "; ".join(left))
        log("  ! 可手动回滚: 在目录 %s 下执行 icacls . /restore \"%s\"" % (parent, acl_file))
        return False
    log("  ✓ profile 目录权限已恢复为普通继承权限")
    log("  · 如需回滚: cd /d %s 然后 icacls . /restore \"%s\"" % (parent, acl_file))
    return True


ERR_RE = re.compile(
    r"No matching version found for ((?:@[^/\s@]+/)?[^@\s]+)@([^\s]+)(?: while fetching it from (\S+))?"
)


def tail_lines(out: str, n: int = 25) -> str:
    return "\n".join(out.splitlines()[-n:])


def read_lock_importer_specs(lock_path: str):
    try:
        lock = open(lock_path, encoding="utf-8").read()
    except Exception:  # noqa: BLE001
        return {}
    m = re.search(r"^importers:\s*\r?\n(.*?)^[A-Za-z]", lock, re.S | re.M)
    if not m:
        return {}
    specs, cur = {}, None
    for line in m.group(1).splitlines():
        mm = re.match(r"^      (.+):\s*$", line)
        if mm:
            cur = mm.group(1).strip("'\"")
            continue
        mm = re.match(r"^        specifier:\s*(.+?)\s*$", line)
        if mm and cur:
            specs[cur] = mm.group(1).strip("'\"")
    return specs


def main() -> int:
    ap = argparse.ArgumentParser(description="修复 DSH profile 因 npmmirror 滞后导致的 pnpm 依赖解析失败")
    ap.add_argument("--profile", default=DEFAULT_PROFILE, help="DSH profile 目录（默认 %s）" % DEFAULT_PROFILE)
    ap.add_argument("--dry-run", action="store_true", help="只诊断并打印将要做的修改，不写文件、不跑 pnpm")
    ap.add_argument("--max-rounds", type=int, default=12, help="pnpm install 失败后追加钉 URL 并重试的最大轮数")
    args = ap.parse_args()

    profile = os.path.abspath(os.path.expanduser(args.profile))
    pkg_path = os.path.join(profile, "package.json")
    lock_path = os.path.join(profile, "pnpm-lock.yaml")
    ws_path = os.path.join(profile, "pnpm-workspace.yaml")

    if not os.path.isfile(pkg_path):
        log("✗ 找不到 profile 的 package.json: %s" % pkg_path)
        return 2
    try:
        with open(pkg_path, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception as e:  # noqa: BLE001
        log("✗ 读取 %s 失败: %s（文件可能损坏，请从 .bak 备份恢复）" % (pkg_path, e))
        return 2
    deps = doc.get("dependencies") or {}
    if not isinstance(deps, dict):
        log("✗ package.json 的 dependencies 不是对象，放弃")
        return 2
    if shutil.which("pnpm") is None and not args.dry_run:
        log("✗ PATH 里找不到 pnpm（需要先安装/在 DSH 环境里运行）")
        return 2

    # ---- 第零阶段：检查 profile 目录是否残留 DSH 沙箱权限（导致 pnpm EPERM） ----
    acl_problems = profile_acl_problems(profile)
    acl_repaired = False
    if acl_problems:
        log("! 检测到 profile 目录残留 DSH 沙箱权限（普通终端/插件管理器的 pnpm 会报 EPERM）：")
        for p in acl_problems:
            log("    - %s" % p)
        if args.dry_run:
            log("[dry-run] 将会备份 ACL 并执行 icacls /reset /T、恢复 Medium 完整性级别（不写盘、不改权限）")
        else:
            if not repair_profile_acl(profile):
                log("✗ profile 目录权限修复失败，pnpm 仍会报 EPERM")
                return 1
            acl_repaired = True
    elif args.dry_run:
        log("✓ profile 目录权限正常（无 Everyone DENY DC / 沙箱 SID / Low 完整性级别）")

    log("profile: %s" % profile)
    log("直接依赖 %d 个，开始检查 npmmirror 可满足性 ..." % len(deps))

    # ---- 第一阶段：并行预扫描所有 registry 形式的直接依赖 ----
    candidates = [(name, spec) for name, spec in deps.items() if is_registry_spec(spec)]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(check_one, profile, name, spec): (name, spec) for name, spec in candidates}
        for fut in concurrent.futures.as_completed(futs):
            name, spec = futs[fut]
            try:
                results.append((name, spec, fut.result()))
            except Exception as e:  # noqa: BLE001
                results.append((name, spec, ("skip", name, "检查异常: %s" % e)))
    order = {name: i for i, (name, _s) in enumerate(candidates)}
    results.sort(key=lambda r: order.get(r[0], 0))

    pins = {}
    for name, spec, res in results:
        if res is None:
            log("  ✓ %s @ %s 在 npmmirror 可解析" % (name, spec))
            continue
        kind = res[0]
        if kind == "pin":
            _, _n, old_spec, target, url, reason = res
            pins[name] = (old_spec, target, url)
            log("  → %s: %s" % (name, reason))
            log("      钉 URL: %s" % url)
        elif kind == "skip":
            log("  ? %s: %s" % (name, res[2]))
        else:
            log("  ! %s: %s" % (name, res[2]))

    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backed_up = False

    def ensure_backup():
        nonlocal backed_up
        if backed_up:
            return
        backup_file(pkg_path, stamp)
        backup_file(lock_path, stamp)
        backup_file(ws_path, stamp)
        backed_up = True

    if args.dry_run:
        if pins:
            log("\n[dry-run] 将会钉住以下 %d 个依赖（不写盘）：" % len(pins))
            for name, (old_spec, target, url) in pins.items():
                log("  %s: %r -> %s  (%s)" % (name, old_spec, url, target))
        else:
            log("[dry-run] 无需钉 URL；不运行 pnpm（不写盘）")
        return 0

    if pins:
        ensure_backup()
        for name, (old_spec, target, url) in pins.items():
            deps[name] = url
        write_manifest(pkg_path, doc)
        log("已更新 package.json（%d 个依赖改为 tarball URL）" % len(pins))

    # ---- 第二阶段：pnpm install，失败则按错误继续钉 URL 重试 ----
    ok = False
    for round_no in range(1, args.max_rounds + 1):
        rc, out = run_pnpm(["install"], profile)
        if rc == 0:
            log("✓ pnpm install 成功（第 %d 轮）" % round_no)
            ok = True
            break
        if EPERM_RE.search(out) and not acl_repaired:
            log("✗ pnpm install 报 EPERM（第 %d 轮），尝试修复 profile 目录权限 ..." % round_no)
            if repair_profile_acl(profile):
                acl_repaired = True
                log("已修复 profile 目录权限，重试 pnpm install ...")
                continue
        errs = ERR_RE.findall(out)
        log("✗ pnpm install 失败（退出码 %s），识别到 %d 处 NO_MATCHING_VERSION" % (rc, len(errs)))
        todo = []
        seen = set()
        unresolved_msgs = []
        for name, spec, _reg in errs:
            if name in seen:
                continue
            seen.add(name)
            if name not in deps:
                unresolved_msgs.append(
                    "传递依赖缺失版本: %s@%s（不在 package.json 的直接依赖里，脚本暂不处理）" % (name, spec))
                continue
            cur_spec = deps[name]
            if not is_registry_spec(cur_spec):
                unresolved_msgs.append("%s 已是 %s 但 pnpm 仍报缺版本 %s" % (name, cur_spec, spec))
                continue
            todo.append((name, spec))
        if unresolved_msgs:
            for m in unresolved_msgs:
                log("  ! " + m)
        if not todo:
            log("无法自动继续，pnpm 输出尾部：")
            log(tail_lines(out, 30))
            return 1
        ensure_backup()
        for name, spec in todo:
            target, why = choose_target(profile, name, deps[name])
            if not target:
                log("  ! %s: npmjs 也找不到满足 %r 的版本" % (name, deps[name]))
                log(tail_lines(out, 30))
                return 1
            url, mirror = pick_tarball_url(name, target)
            if not url:
                log("  ! %s: 找不到 %s@%s 的可用 tarball" % (name, name, target))
                log(tail_lines(out, 30))
                return 1
            log("  → %s: pnpm 报 %s@%s；钉为 %s （%s，%s）" % (name, name, spec, url, target, why))
            deps[name] = url
            pins[name] = (spec, target, url)
        write_manifest(pkg_path, doc)
        log("已更新 package.json，重试 pnpm install ...")
    if not ok:
        log("✗ 达到最大重试轮数 %d，仍未成功" % args.max_rounds)
        return 1

    # ---- 第三阶段：frozen-lockfile 验证 + 汇总 ----
    rc, out = run_pnpm(["install", "--frozen-lockfile"], profile)
    if rc != 0:
        log("✗ frozen-lockfile 验证失败（退出码 %s）：" % rc)
        log(tail_lines(out, 30))
        return 1
    log("✓ pnpm install --frozen-lockfile 通过")

    lock_specs = read_lock_importer_specs(lock_path)
    drift = [(k, v, lock_specs.get(k)) for k, v in deps.items() if lock_specs.get(k) != v]
    if drift:
        log("! 仍有 manifest/lock 不一致:")
        for k, mv, lv in drift:
            log("  %s: manifest=%r lock=%r" % (k, mv, lv))
    else:
        log("✓ manifest 与 pnpm-lock.yaml 一致（%d 个直接依赖）" % len(deps))
    if pins:
        log("本次钉 URL 的依赖:")
        for name, (_old, target, url) in pins.items():
            iv = installed_version(profile, name) or "?"
            log("  %s -> 目标 %s, 已安装 %s" % (name, target, iv))
            log("    %s" % url)
    else:
        log("本次无需钉新 URL（依赖已全部可解析）")
    if acl_repaired:
        log("本次已重置 profile 目录权限（备份 .acl 文件在上一级目录 desktop.acl-before-<时间>.acl，"
            "需要回滚时在 profiles 目录下执行 icacls . /restore <该文件>）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
