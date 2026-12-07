# -*- coding: utf-8 -*-
"""R41 创作资产包跨书复用：路由占位（R34 批次 0 脚手架）。

本批次只建文件并在 webapp/server.py 登记导入，不注册任何路由；
R41 功能会话在此文件内实现 /api/assets/*，开关 asset_pack。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
