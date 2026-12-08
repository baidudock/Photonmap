# -*- mode: python ; coding: utf-8 -*-
"""命令行入口（打包成 dist\\PhotonMap\\PhotonMapCli.exe，带控制台）。

GUI 的 PhotonMap.exe 是无控制台的（双击就能用），但它跑不了命令行——
launcher 只把第一个参数当目录。所以命令行走这个入口：

    PhotonMapCli.exe yike --album 网盘导入 -o D:\\Photos
    PhotonMapCli.exe scan D:\\Photos

**双击（一个参数都不给）**走的是交互式菜单：命令行程序没有子命令时会直接报错
退出，控制台窗口「一闪而过」，用户什么都看不到。菜单跑完还会停一下等用户
看完输出再收窗口。
"""

import sys

from photonmap.cli import main


def _pause() -> None:
    """双击运行时别让窗口一闪而过，等用户看完输出。"""
    try:
        input("\n按回车键关闭窗口…")
    except (EOFError, KeyboardInterrupt):
        print()


if __name__ == "__main__":
    # UTF-8 的保护放在 photonmap.cli.main() 里了（所有入口共用一份），
    # 这里不用重复 —— 双击进交互式菜单时，run_interactive() 自己会调。
    argv = sys.argv[1:]
    if not argv:
        from photonmap.interactive import run_interactive

        try:
            code = run_interactive()
        except KeyboardInterrupt:
            code = 0
        _pause()
        raise SystemExit(code)
    raise SystemExit(main(argv))
