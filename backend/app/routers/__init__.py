"""业务路由汇总：通用资源路由与办理台账/版本/故障控制路由。

办理类显式路径必须先于 ``/api/{module}`` 兜底路由注册，
否则 ``/api/source-versions`` 等单段路径会被当成未知模块。
"""
from app.routers import handling, resource, testing

ROUTERS = [handling.router, testing.router, resource.router]
