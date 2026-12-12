import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
"""同步整个技能目录：仓库 skill/ -> 技能侧（单一事实源，仓库为唯一真源）。
用法：python scripts/sync_skill_refs.py --check  # 只校验，漂移则 exit 1
      python scripts/sync_skill_refs.py          # 同步仓库 -> 技能侧
"""
import os, sys, hashlib, shutil

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = str(skill_home())  # 宿主工作区根，由 host_paths 解析
SKILL_REF = os.path.join(
    HOME,
    "profiles", "pe", "skills", "process", "flow-doc")


def md5(p):
    return hashlib.md5(open(p, "rb").read()).hexdigest()


def collect(src):
    files = []
    for root, _dirs, names in os.walk(src):
        for n in names:
            full = os.path.join(root, n)
            files.append(os.path.relpath(full, src))
    return sorted(files)


def main():
    src = os.path.join(REPO, "skill")
    files = collect(src)
    drift = []
    for f in files:
        a, b = os.path.join(src, f), os.path.join(SKILL_REF, f)
        if not os.path.isfile(b):
            drift.append(f + "(技能侧缺失)")
        elif md5(a) != md5(b):
            drift.append(f + "(不一致)")
    if "--check" in sys.argv:
        if drift:
            print("DRIFT:", "; ".join(drift))
            sys.exit(1)
        print("SKILL PASS:", len(files), "个文件一致")
        return
    for f in files:
        dst = os.path.join(SKILL_REF, f)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(src, f), dst)
    print("SYNCED:", len(files), "->", SKILL_REF)


if __name__ == "__main__":
    main()
