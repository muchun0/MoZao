# -*- coding: utf-8 -*-
"""R35 选题方案与价值验证：路由占位（R34 批次 0 脚手架）。

本批次只建文件并在 webapp/server.py 登记导入，不注册任何路由；
R35 功能会话在此文件内实现 /api/topics/*，开关 topic_solution（关闭即 404）。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
