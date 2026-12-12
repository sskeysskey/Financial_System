#!/usr/bin/env python3
"""
一键清理脚本
- 删除指定的 3 个文件
- 删除 ~/Downloads 下所有 .svg 文件（默认只处理顶层，可改为递归）
- 删除 ~/Downloads/selenium_debug 目录
"""
import shutil
from pathlib import Path

# ========== 配置区 ==========
DRY_RUN = False          # True=只预览不删除；确认无误后改为 False
RECURSIVE_SVG = False   # True=连子目录里的 .svg 也删除；False=只删 Downloads 顶层的

SPECIFIC_FILES = [
    Path("/Users/yanzhang/Coding/News/article_autoscroll.log"),
    Path("/Users/yanzhang/Coding/News/slider_guard.json"),
    Path("/Users/yanzhang/Coding/News/title_sanitize.log"),
]

DOWNLOADS = Path("/Users/yanzhang/Downloads")
SELENIUM_DIR = DOWNLOADS / "selenium_debug"
# ============================


def collect_targets():
    """收集所有需要删除的文件和目录"""
    targets = []

    # 1. 指定的文件
    targets.extend(p for p in SPECIFIC_FILES if p.is_file())

    # 2. Downloads 下的 .svg 文件
    if DOWNLOADS.is_dir():
        svg_iter = DOWNLOADS.rglob("*") if RECURSIVE_SVG else DOWNLOADS.glob("*")
        targets.extend(
            p for p in svg_iter
            if p.is_file() and p.suffix.lower() == ".svg"
        )

    # 3. selenium_debug 目录
    if SELENIUM_DIR.is_dir():
        targets.append(SELENIUM_DIR)

    return targets


def delete(path: Path):
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def main():
    targets = collect_targets()

    # 检查没找到的指定文件，方便排查路径问题
    for f in SPECIFIC_FILES:
        if not f.exists():
            print(f"[不存在] {f}")

    if not targets:
        print("没有需要删除的内容。")
        return

    print(f"共找到 {len(targets)} 个待删除项：")
    for t in targets:
        print(f"  {'[目录]' if t.is_dir() else '[文件]'} {t}")

    if DRY_RUN:
        print("\n【预览模式】未做任何删除。把 DRY_RUN 改为 False 后再运行即可真正删除。")
        return

    confirm = input("\n确认删除以上内容吗？(输入 yes 确认): ").strip().lower()
    if confirm != "yes":
        print("已取消。")
        return

    success, failed = 0, 0
    for t in targets:
        try:
            delete(t)
            print(f"已删除: {t}")
            success += 1
        except Exception as e:
            print(f"删除失败: {t} -> {e}")
            failed += 1

    print(f"\n完成：成功 {success} 项，失败 {failed} 项。")


if __name__ == "__main__":
    main()