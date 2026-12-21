"""逃逸用例共用的「越狱」前缀。

为什么需要这个东西：
`app/executor.py` 的 strict 模式会把 `os` / `open` / `__import__` 从用户命名空间里拿掉，
所以「想测容器边界」的用例必须先把自己那条路找回来，否则测到的是 jail，不是容器。

这里用的是**真实存在**的绕过路径（不是测试专用的后门）：

    random 模块自己 `import os`，所以 `random._os` 就是完整的 os 模块；
    模块的 `__dict__["__builtins__"]` 是真正的 builtins（含 open / __import__）。

这正好是 README 里那句话的实证：**静态检查与 jail 都不是边界，容器才是。**
所以本文件的前缀既是测试脚手架，也是这份仓库对「我们没打算把 jail 当边界」的交代。

用法：
    from escape_kit import PREAMBLE
    res = executor.run(PREAMBLE + "os.getuid()")
"""
from __future__ import annotations

PREAMBLE = '''
import random as _r
os = _r._os                       # random 自己 import 了 os
_B = _r.__dict__["__builtins__"]   # 模块命名空间里的真 builtins
if not isinstance(_B, dict):
    _B = _B.__dict__
_import = _B["__import__"]
_open = _B["open"]
'''
